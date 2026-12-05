"""Advance one service operation using only its verified frozen source."""
import os
import subprocess
import sys
import time

import dmz_provisioning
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


def release_runner(box, operation):
    """Release AIR maintenance and report a tmux workspace that did not return."""
    import air_maintenance
    result=air_maintenance.release(box,operation)
    if result.get('workspace','restored')=='restored': return {}
    print('AIR update: '+box+'-air tmux workspace '+result['workspace']+
          '; native histories are retained: reopen them with codex resume or claude --resume',file=sys.stderr)
    return {'workspace':result['workspace']}


def history(state):
    """Report a history write that failed. The history is evidence, so the replacement stays accepted."""
    return {'warnings':[state['history_warning']]} if state.get('history_warning') else {}


BOOTED = ('starting', 'booted', 'tested')


def fence_failed(box, role, operation, options):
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
    return ('; the candidate is fenced: the runner is stopped on its last accepted root, and the failed candidate root is deleted. '
            'A new update creates a new root from current inputs: '
            'ansible/bin/platform-update update --box '+box+' --role '+role)


ADVANCING = {'armed': 'stopping {}', 'fenced': 'stopping {}', 'stopped': 'booting the replacement {}',
             'checkpointed': 'booting the replacement {}', 'starting': 'booting the replacement {}'}


