"""The guardian probe checks a new controller root against the frozen inputs."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import vm_control_probe as probe


def sha(text):
    return hashlib.sha512(text.encode()).hexdigest()


def config():
    files = {'/etc/conf.d/ntpd': {'content': 'ntp\n', 'mode': '0644', 'owner': 'root', 'group': 'root'},
             '/home/smith/.gitconfig': {'content': 'git\n', 'mode': '0644', 'owner': 'smith', 'group': 'smith'}}
    return {'box': 'boxa', 'download_country': 'CN', 'infrastructure_creation': {'ops_files': files},
            'controller_source': {'public_commit': 'a' * 40, 'instance_commit': 'b' * 40,
                                  'instance_origin': 'git@github.com:owner/klokast-instance.git',
                                  'collection': {'version': '14.1.0', 'artifact': {
                                      'filename': 'community-general-14.1.0.tar.gz', 'sha256': 'c' * 64}}}}


def report():
    return {'checks': {'public': None, 'tree': None, 'network': None},
            'public': {'head': 'a' * 40, 'origin': probe.finalizer.PUBLIC_ORIGIN, 'clean': True},
            'instance': {'head': 'b' * 40, 'origin': 'git@github.com:owner/klokast-instance.git', 'clean': True},
            'tree': {'count': 128, 'differs': [], 'differ_count': 0},
            'rendered': {'/etc/conf.d/ntpd': {'sha512': sha('ntp\n'), 'mode': '0644', 'uid': 0, 'gid': 0},
                         '/home/smith/.gitconfig': {'sha512': sha('git\n'), 'mode': '0644', 'uid': 1002, 'gid': 1002}},
            'collection': '/usr/local/share/klokast/ansible/14.1.0', 'alpine_country': 'CN'}


class Comparison(unittest.TestCase):
    def test_a_root_that_matches_the_frozen_inputs_passes(self):
        probe.verify_controller(report(), config(), {'smith': [1002, 1002], 'minion': [1003, 1003]})

    def test_each_difference_names_its_cause(self):
        cases = (
            (lambda r: r['checks'].update(network='RuntimeError: ops_network_guest.py verify failed with exit status 1: link down'),
             'controller checks failed: network: RuntimeError: .*link down'),
            (lambda r: r['public'].update(head='c' * 40), 'the public checkout .* differs from the frozen'),
            (lambda r: r['instance'].update(clean=False), 'the instance checkout .* differs from the frozen'),
            (lambda r: r['tree'].update(differs=['/usr/local/sbin/platform-source'], differ_count=1),
             '1 installed controller files differ from the frozen public tree: /usr/local/sbin/platform-source'),
            (lambda r: r['tree'].update(count=0), 'installed controller files differ'),
            (lambda r: r['rendered']['/etc/conf.d/ntpd'].update(sha512=sha('other\n')), 'controller file /etc/conf.d/ntpd differs'),
            (lambda r: r['rendered']['/home/smith/.gitconfig'].update(uid=0), 'controller file /home/smith/.gitconfig differs'),
            (lambda r: r['rendered'].update({'/etc/conf.d/ntpd': None}), 'controller file /etc/conf.d/ntpd differs'),
            (lambda r: r.update(collection=None), "current controller collection None is not the frozen 14.1.0"),
            (lambda r: r['checks'].update(known_hosts='RuntimeError: platform-known-hosts --check failed: k002-dom0 has no RSA key'),
             'known_hosts: .*k002-dom0 has no RSA key'),
            (lambda r: r.update(alpine_country='FR'), "measured for country 'FR', but the Instance declares 'CN'"))
        for change, message in cases:
            value = report()
            change(value)
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                probe.verify_controller(value, config(), {'smith': [1002, 1002], 'minion': [1003, 1003]})

    def test_a_running_controller_follows_the_approved_commits_and_a_new_root_does_not(self):
        accounts = {'smith': [1002, 1002], 'minion': [1003, 1003]}
        with tempfile.TemporaryDirectory() as directory:
            def git(*arguments):
                return subprocess.run(['git', '-C', directory, '-c', 'user.name=t', '-c', 'user.email=t@example.test', *arguments],
                                      check=True, capture_output=True, text=True).stdout.strip()
            def commit(name):
                git('commit', '-q', '--allow-empty', '-m', name)
                return git('rev-parse', 'HEAD')
            git('init', '-q', '-b', 'main')
            older, frozen_commit, between, guardian = [commit(n) for n in ('older', 'frozen', 'between', 'guardian')]
            git('checkout', '-q', '--detach', frozen_commit)
            foreign = commit('not on main')
            frozen = config()
            frozen['controller_source']['public_commit'] = frozen_commit
            sources = {'public_commit': guardian, 'instance_commit': 'd' * 40}
            def verify(public, instance, sources=sources):
                value = report()
                value['public']['head'], value['instance']['head'] = public, instance
                original = probe.contains
                from unittest.mock import patch
                with patch.object(probe, 'contains', lambda newer, older: original(newer, older, directory)):
                    probe.verify_controller(value, frozen, accounts, sources)
            # The kk sync moved the Instance; a run of the controller moved the public checkout.
            for public in (frozen_commit, between, guardian):
                verify(public, 'd' * 40)
            # The frozen Instance is no longer the published one: a lost sync is a fault, not a pass.
            with self.assertRaisesRegex(RuntimeError, 'the instance checkout .*b{40}.* differs from the approved .*d{40}'):
                verify(guardian, 'b' * 40)
            for public in (older, foreign):
                with self.subTest(public=public), self.assertRaisesRegex(RuntimeError, 'public checkout .* differs from the approved'):
                    verify(public, 'd' * 40)
            with self.assertRaisesRegex(RuntimeError, 'cannot compare the public commits .*: fatal: Not a valid commit name e{40}'):
                verify('e' * 40, 'd' * 40)
            # The report comes from the controller that is checked: only a commit ID enters the Git command.
            for text in ('--help', 'main', None, guardian + '\n'):
                with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, 'reports an invalid commit'):
                    verify(text, 'd' * 40)
            # A new root must have the frozen commits, also when they are no longer the approved ones.
            with self.assertRaisesRegex(RuntimeError, 'the public checkout .* differs from the frozen'):
                verify(between, 'b' * 40, None)
            with self.assertRaisesRegex(RuntimeError, 'the instance checkout .* differs from the frozen'):
                verify(frozen_commit, 'd' * 40, None)

    def test_an_operation_frozen_before_the_rendered_files_checks_the_rest(self):
        value, frozen = report(), config()
        del frozen['infrastructure_creation']['ops_files'], frozen['download_country'], frozen['controller_source']['collection']
        value['rendered'] = {}
        value['alpine_country'] = value['collection'] = None
        probe.verify_controller(value, frozen, {'smith': [1002, 1002], 'minion': [1003, 1003]})

    def test_verify_checks_the_controller_only_for_an_operation_with_a_source(self):
        accounts = {'smith': [1002, 1002], 'minion': [1003, 1003]}
        before = {'identity': {'hostname': 'boxa-ops'}, 'accounts': accounts}
        frozen = dict(config(), guardian='boxb', image_evidence={'kernel_release': 'k', 'packages_sha512': 'p'})
        state = {'box': 'boxa', 'role': 'ops', 'data_uuid': 'u', 'new_uuid': 'x', 'requested_configuration': frozen}
        after = {'identity': {'hostname': 'boxa-ops'}, 'accounts': accounts, 'retained_uuid': 'u', 'xen_uuid': 'x',
                 'persistent_storage': {'kind': 'klokast.infrastructure-storage.v1', 'box': 'boxa', 'role': 'ops',
                                        'filesystem_uuid': 'u', 'accounts': accounts},
                 'guard': {'guardians': {'boxa': 'boxb'}}, 'kernel': 'k', 'packages_sha512': 'p',
                 'kernel_modules': True, 'online': True, 'firewall': True, 'service': True, 'controller': report(),
                 'disposable_root': True}
        self.assertTrue(probe.verify(before, after, state)['service'])
        # OPS-1: a replacement controller root must be the tmpfs overlay.
        with self.assertRaisesRegex(RuntimeError, 'replacement controller root is not disposable'):
            probe.verify(before, dict(after, disposable_root=False), state)
        after['controller']['checks']['tree'] = 'RuntimeError: tree-files.json is absent'
        with self.assertRaisesRegex(RuntimeError, 'controller checks failed: tree: RuntimeError: tree-files.json is absent'):
            probe.verify(before, after, state)
        del frozen['controller_source'], after['controller']
        self.assertTrue(probe.verify(before, after, state)['service'])

class DisposableRoot(unittest.TestCase):
    def test_only_the_controller_domain_boots_under_a_tmpfs_overlay(self):
        import vm_lifecycle_roles as roles
        self.assertIn('overlaytmpfs=yes', roles.kernel_arguments('ops').split())
        self.assertIn('modules=ext4,overlay', roles.kernel_arguments('ops').split())
        for role in ('air', 'router', 'vpn-egress'):
            self.assertNotIn('overlaytmpfs=yes', roles.kernel_arguments(role))
        engine = (ROOT / 'ansible/roles/vm-service-update/files/vm_service_engine.py').read_text()
        self.assertIn('extra=roles.kernel_arguments(role))', engine)
        self.assertNotIn('overlaytmpfs', engine)


def probe_functions(controller):
    """The function definitions of the remote probe, with the injected controller paths."""
    start = probe.PROBE.index('def native(')
    end = probe.PROBE.index('\ntail=json.loads(')
    scope = {'CONTROLLER': controller}
    exec(probe.PROBE[:probe.PROBE.index('role=os.uname()')] + probe.PROBE[start:end], scope)
    return scope


class TreeComparison(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.public = self.root / 'public'
        (self.public / 'lib').mkdir(parents=True)
        (self.public / 'bin').mkdir()
        (self.public / 'bin/tool').write_text('#!/bin/sh\n')
        (self.public / 'lib/one.py').write_text('one\n')
        self.installed = self.root / 'installed'
        (self.installed / 'lib').mkdir(parents=True)
        (self.installed / 'tool').write_text('#!/bin/sh\n'); os.chmod(self.installed / 'tool', 0o755)
        (self.installed / 'lib/one.py').write_text('one\n'); os.chmod(self.installed / 'lib/one.py', 0o644)
        (self.public / 'tree.json').write_text(json.dumps({
            'files': [{'source': 'bin/tool', 'destination': str(self.installed / 'tool'), 'mode': '0755'}],
            'modules': [{'source': 'lib', 'destination': str(self.installed / 'lib')}], 'boot_services': []}))
        self.scope = probe_functions({'tree': 'tree.json'})
        described = self.scope['described']
        # The test user owns the files; the probe runs as root on root-owned files.
        self.scope['described'] = lambda path: described(path) and dict(described(path), uid=0, gid=0)

    def tearDown(self):
        self.directory.cleanup()

    def differences(self):
        return self.scope['tree_differences'](str(self.public))

    def test_an_installed_tree_equal_to_its_sources_has_no_difference(self):
        self.assertEqual(self.differences(), {'count': 2, 'differs': [], 'differ_count': 0})

    def test_a_changed_file_a_wrong_mode_and_a_module_that_has_no_source_differ(self):
        (self.installed / 'tool').write_text('#!/bin/sh\nexit 1\n')
        os.chmod(self.installed / 'lib/one.py', 0o755)
        (self.installed / 'lib/stale.py').write_text('stale\n')
        self.assertEqual(self.differences()['differs'], [str(self.installed / 'tool'), str(self.installed / 'lib/one.py'),
                                                          str(self.installed / 'lib/stale.py')])

    def test_a_source_that_is_a_symbolic_link_differs(self):
        (self.public / 'bin/tool').unlink()
        (self.public / 'bin/tool').symlink_to(self.installed / 'tool')
        self.assertEqual(self.differences()['differs'], [str(self.installed / 'tool')])

    def test_a_failed_command_keeps_its_native_error_text(self):
        with self.assertRaisesRegex(RuntimeError, 'sh -c echo broken >&2; exit 3 failed with exit status 3: broken'):
            self.scope['native'](['sh', '-c', 'echo broken >&2; exit 3'])



class Configure(unittest.TestCase):
    def test_a_controller_root_gets_no_play_after_boot(self):
        from unittest.mock import patch
        import vm_control_updates, vm_service_runtime
        with patch.object(vm_service_runtime, 'authority') as authority, \
                patch.object(vm_control_updates, 'playbook') as playbook:
            vm_control_updates.configure('boxa', 'ops', Path('/nonexistent'), {'service_configuration': {}})
        authority.assert_called_once_with('boxa', 'ops')
        playbook.assert_not_called()


if __name__ == '__main__':
    unittest.main()
