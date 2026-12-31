"""Read-only checks of a box or a machine after its update.

The nightly runs check the box after all its updates (ops-controller-nightly). A job of
kk update checks only the machine that it updated. See doc/controller.md#checks-after-an-update.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import command_failure
import machine_status
import platform_events as events
import platform_source
from platform_maintenance import progress

REPO = Path(__file__).resolve().parents[2]


def relay_check(box):
    """Check the relay in use of the declared VPN gateway of BOX.

    The check also renews a relay list that is due; see doc/vpn-egress.md#relay-check.
    A gateway without this nightly check keeps its list until a start or a failed download.
    """
    view = platform_source.snapshot()
    results = []
    for box in [box] if box in platform_source.owned_boxes(view) else []:
        if not view['instance']['boxes'][box].get('vpn-egress'): continue
        events.record(box + '-vpn-egress', 'relay check started')
        try:
            result = subprocess.run([str(REPO / 'ansible/bin/platform-vpn-egress'), 'check', '--box', box],
                                    text=True, capture_output=True, timeout=900, cwd=REPO,
                                    env=dict(os.environ, ANSIBLE_CONFIG=str(REPO / 'ansible/ansible.cfg')))
            # The log of the run or of the job keeps the full output.
            print(result.stdout, end='', flush=True)
            print(result.stderr, end='', file=sys.stderr, flush=True)
            if result.returncode: raise RuntimeError('platform-vpn-egress check failed with ' + command_failure.detail(result))
            results.append({'box': box, 'state': 'complete'})
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            results.append({'box': box, 'state': 'failed', 'error': type(error).__name__ + ': ' + str(error)})
    return {'state': 'complete', 'gateways': results}


def path_check(box):
    """Report the Tailnet paths from this controller to BOX that are not not-via-DERP.

    The owner run checks its own box and the guardian run the box it guards, after their updates: a
    replaced router or ops VM can lose a not-via-DERP path. See doc/architecture.md#overlay-management-plane.
    """
    argv = [str(REPO / 'ansible/bin/platform-tailnet-paths'), '--box', box, '--json']
    result = subprocess.run(argv, text=True, capture_output=True, timeout=600, cwd=REPO)
    # Exit status 1 reports via-DERP or failed paths; 2 is a check that could not run.
    if result.returncode not in (0, 1):
        raise RuntimeError('platform-tailnet-paths --box ' + box + ' failed with exit status ' + str(result.returncode) +
                           ': ' + (result.stderr.strip() or result.stdout.strip())[-500:])
    paths = json.loads(result.stdout)['paths']
    found = lambda kind: [item['from'] + ' -> ' + item['host'] + ': ' + item['detail'] for item in paths if item['path'] == kind]
    # A via-DERP path works but is slow; a failed path has no reply.
    return {'state': 'complete', 'box': box, 'via_derp': found('via-DERP'), 'failed': found('failed')}


def relay_problems(box, role):
    return ['VPN relay check: ' + value['error'] for value in relay_check(box)['gateways'] if value['state'] == 'failed']


def health_problems(box, role):
    # As in the nightly run, only a failed check needs attention, not a check with a warning.
    value = machine_status.health_check(box + '-' + role)
    return ['Health check: ' + problem for problem in
            value['failed'] + [str(value[key]) for key in ('error', 'health_error') if value.get(key)]]


def path_problems(box, role):
    value = path_check(box)
    return (['Path check: no reply on ' + path for path in value['failed']] +
            ['Path check: via-DERP, expected not-via-DERP, ' + path for path in value['via_derp']])


def after_update(box, role):
    """Check the machine BOX-ROLE after its kk update job. Return the problems.

    The relay check needs the owner of the box, which updates the gateway. The guardian updates the
    router, the ops VM and the dom0, which carry the paths of the box, and checks these paths. A
    problem does not change the result of the update, as in a nightly run.
    """
    checks = [('relay', relay_problems)] if role == 'vpn-egress' else []
    if machine_status.has_health(role): checks.append(('health', health_problems))
    if role in platform_source.GUARDED_ROLES: checks.append(('Tailnet path', path_problems))
    found = []
    for name, check in checks:
        progress('running the %s check after the update of %s-%s' % (name, box, role))
        try: found += check(box, role)
        except Exception as error:
            found.append('the %s check after the update failed: %s: %s' % (name, type(error).__name__, error))
    return found
