"""Exercise real disk transaction code against isolated LVM/Xen fixtures."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from test_infrastructure_guest import load, ROOT


class ReplacementRebootInputsTests(unittest.TestCase):
    def test_explicit_reboot_requires_resume_and_is_visible_in_the_plan(self):
        import contextlib
        import io
        import ops_replacement as wrapper
        for action in (['--replace-existing', '--image', 'a' * 24],
                       ['--qualify-replacement', '--image', 'a' * 24],
                       ['--rollback', 'a' * 24]):
            with self.subTest(action=action), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as failure:
                    wrapper.main(['--box', 'boxa', *action, '--verify-reboot', '--dry-run-plan'])
                self.assertEqual(failure.exception.code, 2)
        for explicit in (False, True):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(wrapper.main(['--box', 'boxa', '--resume', 'a' * 24,
                                               '--dry-run-plan', *(['--verify-reboot'] if explicit else [])]), 0)
            plan = json.loads(output.getvalue())
            self.assertEqual(plan['verify_reboot'], explicit)
            self.assertEqual(plan['operation'], 'a' * 24)

    def test_package_restore_through_bootstrap_ssh_is_removed(self):
        import contextlib
        import io
        import ops_replacement as wrapper
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
            wrapper.main(['--box', 'boxa', '--resume', 'a' * 24, '--recover-boot', '--dry-run-plan'])
        self.assertEqual(failure.exception.code, 2)

    def test_incompatible_first_or_second_image_stops_before_test_inputs(self):
        import ops_replacement as wrapper
        import platform_source
        import vm_local_images
        import vm_template_inputs
        from infrastructure_images import qualify_profile
        from platform_updates import digest
        profile = json.loads((ROOT / 'ansible/update-profiles/ops-alpine-v1.json').read_text())
        valid = {'files': {'inputs.json': {'profile': 'ops-alpine-v1',
                                          'profile_sha512': digest(qualify_profile(profile, repo=ROOT))}}}
        wrapper.require_controller_recipe(valid)
        obsolete = copy.deepcopy(valid)
        obsolete['files']['inputs.json']['profile_sha512'] = '0' * 128
        for first, second in ((obsolete, valid), (valid, obsolete)):
            with self.subTest(first=first), tempfile.TemporaryDirectory() as directory:
                discovery = Path(directory)
                with patch.object(platform_source, 'require_local_image'), \
                        patch.object(wrapper, 'Path', side_effect=lambda value: discovery if value == '/var/lib/klokast/updates/discovery' else Path(value)), \
                        patch.object(vm_local_images, 'export_receipt', side_effect=[first, second]), \
                        patch.object(vm_template_inputs, 'freeze_local') as freeze, \
                        patch.object(wrapper.subprocess, 'run') as execute:
                    with self.assertRaisesRegex(RuntimeError, 'different guest recipe'):
                        wrapper.execute_qualification(SimpleNamespace(box='boxa', image='a' * 24, next_image='b' * 24))
                    freeze.assert_not_called()
                    execute.assert_not_called()


class QualificationPersistenceTests(unittest.TestCase):
    def test_only_reviewed_lvm_metadata_can_be_persisted(self):
        m = load('qualification_persistence_fixture', ROOT / 'ansible/roles/infrastructure-guest/files/ops-replacement-qualification')
        for status in ('', 'U etc/lvm/backup/vg0\nA etc/lvm/archive/vg0_01022-2000544092.vg\n'):
            with self.subTest(status=status), patch.object(m, 'run') as run:
                run.side_effect = [SimpleNamespace(stdout=status)] + ([SimpleNamespace(stdout='')] if status else []) + [SimpleNamespace(stdout='')]
                m.persist_lvm_metadata()
                self.assertEqual(any(call.args[0] == ['lbu', 'commit', '-d'] for call in run.call_args_list), bool(status))
        with patch.object(m, 'run', return_value=SimpleNamespace(stdout='U etc/xen/ops.cfg\n')) as run:
            with self.assertRaisesRegex(RuntimeError, 'unrelated dom0 changes'):
                m.persist_lvm_metadata()
            self.assertEqual(run.call_count, 1)


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.m = load('replacement_fixture', ROOT / 'ansible/roles/infrastructure-guest/files/ops-controller-replacement')
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.m.BASE = self.root / 'ops'; self.m.BASE.mkdir()
        self.m.XEN = self.root / 'xen'; (self.m.XEN / 'auto').mkdir(parents=True)
        self.m.IMAGES = self.root / 'images'
        self.old_work = self.m.BASE / 'legacy'; self.old_work.mkdir()
        (self.old_work / 'ops.cfg').write_text('name = "ops"\n')
        self.old = dict(kind='klokast.infrastructure-assignment.v1', box='boxa', role='ops', stage='ready',
                        root_lv='/dev/vg0/lv_ops', root_partition='3', lv_uuid='old-lv', uuid='old-uuid', work=str(self.old_work))
        self.old['artifacts'] = {}
        for name in ('kernel', 'initramfs'):
            path = self.old_work / name; path.write_bytes(b'legacy-' + name.encode())
            self.old['artifacts'][name] = {'bytes': path.stat().st_size, 'sha512': self.m.checksum(path)}
        self.old['boot_config'] = (self.old_work / 'ops.cfg').read_text()
        self.m.write(self.m.BASE / 'assignment.json', self.old)
        self.live = self.guest(self.old)
        self.lvs = {self.old['root_lv']: {'lv_uuid': 'old-lv', 'lv_tags': ''}}
        self.events = []
        self.images = {}
        for op in ('a' * 24, 'b' * 24):
            directory = self.m.IMAGES / op; directory.mkdir(parents=True)
            artifacts = {}
            for name in ('root', 'kernel', 'initramfs'):
                content = (op + name).encode(); (directory / name).write_bytes(content)
                artifacts[name] = dict(bytes=len(content), sha512=hashlib.sha512(content).hexdigest())
            self.images[op] = {'artifacts': artifacts}
        self.config = self.root / 'configuration.json'
        self.config.write_text(json.dumps({'box': 'boxa', 'role': 'ops', 'guardian': 'boxb',
                                          'engine_commit': 'c' * 40, 'instance_commit': 'd' * 40,
                                          'accounts': {'smith': [1002, 1002], 'minion': [1003, 1003]}}))
        self.receipt = self.root / 'receipt.json'; self.receipt.write_text('{}')
        for name, fn in (
            ('safe_file', lambda *_: None), ('safe_directory', lambda *_: None),
            ('qualified', lambda box, op, receipt: self.images[op]),
            ('domain', lambda name: self.live if name == 'ops' else None),
            ('require_identity', lambda record, identity: self.assertEqual(record['config']['c_info']['uuid'], identity)),
            ('run', self.run_command), ('finalize', self.finalize), ('install_boot', lambda work: self.events.append('install-boot'))):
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
        if argv[:2] == ['xl', 'shutdown']: self.live = None
        if argv[:2] == ['xl', 'create']:
            state = self.state()
            self.live = self.guest(state if state['stage'] == 'boot-requested' else state['previous'])
        return SimpleNamespace(stdout='', returncode=0)

    def finalize(self, work, state):
        self.assertIsNone(self.live)
        self.assertEqual(state['previous']['lv_uuid'], self.lvs[state['previous']['root_lv']]['lv_uuid'])
        self.events.append('preserve-private-state')
        (work / 'private-state-proof').write_text('same-controller-identity')

    def state(self): return json.loads((self.m.BASE / 'replacement.json').read_text())
    def replace(self, image='a' * 24): return self.m.replace('boxa', image, self.config, self.receipt)
    def resume(self): return self.m.replace('boxa', operation=self.state()['operation_id'], action='resume')
    def accept(self): return self.m.replace('boxa', operation=self.state()['operation_id'], action='accept')
    def rollback(self): return self.m.replace('boxa', operation=self.state()['operation_id'], action='rollback')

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

    def test_two_successive_generations_retain_old_disks_and_replay_without_restart(self):
        for image in ('a' * 24, 'b' * 24):
            self.assertEqual(self.replace(image)['stage'], 'booted')
            self.assertEqual(self.accept()['stage'], 'accepted')
            events = list(self.events)
            self.assertFalse(self.replace(image)['changed'])
            self.assertEqual(self.events, events)
        self.assertEqual(len(self.lvs), 3)
        self.assertNotIn('lvremove', self.events)

    def test_each_durable_stage_resumes_same_image_without_duplicate_identity(self):
        for stage in ('allocated', 'copied', 'stopped', 'finalized', 'boot-requested', 'booted', 'accepted'):
            with self.subTest(stage=stage):
                # A distinct fixture avoids stage or mock state from prior cases.
                fixture = ReplacementTests(); fixture.setUp()
                try:
                    original = fixture.m.write
                    interrupted = False
                    def write(path, value):
                        nonlocal interrupted
                        original(path, value)
                        if path.name == 'replacement.json' and value['stage'] == stage and not interrupted:
                            interrupted = True
                            raise RuntimeError('terminal lost')
                    with patch.object(fixture.m, 'write', side_effect=write):
                        with self.assertRaisesRegex(RuntimeError, 'terminal lost'):
                            fixture.replace()
                            fixture.accept()
                    result = fixture.resume()
                    self.assertIn(result['stage'], ('booted', 'accepted'))
                    fixture.accept()
                    self.assertEqual(fixture.state()['image'], 'a' * 24)
                    self.assertEqual(len(fixture.lvs), 2)
                    self.assertNotIn('lvremove', fixture.events)
                finally: fixture.doCleanups()

    def test_allocation_interruption_recovers_exact_tagged_disk(self):
        original = self.run_command
        def interrupt(argv, **kwargs):
            value = original(argv, **kwargs)
            if argv[0] == 'lvcreate': raise RuntimeError('lost allocation reply')
            return value
        with patch.object(self.m, 'run', side_effect=interrupt), self.assertRaises(RuntimeError): self.replace()
        self.assertEqual(self.resume()['stage'], 'booted')
        self.assertEqual(len(self.lvs), 2)

    def test_pending_operation_refuses_new_image(self):
        with patch.object(self.m, 'finalize', side_effect=RuntimeError('interrupted')), self.assertRaises(RuntimeError): self.replace()
        with self.assertRaisesRegex(RuntimeError, 'another controller replacement'): self.replace('b' * 24)
        self.assertEqual(self.resume()['stage'], 'booted')

    def test_capacity_and_unknown_disk_refuse_before_shutdown(self):
        with patch.object(self.m.infra, 'capacity', side_effect=RuntimeError('insufficient capacity')), self.assertRaisesRegex(RuntimeError, 'capacity'):
            self.replace()
        self.assertFalse((self.m.BASE / 'replacement.json').exists())
        self.lvs[self.old['root_lv']]['lv_uuid'] = 'different'
        with self.assertRaisesRegex(RuntimeError, 'disk UUID differs'): self.replace()
        self.assertIsNotNone(self.live)

    def test_preboot_rollback_retains_both_disks(self):
        with patch.object(self.m, 'finalize', side_effect=RuntimeError('interrupted')), self.assertRaises(RuntimeError): self.replace()
        self.assertEqual(self.rollback()['stage'], 'rolled-back')
        self.assertEqual(self.live['config']['c_info']['uuid'], self.old['uuid'])
        self.assertEqual(len(self.lvs), 2)
        with self.assertRaisesRegex(RuntimeError, 'rolled back'): self.resume()

    def test_postboot_rollback_refuses_newer_private_state_without_stopping_guest(self):
        self.replace(); current = copy.deepcopy(self.live)
        with self.assertRaisesRegex(RuntimeError, 'newer private state'): self.rollback()
        self.assertEqual(self.live, current)
        self.assertEqual(len(self.lvs), 2)

    def test_replaced_disk_identity_blocks_acceptance(self):
        self.replace(); self.lvs[self.state()['root_lv']]['lv_uuid'] = 'foreign'
        with self.assertRaisesRegex(RuntimeError, 'disk UUID differs'): self.accept()
        self.assertEqual(self.state()['stage'], 'booted')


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
        self.assertIn('etc/klokast/tailscale-policy.env', module.PRESERVE)
        self.assertNotIn('etc/klokast', module.PRESERVE)
        self.assertNotIn('home/agent', module.PRESERVE)


if __name__ == '__main__': unittest.main()

class ReplacementBoundaryTests(unittest.TestCase):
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

    def test_competing_build_or_replacement_lock_stops_before_adoption(self):
        import fcntl
        module = load('replacement_lock_fixture', ROOT / 'ansible/roles/infrastructure-guest/files/ops-controller-replacement')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            module.BASE = base / 'ops'; module.BASE.mkdir()
            module.IMAGES = base / 'candidates'
            for path in (base / 'build.lock', module.BASE / 'operation.lock'):
                with path.open('a+') as lock, \
                        patch.object(module.os, 'geteuid', return_value=0), \
                        patch.object(module.socket, 'gethostname', return_value='boxa-dom0'), \
                        patch.object(module, 'safe_directory'), patch.object(module, 'adopt') as adopt, \
                        patch.object(sys, 'argv', ['replacement', '--box', 'boxa', '--action', 'adopt']):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self.assertRaises(BlockingIOError): module.main()
                    adopt.assert_not_called()

    def test_wrong_box_and_damaged_local_artifacts_refuse(self):
        import vm_local_images
        module = load('replacement_image_fixture', ROOT / 'ansible/roles/infrastructure-guest/files/ops-controller-replacement')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory); operation = 'a' * 24
            module.IMAGES = base / 'images'; image = module.IMAGES / operation; image.mkdir(parents=True)
            artifacts = {}
            for name in ('root', 'kernel', 'initramfs'):
                path = image / name; path.write_bytes(name.encode())
                artifacts[name] = {'bytes': path.stat().st_size, 'sha512': module.checksum(path)}
            candidate = {'success': True, 'artifacts': artifacts}
            (image / 'candidate.json').write_text(json.dumps(candidate))
            value = {'kind': 'klokast.vm-image-receipt.v1', 'box': 'boxa', 'operation_id': operation,
                     'files': {'inputs.json': {'profile': 'ops-alpine-v1'}, 'candidate.json': candidate,
                               'release-evidence.json': {'profile': 'ops-alpine-v1', 'artifacts': artifacts,
                                                         'tests': {'boot': True}}}}
            # A reader ignores receipt_sha512 (doc/cryptography.md#digest-removal): this receipt has none.
            receipt = base / 'receipt.json'; receipt.write_text(json.dumps(value))
            # Complete receipt contracts have their own vm_local_images suite.
            # Here exercise the dom0 comparison and real artifact byte checks.
            with patch.object(module, 'safe_file'), patch.object(module, 'safe_directory'), \
                    patch.object(vm_local_images, 'validate'):
                self.assertEqual(module.qualified('boxa', operation, receipt), candidate)
                with self.assertRaisesRegex(RuntimeError, 'identity'): module.qualified('boxb', operation, receipt)
                for name in artifacts:
                    path = image / name; original = path.read_bytes(); path.write_bytes(b'damaged')
                    with self.subTest(artifact=name), self.assertRaisesRegex(RuntimeError, 'checksum'):
                        module.qualified('boxa', operation, receipt)
                    path.write_bytes(original)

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
