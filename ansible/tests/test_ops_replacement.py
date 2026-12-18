"""Exercise the dom0 controller record code against isolated LVM/Xen fixtures."""
import fcntl
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from test_infrastructure_guest import load, ROOT


class ControllerRecordTests(unittest.TestCase):
    """The dom0 record of a controller before its first common VM update."""

    def setUp(self):
        self.m = load('controller_record_fixture', ROOT / 'ansible/roles/infrastructure-guest/files/ops-controller-replacement')
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.m.BASE = self.root / 'ops'; self.m.BASE.mkdir()
        self.m.XEN = self.root / 'xen'; (self.m.XEN / 'auto').mkdir(parents=True)
        self.m.IMAGES = self.root / 'images'; self.m.IMAGES.mkdir()
        self.old_work = self.m.BASE / 'first'; self.old_work.mkdir()
        (self.old_work / 'ops.cfg').write_text('name = "ops"\n')
        self.old = dict(kind='klokast.infrastructure-assignment.v1', box='boxa', role='ops', stage='ready',
                        root_lv='/dev/vg0/lv_ops', root_partition='', lv_uuid='old-lv', uuid='old-uuid', work=str(self.old_work))
        self.old['artifacts'] = {}
        for name in ('kernel', 'initramfs'):
            path = self.old_work / name; path.write_bytes(b'first-' + name.encode())
            self.old['artifacts'][name] = {'bytes': path.stat().st_size, 'sha512': self.m.checksum(path)}
        self.old['boot_config'] = (self.old_work / 'ops.cfg').read_text()
        self.m.write(self.m.BASE / 'assignment.json', self.old)
        self.live = self.guest(self.old)
        self.lvs = {self.old['root_lv']: {'lv_uuid': 'old-lv', 'lv_tags': ''}}
        self.events = []
        for name, fn in (
            ('safe_file', lambda *_: None), ('safe_directory', lambda *_: None),
            ('domain', lambda name: self.live if name == 'ops' else None),
            ('require_identity', lambda record, identity: self.assertEqual(record['config']['c_info']['uuid'], identity)),
            ('run', self.run_command), ('install_boot', lambda work: self.events.append('install-boot'))):
            p = patch.object(self.m, name, fn); p.start(); self.addCleanup(p.stop)
        for name, fn in (('lv_info', lambda path: self.lvs.get(str(path))),
                         ('capacity', lambda size: self.events.append('capacity'))):
            p = patch.object(self.m.infra, name, fn); p.start(); self.addCleanup(p.stop)
        p = patch.object(self.m.infra, 'commit', side_effect=lambda: self.run_command(['lbu', 'commit', '-d']))
        self.persist = p.start(); self.addCleanup(p.stop)

    def guest(self, state):
        return {'domid': 8, 'config': {'c_info': {'uuid': state['uuid']}, 'disks': [{'pdev_path': state['root_lv']}]}}

    def run_command(self, argv, **kwargs):
        self.events.append(str(argv[0]))
        if argv[0] == 'lvcreate':
            path = '/dev/vg0/' + argv[argv.index('--name') + 1]
            self.lvs[path] = dict(lv_uuid=path + '-uuid', lv_tags=argv[argv.index('--addtag') + 1])
        return SimpleNamespace(stdout='', returncode=0)

    def test_boot_check_compares_the_recorded_configuration_content(self):
        self.m.require_boot(self.old)
        cfg = self.old_work / 'ops.cfg'
        cfg.write_text(cfg.read_text() + 'memory = 8192\n')
        with self.assertRaisesRegex(RuntimeError, 'boot configuration changed'):
            self.m.require_boot(self.old)
        old_record = {k: v for k, v in self.old.items() if k != 'boot_config'}
        old_record['boot_sha512'] = 'f' * 128
        with self.assertRaisesRegex(RuntimeError, 'no recorded boot configuration'):
            self.m.require_boot(old_record)

    def test_convergence_is_recorded_once_on_a_ready_assignment(self):
        configuration = self.root / 'convergence.json'
        value = {'engine_commit': 'e' * 40, 'instance_commit': 'f' * 40}
        configuration.write_text(json.dumps(value))
        self.assertTrue(self.m.record_convergence('boxa', configuration)['changed'])
        self.assertEqual(self.m.read(self.m.BASE / 'assignment.json')['convergence'], value)
        self.assertFalse(self.m.record_convergence('boxa', configuration)['changed'])
        self.m.write(self.m.BASE / 'assignment.json', dict(self.old, stage='allocated'))
        with self.assertRaisesRegex(RuntimeError, 'not ready'):
            self.m.record_convergence('boxa', configuration)


