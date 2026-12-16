#!/usr/bin/env python3
"""Diskless host transaction. Run through the active controller, never on AIR."""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tarfile
import time

BASE = Path('/mnt/dom0_data/klokast-dom0-updates')
BUILDS = Path('/mnt/dom0_data/klokast-dom0-builds')
BUILD_FILES = ('bundle.tar', 'capsule.tar', 'bootstrap-kernel', 'bootstrap-initramfs')
POLICY = Path('/etc/klokast/dom0-update.json')
GROUP_FILE = Path('/etc/group')
ID = re.compile('[0-9a-f]{24}')
GUEST = re.compile('[a-z][a-z0-9-]{0,30}')
# These services restore the VM boot assignments before xendomains starts
# the guests of /etc/xen/auto. No guest may start before them.
RECOVERY_SERVICES = ('klokast-vm-update-recovery',)
# The VM recovery files that the selection installs, by staging prefix. They
# come from one revision as a set: the engine calls the native module, and
# boot recovery fences each guest when they differ.
VM_RECOVERY_FILES = {'transaction': 'vm-update-transaction', 'engine': 'vm_update_engine.py',
                     'native': 'vm_update_native.py'}
OPENRC = Path('/run/openrc')
# The VM update journals that the boot recovery reads.
VM_UPDATES = Path('/mnt/dom0_data/klokast-vm-updates')
# The VM update stages in which the boot recovery writes no journal record. A
# trial boot runs the boot recovery before its acceptance, and a record that it
# writes stays after a return to the accepted generation, whose older engine
# then reads it. See doc/dom0-updates.md#boot-selection.
VM_FINISHED = ('accepted', 'complete', 'recovered', 'failed')
# The trial guard. The Trial: entry adds TRIAL_WORD and the operation ID to the
# Linux arguments; the accepted entry never has it. At that boot the guard arms
# the Xen watchdog for TRIAL_SECONDS. The acceptance stops it. Without the
# acceptance, Xen restarts the host, and GRUB starts the accepted generation.
# See doc/dom0-updates.md#trial-guard.
TRIAL_WORD = 'klokast.trial='
TRIAL_SECONDS = 3600
TRIAL_GUARD = 'etc/init.d/klokast-dom0-trial-guard'
TRIAL_GUARD_RUNLEVEL = Path('/etc/runlevels/sysinit/klokast-dom0-trial-guard')
TRIAL_GUARD_STATE = Path('/run/klokast-dom0-trial-guard')
WATCHDOGS = Path('/sys/class/watchdog')
TRIAL_GUARD_TEXT = r'''#!/sbin/openrc-run
# Managed by the dom0 update helper. See doc/dom0-updates.md#trial-guard.
description="Arm the Xen watchdog for a dom0 trial boot"
depend() {
    need modloop
}
fail() {
    printf 'failed: %s\n' "$1" > /run/klokast-dom0-trial-guard
    eend 1 "$1"
}
start() {
    trial=
    for word in $(cat /proc/cmdline); do
        case "$word" in klokast.trial=*) trial="${word#klokast.trial=}" ;; esac
    done
    [ -n "$trial" ] || return 0
    ebegin "Arming the Xen watchdog for the trial boot of operation $trial"
    if ! output=$(modprobe xen_wdt timeout=TRIAL_SECONDS nowayout=0 2>&1); then
        fail "modprobe xen_wdt: $output"; return 1
    fi
    # mdev creates the device node after the module registers the watchdog.
    deadline=$(( $(date +%s) + 10 ))
    while :; do
        device=
        for entry in /sys/class/watchdog/watchdog*; do
            [ "$(cat "$entry/identity" 2>/dev/null)" = xen_wdt ] && device="/dev/${entry##*/}"
        done
        [ -n "$device" ] && [ -c "$device" ] && break
        if [ "$(date +%s)" -ge "$deadline" ]; then
            fail "no xen_wdt device node within 10 seconds after modprobe"; return 1
        fi
        sleep 1
    done
    name=${device#/dev/}
    timeout=$(cat "/sys/class/watchdog/$name/timeout")
    if [ "$timeout" != TRIAL_SECONDS ]; then
        fail "xen_wdt $device has timeout $timeout, not TRIAL_SECONDS; it is not armed"; return 1
    fi
    # Opening starts the watchdog. A close without the character V leaves it
    # running, and the kernel logs "watchdog did not stop!".
    if ! output=$( { : > "$device"; } 2>&1 ); then
        fail "open $device: $output"; return 1
    fi
    state=$(cat "/sys/class/watchdog/$name/state")
    if [ "$state" != active ]; then
        fail "xen_wdt $device is $state after the open"; return 1
    fi
    printf 'armed %s %s\n' "$device" "$timeout" > /run/klokast-dom0-trial-guard
    eend 0
}
'''.replace('TRIAL_SECONDS', str(TRIAL_SECONDS))
TAILSCALE_FILES = {'usr/bin/tailscale': 0o755, 'usr/sbin/tailscaled': 0o755,
                  'etc/init.d/tailscale': 0o755,
                  'usr/lib/modules-load.d/tailscale.conf': 0o644}
# The overlay does not carry the binaries: lbu status unpacks the overlay
# three times into the small RAM-backed /tmp. A boot one-shot copies them
# from the generation that the protected image policy names.
TAILSCALE_BINARIES = ('usr/bin/tailscale', 'usr/sbin/tailscaled')
TAILSCALE_SERVICE = 'etc/init.d/klokast-dom0-tailscale'
TAILSCALE_RUNLEVEL = Path('/etc/runlevels/default/klokast-dom0-tailscale')
# Upstream Tailscale writes these again after each boot.
TAILSCALE_REGENERATED = ('var/lib/tailscale/tailscaled.log1.txt', 'var/lib/tailscale/tailscaled.log2.txt',
                         'var/lib/tailscale/dns-cache')
TAILSCALE_SERVICE_TEXT = r'''#!/sbin/openrc-run
# Managed by the dom0 update helper. Copy the upstream Tailscale binaries
# from the accepted generation before Tailscale starts.
description="Install upstream Tailscale from the accepted dom0 generation"
depend() {
    before tailscale
}
start() {
    ebegin "Installing upstream Tailscale from the accepted dom0 generation"
    /usr/bin/python3 -I - <<'BOOT'
import hashlib, json, os, re
from pathlib import Path
policy = json.loads(Path('/etc/klokast/dom0-update.json').read_text())
generation = Path(policy['generation'])
if generation.parent.name != 'klokast-dom0' or not re.fullmatch('[0-9a-f]{24}', generation.name):
    raise SystemExit('invalid generation in the dom0 image policy')
if set(policy['tailscale']) != {'usr/bin/tailscale', 'usr/sbin/tailscaled'}:
    raise SystemExit('invalid Tailscale files in the dom0 image policy')
for relative, expected in sorted(policy['tailscale'].items()):
    data = (generation / 'tailscale' / relative).read_bytes()
    if hashlib.sha512(data).hexdigest() != expected:
        raise SystemExit('Tailscale file checksum differs in the generation: ' + relative)
    target = Path('/') / relative
    temporary = target.with_name(target.name + '.dom0-boot')
    temporary.write_bytes(data)
    temporary.chmod(0o755)
    os.replace(temporary, target)
BOOT
    eend $?
}
'''


