"""One controller flow for qualified shared, VPN and router VM replacement."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import subprocess

import infrastructure_images as images
import vm_configuration_identity as configuration_identity
import ops_replacement_inputs as inputs
import platform_resource_runtime as runtime
import platform_source
import vm_local_images
import vm_service_probe
import dmz_provisioning
import routing_profile
import platform_vpn_egress
import vpn_routing_runtime
import sys
import vpn_egress_provisioning
import platform_resource_model as model
import vm_router_updates
from platform_maintenance import progress
from platform_updates import digest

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
    if role != 'air': raise RuntimeError('only a runner candidate can be fenced; see the lifecycle rules in doc/architecture.md')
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


def delete_unused_images(box, role, kind):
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
    progress('deleting the images of the '+kind+' '+box+'-'+role+' roots; keeping '+keep)
    outcome = images.local_action(box, profile(role), inputs.revision(REPO, True), 'cleanup', keep)
    if 'error' in outcome:
        raise RuntimeError('the deletion of the '+kind+' '+box+'-'+role+' images failed: '+outcome['error']+'; log: '+str(outcome.get('log')))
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
    result = execute(box, role, resume=operation, lock_held=True, abandon=True)
    if result.get('state') != 'abandoned':
        raise RuntimeError('VM operation '+operation+' could not be abandoned: '+str(result.get('state')))
    if role == 'air':
        import air_maintenance
        # No VM operation is pending now, so a runner closure of a replacement has ended.
        air_maintenance.reopen(box, 'air', air_maintenance.remote(box, 'status').get('reservation'))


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


def execute(box, role, *, image=None, resume=None, dry_run=False, lock_held=False, abandon=False, fence=False, return_previous=False, rebuild=False, retire=False, discard_root_data=False, migrate_root_data=False, operation_started=None, before_change=None):
    # before_change runs just before the first change of the VM; it can stop a requested job there.
    if migrate_root_data and (role not in ('ops','air') or resume or retire or abandon):
        raise RuntimeError('--migrate-root-data requires a new ops or air replacement')
    if (rebuild or retire) and role not in ROLES:
        raise RuntimeError('rebuild and generation retirement require a supported service role')
    if discard_root_data and (role not in dmz_provisioning.ROLES or resume or retire or abandon):
        raise RuntimeError('--discard-root-data requires a new BAK, DMZ or IoT replacement; resume reads its recorded decision')
    if rebuild and (resume or retire):
        raise RuntimeError('rebuild cannot accompany resume or retirement')
    if fence and (not resume or abandon or dry_run or retire):
        raise RuntimeError('--fence requires --resume OPERATION_ID, without other actions')
    if return_previous and (not resume or abandon or fence or dry_run or retire):
        raise RuntimeError('--return-previous requires --resume OPERATION_ID, without other actions')
    with contextlib.nullcontext() if lock_held else runtime.vm_update_installation_lock():
        intended = authority(box, role)
        if intended == 'stopped': return {'state':'skipped','box':box,'role':role,'reason':'declared stopped'}
        if fence: return fence_candidate(box, role, resume)
        if return_previous: return return_candidate(box, role, resume)
        observed = step(box, role, 'status', operation=resume or '')
        # A fenced runner is stopped: no agent runs on it, and its closure stays until a new root replaces it.
        failed = observed.get('failed') if (observed.get('assignment') or {}).get('stage') == 'failed' else None
        if role == 'air' and not resume and not retire and not failed:
            import air_maintenance
            before_idle = air_maintenance.remote(box, 'image-idle')
            held = before_idle.get('reservation')
            # The VM journal decides about a closure of a runner replacement:
            # a pending replacement resumes, and the closure of any other has ended.
            if held and held.get('owner') == 'air' and not dry_run and not observed['pending']:
                held = air_maintenance.reopen(box, 'air', held)
            if held and held.get('owner') != 'air':
                return {'state':'skipped','box':box,'role':role,
                        'reason':'runner is closed for '+air_maintenance.closed_by(held)+'; resume that operation first'}
            if not before_idle['idle']:
                return {'state':'skipped','box':box,'role':role,'reason':RUNNER_BUSY,
                        'busy_processes':len(before_idle['busy_pids']), 'hold_seconds':before_idle['hold_seconds']}
        revision = inputs.revision(REPO, True)
        instance = inputs.revision(inputs.INSTANCE, True)
        pending = observed['pending']
        assignment = observed.get('assignment')
        if assignment and assignment.get('stage') in ('complete','adopted','recovered') and (
                assignment.get('configuration_drift') or assignment.get('autostart_drift') or assignment.get('runtime') != 'running'):
            raise RuntimeError('service boot assignment or runtime differs; reconcile the declared guest before updating')
        if pending and (not resume or len(pending)!=1 or pending[0]['operation_id']!=resume or pending[0]['role']!=role):
            record=pending[0]
            raise RuntimeError('incomplete service update; resume with: '+resume_command(box,record))
        if retire:
            return step(box, role, 'retire-plan' if dry_run else 'retire')
        if role in dmz_provisioning.ROLES and observed.get('creation') and not observed['creation'].get('service') and not observed.get('installed'):
            raise RuntimeError('initial shared guest acceptance is incomplete; resume with: ansible/bin/platform-update provision --box '+box+' --role '+role)
        if failed and (role != 'air' or resume or migrate_root_data or discard_root_data):
            raise RuntimeError(box+'-'+role+' is fenced after operation '+failed['operation_id']+' failed; replace it with a new update without other options')
        if role in ('ops','air') and not resume and not dry_run and not observed.get('installed') and not migrate_root_data and not failed:
            raise RuntimeError('first infrastructure transition requires --migrate-root-data; no image was prepared')
        if role == 'ops' and migrate_root_data and not dry_run:
            import vm_control_updates
            if observed.get('installed'):
                raise RuntimeError('controller state is already retained; omit --migrate-root-data')
            if not observed.get('assignment'):
                vm_control_updates.grow_data(box, repo=REPO)
                observed = step(box, role, 'status')
        installed = observed['installed']
        if role in dmz_provisioning.ROLES and not resume and not installed and not assignment and observed.get('present') is False:
            if discard_root_data:raise RuntimeError('--discard-root-data requires an existing source root')
            if before_change: before_change()
            return dmz_provisioning.provision(box,repo=REPO,role=role,dry_run=dry_run,lock_held=True,image=image)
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
                vm_service_probe.verify(record['requested_configuration']['before'], vm_service_probe.probe(box,role), record, unfinished=False)
                if role == 'air':
                    import air_maintenance
                    air_maintenance.release(box, resume)
                return {'state':'complete','box':box,'role':role,'image':record['image'],'replaced':False}
            work, variables = inputs.recover(record,configuration_key='service_configuration',image_key='service_image',root=ROOT)
            operation = resume; image = record['image']; checksum = record['inputs_sha256']
        else:
            wanted,components=configuration_identity.describe(box,role)
            current=(installed or {}).get('requested_configuration',{}).get('configuration_sha256')
            if dry_run: return {'state':'planned','box':box,'role':role,'profile':profile(role),'installed_image':installed['image'] if installed else None,
                               'engine_commit':revision,'instance_commit':instance,
                               'configuration':{'installed_sha256':current,'declared_sha256':wanted,'changed':current!=wanted},
                               'storage':{'source_disks':(observed.get('assignment') or {}).get('disks',{}),
                                          'root_gib':8,'data_policy':'reuse existing; allocate 50 GiB only when absent',
                                          'discard_root_data':discard_root_data} if role in dmz_provisioning.ROLES else
                               {'root_gib':100 if role=='ops' else 50,'data_gib':50,
                                'migrate_root_data':migrate_root_data,
                                'source':observed.get('infrastructure_source')} if role in ('ops','air') else None}
            if image is None:
                progress('image build: starting on '+box+'-ops')
                built=images.local_action(box,profile(role),revision,'prepare')
                if built.get('state') not in ('candidate-built','candidate-reused'): raise RuntimeError('image preparation is incomplete')
                image=built['operation_id']
            if installed and image==installed['image'] and not rebuild and not discard_root_data and not migrate_root_data:
                if current==wanted:
                    vm_service_probe.verify(installed['requested_configuration']['before'], vm_service_probe.probe(box,role), installed, unfinished=False)
                    return {'state':'complete','box':box,'role':role,'image':image,'replaced':False}
                # One kind of change: a new configuration also gets a new root, from the same image.
                progress('the image is unchanged and the configuration changed; replacing the root of '+box+'-'+role)
            progress('checking the image receipt and checksums')
            receipt=images.local_action(box,profile(role),revision,'image-receipt',image)
            vm_local_images.validate(box,image,receipt['files'])
            recipe=json.loads((REPO/'ansible/update-profiles'/(profile(role)+'.json')).read_text())
            if receipt['files']['inputs.json']['profile_sha256'] != digest(images.qualify_profile(recipe,repo=REPO)):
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
                before=vm_service_probe.probe(box,role, repair=rebuild or discard_root_data)
            if before['workloads'].get('running'):
                raise RuntimeError('running applications require compatibility tests before replacement; no disks were allocated')
            if role in dmz_provisioning.ROLES:
                if before.get('application_writers'):
                    raise RuntimeError('application writers block shared guest replacement; no disks were allocated')
                if not before.get('persistent_storage') and not discard_root_data:
                    raise RuntimeError('first BAK, DMZ or IoT transition requires explicit --discard-root-data; nightly cannot discard data')
                if before.get('persistent_storage') and discard_root_data:
                    raise RuntimeError('shared guest already uses persistent storage; omit --discard-root-data')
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
            if role=='air':
                import air_image_update
                frozen=receipt['files']['inputs.json']
                claude=frozen.get('claude',{}).get('version')
                progress('checking that the image has the latest Codex and Claude Code releases')
                if failed:
                    # The runner is stopped. The failed candidate used the retained home last,
                    # so its frozen versions are the oldest tools that the new image may have.
                    recorded=failed['requested_configuration']
                    config['fenced_versions']={'codex':[recorded['codex_version']] if recorded.get('codex_version') else [],
                                               'claude':[recorded['claude_version']] if recorded.get('claude_version') else []}
                air_image_update.require_current(box,frozen['codex']['version'],claude,installed=config.get('fenced_versions'))
                config['codex_version']=frozen['codex']['version']
                if claude:config['claude_version']=claude
            release = receipt['files']['release-evidence.json']
            if role in ('ops','air'):
                from platform_updates import no_application_release
                candidate=receipt['files']['candidate.json'];boot=candidate['boot_test']
                no_application_release(receipt['files']['inputs.json'],candidate,boot.get('openrc_test',{}),
                    boot.get('personalized_test',{}),require_infrastructure_storage=True)
            config.update(box=box,role=role,image=image,before=before,engine_commit=revision,instance_commit=instance,
                          configuration_sha256=wanted,configuration_components=components,
                          image_evidence={'kernel_release':release['kernel_release'],'packages_sha256':digest(release['packages'])})
            variables={'service_configuration':config,'service_image':image,'service_receipt':receipt}
            if role in ('ops','air'):
                import vm_control_updates
                config.update(vm_control_updates.configuration(box,role,before,observed,
                    migrate=migrate_root_data))
                if role=='air':
                    variables['vpn_network']=vm_control_updates.network_configuration(box,config['infrastructure_creation'])
                if role=='ops':
                    variables['ops_instance_repo_url']=inputs.run(['git','-C',inputs.INSTANCE,'remote','get-url','origin'])
            if role == 'router':
                router, values = vm_router_updates.configuration(box,before,observed,receipt['files']['inputs.json'])
                config.update(router)
                component = receipt['files']['inputs.json']['tailscale']
                config['image_evidence'].update(tailscale_version=component['version'],
                    tailscale_sha256=component['tailscale_sha256'],tailscaled_sha256=component['tailscaled_sha256'])
                variables['router_verification'] = values
            if role in dmz_provisioning.ROLES:
                public, values=dmz_provisioning.configuration(box,repo=REPO,role=role)
                config.update({role+'_creation':public,'discard_root_data':discard_root_data})
                variables[role+'_runtime']=values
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
                if before.get('mihomo_sha256') != config['vpn_service']['mihomo_sha256']:
                    raise RuntimeError(box+'-vpn-egress runs another Mihomo build than the pinned one; no disks were allocated; '
                                       'converge it first with: ansible/bin/platform-vpn-egress configure --box '+box)
                current = snapshot['rendered']['projection']
                view = dict(registry=current['registry'], registry_sha256=current['registry_sha256'],
                    registry_path=str(platform_source.INSTANCE/'klokast-instance.json'),
                    installed_routing_profiles=vpn_routing_runtime.installed_profiles(current['registry']),
                    installed_air_bootstrap=vpn_routing_runtime.installed_air_bootstrap(current['registry']))
                view['installed_routing_profiles'][box] = selected
                variables.update(vpn_runtime=values, vpn_network=view)
            if before_change: before_change()
            progress('freezing the replacement inputs')
            work,checksum=inputs.freeze(REPO,variables,configuration_key='service_configuration',root=ROOT)
            operation=secrets.token_hex(12)
            # A lost prepare response must leave the exact resume command locally.
            inputs.save(work/'operation.json', {'box':box,'role':role,'operation_id':operation,'inputs_sha256':checksum})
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


def after_replacement(box, role, result):
    """Delete what an accepted replacement supersedes: the older roots and their images."""
    result['retirement'] = retire_older(box, role)
    if result['retirement']['state'] == 'complete':
        result['images'] = superseded_images(box, role)


def failed_images(box, role, operation):
    """After dom0 fenced this runner operation, delete its image at once. Return a note for the error."""
    if role != 'air': return ''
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


def finish_frozen(box, role, work, variables, observed, operation, image, checksum, *, resume=None, abandon=False):
    """Start a clean interpreter so every dependency comes from the verified snapshot."""
    request = {'box': box, 'role': role, 'operation': operation, 'image': image,
               'inputs_sha256': checksum, 'resume': resume, 'abandon': abandon,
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
        if variables['service_configuration'].get(role+'_initial'):
            raise RuntimeError('frozen shared guest creation failed; inspect '+str(work/'execution.log')+'; resume with: ansible/bin/platform-update provision --box '+box+' --role '+role)
        raise RuntimeError('frozen service execution failed; inspect '+str(work/'execution.log')+
                           '; resume with: ansible/bin/platform-update update --box '+box+' --role '+role+' --resume '+operation)
    return json.loads(tail.strip().splitlines()[-1])
