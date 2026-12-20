"""Role configuration for ops and air using the common retained root finalizer."""
import contextlib
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

import vm_infrastructure_personalize as base
import vm_infrastructure_storage as storage


# The controller source: Git bundles of the frozen public and Instance commits on
# the read-only disk xvdf (doc/controller.md#controller-source).
SOURCE_DEVICE = Path('/dev/xvdf')
SOURCE_READONLY = Path('/sys/class/block/xvdf/ro')
SOURCE_MEMBERS = {'public.bundle': 256 * 1024**2, 'instance.bundle': 64 * 1024**2, 'collection.tar.gz': 16 * 1024**2}
# The frozen community.general collection (vm_control_toolchains); the ops-controller
# role installs it the same way (ansible-toolchain.yml).
COLLECTIONS = Path('/usr/local/share/klokast/ansible')
COLLECTION_CACHE = Path('/var/cache/klokast/ansible')
VERSION = re.compile(r'[0-9]+[.][0-9]+[.][0-9]+')
PUBLIC = Path('/home/smith/src/klokast/klokast-box')
PUBLIC_ORIGIN = 'https://github.com/klokast/klokast-box.git'
PRIVATE = 'home/smith/private/klokast'
COMMIT = re.compile('[0-9a-f]{40}')
# The numeric accounts of a new controller; the same as on the controllers of 2026-12-20.
CREATION_ACCOUNTS = {'neo': [1000, 1000], 'smith': [1002, 1002], 'minion': [1003, 1003]}
INSTANCE_ORIGIN = re.compile(r'(git@github[.]com:|ssh://git@ssh[.]github[.]com:443/)[A-Za-z0-9][A-Za-z0-9-]{0,38}/klokast-instance[.]git')


# The controller files that the guardian renders from inventory values
# (roles/ops-controller/tasks/rendered-files.yml) and from the nightly schedule
# selection (nightly-schedule.yml): path, mode, owner, group.
OPS_FILES = {'etc/conf.d/ntpd': (0o644, 'root', 'root'),
             'etc/ssh/ssh_config.d/20-klokast-tailnet-hosts.conf': (0o644, 'root', 'root'),
             'etc/ssh/ssh_config.d/10-klokast-github.conf': (0o644, 'root', 'root'),
             'etc/ssh/ssh_known_hosts': (0o644, 'root', 'root'),
             'etc/sudoers.d/10-smith-tailscale': (0o440, 'root', 'root'),
             'etc/sudoers.d/10-smith-secret-authority': (0o440, 'root', 'root'),
             'etc/sudoers.d/20-minion-immich': (0o440, 'root', 'root'),
             'etc/sudoers.d/20-minion-nextcloud': (0o440, 'root', 'root'),
             'etc/doas.d/20-klokast-controller.conf': (0o600, 'root', 'root'),
             'usr/local/sbin/platform-print-appliance': (0o755, 'root', 'root'),
             'etc/crontabs/smith': (0o600, 'root', 'root'),
             'usr/local/sbin/ops-controller-nightly': (0o755, 'root', 'root'),
             'etc/subuid': (0o644, 'root', 'root'),
             'etc/subgid': (0o644, 'root', 'root'),
             'var/lib/klokast/approved-state/README': (0o640, 'root', 'minion'),
             'home/smith/.gitconfig': (0o644, 'smith', 'smith')}


# The syntax check of each rendered file that has one; the role uses the same checks.
CHECKS = {**{name: ['/usr/sbin/visudo', '-cf'] for name in OPS_FILES if name.startswith('etc/sudoers.d/')},
          'etc/doas.d/20-klokast-controller.conf': ['/usr/bin/doas', '-C'],
          'usr/local/sbin/platform-print-appliance': ['/bin/sh', '-n'],
          'usr/local/sbin/ops-controller-nightly': ['/bin/sh', '-n']}


