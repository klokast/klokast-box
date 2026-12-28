"""The algorithm values of doc/cryptography.md for Platform code.

ssh-crypto-policy.conf is the one source of the SSH values. Ansible roles read
the same file. ansible/tests/test_cryptography_policy.py binds both files to
the algorithm table of the document.
"""
from pathlib import Path

SSH_POLICY = Path(__file__).with_name('ssh-crypto-policy.conf')

TLS_VERSION = 'TLSv1.3'
TLS_GROUP = 'X25519MLKEM768'
TLS_CIPHERSUITE = 'TLS_AES_256_GCM_SHA384'


def ssh_settings():
    """Return the SSH policy as [(keyword, value)], in file order."""
    settings = []
    for line in SSH_POLICY.read_text().splitlines():
        if line and not line.startswith('#'):
            keyword, value = line.split(' ', 1)
            settings.append((keyword, value))
    return settings
