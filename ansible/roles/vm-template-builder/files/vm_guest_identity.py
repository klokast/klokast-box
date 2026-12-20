"""Copy only bounded machine identity inside an isolated guest."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

IDENTITY = ('var/lib/tailscale/tailscaled.state', 'etc/machine-id',
            'etc/ssh/ssh_host_ed25519_key', 'etc/ssh/ssh_host_ed25519_key.pub',
            'etc/ssh/ssh_host_rsa_key', 'etc/ssh/ssh_host_rsa_key.pub',
            'etc/ssh/ssh_host_ecdsa_key', 'etc/ssh/ssh_host_ecdsa_key.pub')
REQUIRED = {'var/lib/tailscale/tailscaled.state',
            'etc/ssh/ssh_host_ed25519_key', 'etc/ssh/ssh_host_ed25519_key.pub'}


def create_identity(target):
    """Make the SSH host identity of a new VM that has no old root.

    The RSA key is the host identity (doc/cryptography.md#ssh-host-keys). The
    Ed25519 key is the second file that the next replacement requires. The
    machine ID stays absent, as for an old root without one.
    """
    ssh = target / 'etc/ssh'
    if ssh.is_symlink(): raise RuntimeError('new image SSH directory is a link')
    for name in IDENTITY:
        if (target / name).exists() or (target / name).is_symlink():
            raise RuntimeError('new image contains an unrecorded VM identity: ' + name)
    ssh.mkdir(parents=True, exist_ok=True)
    for kind, extra in (('rsa', ['-b', '3072']), ('ed25519', [])):
        key = ssh / ('ssh_host_' + kind + '_key')
        completed = subprocess.run(['ssh-keygen', '-q', '-t', kind, *extra, '-N', '', '-C', '', '-f', str(key)],
                                   capture_output=True, text=True, timeout=120)
        if completed.returncode:
            raise RuntimeError('ssh-keygen of the ' + kind + ' host key failed: ' + (completed.stderr or completed.stdout)[-1000:])
        key.chmod(0o600)
    return {name: hashlib.sha512((target / name).read_bytes()).hexdigest()
            for name in IDENTITY if (target / name).is_file()}


def preserve_identity(source, target, *, tailscale_source=None, require_ssh=True):
    copied = {}
    required = REQUIRED if require_ssh else {'var/lib/tailscale/tailscaled.state'}
    for name in IDENTITY:
        override = name == 'var/lib/tailscale/tailscaled.state' and tailscale_source is not None
        old = tailscale_source if override else source/name
        boundary = Path('/srv/retained') if override else source
        if not old.exists() and not old.is_symlink():
            if name in required: raise RuntimeError('required VM identity is absent: '+name)
            if name.startswith('etc/ssh/') and ((target/name).exists() or (target/name).is_symlink()):
                raise RuntimeError('new image contains an unrecorded SSH host identity: '+name)
            if name == 'etc/machine-id':
                # Absence is recorded explicitly; do not invent a legacy identity.
                new=target/name
                if new.is_symlink():raise RuntimeError('new machine ID path is a link')
                new.unlink(missing_ok=True)
            continue
        if old.is_symlink() or not old.is_file() or not old.resolve().is_relative_to(boundary):
            raise RuntimeError('VM identity has an unsafe path: '+name)
        if old.stat().st_size > 2*1024*1024: raise RuntimeError('VM identity exceeds its size limit')
        new = target/name
        new.parent.mkdir(parents=True, exist_ok=True)
        if new.is_symlink(): raise RuntimeError('new image identity path is a link')
        shutil.copy2(old, new)
        os.chown(new, old.stat().st_uid, old.stat().st_gid)
        checksum = hashlib.sha512(old.read_bytes()).hexdigest()
        if hashlib.sha512(new.read_bytes()).hexdigest() != checksum:
            raise RuntimeError('VM identity copy failed verification')
        copied[name] = checksum
    return copied

