"""Router configuration accepts only the fixed file set, and its writer follows no links."""
import copy
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import router_personalize as p


class Validation(unittest.TestCase):
    def setUp(self):
        files = {name: '# synthetic\n' for name in p.FILES}
        files.update({'etc/hostname': 'boxa-router\n',
                      'etc/dnsmasq.conf': 'dhcp-leasefile=/var/lib/misc/dnsmasq.leases\n'})
        self.request = {'kind': 'klokast.router-personalization.v1', 'box': 'boxa', 'role': 'router',
                        'inputs_sha512': 'a' * 128, 'files': files,
                        'packages': {name: '1-r0' for name in ('linux-virt', 'dhcpcd', 'dnsmasq', 'nftables')}}

    def refused(self, mutate):
        request = copy.deepcopy(self.request)
        mutate(request)
        with self.assertRaises(ValueError):
            p.validate(request)

    def test_wrong_role_box_unknown_file_and_unsupported_state_refuse(self):
        p.validate(self.request)
        for mutate in (
                lambda v: v.update(role='dmz'), lambda v: v.update(box='boxb'),
                lambda v: v['files'].update({'root/.ssh/authorized_keys': 'key\n'}),
                lambda v: v['files'].update({'etc/klokast/overlay-ipv6.nft': 'accept\n'}),
                lambda v: v['files'].update({'etc/klokast/app-resources/router-forward.nft': '# legacy\n'}),
                lambda v: v.update(overlay_ipv6={}),
                lambda v: v['files'].update({'etc/sysctl.d/91-klokast-ops-ipv6.conf': 'x=1\n'}),
                lambda v: v['files'].update({'etc/dnsmasq.conf': 'dhcp-leasefile=/other\n'}),
                lambda v: v['files'].pop('etc/nftables.nft'),
                lambda v: v['packages'].update(tailscale='1-r0'),
                lambda v: v['packages'].pop('dhcpcd')):
            self.refused(mutate)

    def test_only_keyed_compiler_includes_are_accepted(self):
        self.request['files']['etc/klokast/app-resources/router-forward.d/probe_app.nft'] = '# rule\n'
        p.validate(self.request)
        for path in ('etc/klokast/app-resources/router-forward.d/../escape.nft',
                     'etc/klokast/app-resources/router-forward.d/nested/rule.nft',
                     'etc/dnsmasq.d/injected.conf', 'etc/init.d/injected',
                     '/etc/klokast/app-resources/router-forward.d/absolute.nft'):
            with self.subTest(path=path):
                self.refused(lambda v: v['files'].update({path: '# unsafe selector\n'}))


class Writer(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_a_file_replaces_the_old_one_with_its_mode(self):
        p.put(self.root, 'etc/hostname', 'old\n', 0o644)
        p.put(self.root, 'etc/hostname', 'new\n', 0o600)
        self.assertEqual((self.root / 'etc/hostname').read_text(), 'new\n')
        self.assertEqual((self.root / 'etc/hostname').stat().st_mode & 0o777, 0o600)
        self.assertEqual([v.name for v in (self.root / 'etc').iterdir()], ['hostname'])

    def test_linked_or_writable_parents_are_refused(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (self.root / 'etc').mkdir()
        (self.root / 'etc/klokast').symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'parent is unsafe'):
            p.put(self.root, 'etc/klokast/rule.nft', '# rule\n', 0o644)
        self.assertEqual(list(outside.iterdir()), [])
        outside.chmod(0o770)
        with self.assertRaisesRegex(ValueError, 'parent is unsafe'):
            p.directory(self.root, 'outside')
        with self.assertRaisesRegex(ValueError, 'escapes the new root'):
            p.directory(self.root, 'etc/../../outside')

    def test_linked_files_are_not_overwritten(self):
        p.put(self.root, 'etc/hostname', 'old\n', 0o644)
        os.link(self.root / 'etc/hostname', self.root / 'hostname-copy')
        (self.root / 'etc/hosts').symlink_to(self.root / 'hostname-copy')
        for name in ('etc/hostname', 'etc/hosts'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'file is unsafe'):
                p.put(self.root, name, 'new\n', 0o644)
        self.assertEqual((self.root / 'hostname-copy').read_text(), 'old\n')


class Accounts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tables = {'passwd': 'root:x:0:0:root:/root:/bin/ash\n', 'group': 'root:x:0:\nwheel:x:10:root\n',
                       'shadow': 'root:!:0:0:99999:7:::\n'}

    def files(self, **changed):
        for name, text in {**self.tables, **changed}.items():
            p.put(self.root, 'etc/' + name, text, 0o644)
        return p.account_files(self.root)

    def test_the_management_account_is_locked_and_in_wheel(self):
        result = self.files()
        self.assertIn('neo:!:0:', result['etc/shadow'][0])
        self.assertEqual(result['etc/shadow'][1], 0o600)
        self.assertIn('wheel:x:10:root,neo\n', result['etc/group'][0])

    def test_an_open_root_or_an_existing_account_is_refused(self):
        for changed in ({'shadow': 'root::0:0:99999:7:::\n'},
                        {'passwd': self.tables['passwd'] + 'neo:x:1000:1000::/home/neo:/bin/ash\n'},
                        {'passwd': self.tables['passwd'] + 'other:x:1000:100::/home/other:/bin/ash\n'}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.files(**changed)

    def test_the_package_database_must_be_complete_and_unique(self):
        p.put(self.root, 'lib/apk/db/installed', 'P:dhcpcd\nV:1-r0\n\nP:nftables\nV:2-r0\n', 0o644)
        self.assertEqual(p.packages(self.root), {'dhcpcd': '1-r0', 'nftables': '2-r0'})
        for text in ('P:dhcpcd\n', 'P:dhcpcd\nV:1-r0\n\nP:dhcpcd\nV:1-r0\n'):
            p.put(self.root, 'lib/apk/db/installed', text, 0o644)
            with self.subTest(text=text), self.assertRaises(ValueError):
                p.packages(self.root)


if __name__ == '__main__':
    unittest.main()
