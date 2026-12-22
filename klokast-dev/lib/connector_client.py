"""Declare the connector of an application in the Instance, after a confirmation."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import platform_client as client

# An apply job builds a VM in about 8 minutes; kk follows it this long, then names the command that follows it.
FOLLOW_DEADLINE = 2700
POLL = 15


def key_text(value):
    """Accept a public key or the path of its .pub file; drop the comment."""
    path = Path(value).expanduser()
    text = value if value.startswith('ecdsa-') else path.read_text()
    fields = text.split()
    if len(text.strip().splitlines()) != 1 or len(fields) < 2:
        raise ValueError('--key needs one ecdsa-sha2-nistp384 public key or the path of its .pub file')
    return ' '.join(fields[:2])


def show(report):
    source, request = report['source'], report['request']
    print('%s connector %s' % ({'add': 'Add the', 'update': 'Update the', 'remove': 'Remove the'}[request['action']], request['name']))
    client.bullet('Repository: ' + source['repository'])
    client.bullet('Commit: ' + source['commit'])
    client.bullet('Maintainer key%s: %s' % (' (new)' if report['new_key'] else '', report['key_fingerprint']))
    if request['action'] == 'remove':
        client.bullet('The application becomes %s. ' % report['desired_state'] + (
            'Its data stays: ' + ', '.join(report['data']) if report['data'] else 'It declares no data to keep.'))
        return
    placement = report['placement']
    where = {'single-box': [placement.get('box', '')],
             'active-passive': ['%s (active)' % placement.get('active', ''), '%s (passive)' % placement.get('passive', '')]}
    client.bullet('Placement: %s on %s' % (placement['mode'], ', '.join(where.get(placement['mode'], placement.get('boxes', [])))))
    for line in report.get('vm_addresses') or ():
        client.bullet('VM ' + line)
    print('New capabilities:' if report['added'] else 'No new capability.')
    for line in report['added']:
        client.bullet(line)
    if report['removed']:
        print('Capabilities that it no longer requests:')
        for line in report['removed']:
            client.bullet(line)


def confirm(question):
    if not sys.stdin.isatty():
        raise ValueError('this change needs a confirmation; run the command in a terminal')
    return input(question + ' [y/N] ').strip().lower() in ('y', 'yes')


def change(instance, request):
    owner = client.authority(instance)['platform_owner']
    data = json.dumps(request).encode()
    program = client.REMOTE_REPO + '/ansible/bin/platform-connector'
    report = client.remote('smith', owner + '-ops', [program, 'inspect'], data=data, timeout=600, show=True)
    show(report)
    if report['confirm'] and not confirm('Do you trust this maintainer with these capabilities?'
                                         if request['action'] != 'remove' else 'Remove this application?'):
        print('Nothing was changed.')
        return 1
    result = client.remote('smith', owner + '-ops', [program, 'publish', '--approval', report['approval']],
                           data=data, timeout=600, show=True)
    print('The Instance ' + ('is published: ' if result['changed'] else 'did not change: ') + result['commit'][:12])
    failed = []
    for box in client.declared_controllers(instance):
        if box == owner:
            continue
        try:
            client.remote('smith', box + '-ops', [client.REMOTE_REPO + '/ansible/bin/platform-instance', 'sync'],
                          timeout=600, show=True)
            client.bullet(box + '-ops uses the published Instance.')
        except (RuntimeError, subprocess.SubprocessError) as error:
            failed.append(box + '-ops still uses the previous Instance: ' + str(error))
    if failed:
        # A controller with the previous Instance would apply the previous declaration.
        raise RuntimeError('. '.join(failed) + '. Nothing was applied')
    apply(owner, request, result)
    return 0


def apply(owner, request, result):
    """Apply the published declaration: the Tailnet policy, then a job on the owner of each box with a VM.

    A removal runs its jobs first: the controller revokes a VM identity only while the policy declares its tag.
    """
    name, remove = request['name'], request['action'] == 'remove'
    program = client.REMOTE_REPO + '/ansible/bin/platform-connector-vm'
    def jobs(boxes):
        for box in boxes:
            job = client.remote('smith', box + '-ops', [program, 'apply', '--app', name, '--box', box, '--commit',
                                                        result['implementation'], *(['--remove'] if remove else [])],
                                timeout=600, show=True)
            follow(box, name, job, program)
    if remove:
        jobs(result['previous_boxes'])
    client.remote('smith', owner + '-ops', [client.REMOTE_REPO + '/ansible/bin/platform-apply', 'network', '--json'],
                  timeout=900, last_json=True, show=True)
    client.bullet('The Tailnet policy of the published Instance is applied.')
    if not remove:
        jobs(result['vm_boxes'])


def follow(box, name, job, program):
    """Show the steps of an apply job until it ends, or until the deadline."""
    host, operation = box + '-ops', job['operation']
    watch = '`tailscale ssh smith@%s %s status --operation %s`' % (host, program, operation)
    client.bullet('%s applies %s as the job %s.' % (host, name, operation))
    shown, end = None, time.monotonic() + FOLLOW_DEADLINE
    while True:
        if job['state'] in ('starting', 'running') and job['step'] != shown:
            client.bullet('%s: %s' % (host, job['step']))
            shown = job['step']
        if job['state'] == 'complete':
            client.bullet('%s: %s.' % (host, 'the VMs and the router rules of %s are removed' % name if job.get('action') == 'remove'
                                       else 'the VM of %s runs and its Tailnet identity is connected' % name))
            return
        if job['state'] in ('failed', 'interrupted'):
            for line in job.get('log_tail') or ():
                print('  | ' + line)
            raise RuntimeError('%s: the apply job %s is %s in the step %s: %s. Its log is %s on %s' % (
                host, operation, job['state'], job['step'], job.get('error', 'no detail'), job['log'], host))
        if time.monotonic() > end:
            raise RuntimeError('%s: the apply job %s still runs after %d minutes; follow it with %s' % (
                host, operation, FOLLOW_DEADLINE // 60, watch))
        time.sleep(POLL)
        try:
            job = client.remote('smith', host, [program, 'status', '--operation', operation], timeout=90)
        except (RuntimeError, subprocess.SubprocessError) as error:
            raise RuntimeError('cannot read the apply job %s: %s. The job continues on %s; follow it with %s' % (
                operation, error, host, watch)) from error


def main(argv=None):
    parser = argparse.ArgumentParser(prog='kk connector', description=__doc__)
    parser.add_argument('--instance', default=os.environ.get('KLOKAST_INSTANCE', ''), help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest='action', required=True)
    add = sub.add_parser('add', help='add the connector of a maintainer that you trust')
    add.add_argument('--repository', required=True, metavar='URL')
    add.add_argument('--box', action='append', dest='boxes', metavar='BOX', default=[],
                     help='a box of the placement; repeat it for more boxes (active, then passive)')
    update = sub.add_parser('update', help='select another commit or maintainer key')
    remove = sub.add_parser('remove', help='make the application absent and keep its data')
    for command in (add, update, remove):
        command.add_argument('name', metavar='NAME')
    for command in (add, update):
        command.add_argument('--commit', required=True, metavar='ID', help='the full commit ID')
        command.add_argument('--key', metavar='KEY', help='the public key of the maintainer or its .pub file; '
                             'without it, only a development deployment accepts a new connector')
    args = parser.parse_args(argv)
    try:
        request = {'action': args.action, 'name': args.name}
        if args.action != 'remove':
            request['commit'] = args.commit
            if args.key:
                request['maintainer-key'] = key_text(args.key)
        if args.action == 'add':
            request.update({'repository': args.repository, 'boxes': args.boxes})
        return change(args.instance, request)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        print('kk connector ' + args.action + ': ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
