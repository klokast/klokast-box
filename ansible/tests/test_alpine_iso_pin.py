"""The ISO that starts a new dom0 has the pinned digest; the mirror that supplies it is not trusted."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'ansible/roles/diskless-seed-source'
SCRIPT = ROOT / 'apps/bootstrap-iso-debian/build-alpine-seed.sh'
FALSE_ISO = b'an ISO that a mirror changed\n'


class AlpineIsoPinTests(unittest.TestCase):
    def setUp(self):
        self.defaults = yaml.safe_load((ROLE / 'defaults/main.yml').read_text())
        self.tasks = yaml.safe_load((ROLE / 'tasks/main.yml').read_text())
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.iso = self.directory / 'false.iso'
        self.iso.write_bytes(FALSE_ISO)

    def test_the_version_and_the_digest_have_one_place(self):
        self.assertRegex(self.defaults['alpine_diskless_seed_iso_sha512'], r'\A[0-9a-f]{128}\Z')
        for path in (ROOT / 'ansible/inventory-policy').rglob('*.yml'):
            self.assertNotRegex(path.read_text(), r'(?m)^alpine_diskless_seed_(release|iso_sha512)\b', path)

    def test_no_code_downloads_a_checksum_of_the_iso(self):
        for path in (*ROLE.rglob('*.yml'), SCRIPT):
            self.assertNotRegex(path.read_text(), r'iso[^\n]*\.sha(256|512)\b|checksum_url', path)

    def test_the_role_checks_the_digest_before_it_extracts(self):
        names = [task['name'] for task in self.tasks]
        check = names.index('Refuse an Alpine standard ISO without the pinned digest')
        self.assertEqual(names[check - 1], 'Read the digest of the Alpine standard ISO')
        self.assertEqual(names[check + 1], 'Extract the Alpine diskless seed bundle from the bootstrap-host ISO')

    def run_role_check(self, digest):
        start = [task['name'] for task in self.tasks].index('Read the digest of the Alpine standard ISO')
        playbook = self.directory / 'check.yml'
        playbook.write_text(yaml.safe_dump([{
            'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
            'vars': {'alpine_diskless_seed_iso_path': str(self.iso), 'alpine_diskless_seed_iso_sha512': digest,
                     'alpine_diskless_seed_iso_url': 'https://mirror.example/alpine.iso'},
            'tasks': self.tasks[start:start + 2]}]))
        return subprocess.run(['ansible-playbook', '-i', 'localhost,', str(playbook)], capture_output=True, text=True,
                              env={**os.environ, 'ANSIBLE_LOCAL_TEMP': str(self.directory / 'local'),
                                   'ANSIBLE_REMOTE_TEMP': str(self.directory / 'remote')})

    def test_the_role_refuses_another_digest(self):
        refused = self.run_role_check(self.defaults['alpine_diskless_seed_iso_sha512'])
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(hashlib.sha512(FALSE_ISO).hexdigest(), re.sub(r'\s+', '', refused.stdout))
        accepted = self.run_role_check(hashlib.sha512(FALSE_ISO).hexdigest())
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

    def test_the_seed_script_refuses_another_digest(self):
        tools = self.directory / 'bin'
        tools.mkdir()
        marker = self.directory / 'extracted'
        (tools / 'xorriso').write_text('#!/bin/sh\ntouch "%s"\n' % marker)
        # curl gives the false ISO, as a dishonest mirror does.
        (tools / 'curl').write_text('#!/bin/sh\nfor last; do :; done\ncp "%s" "$last"\n' % self.iso)
        for tool in tools.iterdir():
            tool.chmod(0o755)
        for source in (['--iso-file', str(self.iso)], ['--iso-url', 'https://mirror.example/alpine.iso'], []):
            result = subprocess.run(['bash', str(SCRIPT), '--output-dir', str(self.directory / 'out'), *source],
                                    capture_output=True, text=True,
                                    env={**os.environ, 'PATH': '%s:%s' % (tools, os.environ['PATH']),
                                         'ALPINE_MIRROR': 'https://mirror.example/alpine'})
            self.assertEqual(result.returncode, 1, source)
            self.assertIn('does not have the SHA-512', result.stderr)
            self.assertFalse(marker.exists(), source)
            self.assertEqual(list((self.directory / 'out').iterdir()), [])


if __name__ == '__main__':
    unittest.main()