def validate_ops_files(value):
    """Require exactly the declared controller files, each with its declared mode and owner."""
    files = value['infrastructure_creation'].get('ops_files')
    if files is None:
        return
    if not isinstance(files, dict) or set(files) != {'/' + name for name in OPS_FILES}:
        raise RuntimeError('the rendered controller files differ from the declared list')
    for name, (mode, owner, group) in OPS_FILES.items():
        entry = files['/' + name]
        if (not isinstance(entry, dict) or set(entry) != {'content', 'mode', 'owner', 'group'} or
                (entry['mode'], entry['owner'], entry['group']) != (format(mode, '04o'), owner, group) or
                not isinstance(entry['content'], str) or not entry['content'] or len(entry['content']) > 65536 or
                '\0' in entry['content']):
            raise RuntimeError('the rendered controller file /' + name + ' is invalid')


def write_ops_files(value, root=Path('/')):
    """Write the rendered controller files with numeric owners; check each sudoers file."""
    files = value['infrastructure_creation'].get('ops_files')
    if files is None:
        return
    ids = {'root': (0, 0), 'smith': tuple(value['accounts']['smith']), 'minion': tuple(value['accounts']['minion'])}
    for name, (mode, owner, group) in sorted(OPS_FILES.items()):
        target = root / name
        if target.parent.is_symlink() or target.is_symlink():
            raise RuntimeError('controller file path is unsafe: /' + name)
        if not target.parent.is_dir():
            target.parent.mkdir(parents=True); os.chown(target.parent, 0, 0); target.parent.chmod(0o755)
        handle, temporary = tempfile.mkstemp(prefix='.ops-file-', dir=target.parent)
        try:
            with os.fdopen(handle, 'w') as stream:
                os.fchown(stream.fileno(), ids[owner][0], ids[group][1]); os.fchmod(stream.fileno(), mode)
                stream.write(files['/' + name]['content'])
            if name in CHECKS:
                base.run([*CHECKS[name], temporary])
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise


def validate_source(value):
    source = value.get('controller_source')
    if source is None: return
    if (value['role'] != 'ops' or not isinstance(source, dict) or
            set(source) != {'public_commit', 'instance_commit', 'instance_origin', 'collection'} or
            not all(isinstance(source[k], str) and COMMIT.fullmatch(source[k]) for k in ('public_commit', 'instance_commit')) or
            not isinstance(source['instance_origin'], str) or not INSTANCE_ORIGIN.fullmatch(source['instance_origin'])):
        raise RuntimeError('the controller source names no valid public commit, Instance commit and Instance origin')
    collection = source['collection']
    if (not isinstance(collection, dict) or set(collection) != {'version', 'artifact'} or
            not isinstance(collection['version'], str) or not VERSION.fullmatch(collection['version']) or
            not isinstance(collection['artifact'], dict) or set(collection['artifact']) != {'filename', 'sha256'} or
            collection['artifact']['filename'] != 'community-general-' + collection['version'] + '.tar.gz' or
            not isinstance(collection['artifact']['sha256'], str) or
            not re.fullmatch('[0-9a-f]{64}', collection['artifact']['sha256'])):
        raise RuntimeError('the controller source names no valid collection release')


def unpack_source(directory):
    """Copy the two bundles from the read-only source disk into DIRECTORY."""
    if SOURCE_READONLY.read_text().strip() != '1':
        raise RuntimeError('the controller source disk must be attached read-only')
    seen = set()
    with SOURCE_DEVICE.open('rb') as stream, tarfile.open(fileobj=stream, mode='r|') as archive:
        for member in archive:
            if (member.name not in SOURCE_MEMBERS or member.name in seen or not member.isreg() or
                    not 0 < member.size <= SOURCE_MEMBERS[member.name]):
                raise RuntimeError('the controller source archive has an unexpected member: ' + member.name[:80])
            seen.add(member.name)
            with archive.extractfile(member) as data, (directory / member.name).open('xb') as target:
                shutil.copyfileobj(data, target)
    if seen != set(SOURCE_MEMBERS):
        raise RuntimeError('the controller source archive lacks ' + ', '.join(sorted(set(SOURCE_MEMBERS) - seen)))