def run(args, timeout=120):
    result = subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('dom0 update command failed: ' + str(args[0]) + ': ' + result.stderr[-500:])
    return result.stdout.strip()


def sha(path):
    value = hashlib.sha512()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024**2), b''):
            value.update(block)
    return value.hexdigest()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name('.' + path.name + '.tmp')
    with temporary.open('w') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)
    os.sync()


def read(path):
    return json.loads(path.read_text())


def media(writable=False):
    matches = [line.split()[1] for line in Path('/proc/mounts').read_text().splitlines()
               if line.split()[0] == '/dev/nvme0n1p1' and line.split()[2] == 'vfat']
    if len(matches) != 1:
        raise RuntimeError('expected one mounted managed EFI partition')
    if writable:
        run(['mount', '-o', 'remount,rw', '/dev/nvme0n1p1', matches[0]])
    return Path(matches[0])


def identity():
    status = json.loads(run(['tailscale', 'status', '--json']))
    if status.get('BackendState') != 'Running' or not status.get('Self', {}).get('ID'):
        raise RuntimeError('dom0 Tailscale identity is unavailable')
    return status['Self']['ID']


def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def domains():
    entries = json.loads(run(['xl', 'list', '-l']))
    return {v['config']['c_info']['name']: v['config']['c_info']['uuid'] for v in entries if v['domid'] != 0}


def clean():
    # lbu status exits 0 and lists every file as deleted when it cannot unpack.
    result = subprocess.run(['lbu', 'status'], capture_output=True, text=True, timeout=300)
    if result.returncode or result.stderr.strip():
        raise RuntimeError('lbu status failed: ' +
                           (result.stderr.strip() or 'exit status %d' % result.returncode)[-500:])
    if result.stdout.strip():
        raise RuntimeError('dom0 has pending lbu changes; reconcile them before activation: ' +
                           ', '.join(result.stdout.splitlines()[:5]))


def inspect_bundle(path, expected):
    if path.is_symlink() or not path.is_file() or sha(path) != expected:
        raise RuntimeError('dom0 bundle bytes differ from the selected build')
    with tarfile.open(path) as archive:
        entries = archive.getmembers()
        names = [m.name for m in entries]
        if (len(entries) > 600 or len(set(names)) != len(names) or
                any(not m.isfile() or m.name.startswith('/') or '..' in Path(m.name).parts for m in entries)):
            raise RuntimeError('unsafe dom0 bundle members')
        raw = archive.extractfile('bundle.json').read(1024**2 + 1)
        if len(raw) > 1024**2:
            raise RuntimeError('dom0 bundle metadata is too large')
        bundle = json.loads(raw)
        if (bundle.get('kind') != 'klokast.dom0-bundle.v1' or
                bundle.get('offline_reconstruction_verified') is not True or
                not re.fullmatch(r'v[0-9]+\.[0-9]+', bundle.get('branch', '')) or
                set(names) != set(bundle['files']) | {'bundle.json'} or
                not {'boot/xen.gz', 'boot/vmlinuz-lts', 'boot/initramfs-lts', 'boot/modloop-lts'} <= set(names)):
            raise RuntimeError('dom0 bundle lacks complete offline build evidence')
        total = 0
        for member in entries:
            if member.name == 'bundle.json':
                continue
            record = bundle['files'][member.name]
            total += member.size
            if member.size != record['bytes'] or total > 1024**3:
                raise RuntimeError('dom0 bundle exceeds its file size contract')
            digest = hashlib.sha512()
            with archive.extractfile(member) as stream:
                for block in iter(lambda: stream.read(1024**2), b''):
                    digest.update(block)
            if digest.hexdigest() != record['sha512']:
                raise RuntimeError('dom0 bundle file checksum differs')
    return bundle, total


# grub() adds these arguments for the boot media; a bundle must not set them.
MEDIA_LINUX_KEYS = ('alpine_dev', 'modloop', 'alpine_repo', 'apkovl')


def linux_args(bundle):
    """The Linux arguments that a bundle declares for its boot entry."""
    value = bundle.get('linux_args')
    if value is None:
        raise RuntimeError('dom0 bundle does not record its Linux boot arguments; build a new dom0 bundle')
    if (not isinstance(value, str) or
            not re.fullmatch(r'[A-Za-z0-9_.,:=/+-]+(?: [A-Za-z0-9_.,:=/+-]+)*', value) or
            any(word.split('=', 1)[0] in MEDIA_LINUX_KEYS for word in value.split())):
        raise RuntimeError('dom0 bundle declares invalid Linux boot arguments: ' + repr(value)[:200])
    return value


def bundle_groups(bundle):
    """The groups that the builder found after it ran the package scripts of the bundle."""
    value = bundle.get('groups')
    if not isinstance(value, dict) or not value:
        raise RuntimeError('dom0 bundle does not record the groups of its packages; build a new dom0 bundle')
    for name, gid in value.items():
        if not re.fullmatch('[a-z_][a-z0-9_-]{0,31}', name) or type(gid) is not int or not 0 <= gid <= 65535:
            raise RuntimeError('dom0 bundle records an invalid group: ' + repr(name)[:40] + ' ' + repr(gid)[:20])
    return value


def add_groups(bundle):
    """Create each group that the bundle records and the host does not have.

    A diskless boot runs the package scripts again over the saved overlay. A
    group that a new package creates, for example `render` of
    alpine-baselayout 3.8, would change /etc/group at each boot, and
    verification refuses that change. Selection creates the group first, so
    the trial overlay contains it and the boot finds it."""
    present = {line.split(':', 1)[0] for line in GROUP_FILE.read_text().splitlines()}
    for name, gid in sorted(bundle_groups(bundle).items()):
        if name in present:
            continue
        if gid >= 1000:
            raise RuntimeError('dom0 bundle records a new group outside the system range: ' + name + ' ' + str(gid))
        # Packages give a fixed ID below 100; addgroup -S selects the others.
        run(['addgroup', '-S', *(['-g', gid] if gid < 100 else []), name])


def same_image(accepted, bundle):
    """True when a bundle boots the same packages, kernel, Tailscale and arguments."""
    return (accepted['packages'] == bundle['packages'] and
            accepted['kernel_release'] == bundle['kernel_release'] and
            accepted['tailscale'] == bundle['tailscale'] and
            linux_args(accepted) == linux_args(bundle))


