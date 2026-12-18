"""Tailnet host keys come only from platform-known-hosts: doc/architecture.md#overlay-management-plane."""
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
# The runner accounts keep a known_hosts file; a controller keeps none (see below).
ROLES = {'air-user-bootstrap': 'main.yml', 'ops-airunner': 'main.yml'}


def task(role, file, name):
    tasks = yaml.safe_load((ROOT / 'ansible/roles' / role / 'tasks' / file).read_text())
    return next(t for t in tasks if t['name'] == name)


class KnownHostsTest(unittest.TestCase):
    def test_each_account_keeps_only_the_github_rsa_pin(self):
        lines = ['github.com ssh-rsa AAAA', 'github.com ssh-ed25519 AAAA', 'github.com ecdsa-sha2-nistp256 AAAA',
                 'k002-dom0 ssh-ed25519 AAAA', 'k001-ops.tail6c4921.ts.net ssh-ed25519 AAAA',
                 '|1|Q4FS|lmCX ssh-ed25519 AAAA', 'k002-dom0 ssh-rsa AAAA']
        for role, file in ROLES.items():
            with self.subTest(role=role):
                rule = task(role, file, 'Keep only the pinned GitHub RSA host key')['ansible.builtin.lineinfile']
                self.assertEqual(rule['state'], 'absent')
                self.assertEqual([line for line in lines if not re.search(rule['regexp'], line)],
                                 ['github.com ssh-rsa AAAA'])

    def test_controller_ssh_reads_github_keys_only_from_its_root(self):
        # doc/platform-updates.md#retained-controller-and-runner-state: the home of smith is retained.
        rendered = yaml.safe_load((ROOT / 'ansible/roles/ops-controller/tasks/rendered-files.yml').read_text())
        files = rendered[1]['ansible.builtin.set_fact']['ops_controller_rendered_files']
        self.assertEqual((files['/etc/ssh/ssh_known_hosts']['mode'], files['/etc/ssh/ssh_known_hosts']['owner']),
                         ('0644', 'root'))
        content = files['/etc/ssh/ssh_config.d/10-klokast-github.conf']['content'].splitlines()
        for line in ('Host github.com ssh.github.com', '    StrictHostKeyChecking yes', '    UpdateHostKeys no',
                     '    UserKnownHostsFile none', '    GlobalKnownHostsFile /etc/ssh/ssh_known_hosts'):
            self.assertIn(line, content)
        for path in ('ansible/roles/ops-controller/tasks/instance.yml', 'ansible/playbooks/68-ops-instance-git.yml',
                     'ansible/roles/vm-template-builder/files/vm_control_personalize.py'):
            text = (ROOT / path).read_text()
            self.assertFalse('.ssh/known_hosts' in text or 'UserKnownHostsFile' in text,
                             path + ' names a retained known_hosts file')

    def test_controller_ssh_reads_tailnet_keys_from_the_network_map(self):
        tools = yaml.safe_load((ROOT / 'ansible/roles/ops-controller/tasks/development-tools.yml').read_text())
        names = [t['name'] for t in tools]
        rendered = yaml.safe_load((ROOT / 'ansible/roles/ops-controller/tasks/rendered-files.yml').read_text())
        self.assertIn("platform_magicdns_suffix is match('^[a-z0-9-]+(\\.[a-z0-9-]+)+$')",
                      rendered[0]['ansible.builtin.assert']['that'])
        rule = rendered[1]['ansible.builtin.set_fact']['ops_controller_rendered_files'][
            '/etc/ssh/ssh_config.d/20-klokast-tailnet-hosts.conf']
        self.assertEqual((rule['mode'], rule['owner']), ('0644', 'root'))
        content = rule['content'].splitlines()
        for line in ('CanonicalizeHostname yes', 'CanonicalDomains {{ platform_magicdns_suffix }}',
                     'CanonicalizeMaxDots 0', 'CanonicalizeFallbackLocal yes',
                     'Match final host "*.{{ platform_magicdns_suffix }}"', '    StrictHostKeyChecking yes',
                     '    UpdateHostKeys no', '    UserKnownHostsFile none', '    GlobalKnownHostsFile none',
                     '    KnownHostsCommand /usr/local/bin/platform-known-hosts %H'):
            self.assertIn(line, content)
        # The rule uses the installed key source.
        self.assertLess(names.index('Install the static controller files of the public tree'),
                        names.index('Install the rendered controller files'))
        import json
        self.assertIn('/usr/local/bin/platform-known-hosts', {entry['destination'] for entry in json.loads(
            (ROOT / 'ansible/roles/ops-controller/files/tree-files.json').read_text())['files']})

if __name__ == '__main__':
    unittest.main()
