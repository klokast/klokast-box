"""Advance one service operation using only its verified frozen source."""
import json
import os
import subprocess
import sys
import time

import command_failure
import harness_catalog
import platform_source
from platform_maintenance import progress
import vm_service_probe
import vm_service_runtime as service
import vpn_egress_provisioning
import vpn_routing_runtime
import vm_router_updates


def reconcile_vpn_network(box, work, view):
    """Use the frozen Ansible roles and collection settings during resume too."""
    previous = os.environ.get('ANSIBLE_CONFIG')
    os.environ['ANSIBLE_CONFIG'] = str(work/'public/ansible/ansible.cfg')
    try:
        vpn_egress_provisioning.network(box, view, repo=work/'public', inventory=work/'inventory/hosts.json')
    finally:
        if previous is None:
            os.environ.pop('ANSIBLE_CONFIG', None)
        else:
            os.environ['ANSIBLE_CONFIG'] = previous


def release_runner(name, operation):
    """Release AIR maintenance and report a tmux workspace that did not return."""
    import air_maintenance
    result=air_maintenance.release(name,operation)
    if result.get('workspace','restored')=='restored': return {}
    print('AIR update: '+name+' tmux workspace '+result['workspace']+
          '; native histories are retained: '+harness_catalog.resume_text(),file=sys.stderr)
    return {'workspace':result['workspace']}


def history(state):
    """Report a history write that failed. The history is evidence, so the replacement stays accepted."""
    return {'warnings':[state['history_warning']]} if state.get('history_warning') else {}


BOOTED = ('starting', 'booted', 'tested')


def fence_failed(box, role, operation, options, creation=False):
    """Fence a booted runner candidate after a failure. Return the note for the error."""
    try:
        assignment = service.step(box, role, 'status', operation=operation).get('assignment') or {}
        if assignment.get('operation_id') != operation or assignment.get('stage') not in BOOTED + ('failed',):
            return None
        if assignment['stage'] != 'failed':
            progress('fencing the candidate '+box+'-'+role+': it did not pass its checks')
            service.step(box, role, 'fence', **options)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        return ('; the fence step also failed: '+str(error)+'; fence it with: ansible/bin/platform-update update --box '+
                box+' --role '+role+' --resume '+operation+' --fence')
    if creation:
        return ('; the new runner is stopped, and nothing was accepted. A new request creates it again: kk update '+box+'-'+role+
                '; delete it with: kk air remove '+box+'-'+role)
    return ('; the candidate is fenced: the runner is stopped on its last accepted root, and the failed candidate root is deleted. '
            'A new update creates a new root from current inputs: '
            'ansible/bin/platform-update update --box '+box+' --role '+role)


# Stages of a gateway window that dom0 has not ended yet.
WINDOW = ('armed', 'stopping', 'stopped', 'starting', 'recovering')


def observe(box, role, operation, journal, done):
    """Wait for a dom0 status of the operation whose stage done() accepts; return the status.

    While no gateway serves, this controller has no Tailnet path to dom0. Dom0
    ends a gateway window by its deadline: the candidate serves, or dom0
    returns to the old gateway. See doc/vpn-egress.md#gateway-replacement.
    """
    limit = time.monotonic() + max(0, journal['deadline'] - time.time()) + journal['recovery_seconds'] + 300
    while True:
        try:
            observed = service.step(box, role, 'status', operation=operation)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
            if time.monotonic() >= limit:
                raise RuntimeError(box+'-dom0 stayed unreachable after the deadline of the gateway window: '+str(error)) from error
            time.sleep(15)
            continue
        assignment = observed.get('assignment') or {}
        if assignment.get('operation_id') != operation:
            raise RuntimeError('the active '+role+' operation of '+box+'-dom0 changed during the gateway window')
        if done(assignment.get('stage')):
            return observed
        if time.monotonic() >= limit:
            raise RuntimeError('the gateway window did not end by its deadline; it is at the stage '+str(assignment.get('stage')))
        time.sleep(15)