def grub(generation, mount, recovery, args):
    relative = '/' + str(generation.relative_to(mount))
    repos = ','.join(str(generation / 'repos' / str(i)) for i in range(2))
    args += (' alpine_dev=LABEL=ALPINE_EFI '
             'modloop=' + relative + '/boot/modloop-lts alpine_repo=' + repos)
    return ('set timeout=5\nset default=0\n'
            'menuentry "Alpine Linux (Xen, from RAM)" {\n    insmod multiboot2\n'
            '    multiboot2 ' + relative + '/boot/xen.gz dom0_mem=1024M,max:1024M loglvl=all guest_loglvl=all\n'
            '    module2 ' + relative + '/boot/vmlinuz-lts ' + args + '\n'
            '    module2 ' + relative + '/boot/initramfs-lts\n}\n' + recovery)


def first_entry(config):
    entry = re.search(r'(?ms)^menuentry "[^"]+" \{.*?^\}', config)
    if entry is None:
        raise RuntimeError('the previous GRUB configuration has no managed recovery entry')
    return entry[0] + '\n'


def overlay_entry(config, operation, mount):
    """Boot the first entry of config with the overlay saved for operation."""
    # The initramfs reads a plain path from the boot partition that
    # nlplug-findfs has already mounted there. The device:path form would
    # mount the partition a second time.
    old = re.sub(r'\s+apkovl=\S+', '', first_entry(config))
    overlay_arg = ' apkovl=' + str(mount / 'klokast-dom0-recovery' / operation / 'overlay.tar.gz')
    return re.sub(r'(?m)^(\s*(?:module2|linux) .*vmlinuz[^\n]*)$', lambda line: line[1] + overlay_arg, old)


def recovery_entry(config, operation, mount):
    # The old boot entry remains reachable from the console. A maintenance
    # boot uses the old GRUB selection with single-user mode, so guests stay off.
    old = overlay_entry(config, operation, mount).replace('quiet ', 'init=/bin/sh quiet ')
    return old.replace('menuentry "', 'menuentry "Recovery: ')


# GRUB clears the one-time selection before it starts the candidate. After a
# failed candidate boot, the next boot (a power cycle is sufficient) starts
# entry 0: the accepted generation with its saved overlay.
TRIAL_HEADER = ('set timeout=5\nset default=0\ninsmod loadenv\n'
                'if [ -s ${prefix}/grubenv ]; then\n    load_env --file ${prefix}/grubenv next_entry\nfi\n'
                'if [ "${next_entry}" = "trial" ]; then\n    set default=1\n    set next_entry=\n'
                '    save_env --file ${prefix}/grubenv next_entry\nfi\n')


def trial_grub(generation, mount, before, operation, args):
    """The selection for a trial: the accepted entry stays the default."""
    candidate = first_entry(grub(generation, mount, '', args + ' ' + TRIAL_WORD + operation)).replace(
        'menuentry "', 'menuentry "Trial: ', 1)
    return (TRIAL_HEADER + overlay_entry(before, operation, mount) + candidate +
            recovery_entry(before, operation, mount))


def grubenv(mount, values=()):
    """Write the 1024-byte GRUB environment block that load_env and save_env use."""
    text = ('# GRUB Environment Block\n# WARNING: Do not edit this file by tools other than grub-editenv!!!\n' +
            ''.join(name + '=' + value + '\n' for name, value in values)).encode()
    if len(text) > 1024:
        raise RuntimeError('GRUB environment exceeds its block')
    path = mount / 'boot/grub/grubenv'
    temporary = path.with_name('grubenv.dom0-update')
    with temporary.open('wb') as stream:
        stream.write(text + b'#' * (1024 - len(text))); stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path); os.sync()


def trial_pending(mount):
    path = mount / 'boot/grub/grubenv'
    return path.exists() and 'next_entry=trial' in path.read_text(errors='replace').splitlines()


def replace_text(path, text):
    temporary = path.with_name(path.name + '.dom0-update')
    temporary.write_text(text)
    os.sync(); os.replace(temporary, path); os.sync()


def fallback(current, cmdline):
    """Tell if the host started the accepted entry of a trial selection."""
    words = cmdline.split()
    overlay = 'apkovl=' + str(Path(current['generation']).parents[1] / 'klokast-dom0-recovery' /
                              current['operation'] / 'overlay.tar.gz')
    policy = read(POLICY).get('generation') if POLICY.exists() else None
    return (overlay in words and not any(w.startswith('init=') for w in words) and
            not any('/klokast-dom0/' + current['image'] + '/' in w for w in words) and
            policy != current['generation'])


def rearm(mount, accepted, operation):
    # A/B in one EFI filesystem: before staging, Recovery boots the running
    # accepted generation with this operation's saved overlay. Older
    # generations and the legacy /boot files are then unreferenced.
    destination = mount / 'boot/grub/grub.cfg'
    config = destination.read_text()
    args = linux_args(accepted['bundle'])
    if not config.startswith(grub(Path(accepted['generation']), mount, '', args)):
        raise RuntimeError('GRUB does not boot the accepted dom0 generation; explicit recovery is required')
    temporary = destination.with_name('grub.cfg.dom0-update')
    temporary.write_text(grub(Path(accepted['generation']), mount, recovery_entry(config, operation, mount), args))
    os.sync(); os.replace(temporary, destination); os.sync()


def reclaim(mount, accepted, operation):
    # Without a pending transaction, the rearmed GRUB references only the
    # accepted generation and this operation's recovery overlay. The
    # pre-policy root cache is unused once the policy names a generation cache.
    keep = Path(accepted['generation'])
    if keep.parent != mount / 'klokast-dom0' or not keep.is_dir():
        raise RuntimeError('accepted dom0 generation is absent; explicit recovery is required')
    if Path('/etc/apk/cache').resolve() != keep / 'cache':
        raise RuntimeError('/etc/apk/cache does not use the accepted generation; explicit recovery is required')
    config = (mount / 'boot/grub/grub.cfg').read_text()
    if (re.search(r'[ =]/boot/', config) or
            set(re.findall(r'klokast-dom0/([0-9a-f]{24})', config)) != {keep.name} or
            set(re.findall(r'klokast-dom0-recovery/([0-9a-f]{24})', config)) != {operation}):
        raise RuntimeError('GRUB references data outside the accepted generation; explicit recovery is required')
    loops = {Path(p.read_text().strip()) for p in Path('/sys/block').glob('loop*/loop/backing_file')}
    stale = [p for p in keep.parent.iterdir() if p != keep and ID.fullmatch(p.name)]
    stale += [p for p in (mount / 'klokast-dom0-recovery').iterdir() if p.name != operation and ID.fullmatch(p.name)]
    if POLICY.exists():
        stale.append(mount / 'cache')
    for path in stale:
        if any(loop.is_relative_to(path) for loop in loops):
            raise RuntimeError('stale EFI data is still in use: ' + str(path))
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
    for name in ('xen.gz', 'vmlinuz-lts', 'initramfs-lts', 'modloop-lts'):
        legacy = mount / 'boot' / name
        if legacy in loops:
            raise RuntimeError('legacy boot file is still in use: ' + str(legacy))
        if legacy.is_file() and not legacy.is_symlink():
            legacy.unlink()
    os.sync()


