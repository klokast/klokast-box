"""VPN gateway reconstruction on a fresh image inside the isolated finalizer.

The finalizer makes the new root complete before its first boot: the gateway
serves at boot, so its update needs no network after the old gateway stops.
See doc/vpn-egress.md#clean-reconstruction-and-retention.
"""
import copy
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
from urllib.parse import urlsplit
import uuid

import vm_infrastructure_personalize as personalize

from vm_guest_identity import preserve_identity

RECORD_KIND = 'klokast.vpn-egress-record.v1'
DEVICE = '/dev/xvde'
DATA_BYTES = 64 * 1024**2
# Files that the controller renders from the frozen public checkout: the
# files of the vpn-egress-runtime role and of its vm-dns role. The health probe
# requires the DNS files.
SERVICE_FILES = {'etc/init.d/vpn-egress': 0o755, 'etc/nftables.nft': 0o600,
                 'etc/klokast/dns-filter.nft': 0o644, 'etc/network/if-up.d/10-klokast-dns': 0o755,
                 'usr/local/bin/vpn-egress-relays': 0o750}
# The Mihomo caches that a first migration takes from the old root.
CACHES = ('proxies', 'rules')
CACHE_LIMIT = 16 * 1024**2
MIHOMO_LIMIT = 128 * 1024**2
HEX = re.compile('[0-9a-f]{128}')


def service_account(uid, gid):
    # Check every retained numeric identity before any mutation.
    for lookup, key in ((pwd.getpwuid, uid), (pwd.getpwnam, 'vpn-egress')):
        try: user = lookup(key)
        except KeyError: continue
        if (user.pw_name, user.pw_uid, user.pw_gid) != ('vpn-egress', uid, gid):
            raise RuntimeError('fresh image reuses the VPN numeric account identity')
    for lookup, key in ((grp.getgrgid, gid), (grp.getgrnam, 'vpn-egress')):
        try: group = lookup(key)
        except KeyError: continue
        if (group.gr_name, group.gr_gid) != ('vpn-egress', gid):
            raise RuntimeError('fresh image reuses the VPN numeric group identity')
    try: grp.getgrnam('vpn-egress')
    except KeyError: personalize.run(['addgroup', '-g', str(gid), 'vpn-egress'])
    try: pwd.getpwnam('vpn-egress')
    except KeyError:
        personalize.run(['adduser', '-D', '-H', '-u', str(uid), '-G', 'vpn-egress',
                         '-h', '/var/lib/vpn-egress', '-s', '/sbin/nologin', 'vpn-egress'])


