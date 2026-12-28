"""The router part of the common image build writes only safe files."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]


def module(name):
    loader = importlib.machinery.SourceFileLoader(name.replace('-', '_'),
        str(REPO / 'ansible/roles/router-alpine-rootfs/files' / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    result = importlib.util.module_from_spec(spec)
    loader.exec_module(result)
    return result


class RecipeFiles(unittest.TestCase):
    def setUp(self):
        self.guest = module('router-template-guest')
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_recipe_directories_are_safe_with_initramfs_umask(self):
        previous = os.umask(0)
        try:
            self.guest.put(self.root, 'new/parent/config', 'test\n')
        finally:
            os.umask(previous)
        self.assertEqual((self.root / 'new').stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.root / 'new/parent').stat().st_mode & 0o777, 0o755)
        (self.root / 'new/parent').chmod(0o777)
        with self.assertRaisesRegex(RuntimeError, 'parent is unsafe'):
            self.guest.put(self.root, 'new/parent/config', 'changed\n')

    def test_recipe_cannot_write_through_parent_symlink(self):
        (self.root / 'escape').symlink_to('/tmp')
        with self.assertRaisesRegex(RuntimeError, 'parent is unsafe'):
            self.guest.put(self.root, 'escape/router-template-unsafe', 'test')

    def test_a_changed_tailscale_binary_or_service_is_refused(self):
        paths = {'tailscale': 'usr/local/bin/tailscale', 'tailscaled': 'usr/local/sbin/tailscaled',
                 'openrc': 'etc/init.d/tailscale'}
        for name, path in paths.items():
            self.guest.put(self.root, path, name, 0o755)
        manifest = {'tailscale': {name + '_sha512': self.guest.checksum(self.root / path) for name, path in paths.items()}}
        self.guest.verify_tailscale(self.root, manifest)
        for name, path in paths.items():
            self.guest.put(self.root, path, 'changed', 0o755)
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, 'changed'):
                self.guest.verify_tailscale(self.root, manifest)
            self.guest.put(self.root, path, name, 0o755)


if __name__ == '__main__':
    unittest.main()
