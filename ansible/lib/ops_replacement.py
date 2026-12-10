"""Controller checks for the guardian of a box and its ops VM."""
import json
import os
from pathlib import Path
import pwd
import socket
import subprocess
import tempfile

import command_failure

REPO = Path(__file__).resolve().parents[2]


def command(argv, *, timeout=120, stdin=None):
    argv = [str(v) for v in argv]
    result = subprocess.run(argv, input=stdin, text=True, timeout=timeout, cwd=REPO, capture_output=True,
                            env=dict(os.environ, ANSIBLE_CONFIG=str(REPO / "ansible/ansible.cfg")))
    if result.returncode:
        # ansible writes the cause of an unreachable host to stdout; detail() keeps it.
        raise RuntimeError(argv[0] + ' failed on ' + socket.gethostname().split('.')[0] + ': ' +
                           command_failure.detail(result))
    return result.stdout


def authority(box):
    """Require the guardian of BOX, which replaces BOX-ops; see doc/architecture.md#controller."""
    import platform_source
    if pwd.getpwuid(os.geteuid()).pw_name != 'smith':
        raise RuntimeError('replace a controller as smith')
    view = platform_source.snapshot()
    try:
        return platform_source.require_guardian(view, box)
    except platform_source.SourceError as error:
        raise RuntimeError(str(error)) from None


def common_lifecycle(box):
    """Return True when the common VM lifecycle owns BOX-ops.

    A new controller has only its dom0 record until its first platform-update
    migration.
    """
    script = ('p=/mnt/dom0_data/klokast-vm-updates/active/ops.json; '
              'if test -e "$p" || test -L "$p"; then echo common; else echo record; fi')
    with tempfile.TemporaryDirectory(prefix='ops-records-') as temporary:
        command(['ansible', '-i', REPO / 'ansible/execution-inventory/hosts', box + '-dom0',
                 '-m', 'ansible.builtin.shell', '-a', script, '--tree', temporary], timeout=180)
        result = json.loads((Path(temporary) / (box + '-dom0')).read_text())
        if result.get('rc') != 0 or result.get('stdout') not in ('common', 'record'):
            raise RuntimeError('cannot inspect the controller records of ' + box + '-dom0: ' +
                               '; '.join(str(result[k]) for k in ('rc', 'stdout', 'stderr', 'msg') if result.get(k) not in (None, '')))
        return result['stdout'] == 'common'
