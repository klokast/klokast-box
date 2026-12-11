"""Reference and persistence checks that a retirement of a VM root uses on dom0.

vm_service_retirement.py calls them under the dom0 operation locks.
"""
import json
import os
from pathlib import Path
import re


def names_volume(content, disk):
    """True when CONTENT names the volume DISK, not a longer name that starts with it.

    /dev/vg0/lv_ops_data starts with /dev/vg0/lv_ops but names another volume.
    """
    return re.search(re.escape(disk) + r'(?![A-Za-z0-9+_.-])', content) is not None


def no_references(m, state):
    """Check aliases as devices, plus boot paths and filesystem/loop references."""
    disk, work = Path(state['root_lv']), Path(state['work'])
    guests = json.loads(m.run(['xl', 'list', '-l']).stdout)
    if not isinstance(guests, list) or not any(g.get('domid') == 0 for g in guests):
        raise RuntimeError('incomplete Xen inventory; preserve disk')
    for guest in guests:
        for device in guest.get('config', {}).get('disks', []):
            path = device.get('pdev_path')
            if not path or (disk.exists() and m.same_device(path, str(disk))) or path == str(disk):
                raise RuntimeError('live guest references retirement disk')
        if str(work) + '/' in json.dumps(guest):
            raise RuntimeError('live guest references retirement boot files')
    for path in m.XEN.glob('*.cfg'):
        m.safe_file(path, m.MIB)
        content = path.read_text()
        if names_volume(content, str(disk)) or str(work) + '/' in content:
            raise RuntimeError('installed Xen configuration references retirement resources')
    for path in Path('/sys/block').glob('loop*/loop/backing_file'):
        content = '/' + path.read_text().strip().lstrip('/')
        if content == str(disk) or content.startswith(str(work) + '/'):
            raise RuntimeError('loop device references retirement resources')
        if disk.exists() and Path(content).exists() and m.same_device(content, str(disk)):
            raise RuntimeError('loop device references retirement disk alias')
    if disk.exists():
        device = disk.stat().st_rdev
        identity = str(os.major(device)) + ':' + str(os.minor(device))
        if any(line.split()[2] == identity for line in Path('/proc/self/mountinfo').read_text().splitlines()):
            raise RuntimeError('mounted filesystem references retirement disk')
        if any((Path('/sys/dev/block') / identity / 'holders').iterdir()):
            raise RuntimeError('device mapper holder references retirement disk')
        # LVs are device-mapper devices. Before deletion, dom0 must check for
        # open users that Xen, mount and loop inventories cannot show (for
        # example, a process with the raw block device open). `dmsetup info`
        # exposes this kernel state, but its separate tool is absent on dom0.
        # The installed `lvs` reports the same open-device flag in lv_attr,
        # so this check does not require an additional dmsetup package.
        attributes = m.run(['lvs', '--noheadings', '-o', 'lv_attr', str(disk)]).stdout.strip()
        if len(attributes) != 10 or attributes[5] != '-':
            raise RuntimeError('retirement disk remains open')


def commit(m):
    """Alpine mounts the boot media read-only after a dom0 boot.

    LBU_BACKUPDIR bypasses lbu's own writable-media remount, thus open the
    write window here and close it again.
    """
    restore = None
    settings = Path('/etc/lbu/lbu.conf').read_text().splitlines()
    directories = [line.split('=', 1)[1].strip() for line in settings if line.startswith('LBU_BACKUPDIR=')]
    if directories and directories[-1]:
        mounts = [line.split() for line in Path('/proc/mounts').read_text().splitlines()
                  if line.split()[1] == directories[-1]]
        if len(mounts) != 1:
            raise RuntimeError('LBU backup directory must be mounted exactly once: ' + directories[-1])
        source, target, _filesystem, options = mounts[0][:4]
        if 'ro' in options.split(','):
            m.run(['mount', '-o', 'remount,rw', source, target])
            restore = (source, target)
    try:
        m.run(['lbu', 'commit', '-d'])
    finally:
        if restore:
            m.run(['mount', '-o', 'remount,ro', *restore])


def persist(m):
    # lbu status prints one change flag and one path per line, never file content.
    status = m.run(['lbu', 'status']).stdout.strip()
    unrelated = [line for line in status.splitlines()
                 if not re.fullmatch(r'[ADU]\s+etc/lvm/(?:backup/vg0|archive/vg0_[A-Za-z0-9_-]+\.vg)', line)]
    if unrelated:
        raise RuntimeError('unrelated dom0 changes prevent LVM metadata persistence; lbu status: ' +
                           '; '.join(unrelated))
    if status: commit(m)
    status = m.run(['lbu', 'status']).stdout.strip()
    if status:
        raise RuntimeError('dom0 metadata changed during retirement persistence; lbu status: ' +
                           '; '.join(status.splitlines()))
