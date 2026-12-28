"""Validate router configuration and write files safely into a new router root.

vm_router_state.reconstruct and the image qualification use it inside a
networkless Xen guest; the controller uses only validate(). It neither grants
authority nor selects disks, starts services, enrolls an identity, reads an
old OS, or installs packages.
"""
import os
from pathlib import Path
import re
import stat
import tempfile

FILES = {
    'etc/hostname': 0o644, 'etc/hosts': 0o644,
    'etc/network/interfaces': 0o644, 'etc/resolv.conf': 0o644,
    'etc/dhcpcd.conf': 0o644, 'etc/dnsmasq.conf': 0o644,
    'etc/nftables.nft': 0o644, 'etc/sysctl.conf': 0o644,
    'etc/klokast/app-resources/router-forward.d/000-empty.nft': 0o644,
}
OPTIONAL_FILES = {
    'etc/klokast/app-resources/lan-print-input.nft': 0o644,
    'etc/klokast/app-resources/lan-print-nat.nft': 0o644,
    'etc/avahi/avahi-daemon.conf': 0o644,
    'etc/avahi/services/klokast-printer.service': 0o644,
}
SERVICES = ('networking', 'dhcpcd', 'dnsmasq', 'nftables', 'tailscale', 'ntpd')


def services_for_files(files):
    """The default runlevel for this configuration."""
    return SERVICES + (('avahi-daemon',) if 'etc/avahi/services/klokast-printer.service' in files else ())


def file_modes(files):
    """Only the common core and keyed compiler-owned firewall includes are writable."""
    if not isinstance(files, dict) or not set(FILES) <= files.keys() or len(files) > 1036:
        raise ValueError('router personalization lacks its fixed core configuration')
    modes = dict(FILES)
    modes.update({name: mode for name, mode in OPTIONAL_FILES.items() if name in files})
    for name, content in files.items():
        if name not in modes:
            if not isinstance(name, str) or not re.fullmatch(
                    r'(etc/klokast/app-resources/router-forward.d/[A-Za-z0-9_-]+\.nft|etc/dnsmasq.d/klokast-[a-z0-9-]+-devices\.conf)', name):
                raise ValueError('router personalization has an unsupported configuration path')
            modes[name] = 0o644
        if not isinstance(content, str) or not content or '\0' in content or len(content.encode()) > 128 * 1024:
            raise ValueError('router personalization has an invalid configuration file')
    if sum(len(v.encode()) for v in files.values()) > 768 * 1024:
        raise ValueError('router personalization configuration exceeds its bound')
    return modes


def validate(value):
    fields = {'kind', 'box', 'role', 'inputs_sha512', 'files', 'packages'}
    if (not isinstance(value, dict) or set(value) != fields or
            value['kind'] != 'klokast.router-personalization.v1' or value['role'] != 'router' or
            not isinstance(value['box'], str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,30}', value['box']) or
            not isinstance(value['inputs_sha512'], str) or not re.fullmatch('[0-9a-f]{128}', value['inputs_sha512'])):
        raise ValueError('router personalization has an unknown target or input identity')
    files = value['files']
    file_modes(files)
    if files['etc/hostname'] != value['box'] + '-router\n':
        raise ValueError('router personalization requires the exact bounded configuration and hostname')
    if re.findall(r'^\s*dhcp-leasefile\s*=\s*(\S+)\s*$', files['etc/dnsmasq.conf'], re.M) != [
            '/var/lib/misc/dnsmasq.leases']:
        raise ValueError('router personalization must use the fixed retained lease path')
    packages = value['packages']
    if (not isinstance(packages, dict) or not 1 <= len(packages) <= 512 or
            not {'linux-virt', 'dhcpcd', 'dnsmasq', 'nftables'} <= packages.keys() or
            'tailscale' in packages or 'tailscale-openrc' in packages or
            any(not isinstance(k, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9+_.-]*', k) or
                not isinstance(v, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9+_.~-]*', v)
                for k, v in packages.items())):
        raise ValueError('router personalization requires its complete frozen package manifest')


def directory(root, relative, *, create=False):
    path = Path(root)
    device = path.stat().st_dev
    for part in ('.', *Path(relative).parts):
        if part == '..' or part.startswith('/'):
            raise ValueError('router configuration path escapes the new root')
        path = path / part
        if create and not path.exists() and not path.is_symlink():
            path.mkdir(mode=0o755)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or
                info.st_mode & 0o022 or info.st_dev != device):
            raise ValueError('router configuration parent is unsafe: ' + str(path) +
                             ' (uid=' + str(info.st_uid) + ', mode=' + oct(stat.S_IMODE(info.st_mode)) + ')')
    return path


def regular(root, relative):
    directory(root, str(Path(relative).parent))
    path = Path(root) / relative
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() or
            info.st_mode & 0o022 or info.st_dev != Path(root).stat().st_dev or info.st_size > 16 * 1024 * 1024):
        raise ValueError('router configuration file is unsafe: ' + relative)
    return path


def put(root, relative, content, mode):
    parent = directory(root, str(Path(relative).parent), create=True)
    target = Path(root) / relative
    if target.exists() or target.is_symlink():
        regular(root, relative)
    descriptor, name = tempfile.mkstemp(prefix='.router-', dir=parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(content.encode())
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def packages(root):
    result = {}
    for block in regular(root, 'lib/apk/db/installed').read_text().strip().split('\n\n'):
        values = [line.split(':', 1) for line in block.splitlines() if line.startswith(('P:', 'V:'))]
        fields = dict(values)
        if len(values) != 2 or set(fields) != {'P', 'V'} or fields['P'] in result:
            raise ValueError('router package database is incomplete or ambiguous')
        result[fields['P']] = fields['V']
    return result


def account_files(root):
    result, tables = {}, {}
    for name, count in (('passwd', 7), ('group', 4), ('shadow', 9)):
        rows = [line.split(':') for line in regular(root, 'etc/' + name).read_text().splitlines()]
        if (any(len(row) != count for row in rows) or len({row[0] for row in rows}) != len(rows) or
                any(row[0] == 'neo' for row in rows)):
            raise ValueError('router clone already has a management account or malformed account table')
        tables[name] = rows
    for name in ('passwd', 'group'):
        if any(int(row[2]) == 1000 for row in tables[name]):
            raise ValueError('router template reserves the management UID and GID')
    roots = [row for row in tables['shadow'] if row[0] == 'root']
    wheels = [row for row in tables['group'] if row[0] == 'wheel']
    if len(roots) != 1 or not roots[0][1].startswith(('!', '*')) or len(wheels) != 1:
        raise ValueError('router template needs a locked root and one wheel group')
    wheels[0][3] = ','.join(filter(None, [wheels[0][3], 'neo']))
    tables['passwd'].append(['neo', 'x', '1000', '1000', 'Platform administrator', '/home/neo', '/bin/ash'])
    tables['group'].append(['neo', 'x', '1000', ''])
    tables['shadow'].append(['neo', '!', '0', '0', '99999', '7', '', '', ''])
    for name, rows in tables.items():
        result['etc/' + name] = ('\n'.join(':'.join(row) for row in rows) + '\n',
                                 0o600 if name == 'shadow' else 0o644)
    return result