def git(owner, *argv, accepted=(0,)):
    """Run Git as OWNER with no hooks and no user or system configuration; return the result."""
    command = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *map(str, argv)]
    environment = {'HOME': '/home/smith', 'PATH': '/usr/bin:/bin', 'GIT_CONFIG_GLOBAL': '/dev/null',
                   'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'}
    result = subprocess.run(command, user=owner[0], group=owner[1], extra_groups=[], env=environment,
                            capture_output=True, text=True, timeout=900)
    if result.returncode not in accepted:
        raise RuntimeError(('git ' + ' '.join(map(str, argv)))[:300] + ' failed with exit status ' + str(result.returncode) +
                           ': ' + (result.stderr or result.stdout).strip()[-1000:])
    return result


def select(owner, checkout, bundle, commit):
    """Fetch BUNDLE into CHECKOUT and check out COMMIT on main."""
    git(owner, '-C', checkout, 'fetch', '-q', bundle, 'HEAD')
    fetched = git(owner, '-C', checkout, 'rev-parse', 'FETCH_HEAD').stdout.strip()
    if fetched != commit:
        raise RuntimeError(bundle.name + ' names ' + fetched + ', not the frozen commit ' + commit)
    git(owner, '-C', checkout, 'checkout', '-q', '-B', 'main', commit)
    git(owner, '-C', checkout, 'config', 'branch.main.remote', 'origin')
    git(owner, '-C', checkout, 'config', 'branch.main.merge', 'refs/heads/main')


def install_public(owner, bundles, commit):
    """Clone the frozen public commit into the new root, which has no public checkout."""
    for path in (PUBLIC.parent.parent, PUBLIC.parent):
        path.mkdir(exist_ok=True); os.chown(path, *owner); path.chmod(0o750)
    if PUBLIC.exists() or PUBLIC.is_symlink():
        raise RuntimeError('the candidate root already has a public checkout: ' + str(PUBLIC))
    git(owner, 'init', '-q', '-b', 'main', PUBLIC)
    git(owner, '-C', PUBLIC, 'remote', 'add', 'origin', PUBLIC_ORIGIN)
    select(owner, PUBLIC, bundles / 'public.bundle', commit)


@contextlib.contextmanager
def retained_private(state):
    """Bind the retained private directory at its path in the new root, as the boot does.

    The retained state root is root-only (0700), so smith reaches the retained
    files only through this bind.
    """
    target = Path('/') / PRIVATE
    base.run(['mount', '-o', 'bind', str(storage.safe_path(state, PRIVATE)), str(target)])
    try: yield target
    finally: base.run(['umount', str(target)])


# The static controller files of the public tree; the ops-controller role installs the same list.
TREE_FILES = 'ansible/roles/ops-controller/files/tree-files.json'
TREE_PREFIXES = ('/usr/local/sbin/', '/usr/local/bin/', '/usr/local/libexec/klokast/', '/usr/local/lib/klokast/',
                 '/usr/local/share/klokast/', '/etc/init.d/', '/etc/ssh/ssh_config.d/', '/usr/local/libexec/alpine_mirrors.py')
TREE_MODES = {'0600': 0o600, '0644': 0o644, '0700': 0o700, '0755': 0o755}
TREE_KEYS = {'kind', 'files', 'modules', 'directories', 'boot_services', 'default_services'}
DIRECTORY_PREFIXES = ('/etc/klokast', '/etc/sudoers.d', '/etc/tailscale-auth', '/home/smith/', '/home/minion/',
                      '/usr/local/', '/var/lib/klokast', '/var/cache/klokast', '/var/log/klokast')
DIRECTORY_MODES = {'0700': 0o700, '0750': 0o750, '0755': 0o755, '2770': 0o2770}
OWNERS = ('root', 'smith', 'minion')
# An absolute path; a name can start with a dot, but no part is . or ..
DIRECTORY_PATH = re.compile(r'(/(?![.][.]?(?:/|$))[A-Za-z0-9_.][A-Za-z0-9_.+-]*)+')
SAFE_PATH = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*(/[A-Za-z0-9_][A-Za-z0-9_.+-]*)*')


def tree_source(public, relative):
    """Return the regular file RELATIVE of the public tree; no part of its path is a symbolic link."""
    if not isinstance(relative, str) or not SAFE_PATH.fullmatch(relative):
        raise RuntimeError('invalid controller tree source: ' + repr(relative)[:120])
    path = public / relative
    if path.resolve() != path or path.is_symlink() or not path.is_file():
        raise RuntimeError('controller tree source is not a regular file of the public tree: ' + relative)
    return path