def returned_before(bundle, commit):
    """The operation whose candidate with this content and this code returned, or None.

    After a return, only new inputs or new code make a new candidate."""
    for path in sorted((BASE / 'operations').glob('*/record.json')):
        record = read(path)
        if (record.get('state') == 'rolled-back' and record.get('commit') == commit and
                same_image(record['bundle'], bundle)):
            return path.parent.name
    return None


def unfinished_vm_updates():
    """Name each VM update whose journal is not in a VM_FINISHED stage."""
    found = []
    for path in sorted(VM_UPDATES.rglob('journal.json')):
        stage = read(path).get('stage')
        if stage not in VM_FINISHED:
            found.append('operation ' + path.parent.name + ' stage ' + str(stage))
    return found


def prepare(args):
    clean()
    pending = BASE / 'pending.json'
    if pending.exists():
        current = read(pending)
        if current['operation'] != args.operation:
            raise RuntimeError('another dom0 update is pending: ' + current['operation'])
        return current
    mount = media(writable=True)
    bundle_path = Path('/mnt/dom0_data/klokast-dom0-builds') / args.image / 'bundle.tar'
    bundle, size = inspect_bundle(bundle_path, args.sha512)
    if not isinstance(bundle.get('tailscale'), dict):
        raise RuntimeError('build a new dom0 bundle with signed upstream Tailscale')
    linux_args(bundle)
    bundle_groups(bundle)
    accepted_path = BASE / 'accepted.json'
    if POLICY.exists() and not accepted_path.exists():
        raise RuntimeError('dom0 image policy has no accepted transaction; explicit recovery is required')
    if accepted_path.exists():
        accepted = read(accepted_path)
        if same_image(accepted['bundle'], bundle):
            for name, record in accepted['bundle']['files'].items():
                if sha(Path(accepted['generation']) / name) != record['sha512']:
                    raise RuntimeError('accepted dom0 bundle bytes changed; explicit recovery is required')
            return {'state': 'unchanged', 'box': args.box}
    returned = returned_before(bundle, args.commit)
    if returned:
        return {'state': 'returned-before', 'box': args.box, 'returned_operation': returned}
    if set(Path('/etc/apk/world').read_text().splitlines()) != set(bundle['world']):
        raise RuntimeError('dom0 runtime package world differs from the image policy')
    unfinished = unfinished_vm_updates()
    if unfinished:
        raise RuntimeError('unfinished VM updates on ' + args.box + '-dom0 prevent a host reboot: ' +
                           '; '.join(unfinished) + '. A dom0 update needs each VM update finished or recovered')
    overlay = mount / (args.box + '-dom0.apkovl.tar.gz')
    if not overlay.is_file():
        raise RuntimeError('managed root apkovl is absent')
    efi_recovery = mount / 'klokast-dom0-recovery' / args.operation
    efi_recovery.mkdir(parents=True, mode=0o700)
    # Keep recovery archives outside Alpine's automatic *.apkovl discovery.
    shutil.copyfile(overlay, efi_recovery / 'overlay.tar.gz')
    if accepted_path.exists():
        rearm(mount, read(accepted_path), args.operation)
        reclaim(mount, read(accepted_path), args.operation)
    capacity = os.statvfs(mount)
    free, needed = capacity.f_bavail * capacity.f_frsize, size + 64 * 1024**2
    if free < needed:
        raise RuntimeError('EFI storage cannot hold this bundle and its recovery reserve: %d MiB free, '
                           '%d MiB needed (bundle %d MiB + 64 MiB reserve) on %s' %
                           (free // 1024**2, -(-needed // 1024**2), size // 1024**2, mount))
    generation = mount / 'klokast-dom0' / args.image
    if generation.exists():
        raise RuntimeError('dom0 generation already exists without a pending transaction')
    generation.mkdir(parents=True, mode=0o700)
    with tarfile.open(bundle_path) as archive:
        archive.extractall(generation, filter='data')
    for number in range(2):
        (generation / 'repos' / str(number) / '.boot_repository').touch()
    (generation / 'cache').mkdir()
    recovery = BASE / 'operations' / args.operation
    recovery.mkdir(parents=True, mode=0o700)
    shutil.copyfile(overlay, recovery / 'before.apkovl.tar.gz')
    shutil.copyfile(mount / 'boot/grub/grub.cfg', recovery / 'before-grub.cfg')
    shutil.copyfile('/etc/apk/repositories', recovery / 'before-repositories')
    shutil.copyfile('/etc/apk/world', recovery / 'before-world')
    shutil.copyfile('/etc/apk/protected_paths.d/lbu.list', recovery / 'before-lbu-list')
    for relative in (*TAILSCALE_FILES, TAILSCALE_SERVICE):
        source = Path('/') / relative
        if source.exists():
            target = recovery / 'tailscale-before' / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    # copy2 keeps the mode: vm-update-transaction must stay executable after an abort.
    for prefix, name in VM_RECOVERY_FILES.items():
        shutil.copy2('/usr/local/sbin/' + name, recovery / ('before-vm-' + prefix + '.py'))
    if (Path('/') / TRIAL_GUARD).exists():
        shutil.copy2(Path('/') / TRIAL_GUARD, recovery / 'trial-guard-before')
    if POLICY.exists():
        shutil.copyfile(POLICY, recovery / 'before-policy.json')
    current = {'operation': args.operation, 'image': args.image, 'box': args.box, 'state': 'prepared',
               'bundle_sha512': args.sha512, 'bundle': bundle, 'generation': str(generation),
               'boot_before': boot_id(), 'tailscale_id': identity(), 'domains': domains(),
               'cache_before': os.readlink('/etc/apk/cache'), 'commit': args.commit, 'trigger': args.trigger}
    save(recovery / 'record.json', current)
    save(pending, current)
    return current


def select(current):
    if current['state'] not in ('prepared', 'selecting'):
        return current
    if current['state'] == 'prepared':
        clean()
        current['state'] = 'selecting'; save(BASE / 'pending.json', current)
    generation = Path(current['generation'])
    mount = media(writable=True)
    recovery = BASE / 'operations' / current['operation']
    before = (recovery / 'before-grub.cfg').read_text()
    repositories = Path('/etc/apk/repositories')
    old_repos = (recovery / 'before-repositories').read_text()
    new_repos = re.sub(r'/v[0-9]+\.[0-9]+/', '/' + current['bundle']['branch'] + '/', old_repos)
    if new_repos == old_repos and current['bundle']['branch'] not in old_repos:
        raise RuntimeError('cannot preserve the current mirror for the selected Alpine branch')
    repositories.write_text(new_repos)
    cache = Path('/etc/apk/cache')
    cache.unlink(missing_ok=True); cache.symlink_to(generation / 'cache')
    policy = {'image': current['image'], 'branch': current['bundle']['branch'],
              'bundle_sha512': current['bundle_sha512'], 'generation': str(generation),
              'tailscale': {relative: current['bundle']['files']['tailscale/' + relative]['sha512']
                            for relative in TAILSCALE_BINARIES}}
    save(POLICY, policy)
    for prefix, name in VM_RECOVERY_FILES.items():
        shutil.copyfile(BASE / (prefix + '-' + current['operation'] + '.py'), '/usr/local/sbin/' + name)
    install_tailscale(generation, current['bundle'])
    install_trial_guard()
    Path('/etc/apk/world').write_text('\n'.join(current['bundle']['world']) + '\n')
    add_groups(current['bundle'])
    run(['lbu', 'commit', '-d'])
    check_overlay(mount / (current['box'] + '-dom0.apkovl.tar.gz'))
    # An unplanned reboot before the reboot step starts the accepted entry.
    grubenv(mount)
    replace_text(mount / 'boot/grub/grub.cfg', trial_grub(generation, mount, before, current['operation'],
                                                          linux_args(current['bundle'])))
    current.update(state='selected', trial=True)
    save(BASE / 'pending.json', current)
    return current


def verify(current):
    if boot_id() == current['boot_before']:
        raise RuntimeError('dom0 has not rebooted; resume the selected update')
    if current.get('trial'):
        cmdline = Path('/proc/cmdline').read_text()
        if fallback(current, cmdline):
            # The candidate did not complete its one boot. abort records it.
            return dict(current, state='fallback')
        if 'modloop=/klokast-dom0/' + current['image'] + '/boot/modloop-lts' not in cmdline.split():
            raise RuntimeError('dom0 started neither the trial nor the accepted entry; keep recovery evidence')
        # A host whose GRUB cannot clear the entry would start the trial again.
        current['one_time_cleared'] = not trial_pending(media())
        device, text = trial_guard()
        current['trial_guard'] = text
        # The kernel shows timeleft only for a driver that reports it. Without it,
        # the controller waits for its own bound (TRIAL_RETURN_SECONDS).
        timeleft = WATCHDOGS / device.name / 'timeleft' if device is not None else None
        if text.startswith('armed') and timeleft.exists():
            left = int(timeleft.read_text())
            current['trial_guard_deadline'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + left))
    if socket.gethostname().split('.')[0] != current['box'] + '-dom0' or identity() != current['tailscale_id']:
        raise RuntimeError('dom0 machine identity changed after reboot')
    if run(['uname', '-r']) != current['bundle']['kernel_release']:
        raise RuntimeError('dom0 booted another kernel; keep recovery evidence')
    xen = {k.strip(): v.strip() for k, v in
           (line.split(':', 1) for line in run(['xl', 'info']).splitlines() if ':' in line)}
    version = xen.get('xen_major', '') + '.' + xen.get('xen_minor', '') + xen.get('xen_extra', '')
    if version != current['bundle']['packages']['xen-hypervisor'].rsplit('-r', 1)[0]:
        raise RuntimeError('running Xen version differs from the selected hypervisor package')
    installed = {}
    for block in Path('/lib/apk/db/installed').read_text().split('\n\n'):
        values = dict(line.split(':', 1) for line in block.splitlines() if line.startswith(('P:', 'V:')))
        if 'P' in values: installed[values['P']] = values['V']
    if installed != current['bundle']['packages']:
        raise RuntimeError('dom0 installed package closure differs from the selected bundle')
    verify_tailscale(current['bundle'])
    # The controller starts the declared guests after this step, not the guests
    # that ran before the reboot.
    persist_runtime(current)
    clean()
    current.update(state='boot-verified', boot_after=boot_id())
    save(BASE / 'pending.json', current)
    return current


def check_overlay(path):
    """Refuse a reboot when the saved overlay cannot start upstream Tailscale."""
    with tarfile.open(path) as archive:
        names = {name.removeprefix('./') for name in archive.getnames()}
    needed = [relative for relative in TAILSCALE_FILES if relative not in TAILSCALE_BINARIES]
    needed += [TAILSCALE_SERVICE, str(TAILSCALE_RUNLEVEL).lstrip('/'), 'etc/runlevels/default/tailscale',
               str(POLICY).lstrip('/')]
    missing = [relative for relative in needed if relative not in names]
    if missing:
        raise RuntimeError('the saved dom0 overlay lacks boot files; host reboot stopped: ' + ', '.join(missing))
    # The boot one-shot copies the binaries; lbu status cannot unpack them in /tmp.
    carried = [relative for relative in TAILSCALE_BINARIES if relative in names]
    if carried:
        raise RuntimeError('the saved dom0 overlay carries the Tailscale binaries: ' + ', '.join(carried))


def install_tailscale(generation, bundle, root=Path('/')):
    # The apkovl supplies signed upstream binaries before OpenRC starts.
    # Do not restart the current daemon during boot selection.
    for relative, mode in TAILSCALE_FILES.items():
        source = generation / 'tailscale' / relative
        record = bundle['files'].get('tailscale/' + relative)
        if not record or sha(source) != record['sha512']:
            raise RuntimeError('selected upstream Tailscale bytes changed')
    for relative, mode in TAILSCALE_FILES.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + '.dom0-update')
        shutil.copyfile(generation / 'tailscale' / relative, temporary)
        temporary.chmod(mode)
        os.replace(temporary, target)
        if relative not in TAILSCALE_BINARIES:
            run(['lbu', 'include', str(target)])
    included = (root / 'etc/apk/protected_paths.d/lbu.list').read_text().splitlines()
    for relative in TAILSCALE_BINARIES:
        if '+' + relative in included:
            run(['lbu', 'include', '-r', str(root / relative)])
    service = root / TAILSCALE_SERVICE
    temporary = service.with_name(service.name + '.dom0-update')
    temporary.write_text(TAILSCALE_SERVICE_TEXT)
    temporary.chmod(0o755)
    os.replace(temporary, service)
    # lbu saves only symlinks below /etc/init.d unless a file is included.
    run(['lbu', 'include', str(service)])
    if not TAILSCALE_RUNLEVEL.is_symlink():
        run(['rc-update', 'add', service.name, 'default'])


