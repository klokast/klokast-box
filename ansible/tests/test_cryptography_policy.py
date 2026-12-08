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
    'SHA-256 digest': r"hashlib\.sha256\b|hash\('sha256'\)|checksum_algorithm: *sha256\b|checksum: *[\"']?sha256:",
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
    # Upstream digest formats: the GitHub release asset digest of Codex and
    # the published checksum of a public controller tool.
    # Labels: Xen MAC addresses, cache file names and a sort order.
    'SHA-256 digest': {'ansible/lib/codex_artifact.py', 'ansible/roles/ops-controller/tasks/public-tool-download.yml',
                       'ansible/inventory-policy/group_vars/vm_dom0.yml', 'ansible/execution-inventory/group_vars/vm_dom0.yml',
                       'ansible/lib/routing_profile.py', 'ansible/roles/vpn-egress-runtime/files/vpn-egress-relays',
                       'klokast-dev/lib/air.py'},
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
    # Phase 3, SHA-512 digests. Each step removes the files that it changes.
    'SHA-256 digest': {
        'ansible/bin/compare-instance-input-absence',
        'ansible/bin/development-migration-check',
        'ansible/lib/claude_artifact.py',
        'ansible/lib/consumer_absence_commands.py',
        'ansible/lib/consumer_absence_dispatch.py',
        'ansible/lib/infrastructure_images.py',
        'ansible/lib/klokast_instance.py',
        'ansible/lib/legacy_vm_retirement.py',
        'ansible/lib/ops_replacement.py',
        'ansible/lib/ops_replacement_inputs.py',
        'ansible/lib/platform_inventory.py',
        'ansible/lib/platform_resource_compiler.py',
        'ansible/lib/platform_resource_model.py',
        'ansible/lib/platform_source.py',
        'ansible/lib/platform_update_metadata.py',
        'ansible/lib/platform_updates.py',
        'ansible/lib/platform_vpn_egress.py',
        'ansible/lib/router_candidate.py',
        'ansible/lib/router_initial_contact.py',
        'ansible/lib/router_overlay_ipv6.py',
        'ansible/lib/router_personalize.py',
        'ansible/lib/router_state.py',
        'ansible/lib/router_tailscale.py',
        'ansible/lib/router_template_inputs.py',
        'ansible/lib/tailscale_distsign.py',
        'ansible/lib/vm_app_compatibility.py',
        'ansible/lib/vm_configuration_identity.py',
        'ansible/lib/vm_control_probe.py',
        'ansible/lib/vm_infrastructure_source.py',
        'ansible/lib/vm_router_updates.py',
        'ansible/lib/vm_service_probe.py',
        'ansible/lib/vm_supervised_probe.py',
        'ansible/lib/vm_template_inputs.py',
        'ansible/lib/vpn_egress_provisioning.py',
        'ansible/lib/vpn_routing_assignment.py',
        'ansible/lib/xen_build_runtime.py',
        'ansible/playbooks/65-ops-replace.yml',
        'ansible/playbooks/69-vpn-egress-verify.yml',
        'ansible/playbooks/74-dom0-image-reuse.yml',
        'ansible/roles/airunner-migration/files/airunner-migrate',
        'ansible/roles/dom0-image-builder/files/dom0-build-guest',
        'ansible/roles/dom0-update/files/dom0_update.py',
        'ansible/roles/infrastructure-guest/files/infrastructure-guest-dom0',
        'ansible/roles/infrastructure-guest/files/ops-controller-replacement',
        'ansible/roles/infrastructure-guest/files/ops-replacement-fixture-guest',
        'ansible/roles/router-alpine-rootfs/files/router-template-guest',
        'ansible/roles/shared-xen-guests/tasks/apply-one.yml',
        'ansible/roles/vm-bootstrap-access-retire/files/retire-bootstrap-access',
        'ansible/roles/vm-bootstrap-access-retire/tasks/main.yml',
        'ansible/roles/vm-personalize/files/vm_personalize.py',
        'ansible/roles/vm-retained-data/files/retained_data.py',
        'ansible/roles/vm-service-update/files/vm_service_engine.py',
        'ansible/roles/vm-service-update/files/vm_service_finalization.py',
        'ansible/roles/vm-template-builder/files/vm-infrastructure-finalize',
        'ansible/roles/vm-template-builder/files/vm-service-finalize',
        'ansible/roles/vm-template-builder/files/vm-template-build-dom0',
        'ansible/roles/vm-template-builder/files/vm-template-build-guest',
        'ansible/roles/vm-template-builder/files/vm_control_personalize.py',
        'ansible/roles/vm-template-builder/files/vm_controller_state.py',
        'ansible/roles/vm-template-builder/files/vm_dmz_personalize.py',
        'ansible/roles/vm-template-builder/files/vm_guest_identity.py',
        'ansible/roles/vm-template-builder/files/vm_infrastructure_storage.py',
        'ansible/roles/vm-template-builder/files/vm_router_state.py',
        'ansible/roles/vm-template-builder/files/vm_vpn_reconstruct.py',
        'ansible/roles/vm-template-cleanup/files/vm-template-cleanup',
        'ansible/roles/vm-update-inventory/files/collect-vm-update-facts',
        'ansible/roles/vm-update-recovery/files/vm-update-recovery-test',
        'ansible/roles/vm-update-recovery/files/vm_update_engine.py',
        'ansible/roles/vm-update-recovery/files/vm_update_native.py',
        'apps/household-vpn/ansible/roles/household-vpn-runtime/files/household-vpn-refresh',
        'apps/household-vpn/ansible/roles/household-vpn-runtime/tasks/main.yml',
        'apps/music/ansible/roles/music-backend-removal/files/music-data-inventory.py',
        'apps/static-site/ansible/roles/static-site-runtime/files/vm_compatibility.py',
        'apps/torrent/ansible/roles/torrent-runtime/files/torrent-vpn-refresh',
        'apps/torrent/ansible/roles/torrent-runtime/tasks/main.yml',
        'klokast-dev/lib/platform_client.py',
        'klokast-ops/secret-authority/bin/freebox-ipv6-broker',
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