def tree_destination(root, absolute):
    if (not isinstance(absolute, str) or not absolute.startswith(TREE_PREFIXES) or
            not SAFE_PATH.fullmatch(absolute[1:])):
        raise RuntimeError('invalid controller tree destination: ' + repr(absolute)[:120])
    return root / absolute[1:]


def put_tree_file(source, target, mode):
    """Write SOURCE to TARGET as root with MODE; create missing parent directories (root, 0755)."""
    missing = []
    parent = target.parent
    while not parent.exists() and not parent.is_symlink():
        missing.append(parent); parent = parent.parent
    for directory in reversed(missing):
        directory.mkdir(); os.chown(directory, 0, 0); directory.chmod(0o755)
    if target.parent.resolve() != target.parent or target.is_symlink() or (target.exists() and not target.is_file()):
        raise RuntimeError('controller tree destination is unsafe: ' + str(target))
    handle, temporary = tempfile.mkstemp(prefix='.tree-', dir=target.parent)
    try:
        with os.fdopen(handle, 'wb') as stream:
            os.fchown(stream.fileno(), 0, 0); os.fchmod(stream.fileno(), mode)
            stream.write(source.read_bytes())
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def tree_value(public=PUBLIC):
    value = json.loads(tree_source(public, TREE_FILES).read_text())
    if (not isinstance(value, dict) or value.get('kind') != 'klokast.ops-tree-files.v1' or
            set(value) - {'_comment'} != TREE_KEYS):
        raise RuntimeError('invalid controller tree file list: ' + TREE_FILES)
    for entry in value['directories']:
        if (not isinstance(entry, dict) or set(entry) != {'path', 'owner', 'group', 'mode'} or
                not isinstance(entry['path'], str) or not entry['path'].startswith(DIRECTORY_PREFIXES) or
                not DIRECTORY_PATH.fullmatch(entry['path']) or entry['owner'] not in OWNERS or
                entry['group'] not in OWNERS or entry['mode'] not in DIRECTORY_MODES):
            raise RuntimeError('invalid controller directory entry: ' + repr(entry)[:200])
    return value


def under(relative, binds):
    return any(relative == b or relative.startswith(b + '/') for b in binds)


def make_directories(entries, accounts, base, binds, retained):
    """Create each listed directory with its owner and mode under BASE.

    RETAINED selects the directories under a retained bind (BINDS, relative
    paths): the boot binds the retained copy over the root one, so it must
    carry the owner and mode. A missing parent becomes root 0755. No part of a
    path may be a symbolic link.
    """
    ids = {'root': (0, 0), 'smith': tuple(accounts['smith']), 'minion': tuple(accounts['minion'])}
    for entry in sorted(entries, key=lambda v: v['path']):
        relative = entry['path'][1:]
        if under(relative, binds) != retained:
            continue
        current = base
        for part in relative.split('/'):
            current = current / part
            if current.is_symlink() or (current.exists() and not current.is_dir()):
                raise RuntimeError('controller directory path is unsafe: ' + str(current))
            if not current.exists():
                current.mkdir(); os.chown(current, 0, 0); current.chmod(0o755)
        os.chown(current, ids[entry['owner']][0], ids[entry['group']][1])
        current.chmod(DIRECTORY_MODES[entry['mode']])


