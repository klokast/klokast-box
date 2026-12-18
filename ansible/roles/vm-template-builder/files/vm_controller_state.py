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
    # The log directory of each controller tool that writes one; the boot
    # removes the logs of a removed tool and every loose file.
    *('home/smith/private/klokast/logs/' + tool for tool in
      ('bootstrap-live-iso', 'decommission-box', 'platform-logs', 'provision-box', 'provision-ops-vm')),
    'home/smith/private/klokast/nanokvm',
    'var/lib/klokast/operations-journal', 'var/lib/klokast/updates',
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

# Git credentials live in retained SSH directories.
READ_ONLY_CREDENTIALS = ('etc/klokast/secret-authority/github-metadata.json',)
PRESERVE += PROVIDER_FILES + READ_ONLY_CREDENTIALS
