#!/usr/bin/python3
"""Remove one undeclared legacy VM, or the retired Podman template, and its exclusive storage.

Playbook 75-legacy-vm-retirement.yml runs this file on dom0 as root. Without
apply it reports the plan, with the disk UUID and the configuration checksum.
With apply it requires these two values. It removes the autostart link, then
the disk, then the files. A refusal changes nothing. See
ansible/overview-playbooks/playbooks-7x-platform-map.md#legacy-vm-deletion.
"""
import ast
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

XEN = Path('/etc/xen')
DATA = Path('/mnt/dom0_data')
IMAGES = DATA / 'xen_images'
MARKERS = Path('/etc/klokast/app-vms')
DEBIAN_IMAGES = DATA / 'tmp/klokast/debian-app-vm-images'
LOCK = DATA / 'klokast-vm-updates/transaction.lock'
MOUNTS = Path('/proc/mounts')
NAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
# The retired Podman template clone left this disk (application podman, VM
# template) and the Alpine installer inputs that built it. No Xen
# configuration owns them.
TEMPLATE = ('podman', 'template')
TEMPLATE_ISO = 'alpine-virt-3.23.3-x86_64.iso'
TEMPLATE_LINK = 'alpine-virt.iso'
TEMPLATE_PACKAGES = 'alpine-virt-apks'
TEMPLATE_INPUTS = (TEMPLATE_LINK, TEMPLATE_ISO, TEMPLATE_ISO + '.sha256', 'alpine-virt-assets.json',
                   'vmlinuz-virt', 'initramfs-virt', 'modloop-virt', TEMPLATE_PACKAGES)


class Refused(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def run(*argv):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError(' '.join(argv) + ' failed with exit status ' + str(result.returncode) + ': ' +
                           (result.stderr or result.stdout).strip())
    return result.stdout


def volumes():
    data = json.loads(run('lvs', '--reportformat', 'json', '-o', 'lv_name,lv_path,lv_uuid,origin,lv_attr', 'vg0'))
    return {v['lv_path'].strip(): {k: x.strip() for k, x in v.items()}
            for report in data['report'] for v in report.get('lv', [])}


def literal_config(path):
    """Read a Xen configuration without executing it."""
    result = {}
    for node in ast.parse(path.read_text()).body:
        require(isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name),
                str(path) + ' is not a literal Xen configuration')
        key = node.targets[0].id
        require(key not in result, str(path) + ' sets ' + key + ' twice')
        result[key] = ast.literal_eval(node.value)
    return result


def target(app, name):
    """Return the disk, the configuration (None for the template) and the exclusive files."""
    require(NAME.fullmatch(app) is not None and NAME.fullmatch(name) is not None, 'invalid application or VM name')
    disk = '/dev/vg0/lv_' + app.replace('-', '_') + '_' + name.replace('-', '_')
    if (app, name) == TEMPLATE:
        return disk, None, [IMAGES / item for item in TEMPLATE_INPUTS]
    return disk, XEN / (name + '.cfg'), [IMAGES / (name + '-kernel'), IMAGES / (name + '-initramfs'),
                                         MARKERS / (name + '.json'), DEBIAN_IMAGES / name / 'manifest.json']


def check_configuration(config, disk, files, name):
    if not (config and config.exists()):
        return ''
    require(not config.is_symlink() and config.is_file(), str(config) + ' is not a regular file')
    value = literal_config(config)
    require(value.get('name') == name and value.get('disk') == ['phy:' + disk + ',xvda,w'],
            str(config) + ' does not own exactly the disk ' + disk)
    require(value.get('kernel') == str(files[0]) and value.get('ramdisk') == str(files[1]),
            str(config) + ' does not boot from ' + str(files[0]) + ' and ' + str(files[1]))
    return hashlib.sha256(config.read_bytes()).hexdigest()


def check_other_configurations(own, disk, files, name, volume):
    lv = disk.rsplit('/', 1)[1]
    for path in sorted(XEN.rglob('*.cfg')):
        if path in own:
            continue
        require(not path.is_symlink() or path.resolve().parent == XEN, str(path) + ' links outside ' + str(XEN))
        other = literal_config(path)
        text = json.dumps(other)
        require(lv not in text and not any(str(item) in text for item in files),
                str(path) + ' refers to ' + disk + ' or to a file of ' + name)
        for entry in other.get('disk', []) if volume else []:
            source = str(entry).split(',', 1)[0].removeprefix('phy:')
            require(not os.path.exists(source) or os.stat(source).st_rdev != os.stat(disk).st_rdev,
                    str(path) + ' uses an alias of ' + disk)


