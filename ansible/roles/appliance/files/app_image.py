"""Image content of a connector VM; executes only in the isolated builder."""
import json
from pathlib import Path
import re
import shutil
import appliance_common
from appliance_common import put

# loopback brings up lo before the default runlevel: the connector service starts before the network,
# and musl resolves even a bind to 0.0.0.0 only when 127.0.0.1 answers (AI_ADDRCONFIG).
RUNLEVELS = {'sysinit': ['devfs', 'dmesg', 'dev', 'mdev', 'hwdrivers'], 'boot': ['hostname', 'modules', 'localmount', 'loopback'],
             'default': ['klokast-storage', 'klokast-network'], 'shutdown': ['killprocs', 'mount-ro']}
RUNTIME = ['alpine-baselayout', 'ifupdown-ng', 'busybox-mdev-openrc', 'busybox-openrc', 'linux-virt', 'ca-certificates']


def app_conf(config):
    """The shell variables of the connector service; the controller validated each value."""
    values = [('HOSTNAME', config['hostname']), ('DNS_NAME', config['dns_name']), ('TAG', config['tag']),
              ('GATEWAY', config['gateway']), ('EXIT_NODE', str(int(config['exit_node']))), ('SERVICE', config['service']),
              ('LAN_SUBNET', config['lan_subnet']), ('DATA_DIR', config['data_dir'])]
    values += [('DEVICE_'+name.upper().replace('-', '_'), address) for name, address in sorted(config['devices'].items())]
    lines = ''.join('KLOKAST_%s=%s\n' % value for value in values)
    # A text parameter can hold $ or =: single quotes keep it literal when the service sources this file.
    for name, value in sorted(config.get('features', {}).items()):
        text = ('true' if value else 'false') if isinstance(value, bool) else str(value)
        if not re.fullmatch('[a-z0-9-]{1,63}', name) or not re.fullmatch('[A-Za-z0-9._:$/+=@-]{0,256}', text):
            raise RuntimeError('invalid connector parameter '+repr(name)[:80])
        lines += "KLOKAST_FEATURE_%s='%s'\n" % (name.upper().replace('-', '_'), text)
    return lines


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
        'etc/init.d/klokast-storage': (text('klokast-storage.openrc'), 0o755),
        'etc/init.d/klokast-network': (text('klokast-network.openrc'), 0o755),
        'usr/local/libexec/klokast-storage': (text('klokast-storage'), 0o755),
        'usr/local/libexec/klokast-network': (text('klokast-network'), 0o755),
        'usr/local/libexec/app-selftest': (text('app-selftest'), 0o755)}


def configure(root, manifest, config, inputs):
    base = base_files(config, inputs)
    for entry in config['files']:
        name = entry['target'].lstrip('/')
        if name in base or name.startswith('etc/runlevels/'):
            raise RuntimeError('the connector file '+entry['target']+' belongs to the Platform')
        path = root/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_bytes((inputs/entry['name']).read_bytes())
        path.chmod(int(entry['mode'], 8))
    for name, (content, mode) in base.items():
        put(root, name, content, mode)
    if not (root/'etc/init.d'/config['service']).is_file():
        raise RuntimeError('no package or connector file installs /etc/init.d/'+config['service'])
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


def seal(root, manifest):
    config = json.loads(Path('/inputs/appliance.json').read_text())
    # A tag selects only the repository of the build; the sealed image has no APK.
    return appliance_common.seal(root, 'app', sorted({*RUNTIME, *(name.removesuffix('@testing') for name in config['packages'])}))
