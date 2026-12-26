"""kk app NAME [OPERATION]: run an operation of a connector in its VM (doc/connectors.md#operations).

The platform owner validates the request and sends it to the entry point in the VM. A secret
input is read without echo, or from stdin, and goes only to the stdin of the platform owner:
it is in no argument list or file.
"""
import argparse
import getpass
import os
import subprocess
import sys

import platform_client as client

PROGRAM = client.REMOTE_REPO + '/ansible/bin/platform-connector'
# The deadline of the controller (connector_operation.DEADLINE), with a margin for its checks.
TIMEOUT = 600


def secret(operation):
    """The secret input: without echo on a terminal, else stdin without one final line end."""
    if sys.stdin.isatty():
        value = getpass.getpass('The %s secret (no echo): ' % operation['id']).encode()
    else:
        value = sys.stdin.buffer.read(operation['max_bytes'] + 2)
        value = value[:-2] if value.endswith(b'\r\n') else value[:-1] if value.endswith(b'\n') else value
    if not value:
        raise ValueError('the operation %s needs a secret' % operation['id'])
    if len(value) > operation['max_bytes']:
        raise ValueError('the secret of %s is larger than %d bytes' % (operation['id'], operation['max_bytes']))
    return value


def declared(owner, name):
    """The operations of the connector NAME, from the platform owner."""
    return client.remote('smith', owner, [PROGRAM, 'operations', '--app', name], data=b'', timeout=300)


def run(owner, name, operation, box, data):
    """Run one operation, with DATA only on the stdin of the platform owner."""
    argv = [PROGRAM, 'operation', '--app', name, '--operation', operation]
    return client.remote('smith', owner, argv + (['--box', box] if box else []), data=data, timeout=TIMEOUT)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='kk app', description=__doc__)
    parser.add_argument('--instance', default=os.environ.get('KLOKAST_INSTANCE', ''), help=argparse.SUPPRESS)
    parser.add_argument('name', metavar='NAME')
    parser.add_argument('operation', metavar='OPERATION', nargs='?', help='without it, list the operations')
    parser.add_argument('--box', metavar='BOX', help='the box of the VM, when several boxes take the operation')
    args = parser.parse_args(argv)
    try:
        owner = client.authority(args.instance)['platform_owner'] + '-ops'
        operations = declared(owner, args.name)
        if not args.operation:
            for entry in operations:
                print('%s (%s, on %s): %s' % (entry['id'], 'secret input' if entry['input'] == 'secret' else 'no input',
                                              ', '.join(entry['boxes']), entry['rationale']))
            if not operations:
                print(args.name + ' declares no operation.')
            return 0
        found = [entry for entry in operations if entry['id'] == args.operation]
        if not found:
            raise ValueError('%s has no operation %s. Its operations: %s' % (
                args.name, args.operation, ', '.join(entry['id'] for entry in operations) or 'none'))
        data = secret(found[0]) if found[0]['input'] == 'secret' else b''
        result = run(owner, args.name, args.operation, args.box, data)
        if result['answer']:
            print(result['answer'])
        print('%s: the operation %s is complete.' % (result['vm'], args.operation))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        print('kk app %s: %s' % (args.name, error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
