"""Runner closure for controller operations that stop the runner.

A runner replacement or a dom0 update closes the runner before it stops it
and opens it again when the operation ends. The dom0 journals decide which
operations are pending. The closure only refuses new connections meanwhile.
"""
import json
import re
import subprocess

import harness_catalog
from platform_maintenance import progress
import vm_lifecycle_roles as vm_roles


HELPER = '/usr/local/bin/klokast-air-workspace'


def remote(name, action, *, operation=None, owner=None):
    """Run ACTION of the workspace helper on the runner NAME."""
    if not vm_roles.runner(name):
        raise RuntimeError('invalid runner name: ' + name)
    argv = ['tailscale', 'ssh', 'neo@' + name, 'doas', '-n', HELPER, action]
    if operation is not None:
        if not re.fullmatch(r'[0-9a-f]{24}', operation):
            raise RuntimeError('invalid runner operation ID')
        argv += ['--operation', operation]
    if owner:
        argv += ['--owner', owner]
    result = subprocess.run(argv, text=True, capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError('runner maintenance failed on ' + name + ': ' + result.stderr.strip()[-500:])
    return json.loads(result.stdout)


def closed_by(held):
    kind = {'air': 'runner replacement', 'dom0': 'dom0 update'}.get(held.get('owner'), 'controller')
    return kind + ' operation ' + str(held.get('operation'))


def before_stop(name, operation, owner):
    # This is the final remote check. It serializes with managed launcher
    # clients, closes the runner and saves the workspace before any VM shutdown.
    return remote(name, 'image-begin', operation=operation, owner=owner)


def release(name, operation):
    return remote(name, 'complete', operation=operation)


def reopen(name, owner, held):
    """Release `held`, the closure that the runner reports, when an `owner` operation left it.

    Call this only while the journal of `owner` has no pending operation on
    this runner: the operation that closed the runner then has ended. Return the
    closure that remains, which another owner holds.
    """
    if not held or held.get('owner') != owner:
        return held
    progress('opening ' + name + ' again: its closing operation ' + held['operation'] + ' has ended')
    result = release(name, held['operation'])
    if result.get('workspace', 'restored') != 'restored':
        progress(name + ' tmux workspace ' + result['workspace'] +
                 '; native histories are retained: ' + harness_catalog.resume_text())
    return None