class ControllerRecordBoundaryTests(unittest.TestCase):
    def test_only_the_guardian_replaces_and_only_as_smith(self):
        import ops_replacement as wrapper
        import platform_source
        import authority_fixture
        local = ['boxa']
        with patch.object(platform_source, 'snapshot', side_effect=lambda: authority_fixture.view(local[0])), \
                patch.object(wrapper.pwd, 'getpwuid', return_value=SimpleNamespace(pw_name='smith')):
            # boxa-ops guards boxb; a controller never replaces its own ops VM.
            self.assertEqual(wrapper.authority('boxb'), 'boxa')
            with self.assertRaisesRegex(RuntimeError, 'belong to its guardian boxb-ops'): wrapper.authority('boxa')
            local[0] = 'boxb'
            with self.assertRaisesRegex(RuntimeError, 'belong to its guardian boxa-ops'): wrapper.authority('boxb')
            with patch.object(wrapper.pwd, 'getpwuid', return_value=SimpleNamespace(pw_name='agent')), \
                    self.assertRaisesRegex(RuntimeError, 'as smith'):
                wrapper.authority('boxa')

    def main(self, module, action):
        with patch.object(module.os, 'geteuid', return_value=0), \
                patch.object(module.socket, 'gethostname', return_value='boxa-dom0'), \
                patch.object(module, 'safe_directory'), \
                patch.object(sys, 'argv', ['controller-record', '--box', 'boxa', '--action', action]):
            module.main()

    def test_a_competing_build_or_record_lock_stops_before_any_change(self):
        module = load('controller_record_lock_fixture', ROOT / 'ansible/roles/infrastructure-guest/files/ops-controller-replacement')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            module.BASE = base / 'ops'; module.BASE.mkdir()
            module.IMAGES = base / 'candidates'
            for path in (base / 'build.lock', module.BASE / 'operation.lock'):
                with self.subTest(lock=path.name), path.open('a+') as lock, \
                        patch.object(module, 'record_convergence') as record:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self.assertRaises(BlockingIOError): self.main(module, 'converged')
                    record.assert_not_called()

    def test_data_setup_requires_the_record_of_a_controller_outside_the_common_lifecycle(self):
        module = load('controller_record_data_fixture', ROOT / 'ansible/roles/infrastructure-guest/files/ops-controller-replacement')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            module.BASE = base / 'klokast-infrastructure/ops'; module.BASE.mkdir(parents=True)
            module.IMAGES = base / 'klokast-vm-templates/candidates'; module.IMAGES.parent.mkdir()
            with self.assertRaisesRegex(RuntimeError, 'no recorded assignment'):
                self.main(module, 'data-attach')
            pointer = base / 'klokast-vm-updates/active/ops.json'
            pointer.parent.mkdir(parents=True); pointer.write_text('{}')
            with self.assertRaisesRegex(RuntimeError, 'common VM lifecycle owns ops'):
                self.main(module, 'data-ready')

    def test_the_common_lifecycle_check_keeps_the_native_error_text(self):
        import ops_replacement as wrapper
        def tree(result):
            def command(argv, **kwargs):
                directory = Path(argv[argv.index('--tree') + 1])
                (directory / 'boxa-dom0').write_text(json.dumps(result))
            return command
        for output, expected in (('common', True), ('record', False)):
            with self.subTest(output=output), patch.object(wrapper, 'command', side_effect=tree({'rc': 0, 'stdout': output})):
                self.assertIs(wrapper.common_lifecycle('boxa'), expected)
        with patch.object(wrapper, 'command', side_effect=tree({'rc': 2, 'stdout': '', 'stderr': 'sh: native cause'})), \
                self.assertRaisesRegex(RuntimeError, 'boxa-dom0: 2; sh: native cause'):
            wrapper.common_lifecycle('boxa')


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
