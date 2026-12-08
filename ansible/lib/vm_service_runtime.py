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
import vm_service_probe

REPO = Path(__file__).resolve().parents[2]
ROOT = Path('/home/smith/private/klokast/vm-replacement-inputs')
from vm_lifecycle_roles import PROFILES, profile
ROLES = tuple(PROFILES)


def resume_command(box, record):
    if record.get('kind')=='klokast.infrastructure-assignment.v1':
        return 'ansible/bin/platform-update provision --box '+box+' --role '+record['role']
    return 'ansible/bin/platform-update update --box '+box+' --role '+record['role']+' --resume '+record['operation_id']


def declared_state(instance, box, role):
    """Return the declared runtime state of BOX-ROLE, from Instance only."""
    declared = instance['boxes'].get(box)
    if declared is None or role not in ROLES: raise RuntimeError('service target is not declared')
    if role == 'ops':
        if box not in instance.get('controllers', []): raise RuntimeError('controller VM is not declared')
        return 'running'
    if role == 'air':
        if box+'-air' not in instance['airunners']:
            raise RuntimeError('runner VM is not declared in Instance')
        return 'running'
    if role == 'vpn-egress':
        if not declared.get('vpn-egress'): raise RuntimeError('VPN gateway is not declared')
        return 'running'
    return declared.get('substrate', {}).get('shared-guests', {}).get(role, {}).get('runtime-state', 'running')


def target(view, box, role):
    """Return the declared runtime state of BOX-ROLE after the authority check.

    The guardian of the box replaces its ops VM and its router; the owner of the box manages its other VMs.
    See doc/architecture.md#controller.
    """
    state = declared_state(view['instance'], box, role)
    try:
        if role in platform_source.GUARDED_ROLES:
            platform_source.require_guardian(view, box)
        else:
            platform_source.require_owner(view, box)
    except platform_source.SourceError as error:
        raise RuntimeError(str(error)) from None
    return state


def authority(box, role):
    return target(platform_source.snapshot(), box, role)


def step(box, role, action, *, repo=REPO, inventory=None, operation='', payload=None, receipt=None, checksum=''):
    if authority(box, role) != 'running' and action != 'status':
        raise RuntimeError('service runtime intent changed; preserve the operation and inspect before resume')
    with tempfile.TemporaryDirectory(prefix='service-step-') as temporary:
        output = Path(temporary) / 'result.json'
        variables = {'service_box':box,'service_role':role,'service_action':action,'service_operation':operation,
                     'service_payload':payload or {},'service_receipt':receipt or {},'service_inputs_sha512':checksum,
                     'service_result_path':str(output)}
        inputs.save(Path(temporary) / 'variables.json', variables)
        result = subprocess.run(['ansible-playbook','-vv','-i',str(inventory or REPO/'ansible/execution-inventory/hosts'),
                 str(repo/'ansible/playbooks/74-vm-service-update.yml'),'--limit',box+'-dom0',
                 '-e','@'+str(Path(temporary)/'variables.json')],cwd=repo,
                 env=dict(os.environ,ANSIBLE_CONFIG=str(repo/'ansible/ansible.cfg')),timeout=4200)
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