def install_tree(public=PUBLIC, root=Path('/')):
    """Install the static controller files of the cloned public tree into the new root; return their number."""
    value = tree_value(public)
    count = 0
    for entry in value['files']:
        if not isinstance(entry, dict) or set(entry) != {'source', 'destination', 'mode'} or entry['mode'] not in TREE_MODES:
            raise RuntimeError('invalid controller tree file entry: ' + repr(entry)[:200])
        put_tree_file(tree_source(public, entry['source']), tree_destination(root, entry['destination']),
                      TREE_MODES[entry['mode']])
        count += 1
    for entry in value['modules']:
        if not isinstance(entry, dict) or set(entry) != {'source', 'destination'}:
            raise RuntimeError('invalid controller module entry: ' + repr(entry)[:200])
        directory = public / entry['source']
        if not SAFE_PATH.fullmatch(entry['source']) or directory.resolve() != directory or not directory.is_dir():
            raise RuntimeError('controller module source is not a directory of the public tree: ' + entry['source'])
        modules = sorted(p.name for p in directory.glob('*.py'))
        if not modules: raise RuntimeError('controller module source has no module: ' + entry['source'])
        for name in modules:
            put_tree_file(tree_source(public, entry['source'] + '/' + name),
                          tree_destination(root, entry['destination'] + '/' + name), 0o644)
            count += 1
    for runlevel, names in (('boot', value['boot_services']), ('default', value['default_services'])):
        for name in names:
            if not isinstance(name, str) or not re.fullmatch('[a-z][a-z0-9-]*', name) or \
                    not (root / 'etc/init.d' / name).is_file():
                raise RuntimeError('controller service has no installed init script: ' + repr(name)[:80])
            link = root / 'etc/runlevels' / runlevel / name
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists(): link.unlink()
            link.symlink_to('/etc/init.d/' + name)
    return count


def ansible_tool(argv, collections):
    """Run an Ansible tool offline that reads only the private collection path; keep its native error."""
    home = Path(tempfile.mkdtemp(prefix='ansible-home-', dir='/var/tmp'))
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=300, cwd='/', env={
            'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': str(home), 'LANG': 'C.UTF-8',
            # Alpine's ansible package bundles collections in site-packages; read only the private path.
            'ANSIBLE_COLLECTIONS_PATH': str(collections), 'ANSIBLE_COLLECTIONS_SCAN_SYS_PATH': 'false'})
    finally:
        shutil.rmtree(home)
    if result.returncode:
        raise RuntimeError(' '.join(argv) + ' failed with exit status ' + str(result.returncode) + ': ' +
                           (result.stderr or result.stdout).strip()[-1000:])
    return result.stdout


def install_collection(archive, collection, collections=COLLECTIONS, cache=COLLECTION_CACHE):
    """Install the frozen collection ARCHIVE offline and select it as the current collection."""
    artifact = collection['artifact']
    # The source disk is outside the configuration digest, so the frozen digest names it.
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()  # SHA-256 upstream: Galaxy publishes it (doc/cryptography.md)
    if digest != artifact['sha256']:
        raise RuntimeError('the collection archive has SHA-256 ' + digest + ', not the frozen ' + artifact['sha256'])
    target = collections / collection['version']
    for directory in (collections, target, cache):
        directory.mkdir(parents=True, exist_ok=True); os.chown(directory, 0, 0); directory.chmod(0o755)
    cached = cache / artifact['filename']
    shutil.copyfile(archive, cached); os.chown(cached, 0, 0); cached.chmod(0o644)
    ansible_tool(['/usr/bin/ansible-galaxy', 'collection', 'install', str(cached), '--no-deps',
                  '--collections-path', str(target)], target)
    for path in [target, *target.rglob('*')]:
        if path.is_symlink(): continue
        os.chown(path, 0, 0)
        path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
    manifest = target / 'ansible_collections/community/general/MANIFEST.json'
    with tarfile.open(cached) as stream:
        if manifest.read_bytes() != stream.extractfile('MANIFEST.json').read():
            raise RuntimeError('the installed collection manifest differs from the frozen archive')
    ansible_tool(['/usr/bin/ansible-galaxy', 'collection', 'verify', 'community.general:' + collection['version'],
                  '--offline', '--collections-path', str(target)], target)
    if 'allow_pipelining' not in ansible_tool(['/usr/bin/ansible-doc', '-t', 'become', 'community.general.doas', '--json'], target):
        raise RuntimeError('the installed collection has no doas pipelining option')
    link = collections / ('.current-' + collection['version'])
    if link.is_symlink(): link.unlink()
    link.symlink_to(target)
    os.replace(link, collections / 'current')


