"""Declare the connector of an application in the Instance, after a confirmation."""
import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time

import air
import connector_public
import controller_setup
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


# The user of a Bitcoin Core rpcauth line; the service of the Bitcoin connector checks the same characters.
RPC_USER = re.compile(r'[A-Za-z0-9._-]{1,64}')


def new_rpcauth(values):
    """The parameter ID and the user of each --new-rpcauth ID=USER; at most one."""
    if len(values) > 1:
        raise ValueError('give --new-rpcauth once')
    if not values:
        return None
    name, sep, user = values[0].partition('=')
    if not sep or not name or not RPC_USER.fullmatch(user):
        raise ValueError('--new-rpcauth needs ID=USER, with a USER of 1-64 characters A-Z a-z 0-9 . _ -')
    return name, user


def rpcauth_line(user, password, salt=None):
    """The rpcauth line of Bitcoin Core (share/rpcauth/rpcauth.py): USER:SALT$HMAC; it does not contain the password."""
    salt = salt or secrets.token_hex(16)
    digest = hmac.new(salt.encode(), password.encode(), hashlib.sha256).hexdigest()  # SHA-256 upstream: Bitcoin Core rpcauth
    return '%s:%s$%s' % (user, salt, digest)


def clipboard(text):
    """Put TEXT on the clipboard of the Mac through stdin, so that it is in no argument list."""
    if not shutil.which('pbcopy'):
        raise RuntimeError('pbcopy is missing: --new-rpcauth needs macOS')
    result = subprocess.run(['pbcopy'], input=text, text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError('pbcopy failed with exit status %d: %s' % (result.returncode, result.stderr.strip()[-500:]))


def save_password(password, title, user):
    """Let the family admin save PASSWORD in Apple Passwords, then check the saved copy.

    Apple Passwords has no command line, so the family admin pastes the password into a new entry.
    The clipboard is cleared before the check: the pasted value comes from Passwords.
    """
    if not sys.stdin.isatty():
        raise ValueError('--new-rpcauth needs a terminal')
    clipboard(password)
    print('A new password is on the clipboard. Save it in Passwords before the publication:')
    client.bullet('Open Passwords, click the + button (New Password).')
    client.bullet('Title: %s. User name: %s. Password: paste it (Command-V).' % (title, user))
    client.bullet('To give it to your Sparrow users, put it in a shared group. Then save.')
    try:
        input('Press Return when it is saved. ')
    finally:
        clipboard('')
    check = getpass.getpass('Copy the password from Passwords and paste it here (it does not show): ')
    if not hmac.compare_digest(check.encode(), password.encode()):
        raise ValueError('the pasted password differs from the new one; nothing was published. '
                         'Delete the entry "%s" in Passwords; a new run makes a new password' % title)
    client.bullet('The password in Passwords is correct. The Instance gets only its rpcauth line.')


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
    for line in report.get('parameters') or ():
        client.bullet('Parameter ' + line)
    print('New capabilities:' if report['added'] else 'No new capability.')
    for line in report['added']:
        client.bullet(line)
    if report['removed']:
        print('Capabilities that it no longer requests:')
        for line in report['removed']:
            client.bullet(line)


# The question of each action, and the advice below it.
QUESTIONS = {
    'add': ('You are installing a new application into your Klokast deployment.\n'
            'Check above the capabilities requested by this application.\n'
            'Do you want to continue with the installation?',
            'Only select "yes" if you trust the authors of this Klokast connector, '
            'and of the upstream codebase for the new application.'),
    'update': ('You are updating an application in your Klokast deployment.\n'
               'Check above the changes requested by this application.\n'
               'Do you want to continue with the update?',
               'Only select "yes" if you trust the authors of this Klokast connector, '
               'and of the upstream codebase for the application.'),
    'remove': ('Remove this application?', ''),
}


def confirm(question, advice=''):
    if not sys.stdin.isatty():
        raise ValueError('this change needs a confirmation; run the command in a terminal')
    return input(question + ' [y/N]' + ('\n' + advice + '\n' if advice else ' ')).strip().lower() in ('y', 'yes')


def change(instance, request, before_publish=None):
    owner = client.authority(instance)['platform_owner']
    data = json.dumps(request).encode()
    program = client.REMOTE_REPO + '/ansible/bin/platform-connector'
    report = client.remote('smith', owner + '-ops', [program, 'inspect'], data=data, timeout=600, show=True)
    show(report)
    if report['confirm'] and not confirm(*QUESTIONS[request['action']]):
        print('Nothing was changed.')
        return 1
    result = publish(instance, owner, [program, 'publish', '--approval', report['approval']], data, before_publish)
    try:
        apply(owner, request, result)
    except (RuntimeError, subprocess.SubprocessError) as error:
        # No nightly run applies a connector: name what is published and the steps that remain.
        raise RuntimeError('the Instance is published (%s), but the apply stopped: %s. No later run applies it. '
                           'When the cause is gone, run these steps in this order: %s' % (
                               result['commit'][:12], error, '; '.join(apply_steps(owner, request, result)))) from error
    return 0


def publish(instance, owner, argv, data, before_publish=None):
    """Publish a confirmed Instance change with ARGV on the platform owner; each controller then uses it."""
    # A controller that updates or does not answer would keep the previous Instance: stop before the publication.
    controllers = client.declared_controllers(instance)
    blocked = client.sync_instance(controllers)
    if blocked:
        raise RuntimeError('; '.join('%s-ops cannot take a new Instance now: %s' % item for item in blocked.items()) +
                           '. Nothing was published')
    if before_publish:
        before_publish()
    result = client.remote('smith', owner + '-ops', argv, data=data, timeout=600, show=True)
    print('The Instance ' + ('is published: ' if result['changed'] else 'did not change: ') + result['commit'][:12])
    others = [box for box in controllers if box != owner]
    behind = client.sync_instance(others)
    for box in others:
        if box not in behind:
            client.bullet(box + '-ops uses the published Instance.')
    if behind:
        # A controller with the previous Instance would apply the previous declaration.
        raise RuntimeError('. '.join('%s-ops still uses the previous Instance: %s' % item for item in behind.items()) +
                           '. Nothing was applied')
    return result


def runner_source(args):
    """kk air source: pin a commit of the runner setup after the operator's confirmation."""
    request = {'commit': args.commit}
    if args.repository:
        request['repository'] = args.repository
    if args.key:
        request['maintainer-key'] = key_text(args.key)
    owner = client.authority(args.instance)['platform_owner']
    data = json.dumps(request).encode()
    program = client.REMOTE_REPO + '/ansible/bin/platform-connector'
    report = client.remote('smith', owner + '-ops', [program, 'runner-inspect'], data=data, timeout=600, show=True)
    source, before = report['source'], report['before'] or {}
    print('Pin the runner setup' if report['changed'] else 'The runner setup has this pin already')
    client.bullet('Repository: ' + source['repository'])
    client.bullet('Commit: ' + source['commit'] + ('' if before.get('commit') in (None, source['commit'])
                                                   else ' (now ' + before['commit'] + ')'))
    client.bullet('Maintainer key%s: %s' % (' (new)' if report['new_key'] else '', report['key_fingerprint']))
    if not report['changed']:
        return 0
    if not confirm('Do you trust this commit to set up the AI runners?'):
        print('Nothing was changed.')
        return 1
    publish(args.instance, owner, [program, 'runner-publish', '--approval', report['approval']], data)
    return 0


def apply_steps(owner, request, result):
    """The commands of apply(), in its order, for an operator who finishes an apply that stopped."""
    name, remove = request['name'], request['action'] == 'remove'
    def job(box):
        return '`tailscale ssh smith@%s-ops %s/ansible/bin/platform-connector-vm apply --app %s --box %s --commit %s%s`' % (
            box, client.REMOTE_REPO, name, box, result['implementation'], ' --remove' if remove else '')
    network = ['`tailscale ssh smith@%s-ops %s/ansible/bin/platform-apply network --json`' % (owner, client.REMOTE_REPO)]
    if remove:
        return [job(box) for box in result['previous_boxes']] + network
    return network + [job(box) for box in result['vm_boxes']]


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


# The repository of a connector: its runner key (doc/airunner.md#git-credentials).
RUNNER_TOOL = '/home/agent/src/klokast/klokast-box/klokast-dev/bin/runner-connector-key'
REPOSITORY = re.compile(r'([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_][A-Za-z0-9_.-]{0,99})')
# ecdsa-sha2-nistp384: the CNSA 1.0 value of doc/cryptography.md for an SSH user key. Its blob is the
# key type, the curve name and one uncompressed P-384 point: 136 bytes.
RUNNER_KEY_BLOB = b'\x00\x00\x00\x13ecdsa-sha2-nistp384\x00\x00\x00\x08nistp384\x00\x00\x00\x61\x04'


def runner_key_valid(public_key):
    fields = public_key.split(' ')
    if len(fields) != 2 or fields[0] != 'ecdsa-sha2-nistp384' or not re.fullmatch(r'[A-Za-z0-9+/]{182}==', fields[1]):
        return False
    blob = base64.b64decode(fields[1])
    return len(blob) == 136 and blob.startswith(RUNNER_KEY_BLOB)
KEY_TITLE = 'klokast runner %s'


def repository_name(value):
    if not REPOSITORY.fullmatch(value) or value.endswith('.git'):
        raise ValueError('the repository must be OWNER/NAME, for example klokast/klokast-print, not ' + repr(value)[:120])
    return value


def runner_name(instance, runner):
    return air.select(air.runners(instance), runner)


def runner_key(runner, action, repository):
    """Run the key helper of the runner as agent; the private key stays there."""
    air.learn_host(runner)
    result = subprocess.run([*air.SSH, 'agent@' + runner, shlex.join(['python3', '-I', '-B', RUNNER_TOOL, action, repository])],
                            capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError('%s: %s' % (runner, (result.stderr.strip() or 'the key helper failed with exit status %d'
                                                 % result.returncode)[-1500:]))
    return json.loads(result.stdout)


def gh(*argv):
    """Run the GitHub CLI with the login of this MacBook; keep its native error."""
    if not shutil.which('gh'):
        raise RuntimeError('the GitHub CLI is missing: run `brew install gh`, then `gh auth login`')
    result = subprocess.run(['gh', *argv], capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError('`gh %s` failed with exit status %d: %s' % (
            ' '.join(argv[:3]), result.returncode, (result.stderr or result.stdout).strip()[-1500:]))
    return result.stdout


def fingerprint(public_key):
    digest = hashlib.sha256(base64.b64decode(public_key.split()[1])).digest()  # SHA-256 upstream: GitHub shows deploy keys so
    return 'SHA256:' + base64.b64encode(digest).decode().rstrip('=')


def repository_keys(repository):
    return json.loads(gh('api', 'repos/%s/keys' % repository))


def deploy_keys(repository, title):
    return [key for key in repository_keys(repository) if key['title'] == title]


def held_key(repository, runner):
    """Return the public key that RUNNER has for REPOSITORY, or None. It makes no key, unlike the key helper."""
    import connector_repo_list  # it imports this module
    path = '.ssh/klokast-connectors/%s.pub' % repository
    try:
        keys = connector_repo_list.runner_keys(runner)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise RuntimeError('%s: its keys were not read, so nothing was changed: %s' % (runner, error)) from error
    return next((key for key, found in keys.items() if found == path), None)


def granted(repository, runner, public_key):
    """Return whether PUBLIC_KEY, or None, can push to REPOSITORY; raise when a grant would fail. It changes nothing."""
    replace = 'kk connector repo revoke %s --runner %s, then kk connector repo grant %s --runner %s' % (
        repository, runner, repository, runner)
    if public_key is not None and not runner_key_valid(public_key):
        raise RuntimeError('%s has a %s key for %s, not ecdsa-sha2-nistp384. Replace it: %s' % (
            runner, public_key.split()[0][:40] if public_key else 'missing', repository, replace))
    title = KEY_TITLE % runner
    found = deploy_keys(repository, title)
    same = [key for key in found if public_key and key['key'].split()[:2] == public_key.split()]
    if found and not same:
        raise RuntimeError('%s has a deploy key titled "%s" (ID %s), but %s does not have that key. Replace it: %s' % (
            repository, title, ', '.join(str(key['id']) for key in found), runner, replace))
    if same and same[0]['read_only']:
        raise RuntimeError('the deploy key "%s" of %s is read-only. Replace it: %s' % (title, repository, replace))
    return bool(same)


def show_grant(repository, runner, public_key, already):
    client.bullet('%s can push to %s with its deploy key %s%s.' % (
        runner, repository, fingerprint(public_key), ' (already granted)' if already else ''))
    client.bullet('After the release: kk connector repo revoke %s --runner %s' % (repository, runner))


def grant_key(repository, runner):
    """Give RUNNER push access to REPOSITORY with its own deploy key."""
    public_key = runner_key(runner, 'public', repository)['public_key']
    already = granted(repository, runner, public_key)
    if not already:
        gh('api', '--method', 'POST', 'repos/%s/keys' % repository, '-f', 'title=' + KEY_TITLE % runner, '-f', 'key=' + public_key,
           '-F', 'read_only=false')
    show_grant(repository, runner, public_key, already)


# Each repository that kk creates starts with this prefix: the name shows on GitHub, in the Instance and
# in the controller copies that it belongs to Klokast (klokast-dev/README.md).
REPOSITORY_PREFIX = 'klokast-'


def repo(args):
    if args.repo_action == 'list':
        import connector_repo_list  # it imports this module
        return connector_repo_list.show(args.instance)
    repository = repository_name(args.repository)
    if args.repo_action == 'create' and not repository.partition('/')[2].startswith(REPOSITORY_PREFIX):
        name = repository.partition('/')[2]
        raise ValueError('the repository name %r does not start with %r. A repository that kk creates must start with it, '
                         'so that its name shows that it belongs to Klokast. Nothing was created. Use, for example: '
                         'kk connector repo create %s/%s%s' % (name, REPOSITORY_PREFIX, repository.partition('/')[0],
                                                               REPOSITORY_PREFIX, name))
    runner = runner_name(args.instance, args.runner) if args.runner else None
    if args.repo_action == 'revoke':
        found = deploy_keys(repository, KEY_TITLE % runner)
        for key in found:
            gh('api', '--method', 'DELETE', 'repos/%s/keys/%d' % (repository, key['id']))
        client.bullet('%s: %s' % (repository, 'the deploy key of %s is deleted' % runner if found else
                                  'no deploy key is titled "%s"' % (KEY_TITLE % runner)))
        # GitHub first: the access ends even if the runner cannot be reached.
        try:
            deleted = runner_key(runner, 'delete', repository)['deleted']
        except (RuntimeError, subprocess.SubprocessError, ValueError) as error:
            raise RuntimeError('%s, but %s did not delete its key: %s' % (
                'the GitHub access is revoked' if found else 'GitHub had no deploy key of ' + runner, runner, error)) from error
        client.bullet('%s: %s' % (runner, 'its key for %s is deleted' % repository if deleted else 'it had no key for ' + repository))
        return 0
    if args.repo_action == 'create':
        print('Create the repository ' + repository)
        client.bullet('Visibility: ' + ('private' if args.private else 'public'))
        client.bullet('Description: ' + args.description)
    else:
        # Before the question: a grant that exists or would fail needs no confirmation.
        public_key = held_key(repository, runner)
        if granted(repository, runner, public_key):
            show_grant(repository, runner, public_key, True)
            return 0
        print('Give %s push access to %s' % (runner, repository))
    client.bullet('Push access: a deploy key of %s, titled "%s"; its private key stays on %s' % (runner, KEY_TITLE % runner, runner)
                  if runner else 'Push access: only your GitHub access; no runner gets a key')
    if not confirm('Continue?'):
        print('Nothing was changed.')
        return 1
    if args.repo_action == 'create':
        gh('repo', 'create', repository, '--private' if args.private else '--public', '--description', args.description)
        client.bullet('https://github.com/%s is created.' % repository)
        if not runner:
            return 0
        try:
            grant_key(repository, runner)
        except (RuntimeError, subprocess.SubprocessError, ValueError) as error:
            raise RuntimeError('%s is created, but %s has no push access: %s. Give it with: kk connector repo grant %s --runner %s'
                               % (repository, runner, error, repository, runner)) from error
        return 0
    grant_key(repository, runner)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='kk connector', description=__doc__)
    parser.add_argument('--instance', default=os.environ.get('KLOKAST_INSTANCE', ''), help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest='action', required=True)
    add = sub.add_parser('add', help='add the connector of a maintainer that you trust')
    add.add_argument('--repository', required=True, metavar='URL')
    add.add_argument('--box', action='append', dest='boxes', metavar='BOX', default=[],
                     help='a box of the placement; repeat it for more boxes (active, then passive)')
    repos = sub.add_parser('repo', help='create and list the repositories on GitHub, and give a runner push access to them')
    repo_sub = repos.add_subparsers(dest='repo_action', required=True)
    create = repo_sub.add_parser('create', help='create the repository with your gh login; with --runner, then grant')
    create.add_argument('--private', action='store_true', help='a private repository; the default is public')
    create.add_argument('--description', default='Klokast connector', metavar='TEXT')
    grant = repo_sub.add_parser('grant', help='give the runner push access to an existing repository')
    revoke = repo_sub.add_parser('revoke', help='delete the deploy key of the runner, then its private key')
    repo_sub.add_parser('list', help='show the family and Klokast repositories, and which runner can push to each')
    for command in (create, grant, revoke):
        command.add_argument('repository', metavar='OWNER/NAME')
        command.add_argument('--runner', required=command is not create, metavar='NAME', help='the runner, for example k001-air')
    public = sub.add_parser('public', help='make the Cloudflare setup that publishes the application at HOSTNAME')
    public.add_argument('name', metavar='NAME')
    public.add_argument('hostname', metavar='HOSTNAME', help='the public name, for example www.example.com')
    public.add_argument('--redirect-apex', action='store_true', help='also redirect the domain, for example example.com, to HOSTNAME')
    public.add_argument('--box', metavar='BOX', help='the box of the VM, when the application runs on several boxes')
    public.add_argument('--service', default=connector_public.SERVICE, metavar='URL',
                        help='the web server in the VM; the default is ' + connector_public.SERVICE)
    update = sub.add_parser('update', help='select another commit or maintainer key')
    remove = sub.add_parser('remove', help='make the application absent and keep its data')
    for command in (add, update, remove):
        command.add_argument('name', metavar='NAME')
    for command in (add, update):
        command.add_argument('--commit', required=True, metavar='ID', help='the full commit ID')
        command.add_argument('--key', metavar='KEY', help='the public key of the maintainer or its .pub file; '
                             'without it, only a development deployment accepts a new connector')
        command.add_argument('--set', action='append', dest='parameters', metavar='ID=VALUE', default=[],
                             help='a parameter of the connector; an empty VALUE returns it to its default')
        command.add_argument('--new-rpcauth', action='append', dest='rpcauth', metavar='ID=USER', default=[],
                             help='make a new password for the Bitcoin Core RPC user USER, save it in Apple Passwords, '
                             'and set the parameter ID to its rpcauth line')
    args = parser.parse_args(argv)
    if args.action == 'repo':
        try:
            return repo(args)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            print('kk connector repo ' + args.repo_action + ': ' + str(error), file=sys.stderr)
            return 2
    try:
        if args.action == 'public':
            return connector_public.main(args, confirm)
        request = {'action': args.action, 'name': args.name}
        if args.action != 'remove':
            request['commit'] = args.commit
            if args.key:
                request['maintainer-key'] = key_text(args.key)
        if args.action == 'add':
            request.update({'repository': args.repository, 'boxes': args.boxes})
        if args.action != 'remove' and args.parameters:
            pairs = [item.partition('=') for item in args.parameters]
            if any(not sep or not name for name, sep, _ in pairs):
                raise ValueError('--set needs ID=VALUE')
            request['features'] = {name: value for name, _, value in pairs}
        before_publish = None
        rpcauth = new_rpcauth(args.rpcauth) if args.action != 'remove' else None
        if rpcauth:
            name, user = rpcauth
            if name in request.get('features', {}):
                raise ValueError('give the parameter %s with --set or with --new-rpcauth, not both' % name)
            password = secrets.token_urlsafe(32)
            request.setdefault('features', {})[name] = rpcauth_line(user, password)
            title = 'Klokast %s %s' % (args.name, name)
            before_publish = lambda: save_password(password, title, user)
        return change(args.instance, request, before_publish)
    except (controller_setup.SetupError, OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        print('kk connector ' + args.action + ': ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
