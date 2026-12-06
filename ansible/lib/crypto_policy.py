"""The algorithm values of doc/cryptography.md for Platform code.

ssh-crypto-policy.conf is the one source of the SSH values. Ansible roles read
the same file. ansible/tests/test_cryptography_policy.py binds both files to
the algorithm table of the document.
"""
from pathlib import Path

SSH_POLICY = Path(__file__).with_name('ssh-crypto-policy.conf')

TLS_VERSION = 'TLSv1.3'
TLS_GROUP = 'X25519MLKEM768'
TLS_CIPHERSUITE = 'TLS_CHACHA20_POLY1305_SHA256'


def ssh_settings():
    """Return the SSH policy as [(keyword, value)], in file order."""
    settings = []
    for line in SSH_POLICY.read_text().splitlines():
        if line and not line.startswith('#'):
            keyword, value = line.split(' ', 1)
            settings.append((keyword, value))
    return settings


def ssh_config_text():
    """Return the policy lines for an sshd_config or ssh_config file."""
    return ''.join(keyword + ' ' + value + '\n' for keyword, value in ssh_settings())


def ssh_options():
    """Return the policy as OpenSSH client arguments: ['-o', 'Keyword=value', ...]."""
    options = []
    for keyword, value in ssh_settings():
        options += ['-o', keyword + '=' + value]
    return options
