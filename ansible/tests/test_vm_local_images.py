"""Local image authority, pre-download refusal, and public receipt transport."""
import copy
import fcntl
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_platform_updates import load_cli
import test_vm_template_lifecycle as fixtures
import vm_local_images as images
from platform_updates import UpdateError, digest

REPO = Path(__file__).resolve().parents[2]


class LocalAuthorityTests(unittest.TestCase):
    """The guard calculates authority from Instance; local image work needs only the identity of the box."""
    def setUp(self):
        loader = SourceFileLoader('local_guard', str(REPO / 'ansible/roles/ops-controller/files/klokast-controller-guard'))
        self.guard = module_from_spec(spec_from_loader(loader.name, loader)); loader.exec_module(self.guard)
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.mode = self.base / 'deployment.json'; self.instance = self.base / 'klokast-instance.json'
        self.mode.write_text('{"schema_version":1,"lifecycle":"development"}')
        self.declare(['boxa', 'boxb'], 'boxa', ['boxa', 'boxb', 'boxc'])
        self.owner = 0; self.host = 'boxa-ops'
        original = Path.lstat
        def protected(path):
            value = original(path)
            return SimpleNamespace(st_uid=self.owner, st_mode=value.st_mode, st_size=value.st_size)
        for context in (patch.object(self.guard, 'DEPLOYMENT', self.mode),
                        patch.object(self.guard, 'INSTANCE', self.instance),
                        patch.object(self.guard.socket, 'gethostname', side_effect=lambda: self.host),
                        patch.object(self.guard.os, 'geteuid', return_value=1002),
                        patch.object(self.guard.pwd, 'getpwuid', return_value=SimpleNamespace(pw_name='smith')),
                        patch.object(Path, 'lstat', protected), patch.dict(os.environ, {}, clear=True)):
            context.start(); self.addCleanup(context.stop)

    def declare(self, controllers, platform_owner, boxes):
        value = {'boxes': {box: {} for box in boxes}, 'controllers': controllers}
        if platform_owner: value['platform-owner'] = platform_owner
        self.instance.write_text(json.dumps(value))

    def run_guard(self, *argv):
        import contextlib, io
        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = self.guard.main(list(argv))
        return code, output.getvalue(), error.getvalue()

    def test_each_controller_prepares_images_only_for_its_own_box(self):
        self.assertEqual(self.guard.local_image_status('boxa')['local_image_box'], 'boxa')
        with self.assertRaisesRegex(ValueError, 'requires boxb-ops, not boxa-ops'):
            self.guard.local_image_status('boxb')
        # Local image work does not read Instance.
        self.instance.unlink()
        self.assertEqual(self.run_guard('--require-local-image-box', 'boxa')[0], 0)
        self.assertEqual(self.run_guard('--require-local-image-box', 'boxb')[0], 78)

    def test_each_scope_follows_the_owner_the_guardian_and_the_platform_owner(self):
        # boxa-ops owns boxa and boxc, which has no controller; boxb-ops guards boxa; boxa-ops guards boxb and boxc.
        for host, argv, code in (('boxa-ops', ('--require-controller',), 0),
                                 ('boxa-ops', ('--require-box', 'boxa'), 0), ('boxa-ops', ('--require-box', 'boxc'), 0),
                                 ('boxa-ops', ('--require-box', 'boxb'), 78), ('boxb-ops', ('--require-box', 'boxb'), 0),
                                 ('boxa-ops', ('--require-guardian', 'boxb'), 0), ('boxa-ops', ('--require-guardian', 'boxc'), 0),
                                 ('boxa-ops', ('--require-guardian', 'boxa'), 78), ('boxb-ops', ('--require-guardian', 'boxa'), 0),
                                 ('boxa-ops', ('--require-platform',), 0), ('boxb-ops', ('--require-platform',), 78),
                                 ('boxa-ops', ('--require-box', 'boxd'), 78), ('boxc-ops', ('--require-controller',), 78)):
            self.host = host
            with self.subTest(host=host, argv=argv):
                self.assertEqual(self.run_guard(*argv)[0], code)
        self.host = 'boxa-ops'
        code, output, error = self.run_guard('--require-box', 'boxb')
        self.assertIn('box boxb belongs to boxb-ops; run the operation there', error)
        code, output, error = self.run_guard('--status', '--json')
        value = json.loads(output)
        self.assertEqual((code, value['schema_version'], value['configured'], value['platform']), (0, 2, True, True))
        self.assertEqual((value['owned_boxes'], value['guarded_boxes']), (['boxa', 'boxc'], ['boxb', 'boxc']))
        # Each box has its own window; the guardian run starts at its middle.
        self.assertEqual((value['maintenance_window_hours'], value['maintenance_hours']),
                         (6, {'boxa': {'owner': 0, 'guardian': 3}, 'boxb': {'owner': 6, 'guardian': 9},
                              'boxc': {'owner': 12, 'guardian': 15}}))

    def test_above_12_boxes_the_2_hour_windows_overlap_on_the_next_day(self):
        boxes = ['box' + chr(97 + i) for i in range(14)]
        self.declare(['boxa', 'boxb'], 'boxa', boxes)
        code, output, _error = self.run_guard('--status', '--json')
        value = json.loads(output)
        self.assertEqual((code, value['maintenance_window_hours']), (0, 2))
        # The 13th box starts 24 hours after the first one: at the same time of day.
        self.assertEqual([value['maintenance_hours'][b]['owner'] for b in ('boxa', 'boxl', 'boxm', 'boxn')], [0, 22, 24, 26])
        self.assertEqual(value['maintenance_hours']['boxm']['guardian'], 25)

    def test_one_controller_has_no_guardian_and_a_missing_platform_owner_refuses(self):
        self.declare(['boxa'], 'boxa', ['boxa'])
        code, _output, error = self.run_guard('--require-guardian', 'boxa')
        self.assertEqual(code, 78); self.assertIn('has no guardian', error)
        self.assertEqual(self.run_guard('--require-box', 'boxa')[0], 0)
        self.declare(['boxa', 'boxb'], None, ['boxa', 'boxb'])
        code, _output, error = self.run_guard('--require-controller')
        self.assertEqual(code, 78); self.assertIn('Instance has no platform-owner', error)
        for controllers, owner in ((['boxa', 'boxa'], 'boxa'), (['boxa', 'boxz'], 'boxa'), (['boxa'], 'boxb'),
                                   ({'active': 'boxa', 'standby': 'boxb'}, 'boxa')):
            self.declare(controllers, owner, ['boxa', 'boxb'])
            with self.subTest(controllers=controllers, owner=owner):
                self.assertEqual(self.run_guard('--require-controller')[0], 78)

    def test_protected_identity_and_development_required(self):
        self.owner = 1002
        with self.assertRaises(ValueError): self.guard.local_image_status('boxa')
        self.owner = 0
        self.mode.chmod(0o666)
        with self.assertRaises(ValueError): self.guard.local_image_status('boxa')
        self.mode.chmod(0o600)
        self.mode.write_text('{"schema_version":1,"lifecycle":"production"}')
        with self.assertRaises(ValueError): self.guard.local_image_status('boxa')
        self.mode.unlink(); self.mode.symlink_to(self.instance)
        with self.assertRaises(ValueError): self.guard.local_image_status('boxa')

    def test_runner_scope_requires_a_development_deployment(self):
        # The AI runner and its grants exist only in development; other scopes do not read the lifecycle.
        self.assertEqual(self.run_guard('--require-controller', '--require-development')[0], 0)
        self.mode.write_text('{"schema_version":1,"lifecycle":"production"}')
        code, _output, error = self.run_guard('--require-controller', '--require-development')
        self.assertEqual(code, 78)
        self.assertIn('"lifecycle": "production"', error)
        self.assertIn('exists only in a development deployment', error)
        self.assertEqual(self.run_guard('--require-controller')[0], 0)
        # A controller refusal comes first, and an unprotected record refuses.
        self.host = 'boxc-ops'
        self.assertIn('not in Instance controllers', self.run_guard('--require-controller', '--require-development')[2])
        self.host = 'boxa-ops'
        self.mode.write_text('{"schema_version":1,"lifecycle":"development"}')
        self.mode.chmod(0o666)
        self.assertEqual(self.run_guard('--require-controller', '--require-development')[0], 78)

    def test_no_other_account_or_host(self):
        with patch.object(self.guard.os, 'geteuid', return_value=0), self.assertRaises(ValueError):
            self.guard.local_image_status('boxa')
        with patch.object(self.guard.pwd, 'getpwuid', return_value=SimpleNamespace(pw_name='minion')), self.assertRaises(ValueError):
            self.guard.local_image_status('boxa')
        self.host = 'boxa-air'
        with self.assertRaisesRegex(ValueError, 'not a <box>-ops controller'): self.guard.local_image_status('boxa')
        self.assertEqual(self.run_guard('--require-controller')[0], 78)


