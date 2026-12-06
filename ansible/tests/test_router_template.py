"""Router template isolation, package pinning, and failed-qualification gates."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
from router_release_fixtures import inputs


def module(name):
    loader = importlib.machinery.SourceFileLoader(name.replace('-', '_'),
        str(REPO / 'ansible/roles/router-alpine-rootfs/files' / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    result = importlib.util.module_from_spec(spec)
    loader.exec_module(result)
    return result


class GenericTests(unittest.TestCase):
    def setUp(self):
        self.guest = module('router-template-guest')
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.manifest = inputs()
        self.put('etc/shadow', 'root::0:0:99999:7:::\n')
        self.put('usr/sbin/sshd', 'synthetic sshd')
        self.put('lib/apk/db/installed', '\n\n'.join('P:' + p['name'] + '\nV:' + p['version']
                                                  for p in self.manifest['packages']))
        for services in self.guest.RUNLEVELS.values():
            for service in services:
                self.put('etc/init.d/' + service, '#!/sbin/openrc-run\n')
        (self.root / 'etc/runlevels/default').mkdir(parents=True)
        (self.root / 'etc/runlevels/default/sshd').symlink_to('/etc/init.d/sshd')
        self.guest.baseline(self.root, self.manifest)
        self.put('usr/local/bin/tailscale', '\x7fELFtailscale')
        self.put('usr/local/sbin/tailscaled', '\x7fELFtailscaled')
        self.put('etc/init.d/tailscale', (REPO / 'ansible/roles/router-alpine-rootfs/files/tailscale-openrc').read_text())

    def put(self, path, data):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data)

    def test_generic_recipe_is_inactive_and_exactly_pinned(self):
        self.assertEqual(self.guest.verify_generic(self.root, self.manifest),
                         {'identity_absent': True, 'exact_packages': True, 'upstream_tailscale': True})
        self.assertEqual(list((self.root / 'etc/runlevels/default').iterdir()), [])
        self.assertTrue((self.root / 'etc/shadow').read_text().startswith('root:!:'))
        self.assertEqual((self.root / 'etc/apk/world').read_text().splitlines(),
                         [name + '=1-r0' for name in self.manifest['world']])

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

    def test_every_retained_identity_is_forbidden_in_generic_disk(self):
        for name in (*self.guest.ABSENT, 'var/lib/tailscale/tailscaled.state',
                     'var/lib/tailscale/ssh/ssh_host_ed25519_key', 'var/lib/dhcpcd/duid',
                     'var/lib/dhcpcd/secret', 'var/lib/dhcpcd/eth0.lease',
                     'etc/ssh/ssh_host_ed25519_key'):
            with self.subTest(path=name):
                self.put(name, 'synthetic identity')
                with self.assertRaises(RuntimeError):
                    self.guest.verify_generic(self.root, self.manifest)
                (self.root / name).unlink()
                # A service state directory must be empty, including empty subdirs.
                for parent in (self.root / name).parents:
                    if parent == self.root:
                        break
                    if parent.is_dir() and not any(parent.iterdir()):
                        parent.rmdir()
                    else:
                        break

    def test_topology_and_new_boot_services_fail_absence_gate(self):
        self.put('etc/network/interfaces', 'auto eth0\niface eth0 inet dhcp\n')
        with self.assertRaisesRegex(RuntimeError, 'box-specific'):
            self.guest.verify_generic(self.root, self.manifest)
        self.put('etc/network/interfaces', 'auto lo\niface lo inet loopback\n')
        (self.root / 'etc/runlevels/default/dnsmasq').symlink_to('/etc/init.d/dnsmasq')
        with self.assertRaisesRegex(RuntimeError, 'unexpected boot service'):
            self.guest.verify_generic(self.root, self.manifest)

    def test_missing_first_contact_server_fails_qualification(self):
        (self.root / 'usr/sbin/sshd').unlink()
        with self.assertRaisesRegex(RuntimeError, 'first-contact sshd'):
            self.guest.verify_generic(self.root, self.manifest)

    def test_missing_extra_changed_and_duplicate_installed_packages_fail(self):
        original = (self.root / 'lib/apk/db/installed').read_text()
        for database in (original.replace('V:1-r0', 'V:2-r0', 1),
                         original + '\n\nP:unexpected\nV:1-r0', '',
                         original + '\n\nP:alpine-base\nV:1-r0'):
            with self.subTest(database=database[-40:]):
                self.put('lib/apk/db/installed', database)
                with self.assertRaises(RuntimeError):
                    self.guest.verify_generic(self.root, self.manifest)

    def test_recipe_cannot_write_through_parent_symlink(self):
        (self.root / 'escape').symlink_to('/tmp')
        with self.assertRaisesRegex(RuntimeError, 'parent is unsafe'):
            self.guest.put(self.root, 'escape/router-template-unsafe', 'test')


if __name__ == '__main__':
    unittest.main()
