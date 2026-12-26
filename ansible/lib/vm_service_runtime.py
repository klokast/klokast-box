"""Controller authority, transport and bounded health checks for service VMs."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

import command_failure
import ops_replacement_inputs as inputs
import platform_source
import update_history
import vm_service_probe

REPO = Path(__file__).resolve().parents[2]
ROOT = Path('/home/smith/private/klokast/vm-replacement-inputs')
import vm_lifecycle_roles as vm_roles
from vm_lifecycle_roles import PROFILES, is_runner, profile
ROLES = tuple(PROFILES)


def resume_command(box, record):
    return 'ansible/bin/platform-update update --box '+box+' --role '+record['role']+' --resume '+record['operation_id']


def require_declared(instance, box, role):
    """Refuse BOX-ROLE unless the Instance declares it. A declared service VM runs."""
    declared = instance['boxes'].get(box)
    if declared is None or vm_roles.kind(role) not in ROLES: raise RuntimeError('service target is not declared')
    if role == 'ops':
        if box not in instance.get('controllers', []): raise RuntimeError('controller VM is not declared')
    elif vm_roles.is_runner(role):
        if box+'-'+role not in instance['airunners']:
            raise RuntimeError('the Instance does not declare the runner '+box+'-'+role)
    elif role == 'vpn-egress' and not declared.get('vpn-egress'):
        raise RuntimeError('VPN gateway is not declared')


def target(view, box, role):
    """Refuse BOX-ROLE unless the Instance declares it and this controller has the authority for it.

    The guardian of the box replaces its ops VM and its router; the owner of the box manages its other VMs.
    See doc/architecture.md#controller.
    """
    require_declared(view['instance'], box, role)
    try:
        if role in platform_source.GUARDED_ROLES:
            platform_source.require_guardian(view, box)
        else:
            platform_source.require_owner(view, box)
    except platform_source.SourceError as error:
        raise RuntimeError(str(error)) from None


# Steps for a runner name that the Instance does not declare: before its creation and after its removal.
UNDECLARED = ('creation-check', 'remove')


def undeclared_runner(view, box, role):
    """Refuse BOX-ROLE unless it is a runner that the Instance does not declare and this controller owns its box."""
    if not is_runner(role) or box not in view['instance']['boxes']:
        raise RuntimeError('the step needs the name of a runner of a declared box, not ' + box + '-' + role)
    if box + '-' + role in view['instance'].get('airunners', []):
        raise RuntimeError('the Instance still declares the runner ' + box + '-' + role)
    try: platform_source.require_owner(view, box)
    except platform_source.SourceError as error: raise RuntimeError(str(error)) from None


def authority(box, role, action=None):
    (undeclared_runner if action in UNDECLARED else target)(platform_source.snapshot(), box, role)


def step(box, role, action, *, repo=REPO, inventory=None, operation='', payload=None, receipt=None, checksum='', source=None,
         enrollment_key=None):
    """Run one dom0 step. SOURCE is the controller source archive of an ops replacement, sent only with prepare.

    ENROLLMENT_KEY is the one-use key of a creation, sent only with advance, in
    the environment of the playbook (doc/platform-updates.md#vm-creation).
    """
    if source is not None and (action != 'prepare' or role != 'ops'):
        raise RuntimeError('only the prepare step of a controller replacement sends a source archive')
    if enrollment_key is not None and (action != 'advance' or vm_roles.kind(role) not in vm_roles.INFRASTRUCTURE):
        raise RuntimeError('only the advance step of a creation sends an enrollment key')
    authority(box, role, action)
    with tempfile.TemporaryDirectory(prefix='service-step-') as temporary:
        output = Path(temporary) / 'result.json'
        variables = {'service_box':box,'service_role':role,'service_action':action,'service_operation':operation,
                     'service_payload':payload or {},'service_receipt':receipt or {},'service_inputs_sha512':checksum,
                     'service_result_path':str(output),'service_trigger':update_history.trigger(),
                     'service_source_path':str(source) if source is not None else ''}
        inputs.save(Path(temporary) / 'variables.json', variables)
        result = subprocess.run(['ansible-playbook','-vv','-i',str(inventory or REPO/'ansible/execution-inventory/hosts'),
                 str(repo/'ansible/playbooks/74-vm-service-update.yml'),'--limit',box+'-dom0',
                 '-e','@'+str(Path(temporary)/'variables.json')],cwd=repo,
                 env=dict(os.environ,ANSIBLE_CONFIG=str(repo/'ansible/ansible.cfg'),
                          **({'KLOKAST_ENROLLMENT_KEY':enrollment_key} if enrollment_key is not None else {})),timeout=4200)
        if result.returncode:
            error = Path(str(output) + '.error')
            cause = (command_failure.redact(error.read_text().strip())[-command_failure.LIMIT:] if error.exists() else
                     'ansible-playbook exit status '+str(result.returncode)+' before the step ran')
            raise RuntimeError('service step failed on '+box+'-dom0: '+action+': '+cause+'; the private operation log has the full output')
        return json.loads(output.read_text())


def wait_probe(box, role):
    deadline = time.monotonic()+300
    while True:
        try: return vm_service_probe.probe(box, role)
        except (RuntimeError, subprocess.SubprocessError) as error:
            if time.monotonic()>=deadline:
                raise RuntimeError('service did not pass health checks within five minutes: '+str(error)) from error
            time.sleep(5)


def prepare_failure_hint(box, role, operation, image):
    command = 'ansible/bin/platform-update update --box '+box+' --role '+role
    try:
        observed = step(box, role, 'status', operation=operation)
        if 'operation' in observed and observed['operation'] is None:
            # The producer records ownership before allocating a disk. A retry
            # still checks for pending work and competing jobs before preparing.
            return '; no protected operation was recorded; retry with: '+command+' --image '+image
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        pass  # A lost response is not evidence that allocation never started.
    return '; resume with: '+command+' --resume '+operation