def check_files(files):
    mounts = MOUNTS.read_text()
    loops = run('losetup', '-a')
    present = []
    for path in files:
        if not os.path.lexists(path):
            continue
        require(str(path) not in mounts and str(path) not in loops,
                str(path) + ' is mounted or attached to a loop device')
        require(path.parent.resolve() == path.parent, str(path) + ' has a link in its parent path')
        if path.is_symlink():
            require(path == IMAGES / TEMPLATE_LINK and os.readlink(path) == str(IMAGES / TEMPLATE_ISO),
                    str(path) + ' is an unexpected link')
        elif path.is_dir():
            require(path == IMAGES / TEMPLATE_PACKAGES, str(path) + ' is an unexpected directory')
        else:
            info = path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, str(path) + ' is not an exclusive regular file')
        present.append(str(path))
    return present


def plan(app, name):
    disk, config, files = target(app, name)
    lv = disk.rsplit('/', 1)[1]
    running = [line.split()[0] for line in run('xl', 'list').splitlines()[1:] if line.strip()]
    require(name not in running, name + ' is running; its disk is preserved')
    links = [link for link in (XEN / 'auto' / (name + '.cfg'), XEN / 'auto.disabled' / (name + '.cfg'))
             if os.path.lexists(link)]
    for link in links:
        require(config is not None and link.is_symlink() and link.resolve() == config,
                str(link) + ' is not an autostart link to ' + str(config))
    before = volumes()
    volume = before.get(disk)
    config_sha256 = check_configuration(config, disk, files, name)
    require(volume is None or config is None or config_sha256, disk + ' exists without its configuration ' + str(config))
    if volume:
        require(not volume['origin'] and volume['lv_attr'].startswith('-'), disk + ' is not an ordinary LV')
        require(volume['lv_attr'][5] != 'o', disk + ' is open; it is preserved')
        require(not any(v['origin'] == lv for v in before.values()), disk + ' has snapshots')
    check_other_configurations({config, *links}, disk, files, name, volume)
    present = check_files(files)
    manifests = DEBIAN_IMAGES / name
    if config is not None and manifests.exists():
        require(set(manifests.iterdir()) <= {files[3]}, str(manifests) + ' holds files other than its manifest')
    proposal = {'app': app, 'name': name, 'disk': volume and {'path': disk, 'lv_uuid': volume['lv_uuid']},
                'config': str(config) if config_sha256 else None, 'config_sha256': config_sha256,
                'autostart': [str(link) for link in links], 'files': present,
                'manifest_directory': str(manifests) if config is not None and manifests.exists() else None}
    return proposal, before


def apply(request, proposal, before):
    disk = proposal['disk']
    require(disk is None or request['lv_uuid'] == disk['lv_uuid'],
            'the disk UUID ' + repr(request['lv_uuid']) + ' differs from the inspected disk')
    require(request['config_sha256'] == proposal['config_sha256'],
            'the configuration checksum differs from the inspected file')
    for link in proposal['autostart']:
        Path(link).unlink()
    if disk:
        run('lvchange', '-an', disk['path'])
        run('lvremove', '--yes', disk['path'])
    for item in proposal['files'] + ([proposal['config']] if proposal['config'] else []):
        path = Path(item)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    if proposal['manifest_directory']:
        Path(proposal['manifest_directory']).rmdir()
    expected = {p: v['lv_uuid'] for p, v in before.items() if disk is None or p != disk['path']}
    require({p: v['lv_uuid'] for p, v in volumes().items()} == expected,
            'the LV inventory changed in an unexpected way during the removal')


def main():
    try:
        request = json.loads(os.environ['LEGACY_VM_REQUEST'])
        require(isinstance(request, dict) and set(request) == {'app', 'name', 'lv_uuid', 'config_sha256', 'apply'} and
                isinstance(request['apply'], bool) and isinstance(request['lv_uuid'], str) and
                isinstance(request['config_sha256'], str), 'invalid retirement request')
        require(os.path.ismount(DATA), str(DATA) + ' is not mounted')
        descriptor = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Refused('another VM operation holds ' + str(LOCK)) from error
        proposal, before = plan(request['app'], request['name'])
        changed = False
        if request['apply']:
            apply(request, proposal, before)
            changed = any(proposal[key] for key in ('disk', 'config', 'autostart', 'files', 'manifest_directory'))
        print(json.dumps({'changed': changed, 'applied': request['apply'], 'plan': proposal}))
    except (RuntimeError, OSError, ValueError, KeyError, SyntaxError) as error:
        print('legacy-vm-retirement: ' + type(error).__name__ + ': ' + str(error), file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