class PreparationBoundaryTests(unittest.TestCase):
    def test_preflight_uses_native_apk_path_outside_smith_path(self):
        cli = load_cli('platform_update_images')
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory)
            def which(name):
                return None if name == 'apk' else name
            def command(argv, **_options):
                if argv == ['tailscale', 'status', '--json']:
                    return json.dumps({'Self': {'DNSName': 'boxa-ops.example.ts.net.'}})
                self.assertEqual(argv[0], 'ansible-playbook')
                self.assertEqual(argv[3], result / 'inventory/hosts.json')
                (result / 'cleanup-preflight.json').write_text('{"box":"boxa","ready":true}')
                return ''
            with patch.object(cli.shutil, 'which', side_effect=which), \
                    patch.object(cli.shutil, 'disk_usage', return_value=SimpleNamespace(free=20 * 1024**3)), \
                    patch.object(cli, 'command', side_effect=command):
                cli.image_preflight('boxa', 'a' * 24, result)

    def test_authority_failure_before_download_or_inventory(self):
        cli = load_cli('platform_update_images')
        with patch.object(cli.platform_source, 'require_local_image', side_effect=RuntimeError('wrong box')), \
                patch.object(cli, 'mirror_stable_branch') as download, patch.object(cli, 'command') as command:
            with self.assertRaisesRegex(RuntimeError, 'wrong box'): cli.prepare('boxb', 'ops-alpine-v1')
            download.assert_not_called(); command.assert_not_called()

    def test_unavailable_dom0_or_competing_build_stops_before_download(self):
        cli = load_cli('platform_update_images')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch.object(cli, 'STATE', base), patch.object(cli, 'CACHE', base), \
                    patch.object(cli.platform_source, 'require_local_image'), \
                    patch.object(cli, 'command', return_value='a' * 40), \
                    patch.object(cli, 'image_preflight', side_effect=UpdateError('dom0 unavailable')) as preflight, \
                    patch.object(cli, 'mirror_stable_branch') as download:
                with self.assertRaisesRegex(UpdateError, 'dom0 unavailable'): cli.prepare('boxa', 'ops-alpine-v1')
                download.assert_not_called()
                preflight.reset_mock()
                with (base / 'build.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self.assertRaisesRegex(UpdateError, 'build lock'): cli.prepare('boxa', 'ops-alpine-v1')
                preflight.assert_not_called(); download.assert_not_called()

    def test_inventory_has_only_local_dom0_and_local_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            path = images.inventory(REPO, Path(directory) / 'inventory', 'boxa',
                                    {'Self': {'DNSName': 'boxa-ops.example.ts.net.'}})
            value = json.loads(path.read_text())['all']
            self.assertEqual(set(value['children']), {'dom0'})
            hosts = value['children']['dom0']['hosts']
            self.assertEqual(set(hosts), {'boxa-dom0'})
            self.assertEqual(hosts['boxa-dom0']['ansible_host'], 'boxa-dom0.example.ts.net')
            self.assertEqual(value['hosts']['localhost']['ansible_connection'], 'local')
            with self.assertRaises(UpdateError):
                images.inventory(REPO, Path(directory) / 'bad', 'boxb', {'Self': {'DNSName': 'boxa-ops.example.ts.net.'}})

    def test_dom0_capacity_and_pending_operation_refuse(self):
        from test_vm_template_cleanup import c
        with patch.object(c, 'references', side_effect=c.Refused('pending transaction')), self.assertRaises(c.Refused):
            c.preflight('boxa')
        for memory, free, ready in ((4096, 20 * 1024**3, False), (8192, 1024**3, False), (8192, 20 * 1024**3, True)):
            with patch.object(c, 'references', return_value=set()), \
                    patch.object(c, 'command', return_value='free_memory : ' + str(memory)), \
                    patch.object(c.shutil, 'disk_usage', return_value=SimpleNamespace(free=free)):
                if ready:
                    self.assertTrue(c.preflight('boxa')['ready'])
                else:
                    with self.assertRaises(c.Refused): c.preflight('boxa')


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.TemplateReuseTests(); fixture.setUp(); self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        selection = {'observed_at': '2026-10-07T10:00:00Z', **{
            key: fixture.inputs[key] for key in ('profile', 'branch', 'architecture')}}
        fixture.cli.write(fixture.directory / 'selection.json', selection)
        self.receipt = images.export_receipt(fixture.root / 'builds', 'boxa', fixture.old)
        self.destination = fixture.root / 'imported'; self.destination.mkdir()

    def test_readonly_export_during_build_but_import_still_requires_lock(self):
        cli=self.fixture.cli
        with patch.object(cli,'STATE',self.fixture.root), \
             patch.object(cli.socket,'gethostname',return_value='boxa-ops'), \
             patch.object(cli.platform_source,'require_local_image') as guard, \
             (self.fixture.root/'build.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(cli.image_receipt('boxa',self.fixture.old),self.receipt)
            guard.assert_called_with('boxa')
            with self.assertRaises(BlockingIOError): cli.image_receipt('boxa',receive=True)
            (self.fixture.directory/'build-result.json').unlink()
            with self.assertRaises(OSError): cli.image_receipt('boxa',self.fixture.old)

    def test_roundtrip_repeat_conflict_and_box_validation(self):
        operation = images.import_receipt(self.destination, 'boxa', self.receipt)
        self.assertEqual(images.export_receipt(self.destination, 'boxa', operation), self.receipt)
        self.assertEqual(images.import_receipt(self.destination, 'boxa', self.receipt), operation)
        with self.assertRaises(UpdateError): images.import_receipt(self.destination, 'boxb', self.receipt)
        changed = copy.deepcopy(self.receipt)
        changed['files']['build-result.json']['cleanup'] = {'status': 'complete'}
        changed['receipt_sha512'] = digest({k: v for k, v in changed.items() if k != 'receipt_sha512'})
        with self.assertRaisesRegex(UpdateError, 'conflict'): images.import_receipt(self.destination, 'boxa', changed)
        self.assertEqual(images.export_receipt(self.destination, 'boxa', operation), self.receipt)

    def test_incomplete_cleanup_and_extra_files_refuse(self):
        for change in ('cleanup', 'extra', 'candidate', 'operation'):
            bad = copy.deepcopy(self.receipt)
            if change == 'cleanup': bad['files']['lifecycle.json']['stage'] = 'running'
            if change == 'extra': bad['files']['secret.json'] = {}
            if change == 'candidate': bad['files']['candidate.json']['box'] = 'boxb'
            if change == 'operation': bad['operation_id'] = '../escape'
            bad['receipt_sha512'] = digest({k: v for k, v in bad.items() if k != 'receipt_sha512'})
            with self.subTest(change=change), self.assertRaises((UpdateError, ValueError)):
                images.import_receipt(self.destination, 'boxa', bad)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_receipt_seal_is_ignored(self):
        # A reader ignores receipt_sha512 (doc/cryptography.md#digest-removal).
        unsealed = {k: v for k, v in self.receipt.items() if k != 'receipt_sha512'}
        for receipt in (unsealed, {**self.receipt, 'receipt_sha512': '0' * 128}):
            with self.subTest(sealed='receipt_sha512' in receipt):
                self.assertEqual(images.import_receipt(self.destination, 'boxa', receipt), self.fixture.old)

    def test_symlink_partial_directory_and_interrupted_write_preserve_original(self):
        operation = self.fixture.old
        (self.destination / operation).symlink_to(self.fixture.directory)
        with self.assertRaises(UpdateError): images.import_receipt(self.destination, 'boxa', self.receipt)
        (self.destination / operation).unlink()
        with patch.object(images.os, 'fsync', side_effect=OSError('interrupted')), self.assertRaises(OSError):
            images.import_receipt(self.destination, 'boxa', self.receipt)
        self.assertEqual(list(self.destination.iterdir()), [])
        (self.destination / operation).mkdir()
        with self.assertRaises(OSError): images.import_receipt(self.destination, 'boxa', self.receipt)
        self.assertEqual(images.export_receipt(self.fixture.root / 'builds', 'boxa', operation), self.receipt)