def config_digest(config):
    """The checksum of a configuration; platform_vpn_egress.config_digest is the same function."""
    return hashlib.sha512(json.dumps(config, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def validate_service(value):
    """Validate the optional service inputs; return True when they are present."""
    service, storage = value.get('vpn_service'), value.get('vpn_storage')
    if service is None and storage is None:
        return False
    try:
        valid = (isinstance(service, dict) and set(service) == {'config', 'config_sha512', 'mihomo_sha512', 'files'} and
                 isinstance(service['config'], str) and
                 all(isinstance(service[k], str) and HEX.fullmatch(service[k]) for k in ('config_sha512', 'mihomo_sha512')) and
                 isinstance(service['files'], dict) and set(service['files']) == set(SERVICE_FILES) and
                 all(isinstance(v, str) and v and '\0' not in v for v in service['files'].values()) and
                 isinstance(storage, dict) and set(storage) == {'uuid', 'initialize'} and
                 type(storage['initialize']) is bool and isinstance(storage['uuid'], str) and
                 str(uuid.UUID(storage['uuid'])) == storage['uuid'])
        if valid:
            assemble_config(json.loads(service['config']), None)
    except (ValueError, TypeError, KeyError, AttributeError):
        valid = False
    if not valid:
        raise RuntimeError('VPN service installation inputs are invalid')
    if storage['initialize'] and 'etc/vpn-egress/config.yml' not in value['source_files']:
        raise RuntimeError('a first VPN data migration requires the checksum of the old gateway configuration')
    return True


def assemble_config(public, record):
    """Put the record values into the public configuration of platform_vpn_egress.public_config.

    Without a record, only check the placeholders.
    """
    provider = public['proxy-providers']['relays']
    policy = public['dns']['nameserver-policy']
    if (public['secret'] is not None or provider['url'] is not None or provider['path'] is not None or
            next(iter(policy), None) != ''):
        raise ValueError('the public VPN configuration lacks its record placeholders')
    if record is None:
        return None
    url = record['subscription_url']
    value = copy.deepcopy(public)
    value['secret'] = record['secret']
    provider = value['proxy-providers']['relays']
    provider['url'] = url
    provider['path'] = './proxies/' + hashlib.sha256(url.encode()).hexdigest() + '.yaml'  # SHA-256 label
    host = urlsplit(url).hostname
    value['dns']['nameserver-policy'] = {(host if key == '' else key): servers
                                         for key, servers in value['dns']['nameserver-policy'].items()}
    return value


def check_record(value):
    if (not isinstance(value, dict) or set(value) != {'kind', 'secret', 'subscription_url'} or
            value['kind'] != RECORD_KIND or
            not isinstance(value['secret'], str) or len(value['secret']) < 24 or
            not isinstance(value['subscription_url'], str) or urlsplit(value['subscription_url']).scheme != 'https' or
            not urlsplit(value['subscription_url']).hostname):
        raise RuntimeError('the VPN gateway record is invalid')
    return value


def regular(path, limit):
    # A link in any component could select a file of the finalizer itself.
    if path.resolve() != path or not path.is_file() or path.stat().st_size > limit:
        raise RuntimeError('VPN state file is not a bounded regular file: ' + path.name)
    return path


def read_record(data):
    path = regular(data / 'vpn-egress-record.json', 65536)
    try:
        return check_record(json.loads(path.read_text()))
    except ValueError:
        raise RuntimeError('the VPN gateway record on the data LV is not valid JSON') from None


def migrate(source, data, uid, gid):
    """Seed a new data LV from the old root: the record and the Mihomo caches."""
    import yaml
    old = yaml.safe_load(regular(source / 'etc/vpn-egress/config.yml', 1024**2).read_text())
    record = check_record({'kind': RECORD_KIND, 'secret': old.get('secret'),
                           'subscription_url': old.get('proxy-providers', {}).get('relays', {}).get('url')})
    path = data / 'vpn-egress-record.json'
    path.write_text(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n')
    os.chown(path, 0, 0); path.chmod(0o600)
    state = data / 'vpn-egress'
    total = 0
    for name in CACHES:
        directory = source / 'var/lib/vpn-egress' / name
        if not directory.exists() and not directory.is_symlink():
            continue
        if directory.resolve() != directory or not directory.is_dir():
            raise RuntimeError('old VPN cache is not a directory: ' + name)
        target = state / name
        target.mkdir(mode=0o700); os.chown(target, uid, gid)
        for item in sorted(directory.iterdir()):
            if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}', item.name):
                raise RuntimeError('old VPN cache has an unexpected name in ' + name)
            total += regular(item, CACHE_LIMIT).stat().st_size
            if total > CACHE_LIMIT:
                raise RuntimeError('old VPN caches exceed %d MiB' % (CACHE_LIMIT // 1024**2))
            shutil.copy2(item, target / item.name)
            os.chown(target / item.name, uid, gid); (target / item.name).chmod(0o600)
    return record


def prune_caches(state, config):
    """Delete each provider cache file that the new configuration does not name.

    A changed subscription or list URL leaves the cache of the old URL; each
    update removes it. See doc/vpn-egress.md#clean-reconstruction-and-retention.
    """
    named = {provider['path'] for section in ('proxy-providers', 'rule-providers')
             for provider in (config.get(section) or {}).values() if provider.get('path')}
    for name in CACHES:
        directory = state / name
        if not directory.exists() and not directory.is_symlink():
            continue
        if directory.resolve() != directory or not directory.is_dir():
            raise RuntimeError('VPN cache is not a directory: ' + name)
        for item in sorted(directory.iterdir()):
            if './' + name + '/' + item.name in named:
                continue
            if item.is_symlink() or not item.is_file():
                raise RuntimeError('VPN cache entry is not a regular file: ' + name + '/' + item.name)
            item.unlink()


def filesystem_uuid(device):
    with open(device, 'rb') as stream:
        stream.seek(1024); block = stream.read(1024)
    if block[56:58] != b'\x53\xef':
        raise RuntimeError('the VPN data LV has no ext4 file system')
    return str(uuid.UUID(bytes=block[104:120]))


def attach_data(storage, data, device=DEVICE):
    block = Path('/sys/class/block') / Path(device).name
    if (block / 'ro').read_text().strip() != '0' or int((block / 'size').read_text()) * 512 != DATA_BYTES:
        raise RuntimeError('the VPN data LV must be writable and exactly %d MiB' % (DATA_BYTES // 1024**2))
    if storage['initialize']:
        with open(device, 'rb') as stream:
            if stream.read(1024**2).strip(b'\0'):
                raise RuntimeError('the new VPN data LV is not empty')
        personalize.run(['mkfs.ext4', '-F', '-U', storage['uuid'], device])
    if filesystem_uuid(device) != storage['uuid']:
        raise RuntimeError('the VPN data LV file system differs from its recorded identity')
    data.mkdir(parents=True, exist_ok=True)
    personalize.run(['mount', '-t', 'ext4', device, str(data)])


def install_service(source, value, *, root=Path('/'), device=DEVICE):
    """Install the complete gateway service; no step after boot changes the root."""
    service, storage = value['vpn_service'], value['vpn_storage']
    uid, gid = value['accounts']['vpn-egress']
    data = root / 'srv/retained'
    attach_data(storage, data, device)
    try:
        data.chmod(0o755)
        if storage['initialize']:
            state = data / 'vpn-egress'
            state.mkdir(mode=0o700); os.chown(state, uid, gid)
            record = migrate(source, data, uid, gid)
        else:
            record = read_record(data)
            state = data / 'vpn-egress'
            if state.is_symlink() or not state.is_dir() or (state.stat().st_uid, state.stat().st_gid) != (uid, gid):
                raise RuntimeError('the VPN state directory on the data LV differs from its account')
        config = assemble_config(json.loads(service['config']), record)
        if config_digest(config) != service['config_sha512']:
            raise RuntimeError('the gateway record differs from the controller record; converge the running gateway '
                               'with: ansible/bin/platform-vpn-egress configure --box ' + value['box'])
        prune_caches(state, config)
    finally:
        personalize.run(['umount', str(data)])
    binary = regular(source / 'usr/local/bin/mihomo', MIHOMO_LIMIT)
    digest = hashlib.sha512(binary.read_bytes()).hexdigest()
    if digest != service['mihomo_sha512']:
        raise RuntimeError('the old gateway runs another Mihomo build than the pinned one; converge it with: '
                           'ansible/bin/platform-vpn-egress configure --box ' + value['box'])
    import yaml
    directory = root / 'etc/vpn-egress'
    directory.mkdir(parents=True, exist_ok=True); os.chown(directory, 0, gid); directory.chmod(0o750)
    path = directory / 'config.yml'
    path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True, default_flow_style=False, indent=4))
    os.chown(path, 0, gid); path.chmod(0o640)
    target = root / 'usr/local/bin/mihomo'
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(binary, target); os.chown(target, 0, 0); target.chmod(0o755)
    for name, mode in SERVICE_FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(service['files'][name]); os.chown(path, 0, 0); path.chmod(mode)
    mount = root / 'var/lib/vpn-egress'
    mount.mkdir(mode=0o700, parents=True, exist_ok=True); os.chown(mount, uid, gid)
    (root / 'etc/fstab').write_text('/dev/xvda / ext4 defaults 0 1\n'
                                    'UUID=' + storage['uuid'] + ' /srv/retained ext4 defaults 0 2\n'
                                    '/srv/retained/vpn-egress /var/lib/vpn-egress none bind 0 0\n')
    if root == Path('/'):
        personalize.run(['rc-update', 'add', 'vpn-egress', 'default'])


def reconstruct(source, value):
    config = personalize.validate(value['vpn_creation'])
    if config['role'] != 'vpn-egress' or config['box'] != value['box']:
        raise RuntimeError('VPN personalization selects another target')
    users = {parts[0]:parts for line in (source/'etc/passwd').read_text().splitlines()
             if len(parts := line.split(':')) == 7}
    groups = {parts[0]:parts for line in (source/'etc/group').read_text().splitlines()
              if len(parts := line.split(':')) == 4}
    for name, numbers in value['accounts'].items():
        if users.get(name, [])[2:4] != [str(v) for v in numbers] or groups.get(name, [])[2:3] != [str(numbers[1])]:
            raise RuntimeError('VPN account ownership changed after preflight')
    machine=source/'etc/machine-id'
    actual=hashlib.sha512(machine.read_bytes()).hexdigest() if machine.exists() else None
    if actual!=value['vpn_machine_id_sha512']:
        raise RuntimeError('VPN machine ID presence or content changed after preflight')
    service = validate_service(value)
    service_account(*value['accounts']['vpn-egress'])
    personalize.finalize(config, hashlib.sha512(json.dumps(config, sort_keys=True).encode()).hexdigest())
    copied = preserve_identity(source, Path('/'))
    if service:
        install_service(source, value)
    Path('/etc/klokast-service-state.json').write_text(json.dumps({
        'kind': 'klokast.vm-service-state.v1', 'box': value['box'], 'role': value['role'],
        'copy_verified': True, 'source_files': value['source_files']}, sort_keys=True)+'\n')
    Path('/etc/klokast-service-state.json').chmod(0o600)
    return copied
