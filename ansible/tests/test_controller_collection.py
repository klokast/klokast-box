"""The guardian sends the frozen collection archive; the finalizer installs it offline."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
sys.path.insert(0, str(ROOT / 'ansible/roles/vm-template-builder/files'))
import vm_control_personalize as guest
import vm_control_toolchains


def release(content, version='14.1.0'):
    return {'collection': {'version': version, 'artifact': {'filename': 'community-general-' + version + '.tar.gz',
                                                            'sha256': hashlib.sha256(content).hexdigest()}}}


class Download(unittest.TestCase):
    def curl(self, content, returncode=0, stderr=''):
        def run(argv, **_kwargs):
            if not returncode:
                Path(argv[argv.index('--output') + 1]).write_bytes(content)
            return subprocess.CompletedProcess(argv, returncode, '', stderr)
        return patch.object(vm_control_toolchains.subprocess, 'run', side_effect=run)

    def test_the_archive_with_the_published_digest_is_kept(self):
        with tempfile.TemporaryDirectory() as directory, self.curl(b'archive') as run:
            path = vm_control_toolchains.download(release(b'archive'), directory)
            self.assertEqual(path.read_bytes(), b'archive')
        argv = run.call_args.args[0]
        self.assertEqual(argv[-1], vm_control_toolchains.ARTIFACTS + 'community-general-14.1.0.tar.gz')
        self.assertEqual(argv[argv.index('--proto') + 1], '=https')

    def test_another_digest_or_a_failed_transfer_starts_no_replacement(self):
        with tempfile.TemporaryDirectory() as directory, self.curl(b'changed'), \
                self.assertRaisesRegex(RuntimeError, 'has SHA-256 [0-9a-f]{64}, not the published .*no replacement was started'):
            vm_control_toolchains.download(release(b'archive'), directory)
        with tempfile.TemporaryDirectory() as directory, \
                self.curl(b'', 22, 'curl: (22) The requested URL returned error: 404'), \
                self.assertRaisesRegex(RuntimeError, 'returned error: 404.*no replacement was started'):
            vm_control_toolchains.download(release(b'archive'), directory)


@unittest.skipUnless(shutil.which('ansible-galaxy'), 'ansible-galaxy is required')
class Install(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        # A small collection with the name of the real one, built by ansible-galaxy.
        source = self.root / 'source'
        subprocess.run(['ansible-galaxy', 'collection', 'init', 'community.general', '--init-path', str(source)],
                       check=True, capture_output=True, env=dict(os.environ, HOME=str(self.root)))
        galaxy = source / 'community/general/galaxy.yml'
        galaxy.write_text(galaxy.read_text().replace('version: 1.0.0', 'version: 14.1.0'))
        subprocess.run(['ansible-galaxy', 'collection', 'build', str(source / 'community/general'),
                        '--output-path', str(self.root)], check=True, capture_output=True, env=dict(os.environ, HOME=str(self.root)))
        self.archive = self.root / 'community-general-14.1.0.tar.gz'
        patcher = patch.object(guest.os, 'chown'); patcher.start(); self.addCleanup(patcher.stop)
        tool = guest.ansible_tool
        # The test collection has no doas become plugin; the real one documents it.
        self.doc = patch.object(guest, 'ansible_tool', side_effect=lambda argv, path: (
            '{"allow_pipelining": {}}' if argv[0] == '/usr/bin/ansible-doc' else tool(argv, path)))

    def install(self, collection):
        collections, cache = self.root / 'share/ansible', self.root / 'cache'
        with self.doc:
            guest.install_collection(self.archive, collection, collections=collections, cache=cache)
        return collections, cache

    @unittest.skipUnless(Path('/usr/bin/ansible-galaxy').exists(), 'the finalizer runs /usr/bin/ansible-galaxy')
    def test_the_frozen_archive_is_installed_verified_and_selected(self):
        collections, cache = self.install(release(self.archive.read_bytes())['collection'])
        self.assertEqual(os.readlink(collections / 'current'), str(collections / '14.1.0'))
        self.assertTrue((collections / '14.1.0/ansible_collections/community/general/MANIFEST.json').is_file())
        self.assertEqual((cache / 'community-general-14.1.0.tar.gz').read_bytes(), self.archive.read_bytes())
        self.assertEqual(oct((cache / 'community-general-14.1.0.tar.gz').stat().st_mode & 0o777), '0o644')

    def test_an_archive_with_another_digest_is_refused_before_installation(self):
        with self.assertRaisesRegex(RuntimeError, 'not the frozen'):
            self.install(release(b'other')['collection'])
        self.assertFalse((self.root / 'share').exists())


if __name__ == '__main__':
    unittest.main()
