"""Explicit same-controller preservation; managed authority is reconstructed."""

# Same-controller state only. Managed /etc trees, source checkouts and obsolete
# authority publications are absent. Provider files have a separate allowlist.
# vm_infrastructure_storage.DIRECTORIES names each directory entry; others are files.
PRESERVE = (
    'var/lib/tailscale', 'etc/machine-id',
    'etc/ssh/ssh_host_ed25519_key', 'etc/ssh/ssh_host_ed25519_key.pub',
    'etc/ssh/ssh_host_rsa_key', 'etc/ssh/ssh_host_rsa_key.pub',
    'etc/ssh/ssh_host_ecdsa_key', 'etc/ssh/ssh_host_ecdsa_key.pub',
    'home/neo/.ssh/authorized_keys', 'home/smith/.ssh/authorized_keys',
    'home/smith/.ssh/github-klokast-instance', 'home/smith/.ssh/github-klokast-instance.pub',
    'home/smith/private/klokast/dom0-console.yml',
    'home/smith/private/klokast/platform-resources.yml',
    'home/smith/private/klokast/air-maintenance',
    'home/smith/private/klokast/air-workspace',
    'home/smith/private/klokast/openclaw-vpn.yml',
    'home/smith/private/klokast/platform-map-overrides.yml',
    'home/smith/private/klokast/vpn-egress',
    'home/smith/private/klokast/codex-archives',
    'home/smith/private/klokast/apps', 'home/smith/private/klokast/evidence',
    'home/smith/private/klokast/logs',
    'home/smith/private/klokast/nanokvm',
    'var/lib/klokast/operations-journal', 'var/lib/klokast/updates',
    'var/lib/klokast/apply-used-nonces', 'var/lib/klokast/apply-executions',
    'var/lib/klokast/airunner-migration', 'var/lib/klokast/legacy-input-recovery',
    'var/lib/klokast/private-source-recoveries', 'var/lib/klokast/instance-recovery-manifests',
    'var/log/klokast',
)
# The root-held credentials live in one directory, which the boot binds from
# the retained data volume (vm_infrastructure_storage.bind_mappings): an update
# survives a restart of the root (OPS-1) and atomic replacement still works.
CREDENTIALS = 'etc/klokast/secret-authority'
PROVIDER_FILES = (CREDENTIALS + '/tailscale-policy.env', CREDENTIALS + '/tailscale-devices.env',
                  'etc/klokast/secret-authority/github-app.env',
                  'etc/klokast/secret-authority/github-app.pem',
                  'etc/klokast/secret-authority/air-git.json',
                  'home/smith/.ssh/github-klokast-instance-write',
                  'etc/klokast/secret-authority/apps/static-site/cloudflared-token',
                  'etc/klokast/secret-authority/instance-bootstrap/github-app.env',
                  'etc/klokast/secret-authority/instance-bootstrap/github-app.pem',
                  'etc/klokast/secret-authority/instance-development/github-app.env',
                  'etc/klokast/secret-authority/instance-development/github-app.pem')

# The old root paths of credentials that moved into CREDENTIALS. A replacement
# from a root of before the move reads them there once.
LEGACY_CREDENTIALS = {'etc/klokast/tailscale-policy.env': CREDENTIALS + '/tailscale-policy.env',
                      'etc/klokast/tailscale-devices.env': CREDENTIALS + '/tailscale-devices.env'}

# Git credentials live in retained SSH directories.
READ_ONLY_CREDENTIALS = ('etc/klokast/secret-authority/github-metadata.json',)
ROOT_CREDENTIALS = tuple(p for p in PROVIDER_FILES if p.startswith('etc/')) + READ_ONLY_CREDENTIALS
PRESERVE += PROVIDER_FILES + READ_ONLY_CREDENTIALS


def preserve_credentials(source, target):
    """Copy the credential files of this stopped controller's root into the retained state TARGET.

    Only a root of before the move to the retained data volume holds them: a
    file that TARGET already has must be the same, else the copy stops.
    """
    import hashlib
    import os
    import shutil
    import stat
    import tempfile
    for relative in ROOT_CREDENTIALS:
        found = [source / name for name in (relative, *(k for k, v in LEGACY_CREDENTIALS.items() if v == relative))
                 if (source / name).exists() or (source / name).is_symlink()]
        if not found:
            continue
        if len(found) > 1:
            raise RuntimeError('same-controller credential is at its old and new path: ' + relative)
        old = found[0]
        info = old.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0 or
                stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 2 * 1024 * 1024 or
                not old.resolve().is_relative_to(source.resolve())):
            raise RuntimeError('same-controller credential has unsafe metadata: ' + relative)
        new = target / relative
        if new.exists() or new.is_symlink():
            if new.is_symlink() or not new.is_file() or new.read_bytes() != old.read_bytes():
                raise RuntimeError('retained credential differs from the old root copy: ' + relative)
            continue
        new.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if new.is_symlink() or not new.parent.resolve().is_relative_to(target.resolve()):
            raise RuntimeError('candidate credential path escapes its root')
        descriptor, name = tempfile.mkstemp(dir=new.parent, prefix='.' + new.name + '.replacement-')
        temporary = new.with_name(name.split('/')[-1])
        try:
            with os.fdopen(descriptor, 'wb') as output, old.open('rb') as input_file:
                shutil.copyfileobj(input_file, output)
                output.flush(); os.fsync(output.fileno())
                os.fchown(output.fileno(), info.st_uid, info.st_gid)
            if hashlib.sha512(temporary.read_bytes()).digest() != hashlib.sha512(old.read_bytes()).digest():
                raise RuntimeError('same-controller credential copy failed verification')
            temporary.replace(new)
            directory = os.open(new.parent, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(directory)
            finally: os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

