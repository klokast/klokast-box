"""Preferred runner selection and OpenSSH/Mosh transport for native runners."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

HELPER = '/usr/local/bin/klokast-air-workspace'
BOX = re.compile(r'[a-z][a-z0-9-]{0,30}')
# Countries that are not in the published lists of supported countries, read on 2026-11-29:
# https://www.anthropic.com/supported-countries and https://developers.openai.com/api/docs/supported-countries
# Only these countries were checked. Update a client when its provider changes its list.
LLM_CLIENTS = {
    'claude': {'provider': 'Anthropic', 'home': 'US',
               'unsupported': frozenset('AF BY CN CU HK IR KP MO RU SY VE'.split())},
    'codex': {'provider': 'OpenAI', 'home': 'US',
              'unsupported': frozenset('BY CN CU HK IR KP MO RU SY VE'.split())},
}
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


def declarations(path):
    if not path:
        raise ValueError('select a private Instance worktree with --instance PATH or KLOKAST_INSTANCE')
    value = read_json(Path(path).expanduser() / 'klokast-instance.json')
    if type(value.get('schema-version')) is not int or value['schema-version'] != 1:
        raise ValueError('Instance schema-version must be 1')
    suffix = value.get('tailscale', {}).get('tailnet-dns-name', '')
    if not isinstance(suffix, str) or not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*\.)+ts\.net', suffix):
        raise ValueError('Instance needs a valid tailscale.tailnet-dns-name')
    names = value.get('airunners')
    if (not isinstance(names, list) or not names or
            any(not isinstance(n, str) for n in names) or len(names) != len(set(names))):
        raise ValueError('Instance airunners must contain unique runner names')
    boxes = []
    for name in names:
        if name.endswith('-air'):
            box = name[:-4]
            if not BOX.fullmatch(box) or box not in value.get('boxes', {}):
                raise ValueError('runner references an invalid or undeclared box: ' + name)
            boxes.append(box)
    if not boxes:
        raise ValueError('kk air requires a declared native <box>-air runner')
    return suffix, sorted(boxes)


def preference(instance, boxes):
    """Return the runner boxes, preferred first, and the reason for each place.

    A runner in a country that an LLM provider does not support goes last. When all
    clients come from one country, a runner in that country goes first. A stable hash
    of the Tailnet name and the box orders the rest, so the choice stays the same on
    each device and each run.
    """
    clients = instance.get('airunner-llms', [])
    if not isinstance(clients, list) or any(c not in LLM_CLIENTS for c in clients):
        raise ValueError('Instance airunner-llms names an unknown LLM client; supported: ' + ', '.join(sorted(LLM_CLIENTS)))
    homes = {LLM_CLIENTS[c]['home'] for c in clients}
    suffix = instance['tailscale']['tailnet-dns-name']
    def place(box):
        country = instance['boxes'][box].get('country', '')
        blocked = sorted(LLM_CLIENTS[c]['provider'] for c in clients if country in LLM_CLIENTS[c]['unsupported'])
        if blocked:
            return 2, 'backup only: ' + ' and '.join(blocked) + ' do not support ' + (country or 'its country')
        if len(homes) == 1 and country in homes:
            return 0, 'in ' + country + ', the country of the LLM providers'
        return 1, 'supported by the LLM providers' if clients else 'no LLM client is declared'
    rank = {box: (place(box)[0], hashlib.sha256((suffix + '\0' + box).encode()).hexdigest()) for box in boxes}  # SHA-256 label
    ordered_boxes = sorted(boxes, key=rank.__getitem__)
    return ordered_boxes, {box: place(box)[1] for box in boxes}


def probe(box):
    try:
        result = subprocess.run([*SSH, 'agent@' + box + '-air', HELPER, 'status'],
                                text=True, capture_output=True, timeout=20)
        if result.returncode:
            stage = 'SSH connection failed' if result.returncode == 255 else 'remote workspace status command failed'
            raise ValueError('{} (exit {}): {}. Check with: ssh agent@{}-air {} status'.format(
                stage, result.returncode, result.stderr.strip()[-800:] or 'no error output', box, HELPER))
        try:
            value = json.loads(result.stdout, object_pairs_hook=unique)
        except ValueError as error:
            raise ValueError('remote workspace status is invalid JSON: ' + str(error)) from None
        if (not isinstance(value, dict) or value.get('schema_version') != 1 or value.get('hostname') != box + '-air' or
                any(type(value.get(k)) is not bool for k in ('available', 'workspace', 'maintenance')) or
                type(value.get('attached')) is not int or not isinstance(value.get('busy_pids'), list) or
                not isinstance(value.get('readiness_errors', []), list) or
                any(not isinstance(e, str) for e in value.get('readiness_errors', []))):
            raise ValueError('runner returned an incompatible workspace status')
        return value
    except subprocess.TimeoutExpired:
        error = 'SSH workspace status probe timed out after 20 seconds; check: ssh agent@' + box + '-air ' + HELPER + ' status'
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


def choose(order, explicit=None, inspect=probe):
    """Select the explicit runner, else the first usable runner in the preferred order.

    Each runner keeps its own workspace. A backup runner is used only while the preferred one is not usable.
    """
    if explicit and explicit not in order:
        raise ValueError('runner is not declared in Instance: ' + explicit)
    errors = []
    for box in [explicit] if explicit else order:
        value = inspect(box)
        if value['available'] and not value['maintenance']:
            for error in errors:
                print('kk air: skipped ' + error, file=sys.stderr)
            return box
        errors.append(box + '-air: ' + (unavailable_reason(value) if not value['available'] else closed_reason(value)))
    raise ValueError(('runner is not usable; ' if explicit else 'no usable runner; ') + '; '.join(errors))


def attach(box):
    if not shutil.which('mosh'):
        raise ValueError('Mosh is missing; run `kk doctor --install`')
    print('Connecting to ' + box + '-air (tmux main)', flush=True)
    # Mosh invokes OpenSSH, including the operator device's existing config.
    return subprocess.run(['mosh', '--ssh=ssh -o ConnectTimeout=8', 'agent@' + box + '-air',
                           '--', HELPER, 'open'], check=False).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(prog='kk air',description='Open the remote main tmux workspace over Mosh.')
    parser.add_argument('--instance', default=os.environ.get('KLOKAST_INSTANCE', ''))
    parser.add_argument('action', nargs='?', choices=('source',),
                        help='source: pin a commit of the runner setup (doc/airunner.md#runner-source)')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--box')
    group.add_argument('--status', action='store_true')
    parser.add_argument('--commit', metavar='ID', help='source: the full commit ID')
    parser.add_argument('--repository', metavar='URL', help='source: the HTTPS URL of the repository, for the first pin')
    parser.add_argument('--key', metavar='KEY', help='source: the public key of the maintainer or its .pub file')
    args = parser.parse_args(argv)
    if args.action == 'source':
        if args.box or args.status or not args.commit:
            parser.error('use kk air source --commit ID [--repository URL] [--key KEY]')
        import connector_client  # it imports this module
        try:
            return connector_client.runner_source(args)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            print('kk air source: ' + str(error), file=sys.stderr)
            return 2
    if args.commit or args.repository or args.key:
        parser.error('--commit, --repository and --key belong to kk air source')
    try:
        boxes = declarations(args.instance)[1]
        order, reasons = preference(read_json(Path(args.instance).expanduser() / 'klokast-instance.json'), boxes)
        if args.status:
            print('Preferred runner: ' + order[0] + '-air (' + reasons[order[0]] + ')')
            for box in order:
                status = probe(box)
                if status.get('error'):
                    print('{}-air available=False closed=unknown workspace=unknown attached=unknown work=unknown error={}'.format(
                        box, status['error']))
                    continue
                detail = ''
                if status['maintenance']:
                    detail += ' closed_by=' + str((status.get('reservation') or {}).get('operation', 'unknown'))
                if not status['available']:
                    detail += ' error=' + unavailable_reason(status)
                print('{}-air available={} closed={} workspace={} attached={} work={}{}'.format(
                    box, status['available'], status['maintenance'], status['workspace'], status['attached'],
                    len(status['busy_pids']), detail))
            return 0
        if not shutil.which('mosh'):
            raise ValueError('Mosh is missing; run `kk doctor --install`')
        return attach(choose(order, args.box))
    except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError) as error:
        print('kk air: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