def publish_mirror(root=Path('/')):
    """Write the Alpine mirror of the image repositories for local container recipes."""
    for line in (root / 'etc/apk/repositories').read_text().splitlines():
        match = re.fullmatch(r'(https://[a-z0-9.-]+/alpine)/v[0-9]+[.][0-9]+/[a-z]+', line.strip())
        if match:
            target = root / 'etc/klokast-alpine-mirror'
            target.write_text(match.group(1) + '\n'); target.chmod(0o644)
            return match.group(1)
    raise RuntimeError('the image repositories name no HTTPS Alpine mirror: /etc/apk/repositories')


# The Instance transport of a controller: the command of roles/ops-controller/tasks/instance.yml.
INSTANCE_SSH = ('ssh -i {} -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes '
                '-p 443 -o Hostname=ssh.github.com -o HostKeyAlias=github.com')
INSTANCE_WRITE_KEY = 'home/smith/.ssh/github-klokast-instance-write'
INSTANCE_READ_KEY = 'home/smith/.ssh/github-klokast-instance'


def make_read_key(state, owner, box):
    """Make the Instance read key of a created controller in its retained ~/.ssh.

    The operator registers its public key as a GitHub deploy key with
    klokast-dev controller setup (doc/platform-updates.md#vm-creation).
    """
    key = storage.safe_path(state, INSTANCE_READ_KEY)
    if key.exists() or key.is_symlink():
        raise RuntimeError('a created controller already has an Instance read key: ' + INSTANCE_READ_KEY)
    completed = subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', box + '-ops Instance reader',
                                '-f', str(key)], capture_output=True, text=True, timeout=120)
    if completed.returncode:
        raise RuntimeError('ssh-keygen of the Instance read key failed: ' + (completed.stderr or completed.stdout)[-1000:])
    for path, mode in ((key, 0o600), (key.with_name(key.name + '.pub'), 0o644)):
        os.chown(path, *owner); path.chmod(mode)


def instance_key(state):
    """The retained key of the Instance checkout: the write key of a development controller, else the read key."""
    write = storage.safe_path(state, INSTANCE_WRITE_KEY)
    if not write.is_symlink() and write.is_file() and write.stat().st_size:
        return '/' + INSTANCE_WRITE_KEY
    return '/' + INSTANCE_READ_KEY


def make_instance(owner, bundles, source, private, key):
    """Make the Instance checkout in PRIVATE again, at the frozen commit, from the bundle.

    The retained checkout is data of the old root. Its Git configuration can
    start a command (core.fsmonitor, a filter driver), so no Git command runs in
    it: it is deleted. The old root reported no local changes before the
    replacement started (vm_control_updates.require_clean_instance).
    """
    checkout = private / 'instance'
    if checkout.is_symlink() or checkout.is_file():
        checkout.unlink()
    elif checkout.exists():
        shutil.rmtree(checkout)
    git(owner, 'init', '-q', '-b', 'main', checkout)
    git(owner, '-C', checkout, 'remote', 'add', '-t', 'main', 'origin', source['instance_origin'])
    select(owner, checkout, bundles / 'instance.bundle', source['instance_commit'])
    git(owner, '-C', checkout, 'config', 'core.sshCommand', INSTANCE_SSH.format(key))


def validate(value):
    if set(value) - {'controller_source'} != {'kind', 'box', 'role', 'root_partition', 'source_files', 'accounts',
                      'infrastructure_creation', 'infrastructure_storage'}:
        raise RuntimeError('infrastructure finalizer inputs are incomplete')
    if value['kind'] != 'klokast.vm-service-finalize.v1' or value['role'] not in ('ops', 'air'):
        raise RuntimeError('invalid infrastructure finalizer role')
    public = base.validate(value['infrastructure_creation'])
    data = value['infrastructure_storage']
    storage.contract(data)
    if (public['role'] != value['role'] or public['box'] != value['box'] or
            data['role'] != value['role'] or data['box'] != value['box'] or
            data['accounts'] != value['accounts'] or value['root_partition'] not in ('', '3') or
            not re.fullmatch('[0-9a-f]{24}', data.get('operation', '')) or
            data.get('migrate') is not False or type(data.get('initialize')) is not bool):
        raise RuntimeError('infrastructure finalizer target or storage differs')
    if 'creation' in data:
        # A new controller: no old root, declared accounts (doc/platform-updates.md#vm-creation).
        if (data['creation'] is not True or value['role'] != 'ops' or value['source_files'] != {} or
                value['root_partition'] != '' or value['accounts'] != CREATION_ACCOUNTS or
                data['machine_id'] is not None or not data['initialize'] or
                public.get('replacement', {}).get('accounts') != {n: CREATION_ACCOUNTS[n] for n in ('smith', 'minion')}):
            raise RuntimeError('a controller creation requires no source root, the declared accounts and a new data volume')
    elif not isinstance(value['source_files'], dict) or set(value['source_files']) != {'etc/passwd', 'etc/group'}:
        raise RuntimeError('infrastructure finalizer requires source account evidence')
    if any(not isinstance(v,str) or not re.fullmatch('[0-9a-f]{128}',v) for v in value['source_files'].values()):
        raise RuntimeError('invalid infrastructure source checksum')
    validate_source(value)
    validate_ops_files(value)
    return value


