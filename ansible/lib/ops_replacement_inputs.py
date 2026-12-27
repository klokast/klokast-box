"""Controller-local frozen replacement sources; current authority stays independent."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import shutil
import sys
import uuid

INSTANCE = Path('/home/smith/private/klokast/instance')


def run(argv, *, timeout=180):
    """Return the output of a command; a failure names the command and its native error text."""
    import command_failure
    argv = [str(v) for v in argv]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(' '.join(argv) + ' failed: ' + command_failure.detail(error)) from error
    if result.returncode:
        raise RuntimeError(' '.join(argv) + ' failed: ' + command_failure.detail(result))
    return result.stdout.strip()


def upstream(repo, *argv):
    """Read upstream main."""
    return run(['git', '-C', repo, *argv])


# The commits that a run of several operations in this process recorded at its start; see record_run.
RUN = {}


def record_run(*repos):
    """Record the upstream main commit of each of REPOS for a run of several operations.

    A nightly run updates one machine after the other for hours. Each approved revision()
    of this process then returns the recorded commit while the checkout still holds it and
    upstream main still contains it, so a later push does not stop the run. See
    doc/controller.md#frozen-inputs-and-recovery-repair.
    """
    for repo in repos:
        RUN.pop(os.path.realpath(repo), None)
        RUN[os.path.realpath(repo)] = revision(repo, True)


def revision(repo, approved=False):
    if run(['git', '-C', repo, 'status', '--porcelain']):
        raise RuntimeError('replacement inputs have uncommitted changes: ' + str(repo))
    commit = run(['git', '-C', repo, 'rev-parse', 'HEAD'])
    recorded = RUN.get(os.path.realpath(repo)) if approved else None
    if recorded:
        # The run executes from this checkout: it must not move under the run.
        if commit != recorded:
            raise RuntimeError('source changed during this run: ' + str(repo) + ' is at ' + commit[:12] +
                               ', and the run started at ' + recorded[:12])
        published(repo, commit)
    elif approved:
        remote = upstream(repo, 'ls-remote', 'origin', 'refs/heads/main').split()
        if not remote or remote[0] != commit:
            raise RuntimeError('source is not at approved upstream main: ' + str(repo))
    return commit


def moved():
    """Name the checkouts that moved since record_run; the run keeps the code and the Instance of its start."""
    current = {repo: revision(repo) for repo in RUN}
    return ', '.join(repo + ' from ' + RUN[repo][:12] + ' to ' + commit[:12]
                     for repo, commit in current.items() if commit != RUN[repo])


def published(repo, commit):
    """A recorded commit stays approved while upstream main still contains it.

    Later pushes do not withdraw it; a rewrite that drops it does.
    """
    remote = upstream(repo, 'ls-remote', 'origin', 'refs/heads/main').split()
    if not remote:
        raise RuntimeError('cannot read upstream main: ' + str(repo))
    if remote[0] == commit:
        return
    try:
        upstream(repo, 'fetch', '--quiet', 'origin', 'refs/heads/main')
    except RuntimeError as error:
        raise RuntimeError('cannot fetch upstream main to check the recorded source: ' + str(repo) + ' (' +
                           str(error) + ')') from error
    # Exit status 1 is the answer "not an ancestor"; another status is a failure.
    checked = subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', commit, 'FETCH_HEAD'],
                             capture_output=True, text=True, timeout=60)
    if checked.returncode == 1:
        raise RuntimeError('recorded source is no longer on upstream main; start a new update: ' + str(repo))
    if checked.returncode:
        import command_failure
        raise RuntimeError('cannot check the recorded source against upstream main: ' + str(repo) + ' (' +
                           command_failure.detail(checked) + ')')


def update_checkout(repo):
    """Fast-forward a clean controller checkout before a new worker imports it."""
    before = revision(repo)
    if run(['git', '-C', repo, 'branch', '--show-current']) != 'main':
        raise RuntimeError('controller source must be on main; preserve the current checkout: ' + str(repo))
    print('Checking controller source against upstream main: ' + str(repo), file=sys.stderr, flush=True)
    try:
        run(['git', '-C', repo, 'fetch', '--quiet', 'origin', 'refs/heads/main:refs/remotes/origin/main'], timeout=60)
    except RuntimeError as error:
        raise RuntimeError('cannot fetch controller source; check network and Git access: ' + str(repo) + ' (' +
                           str(error) + ')') from error
    latest = run(['git', '-C', repo, 'rev-parse', 'refs/remotes/origin/main'])
    try:
        run(['git', '-C', repo, 'merge', '--ff-only', '--no-edit', latest])
    except RuntimeError as error:
        raise RuntimeError('cannot fast-forward controller source; preserve local changes and divergent history: ' + str(repo) +
                           ' (' + str(error) + ')') from error
    if revision(repo) != latest:
        raise RuntimeError('controller source has unpublished commits; preserve them before updating: ' + str(repo))
    if latest != before:
        print('Fast-forwarded controller source: ' + before[:12] + ' -> ' + latest[:12], file=sys.stderr, flush=True)
    return latest


def checksum(value):
    return hashlib.sha512(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def save(path, value):
    temporary = path.with_name('.' + path.name + '-' + uuid.uuid4().hex)
    with temporary.open('x') as stream:
        temporary.chmod(0o600)
        json.dump(value, stream, sort_keys=True); stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try: os.fsync(descriptor)
    finally: os.close(descriptor)


def static_inventory(graph):
    variables = graph.get('_meta', {}).get('hostvars', {})
    def group(name, parents=()):
        if name in parents: raise RuntimeError('cyclic frozen inventory')
        row = graph.get(name, {})
        return {'hosts': {host: variables.get(host, {}) for host in row.get('hosts', [])},
                'vars': row.get('vars', {}),
                'children': {child: group(child, (*parents, name)) for child in row.get('children', [])}}
    return {'all': group('all')}


def freeze(repo, variables, *, configuration_key, root):
    config = variables[configuration_key]
    # The operation keeps the commits it recorded at its start. Pushes during
    # a long image build must not abort it.
    for source, field in ((repo, 'engine_commit'), (INSTANCE, 'instance_commit')):
        published(source, config[field])
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    token = uuid.uuid4().hex[:24]
    work = root / token; work.mkdir(mode=0o700)
    config['input_snapshot'] = token
    clone_trees(work, config, repo)
    # Render once from the recorded Instance and bind all host/group values.
    value = json.loads(run(['/usr/local/bin/klokast', 'inventory', '--instance', work / 'instance', '--json']))
    if value.get('valid') is not True: raise RuntimeError('frozen Instance inventory is invalid')
    inventory = static_inventory(value['projection']['inventory'])
    write_inventory(work, inventory)
    artifacts = {}
    vpn = variables.get('vpn_runtime')
    if vpn:
        directory = work/'artifacts'; directory.mkdir(mode=0o700)
        for key in ('vpn_egress_binary', 'vpn_egress_domain_list', 'vpn_egress_subscription_seed'):
            if key not in vpn: continue
            source = Path(vpn[key])
            if source.is_symlink() or not source.is_file() or source.stat().st_mode & 0o077:
                raise RuntimeError('VPN artifact must be a protected regular file')
            target = directory/key
            shutil.copyfile(source, target); target.chmod(0o600)
            artifacts[key] = {'sha512': hashlib.sha512(target.read_bytes()).hexdigest(), 'bytes': target.stat().st_size}
            vpn[key] = str(target)
    manifest = {'variables': variables, 'inventory': inventory}
    if artifacts: manifest['artifacts'] = artifacts
    save(work / 'manifest.json', manifest)
    return work, checksum(manifest)


def clone_trees(work, config, repo):
    """Check out the recorded public and Instance commits in WORK, from local checkouts only."""
    for source, name, field in ((repo, 'public', 'engine_commit'), (INSTANCE, 'instance', 'instance_commit')):
        run(['git', 'clone', '--quiet', '--no-hardlinks', '--no-checkout', source, work / name])
        try:
            run(['git', '-C', work / name, 'checkout', '--quiet', '--detach', config[field]])
        except RuntimeError as error:
            raise RuntimeError('the recorded ' + name + ' commit ' + config[field] + ' is not in ' + str(source) +
                               ': ' + str(error)) from error


def write_inventory(work, inventory):
    # Inventory policy remains part of the pinned public tree.
    directory = work / 'inventory'; directory.mkdir(mode=0o700)
    (directory / 'group_vars').symlink_to(work / 'public/ansible/inventory-policy/group_vars')
    save(directory / 'hosts.json', inventory)


# The code trees of a snapshot; a resume makes them again (rebuild).
TREES = ('public', 'instance', 'inventory')


def rebuild(work, config, inventory, source):
    """Make the code trees of a snapshot again from the recorded commits, offline.

    A snapshot is retained data: it outlives the controller root that froze it,
    and a tree in it can hold code or Git configuration that a later command
    runs. A resume reads only the manifest, which the protected dom0 record
    binds, and the checksummed artifacts. The trees come again from the public
    checkout of this root (SOURCE) and the Instance checkout. A gateway
    replacement resumes without network, so this never fetches.
    """
    for name in TREES:
        path = work / name
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
    clone_trees(work, config, source)
    write_inventory(work, inventory)


def recover(record, *, configuration_key, image_key, root, source=None):
    """Return the verified snapshot of an unfinished operation and its variables.

    The controller process that resumes passes SOURCE, the public checkout of
    its root: the trees are then made again (rebuild). The frozen process that
    it starts passes none and only verifies the trees.
    """
    config = record['requested_configuration']
    token = config.get('input_snapshot', '')
    if not re.fullmatch('[0-9a-f]{24}', token):
        raise RuntimeError('unfinished replacement has no verified source snapshot; refuse resume')
    work = root / token
    if work.is_symlink() or not work.is_dir() or work.stat().st_mode & 0o077:
        raise RuntimeError('replacement snapshot is absent or not private')
    manifest = json.loads((work / 'manifest.json').read_text())
    # The hash is bound by the protected dom0 record before disk allocation.
    if checksum(manifest) != record.get('inputs_sha512'):
        raise RuntimeError('replacement input snapshot checksum differs; refuse resume')
    saved = manifest['variables'][configuration_key]
    if saved != config or manifest['variables'][image_key] != record['image']:
        raise RuntimeError('replacement snapshot selects different inputs')
    if source is not None:
        rebuild(work, config, manifest['inventory'], source)
    for name, field in (('public', 'engine_commit'), ('instance', 'instance_commit')):
        if revision(work / name) != config[field]:
            raise RuntimeError('replacement source snapshot differs from recorded revision')
    if os.readlink(work / 'inventory/group_vars') != str(work / 'public/ansible/inventory-policy/group_vars'):
        raise RuntimeError('replacement inventory policy link changed')
    if json.loads((work / 'inventory/hosts.json').read_text()) != manifest['inventory']:
        raise RuntimeError('replacement inventory snapshot changed')
    for name, expected in manifest.get('artifacts', {}).items():
        if name not in ('vpn_egress_binary', 'vpn_egress_domain_list', 'vpn_egress_subscription_seed'):
            raise RuntimeError('snapshot contains an unknown VPN artifact')
        path = work/'artifacts'/name
        if (path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or
                path.stat().st_size != expected['bytes'] or hashlib.sha512(path.read_bytes()).hexdigest() != expected['sha512'] or
                manifest['variables']['vpn_runtime'].get(name) != str(path)):
            raise RuntimeError('frozen VPN artifact checksum or path differs')
    return work, manifest['variables']