def await_window(box, role, operation, journal):
    """Wait until the dom0 job of the window boots the candidate."""
    observed = observe(box, role, operation, journal, lambda stage: stage not in WINDOW)
    if observed['assignment']['stage'] != 'booted':
        raise RuntimeError((observed.get('operation') or {}).get('window_error') or
                           'the gateway window ended at the stage '+observed['assignment']['stage'])


def close_gateway(box, role, operation, options, journal):
    """Close a failed gateway operation on the previous root; return the note for the error.

    Dom0 returns a candidate that does not serve at the deadline; this
    controller then reaches dom0 again.
    """
    observed = observe(box, role, operation, journal, lambda stage: stage not in WINDOW)
    stage = observed['assignment']['stage']
    if stage in ('booted', 'tested'):
        progress('returning '+box+'-'+role+' to its previous root')
        service.step(box, role, 'return', **options)
    elif stage == 'recovered':
        service.step(box, role, 'abandon', **options)
    else:
        raise RuntimeError('the operation is at the stage '+stage+'; inspect it')
    return ('; '+box+'-'+role+' runs its previous root again, and the operation is closed. '
            'A new update creates a new root from current inputs: ansible/bin/platform-update update --box '+box+' --role '+role)


ADVANCING = {'armed': 'stopping {}', 'fenced': 'stopping {}', 'stopped': 'booting the replacement {}',
             'checkpointed': 'booting the replacement {}', 'starting': 'booting the replacement {}'}


def enrollment_key(box, role):
    """Mint the one-use Tailscale key of a created controller or runner with the controller broker.

    A Tailnet device with the name of the new VM makes the enrollment
    take another name: refuse it before a key exists.
    """
    name = box + '-' + role
    status = subprocess.run(['tailscale', 'status', '--json'], capture_output=True, text=True, timeout=60)
    if status.returncode:
        raise RuntimeError('tailscale status failed on this controller: ' + (status.stderr or status.stdout).strip()[-500:])
    peers = (json.loads(status.stdout).get('Peer') or {}).values()
    if any(peer.get('HostName') == name for peer in peers):
        raise RuntimeError('the Tailnet already has a device named ' + name + '; delete that device in the Tailscale '
                           'admin console before the creation enrolls ' + name)
    broker, tag = ('ts-authkey-airunner', 'tag:airunner') if service.is_runner(role) else ('ts-authkey-ops', 'tag:ops')
    minted = subprocess.run(['sudo', '-n', '/usr/local/sbin/' + broker, '--hostname', name, '--tags', tag],
                            capture_output=True, text=True, timeout=120)
    if minted.returncode:
        raise RuntimeError(broker + ' failed on this controller: ' +
                           command_failure.redact(minted.stderr.strip() or 'exit status ' + str(minted.returncode))[-500:])
    return minted.stdout.strip()


