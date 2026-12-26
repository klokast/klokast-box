"""The AI runners from the MacBook: names, status and OpenSSH/Mosh transport."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

REPO = Path(__file__).resolve().parents[2]
sys.path.append(str(REPO / 'ansible/lib'))
import harness_catalog
import vm_lifecycle_roles as vm_roles

HELPER = '/usr/local/bin/klokast-air-workspace'
BOX = re.compile(r'[a-z][a-z0-9-]{0,30}')
SSH = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
       '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2']


def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('duplicate JSON field: ' + key)
        value[key] = item
    return value


def read_json(path):
    return json.loads(path.read_text(), object_pairs_hook=unique)


def runners(instance):
    """Return the names of the declared runners, sorted. BOX-air sorts before BOX-air-SLUG."""
    if not instance:
        raise ValueError('select a private Instance worktree with --instance PATH or KLOKAST_INSTANCE')
    value = read_json(Path(instance).expanduser() / 'klokast-instance.json')
    if type(value.get('schema-version')) is not int or value['schema-version'] != 1:
        raise ValueError('Instance schema-version must be 1')
    # Remove the list form when each Instance has the map (doc/klokast-instance-specification.md#ai-runner-placement).
    declared = value.get('airunners')
    if not isinstance(declared, (dict, list)) or any(not isinstance(name, str) for name in declared):
        raise ValueError('Instance airunners must declare the runners by name')
    names = sorted(name for name in declared if vm_roles.runner(name))
    for name in names:
        if vm_roles.runner(name)[0] not in value.get('boxes', {}):
            raise ValueError('runner references an undeclared box: ' + name)
    return names


def known_hosts():
    return Path.home() / '.ssh/known_hosts'


def forget_host(name):
    """Delete the SSH host key of NAME: a new runner with this name has another key."""
    path = known_hosts()
    if path.exists():
        result = subprocess.run(['ssh-keygen', '-R', name, '-f', str(path)], text=True, capture_output=True, timeout=20)
        if result.returncode:
            raise RuntimeError('cannot delete the host key of ' + name + ' from ' + str(path) + ': ' + result.stderr.strip()[-500:])


def learn_host(name):
    """Record the SSH host key of a new runner from the Tailscale network map (doc/cryptography.md#ssh-host-keys)."""
    path = known_hosts()
    if path.exists() and subprocess.run(['ssh-keygen', '-F', name, '-f', str(path)], capture_output=True, timeout=20).returncode == 0:
        return
    result = subprocess.run([sys.executable, str(REPO / 'ansible/bin/platform-known-hosts'), name], text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError('cannot read the SSH host key of ' + name + ': ' + result.stderr.strip()[-500:])
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with path.open('a+') as stream:
        stream.seek(0)
        content = stream.read()
        stream.write(('' if not content or content.endswith('\n') else '\n') + result.stdout)


def probe(name):
    try:
        result = subprocess.run([*SSH, 'agent@' + name, HELPER, 'status'],
                                text=True, capture_output=True, timeout=20)
        if result.returncode:
            stage = 'SSH connection failed' if result.returncode == 255 else 'remote workspace status command failed'
            raise ValueError('{} (exit {}): {}. Check with: ssh agent@{} {} status'.format(
                stage, result.returncode, result.stderr.strip()[-800:] or 'no error output', name, HELPER))
        try:
            value = json.loads(result.stdout, object_pairs_hook=unique)
        except ValueError as error:
            raise ValueError('remote workspace status is invalid JSON: ' + str(error)) from None
        if (not isinstance(value, dict) or value.get('schema_version') != 1 or value.get('hostname') != name or
                any(type(value.get(k)) is not bool for k in ('available', 'workspace', 'maintenance')) or
                type(value.get('attached')) is not int or not isinstance(value.get('busy_pids'), list) or
                not isinstance(value.get('readiness_errors', []), list) or
                any(not isinstance(e, str) for e in value.get('readiness_errors', []))):
            raise ValueError('runner returned an incompatible workspace status')
        return value
    except subprocess.TimeoutExpired:
        error = 'SSH workspace status probe timed out after 20 seconds; check: ssh agent@' + name + ' ' + HELPER + ' status'
    except OSError as cause:
        error = 'could not run the local SSH probe: ' + str(cause)
    except (ValueError, subprocess.SubprocessError) as cause:
        error = str(cause)
    return {'available': False, 'workspace': False, 'maintenance': True,
            'attached': 0, 'busy_pids': [], 'error': error}


def unavailable_reason(status):
    return status.get('error') or '; '.join(status.get('readiness_errors', [])) or (
        'runner prerequisites are unavailable; inspect the repository, tmux and mosh-server with '
        'the controller Platform check')


def closed_reason(status):
    """Name the operation that closed a runner; it opens again when that operation ends."""
    held = status.get('reservation') or {}
    kind = {'air': 'runner replacement', 'dom0': 'dom0 update'}.get(held.get('owner'), 'controller')
    return ('closed for {} operation {}; it opens again when that operation ends. '
            'Check it with `kk status`').format(kind, held.get('operation', 'unknown'))


def select(names, name=None):
    """Return the runner NAME, or the only declared runner."""
    if name:
        if name not in names:
            raise ValueError('%s is not a declared runner; the Instance declares %s' % (name[:63], ', '.join(names) or 'none'))
        return name
    if len(names) != 1:
        raise ValueError('name the runner: kk air NAME. The Instance declares ' + (', '.join(names) or 'no runner'))
    return names[0]


def usable(name):
    """Refuse a runner that cannot take a session now, with its cause."""
    value = probe(name)
    if not value['available'] or value['maintenance']:
        raise ValueError(name + ' is not usable: ' + (unavailable_reason(value) if not value['available'] else closed_reason(value)))
    return name


def show(names):
    for name in names:
        status = probe(name)
        if status.get('error'):
            print('{} available=False closed=unknown workspace=unknown attached=unknown work=unknown error={}'.format(name, status['error']))
            continue
        detail = ''
        if status['maintenance']:
            detail += ' closed_by=' + str((status.get('reservation') or {}).get('operation', 'unknown'))
        if not status['available']:
            detail += ' error=' + unavailable_reason(status)
        print('{} available={} closed={} workspace={} attached={} work={}{}'.format(
            name, status['available'], status['maintenance'], status['workspace'], status['attached'],
            len(status['busy_pids']), detail))


def attach(name):
    if not shutil.which('mosh'):
        raise ValueError('Mosh is missing; run `kk doctor --install`')
    print('Connecting to ' + name + ' (tmux main)', flush=True)
    # Mosh invokes OpenSSH, including the operator device's existing config.
    return subprocess.run(['mosh', '--ssh=ssh -o ConnectTimeout=8', 'agent@' + name,
                           '--', HELPER, 'open'], check=False).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(prog='kk air', description='Open the tmux workspace of an AI runner over Mosh, or manage the runners '
                                     '(doc/airunner.md#runner-commands).')
    parser.add_argument('--instance', default=os.environ.get('KLOKAST_INSTANCE', ''), help=argparse.SUPPRESS)
    argv = sys.argv[1:] if argv is None else list(argv)
    # NAME is a machine name BOX-air or BOX-air-SLUG, so it cannot be one of the subcommands.
    options, rest = parser.parse_known_args([v for v in argv if v not in ('-h', '--help')])
    if rest and rest[0] in ('add', 'remove', 'list', 'source') or '-h' in argv or '--help' in argv:
        sub = parser.add_subparsers(dest='action', metavar='[NAME] | add | remove | list | source', required=True)
        add = sub.add_parser('add', help='declare and create a runner, with its access')
        add.add_argument('name', metavar='NAME', help='BOX-air, or BOX-air-SLUG for an additional runner of the box')
        add.add_argument('--harness', required=True, help='the coding harness: ' + ', '.join(harness_catalog.NAMES))
        add.add_argument('--repo', action='append', dest='repos', metavar='OWNER/NAME', default=[],
                         help='give the runner push access to this GitHub repository; repeat it for more')
        add.add_argument('--detach', action='store_true', help='do not follow the creation job')
        remove = sub.add_parser('remove', help='delete a runner, its data and its access')
        remove.add_argument('name', metavar='NAME')
        remove.add_argument('--discard', action='store_true', help='also delete work that is not pushed, or that the runner cannot list')
        sub.add_parser('list', help='show the runners and their workspaces')
        source = sub.add_parser('source', help='pin a commit of the runner setup (doc/airunner.md#runner-source)')
        source.add_argument('--commit', metavar='ID', required=True, help='the full commit ID')
        source.add_argument('--repository', metavar='URL', help='the HTTPS URL of the repository, for the first pin')
        source.add_argument('--key', metavar='KEY', help='the public key of the maintainer or its .pub file')
    else:
        parser.set_defaults(action=None)
        parser.add_argument('name', nargs='?', metavar='NAME', help='the runner; without it, the only declared runner')
    args = parser.parse_args(argv)
    try:
        if args.action == 'source':
            import connector_client  # it imports this module
            return connector_client.runner_source(args)
        if args.action in ('add', 'remove'):
            import air_runner  # it imports this module
            return getattr(air_runner, args.action)(args)
        names = runners(args.instance)
        if args.action == 'list':
            show(names)
            return 0
        if not shutil.which('mosh'):
            raise ValueError('Mosh is missing; run `kk doctor --install`')
        name = select(names, args.name)
        learn_host(name)
        return attach(usable(name))
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print('kk air' + (' ' + args.action if args.action else '') + ': ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
