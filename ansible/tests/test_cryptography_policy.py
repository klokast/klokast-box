#!/usr/bin/env python3
"""Bind Platform code to doc/cryptography.md.

The algorithm table of the document is the source of the values. The test
fails when the SSH policy file, crypto_policy.py or a TLS server
configuration names another value, and when a tracked file names a forbidden
algorithm outside the exceptions and the known violations.
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import crypto_policy  # noqa: E402

DOC = ROOT / 'doc/cryptography.md'
POLICY_LOOKUP = "playbook_dir ~ '/../lib/ssh-crypto-policy.conf'"

# Each OpenSSH server configuration that the Platform writes.
SSHD_WRITERS = (
    'ansible/roles/vm-base/tasks/main.yml',
)

FORBIDDEN = {
    'TLS 1.2 or older': r'TLSv1\.[012]\b|TLSv1_[012]\b|tls1_[012]\b|--tlsv1\.[012]\b',
    'RSA SSH signature with SHA-256': r'\brsa-sha2-256\b',
    'ECDSA SSH key': r'\becdsa-sha2-',
    'Ed25519 SSH key': r"\bssh-ed25519\b|-t['\", ]+ed25519\b|^\s+- ed25519\s*$",
    'ChaCha20 or AES-128 cipher': r'chacha20-poly1305@openssh\.com|TLS_CHACHA20_POLY1305_SHA256|'
                                  r'TLS_AES_128_GCM_SHA256|\baes128-(?:gcm|ctr)\b',
    'CBC mode': r'\baes-(?:128|192|256)-cbc\b',
    'classical SSH key exchange': r'\bcurve25519-sha256\b|\bsntrup761x25519-sha512\b|diffie-hellman-group',
    'all SSH host key types': r'ssh-keygen\s+-A\b',
    'SSH algorithm setting': r'\b(?:KexAlgorithms|Ciphers|MACs|HostKeyAlgorithms|PubkeyAcceptedAlgorithms|'
                             r'PubkeyAcceptedKeyTypes|CASignatureAlgorithms)[ =]',
    'SHA-256 checksum command': r'\bsha256sum\b',
    'MD5 crypt': r"\$1\$[A-Za-z0-9./]|password_hash\('md5'\)",
    'restic': r'\brestic (?:init|snapshots|forget|restore|check|backup /)|^\s+restic \\$',
}

# doc/cryptography.md#exceptions
EXCEPTIONS = {
    # Vendor protocols: the NanoKVM password transport.
    'CBC mode': {'ansible/bin/nanokvm-virtual-media', 'klokast-ops/runbooks/60-nanokvm-recovery-skill.md'},
    'SSH algorithm setting': {'ansible/lib/ssh-crypto-policy.conf'},
    # Tailscale SSH host key files: identity code checks and keeps each type
    # that tailscaled publishes. No client accepts these types.
    # Planned connector commit signatures: ecdsa-sha2-nistp384 until OpenSSH has ML-DSA.
    'ECDSA SSH key': {'ansible/roles/vm-personalize/files/vm_personalize.py',
                      'doc/connectors.md', 'doc/klokast-instance-specification.md'},
    'Ed25519 SSH key': {'ansible/roles/vm-personalize/files/vm_personalize.py',
                        'ansible/roles/infrastructure-guest/files/ops-replacement-fixture-guest'},
    # doc/cryptography.md#enforcement: the live probes send these offers, which
    # the server must refuse.
    'ChaCha20 or AES-128 cipher': {'apps/local-ingress/ansible/roles/local-ingress-verification/tasks/main.yml'},
}

# doc/cryptography.md#remaining. Each phase removes its entries; the list can
# only become shorter.
KNOWN_VIOLATIONS = {
    # Phase 2, SSH user keys. The first-contact key check also accepts ECDSA.
    'ECDSA SSH key': {'ansible/lib/router_initial_contact.py'},
    'Ed25519 SSH key': {
        'ansible/lib/ssh-crypto-policy.conf', 'ansible/lib/router_initial_contact.py',
        'ansible/playbooks/68-ops-instance-git.yml', 'ansible/roles/air-user-bootstrap/tasks/main.yml',
        'ansible/roles/bootstrap-live-builder/tasks/main.yml', 'ansible/roles/ops-airunner/tasks/main.yml',
        'ansible/roles/ops-controller/tasks/instance.yml', 'ansible/roles/ops-controller/tasks/main.yml',
        'ansible/roles/vm-bootstrap-access-retire/files/retire-bootstrap-access',
        'ansible/roles/vm-template-builder/files/vm_infrastructure_personalize.py',
        'apps/static-site/ansible/roles/static-site-runtime/tasks/main.yml', 'klokast-dev/lib/controller_setup.py',
        'klokast-ops/ansible/roles/source-repositories/tasks/main.yml',
        'klokast-ops/ansible/roles/vultr-coder-guest/tasks/main.yml', 'klokast-ops/secret-authority/bin/ksa-air-git',
        'klokast-ops/secret-authority/bin/ksa-instance-key', 'klokast-ops/terraform/vultr-ops/20-manual-credentials.md',
        'klokast-ops/terraform/vultr-ops/tests/vultr_ops.tftest.hcl', 'klokast-ops/terraform/vultr-ops/variables.tf',
    },
    # Phase 3, SHA-512 digests.
    'SHA-256 checksum command': {
        'ansible/bin/archive-codex-sessions', 'ansible/bin/bootstrap-live-iso-release', 'ansible/bin/platform-image-build',
        'ansible/roles/bootstrap-live-builder/tasks/main.yml', 'ansible/roles/diskless-seed-source/tasks/main.yml',
        'apps/bootstrap-iso-debian/build-alpine-seed.sh', 'apps/nextcloud-v2/bin/nextcloud-v2ctl',
        'klokast-ops/runbooks/82-archive-hetzner-codex-sessions.md',
    },
}


def algorithm_table():
    section = DOC.read_text().split('\n## Algorithms\n', 1)[1].split('\n## ', 1)[0]
    table = {}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if line.startswith('|') and len(cells) == 3 and cells[0] not in ('Usage', '---'):
            table[cells[0]] = re.findall(r'`([^`]+)`', cells[1])
    return table


def tracked_text_files():
    names = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, capture_output=True, check=True).stdout
    for name in names.decode().split('\0'):
        path = ROOT / name
        # Tests name forbidden values to prove that the code refuses them.
        if (not name or name == 'doc/cryptography.md' or name.startswith('ansible/tests/')
                or name.endswith('_test.py') or not path.is_file()):
            continue
        try:
            yield name, path.read_text(encoding='utf-8')
        except UnicodeDecodeError:
            continue


class AlgorithmValues(unittest.TestCase):
    def setUp(self):
        self.table = algorithm_table()

    def test_each_usage_has_one_value(self):
        for usage, values in self.table.items():
            if usage != 'Random values':
                self.assertEqual(len(values), 1, usage)
                self.assertNotIn(',', values[0], usage)

    def test_ssh_policy_file_is_the_table(self):
        settings = crypto_policy.ssh_settings()
        self.assertEqual([keyword for keyword, _ in settings],
                         ['KexAlgorithms', 'Ciphers', 'MACs', 'HostKeyAlgorithms', 'RequiredRSASize',
                          'PubkeyAcceptedAlgorithms'])
        usage = {'KexAlgorithms': 'SSH key exchange', 'Ciphers': 'SSH cipher', 'MACs': 'SSH MAC',
                 'HostKeyAlgorithms': 'SSH host key', 'RequiredRSASize': 'SSH RSA key size',
                 'PubkeyAcceptedAlgorithms': 'SSH user key'}
        for keyword, value in settings:
            self.assertEqual([value], self.table[usage[keyword]], keyword)

    def test_tls_values_are_the_table(self):
        self.assertEqual([crypto_policy.TLS_VERSION], self.table['TLS version'])
        self.assertEqual([crypto_policy.TLS_GROUP], self.table['TLS key exchange with browsers'])
        self.assertEqual([crypto_policy.TLS_CIPHERSUITE], self.table['TLS cipher suite'])

    def test_local_ingress_serves_only_the_table_values(self):
        role = ROOT / 'apps/local-ingress/ansible/roles/local-ingress'
        defaults = yaml.safe_load((role / 'defaults/main.yml').read_text())
        self.assertEqual(defaults['local_ingress_tls_version'], crypto_policy.TLS_VERSION)
        self.assertEqual(defaults['local_ingress_tls_group'], crypto_policy.TLS_GROUP)
        self.assertEqual(defaults['local_ingress_tls_ciphersuite'], crypto_policy.TLS_CIPHERSUITE)
        self.assertEqual([defaults['local_ingress_tls_certificate_curve']], self.table['TLS certificate key for browsers'])
        nginx = (role / 'templates/nginx.conf.j2').read_text()
        for line in ('ssl_protocols {{ local_ingress_tls_version }};',
                     'ssl_ecdh_curve {{ local_ingress_tls_group }};',
                     'ssl_conf_command Ciphersuites {{ local_ingress_tls_ciphersuite }};'):
            self.assertEqual(nginx.count(line), 1, line)
        self.assertNotRegex(nginx, r'\bssl_ciphers\b')


class PolicyInstallation(unittest.TestCase):
    def test_each_platform_sshd_configuration_includes_the_policy(self):
        for name in SSHD_WRITERS:
            text = (ROOT / name).read_text()
            self.assertIn(POLICY_LOOKUP, text, name)
            self.assertIn('HostKey /etc/ssh/ssh_host_rsa_key', text, name)
            self.assertEqual(text.count('HostKey '), 1, name)

    def test_platform_ssh_clients_apply_the_policy(self):
        controller = (ROOT / 'ansible/roles/ops-controller/tasks/development-tools.yml').read_text()
        self.assertIn("src: '{{ playbook_dir }}/../lib/ssh-crypto-policy.conf'\n"
                      "    dest: /etc/ssh/ssh_config.d/10-klokast-crypto.conf", controller)
        sys.path.insert(0, str(ROOT / 'ansible/lib'))
        import vm_template_inputs
        self.assertEqual(vm_template_inputs.AIR_ROOT_FILES['etc/ssh/ssh_config.d/10-klokast-crypto.conf'],
                         ('lib/ssh-crypto-policy.conf', 0o644))
        # The runner Git command uses -F /dev/null, so it gives the options itself.
        runner_git = (ROOT / 'ansible/roles/air-user-bootstrap/tasks/main.yml').read_text()
        self.assertIn(POLICY_LOOKUP, runner_git)
        static_site = (ROOT / 'apps/static-site/ansible/roles/static-site-runtime/templates/'
                              'static-site-git-ssh-config.j2').read_text()
        self.assertIn('ansible/lib/ssh-crypto-policy.conf', static_site)

    def test_rsa_host_keys_have_3072_bits_before_clients_require_them(self):
        # doc/cryptography.md#rollout: the controller checks every peer before it
        # installs the host key source and the client policy.
        tools = (ROOT / 'ansible/roles/ops-controller/tasks/development-tools.yml').read_text()
        check = tools.index('platform-known-hosts --check')
        self.assertLess(check, tools.index("dest: /usr/local/bin/platform-known-hosts"))
        self.assertLess(check, tools.index('dest: /etc/ssh/ssh_config.d/10-klokast-crypto.conf'))
        # tailscaled makes a 2048-bit RSA key on a host without one: dom0 gets
        # a 3072-bit key at its first boot and from each Tailscale converge.
        dom0 = yaml.safe_load((ROOT / 'ansible/roles/dom0-tailscale/tasks/main.yml').read_text())
        names = [task['name'] for task in dom0]
        replace = names.index('Replace a dom0 Tailscale SSH RSA host key that has fewer than 3072 bits')
        decide = names.index('Detect whether Tailscale must restart outside its SSH session')
        self.assertLess(replace, decide)
        self.assertIn('rsa_keygen_bits:3072', dom0[replace]['ansible.builtin.shell'])
        self.assertIn('dom0_tailscale_rsa_host_key_replacement is changed',
                      dom0[decide]['ansible.builtin.set_fact']['tailscale_restart_required'])
        init = (ROOT / 'ansible/roles/diskless-apkovl/templates/klokast-diskless-bootstrap.init.j2').read_text()
        start = init.split('\nensure_tailscale_service_started() {\n', 1)[1]
        self.assertTrue(start.startswith('\tensure_tailscale_rsa_host_key || return 1\n'))
        self.assertIn('rsa_keygen_bits:3072', init)
        router = (ROOT / 'ansible/lib/router_initial_contact.py').read_text()
        self.assertIn("size = ['-b', '3072'] if name == 'rsa' else []", router)


class ForbiddenNames(unittest.TestCase):
    def test_forbidden_names_appear_only_in_exceptions_and_known_violations(self):
        hits = {name: set() for name in FORBIDDEN}
        for path, text in tracked_text_files():
            for name, pattern in FORBIDDEN.items():
                if re.search(pattern, text, re.MULTILINE):
                    hits[name].add(path)
        for name in FORBIDDEN:
            with self.subTest(forbidden=name):
                allowed = EXCEPTIONS.get(name, set()) | KNOWN_VIOLATIONS.get(name, set())
                self.assertEqual(sorted(hits[name] - allowed), [], 'forbidden ' + name)
                # A fixed violation leaves the list, so the list only shrinks.
                self.assertEqual(sorted(allowed - hits[name]), [], 'stale allowance for ' + name)


if __name__ == '__main__':
    unittest.main()