def finish(box, role, work, variables, observed, operation, image, checksum, *, resume=None, abandon=False):
    config=variables['service_configuration'];name=box+'-'+role
    creation=config.get('creation') is True
    options={'repo':work/'public','inventory':work/'inventory/hosts.json','operation':operation,'checksum':checksum}
    state=None;window=None;converged=False
    try:
        if abandon:
            state=service.step(box,role,'abandon',**options)
            return {'state':state['stage'],'box':box,'role':role,'operation_id':operation}
        progress('preparing the replacement disks on '+box+'-dom0')
        # The source archive goes to dom0 with the inputs; the finalizer reads it before the first boot.
        source=work/'controller-source.tar' if 'controller_source' in config else None
        state=service.step(box,role,'prepare',payload=config,receipt=variables['service_receipt'],source=source,**options)
        if service.is_runner(role) and resume and state.get('journal', {}).get('stage') in ('starting', 'booted'):
            # A resume never repeats a configuration step after boot.
            raise RuntimeError('the candidate '+name+' booted before this resume')
        for _ in range(8):
            progress(ADVANCING.get(state.get('journal', {}).get('stage'), 'arming the replacement {}').format(name))
            # The gateway carries the network path of this controller: converge the
            # network of the box while the old gateway works.
            gateway = role == 'vpn-egress' and 'vpn_service' in config
            if gateway and not converged and state.get('journal', {}).get('stage') in (None, 'armed'):
                service.authority(box, role)
                vpn_egress_provisioning.require_network_authority(variables['vpn_network'])
                reconcile_vpn_network(box, work, variables['vpn_network'])
                converged=True
            if gateway and state.get('journal', {}).get('stage') == 'armed':
                progress('stopping '+name+' and booting its replacement in one dom0 job; '
                         'the Tailnet path of '+box+' returns when a gateway serves')
                service.step(box,role,'window',**options)
                window=state['journal']
                await_window(box, role, operation, window)
                state=service.step(box,role,'advance',**options)
                stage=state['journal']['stage']
                break
            if service.is_runner(role) and state.get('journal', {}).get('stage', (observed.get('assignment') or {}).get('stage')) in ('stopped', 'starting', 'booted') and ('routing_profile' in config or 'vpn_network' in variables):
                if 'vpn_network' in variables:
                    service.authority(box, role)
                    view = variables['vpn_network']
                    vpn_egress_provisioning.require_network_authority(view)
                else:
                    current = platform_source.snapshot()['rendered']['projection']
                    view = dict(registry=current['registry'], registry_sha512=current['registry_sha512'],
                                registry_path=str(platform_source.INSTANCE/'klokast-instance.json'),
                                installed_routing_profiles=vpn_routing_runtime.installed_profiles(current['registry']),
                                installed_air_bootstrap=vpn_routing_runtime.installed_air_bootstrap(current['registry']))
                    view['installed_routing_profiles'][box] = config['routing_profile']
                reconcile_vpn_network(box, work, view)
            if role == 'ops' and state.get('journal', {}).get('stage') == 'armed' and not config.get('creation'):
                vm_service_probe.probe(box, role)  # Recheck the live guarded controller and its credential custody before stopping it.
            if service.is_runner(role) and state.get('journal', {}).get('stage') == 'armed':
                import air_maintenance
                if harness_catalog.recorded_versions(config):
                    import air_image_update
                    air_image_update.require_current(name,harness_catalog.recorded_versions(config),
                                                     installed={} if creation else config.get('fenced_versions'))
                # A new runner has no session. A fenced runner is stopped, and the operation that closed it holds its closure.
                if not creation and not config.get('fenced_operation'):
                    air_maintenance.before_stop(name, operation, 'air')
            key=None
            if config.get('creation') and state.get('journal', {}).get('stage') == 'stopped' and not state.get('enrollment'):
                progress('enrolling the new '+name+' in the Tailnet with a one-use key')
                key=enrollment_key(box, role)
            state=service.step(box,role,'advance',enrollment_key=key,**options)
            key=None
            stage=state['journal']['stage']
            if stage in ('booted','complete'): break
        closure=config.get('fenced_operation') or operation
        released=release_runner(name,closure) if stage=='complete' and service.is_runner(role) and not creation else {}
        if stage=='complete': return {'state':'complete','box':box,'role':role,'image':image,'replaced':False,**history(state),**released}
        if stage!='booted': raise RuntimeError('service did not reach the recorded boot stage')
        progress('configuring the replacement '+name)
        if role == 'ops' or service.is_runner(role):
            import vm_control_updates
            vm_control_updates.configure(box,role,work,variables)
        progress('running health checks on the replacement '+name)
        after=service.wait_probe(box,role)
        if after.get('retained_removed'):
            # The boot removes what no list names (doc/platform-updates.md#retained-controller-and-runner-state).
            # A warning goes to the run log also when no kk client or nightly run follows the progress.
            warning=('warning: the boot of '+name+' removed retained entries that no list names: '+
                     ', '.join(after['retained_removed']))[:2000]
            print(warning,file=sys.stderr,flush=True)
            progress(warning)
        vm_service_probe.verify(config.get('before'),after,state)
        verification=state['reboot_verification']
        if verification['status']=='required':
            state=service.step(box,role,'reboot-start',payload={'boot_id':after['boot_id'],'identity':after['identity']},**options)
            verification=state['reboot_verification']
        if verification['status']=='pending':
            progress('rebooting '+name+' to verify a clean restart')
            if after['boot_id']==verification['before']['boot_id']:
                try: service.authority(box,role)
                except RuntimeError as error:
                    raise RuntimeError(str(error)+' before reboot; preserve the pending verification') from None
                # The guest drops the SSH session while it reboots. ssh then exits without restoring
                # its stdio to blocking mode, so it must not share the controller stdio that Ansible uses next.
                reboot = subprocess.run(['tailscale','ssh',('smith' if role=='ops' else 'neo')+'@'+box+'-'+role,'doas','/sbin/reboot'],
                                        stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=45,check=False)
                if reboot.returncode not in (0, 255):
                    raise RuntimeError('service reboot command failed with exit status '+str(reboot.returncode)+': '+
                                       (reboot.stderr or '').strip()[-500:]+'; keep the pending reboot verification')
                deadline=time.monotonic()+300
                while True:
                    after=service.wait_probe(box,role)
                    if after['boot_id']!=verification['before']['boot_id']: break
                    if time.monotonic()>=deadline: raise RuntimeError('new service boot ID did not change')
                    time.sleep(5)
            checks=vm_service_probe.verify(config.get('before'),after,state)
            state=service.step(box,role,'reboot-complete',payload={'boot_id':after['boot_id'],'identity':after['identity']},**options)
        if role=='vpn-egress':
            progress('verifying the '+name+' network')
            service.authority(box,role)
            if 'vpn_runtime' in variables:
                vpn_egress_provisioning.ansible('69-vpn-egress-verify.yml', box, variables['vpn_runtime'],
                    repo=work/'public', inventory=work/'inventory/hosts.json')
            else:
                subprocess.run([str(work/'public/ansible/bin/platform-vpn-egress'),'verify','--box',box],check=True,timeout=600)
        checks=vm_service_probe.verify(config.get('before'),after,state)
        if role == 'router':
            progress('verifying the '+name+' network')
            service.authority(box,role)
            vm_router_updates.verify_network(box,work,variables['router_verification'])
        if service.is_runner(role) and not creation and harness_catalog.recorded_versions(config):
            import air_maintenance
            progress('restoring the tmux workspace on '+name)
            air_maintenance.remote(name,'image-restore',operation=closure)
        progress('recording the test results and accepting the replacement '+name)
        service.step(box,role,'checks',payload=checks,**options)
        service.step(box,role,'advance',**options)
        state=service.step(box,role,'advance',**options)
        if state['journal']['stage']!='complete': raise RuntimeError('service acceptance is incomplete')
        released={}
        if service.is_runner(role) and not creation:
            progress('releasing '+name+' from maintenance')
            released=release_runner(name,closure)
        return {'state':'complete','box':box,'role':role,'image':image,'operation_id':operation,'replaced':True,**history(state),**released}
    except (RuntimeError,OSError,ValueError,subprocess.SubprocessError) as error:
        if window is not None:
            try:
                note = close_gateway(box, role, operation, options, window)
            except (RuntimeError,OSError,ValueError,subprocess.SubprocessError) as failure:
                note = '; closing the gateway operation also failed: '+str(failure)
                raise RuntimeError(str(error)+note+'; resume with: ansible/bin/platform-update update --box '+box+' --role '+role+' --resume '+operation) from error
            raise RuntimeError(str(error)+note) from error
        note = fence_failed(box, role, operation, options, creation) if service.is_runner(role) and not abandon and state is not None else None
        if note: raise RuntimeError(str(error)+note) from error
        if state is None and not resume:
            raise RuntimeError(str(error)+service.prepare_failure_hint(box,role,operation,image)) from error
        raise RuntimeError(str(error)+'; resume with: ansible/bin/platform-update update --box '+box+' --role '+role+' --resume '+operation) from error