def reconstruct(value, source):
    """Personalize the new root from the old root SOURCE, or, for a creation, from the declaration only."""
    public = value['infrastructure_creation']; data = value['infrastructure_storage']
    if source is not None:
        users = {p[0]: [int(p[2]), int(p[3])] for row in (source/'etc/passwd').read_text().splitlines()
                 if (p := row.split(':'))[0] in value['accounts']}
        if users != value['accounts']:
            raise RuntimeError('source infrastructure numeric accounts changed')
    base.finalize(public, hashlib.sha512(json.dumps(public, sort_keys=True).encode()).hexdigest())
    if source is not None:
        shadow = {r.split(':')[0]: r.split(':')[1] for r in (source/'etc/shadow').read_text().splitlines()}
        for name in value['accounts']:
            base.run(['chpasswd', '-e'], input=name + ':' + shadow[name] + '\n')
    # A created controller has locked passwords: Tailscale SSH is its only login.
    if value['role'] == 'ops':
        base.put('etc/klokast/deployment.json', '{"schema_version":1,"lifecycle":"development"}\n')
        for name in ('home/smith/.ssh', 'home/smith/private', 'home/smith/private/klokast'):
            p=Path('/')/name; p.mkdir(parents=True,exist_ok=True); p.chmod(0o700)
            os.chown(p,*value['accounts']['smith'])
        write_ops_files(value)
    else:
        # Account creation installs only image-owned skeleton files. A home bind
        # must not hide unexpected data already present in a candidate image.
        home=Path('/home/agent')
        for path in home.iterdir():
            skeleton=Path('/etc/skel')/path.name
            if path.is_symlink() or not path.is_file() or not skeleton.is_file() or path.read_bytes()!=skeleton.read_bytes():
                raise RuntimeError('runner image contains unexpected home state')
            path.unlink()
    Path('/home/neo/.ssh/authorized_keys').unlink(missing_ok=True)
    controller = value.get('controller_source')
    if controller is None:
        return {'infrastructure_storage':storage.finalize(data,source)}
    owner = value['accounts']['smith']
    bundles = Path(tempfile.mkdtemp(prefix='controller-source-', dir='/var/tmp'))
    try:
        os.chown(bundles, *owner)
        unpack_source(bundles)
        for name in SOURCE_MEMBERS: os.chown(bundles / name, *owner)
        install_public(owner, bundles, controller['public_commit'])
        install_tree()
        install_collection(bundles / 'collection.tar.gz', controller['collection'])
        binds = tuple(storage.bind_mappings('ops'))
        make_directories(tree_value()['directories'], value['accounts'], Path('/'), binds, retained=False)
        publish_mirror()
        if 'smith' not in grp.getgrnam('minion').gr_mem:
            base.run(['addgroup', 'smith', 'minion'])  # smith publishes approved application grants.
        def retained(state):
            make_directories(tree_value()['directories'], value['accounts'], state, binds, retained=True)
            if source is None:
                make_read_key(state, owner, value['box'])
            key = instance_key(state)
            with retained_private(state) as private:
                make_instance(owner, bundles, controller, private, key)
        identity=storage.finalize(data,source,retained=retained)
    finally:
        shutil.rmtree(bundles)
    return {'infrastructure_storage':identity}
