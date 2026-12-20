"""The state copy of the infrastructure finalizer of a new runner or gateway (vm-infrastructure-finalize)."""
import fcntl
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from test_infrastructure_guest import load, ROOT


class StateCopyTests(unittest.TestCase):
    def test_copy_preserves_private_bytes_and_refuses_links(self):
        module = load('replacement_copy', ROOT / 'ansible/roles/vm-template-builder/files/vm-infrastructure-finalize')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory); source = base / 'source'; source.mkdir()
            (source / 'journal').write_text('new private state'); (source / 'journal').chmod(0o600)
            destination = base / 'replacement'
            with patch.object(module.os, 'chown'):
                module.copy_state(source, destination)
                self.assertEqual((destination / 'journal').read_text(), 'new private state')
                self.assertEqual((destination / 'journal').stat().st_mode & 0o777, 0o600)
                (source / 'escape').symlink_to('/etc')
                with self.assertRaisesRegex(RuntimeError, 'symlink'): module.copy_state(source, destination)
        self.assertNotIn('etc/klokast/controller-ha.json', module.PRESERVE)
        self.assertIn('etc/klokast/secret-authority/tailscale-policy.env', module.PRESERVE)
        self.assertNotIn('etc/klokast', module.PRESERVE)
        self.assertNotIn('home/agent', module.PRESERVE)


class InventoryLinkTests(unittest.TestCase):
    def test_only_exact_generated_public_link_is_preserved_without_following(self):
        module = load('replacement_links', ROOT / 'ansible/roles/vm-template-builder/files/vm-infrastructure-finalize')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory); source = base / 'old'; destination = base / 'new'
            public = '/home/smith/src/klokast/klokast-box/ansible/inventory-policy/group_vars'
            relative = 'var/lib/klokast/updates/discovery/builds/' + 'a' * 24 + '/inventory/group_vars'
            source.symlink_to(public)
            with patch.object(module.os, 'chown'):
                module.copy_state(source, destination, relative)
                module.copy_state(source, destination, relative)
            self.assertTrue(destination.is_symlink())
            self.assertEqual(__import__('os').readlink(destination), public)
            with self.assertRaisesRegex(RuntimeError, 'symlink'): module.copy_state(source, base / 'wrong', 'home/smith/group_vars')
            source.unlink(); source.symlink_to('/etc/shadow')
            with self.assertRaisesRegex(RuntimeError, 'symlink'): module.copy_state(source, base / 'wrong', relative)


if __name__ == '__main__': unittest.main()
