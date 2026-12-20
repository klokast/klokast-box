"""Same-VM state migration and retained mounts inside a networkless Xen guest."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

import vm_infrastructure_personalize as base
from vm_controller_state import CREDENTIALS, PRESERVE, PROVIDER_FILES
from vm_guest_identity import IDENTITY, create_identity, preserve_identity

DATA = Path('/srv/retained')
# The data volume holds files that an earlier root wrote: no device node or
# set-user-ID file on it takes effect. Each bind copies these flags from the
# data mount; verify() requires them. Not noexec: an interpreter ignores it, so
# it would not stop `python3 FILE`, and the frozen operation inputs run their
# own programs (doc/platform-updates.md#retained-controller-and-runner-state).
RETAINED_OPTIONS = 'defaults,nodev,nosuid'
RETAINED_FLAGS = ('nodev', 'nosuid')
DEVICE = '/dev/xvde'
EXTRA_OPS = ('home/smith/private/klokast/vm-replacement-inputs',
             'var/lib/klokast/ops-nightly')
DIRECTORIES = {'var/lib/tailscale', *EXTRA_OPS,
    *(p for p in PRESERVE if p.startswith(('var/lib/', 'var/log/'))),
    *('home/smith/private/klokast/' + p for p in
      ('vpn-egress', 'codex-archives', 'apps', 'evidence', 'nanokvm', 'air-maintenance')),
    *(p for p in PRESERVE if p.startswith('home/smith/private/klokast/logs/'))}


# The runner home keeps only work, discussions, logins and its own Git key. The
# image and the finalizer own shell, tmux, Git and SSH behavior, so each
# boot removes every other home entry, for example an edited ~/.bashrc.
AIR_HOME = ('src', '.codex', '.codex-archives', '.claude', '.claude.json', '.local/state/klokast',
            '.ssh/github-klokast-codex', '.ssh/github-klokast-codex.pub',
            '.ssh/github-klokast-plan', '.ssh/github-klokast-plan.pub', '.ssh/known_hosts',
            '.config/gh/hosts.yml', '.bash_history', '.terminfo')


# The boot binds these controller directories whole (bind_mappings), so that
# atomic file replacement works. Each boot keeps in them only the listed
# entries: a file that an earlier root wrote there, such as ~/.ssh/config, is
# removed before Tailscale or cron starts. The finalizer makes the Instance
# checkout again at each replacement. The boot binds each listed var/ directory
# alone; the same reset removes the var/ entries that the list no longer names,
# so a removed entry leaves no data on the volume. See
# doc/platform-updates.md#retained-controller-and-runner-state.
OPS_BOUND = ('home/neo/.ssh', 'home/smith/.ssh', 'home/smith/private/klokast', CREDENTIALS,
             'var/lib/klokast', 'var/log')
OPS_REMADE = ('home/smith/private/klokast/instance',)
# The root record of the removed entries; a new root starts without it.
OPS_REMOVED = Path('/var/lib/klokast/retained-removed.jsonl')


def ops_listed():
    return {p for p in (*PRESERVE, *EXTRA_OPS, *PROVIDER_FILES, *OPS_REMADE)
            if any(p.startswith(d + '/') for d in OPS_BOUND)}


def reset_ops(state, record=OPS_REMOVED):
    """Remove each entry of OPS_BOUND that no list names; append the removed paths to RECORD."""
    listed = ops_listed()
    removed = []
    for directory in OPS_BOUND:
        path = safe_path(state, directory)
        if not path.exists(): continue  # configure() binds only an existing directory
        keep = {p[len(directory) + 1:] for p in listed if p.startswith(directory + '/')}
        removed += [directory + '/' + r for r in reset_home(path, keep)]
    if removed:
        if record.is_symlink(): raise RuntimeError('retained removal record is a symbolic link: ' + str(record))
        fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'a') as stream:
            stream.write(json.dumps({'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                                     'removed': removed}, sort_keys=True) + '\n')
            stream.flush(); os.fsync(stream.fileno())
    return removed


def require_flags(mounts, targets):
    """Require RETAINED_FLAGS on each mount point of TARGETS in MOUNTS, the text of /proc/mounts."""
    options = {v.split()[1]: v.split()[3].split(',') for v in mounts.splitlines() if len(v.split()) > 3}
    for target in targets:
        missing = [flag for flag in RETAINED_FLAGS if flag not in options.get(target, [])]
        if missing:
            raise RuntimeError('infrastructure retained mount ' + target + ' lacks ' + ','.join(missing) +
                               ': its options are ' + ','.join(options.get(target, ['absent'])))


def mappings(role):
    if role == 'air':
        return {'home/agent': 'directory', 'var/lib/klokast/runner-archives': 'directory',
                'var/lib/tailscale': 'directory', 'var/lib/klokast/air': 'directory'}
    if role != 'ops':
        raise RuntimeError('infrastructure retained storage requires ops or air')
    return {p: 'directory' if p in DIRECTORIES else 'file'
            for p in (*PRESERVE, *EXTRA_OPS)
            if p not in IDENTITY or p == 'var/lib/tailscale'}


def bind_mappings(role):
    """Bind writable directories so native atomic file replacement still works."""
    if role == 'air': return mappings(role)
    return {p: 'directory' for p in ('home/neo/.ssh', 'home/smith/.ssh',
        'home/smith/private/klokast', CREDENTIALS, *(p for p in mappings(role) if p.startswith('var/')))}


def safe_path(root, relative):
    """Inspect parents without following guest-controlled links."""
    path = root
    for part in Path(relative).parts:
        if part in ('', '.', '..', '/'):
            raise RuntimeError('invalid retained state path')
        path /= part
        if path.is_symlink():
            raise RuntimeError('retained state mapping has a symbolic-link parent: ' + relative)
    return path


def atomic(path, value):
    if path.is_symlink():
        raise RuntimeError('retained state record is a symbolic link')
    temporary = path.with_name('.' + path.name + '.pending')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, sort_keys=True); stream.write('\n')
        stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(directory)
    finally: os.close(directory)


def copy_state(source, destination, kind):
    """Copy links as links; never traverse mounts or evaluate retained files."""
    if source.is_symlink() or not (source.is_dir() if kind == 'directory' else source.is_file()):
        raise RuntimeError('retained source has an unexpected type: ' + str(source))
    destination.parent.mkdir(parents=True, exist_ok=True)
    if kind == 'directory': destination.mkdir(exist_ok=True)
    suffix = '/' if kind == 'directory' else ''
    command = ['rsync', '-aHAXS', '--numeric-ids', '--one-file-system']
    # A resumed copy can remove only entries under this operation's own mapping.
    if kind == 'directory': command.append('--delete-delay')
    operands = ['--', str(source) + suffix, str(destination) + suffix]
    def transfer(arguments):
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=1200)
        if result.returncode:
            raise RuntimeError('retained state transfer failed: ' + result.stderr[-1000:])
        return result.stdout.strip()
    transfer(command + operands)
    changed = transfer(command + ['--dry-run', '--checksum', '--itemize-changes'] + operands)
    if changed:
        raise RuntimeError('retained state content or metadata verification failed')


def contract(value):
    role = value['role']; uuid.UUID(value['filesystem_uuid'])
    if (role not in ('ops', 'air') or not isinstance(value['accounts'], dict) or
            not re.fullmatch('[a-z0-9][a-z0-9-]{0,30}', value['box'])):
        raise RuntimeError('invalid infrastructure storage role or accounts')
    expected = {'neo', 'smith', 'minion'} if role == 'ops' else {'neo', 'agent'}
    if set(value['accounts']) != expected or value['accounts']['neo'] != [1000, 1000]:
        raise RuntimeError('infrastructure storage account set differs')
    accounts = list(value['accounts'].values())
    if (any(not isinstance(v, list) or len(v) != 2 or
            any(type(i) is not int or not 1000 <= i <= 60000 for i in v) for v in accounts) or
            len({v[0] for v in accounts}) != len(accounts) or
            len({v[1] for v in accounts}) != len(accounts)):
        raise RuntimeError('infrastructure numeric account identities conflict')
    return {'kind': 'klokast.infrastructure-storage.v1', 'box': value['box'],
            'role': role, 'filesystem_uuid': value['filesystem_uuid'],
            'accounts': value['accounts']}


def mount(value, *, initialize=False):
    expected = value['filesystem_uuid']; device = DEVICE
    actual = subprocess.run(['blkid', device], capture_output=True, text=True, timeout=30)
    if actual.returncode not in (0, 2):
        raise RuntimeError('cannot inspect the assigned infrastructure data disk')
    if not actual.stdout.strip():
        if not initialize: raise RuntimeError('retained filesystem is absent; refuse formatting')
        base.run(['mkfs.ext4', '-F', '-U', expected, device])
    elif 'UUID="' + expected + '"' not in actual.stdout or 'TYPE="ext4"' not in actual.stdout:
        raise RuntimeError('retained infrastructure filesystem identity differs')
    checked = subprocess.run(['e2fsck', '-f', '-p', device], capture_output=True, text=True, timeout=300)
    if checked.returncode not in (0, 1):
        raise RuntimeError('retained filesystem check requires intervention: ' + checked.stderr[-1000:] + checked.stdout[-1000:])
    base.run(['resize2fs', device])
    verify_capacity(device)
    if DATA.is_symlink(): raise RuntimeError('retained mount point is a symbolic link')
    DATA.mkdir(parents=True, exist_ok=True)
    if any(DATA.iterdir()): raise RuntimeError('retained mount would hide root files')
    base.run(['mount', '-t', 'ext4', '-o', 'nodev,nosuid', device, str(DATA)])
    DATA.chmod(0o711)


def verify_capacity(device):
    header = base.run(['dumpe2fs', '-h', device])
    fields = {key: re.findall(r'^' + key + r':\s*([0-9]+)\s*$', header, re.MULTILINE)
              for key in ('Block count', 'Block size')}
    if any(len(values) != 1 for values in fields.values()):
        raise RuntimeError('retained filesystem capacity is ambiguous')
    block_size = int(fields['Block size'][0])
    if block_size not in (1024, 2048, 4096):
        raise RuntimeError('retained filesystem block size is unsupported')
    device_bytes = int((Path('/sys/class/block') / Path(device).name / 'size').read_text()) * 512
    if int(fields['Block count'][0]) != device_bytes // block_size:
        raise RuntimeError('retained filesystem does not fill its assigned data device')


def seed(source, value):
    identity = contract(value)
    marker = DATA / 'platform-infrastructure-storage.json'
    receipt = DATA / 'platform-infrastructure-migration.json'
    assignment = dict(identity, source_machine=value['machine_id'], operation=value['operation'])
    creation = value.get('creation') is True
    if marker.exists():
        if creation: raise RuntimeError('a new controller data volume already holds retained state')
        if marker.is_symlink() or json.loads(marker.read_text()) != identity:
            raise RuntimeError('retained infrastructure ownership differs')
        if value['migrate'] and (receipt.is_symlink() or not receipt.is_file() or json.loads(receipt.read_text()) != assignment):
            raise RuntimeError('retained data was seeded by another migration; resume that operation or reconcile it explicitly')
        return  # Never restore an old root over already adopted state.
    if not value['migrate'] and not creation:
        raise RuntimeError('infrastructure state needs explicit first migration')
    progress = DATA / '.infrastructure-migration.json'
    if progress.exists():
        recorded = None if progress.is_symlink() else json.loads(progress.read_text())
        if recorded != assignment:
            # The engine starts an operation only when no other one is unfinished, so a
            # partial copy of another operation from this same source was abandoned.
            # Discard it and copy again; never adopt it.
            if not isinstance(recorded, dict) or dict(recorded, operation=None) != dict(assignment, operation=None):
                raise RuntimeError('retained state belongs to another unfinished migration')
            if (DATA / 'state').is_symlink(): raise RuntimeError('retained state root is a symbolic link')
            if (DATA / 'state').exists(): shutil.rmtree(DATA / 'state')
            atomic(progress, assignment)
    else:
        allowed = {'lost+found'}
        if value['role'] == 'ops' and not creation:
            legacy = DATA / 'platform-ops-data.json'
            if legacy.is_symlink() or not legacy.is_file() or json.loads(legacy.read_text()) != {
                    'box': value['box'], 'filesystem_uuid': value['filesystem_uuid']}:
                raise RuntimeError('controller mirror volume lacks its exact ownership record')
            allowed |= {'platform-ops-data.json', 'download-sources'}
        if any(p.name not in allowed for p in DATA.iterdir()):
            raise RuntimeError('unassigned infrastructure data volume contains files')
        atomic(progress, assignment)
    selected = mappings(value['role'])
    for relative, kind in selected.items():
        old = None if creation else safe_path(source, relative)
        target = safe_path(DATA / 'state', relative)
        if old is not None and old.exists(): copy_state(old, target, kind)
        elif kind == 'directory':
            target.mkdir(parents=True, exist_ok=True)
            account = 'agent' if value['role'] == 'air' and relative == 'home/agent' else 'smith' if value['role'] == 'ops' and relative != 'var/lib/tailscale' else 'neo'
            uid, gid = value['accounts'][account] if relative != 'var/lib/tailscale' else (0, 0)
            os.chown(target, uid, gid); target.chmod(0o700)
            if relative == 'var/lib/klokast/air':
                os.chown(target, 0, 0); target.chmod(0o755)
    for relative in ('home/neo/.ssh', 'home/smith/.ssh', 'home/smith/private/klokast',
                     'home/smith/private/klokast/logs') if value['role']=='ops' else ():
        target=safe_path(DATA/'state',relative); target.mkdir(parents=True,exist_ok=True)
        os.chown(target,*value['accounts']['neo' if relative.startswith('home/neo/') else 'smith'])
        target.chmod(0o700)
    if creation:
        # The bind of /var/lib/klokast/download-sources needs its source; the old path made it in ops-data.
        sources = DATA / 'download-sources'; sources.mkdir(mode=0o700)
        os.chown(sources, *value['accounts']['smith']); sources.chmod(0o700)
    state = DATA / 'state'; state.chmod(0o700)
    os.sync()
    atomic(receipt, assignment)
    atomic(marker, identity)
    progress.unlink(); os.sync()


def configure(value):
    identity = contract(value)
    entries = ['/dev/xvda / ext4 defaults 0 1',
               'UUID=' + value['filesystem_uuid'] + ' /srv/retained ext4 ' + RETAINED_OPTIONS + ' 0 2']
    bindings = {}
    for relative, kind in bind_mappings(value['role']).items():
        source = safe_path(DATA / 'state', relative)
        if not source.exists(): continue
        target = safe_path(Path('/'), relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        if kind == 'directory':
            target.mkdir(exist_ok=True)
            if any(target.iterdir()) and relative != 'var/lib/tailscale':
                raise RuntimeError('retained bind would hide unmanaged candidate files: ' + relative)
        else:
            target.touch(exist_ok=True)
        target.chmod(0)
        bindings[str(target)] = str(source)
        entries.append(str(source) + ' ' + str(target) + ' none bind 0 0')
    if value['role'] == 'ops':
        target = Path('/var/lib/klokast/download-sources'); target.mkdir(parents=True, exist_ok=True); target.chmod(0)
        bindings[str(target)] = str(DATA / 'download-sources')
        entries.append(str(DATA / 'download-sources') + ' ' + str(target) + ' none bind 0 0')
    else:
        archive = '/var/lib/klokast/runner-archives'
        target = DATA / 'state/home/agent/.codex-archives'
        if target.is_symlink(): raise RuntimeError('runner archive mount is a symbolic link')
        target.mkdir(exist_ok=True)
        entries.append(archive + ' /home/agent/.codex-archives none bind,ro 0 0')
    base.put('etc/fstab', '\n'.join(entries) + '\n')
    base.put('etc/klokast-' + value['role'] + '-storage.json', json.dumps(dict(identity, bindings=bindings), sort_keys=True) + '\n', 0o644)
    service = 'klokast-infrastructure-storage'
    # Probes use the read-only --verify; only the boot resets the runner home
    # and the bound controller directories.
    base.put('etc/init.d/' + service, '#!/sbin/openrc-run\ndepend() { need localmount; before tailscale crond; }\n'
             'start() { /usr/bin/python3 /usr/local/libexec/vm_infrastructure_storage.py --boot; }\n', 0o755)
    base.put('etc/conf.d/tailscale', 'no_logs_no_support=yes\nrc_need="localmount nftables ' + service + '"\n')
    base.put('etc/conf.d/crond', 'rc_need="localmount ' + service + '"\n')
    base.run(['rc-update', 'add', service, 'boot'])
    return identity


def finalize(value, source, retained=None):
    """Called after image personalization, with the old root mounted read-only.

    RETAINED, when given, runs with the retained state tree while the data volume is mounted."""
    identity = contract(value)
    creation = value.get('creation') is True
    if creation:
        # A new controller has no old root (doc/platform-updates.md#vm-creation).
        if (source is not None or value['role'] != 'ops' or value['machine_id'] is not None or
                value['migrate'] or not value['initialize']):
            raise RuntimeError('a creation has no source root, no migration and a new data volume')
    else:
        machine = source / 'etc/machine-id'
        observed = hashlib.sha512(machine.read_bytes()).hexdigest() if machine.exists() else None
        if observed != value['machine_id']: raise RuntimeError('source machine identity changed')
    if value['role'] == 'ops':
        # The guardian of another box stopped this controller before it migrates its state.
        guardian = value.get('guardian')
        if not isinstance(guardian, str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,30}', guardian) or guardian == value['box']:
            raise RuntimeError('only the guardian controller of another box may migrate controller state')
    mount(value, initialize=value['initialize'])
    try:
        seed(source, value)
        if value['role'] == 'ops':
            credentials = safe_path(DATA / 'state', CREDENTIALS)
            credentials.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chown(credentials, 0, 0); credentials.chmod(0o700)
        if creation:
            # The enrollment boot writes the Tailscale state; see doc/platform-updates.md#vm-creation.
            create_identity(Path('/'))
        else:
            preserve_identity(source, Path('/'), tailscale_source=DATA / 'state/var/lib/tailscale/tailscaled.state', require_ssh=value['role'] == 'ops')
        configure(value)
        if retained: retained(DATA / 'state')
        os.sync()
    finally: base.run(['umount', str(DATA)])
    return identity


def verify():
    role = os.uname().nodename.rsplit('-', 1)[-1]
    if role not in ('ops', 'air'): raise RuntimeError('unexpected infrastructure role')
    record = json.loads(Path('/etc/klokast-' + role + '-storage.json').read_text())
    expected = contract(record)
    if not os.path.ismount(DATA): raise RuntimeError('infrastructure retained volume is not mounted')
    if json.loads((DATA / 'platform-infrastructure-storage.json').read_text()) != expected:
        raise RuntimeError('infrastructure retained ownership differs')
    rows = [v.split() for v in Path('/proc/mounts').read_text().splitlines() if v.split()[1] == str(DATA)]
    if len(rows) != 1 or rows[0][2] != 'ext4' or 'UUID="' + record['filesystem_uuid'] + '"' not in base.run(['blkid', rows[0][0]]):
        raise RuntimeError('infrastructure retained filesystem differs')
    verify_capacity(rows[0][0])
    for target, source in record['bindings'].items():
        if not os.path.ismount(target) or not os.path.samefile(target, source):
            raise RuntimeError('infrastructure retained bind is missing or wrong: ' + target)
    require_flags(Path('/proc/mounts').read_text(), (str(DATA), *record['bindings']))
    if role == 'air' and not os.statvfs('/home/agent/.codex-archives').f_flag & os.ST_RDONLY:
        raise RuntimeError('runner archives must be mounted read-only')
    return expected


def reset_home(home, keep=AIR_HOME):
    """Remove each home entry that AIR_HOME does not retain. Return the removed paths.

    It runs before any login and never follows a link: a link is removed, also
    where a retained path needs a directory.
    """
    removed = []
    def prune(directory, prefix):
        for entry in sorted(os.scandir(directory), key=lambda e: e.name):
            relative = prefix + entry.name
            if relative in keep: continue
            if entry.is_dir(follow_symlinks=False):
                if any(path.startswith(relative + '/') for path in keep):
                    prune(entry.path, relative + '/'); continue
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
            removed.append(relative)
    try: prune(home, '')
    except OSError as error:
        raise RuntimeError('cannot remove non-retained entries; inspect ' + str(home) +
                           ' on the console: ' + str(error)) from error
    return removed


def workspace_lock(state=Path('/var/lib/klokast/air')):
    """Create the runner workspace lock once. Never replace it: open clients lock its inode."""
    path = state / 'workspace.lock'
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except FileExistsError:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError('runner workspace lock is not a regular file: ' + str(path)) from None
        return False
    os.fchown(descriptor, 0, 0); os.fchmod(descriptor, 0o644); os.close(descriptor)
    return True


if __name__ == '__main__':
    import sys
    if sys.argv[1:] not in (['--verify'], ['--boot']): raise SystemExit('Expected --verify or --boot')
    value = verify()
    if sys.argv[1:] == ['--boot'] and value['role'] == 'air':
        value = dict(value, removed_from_home=reset_home(safe_path(DATA / 'state', 'home/agent')),
                     workspace_lock_created=workspace_lock())
    if sys.argv[1:] == ['--boot'] and value['role'] == 'ops':
        value = dict(value, removed_from_retained=reset_ops(DATA / 'state'))
    print(json.dumps(value, sort_keys=True))
