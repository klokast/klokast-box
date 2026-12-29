"""One controller flow for qualified VPN, router, controller and runner VM replacement."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import traceback

import command_failure
import harness_catalog
import infrastructure_images as images
import vm_configuration_identity as configuration_identity
import ops_replacement_inputs as inputs
import platform_resource_runtime as runtime
import platform_source
import vm_local_images
import vm_service_probe
import routing_profile
import platform_vpn_egress
import vpn_routing_runtime
import sys
import vpn_egress_provisioning
import platform_resource_model as model
import vm_router_updates
from platform_maintenance import progress
from platform_updates import digest

from vm_lifecycle_roles import INFRASTRUCTURE, ROOT_GIB, DATA_GIB, is_runner, kind
from vm_service_runtime import REPO, ROOT, ROLES, authority, profile, resume_command, step, target
from vm_service_execution import finish


RUNNER_BUSY = 'runner busy or activity check unavailable'


def fence_candidate(box, role, operation):
    """Fence the booted candidate of a pending runner operation that did not pass its checks.

    The runner stops and cannot start again, also after a dom0 reboot. The
    operation ends in the state `failed`, dom0 selects the last accepted root,
    and the failed candidate root and image are deleted. On a failed operation,
    the fence selects the last accepted root again and deletes what remains.
    The next update creates a new root from current inputs. See
    doc/architecture.md, "accepted or fenced".
    """
    if not is_runner(role): raise RuntimeError('only a runner candidate can be fenced; see the lifecycle rules in doc/architecture.md')
    observed = step(box, role, 'status', operation=operation)
    assignment = observed.get('assignment') or {}
    record = observed.get('operation')
    if not record or record['box'] != box or record['role'] != role or assignment.get('operation_id') != operation:
        raise RuntimeError('--fence selects only the current operation of '+box+'-'+role)
    result = {'state':'failed','box':box,'role':role,'operation_id':operation,
              'reason':'the runner is stopped on its last accepted root, and the failed candidate is deleted. Start a new '
                       'update; it creates a new root from current inputs: ansible/bin/platform-update update --box '+box+' --role '+role}
    if assignment['stage'] not in ('starting','booted','tested','failed'):
        raise RuntimeError('operation '+operation+' is '+assignment['stage']+'; only a booted candidate can be fenced. '
                           'Recover an unbooted attempt with --abandon-unbooted')
    progress('fencing the candidate '+box+'-'+role+' of operation '+operation)
    fenced = step(box, role, 'fence', operation=operation)
    return dict(result, removed_disks=fenced.get('retirement', {}).get('removed_disks', []),
                images=delete_unused_images(box, role, 'failed'))


def accepted_image(observed):
    """Name the image of the accepted root in a dom0 status, or None.

    A complete assignment runs that root; a failed one selects it again.
    """
    stage = (observed.get('assignment') or {}).get('stage')
    record = observed.get('accepted') if stage == 'failed' else observed.get('installed') if stage == 'complete' else None
    return (record or {}).get('image')


def delete_unused_images(box, role, group):
    """Delete the images of this profile that no root uses; keep the image of the accepted root.

    Dom0 deletes the failed candidate roots when it fences a runner, and the
    older roots when it retires them after an accepted replacement. No root
    then refers to their images. The cleanup runs on the controller that owns
    the box, also when the guardian replaced the VM. An image that a root of
    another role uses stays. A failed deletion raises its native error.
    """
    keep = accepted_image(step(box, role, 'status'))
    if not keep:
        raise RuntimeError(box+'-'+role+' has no accepted root record that names the image to keep; no image was deleted')
    progress('deleting the images of the '+group+' '+box+'-'+role+' roots; keeping '+keep)
    outcome = images.local_action(box, profile(role), inputs.revision(REPO, True), 'cleanup', keep)
    if 'error' in outcome:
        raise RuntimeError('the deletion of the '+group+' '+box+'-'+role+' images failed: '+outcome['error']+'; log: '+str(outcome.get('log')))
    return {'kept_image': keep, 'removed_images': outcome.get('retired_candidates', []),
            'unknown_unchanged': outcome.get('unknown_unchanged', []), 'log': outcome.get('log')}


# These roles carry the network that the next update needs; see doc/architecture.md,
# "Complete before boot, accepted or fenced". The dom0 engine names the same roles.
RETURN_ROLES = ('router', 'vpn-egress', 'ops')


def return_candidate(box, role, operation):
    """Stop the booted candidate of a pending operation and start the previous root again.

    The previous root runs on the same retained data. The operation ends in the state
    `recovered`: the update stays failed, and the next update creates a new root from
    current inputs after the cause is fixed.
    """
    if role not in RETURN_ROLES:
        raise RuntimeError('only a router, VPN gateway or controller candidate can return to its previous root; '
                           'see the lifecycle rules in doc/architecture.md')
    observed = step(box, role, 'status', operation=operation)
    assignment = observed.get('assignment') or {}
    record = observed.get('operation')
    if not record or record['box'] != box or record['role'] != role or assignment.get('operation_id') != operation:
        raise RuntimeError('--return-previous selects only the current operation of '+box+'-'+role)
    result = {'state':'recovered','box':box,'role':role,'operation_id':operation,
              'reason':'the previous root runs again and the update failed. Fix the cause, then start a new update: '
                       'ansible/bin/platform-update update --box '+box+' --role '+role}
    # A return that ended before dom0 closed its record still lists the operation as pending.
    if assignment['stage'] == 'recovered' and not any(r.get('operation_id') == operation for r in observed.get('pending') or []):
        return result
    if assignment['stage'] not in ('starting','booted','tested','recovered'):
        raise RuntimeError('operation '+operation+' is '+assignment['stage']+'; only a booted candidate that is not '
                           'accepted can return. Recover an unbooted attempt with --abandon-unbooted')
    progress('returning '+box+'-'+role+' from the candidate of operation '+operation+' to its previous root')
    step(box, role, 'return', operation=operation)
    return result


# Dom0 abandons an attempt only in these journal stages: its new VM never started.
UNBOOTED = ('armed', 'stopping', 'stopped', 'recovered')


def abandon_unbooted(box, role, operation):
    """Abandon the unbooted attempt OPERATION of BOX-ROLE, then open the runner again if the attempt closed it.

    Dom0 keeps the old generation, or starts it again, and refuses once the new
    VM started. No disk, image or record is deleted. The caller holds the VM
    update installation lock.
    """
    progress('abandoning the attempt '+operation+' of '+box+'-'+role+': its new VM did not start')
    record = step(box, role, 'status', operation=operation).get('operation') or {}
    result = execute(box, role, resume=operation, lock_held=True, abandon=True)
    if result.get('state') != 'abandoned':
        raise RuntimeError('VM operation '+operation+' could not be abandoned: '+str(result.get('state')))
    # A creation closed no runner.
    if is_runner(role) and not record.get('requested_configuration', {}).get('creation'):
        import air_maintenance
        # No VM operation is pending now, so a runner closure of a replacement has ended.
        air_maintenance.reopen(box+'-'+role, 'air', air_maintenance.remote(box+'-'+role, 'status').get('reservation'))


def close_unbooted(box, role, operation):
    """Abandon the failed attempt OPERATION when its new VM never started. Return True when it is closed.

    A booted candidate stays: a runner candidate is already fenced, and the
    candidate of another role keeps running for inspection and resume. The
    caller holds the VM update installation lock.
    """
    observed = step(box, role, 'status', operation=operation)
    if not any(record.get('operation_id') == operation for record in observed['pending']):
        return False
    assignment = observed.get('assignment') or {}
    # Before arm, the boot assignment still names the previous operation.
    if assignment.get('operation_id') == operation and assignment.get('stage') not in UNBOOTED:
        return False
    abandon_unbooted(box, role, operation)
    return True


def close_failed(box, role, operation, error):
    """Close the failed attempt OPERATION if its new VM never started. Return the error text, and if it is closed.

    An open attempt blocks every other update of the box, and a resume runs the same frozen
    code and inputs again. The next update starts a new attempt from current source and
    inputs; see doc/controller.md#nightly-coordinator.
    """
    text = str(error)
    try:
        if not close_unbooted(box, role, operation):
            return text, False
    except Exception as failure:
        traceback.print_exc()
        return text+'; closing the unbooted attempt also failed: '+type(failure).__name__+': '+str(failure), False
    resume = '; resume with: '+resume_command(box, {'role': role, 'operation_id': operation})
    return (text.replace(resume, '')+'; the new '+box+'-'+role+' did not start, so the update abandoned the attempt '+
            operation+'; any previous generation runs; the next update starts a new attempt'), True


def execute(box, role, *, image=None, resume=None, dry_run=False, lock_held=False, abandon=False, fence=False, return_previous=False, rebuild=False, retire=False, operation_started=None, before_change=None):
    # before_change runs just before the first change of the VM; it can stop a requested job there.
    if (rebuild or retire) and kind(role) not in ROLES:
        raise RuntimeError('rebuild and generation retirement require a supported service role')
    if rebuild and (resume or retire):
        raise RuntimeError('rebuild cannot accompany resume or retirement')
    if fence and (not resume or abandon or dry_run or retire):
        raise RuntimeError('--fence requires --resume OPERATION_ID, without other actions')
    if return_previous and (not resume or abandon or fence or dry_run or retire):
        raise RuntimeError('--return-previous requires --resume OPERATION_ID, without other actions')
    with contextlib.nullcontext() if lock_held else runtime.vm_update_installation_lock():
        authority(box, role)
        if fence: return fence_candidate(box, role, resume)
        if return_previous: return return_candidate(box, role, resume)
        observed = step(box, role, 'status', operation=resume or '')
        # A fenced runner is stopped: no agent runs on it, and its closure stays until a new root replaces it.
        failed = observed.get('failed') if (observed.get('assignment') or {}).get('stage') == 'failed' else None
        if is_runner(role) and not resume and not retire and not failed:
            import air_maintenance
            before_idle = air_maintenance.remote(box+'-'+role, 'image-idle')
            held = before_idle.get('reservation')
            # The VM journal decides about a closure of a runner replacement:
            # a pending replacement resumes, and the closure of any other has ended.
            if held and held.get('owner') == 'air' and not dry_run and not observed['pending']:
                held = air_maintenance.reopen(box+'-'+role, 'air', held)
            if held and held.get('owner') != 'air':
                return {'state':'skipped','box':box,'role':role,
                        'reason':'runner is closed for '+air_maintenance.closed_by(held)+'; resume that operation first'}
            if not before_idle['idle']:
                return {'state':'skipped','box':box,'role':role,'reason':RUNNER_BUSY,
                        'busy_processes':len(before_idle['busy_pids']), 'hold_seconds':before_idle['hold_seconds']}
        revision = inputs.revision(REPO, True)
        instance = inputs.revision(inputs.INSTANCE, True)
        # The approved commits for the check of a controller that keeps its root.
        sources = {'public_commit': revision, 'instance_commit': instance}
        pending = observed['pending']
        assignment = observed.get('assignment')
        if assignment and assignment.get('stage') in ('complete','recovered') and (
                assignment.get('configuration_drift') or assignment.get('autostart_drift') or assignment.get('runtime') != 'running'):
            raise RuntimeError('service boot assignment or runtime differs; reconcile the declared guest before updating')
        if pending and (not resume or len(pending)!=1 or pending[0]['operation_id']!=resume or pending[0]['role']!=role):
            record=pending[0]
            raise RuntimeError('incomplete service update; resume with: '+resume_command(box,record))
        if retire:
            return step(box, role, 'retire-plan' if dry_run else 'retire')
        if failed and (not is_runner(role) or resume):
            raise RuntimeError(box+'-'+role+' is fenced after operation '+failed['operation_id']+' failed; replace it with a new update without other options')
        if kind(role) in INFRASTRUCTURE and not resume and not dry_run and (
                not observed.get('installed') and not failed or needs_creation(role, observed)):
            raise RuntimeError(box+'-'+role+' has no accepted generation; no image was prepared'+
                               ('; create it on its guardian with: ansible/bin/platform-update create --box '+box+' --role ops --image OPERATION_ID'
                                if role == 'ops' else '; create it with: ansible/bin/platform-update create --box '+box+' --role '+role))
        installed = observed['installed']
        if resume:
            record = pending[0] if pending else observed.get('operation') or installed
            if not record or record['operation_id'] != resume or record['box'] != box or record['role'] != role: raise RuntimeError('resume does not select the current service operation')
            if abandon and record.get('stage') == 'abandoned':
                return {'state':'abandoned','box':box,'role':role,'operation_id':resume}
            if observed.get('operation_retired'):
                return {'state':'retired','box':box,'role':role,'operation_id':resume,'replaced':False}
            # An abandoned attempt never installed its image; it is not a completed update.
            if record.get('stage') == 'abandoned' and not abandon:
                raise RuntimeError('VM operation '+resume+' was abandoned and installed nothing; request a new update')
            if not pending and not abandon:
                vm_service_probe.verify(record['requested_configuration'].get('before'), vm_service_probe.probe(box,role), record, unfinished=False, sources=sources)
                if is_runner(role):
                    import air_maintenance
                    air_maintenance.release(box+'-'+role, resume)
                return {'state':'complete','box':box,'role':role,'image':record['image'],'replaced':False}
            work, variables = inputs.recover(record,configuration_key='service_configuration',image_key='service_image',root=ROOT,source=REPO)
            operation = resume; image = record['image']; checksum = record['inputs_sha512']
        else:
            harness=declared_harness(box,role)
            if harness and (installed or failed): require_same_harness(box+'-'+role,harness,installed or failed)
            wanted,components=configuration_identity.describe(box,role)
            current=(installed or {}).get('requested_configuration',{}).get('configuration_sha512')
            if dry_run: return {'state':'planned','box':box,'role':role,'profile':profile(role),'installed_image':installed['image'] if installed else None,
                               'engine_commit':revision,'instance_commit':instance,
                               'configuration':{'installed_sha512':current,'declared_sha512':wanted,'changed':current!=wanted},
                               'storage':{'root_gib':ROOT_GIB[kind(role)],'data_gib':DATA_GIB} if kind(role) in INFRASTRUCTURE else None}
            if image is None:
                progress('image build: starting on '+box+'-ops')
                built=images.local_action(box,profile(role),revision,'prepare',harness=harness)
                if built.get('state') not in ('candidate-built','candidate-reused'): raise RuntimeError('image preparation is incomplete')
                image=built['operation_id']
            if installed and image==installed['image'] and not rebuild:
                if current==wanted:
                    vm_service_probe.verify(installed['requested_configuration'].get('before'), vm_service_probe.probe(box,role), installed, unfinished=False, sources=sources)
                    return {'state':'complete','box':box,'role':role,'image':image,'replaced':False}
                # One kind of change: a new configuration also gets a new root, from the same image.
                progress('the image is unchanged and the configuration changed; replacing the root of '+box+'-'+role)
            progress('checking the image receipt and checksums')
            receipt=images.local_action(box,profile(role),revision,'image-receipt',image)
            vm_local_images.validate(box,image,receipt['files'])
            recipe=json.loads((REPO/'ansible/update-profiles'/(profile(role)+'.json')).read_text())
            if receipt['files']['inputs.json']['profile_sha512'] != digest(images.qualify_profile(recipe,repo=REPO,harness=harness)):
                raise RuntimeError('selected service image requires qualification with the approved guest recipe')
            catalog = Path('/var/lib/klokast/updates/discovery')
            with (catalog/'build.lock').open('a') as catalog_lock:
                try:
                    fcntl.flock(catalog_lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise RuntimeError('image preparation or cleanup is still running on this controller; retry this service update after it completes') from error
                vm_local_images.import_receipt(catalog/'builds',box,receipt)
            if failed:
                # The fenced generation stays stopped. Its frozen inputs hold the
                # probe of the last accepted generation, which used the same retained data.
                progress(box+'-'+role+' is fenced; using the evidence of its last accepted generation')
                before=failed['requested_configuration']['before']
            else:
                progress('checking the current '+box+'-'+role)
                before=vm_service_probe.probe(box,role, repair=rebuild)
                if role == 'ops':
                    import vm_control_updates
                    vm_control_updates.require_clean_instance(box, before)
            if before['workloads'].get('running'):
                raise RuntimeError('running applications require compatibility tests before replacement; no disks were allocated')
            config={k:before[k] for k in ('root_partition','accounts','source_files')}
            if failed:
                # The source root is the last accepted root, which the evidence above describes.
                # The runner closure belongs to the operation that closed the runner.
                config.update(fenced_operation=failed['requested_configuration'].get('fenced_operation') or failed['operation_id'])
            if role not in ('router','ops'):
                selected = platform_source.snapshot()['instance']['boxes'][box].get('routing-profile')
                if selected is None: raise RuntimeError('declare a routing-profile before starting a new replacement')
                selected = routing_profile.validate(selected)
                config['bootstrap_dns'] = selected['bootstrap-dns']
            if role == 'vpn-egress':
                config['routing_profile'] = selected
            if is_runner(role):
                import air_image_update
                versions=harness_catalog.frozen_versions(receipt['files']['inputs.json'])
                progress('checking that the image has the latest '+harness_catalog.names_text(versions)+' release')
                if failed:
                    # The runner is stopped. The failed candidate used the retained home last,
                    # so its frozen versions are the oldest tools that the new image may have.
                    config['fenced_versions']={name:[version] for name,version in
                                               harness_catalog.recorded_versions(failed['requested_configuration']).items()}
                air_image_update.require_current(box+'-'+role,versions,installed=config.get('fenced_versions'))
                config.update({name+'_version':version for name,version in versions.items()})
            release = receipt['files']['release-evidence.json']
            if kind(role) in INFRASTRUCTURE:
                from platform_updates import no_application_release
                candidate=receipt['files']['candidate.json'];boot=candidate['boot_test']
                no_application_release(receipt['files']['inputs.json'],candidate,boot.get('openrc_test',{}))
            config.update(box=box,role=role,image=image,before=before,engine_commit=revision,instance_commit=instance,
                          configuration_sha512=wanted,configuration_components=components,
                          image_evidence={'kernel_release':release['kernel_release'],'packages_sha512':digest(release['packages'])})
            variables={'service_configuration':config,'service_image':image,'service_receipt':receipt}
            if kind(role) in INFRASTRUCTURE:
                import vm_control_updates
                config.update(vm_control_updates.configuration(box,role,before))
                if is_runner(role):
                    variables['vpn_network']=vm_control_updates.network_configuration(box+'-'+role,config['infrastructure_creation'])
                if role=='ops':
                    variables['ops_instance_repo_url']=inputs.run(['git','-C',inputs.INSTANCE,'remote','get-url','origin'])
                    # The finalizer clones both commits before the first boot; see doc/controller.md#controller-source.
                    config['controller_source']={'public_commit':revision,'instance_commit':instance,
                                                 'instance_origin':variables['ops_instance_repo_url']}
            if role == 'router':
                router, values = vm_router_updates.configuration(box,before,observed,receipt['files']['inputs.json'])
                config.update(router)
                component = receipt['files']['inputs.json']['tailscale']
                config['image_evidence'].update(tailscale_version=component['version'],
                    tailscale_sha512=component['tailscale_sha512'],tailscaled_sha512=component['tailscaled_sha512'])
                variables['router_verification'] = values
            if role == 'vpn-egress':
                snapshot = platform_source.snapshot()
                topology = model.load_topology(repo_root=REPO)
                declared = model.registry_box_configs(snapshot['rendered']['projection']['registry'], topology)[box]
                # A replacement must work while the gateway is down, so it never downloads.
                values = vpn_egress_provisioning.prepare_configuration(box, declared, topology, selected, offline=True)
                values.update(vpn_egress_uid=before['accounts']['vpn-egress'][0],
                              vpn_egress_gid=before['accounts']['vpn-egress'][1])
                config['vpn_creation'] = vpn_egress_provisioning.creation_config(box, topology, selected)
                config['vpn_service'] = vpn_egress_provisioning.replacement_service(values, repo=REPO)
                # The finalizer copies Mihomo from the old root: refuse before any disk changes.
                if before.get('mihomo_sha512') != config['vpn_service']['mihomo_sha512']:
                    raise RuntimeError(box+'-vpn-egress runs another Mihomo build than the pinned one; no disks were allocated; '
                                       'converge it first with: ansible/bin/platform-vpn-egress configure --box '+box)
                current = snapshot['rendered']['projection']
                view = dict(registry=current['registry'], registry_sha512=current['registry_sha512'],
                    registry_path=str(platform_source.INSTANCE/'klokast-instance.json'),
                    installed_routing_profiles=vpn_routing_runtime.installed_profiles(current['registry']),
                    installed_air_bootstrap=vpn_routing_runtime.installed_air_bootstrap(current['registry']))
                view['installed_routing_profiles'][box] = selected
                variables.update(vpn_runtime=values, vpn_network=view)
            if before_change: before_change()
            progress('freezing the replacement inputs')
            work,checksum=inputs.freeze(REPO,variables,configuration_key='service_configuration',root=ROOT)
            if 'controller_source' in config:
                vm_control_updates.source_archive(work,revision,instance)
            operation=secrets.token_hex(12)
            # A lost prepare response must leave the exact resume command locally.
            inputs.save(work/'operation.json', {'box':box,'role':role,'operation_id':operation,'inputs_sha512':checksum})
        if dry_run: return {'state':'planned','box':box,'role':role,'resume':operation,'image':image}
        if operation_started:
            operation_started(operation, work, observed)
        try:
            result = finish_frozen(box, role, work, variables, observed, operation, image, checksum,
                                   resume=resume, abandon=abandon)
        except RuntimeError as error:
            raise RuntimeError(str(error)+failed_images(box, role, operation)) from error
        if result.get('state') == 'complete' and result.get('replaced'):
            after_replacement(box, role, result)
        return result


# The roles that can be created on a box without one (doc/platform-updates.md#vm-creation).
CREATION_ROLES = ('ops', 'air')
# The numeric accounts of a new controller or runner; the finalizer refuses others
# (CREATION_ACCOUNTS in vm_control_personalize.py).
CREATION_ACCOUNTS = {'ops': {'neo': [1000, 1000], 'smith': [1002, 1002], 'minion': [1003, 1003]},
                     'air': {'neo': [1000, 1000], 'agent': [1004, 1004]}}


def declared_harness(box, role):
    """The one harness of the image of a runner; None for another VM."""
    if not is_runner(role):
        return None
    from vm_control_configuration import declared_runner
    return declared_runner(box + '-' + role)['harness']


def require_same_harness(name, harness, generation):
    """Refuse a new harness for the runner NAME: its first boot would delete the state of the old one."""
    recorded = harness_catalog.recorded_versions(generation['requested_configuration'])
    if harness not in recorded:
        raise RuntimeError('the Instance declares the harness ' + harness + ' for ' + name + ', and the machine has ' +
                           (', '.join(recorded) or 'no recorded harness') + '. A runner keeps its harness: declare ' +
                           (' or '.join(recorded) or 'the harness of the machine') + ' again, and add another runner for ' +
                           harness + ' (doc/airunner.md#harness-catalog)')


def needs_creation(role, observed):
    """True for a runner of which dom0 never accepted a generation; OBSERVED is its dom0 status.

    A failed creation selects no generation, so the next request creates the runner again.
    """
    failed = observed.get('failed')
    return is_runner(role) and not observed.get('installed') and not observed.get('pending') and (
        not observed.get('assignment') or bool(failed) and failed['requested_configuration'].get('creation') is True)


def create(box, role, *, image=None, dry_run=False, lock_held=False, operation_started=None, before_change=None):
    """Create the first generation of ROLE on BOX.

    The guardian of BOX creates its controller from IMAGE, a qualified image on
    its dom0: the receipt comes from the catalog of the guardian, which holds
    the receipts of the images that it installed on BOX. The owner of BOX
    creates its runners and prepares the image like an update.
    A resume or an abandon uses execute(); see doc/platform-updates.md#vm-creation.
    """
    if kind(role) not in CREATION_ROLES:
        raise RuntimeError('a creation is supported only for ' + ', '.join(CREATION_ROLES))
    runner = is_runner(role)
    if not runner and not vm_local_images.OP.fullmatch(image or ''):
        raise RuntimeError('a creation requires --image OPERATION_ID of a qualified ' + profile(role) + ' image on ' + box + '-dom0')
    with contextlib.nullcontext() if lock_held else runtime.vm_update_installation_lock():
        authority(box, role)
        observed = step(box, role, 'status')
        if observed['pending']:
            raise RuntimeError('incomplete service update; resume with: ' + resume_command(box, observed['pending'][0]))
        assignment = observed.get('assignment')
        failed = observed.get('failed') if (assignment or {}).get('stage') == 'failed' else None
        if observed.get('installed') or (assignment and not (failed and failed['requested_configuration'].get('creation'))):
            raise RuntimeError(box + '-' + role + ' has an accepted generation; replace it with: '
                               'ansible/bin/platform-update update --box ' + box + ' --role ' + role)
        revision = inputs.revision(REPO, True)
        instance = inputs.revision(inputs.INSTANCE, True)
        if dry_run and runner:
            return {'state': 'planned', 'box': box, 'role': role, 'profile': profile(role), 'creation': True,
                    'engine_commit': revision, 'instance_commit': instance}
        catalog = Path('/var/lib/klokast/updates/discovery')
        harness = declared_harness(box, role)
        if runner:
            if image is None:
                progress('image build: starting on ' + box + '-ops')
                built = images.local_action(box, profile(role), revision, 'prepare', harness=harness)
                if built.get('state') not in ('candidate-built', 'candidate-reused'):
                    raise RuntimeError('image preparation is incomplete')
                image = built['operation_id']
            receipt = images.local_action(box, profile(role), revision, 'image-receipt', image)
        else:
            receipt = vm_local_images.export_receipt(catalog / 'builds', box, image)
        vm_local_images.validate(box, image, receipt['files'])
        if receipt['files']['inputs.json']['profile'] != profile(role):
            raise RuntimeError('image ' + image + ' is not a ' + profile(role) + ' image')
        recipe = json.loads((REPO/'ansible/update-profiles'/(profile(role)+'.json')).read_text())
        if receipt['files']['inputs.json']['profile_sha512'] != digest(images.qualify_profile(recipe, repo=REPO, harness=harness)):
            raise RuntimeError('selected service image requires qualification with the approved guest recipe')
        from platform_updates import no_application_release
        candidate = receipt['files']['candidate.json']; boot = candidate['boot_test']
        no_application_release(receipt['files']['inputs.json'], candidate, boot.get('openrc_test', {}))
        wanted, components = configuration_identity.describe(box, role)
        release = receipt['files']['release-evidence.json']
        import vm_control_updates
        config = {'box': box, 'role': role, 'image': image, 'creation': True, 'engine_commit': revision,
                  'instance_commit': instance, 'configuration_sha512': wanted, 'configuration_components': components,
                  'root_partition': '', 'source_files': {}, 'accounts': CREATION_ACCOUNTS[kind(role)],
                  'image_evidence': {'kernel_release': release['kernel_release'], 'packages_sha512': digest(release['packages'])},
                  **vm_control_updates.creation_configuration(box, role, CREATION_ACCOUNTS[kind(role)])}
        variables = {'service_configuration': config, 'service_image': image, 'service_receipt': receipt}
        if runner:
            import air_image_update
            versions = harness_catalog.frozen_versions(receipt['files']['inputs.json'])
            # A new runner has no installed harness that the image could downgrade.
            air_image_update.require_current(box + '-' + role, versions, installed={})
            config.update({name + '_version': version for name, version in versions.items()})
            variables['vpn_network'] = vm_control_updates.network_configuration(box + '-' + role, config['infrastructure_creation'])
        else:
            variables['ops_instance_repo_url'] = inputs.run(['git', '-C', inputs.INSTANCE, 'remote', 'get-url', 'origin'])
            config['controller_source'] = {'public_commit': revision, 'instance_commit': instance,
                                           'instance_origin': variables['ops_instance_repo_url']}
        if dry_run:
            return {'state': 'planned', 'box': box, 'role': role, 'image': image, 'creation': True,
                    'engine_commit': revision, 'instance_commit': instance, 'configuration_sha512': wanted}
        if before_change: before_change()
        progress('freezing the creation inputs')
        work, checksum = inputs.freeze(REPO, variables, configuration_key='service_configuration', root=ROOT)
        if 'controller_source' in config:
            vm_control_updates.source_archive(work, revision, instance)
        operation = secrets.token_hex(12)
        inputs.save(work/'operation.json', {'box': box, 'role': role, 'operation_id': operation, 'inputs_sha512': checksum})
        if operation_started:
            operation_started(operation, work, observed)
        try:
            result = finish_frozen(box, role, work, variables, observed, operation, image, checksum)
        except RuntimeError as error:
            raise RuntimeError(str(error) + failed_images(box, role, operation)) from error
        if result.get('state') == 'complete' and result.get('replaced'):
            after_replacement(box, role, result)
        return result


def remove(box, role):
    """Delete the VM of a runner that the Instance no longer declares; see doc/platform-updates.md#runner-removal.

    The caller holds the VM update installation lock.
    """
    progress('deleting the VM ' + box + '-' + role + ' and its disks')
    result = step(box, role, 'remove')
    # No later update of this runner deletes its frozen inputs.
    result['snapshots'] = superseded_snapshots(box, role)
    return result


def after_replacement(box, role, result):
    """Delete what an accepted replacement supersedes: the older roots, their images and the frozen inputs."""
    result['retirement'] = retire_older(box, role)
    if result['retirement']['state'] == 'complete':
        result['images'] = superseded_images(box, role)
    result['snapshots'] = superseded_snapshots(box, role)


def superseded_snapshots(box, role, root=ROOT):
    """Delete the frozen inputs of every operation of BOX-ROLE on this controller.

    Only a pending operation resumes from its snapshot, and an accepted
    replacement leaves none: a new update refuses while one is pending. The
    caller holds the VM update installation lock, so no other operation of
    BOX-ROLE freezes inputs now. The logs stay for the log retention
    (ansible/ansible.md#log-retention). A failed deletion does not undo the
    accepted replacement; the next accepted replacement deletes them again.
    """
    removed = []
    try:
        for work in sorted(root.iterdir()) if root.is_dir() else ():
            if work.is_symlink() or not work.is_dir() or not re.fullmatch('[0-9a-f]{24}', work.name):
                continue
            owner = work/'operation.json'
            if owner.is_symlink() or not owner.is_file():
                continue
            value = json.loads(owner.read_text())
            if (value.get('box'), value.get('role')) != (box, role):
                continue
            for item in sorted(work.iterdir()):
                if item.name.endswith('.log') and item.is_file() and not item.is_symlink():
                    continue
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink()
            removed.append(work.name)
    except (OSError, ValueError) as error:
        print('VM update: the frozen inputs of the older '+box+'-'+role+' operations in '+str(root)+
              ' were not all deleted: '+str(error)+'; the next accepted replacement of '+box+'-'+role+
              ' deletes them', file=sys.stderr)
        return {'state': 'deferred', 'error': str(error), 'removed': removed}
    return {'state': 'complete', 'removed': removed}


def failed_images(box, role, operation):
    """After dom0 fenced this runner operation, delete its image at once. Return a note for the error."""
    if not is_runner(role): return ''
    try:
        assignment = step(box, role, 'status').get('assignment') or {}
        if assignment.get('operation_id') != operation or assignment.get('stage') != 'failed': return ''
        deleted = delete_unused_images(box, role, 'failed')
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return ('; the deletion of the failed image also failed: '+str(error)+'; delete it with: ansible/bin/platform-update '
                'update --box '+box+' --role '+role+' --resume '+operation+' --fence')
    return '; deleted images: '+(', '.join(deleted['removed_images']) or 'none')+'; kept image '+deleted['kept_image']


def superseded_images(box, role):
    """After an accepted replacement deleted the older roots, delete their images.

    Unused images fill the dom0 image storage and block later builds. Only the
    image of the accepted root stays. A failed deletion does not undo the
    accepted replacement; it is reported with its native error.
    """
    try:
        deleted = delete_unused_images(box, role, 'superseded')
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        keep = None
        try: keep = accepted_image(step(box, role, 'status'))
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError): pass
        command = 'ansible/bin/platform-update cleanup --box '+box+' --profile '+profile(role)+' --keep-image '+(keep or 'IMAGE')
        print('VM update: the images of the older '+box+'-'+role+' roots were not deleted: '+str(error)+
              '; delete them on '+box+'-ops with: '+command, file=sys.stderr)
        return {'state': 'deferred', 'error': str(error), 'retry': command}
    return dict(deleted, state='complete')


def retire_older(box, role):
    """Delete the roots that an accepted replacement supersedes.

    An accepted generation is never rolled back to an older root; a defective
    root is rebuilt. A failed deletion does not undo the accepted replacement.
    """
    progress('deleting the older roots of '+box+'-'+role)
    command = 'ansible/bin/platform-update update --box '+box+' --role '+role+' --retire-older'
    try:
        result = step(box, role, 'retire')
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        print('VM update: older roots of '+box+'-'+role+' were not deleted: '+str(error)+
              '; delete them with: '+command, file=sys.stderr)
        return {'state': 'deferred', 'error': str(error), 'retry': command}
    return {'state': result['state'], 'removed_disks': result['removed_disks']}


def frozen_cause(returncode, output):
    """Return the native error of the frozen worker from the end of its OUTPUT.

    vm-service-resume prints its error last. A worker that ended in another way has no such
    line: then its last lines name the cause.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith('vm-service-resume: '):
            return command_failure.redact(' | '.join(lines[index:]).removeprefix('vm-service-resume: '))
    return command_failure.detail(subprocess.CompletedProcess('vm-service-resume', returncode, stdout=output, stderr=''))


def finish_frozen(box, role, work, variables, observed, operation, image, checksum, *, resume=None, abandon=False):
    """Start a clean interpreter so every dependency comes from the verified snapshot."""
    request = {'box': box, 'role': role, 'operation': operation, 'image': image,
               'inputs_sha512': checksum, 'resume': resume, 'abandon': abandon,
               'observed': observed, 'requested_configuration': variables['service_configuration']}
    with (work/'execution.log').open('a+b') as log:
        os.chmod(log.name, 0o600)
        start = log.tell()
        log.write(('\nVM update attempt: ' + operation + '\n').encode())
        log.flush()
        result = subprocess.run([sys.executable, '-I', str(work/'public/ansible/bin/vm-service-resume')],
                                input=json.dumps(request), text=True, stdout=log, stderr=subprocess.STDOUT,
                                cwd=work/'public', timeout=10800)
        end = log.seek(0, os.SEEK_END)
        log.seek(max(start, end - 65536))
        tail = log.read().decode('utf-8', errors='replace')
    if result.returncode:
        resume_hint = '; resume with: '+resume_command(box, {'role': role, 'operation_id': operation})
        raise RuntimeError('frozen service execution failed: '+frozen_cause(result.returncode, tail).replace(resume_hint, '')+
                           '; inspect '+str(work/'execution.log')+resume_hint)
    return json.loads(tail.strip().splitlines()[-1])