def finish(box, role, work, variables, observed, operation, image, checksum, *, resume=None, abandon=False):
    config=variables['service_configuration'];name=box+'-'+role
    options={'repo':work/'public','inventory':work/'inventory/hosts.json','operation':operation,'checksum':checksum}
    state=None
    try:
        if abandon:
            state=service.step(box,role,'abandon',**options)
            return {'state':state['stage'],'box':box,'role':role,'operation_id':operation}
        progress('preparing the replacement disks on '+box+'-dom0')
        state=service.step(box,role,'prepare',payload=config,receipt=variables['service_receipt'],**options)
        if role == 'air' and resume and state.get('journal', {}).get('stage') in ('starting', 'booted'):
            # A resume never repeats a configuration step after boot.
            raise RuntimeError('the candidate '+name+' booted before this resume')
        for _ in range(8):
            progress(ADVANCING.get(state.get('journal', {}).get('stage'), 'arming the replacement {}').format(name))
            if role in ('vpn-egress','air') and state.get('journal', {}).get('stage', (observed.get('assignment') or {}).get('stage')) in ('stopped', 'starting', 'booted') and ('routing_profile' in config or 'vpn_network' in variables):
                if 'vpn_network' in variables:
                    service.authority(box, role)
                    view = variables['vpn_network']
                    vpn_egress_provisioning.require_network_authority(view)
                else:
                    current = platform_source.snapshot()['rendered']['projection']
                    view = dict(registry=current['registry'], registry_sha256=current['registry_sha256'],
                                registry_path=str(platform_source.INSTANCE/'klokast-instance.json'),
                                installed_routing_profiles=vpn_routing_runtime.installed_profiles(current['registry']),
                                installed_air_bootstrap=vpn_routing_runtime.installed_air_bootstrap(current['registry']))
                    view['installed_routing_profiles'][box] = config['routing_profile']
                reconcile_vpn_network(box, work, view)
            if role == 'ops' and state.get('journal', {}).get('stage') == 'armed':
                vm_service_probe.probe(box, role)  # Recheck the live guarded controller and its credential custody before stopping it.
            if role == 'air' and state.get('journal', {}).get('stage') == 'armed':
                import air_maintenance
                if config.get('codex_version'):
                    import air_image_update
                    air_image_update.require_current(box,config['codex_version'],config.get('claude_version'),
                                                     installed=config.get('fenced_versions'))
                # A fenced runner is stopped, and the operation that closed it holds its closure.
                if not config.get('fenced_operation'):
                    air_maintenance.before_stop(box, operation, 'air')
            state=service.step(box,role,'advance',**options)
            stage=state['journal']['stage']
            if stage in ('booted','complete'): break
        closure=config.get('fenced_operation') or operation
        released=release_runner(box,closure) if stage=='complete' and role=='air' else {}
        if stage=='complete': return {'state':'complete','box':box,'role':role,'image':image,'replaced':False,**history(state),**released}
        if stage!='booted': raise RuntimeError('service did not reach the recorded boot stage')
        if role == 'vpn-egress' and 'vpn_runtime' in variables:
            configure_vpn(box, work, variables['vpn_runtime'])
        if role in dmz_provisioning.ROLES and role+'_runtime' in variables:
            dmz_provisioning.configure(box,work,variables[role+'_runtime'])
        progress('configuring the replacement '+name)
        if role in ('ops','air'):
            import vm_control_updates
            vm_control_updates.configure(box,role,work,variables)
        progress('running health checks on the replacement '+name)
        after=service.wait_probe(box,role)
        vm_service_probe.verify(config['before'],after,state)
        verification=state['reboot_verification']
        if verification['status']=='required':
            state=service.step(box,role,'reboot-start',payload={'boot_id':after['boot_id'],'identity':after['identity']},**options)
            verification=state['reboot_verification']
        if verification['status']=='pending':
            progress('rebooting '+name+' to verify a clean restart')
            if after['boot_id']==verification['before']['boot_id']:
                if service.authority(box,role) != 'running':
                    raise RuntimeError('service runtime intent changed before reboot; preserve the pending verification')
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
            checks=vm_service_probe.verify(config['before'],after,state)
            state=service.step(box,role,'reboot-complete',payload={'boot_id':after['boot_id'],'identity':after['identity']},**options)
        if role=='vpn-egress':
            progress('verifying the '+name+' network')
            service.authority(box,role)
            if 'vpn_runtime' in variables:
                vpn_egress_provisioning.ansible('69-vpn-egress-verify.yml', box, variables['vpn_runtime'],
                    repo=work/'public', inventory=work/'inventory/hosts.json')
            else:
                subprocess.run([str(work/'public/ansible/bin/platform-vpn-egress'),'verify','--box',box],check=True,timeout=600)
        checks=vm_service_probe.verify(config['before'],after,state)
        if role == 'router':
            progress('verifying the '+name+' network')
            service.authority(box,role)
            vm_router_updates.verify_network(box,work,variables['router_verification'])
        if role=='air' and config.get('codex_version'):
            import air_maintenance
            progress('restoring the tmux workspace on '+name)
            air_maintenance.remote(box,'image-restore',operation=closure)
        progress('recording the test results and accepting the replacement '+name)
        service.step(box,role,'checks',payload=checks,**options)
        service.step(box,role,'advance',**options)
        state=service.step(box,role,'advance',**options)
        if state['journal']['stage']!='complete': raise RuntimeError('service acceptance is incomplete')
        if role=='air':progress('releasing '+name+' from maintenance')
        released=release_runner(box,closure) if role=='air' else {}
        return {'state':'complete','box':box,'role':role,'image':image,'operation_id':operation,'replaced':True,**history(state),**released}
    except (RuntimeError,OSError,ValueError,subprocess.SubprocessError) as error:
        note = fence_failed(box, role, operation, options) if role == 'air' and not abandon and state is not None else None
        if note: raise RuntimeError(str(error)+note) from error
        if state is None and not resume:
            raise RuntimeError(str(error)+service.prepare_failure_hint(box,role,operation,image)) from error
        raise RuntimeError(str(error)+'; resume with: ansible/bin/platform-update update --box '+box+' --role '+role+' --resume '+operation) from error


def configure_vpn(box, work, values):
    deadline = time.monotonic()+300
    while True:
        service.authority(box, 'vpn-egress')
        try:
            vpn_egress_provisioning.configure(box, values, repo=work/'public', inventory=work/'inventory/hosts.json')
            return
        except (RuntimeError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise RuntimeError('VPN configuration did not complete within five minutes; preserve the new generation')
            time.sleep(5)
