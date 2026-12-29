"""Image content of a connector VM; executes only in the isolated builder."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import appliance_common
from appliance_common import put

# loopback brings up lo before the default runlevel: the connector service starts before the network,
# and musl resolves even a bind to 0.0.0.0 only when 127.0.0.1 answers (AI_ADDRCONFIG).
RUNLEVELS = {'sysinit': ['devfs', 'dmesg', 'dev', 'mdev', 'hwdrivers'], 'boot': ['hostname', 'modules', 'localmount', 'loopback'],
             # klokast-containers exists only in an image with container images, klokast-operations only with an operation program.
             'default': ['klokast-storage', 'klokast-containers', 'klokast-network', 'klokast-operations'], 'shutdown': ['killprocs', 'mount-ro']}
# The account that runs the containers: rootless Podman maps container user 0 to it and the others to SUBIDS.
# These numbers own the files of the data disk, so they never change.
ACCOUNT, UID, SUBIDS = 'containers', 1000, (100000, 65536)
STORE = 'usr/lib/klokast/images'
# platform_resource_model.OPERATION_PORT; this module runs in the build VM.
OPERATION_PORT = 7700
CONTAINER_RUNTIME = ['podman', 'setpriv']
# klokast-storage grows the file system of the data disk with resize2fs. The seal removes e2fsprogs unless it is here.
DATA_DISK_RUNTIME = ['e2fsprogs', 'e2fsprogs-extra']
STORAGE_CONF = '''[storage]
driver = "overlay"
runroot = "/run/user/%d/containers"
graphroot = "/var/lib/containers/storage"
[storage.options]
additionalimagestores = ["/%s"]
''' % (UID, STORE)
# The process limits of a container are the VM itself. The log of a container is on the volatile /var.
CONTAINERS_CONF = '''[containers]
cgroups = "disabled"
log_size_max = 1048576
[engine]
events_logger = "none"
'''
# klokast-network loads the filter of filter_rules.
RUNTIME = ['nftables', 'alpine-baselayout', 'ifupdown-ng', 'busybox-mdev-openrc', 'busybox-openrc', 'linux-virt', 'ca-certificates']


def app_conf(config):
    """The shell variables of the connector service; the controller validated each value."""
    values = [('HOSTNAME', config['hostname']), ('DNS_NAME', config['dns_name']), ('TAG', config['tag']),
              ('GATEWAY', config['gateway']), ('TAILSCALE_PORT', str(config['tailscale_port'])), ('EXIT_NODE', str(int(config['exit_node']))), ('SERVICE', config['service']),
              ('LAN_SUBNET', config['lan_subnet']), ('DATA_DIR', config['data_dir']),
              ('ROLE', config['role']), ('PEER', config['peer'])]
    values += [('DEVICE_'+name.upper().replace('-', '_'), address) for name, address in sorted(config['devices'].items())]
    program = config['operation_program']
    if program:
        values += [('OPERATIONS', "'%s'" % ' '.join(config['operations'])), ('OPERATION_PROGRAM', program['path']),
                   ('OPERATION_USER', program['user'])]
    lines = ''.join('KLOKAST_%s=%s\n' % value for value in values)
    # A text parameter can hold $ or =: single quotes keep it literal when the service sources this file.
    for name, value in sorted(config.get('features', {}).items()):
        text = ('true' if value else 'false') if isinstance(value, bool) else str(value)
        if not re.fullmatch('[a-z0-9-]{1,63}', name) or not re.fullmatch('[A-Za-z0-9._:$/+=@-]{0,256}', text):
            raise RuntimeError('invalid connector parameter '+repr(name)[:80])
        lines += "KLOKAST_FEATURE_%s='%s'\n" % (name.upper().replace('-', '_'), text)
    return lines


def filter_rules(config):
    """The filter of the incoming traffic, from the compiled plan (doc/connectors.md#filter).

    It has its own table: the filter of the connector can refuse more, but it can allow nothing that this one refuses.
    """
    def tcp(match, ports):
        return [match+' tcp dport { '+', '.join(str(port) for port in ports)+' } accept'] if ports else []
    operations = [OPERATION_PORT] if config['operations'] else []
    rules = ['type filter hook input priority 0; policy drop;',
             # Another account of the VM cannot send an operation.
             *(['iifname "lo" tcp dport %d drop' % port for port in operations]), 'iifname "lo" accept',
             'ct state established,related accept', 'ct state invalid drop', 'ip protocol icmp accept', 'meta l4proto ipv6-icmp accept',
             'iifname "eth0" udp dport %d accept' % config['tailscale_port'],
             *tcp('iifname "tailscale0"', [*config['tailnet_ports'], *operations]),
             *tcp('iifname "eth0" ip saddr '+config['lan_subnet'], config['lan_ports'])]
    chains = {'input': rules, 'forward': ['type filter hook forward priority 0; policy drop;']}
    if config['exit_node']:
        # Exit DNS: clients query the peer API of tailscaled, which has no fixed port. The connector filters the forwarded traffic.
        rules.append('iifname "tailscale0" tcp dport 1024-65535 accept')
        del chains['forward']
    return 'table inet klokast {\n'+''.join('\tchain '+name+' {\n'+''.join('\t\t'+rule+'\n' for rule in lines)+'\t}\n'
                                            for name, lines in chains.items())+'}\n'


def base_files(config, inputs):
    """The boot, network and identity of the VM belong to the Platform. Return name: (content, mode)."""
    hostname, text = config['hostname'], lambda name: (inputs/name).read_text()
    return {
        'etc/hostname': (hostname+'\n', 0o644),
        'etc/hosts': ('127.0.0.1 localhost\n::1 localhost\n', 0o644),
        'etc/network/interfaces': (config['network_interfaces'], 0o644),
        'etc/resolv.conf': ('nameserver '+config['gateway']+'\n', 0o644),
        'etc/fstab': ('/dev/xvda1 / ext4 ro 0 0\n', 0o644),
        'etc/modules': ('tun\nxen-netfront\n', 0o644),
        'etc/mkinitfs/mkinitfs.conf': ('features="base ext4 virtio xen"\n', 0o644),
        'etc/inittab': ('::sysinit:/sbin/openrc sysinit\n::sysinit:/sbin/openrc boot\n::wait:/sbin/openrc default\n'
                        '::shutdown:/sbin/openrc shutdown\n', 0o644),
        'etc/conf.d/hostname': ('hostname="'+hostname+'"\n', 0o644),
        'etc/klokast-app.conf': (app_conf(config), 0o644),
        'etc/klokast.nft': (filter_rules(config), 0o644),
        'etc/init.d/klokast-storage': (text('klokast-storage.openrc'), 0o755),
        'etc/init.d/klokast-network': (text('klokast-network.openrc'), 0o755),
        'usr/local/libexec/klokast-storage': (text('klokast-storage'), 0o755),
        'usr/local/libexec/klokast-network': (text('klokast-network'), 0o755),
        'usr/local/libexec/app-selftest': (text('app-selftest'), 0o755),
        **(container_files(text) if config['containers'] else {}),
        **({'etc/init.d/klokast-operations': (text('klokast-operations.openrc'), 0o755),
            'usr/local/libexec/klokast-operation': (text('klokast-operation'), 0o755)} if config['operation_program'] else {})}


def container_files(text):
    return {
        'etc/modules': ('tun\noverlay\nxen-netfront\n', 0o644),
        'etc/init.d/klokast-containers': (text('klokast-containers.openrc'), 0o755),
        'usr/local/libexec/klokast-containers': (text('klokast-containers'), 0o755),
        'usr/local/bin/klokast-podman': (text('klokast-podman'), 0o755),
        'etc/containers/storage.conf': (STORAGE_CONF, 0o644),
        'etc/containers/containers.conf': (CONTAINERS_CONF, 0o644),
        # The VM runs only the images of its sealed root: it refuses each pull.
        'etc/containers/policy.json': ('{"default":[{"type":"reject"}]}\n', 0o644),
        'etc/subuid': ('%s:%d:%d\n' % (ACCOUNT, *SUBIDS), 0o644),
        'etc/subgid': ('%s:%d:%d\n' % (ACCOUNT, *SUBIDS), 0o644)}


def refuse_platform_target(target, base):
    if target.lstrip('/') in base or target.startswith('/etc/runlevels/'):
        raise RuntimeError('the connector file '+target+' belongs to the Platform')


def fix_accounts(root, accounts):
    """Give each declared account, and the group of its name, its number, in the account files and on the files of the image.

    A package takes the next free number, so another package can change it. The files of the data
    disk keep their numbers (doc/connectors.md#accounts).
    """
    rows = {name: [line.split(':') for line in (root/'etc'/name).read_text().splitlines()] for name in ('passwd', 'group')}
    users, groups = {}, {}
    for entry in accounts:
        name, number = entry['name'], str(entry['number'])
        for kind, changed in (('passwd', users), ('group', groups)):
            if any(row[2] == number for row in rows[kind]):
                raise RuntimeError('accounts: '+number+' is already in use in /etc/'+kind)
            for row in rows[kind]:
                if row[0] == name:
                    changed[row[2]], row[2] = number, number
        if number not in users.values():
            raise RuntimeError('accounts: no package makes the account '+name)
    for row in rows['passwd']:
        row[3] = groups.get(row[3], row[3])
    for name, lines in rows.items():
        (root/'etc'/name).write_text(''.join(':'.join(row)+'\n' for row in lines))
    device = root.lstat().st_dev
    for directory, names, files in os.walk(root):
        # The build has /proc, /sys and /dev of its own VM below the root.
        names[:] = [name for name in names if os.lstat(os.path.join(directory, name)).st_dev == device]
        for path in (os.path.join(directory, name) for name in [*names, *files]):
            info = os.lstat(path)
            owner = [int(changed.get(str(old), old)) for changed, old in ((users, info.st_uid), (groups, info.st_gid))]
            if owner != [info.st_uid, info.st_gid]:
                os.lchown(path, *owner)
                # A change of the owner removes the set-ID bits.
                if not stat.S_ISLNK(info.st_mode): os.chmod(path, stat.S_IMODE(info.st_mode))


def configure(root, manifest, config, inputs):
    base = base_files(config, inputs)
    fix_accounts(root, config['accounts'])
    for entry in config['files']:
        refuse_platform_target(entry['target'], base)
        path = root/entry['target'].lstrip('/')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_bytes((inputs/entry['name']).read_bytes())
        path.chmod(int(entry['mode'], 8))
    for name, (content, mode) in base.items():
        put(root, name, content, mode)
    if not (root/'etc/init.d'/config['service']).is_file():
        raise RuntimeError('no package or connector file installs /etc/init.d/'+config['service'])
    if config['operation_program']:
        user = config['operation_program']['user']
        if not any(line.startswith(user+':') for line in (root/'etc/passwd').read_text().splitlines()):
            raise RuntimeError('operation_program: no package makes the account '+user)
    for directory in (root/'etc/runlevels').glob('*'):
        if directory.is_dir():
            for path in directory.iterdir():
                path.unlink()
    for level, services in RUNLEVELS.items():
        for service in services + ([config['service']] if level == 'default' else []):
            if (root/'etc/init.d'/service).exists():
                path = root/'etc/runlevels'/level/service
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to('/etc/init.d/'+service)
    put(root, 'etc/klokast-app-image.json', json.dumps(manifest, sort_keys=True)+'\n')
    for name in ('machine-id', 'ssh'):
        path = root/'etc'/name
        if path.is_dir(): shutil.rmtree(path)
        else: path.unlink(missing_ok=True)


def add_account(root):
    """Add the account of the containers with its fixed number."""
    for name, line in (('passwd', '%s:x:%d:%d::/run/containers-home:/sbin/nologin' % (ACCOUNT, UID, UID)),
                       ('group', '%s:x:%d:' % (ACCOUNT, UID)), ('shadow', ACCOUNT + ':!::0:::::')):
        path = root/'etc'/name
        lines = path.read_text().splitlines()
        if any(old.split(':')[0] == ACCOUNT or name != 'shadow' and old.split(':')[2] == str(UID) for old in lines):
            raise RuntimeError('a package already uses the account '+ACCOUNT+' or the number '+str(UID)+' in /etc/'+name)
        path.write_text('\n'.join([*lines, line])+'\n')


def mapped(argv, environment):
    """Run ARGV as root of a user namespace with the user mapping of rootless Podman.

    So the files of the store have the owners that rootless Podman expects. With other owners it copies
    each layer to the writable store at the first start.
    """
    ready, go = os.pipe(), os.pipe()
    child = os.fork()
    if child == 0:
        try:
            os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNS)
            os.write(ready[1], b'1')
            os.read(go[0], 1)
            os.setresgid(0, 0, 0)
            os.setgroups([])
            os.setresuid(0, 0, 0)
            os.execve(argv[0], argv, environment)
        except OSError as error:
            print('cannot start '+argv[0]+' in a user namespace: '+str(error), flush=True)
        os._exit(127)
    os.close(ready[1])
    if os.read(ready[0], 1):
        for name in ('uid_map', 'gid_map'):
            Path('/proc/%d/%s' % (child, name)).write_text('0 %d 1\n1 %d %d\n' % (UID, *SUBIDS))
        os.write(go[1], b'1')
    status = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    for descriptor in (ready[0], *go):
        os.close(descriptor)
    if status:
        # The native error text is on the console of the build VM.
        raise RuntimeError(' '.join(argv)[-300:]+' failed with exit status '+str(status))


def import_containers(root, containers, device):
    """Import the frozen images from DEVICE into the read-only store of the image. No image content runs.

    Podman checks each layer against its digest in the manifest; the digest of the manifest is in the capsule.
    """
    store, work = root/STORE, root/'.klokast-import'
    # Podman needs both, also for an import.
    Path('/dev/shm').mkdir(exist_ok=True)
    subprocess.run(['mount', '-t', 'tmpfs', '-o', 'mode=1777,nosuid,nodev', 'tmpfs', '/dev/shm'], check=True)
    subprocess.run(['mount', '-t', 'cgroup2', 'cgroup2', '/sys/fs/cgroup'], check=True)
    for path in (store, work, Path('/run/lock'), Path('/run/containers-import')):
        path.mkdir(parents=True)
        os.chown(path, UID, UID)
    # The layers are on the target disk, not in the memory of the build VM.
    with open(device, 'rb') as stream, tarfile.open(fileobj=stream, mode='r|') as archive:
        archive.extractall(work/'images', filter='data')
    environment = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/run/containers-import', 'TMPDIR': str(work)}
    podman = ['/usr/bin/podman', '--root', str(store), '--runroot', '/run/containers-import/run', '--tmpdir',
              '/run/containers-import/tmp', '--storage-driver', 'overlay', '--events-backend', 'none']
    for image in containers:
        layout = work/'images'/image['name']
        raw = (layout/'manifest.json').read_bytes()
        if hashlib.sha256(raw).hexdigest() != image['manifest']:  # SHA-256 upstream: OCI image digests
            raise RuntimeError('the manifest of the container image '+image['name']+' differs from its digest')
        (layout/'version').write_text('Directory Transport Version: 1.1\n')
        mapped([*podman, 'pull', '--quiet', 'dir:'+str(layout)], environment)
        mapped([*podman, 'tag', json.loads(raw)['config']['digest'], 'localhost/'+image['name']+':sealed'], environment)
        shutil.rmtree(layout)
    shutil.rmtree(work)
    subprocess.run(['umount', '/dev/shm', '/sys/fs/cgroup'], check=True)


def seal(root, manifest):
    config = json.loads(Path('/inputs/appliance.json').read_text())
    runtime = [*RUNTIME, *(CONTAINER_RUNTIME if config['containers'] else ()), *(DATA_DISK_RUNTIME if config['data_dir'] else ())]
    # A tag selects only the repository of the build; the sealed image has no APK.
    return appliance_common.seal(root, 'app', sorted({*runtime, *(name.removesuffix('@testing') for name in config['packages'])}),
                                 permitted=('usr/bin/podman',) if config['containers'] else ())