def install_trial_guard(root=Path('/')):
    """Install the trial guard of this revision in the overlay of the candidate."""
    service = root / TRIAL_GUARD
    temporary = service.with_name(service.name + '.dom0-update')
    temporary.write_text(TRIAL_GUARD_TEXT)
    temporary.chmod(0o755)
    os.replace(temporary, service)
    # lbu saves only symlinks below /etc/init.d unless a file is included.
    run(['lbu', 'include', str(service)])
    if not (root / TRIAL_GUARD_RUNLEVEL.relative_to('/')).is_symlink():
        run(['rc-update', 'add', service.name, 'sysinit'])


def restore_trial_guard(recovery, root=Path('/')):
    """Make the trial guard and its runlevel link what they were before the preparation."""
    guard, source = root / TRIAL_GUARD, recovery / 'trial-guard-before'
    if source.exists():
        restore(source, guard)
    else:
        guard.unlink(missing_ok=True)
    if guard.exists() != (root / TRIAL_GUARD_RUNLEVEL.relative_to('/')).is_symlink():
        run(['rc-update', 'add' if guard.exists() else 'del', guard.name, 'sysinit'])


def trial_guard():
    """Return the Xen watchdog device that the trial guard armed, and its state text."""
    text = TRIAL_GUARD_STATE.read_text().strip() if TRIAL_GUARD_STATE.exists() else 'absent: the guard did not run'
    words = text.split()
    if not words or words[0] not in ('armed', 'disarmed'):
        return None, text
    if len(words) < 2 or not re.fullmatch(r'/dev/watchdog[0-9]+', words[1]):
        raise RuntimeError('invalid trial guard state in ' + str(TRIAL_GUARD_STATE) + ': ' + text)
    identity = (WATCHDOGS / words[1][len('/dev/'):] / 'identity').read_text().strip()
    if identity != 'xen_wdt':
        raise RuntimeError('trial guard device ' + words[1] + ' is ' + identity + ', not xen_wdt')
    return Path(words[1]), text


def disarm_trial_guard():
    """Stop the Xen watchdog of the trial boot. Return a warning when the guard was not armed."""
    device, text = trial_guard()
    if device is None:
        return 'the trial guard was not armed (' + text + '), so this trial boot could not return by itself'
    status = WATCHDOGS / device.name / 'state'
    if status.read_text().strip() == 'active':
        # The character V before the close stops the watchdog (nowayout=0).
        with open(device, 'wb', buffering=0) as stream:
            stream.write(b'V')
    state = status.read_text().strip()
    if state != 'inactive':
        raise RuntimeError('the Xen watchdog ' + str(device) + ' is ' + state + ' after the acceptance; '
                           'the host restarts at its timeout')
    TRIAL_GUARD_STATE.write_text('disarmed ' + str(device) + '\n')
    return None


def verify_tailscale(bundle):
    record = bundle['tailscale']
    for relative, field in (('usr/bin/tailscale', 'tailscale_sha512'),
                            ('usr/sbin/tailscaled', 'tailscaled_sha512'),
                            ('etc/init.d/tailscale', 'openrc_sha512')):
        if sha(Path('/') / relative) != record[field]:
            raise RuntimeError('dom0 upstream Tailscale file differs: ' + relative)
    version = json.loads(run(['tailscale', 'status', '--json']))['Version'].split('-')[0]
    if version != record['version']:
        raise RuntimeError('dom0 is not running the selected upstream Tailscale release')


def persist_runtime(current):
    """Commit only known boot outputs after the identity passes."""
    if identity() != current['tailscale_id']:
        raise RuntimeError('identity verification must pass before runtime persistence')
    commit_boot_outputs(current)


def commit_boot_outputs(current):
    allowed = {'var/lib/tailscale/tailscaled.state', 'etc/apk/protected_paths.d/lbu.list'}
    for line in run(['lbu', 'status']).splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            raise RuntimeError('unrecognized lbu change record')
        name = parts[1]
        tailscale = (re.fullmatch(r'var/lib/tailscale/profile-data(?:/.*)?', name) or
                     any(name == path or name.startswith(path + '/') for path in TAILSCALE_REGENERATED))
        if name not in allowed and not tailscale:
            raise RuntimeError('unrelated post-boot lbu change requires inspection: ' + name)
    # Exclude only regenerable logs and caches, preserving other data that
    # current or future Tailscale versions place in the profile directory.
    for directory in Path('/var/lib/tailscale/profile-data').glob('*/netmap-cache'):
        if directory.is_dir() and not directory.is_symlink():
            run(['lbu', 'exclude', str(directory)])
    for relative in TAILSCALE_REGENERATED:
        if (Path('/') / relative).exists():
            run(['lbu', 'exclude', '/' + relative])
    if run(['lbu', 'status']):
        media(writable=True)
        run(['lbu', 'commit', '-d'])


def start_guests(names):
    """Start each named guest that Xen does not run, after the boot autostart ends."""
    for service in RECOVERY_SERVICES:
        if (Path('/etc/init.d') / service).exists() and not (OPENRC / 'started' / service).exists():
            return {'state': 'waiting', 'reason': service + ' has not started'}
    # A guest that this step creates while xendomains still runs would make
    # xendomains fail on the same guest.
    if ((OPENRC / 'starting' / 'xendomains').exists() or
            not any((OPENRC / state / 'xendomains').exists() for state in ('started', 'failed'))):
        return {'state': 'waiting', 'reason': 'xendomains has not finished the boot autostart'}
    running = domains()
    started, failed = [], {}
    for name in names:
        if name in running:
            continue
        config = Path('/etc/xen') / (name + '.cfg')
        if not config.is_file():
            failed[name] = 'no Xen definition ' + str(config)
            continue
        result = subprocess.run(['xl', 'create', '--quiet', str(config)], capture_output=True, text=True, timeout=120)
        if result.returncode:
            failed[name] = (result.stderr.strip() or 'xl create exit status %d' % result.returncode)[-300:]
        else:
            started.append(name)
    autostart = sorted(path.name[:-len('.cfg')] for path in Path('/etc/xen/auto').glob('*.cfg'))
    return {'state': 'done', 'started': started, 'failed': failed, 'running': sorted(domains()),
            'autostart': autostart}


def stop_guests(names):
    """Shut down each named guest cleanly. It never force-destroys a guest."""
    running = domains()
    requested = [name for name in names if name in running]
    failed = {}
    for name in requested:
        result = subprocess.run(['xl', 'shutdown', name], capture_output=True, text=True, timeout=60)
        if result.returncode:
            failed[name] = (result.stderr.strip() or 'xl shutdown exit status %d' % result.returncode)[-300:]
    deadline = time.monotonic() + 240
    while (set(requested) - set(failed)) & set(domains()) and time.monotonic() < deadline:
        time.sleep(3)
    for name in sorted((set(requested) - set(failed)) & set(domains())):
        failed[name] = 'did not shut down within 4 minutes'
    return {'state': 'done', 'stopped': sorted(set(requested) - set(failed)), 'failed': failed}


def history_entry(module, current):
    """Describe the accepted image and the accepted image that it replaces."""
    path = BASE / 'accepted.json'
    previous = read(path) if path.exists() else None
    if previous and previous['operation'] == current['operation']:
        raise RuntimeError('an earlier run accepted this operation, so the replaced image is unknown')
    before, after = (value and {'image': value['image'], 'commit': value.get('commit'),
                                'packages': module.packages(value['bundle'].get('packages'), value['bundle'])}
                     for value in (previous, current))
    return module.entry(current['operation'], before, after, trigger=current.get('trigger'))


def record_history(current):
    """Write the update history before the acceptance. A failure is a warning."""
    # Only the prepare step of an update stages this module; a reboot test changes no image.
    try:
        spec = importlib.util.spec_from_file_location('update_history', BASE / ('history-' + current['operation'] + '.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as error:
        return 'the update history of ' + current['box'] + '-dom0 was not written: ' + str(error)[-300:]
    return module.record(current['box'] + '-dom0', current['operation'], lambda: history_entry(module, current))


def previous_image(current):
    """The image that the accepted image replaces. Its bundle stays for a rollback."""
    path = BASE / 'accepted.json'
    if not path.exists():
        return None
    accepted = read(path)
    if accepted['operation'] == current['operation'] or accepted['image'] == current['image']:
        return accepted.get('previous_image')
    return accepted['image']


def remove_unused_builds(keep):
    """Delete the bundles and inputs of the builds that are not in keep.

    Their compact evidence stays. main() holds the build lock for each action,
    so no build runs; a build that has not released its resources keeps its
    files and is reported. A second lock of the same file here would conflict
    with the lock of main() in this process."""
    removed, unknown = [], []
    attached = {'/' + item.read_text().strip().removesuffix(' (deleted)').lstrip('/')
                for item in Path('/sys/block').glob('loop*/loop/backing_file')}
    for work in sorted(BUILDS.iterdir()):
        if work.name in keep:
            continue
        try:
            if not ID.fullmatch(work.name) or work.is_symlink() or not work.is_dir():
                raise RuntimeError('unknown entry in dom0 build storage')
            lifecycle = work / 'lifecycle.json'
            if lifecycle.exists() and read(lifecycle).get('stage') != 'cleaned':
                raise RuntimeError('the build has not released its resources')
            paths = [work / name for name in BUILD_FILES if (work / name).exists() or (work / name).is_symlink()]
            if any(path.is_symlink() or not path.is_file() or str(path) in attached for path in paths):
                raise RuntimeError('a build file is not a regular unused file')
            for path in paths:
                path.unlink()
                removed.append(work.name + '/' + path.name)
        except (OSError, ValueError, RuntimeError) as error:
            unknown.append(work.name + ': ' + str(error))
    os.sync()
    return {'kept': sorted(keep), 'removed': removed, 'unknown': unknown}


def accept(current):
    current = verify(current)
    if current['state'] == 'fallback':
        raise RuntimeError('dom0 started the accepted generation; the trial boot did not complete')
    current['previous_image'] = previous_image(current)
    if current.get('trial'):
        mount = media(writable=True)
        before = (BASE / 'operations' / current['operation'] / 'before-grub.cfg').read_text()
        replace_text(mount / 'boot/grub/grub.cfg', grub(Path(current['generation']), mount,
                                                        recovery_entry(before, current['operation'], mount),
                                                        linux_args(current['bundle'])))
        grubenv(mount)
        guard_warning = disarm_trial_guard()
        if guard_warning:
            current['guard_warning'] = guard_warning
    warning = None if current.get('reboot_test') else record_history(current)
    current['state'] = 'accepted'
    save(BASE / 'accepted.json', current)
    save(BASE / 'operations' / current['operation'] / 'record.json', current)
    (BASE / 'pending.json').unlink(); os.sync()
    # The acceptance is complete. A failed deletion is a warning with its cause.
    try:
        cleanup = remove_unused_builds({current['image'], current['previous_image']} - {None})
        problem = '; '.join(cleanup['unknown'])
    except (OSError, ValueError, RuntimeError) as error:
        cleanup, problem = None, str(error)
    if problem:
        problem = 'unused dom0 bundles on ' + current['box'] + '-dom0 kept: ' + problem
    current = dict(current, bundle_cleanup=cleanup, **({'bundle_warning': problem} if problem else {}))
    return dict(current, history_warning=warning) if warning else current


def restore(source, target):
    # Replace by rename: an in-place write fails with ETXTBSY while the file
    # runs, for example tailscaled for each Tailscale SSH session.
    temporary = target.with_name(target.name + '.dom0-restore')
    shutil.copy2(source, temporary)
    os.replace(temporary, target)


def roll_back(current):
    """Make EFI select the accepted system that the fallback entry started."""
    if identity() != current['tailscale_id']:
        raise RuntimeError('dom0 identity changed after the fallback boot; inspect it before a rollback')
    recovery = BASE / 'operations' / current['operation']
    mount = media(writable=True)
    # The fallback started this saved overlay; it becomes the normal overlay again.
    restore(recovery / 'before.apkovl.tar.gz', mount / (current['box'] + '-dom0.apkovl.tar.gz'))
    replace_text(mount / 'boot/grub/grub.cfg', (recovery / 'before-grub.cfg').read_text())
    grubenv(mount)
    commit_boot_outputs(current)
    current['state'] = 'rolled-back'
    save(recovery / 'record.json', current)
    (BASE / 'pending.json').unlink(); os.sync()
    # Only the accepted image and the image that it replaced stay. The record
    # keeps the bundle description for the refusal of the same candidate.
    accepted = read(BASE / 'accepted.json')
    generation = Path(current['generation'])
    loops = {Path(p.read_text().strip()) for p in Path('/sys/block').glob('loop*/loop/backing_file')}
    problems = []
    # The EFI generation of the previous image can go: its bundle stays for a rollback.
    if (generation.parent != mount / 'klokast-dom0' or not ID.fullmatch(generation.name) or
            generation.name == accepted['image']):
        problems.append('the candidate generation ' + str(generation) + ' is not a removable generation')
    elif any(loop.is_relative_to(generation) for loop in loops):
        problems.append('the candidate generation ' + str(generation) + ' is still in use')
    elif generation.is_dir():
        shutil.rmtree(generation); os.sync()
    try:
        cleanup = remove_unused_builds({accepted['image'], accepted.get('previous_image')} - {None})
        problems += cleanup['unknown']
    except (OSError, ValueError, RuntimeError) as error:
        cleanup = None; problems.append(str(error))
    current = dict(current, bundle_cleanup=cleanup)
    if problems:
        current['bundle_warning'] = ('candidate files on ' + current['box'] + '-dom0 kept: ' + '; '.join(problems))
    return current


def abort(current):
    if (current.get('trial') and boot_id() != current['boot_before'] and
            fallback(current, Path('/proc/cmdline').read_text())):
        return roll_back(current)
    if boot_id() != current['boot_before'] or current['state'] == 'rebooting':
        raise RuntimeError('automatic restoration is forbidden after a reboot started; use console recovery')
    if current.get('reboot_test'):
        current['state'] = 'aborted'
        save(BASE / 'operations' / current['operation'] / 'record.json', current)
        (BASE / 'pending.json').unlink(); os.sync()
        return current
    recovery = BASE / 'operations' / current['operation']
    mount = media(writable=True)
    shutil.copyfile(recovery / 'before.apkovl.tar.gz', mount / (current['box'] + '-dom0.apkovl.tar.gz'))
    shutil.copyfile(recovery / 'before-grub.cfg', mount / 'boot/grub/grub.cfg')
    shutil.copyfile(recovery / 'before-repositories', '/etc/apk/repositories')
    if (recovery / 'before-world').exists():
        shutil.copyfile(recovery / 'before-world', '/etc/apk/world')
        shutil.copyfile(recovery / 'before-lbu-list', '/etc/apk/protected_paths.d/lbu.list')
        for relative in (*TAILSCALE_FILES, TAILSCALE_SERVICE):
            target = Path('/') / relative
            source = recovery / 'tailscale-before' / relative
            if source.exists():
                restore(source, target)
            else:
                target.unlink(missing_ok=True)
        service = Path('/') / TAILSCALE_SERVICE
        if service.exists() != TAILSCALE_RUNLEVEL.is_symlink():
            run(['rc-update', 'add' if service.exists() else 'del', service.name, 'default'])
        restore_trial_guard(recovery)

    for prefix, name in VM_RECOVERY_FILES.items():
        restore(recovery / ('before-vm-' + prefix + '.py'), Path('/usr/local/sbin') / name)
    cache = Path('/etc/apk/cache')
    cache.unlink(); cache.symlink_to(current['cache_before'])
    if (recovery / 'before-policy.json').exists():
        shutil.copyfile(recovery / 'before-policy.json', POLICY)
    else:
        POLICY.unlink(missing_ok=True)
    current['state'] = 'aborted'
    save(recovery / 'record.json', current)
    (BASE / 'pending.json').unlink(); os.sync()
    return current


def test_reboot(args):
    if (BASE / 'pending.json').exists():
        raise RuntimeError('complete the pending host update before testing reboot persistence')
    current = read(BASE / 'accepted.json')
    clean()
    if identity() != current['tailscale_id']:
        raise RuntimeError('the Tailscale identity of dom0 is not the one recorded when its boot generation '
                           'was accepted; inspect the dom0 enrollment before a reboot')
    running = run(['uname', '-r'])
    if running != current['bundle']['kernel_release']:
        raise RuntimeError('dom0 runs kernel ' + running + ', but its accepted boot generation has kernel ' +
                           current['bundle']['kernel_release'] + '; inspect the dom0 boot before a reboot')
    # The accepted generation is the GRUB default; a reboot test has no trial selection.
    current.pop('trial', None); current.pop('one_time_cleared', None)
    # VM updates replace guests and their UUIDs after the acceptance. The reboot
    # step compares the guests with this list, taken now, before it stops them.
    current.update(operation=args.operation, state='selected', reboot_test=True, boot_before=boot_id(),
                   domains=domains())
    save(BASE / 'operations' / args.operation / 'record.json', current)
    save(BASE / 'pending.json', current)
    return current


def reboot(current):
    if boot_id() != current['boot_before']:
        return verify(current)
    if current['state'] not in ('selected', 'rebooting'):
        raise RuntimeError('select and persist the candidate before a reboot')
    if current.get('trial'):
        # Check before the guests stop: a refusal must leave them running.
        mount = media(writable=True)
        before = (BASE / 'operations' / current['operation'] / 'before-grub.cfg').read_text()
        if (mount / 'boot/grub/grub.cfg').read_text() != trial_grub(Path(current['generation']), mount, before,
                                                                     current['operation'],
                                                                     linux_args(current['bundle'])):
            raise RuntimeError('GRUB does not hold the trial selection of this operation; host reboot stopped')
    if current['state'] == 'selected':
        clean()
        if domains() != current['domains']:
            raise RuntimeError('guest inventory changed before reboot')
        current['state'] = 'rebooting'; save(BASE / 'pending.json', current)
        run(['xl', 'shutdown', '-a'])
    deadline = time.monotonic() + 300
    while domains():
        if time.monotonic() >= deadline:
            raise RuntimeError('a guest did not shut down; host reboot stopped; resume explicitly')
        time.sleep(3)
    if current.get('trial'):
        grubenv(mount, [('next_entry', 'trial')])
    run(['sync'])
    subprocess.Popen(['/sbin/reboot'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return {'state': 'rebooting', 'operation': current['operation']}


def hold_locks(stack):
    """Take the dom0, VM and image build locks, or name the lock that another operation holds."""
    for name in ('klokast-vm-updates/transaction.lock', 'klokast-vm-templates/build.lock'):
        path = BASE.parent / name
        lock = stack.enter_context(open(path, 'a'))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Before the reboot, the reboot worker holds the locks while it stops the guests.
            raise RuntimeError('another dom0, VM or image build operation holds ' + str(path)) from None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('prepare', 'select', 'reboot', 'verify', 'accept', 'abort', 'status', 'test-reboot',
                                      'start-guests', 'stop-guests'))
    p.add_argument('--box', required=True)
    p.add_argument('--operation'); p.add_argument('--image'); p.add_argument('--sha512')
    p.add_argument('--commit', help='public Platform commit of the controller that runs the update')
    # The same values as update_history.TRIGGERS; the helper runs before that module is loaded.
    p.add_argument('--trigger', choices=('nightly', 'plan', 'manual'), default='manual',
                   help='what started the update, for the update history')
    p.add_argument('--guests', default='', help='comma-separated Xen guest names')
    args = p.parse_args()
    guests = args.guests.split(',') if args.guests else []
    if len(set(guests)) != len(guests) or not all(GUEST.fullmatch(name) for name in guests):
        raise RuntimeError('invalid Xen guest names')
    if (os.geteuid() != 0 or socket.gethostname().split('.')[0] != args.box + '-dom0' or
            not re.fullmatch('[a-z0-9][a-z0-9-]{0,30}', args.box) or
            'control_d' not in Path('/proc/xen/capabilities').read_text()):
        raise RuntimeError('run the transaction on its matching dom0 as root')
    if args.action != 'status' and not ID.fullmatch(args.operation or ''):
        raise RuntimeError('one recorded operation ID is required')
    os.umask(0o077); BASE.mkdir(mode=0o700, exist_ok=True)
    import contextlib
    with contextlib.ExitStack() as stack:
        hold_locks(stack)
        if args.action == 'status':
            result = {k: read(BASE / (k + '.json')) if (BASE / (k + '.json')).exists() else None
                      for k in ('accepted', 'pending')}
            pending = result['pending']
            result['fallback'] = bool(pending and pending.get('trial') and boot_id() != pending['boot_before'] and
                                      fallback(pending, Path('/proc/cmdline').read_text()))
        elif args.action == 'test-reboot':
            result = test_reboot(args)
        elif args.action in ('start-guests', 'stop-guests'):
            # They run also after an abort, when no host transaction is pending.
            result = (start_guests if args.action == 'start-guests' else stop_guests)(guests)
        elif args.action == 'prepare':
            if not ID.fullmatch(args.image or '') or not re.fullmatch('[0-9a-f]{128}', args.sha512 or ''):
                raise RuntimeError('selected build identity is incomplete')
            if not re.fullmatch('[0-9a-f]{40}', args.commit or ''):
                raise RuntimeError('the Platform commit of the update is missing')
            result = prepare(args)
        else:
            if args.action == 'verify' and not (BASE / 'pending.json').exists():
                accepted = read(BASE / 'accepted.json')
                if accepted['operation'] != args.operation:
                    raise RuntimeError('no matching accepted operation')
                print(json.dumps(accepted, sort_keys=True)); return
            current = read(BASE / 'pending.json')
            if current['operation'] != args.operation or current['box'] != args.box:
                raise RuntimeError('another host transaction is pending')
            result = globals()[args.action](current)
        print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
