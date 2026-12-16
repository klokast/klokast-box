import importlib.util
from importlib.machinery import SourceFileLoader
import hashlib
import io
import json
import re
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
# The Linux arguments that the dom0 policy declares for a new bundle.
DECLARED_ARGS = __import__('yaml').safe_load(
    (ROOT / 'ansible/inventory-policy/group_vars/dom0.yml').read_text())['dom0_linux_args']
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import dom0_updates
import dom0_images
from platform_updates import UpdateError


def module():
    loader = SourceFileLoader('dom0_native_test', str(ROOT / 'ansible/roles/dom0-update/files/dom0_update.py'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    value = importlib.util.module_from_spec(spec); loader.exec_module(value)
    return value


class Dom0Updates(unittest.TestCase):
    def setUp(self):
        self.native = module()

    def bundle(self, path, *, unsafe=None, change=False, qualified=True):
        data = {name: b'public boot bytes' for name in (
            'boot/xen.gz', 'boot/vmlinuz-lts', 'boot/initramfs-lts', 'boot/modloop-lts')}
        if unsafe: data[unsafe] = b'unsafe'
        metadata = {'kind': 'klokast.dom0-bundle.v1', 'branch': 'v3.24',
                    'offline_reconstruction_verified': qualified,
                    'files': {name: {'bytes': len(value), 'sha512': hashlib.sha512(value).hexdigest()}
                              for name, value in data.items()}}
        data['bundle.json'] = json.dumps(metadata).encode()
        if change: data['boot/xen.gz'] = b'changed bytes!!!!'
        with tarfile.open(path, 'w') as archive:
            for name, value in data.items():
                item = tarfile.TarInfo(name); item.size = len(value)
                archive.addfile(item, io.BytesIO(value))
        return self.native.sha(path)

    def test_upstream_payload_is_verified_before_any_runtime_file_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'runtime'
            generation = Path(directory) / 'generation'
            root.mkdir()
            records = {}
            for relative in self.native.TAILSCALE_FILES:
                source = generation / 'tailscale' / relative
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(b'new upstream bytes')
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b'old bytes')
                records['tailscale/' + relative] = {'sha512': self.native.sha(source)}
            bundle = {'files': records}
            bad = generation / 'tailscale/etc/init.d/tailscale'
            bad.write_bytes(b'changed')
            with patch.object(self.native, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, 'bytes changed'):
                    self.native.install_tailscale(generation, bundle, root)
                run.assert_not_called()
            for relative in self.native.TAILSCALE_FILES:
                self.assertEqual((root / relative).read_bytes(), b'old bytes')
            bad.write_bytes(b'new upstream bytes')
            listing = root / 'etc/apk/protected_paths.d/lbu.list'; listing.parent.mkdir(parents=True)
            listing.write_text('+var/lib/tailscale\n+usr/sbin/tailscaled\n')
            runlevel = Path(directory) / 'runlevel-link'
            with patch.object(self.native, 'run') as run, patch.object(self.native, 'TAILSCALE_RUNLEVEL', runlevel):
                self.native.install_tailscale(generation, bundle, root)
            # Only the small files enter the overlay; the binaries leave it.
            calls = [[str(v) for v in c.args[0]] for c in run.call_args_list]
            self.assertEqual(calls, [['lbu', 'include', str(root / 'etc/init.d/tailscale')],
                                     ['lbu', 'include', str(root / 'usr/lib/modules-load.d/tailscale.conf')],
                                     ['lbu', 'include', '-r', str(root / 'usr/sbin/tailscaled')],
                                     # lbu saves only symlinks below etc/init.d by default.
                                     ['lbu', 'include', str(root / self.native.TAILSCALE_SERVICE)],
                                     ['rc-update', 'add', 'klokast-dom0-tailscale', 'default']])
            for relative, mode in self.native.TAILSCALE_FILES.items():
                target = root / relative
                self.assertEqual(target.read_bytes(), b'new upstream bytes')
                self.assertEqual(target.stat().st_mode & 0o777, mode)
            service = root / self.native.TAILSCALE_SERVICE
            self.assertEqual(service.read_text(), self.native.TAILSCALE_SERVICE_TEXT)
            self.assertEqual(service.stat().st_mode & 0o777, 0o755)

    def test_upstream_daemon_and_installed_hashes_must_match_selected_release(self):
        record = {'version': '1.104.7', 'tailscale_sha512': 'a',
                  'tailscaled_sha512': 'b', 'openrc_sha512': 'c'}
        for hashes, version, passes in ((['a', 'b', 'c'], '1.104.7-test', True),
                                        (['a', 'b', 'c'], '1.102.0', False),
                                        (['a', 'wrong', 'c'], '1.104.7', False)):
            with self.subTest(version=version, hashes=hashes), \
                    patch.object(self.native, 'sha', side_effect=hashes), \
                    patch.object(self.native, 'run', return_value=json.dumps({'Version': version})):
                if passes:
                    self.native.verify_tailscale({'tailscale': record})
                else:
                    with self.assertRaises(RuntimeError):
                        self.native.verify_tailscale({'tailscale': record})

    def test_dom0_profile_requires_upstream_resolver_and_excludes_alpine_tailscale(self):
        import vm_template_inputs
        profile = dom0_images.profile(ROOT)
        self.assertFalse({'tailscale', 'tailscale-openrc'} & set(profile['packages']))
        # The profile binds the boot arguments, so a change of them builds a new image.
        self.assertEqual(profile['dom0_linux_args'], DECLARED_ARGS)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(UpdateError, 'requires the upstream Tailscale resolver'):
                vm_template_inputs.freeze(Path(directory) / 'inputs', profile, 'v3.24', 'a' * 40,
                                          expected_profile=dom0_images.PROFILE)
            profile['packages'].append('tailscale')
            with self.assertRaisesRegex(UpdateError, 'must not be requested from Alpine APK'):
                vm_template_inputs.freeze(Path(directory) / 'inputs', profile, 'v3.24', 'a' * 40,
                                          expected_profile=dom0_images.PROFILE,
                                          component_resolver=lambda directory: {})

    def test_selected_bundle_requires_exact_bytes_and_offline_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bundle.tar'
            checksum = self.bundle(path)
            metadata, size = self.native.inspect_bundle(path, checksum)
            self.assertEqual(metadata['branch'], 'v3.24')
            self.assertEqual(size, 4 * len(b'public boot bytes'))
            for options in ({'change': True}, {'qualified': False}, {'unsafe': '../escape'}, {'unsafe': '/escape'}):
                checksum = self.bundle(path, **options)
                with self.subTest(options=options), self.assertRaises(RuntimeError):
                    self.native.inspect_bundle(path, checksum)
            self.bundle(path)
            with self.assertRaises(RuntimeError): self.native.inspect_bundle(path, '0' * 128)

    def test_bundle_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bundle.tar'
            checksum = self.bundle(path)
            link = Path(directory) / 'link'; link.symlink_to(path)
            with self.assertRaises(RuntimeError): self.native.inspect_bundle(link, checksum)

    def test_no_overlay_restore_after_a_new_boot_or_started_reboot(self):
        for boot, state in (('new', 'selected'), ('old', 'rebooting')):
            with patch.object(self.native, 'boot_id', return_value=boot), self.assertRaisesRegex(RuntimeError, 'forbidden'):
                self.native.abort({'boot_before': 'old', 'state': state})

    def test_no_reboot_without_a_persisted_selection(self):
        with patch.object(self.native, 'boot_id', return_value='old'), \
                patch.object(self.native.subprocess, 'Popen') as start:
            with self.assertRaises(RuntimeError):
                self.native.reboot({'boot_before': 'old', 'state': 'prepared'})
            start.assert_not_called()

    def test_selection_creates_the_groups_that_the_bundle_packages_create(self):
        with tempfile.TemporaryDirectory() as directory:
            group = Path(directory) / 'group'
            group.write_text('root:x:0:root\nklogd:x:101:klogd\nneo:x:1000:\nnobody:x:65534:\n')
            declared = {'root': 0, 'klogd': 100, 'render': 29, 'newd': 104, 'nobody': 65534}
            with patch.object(self.native, 'GROUP_FILE', group), patch.object(self.native, 'run') as run:
                self.native.add_groups({'groups': declared})
            # A fixed package ID stays; addgroup selects an ID in the dynamic range.
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [['addgroup', '-S', 'newd'], ['addgroup', '-S', '-g', 29, 'render']])
            for bundle in ({}, {'groups': {}}, {'groups': {'Bad': 29}}, {'groups': {'big': '29'}},
                           {'groups': {'staff': 1001}}):
                with patch.object(self.native, 'GROUP_FILE', group), patch.object(self.native, 'run') as run:
                    with self.assertRaisesRegex(RuntimeError, 'group'):
                        self.native.add_groups(bundle)
                    run.assert_not_called()
        source = (ROOT / 'ansible/roles/dom0-update/files/dom0_update.py').read_text()
        select = source[source.index('def select('):source.index('def verify(')]
        self.assertLess(select.index('add_groups('), select.index("run(['lbu', 'commit', '-d'])"))
        prepare = source[source.index('def prepare('):source.index('def select(')]
        self.assertIn('bundle_groups(bundle)', prepare)

    def test_unrelated_post_boot_configuration_is_never_committed(self):
        current = {'tailscale_id': 'node', 'domains': {}}
        with patch.object(self.native, 'identity', return_value='node'), \
                patch.object(self.native, 'domains', return_value={}), \
                patch.object(self.native, 'run', return_value='U etc/shadow') as run:
            with self.assertRaisesRegex(RuntimeError, 'unrelated post-boot'):
                self.native.persist_runtime(current)
            run.assert_called_once_with(['lbu', 'status'])

    def test_upstream_tailscale_profile_data_persists_and_its_logs_and_caches_do_not(self):
        status = ('A var/lib/tailscale/profile-data/62be/favorites\n'
                  'A var/lib/tailscale/profile-data/62be/service-client-prefs/736572\n'
                  'A var/lib/tailscale/tailscaled.log1.txt\nA var/lib/tailscale/tailscaled.log2.txt\n'
                  'A var/lib/tailscale/dns-cache\nA var/lib/tailscale/dns-cache/dns-controlplane.tailscale.com.json\n'
                  'U var/lib/tailscale/tailscaled.state')
        exists = lambda path: str(path).startswith('/var/lib/tailscale/')
        outputs = iter([status, ''])
        answer = lambda argv: next(outputs) if argv == ['lbu', 'status'] else ''
        with patch.object(self.native, 'run', side_effect=answer) as run, \
                patch.object(Path, 'exists', exists), patch.object(Path, 'glob', return_value=[]):
            self.native.commit_boot_outputs({'operation': 'a' * 24})
        self.assertEqual([c.args[0] for c in run.call_args_list[1:-1]],
                         [['lbu', 'exclude', '/' + relative] for relative in self.native.TAILSCALE_REGENERATED])
        with patch.object(self.native, 'run', return_value='A var/lib/tailscale/other'):
            with self.assertRaisesRegex(RuntimeError, 'unrelated post-boot'):
                self.native.commit_boot_outputs({'operation': 'a' * 24})

    def test_reboot_stops_when_the_saved_overlay_cannot_start_tailscale(self):
        needed = [r for r in self.native.TAILSCALE_FILES if r not in self.native.TAILSCALE_BINARIES]
        needed += [self.native.TAILSCALE_SERVICE, 'etc/runlevels/default/klokast-dom0-tailscale',
                   'etc/runlevels/default/tailscale', 'etc/klokast/dom0-update.json']
        def overlay(path, names):
            with tarfile.open(path, 'w:gz') as archive:
                for name in names:
                    item = tarfile.TarInfo(name); archive.addfile(item, io.BytesIO(b''))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'boxa-dom0.apkovl.tar.gz'
            overlay(path, needed); self.native.check_overlay(path)
            overlay(path, [name for name in needed if name != self.native.TAILSCALE_SERVICE])
            with self.assertRaisesRegex(RuntimeError, 'lacks boot files.*klokast-dom0-tailscale'):
                self.native.check_overlay(path)
            overlay(path, needed + ['usr/sbin/tailscaled'])
            with self.assertRaisesRegex(RuntimeError, 'carries the Tailscale binaries'):
                self.native.check_overlay(path)
        source = (ROOT / 'ansible/roles/dom0-update/files/dom0_update.py').read_text()
        select = source[source.index('def select('):source.index('def verify(')]
        self.assertLess(select.index("run(['lbu', 'commit', '-d'])"), select.index('check_overlay('))
        self.assertLess(select.index('check_overlay('), select.index('trial_grub('))

    def test_boot_identity_change_blocks_persistence(self):
        with patch.object(self.native, 'identity', return_value='other'), \
                patch.object(self.native, 'run') as run:
            with self.assertRaises(RuntimeError):
                self.native.persist_runtime({'tailscale_id': 'node', 'domains': {}})
            run.assert_not_called()

    def test_reboot_test_refuses_an_unverified_host(self):
        from types import SimpleNamespace
        accepted = {'tailscale_id': 'node', 'domains': {'air': 'uuid'},
                    'bundle': {'kernel_release': 'test-lts'}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(self.native, 'BASE', Path(directory)), \
                patch.object(self.native, 'read', return_value=accepted), \
                patch.object(self.native, 'clean'), \
                patch.object(self.native, 'identity', return_value='wrong-node'), \
                patch.object(self.native, 'save') as save:
            with self.assertRaisesRegex(RuntimeError, 'Tailscale identity of dom0'):
                self.native.test_reboot(SimpleNamespace(operation='a' * 24))
            save.assert_not_called()

    def test_reboot_test_names_the_running_and_the_accepted_kernel(self):
        from types import SimpleNamespace
        accepted = {'tailscale_id': 'node', 'domains': {}, 'bundle': {'kernel_release': 'test-lts'}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(self.native, 'BASE', Path(directory)), \
                patch.object(self.native, 'read', return_value=accepted), \
                patch.object(self.native, 'clean'), patch.object(self.native, 'identity', return_value='node'), \
                patch.object(self.native, 'run', return_value='other-lts'), \
                patch.object(self.native, 'save') as save:
            with self.assertRaisesRegex(RuntimeError, 'runs kernel other-lts, but .* has kernel test-lts'):
                self.native.test_reboot(SimpleNamespace(operation='a' * 24))
            save.assert_not_called()

    def test_reboot_test_accepts_guests_replaced_after_the_acceptance(self):
        # A VM update after the acceptance gives the guest a new Xen UUID.
        from types import SimpleNamespace
        accepted = {'tailscale_id': 'node', 'domains': {'air': 'old-uuid'}, 'bundle': {'kernel_release': 'test-lts'},
                    'operation': 'b' * 24}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(self.native, 'BASE', Path(directory)), \
                patch.object(self.native, 'read', return_value=dict(accepted)), \
                patch.object(self.native, 'clean'), patch.object(self.native, 'identity', return_value='node'), \
                patch.object(self.native, 'domains', return_value={'air': 'new-uuid'}), \
                patch.object(self.native, 'run', return_value='test-lts'), \
                patch.object(self.native, 'boot_id', return_value='boot'), \
                patch.object(self.native, 'save'):
            record = self.native.test_reboot(SimpleNamespace(operation='a' * 24))
        self.assertEqual(record['domains'], {'air': 'new-uuid'})

    def test_reboot_test_after_a_trial_update_has_no_trial_selection(self):
        from types import SimpleNamespace
        accepted = {'tailscale_id': 'node', 'domains': {}, 'bundle': {'kernel_release': 'test-lts'},
                    'operation': 'b' * 24, 'trial': True, 'one_time_cleared': True}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(self.native, 'BASE', Path(directory)), \
                patch.object(self.native, 'read', return_value=dict(accepted)), \
                patch.object(self.native, 'clean'), patch.object(self.native, 'identity', return_value='node'), \
                patch.object(self.native, 'domains', return_value={}), \
                patch.object(self.native, 'run', return_value='test-lts'), \
                patch.object(self.native, 'boot_id', return_value='boot'), \
                patch.object(self.native, 'save') as save:
            record = self.native.test_reboot(SimpleNamespace(operation='a' * 24))
        self.assertNotIn('trial', record); self.assertNotIn('one_time_cleared', record)
        self.assertEqual((record['state'], record['reboot_test']), ('selected', True))
        self.assertEqual(save.call_count, 2)

    def test_unstopped_guest_never_causes_a_forced_host_reboot(self):
        record = {'boot_before': 'old', 'state': 'rebooting'}
        with patch.object(self.native, 'boot_id', return_value='old'), \
                patch.object(self.native, 'domains', return_value={'busy': 'uuid'}), \
                patch.object(self.native.time, 'monotonic', side_effect=[0, 301]), \
                patch.object(self.native.subprocess, 'Popen') as start:
            with self.assertRaisesRegex(RuntimeError, 'did not shut down'): self.native.reboot(record)
            start.assert_not_called()

    def test_grub_selects_generation_specific_boot_and_offline_repositories(self):
        value = self.native.grub(Path('/media/disk/klokast-dom0/abc'), Path('/media/disk'), 'rescue', DECLARED_ARGS)
        self.assertIn('module2 /klokast-dom0/abc/boot/vmlinuz-lts ' + DECLARED_ARGS + ' alpine_dev=LABEL=ALPINE_EFI ', value)
        self.assertIn('multiboot2 /klokast-dom0/abc/boot/xen.gz', value)
        self.assertIn('modloop=/klokast-dom0/abc/boot/modloop-lts', value)
        self.assertIn('alpine_repo=/media/disk/klokast-dom0/abc/repos/0,/media/disk/klokast-dom0/abc/repos/1', value)
        self.assertTrue(value.endswith('rescue'))

    def test_only_the_guardian_reboots_a_dom0_and_never_its_own(self):
        import authority_fixture
        view = authority_fixture.view('boxa')
        with patch.object(dom0_updates.platform_source, 'snapshot', return_value=view):
            self.assertEqual(dom0_updates.authority('boxb'), view)
            with self.assertRaisesRegex(RuntimeError, 'dom0 update refused: .*guardian boxb-ops'): dom0_updates.authority('boxa')
        # One controller has no guardian: nothing may reboot its box from inside.
        view = authority_fixture.view('boxa', authority_fixture.instance(('boxa',), boxes=('boxa', 'boxb')))
        with patch.object(dom0_updates.platform_source, 'snapshot', return_value=view):
            self.assertEqual(dom0_updates.authority('boxb'), view)
            with self.assertRaisesRegex(RuntimeError, 'has no guardian'): dom0_updates.authority('boxa')

    def test_unqualified_host_is_skipped_before_any_prepare(self):
        view = {'instance': {'airunners': []}, 'controllers': {'active': 'boxa'}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(dom0_updates, 'STATE', Path(directory)), \
                patch.object(dom0_updates, 'authority', return_value=view), \
                patch.object(dom0_updates, 'step', return_value={'pending': None, 'accepted': None}), \
                patch.object(dom0_updates.infrastructure_images, 'local_action') as build:
            result = dom0_updates.execute('boxb', lock_held=True)
            self.assertEqual(result['state'], 'skipped'); build.assert_not_called()

    def test_another_pending_host_operation_returns_the_exact_resume_id(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(dom0_updates, 'STATE', Path(directory)), \
                patch.object(dom0_updates, 'authority', return_value={}), \
                patch.object(dom0_updates, 'step', return_value={'pending': {'operation': 'a' * 24}}):
            with self.assertRaisesRegex(RuntimeError, '--resume ' + 'a' * 24):
                dom0_updates.execute('boxb', image='b' * 24, lock_held=True)

    def test_bundle_reuse_requires_equal_versions_and_host_checksum_verification(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            previous = root / 'dom0-builds' / ('a' * 24); previous.mkdir(parents=True)
            result = root / 'request'; result.mkdir()
            saved = {'state': 'bundle-built', 'box': 'boxa', 'operation_id': 'a' * 24,
                     'bundle': {'sha512': 'b' * 128, 'bytes': 1024}}
            frozen = {'profile_sha512': 'c' * 128, 'branch': 'v3.24',
                      'packages': [{'name': 'test', 'version': '1-r0'}]}
            (previous / 'build-result.json').write_text(json.dumps(saved))
            (previous / 'inputs.json').write_text(json.dumps(frozen))
            with patch.object(dom0_images, 'STATE', root), patch.object(dom0_images, 'command') as verify:
                reused = dom0_images.reuse('boxa', frozen, result, root / 'inventory')
                self.assertEqual(reused['state'], 'bundle-reused')
                self.assertEqual(reused['operation_id'], saved['operation_id'])
                verify.assert_called_once()
                verify.reset_mock()
                changed = dict(frozen, packages=[{'name': 'test', 'version': '2-r0'}])
                self.assertIsNone(dom0_images.reuse('boxa', changed, result, root / 'inventory'))
                verify.assert_not_called()
                upstream_changed = dict(frozen, tailscale={'version': '1.104.7'})
                self.assertIsNone(dom0_images.reuse('boxa', upstream_changed, result, root / 'inventory'))
                verify.assert_not_called()
                verify.side_effect = UpdateError('bundle checksum differs')
                with self.assertRaises(UpdateError): dom0_images.reuse('boxa', frozen, result, root / 'inventory')
                # After a trial return the dom0 has deleted the bundle: no reuse, and no later check.
                verify.reset_mock(side_effect=True)
                verify.side_effect = lambda *a, **k: (result / 'reuse-report.json').write_text('{"bundle": "removed"}')
                self.assertIsNone(dom0_images.reuse('boxa', frozen, result, root / 'inventory'))
                self.assertTrue((previous / 'bundle-removed.json').exists())
                verify.reset_mock(side_effect=True)
                self.assertIsNone(dom0_images.reuse('boxa', frozen, result, root / 'inventory'))
                verify.assert_not_called()
        import yaml
        tasks = yaml.safe_load((Path(__file__).resolve().parents[1] / 'playbooks/74-dom0-image-reuse.yml').read_text())[0]['tasks']
        names = [t['name'] for t in tasks]
        self.assertLess(names.index('Stop the reuse of a removed bundle'), names.index('Read the completed native cleanup record'))

    def test_prepare_rearms_recovery_on_the_running_generation_and_reclaims_the_rest(self):
        with tempfile.TemporaryDirectory() as temporary:
            mount = Path(temporary)
            running, operation = 'a' * 24, 'c' * 24
            keep = mount / 'klokast-dom0' / running; (keep / 'cache').mkdir(parents=True)
            (mount / 'klokast-dom0' / ('b' * 24)).mkdir(); (mount / 'klokast-dom0' / 'notes').mkdir()
            (mount / 'klokast-dom0-recovery' / ('d' * 24)).mkdir(parents=True)
            (mount / 'klokast-dom0-recovery' / operation).mkdir()
            (mount / 'cache').mkdir(); (mount / 'boot/grub').mkdir(parents=True)
            for name in ('xen.gz', 'vmlinuz-lts', 'initramfs-lts', 'modloop-lts'):
                (mount / 'boot' / name).write_text('legacy')
            legacy = ('menuentry "Recovery: Alpine Linux (Xen, from RAM)" {\n    insmod multiboot2\n'
                      '    multiboot2 /boot/xen.gz dom0_mem=1024M,max:1024M loglvl=all guest_loglvl=all\n'
                      '    module2 /boot/vmlinuz-lts modules=loop init=/bin/sh quiet modloop=/boot/modloop-lts '
                      'apkovl=/dev/nvme0n1p1:klokast-dom0-recovery/' + 'd' * 24 + '/overlay.tar.gz\n'
                      '    module2 /boot/initramfs-lts\n}\n')
            config = mount / 'boot/grub/grub.cfg'
            config.write_text(self.native.grub(keep, mount, legacy, DECLARED_ARGS))
            policy = mount / 'policy.json'; policy.write_text('{}')
            link = mount / 'apk-cache'; link.symlink_to(keep / 'cache')
            real = Path.resolve
            resolve = lambda path, *a: real(link) if str(path) == '/etc/apk/cache' else real(path, *a)
            accepted = {'generation': str(keep), 'bundle': {'linux_args': DECLARED_ARGS}}
            with patch.object(self.native, 'POLICY', policy), patch.object(Path, 'resolve', resolve):
                self.native.rearm(mount, accepted, operation)
                text = config.read_text()
                self.assertNotRegex(text, r'[ =]/boot/')
                recovery = text[text.index('menuentry "Recovery: '):]
                self.assertIn('/klokast-dom0/' + running + '/boot/modloop-lts', recovery)
                self.assertIn('init=/bin/sh', recovery)
                self.assertIn('apkovl=' + str(mount) + '/klokast-dom0-recovery/' + operation + '/overlay.tar.gz', recovery)
                # The candidate's Recovery entry is then the running generation.
                self.assertEqual(self.native.recovery_entry(text, operation, mount), recovery)
                self.native.reclaim(mount, accepted, operation)
                self.assertEqual(sorted(p.name for p in mount.iterdir()),
                                 ['apk-cache', 'boot', 'klokast-dom0', 'klokast-dom0-recovery', 'policy.json'])
                self.assertEqual(sorted(p.name for p in (mount / 'boot').iterdir()), ['grub'])
                self.assertEqual(sorted(p.name for p in keep.parent.iterdir()), [running, 'notes'])
                self.assertEqual([p.name for p in (mount / 'klokast-dom0-recovery').iterdir()], [operation])
                with self.assertRaisesRegex(RuntimeError, 'explicit recovery'):
                    self.native.reclaim(mount, accepted, 'e' * 24)
                config.write_text(self.native.grub(mount / 'klokast-dom0' / ('b' * 24), mount, '',
                                                   DECLARED_ARGS))
                with self.assertRaisesRegex(RuntimeError, 'does not boot the accepted'):
                    self.native.rearm(mount, accepted, operation)
                link.unlink(); link.symlink_to(mount / 'boot')
                with self.assertRaisesRegex(RuntimeError, 'explicit recovery'):
                    self.native.reclaim(mount, accepted, operation)

    def trial(self, mount):
        old, new, operation = mount / 'klokast-dom0' / ('a' * 24), mount / 'klokast-dom0' / ('b' * 24), 'c' * 24
        before = self.native.grub(old, mount, self.native.recovery_entry(
            self.native.grub(old, mount, '', DECLARED_ARGS), 'd' * 24, mount), DECLARED_ARGS)
        record = {'operation': operation, 'image': 'b' * 24, 'generation': str(new), 'boot_before': 'old',
                  'trial': True, 'tailscale_id': 'node', 'box': 'boxa', 'bundle': {'linux_args': DECLARED_ARGS}}
        return before, record, self.native.trial_grub(new, mount, before, operation, DECLARED_ARGS)

    @staticmethod
    def cmdline(config, title):
        entry = config[config.index('menuentry "' + title):]
        line = next(line for line in entry.splitlines() if 'vmlinuz-lts' in line)
        return line.split(None, 2)[2]

    def test_trial_boot_is_one_time_and_the_accepted_generation_stays_default(self):
        mount = Path('/media/disk')
        before, record, config = self.trial(mount)
        entries = re.findall(r'(?m)^menuentry "([^"]+)"', config)
        self.assertEqual(entries, ['Alpine Linux (Xen, from RAM)', 'Trial: Alpine Linux (Xen, from RAM)',
                                   'Recovery: Alpine Linux (Xen, from RAM)'])
        header = config[:config.index('menuentry')]
        self.assertIn('set default=0\n', header)
        self.assertIn('set default=1\n    set next_entry=\n    save_env --file ${prefix}/grubenv next_entry', header)
        accepted, candidate = self.cmdline(config, entries[0]), self.cmdline(config, entries[1])
        self.assertIn('/klokast-dom0/' + 'a' * 24 + '/boot/modloop-lts', accepted)
        self.assertIn('apkovl=/media/disk/klokast-dom0-recovery/' + 'c' * 24 + '/overlay.tar.gz', accepted.split())
        self.assertNotIn('init=', accepted)
        self.assertIn('/klokast-dom0/' + 'b' * 24 + '/boot/modloop-lts', candidate)
        self.assertNotIn('apkovl=', candidate)
        self.assertIn('init=/bin/sh', self.cmdline(config, entries[2]))
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(self.native, 'POLICY', Path(directory) / 'policy.json'):
            self.native.save(self.native.POLICY, {'generation': str(mount / 'klokast-dom0' / ('a' * 24))})
            self.assertTrue(self.native.fallback(record, accepted))
            self.assertFalse(self.native.fallback(record, candidate))
            self.assertFalse(self.native.fallback(record, self.cmdline(config, entries[2])))
            # The candidate overlay names the new generation.
            self.native.save(self.native.POLICY, {'generation': record['generation']})
            self.assertFalse(self.native.fallback(record, accepted))

    def test_grub_environment_is_one_exact_block(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = Path(directory); (mount / 'boot/grub').mkdir(parents=True)
            self.native.grubenv(mount, [('next_entry', 'trial')])
            block = (mount / 'boot/grub/grubenv').read_bytes()
            self.assertEqual(len(block), 1024)
            self.assertTrue(block.startswith(b'# GRUB Environment Block\n'))
            self.assertTrue(self.native.trial_pending(mount))
            # GRUB save_env leaves an empty value after the trial starts.
            (mount / 'boot/grub/grubenv').write_bytes(block.replace(b'next_entry=trial\n', b'next_entry=\n#####'))
            self.assertFalse(self.native.trial_pending(mount))
            with self.assertRaises(RuntimeError):
                self.native.grubenv(mount, [('next_entry', 'x' * 1024)])
            self.assertEqual(sorted(p.name for p in (mount / 'boot/grub').iterdir()), ['grubenv'])

    def test_reboot_refuses_a_changed_trial_selection_before_guests_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = Path(directory); (mount / 'boot/grub').mkdir(parents=True)
            before, record, config = self.trial(mount)
            recovery = Path(directory) / 'base/operations' / record['operation']; recovery.mkdir(parents=True)
            (recovery / 'before-grub.cfg').write_text(before)
            (mount / 'boot/grub/grub.cfg').write_text(before)
            with patch.object(self.native, 'BASE', Path(directory) / 'base'), \
                    patch.object(self.native, 'media', return_value=mount), \
                    patch.object(self.native, 'boot_id', return_value='old'), \
                    patch.object(self.native, 'run') as run, \
                    patch.object(self.native.subprocess, 'Popen') as start:
                with self.assertRaisesRegex(RuntimeError, 'trial selection'):
                    self.native.reboot(dict(record, state='selected'))
                run.assert_not_called(); start.assert_not_called()
                (mount / 'boot/grub/grub.cfg').write_text(config)
                with patch.object(self.native, 'clean'), patch.object(self.native, 'domains', side_effect=[{}, {}]), \
                        patch.object(self.native, 'save'):
                    self.native.reboot(dict(record, state='selected', domains={}))
                self.assertTrue(self.native.trial_pending(mount))
                start.assert_called_once()

    def test_only_the_trial_entry_carries_the_trial_word(self):
        before, record, config = self.trial(Path('/media/disk'))
        word = self.native.TRIAL_WORD + record['operation']
        self.assertIn(word, self.cmdline(config, 'Trial').split())
        for title in ('Alpine', 'Recovery'):
            self.assertNotIn(self.native.TRIAL_WORD, self.cmdline(config, title))
        accepted = self.native.grub(Path(record['generation']), Path('/media/disk'), '', DECLARED_ARGS)
        self.assertNotIn(self.native.TRIAL_WORD, accepted)

    def test_trial_guard_arms_only_a_trial_boot_with_the_declared_timeout(self):
        text = self.native.TRIAL_GUARD_TEXT
        self.assertIn('klokast.trial=*)', text)
        self.assertIn('[ -n "$trial" ] || return 0', text)
        self.assertIn('modprobe xen_wdt timeout=%d nowayout=0' % self.native.TRIAL_SECONDS, text)
        self.assertIn('[ "$timeout" != %d ]' % self.native.TRIAL_SECONDS, text)
        self.assertNotIn('[[', text)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / 'etc/init.d').mkdir(parents=True)
            with patch.object(self.native, 'run') as run:
                self.native.install_trial_guard(root)
            service = root / self.native.TRIAL_GUARD
            self.assertEqual(service.read_text(), text)
            self.assertEqual(service.stat().st_mode & 0o777, 0o755)
            self.assertEqual([call.args[0] for call in run.call_args_list],
                             [['lbu', 'include', str(service)], ['rc-update', 'add', service.name, 'sysinit']])

    def test_an_abort_before_the_reboot_restores_the_earlier_trial_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'root'; (root / 'etc/init.d').mkdir(parents=True)
            recovery = Path(directory) / 'recovery'; recovery.mkdir()
            guard = root / self.native.TRIAL_GUARD
            guard.write_text('new guard')
            with patch.object(self.native, 'run') as run:
                self.native.restore_trial_guard(recovery, root)
            self.assertFalse(guard.exists())
            run.assert_not_called()
            (recovery / 'trial-guard-before').write_text('earlier guard')
            with patch.object(self.native, 'run') as run:
                self.native.restore_trial_guard(recovery, root)
            self.assertEqual(guard.read_text(), 'earlier guard')
            run.assert_called_once_with(['rc-update', 'add', guard.name, 'sysinit'])

    def test_acceptance_stops_the_xen_watchdog_of_the_trial(self):
        with tempfile.TemporaryDirectory() as directory:
            watchdogs = Path(directory) / 'class'; device = watchdogs / 'watchdog1'; device.mkdir(parents=True)
            (device / 'identity').write_text('xen_wdt\n'); (device / 'state').write_text('active\n')
            state = Path(directory) / 'guard'; state.write_text('armed /dev/watchdog1 3600\n')
            written = []

            class Device(io.BytesIO):
                def close(self):
                    written.append(self.getvalue())
                    if self.getvalue().endswith(b'V'):
                        (device / 'state').write_text('inactive\n')
                    super().close()

            with patch.object(self.native, 'WATCHDOGS', watchdogs), \
                    patch.object(self.native, 'TRIAL_GUARD_STATE', state), \
                    patch.object(self.native, 'open', create=True, side_effect=lambda *a, **k: Device()) as opened:
                self.assertIsNone(self.native.disarm_trial_guard())
                opened.assert_called_once_with(Path('/dev/watchdog1'), 'wb', buffering=0)
                self.assertEqual(written, [b'V'])
                self.assertEqual(state.read_text(), 'disarmed /dev/watchdog1\n')
                # A resumed acceptance finds the watchdog stopped and writes nothing.
                self.assertIsNone(self.native.disarm_trial_guard())
                opened.assert_called_once()
                state.write_text('failed: modprobe xen_wdt: not found\n')
                self.assertIn('modprobe xen_wdt: not found', self.native.disarm_trial_guard())
                state.write_text('armed /dev/watchdog1 3600\n'); (device / 'state').write_text('active\n')
                (device / 'identity').write_text('iTCO_wdt\n')
                with self.assertRaisesRegex(RuntimeError, 'iTCO_wdt, not xen_wdt'):
                    self.native.disarm_trial_guard()
                state.write_text('armed /tmp/x 3600\n')
                with self.assertRaisesRegex(RuntimeError, 'invalid trial guard state'):
                    self.native.disarm_trial_guard()

    def test_a_returned_candidate_is_not_tried_again_with_the_same_code(self):
        bundle = {'packages': {'xen': '4.22.1-r0'}, 'kernel_release': '7.3.8-0-lts', 'tailscale': {'version': '1'},
                  'linux_args': DECLARED_ARGS}
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            self.native.save(base / 'operations' / ('c' * 24) / 'record.json',
                             {'state': 'rolled-back', 'commit': 'f' * 40, 'bundle': bundle})
            self.native.save(base / 'operations' / ('d' * 24) / 'record.json',
                             {'state': 'accepted', 'commit': '1' * 40, 'bundle': bundle})
            with patch.object(self.native, 'BASE', base):
                self.assertEqual(self.native.returned_before(bundle, 'f' * 40), 'c' * 24)
                self.assertIsNone(self.native.returned_before(bundle, '1' * 40))
                self.assertIsNone(self.native.returned_before(dict(bundle, kernel_release='7.3.9-0-lts'), 'f' * 40))

    def test_preparation_names_each_unfinished_vm_update(self):
        # A trial boot must write no VM journal record that the accepted engine reads after a return.
        loader = SourceFileLoader('vm_native_test', str(ROOT / 'ansible/roles/vm-update-recovery/files/vm_update_native.py'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        vm_native = importlib.util.module_from_spec(spec); loader.exec_module(vm_native)
        self.assertLessEqual(set(self.native.VM_FINISHED), vm_native.TERMINAL)
        with tempfile.TemporaryDirectory() as directory:
            vm = Path(directory)
            for operation, stage in (('b' * 24, 'complete'), ('c' * 24, 'booted'), ('d' * 24, 'recovery-failed')):
                self.native.save(vm / 'operations' / operation / 'journal.json', {'stage': stage})
            with patch.object(self.native, 'VM_UPDATES', vm):
                self.assertEqual(self.native.unfinished_vm_updates(),
                                 ['operation ' + 'c' * 24 + ' stage booted',
                                  'operation ' + 'd' * 24 + ' stage recovery-failed'])

    def test_fallback_boot_rolls_back_without_reapplying_the_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = Path(directory) / 'esp'; (mount / 'boot/grub').mkdir(parents=True)
            before, record, config = self.trial(mount)
            base = Path(directory) / 'base'; recovery = base / 'operations' / record['operation']
            recovery.mkdir(parents=True)
            (recovery / 'before-grub.cfg').write_text(before)
            (recovery / 'before.apkovl.tar.gz').write_bytes(b'accepted overlay')
            (mount / 'boot/grub/grub.cfg').write_text(config)
            (mount / 'boxa-dom0.apkovl.tar.gz').write_bytes(b'candidate overlay')
            self.native.save(base / 'pending.json', record)
            # The candidate is the previous image: its EFI generation goes, its bundle stays.
            self.native.save(base / 'accepted.json', {'image': 'a' * 24, 'previous_image': 'b' * 24})
            candidate = Path(record['generation']); (candidate / 'boot').mkdir(parents=True)
            builds = Path(directory) / 'builds'
            for image in ('a' * 24, 'b' * 24, 'e' * 24):
                (builds / image).mkdir(parents=True); (builds / image / 'bundle.tar').write_bytes(b'bundle')
            policy = Path(directory) / 'policy.json'
            self.native.save(policy, {'generation': str(mount / 'klokast-dom0' / ('a' * 24))})
            proc = Path(directory) / 'cmdline'; proc.write_text(self.cmdline(config, 'Alpine'))
            real = Path.read_text
            text = lambda path, *a, **k: real(proc) if str(path) == '/proc/cmdline' else real(path, *a, **k)
            with patch.object(self.native, 'BASE', base), patch.object(self.native, 'POLICY', policy), \
                    patch.object(self.native, 'BUILDS', builds), \
                    patch.object(self.native, 'media', return_value=mount), \
                    patch.object(self.native, 'boot_id', return_value='new'), \
                    patch.object(self.native, 'identity', return_value='node'), \
                    patch.object(self.native, 'commit_boot_outputs') as commit, \
                    patch.object(Path, 'read_text', text):
                self.assertEqual(self.native.verify(dict(record, state='rebooting'))['state'], 'fallback')
                with self.assertRaisesRegex(RuntimeError, 'trial boot did not complete'):
                    self.native.accept(dict(record, state='rebooting'))
                result = self.native.abort(dict(record, state='rebooting'))
                self.assertEqual(result['state'], 'rolled-back')
                self.assertNotIn('bundle_warning', result)
                commit.assert_called_once()
            # Only the accepted image and the image that it replaced stay (R-KEEP-LAST).
            self.assertFalse(candidate.exists())
            self.assertEqual(sorted(p.name for p in builds.iterdir() if (p / 'bundle.tar').exists()),
                             ['a' * 24, 'b' * 24])
            self.assertEqual((mount / 'boot/grub/grub.cfg').read_text(), before)
            self.assertEqual((mount / 'boxa-dom0.apkovl.tar.gz').read_bytes(), b'accepted overlay')
            self.assertFalse((base / 'pending.json').exists())
            self.assertEqual(self.native.read(recovery / 'record.json')['state'], 'rolled-back')

    def test_accept_makes_the_trial_generation_the_default(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = Path(directory); (mount / 'boot/grub').mkdir(parents=True)
            before, record, config = self.trial(mount)
            recovery = Path(directory) / 'base/operations' / record['operation']; recovery.mkdir(parents=True)
            (recovery / 'before-grub.cfg').write_text(before)
            (mount / 'boot/grub/grub.cfg').write_text(config)
            with patch.object(self.native, 'BASE', Path(directory) / 'base'), \
                    patch.object(self.native, 'media', return_value=mount), \
                    patch.object(self.native, 'verify', side_effect=lambda value: dict(value, state='boot-verified')):
                self.native.save(self.native.BASE / 'pending.json', record)
                self.assertEqual(self.native.accept(dict(record, state='rebooting'))['state'], 'accepted')
            value = (mount / 'boot/grub/grub.cfg').read_text()
            self.assertTrue(value.startswith('set timeout=5\nset default=0\nmenuentry "Alpine'))
            self.assertIn('/klokast-dom0/' + 'b' * 24 + '/boot/modloop-lts', value[:value.index('Recovery:')])
            self.assertFalse(self.native.trial_pending(mount))

    def test_accept_records_the_image_update_once_and_a_reboot_test_never_does(self):
        bundle = {'packages': {'openssl': '3.5.9-r0'}}
        accepted = {'operation': 'a' * 24, 'image': 'a' * 24, 'box': 'boxa', 'bundle': bundle}
        current = {'operation': 'b' * 24, 'image': 'b' * 24, 'box': 'boxa', 'commit': '1' * 40, 'state': 'boot-verified',
                   'bundle': {'packages': {'openssl': '3.5.9-r1'}, 'tailscale': {'version': '1.104.7'}}}
        with tempfile.TemporaryDirectory() as directory:
            base, root = Path(directory) / 'base', Path(directory) / 'history'
            with patch.object(self.native, 'BASE', base), patch.object(self.native, 'verify', side_effect=dict):
                self.native.save(base / 'accepted.json', accepted)
                self.native.save(base / 'pending.json', current)
                source = (ROOT / 'ansible/lib/update_history.py').read_text()
                (base / ('history-' + 'b' * 24 + '.py')).write_text(
                    source.replace("Path('/mnt/dom0_data/klokast-update-history')", 'Path(%r)' % str(root)))
                self.assertNotIn('history_warning', self.native.accept(dict(current)))
                row, = [json.loads(line) for line in (root / 'boxa-dom0.jsonl').read_text().splitlines()]
                self.assertEqual((row['kind'], row['image']), ('image', {'from': 'a' * 24, 'to': 'b' * 24}))
                self.assertEqual(row['packages'], {'added': {'tailscale': '1.104.7'}, 'removed': {},
                                                   'changed': {'openssl': ['3.5.9-r0', '3.5.9-r1']}})
                # A crash after the acceptance repeats the step; the entry exists.
                self.native.save(base / 'pending.json', current)
                self.assertNotIn('history_warning', self.native.accept(dict(current)))
                self.native.save(base / 'pending.json', current)
                self.native.accept(dict(current, operation='c' * 24, reboot_test=True))
                self.assertEqual(len((root / 'boxa-dom0.jsonl').read_text().splitlines()), 1)
                # Without the staged module the update is accepted with a warning.
                self.native.save(base / 'pending.json', current)
                value = self.native.accept(dict(current, operation='d' * 24))
                self.assertEqual(value['state'], 'accepted')
                self.assertIn('was not written', value['history_warning'])
                self.assertNotIn('history_warning', self.native.read(base / 'accepted.json'))

    def builds(self, root):
        builds = root / 'builds'
        def build(name, files, stage='cleaned'):
            work = builds / name; work.mkdir(parents=True)
            for item in files: (work / item).write_bytes(b'large ' + item.encode())
            (work / 'build-result.json').write_text('{}')
            if stage: self.native.save(work / 'lifecycle.json', {'stage': stage})
            return work
        return builds, build

    def test_acceptance_keeps_the_bundles_of_the_accepted_and_the_replaced_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); base = root / 'base'
            builds, build = self.builds(root)
            for name in ('a' * 24, 'b' * 24, 'c' * 24): build(name, ['bundle.tar'])
            failed = build('d' * 24, ['capsule.tar', 'bootstrap-kernel', 'bootstrap-initramfs'], stage=None)
            running = build('e' * 24, ['bundle.tar', 'capsule.tar'], stage='allocated')
            with patch.object(self.native, 'BASE', base), patch.object(self.native, 'BUILDS', builds), \
                    patch.object(self.native, 'verify', side_effect=dict), \
                    patch.object(self.native, 'record_history', return_value=None):
                self.native.save(base / 'accepted.json', {'operation': 'a' * 24, 'image': 'a' * 24, 'box': 'boxa'})
                current = {'operation': 'b' * 24, 'image': 'b' * 24, 'box': 'boxa', 'state': 'boot-verified'}
                self.native.save(base / 'pending.json', current)
                value = self.native.accept(dict(current))
                self.assertEqual(value['previous_image'], 'a' * 24)
                self.assertEqual(value['bundle_cleanup']['kept'], ['a' * 24, 'b' * 24])
                self.assertEqual(sorted(value['bundle_cleanup']['removed']),
                                 ['c' * 24 + '/bundle.tar'] + [d + '/' + n for d in ['d' * 24] for n in
                                  ('bootstrap-initramfs', 'bootstrap-kernel', 'capsule.tar')])
                self.assertIn('e' * 24 + ': the build has not released its resources', value['bundle_warning'])
                self.assertTrue((running / 'bundle.tar').exists())
                self.assertEqual(sorted(p.name for p in failed.iterdir()), ['build-result.json'])
                self.assertTrue((builds / ('c' * 24) / 'build-result.json').exists())
                # A repeated acceptance and a later reboot test keep the same rollback bundle.
                for repeat in (dict(current), dict(current, operation='f' * 24, reboot_test=True)):
                    self.native.save(base / 'pending.json', repeat)
                    self.assertEqual(self.native.accept(repeat)['previous_image'], 'a' * 24)
                    self.assertTrue((builds / ('a' * 24) / 'bundle.tar').exists())

    def test_acceptance_under_the_operation_locks_of_main_removes_the_unused_bundles(self):
        # main() holds the build lock for each action. The cleanup must not lock it a
        # second time: that lock conflicts with the first one in the same process.
        import contextlib
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); base = root / 'base'
            for name in ('klokast-vm-updates', 'klokast-vm-templates'): (root / name).mkdir()
            builds, build = self.builds(root)
            old = build('c' * 24, ['bundle.tar'])
            with contextlib.ExitStack() as stack, patch.object(self.native, 'BASE', base), \
                    patch.object(self.native, 'BUILDS', builds), \
                    patch.object(self.native, 'verify', side_effect=dict), \
                    patch.object(self.native, 'record_history', return_value=None):
                self.native.hold_locks(stack)
                current = {'operation': 'b' * 24, 'image': 'b' * 24, 'box': 'boxa', 'state': 'boot-verified'}
                self.native.save(base / 'pending.json', current)
                value = self.native.accept(dict(current))
            self.assertEqual(value['state'], 'accepted')
            self.assertNotIn('bundle_warning', value)
            self.assertEqual(value['bundle_cleanup']['removed'], ['c' * 24 + '/bundle.tar'])
            self.assertFalse((old / 'bundle.tar').exists())
            self.assertEqual(self.native.read(base / 'accepted.json')['image'], 'b' * 24)

    def test_controller_records_the_rollback_after_a_fallback_boot(self):
        operation = 'c' * 24
        pending = {'operation': operation, 'state': 'rebooting', 'trial': True}
        results = {'status': {'pending': pending}, 'select': pending, 'reboot': {'state': 'started'},
                   'verify': {'state': 'fallback', 'image': 'b' * 24}, 'abort': {'state': 'rolled-back'}}
        actions = []
        def step(box, op, action, directory, *a):
            actions.append(action); return results[action]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(dom0_updates, 'STATE', Path(directory)), \
                patch.object(dom0_updates, 'authority', return_value={'instance': {'airunners': []}}), \
                patch.object(dom0_updates, 'step', side_effect=step), \
                patch.object(dom0_updates, 'reconcile_guests', side_effect=lambda *a: actions.append('start-guests') or ([], set())), \
                patch.object(dom0_updates, 'health') as health:
            with self.assertRaisesRegex(RuntimeError, 'runs its accepted generation again'):
                dom0_updates.execute('boxa', resume=operation, lock_held=True)
        # A rollback also starts the declared guests before the health check.
        self.assertEqual(actions, ['status', 'select', 'reboot', 'verify', 'abort', 'start-guests'])
        health.assert_called_once()

    def test_the_controller_waits_longer_than_the_trial_guard(self):
        self.assertGreater(dom0_updates.TRIAL_RETURN_SECONDS, self.native.TRIAL_SECONDS)
        self.assertGreaterEqual(dom0_updates.TRIAL_RETURN_SECONDS, dom0_updates.VERIFY_SECONDS)

    def test_a_later_run_records_the_return_of_an_earlier_trial(self):
        pending = {'operation': 'c' * 24, 'image': 'b' * 24, 'state': 'boot-verified', 'trial': True}
        results = {'status': {'pending': pending, 'fallback': True}, 'abort': {'state': 'rolled-back'}}
        actions = []
        def step(box, op, action, directory, *a):
            actions.append((action, op)); return results[action]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(dom0_updates, 'STATE', Path(directory)), \
                patch.object(dom0_updates, 'authority', return_value={'instance': {'airunners': []}}), \
                patch.object(dom0_updates, 'step', side_effect=step), \
                patch.object(dom0_updates, 'reconcile_guests', return_value=([], set())), \
                patch.object(dom0_updates, 'health') as health:
            with self.assertRaisesRegex(RuntimeError, 'image ' + 'b' * 24 + ' and runs its accepted generation again'):
                dom0_updates.execute('boxa', operation='d' * 24, lock_held=True)
        self.assertEqual(actions, [('status', 'd' * 24), ('abort', 'c' * 24)])
        health.assert_called_once()

    def test_a_trial_that_fails_after_its_boot_waits_for_its_guard_and_rolls_back(self):
        # The second cause names a booting state, as on k001 on 2026-12-16: the rollback
        # error repeats it and must still end the wait.
        for cause in ('dom0 health failed: router absent',
                      'ansible-playbook 74-dom0-update.yml failed with exit status 4: Task failed: '
                      'Timeout (12s) waiting for privilege escalation prompt:'):
            with self.subTest(cause=cause[:40]):
                self.trial_fails_after_its_boot(cause)

    def trial_fails_after_its_boot(self, cause):
        operation = 'c' * 24
        pending = {'operation': operation, 'image': 'b' * 24, 'state': 'rebooting', 'trial': True}
        statuses = iter([RuntimeError('UNREACHABLE'), {'pending': pending, 'fallback': False},
                         {'pending': pending, 'fallback': True}])
        def step(box, op, action, directory, *a, **k):
            actions.append(action)
            if action == 'status' and len(actions) > 1:
                value = next(statuses)
                if isinstance(value, Exception): raise value
                return value
            return {'status': {'pending': pending}, 'select': pending, 'reboot': {'state': 'started'},
                    'verify': {'state': 'boot-verified', 'image': 'b' * 24,
                               'trial_guard_deadline': '2026-12-15T10:00:00Z'},
                    'abort': {'state': 'rolled-back'}}[action]
        actions = []
        health = [RuntimeError(cause), None]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(dom0_updates, 'STATE', Path(directory)), \
                patch.object(dom0_updates, 'authority', return_value={'instance': {'airunners': []}}), \
                patch.object(dom0_updates, 'step', side_effect=step), \
                patch.object(dom0_updates, 'reconcile_guests', return_value=([], set())), \
                patch.object(dom0_updates, 'health', side_effect=health), \
                patch.object(dom0_updates.time, 'sleep'), \
                patch.object(dom0_updates.time, 'time', return_value=1797310000.0):
            with self.assertRaisesRegex(RuntimeError, 'did not accept the trial boot.*rolled back'):
                dom0_updates.execute('boxa', resume=operation, lock_held=True)
        self.assertEqual(actions, ['status', 'select', 'reboot', 'verify', 'status', 'status', 'status', 'abort'])

    def test_a_returned_candidate_is_skipped_with_its_operation(self):
        view = {'instance': {'airunners': []}, 'controllers': {'active': 'boxa', 'local': 'boxa'}}
        results = {'status': {'pending': None, 'accepted': {'operation': 'a' * 24}},
                   'prepare': {'state': 'returned-before', 'box': 'boxa', 'returned_operation': 'c' * 24}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(dom0_updates, 'STATE', Path(directory)), \
                patch.object(dom0_updates, 'authority', return_value=view), \
                patch.object(dom0_updates, 'step', side_effect=lambda box, op, action, *a, **k: results[action]), \
                patch.object(dom0_updates, 'selected_image', return_value={'operation_id': 'b' * 24,
                                                                           'bundle': {'sha512': 'f' * 128}}), \
                patch.object(dom0_updates.ops_replacement_inputs, 'run', return_value='e' * 40), \
                patch.object(dom0_updates, 'health'):
            result = dom0_updates.execute('boxa', image='b' * 24, lock_held=True)
        self.assertEqual(result['state'], 'skipped')
        self.assertIn('operation ' + 'c' * 24, result['reason'])
        self.assertIn('new inputs or new code', result['reason'])

    def test_a_runner_that_is_not_online_after_the_rollback_stays_closed(self):
        # The next dom0 run reopens it; a release would fail on an absent runner.
        operation = 'c' * 24
        pending = {'operation': operation, 'state': 'rebooting', 'trial': True}
        results = {'status': {'pending': pending}, 'select': pending, 'reboot': {'state': 'started'},
                   'verify': {'state': 'fallback', 'image': 'b' * 24}, 'abort': {'state': 'rolled-back'}}
        for absent, releases in ((set(), 1), ({'boxa-air'}, 0)):
            with self.subTest(absent=absent), tempfile.TemporaryDirectory() as directory, \
                    patch.object(dom0_updates, 'STATE', Path(directory)), \
                    patch.object(dom0_updates, 'authority', return_value={'instance': {'airunners': ['boxa-air']}}), \
                    patch.object(dom0_updates, 'step', side_effect=lambda box, op, action, *a: results[action]), \
                    patch.object(dom0_updates, 'reconcile_guests', return_value=([], absent)), \
                    patch.object(dom0_updates, 'health'), patch.object(dom0_updates, 'progress'), \
                    patch.object(dom0_updates.air_maintenance, 'release') as release:
                with self.assertRaisesRegex(RuntimeError, 'runs its accepted generation again'):
                    dom0_updates.execute('boxa', resume=operation, lock_held=True)
                self.assertEqual(release.call_count, releases)

    def test_bundle_linux_arguments_declare_the_visible_console(self):
        self.assertIn('console=tty1', DECLARED_ARGS.split())
        self.assertEqual(self.native.linux_args({'linux_args': DECLARED_ARGS}), DECLARED_ARGS)
        with self.assertRaisesRegex(RuntimeError, 'does not record its Linux boot arguments'):
            self.native.linux_args({})
        for value in ('', 'quiet\n}\nmenuentry "x" {', 'quiet  console=tty1', 'quiet modloop=/x',
                      'apkovl=/x', 'alpine_repo=/x', 'alpine_dev=LABEL=X', 'console=tty1;reboot'):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, 'invalid Linux boot arguments'):
                self.native.linux_args({'linux_args': value})

    def test_a_change_of_linux_arguments_is_an_image_change(self):
        accepted = {'packages': {'xen': '1-r0'}, 'kernel_release': '6.18.65-0-lts', 'tailscale': {'version': '1'},
                    'linux_args': DECLARED_ARGS}
        self.assertTrue(self.native.same_image(accepted, dict(accepted)))
        self.assertFalse(self.native.same_image(accepted, dict(accepted, linux_args=DECLARED_ARGS + ' nomodeset')))
        source = (ROOT / 'ansible/roles/dom0-update/files/dom0_update.py').read_text()
        prepare = source[source.index('def prepare('):source.index('def select(')]
        self.assertIn("linux_args(bundle)", prepare)
        self.assertIn("if same_image(accepted['bundle'], bundle):", prepare)

    def test_preparation_requires_the_exact_bundle_world(self):
        source = (ROOT / 'ansible/roles/dom0-update/files/dom0_update.py').read_text()
        prepare = source[source.index('def prepare('):source.index('def select(')]
        self.assertIn("if set(Path('/etc/apk/world').read_text().splitlines()) != set(bundle['world']):", prepare)
        self.assertNotIn('transition', prepare)
        self.assertNotIn('LEGACY_LINUX_ARGS', source)

    def test_abort_restore_replaces_a_running_binary_by_rename(self):
        with tempfile.TemporaryDirectory() as temporary:
            source, target = Path(temporary) / 'before', Path(temporary) / 'tailscaled'
            source.write_bytes(b'alpine'); source.chmod(0o755); target.write_bytes(b'upstream')
            running = target.stat().st_ino
            self.native.restore(source, target)
            self.assertEqual(target.read_bytes(), b'alpine')
            self.assertNotEqual(target.stat().st_ino, running)
            self.assertEqual(target.stat().st_mode & 0o777, 0o755)
            self.assertEqual(sorted(p.name for p in Path(temporary).iterdir()), ['before', 'tailscaled'])

    def test_failed_step_reports_the_remote_cause_and_log(self):
        import platform_update_runtime
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'prepare.log'
            with path.open('w') as log:
                log.write('fatal: [boxa-dom0]: FAILED! =>\n    msg: The command exited with a non-zero return code.\n'
                          '    stderr: |-\n        RuntimeError: EFI storage cannot hold this bundle\n')
                message = platform_update_runtime.failure(
                    ['ansible-playbook', '-i', 'hosts', ROOT / 'ansible/playbooks/74-dom0-update.yml'], 2, log)
            self.assertEqual(message, 'ansible-playbook 74-dom0-update.yml failed with exit status 2: '
                             'EFI storage cannot hold this bundle; full log on the controller: ' + str(path))
            self.assertEqual(platform_update_runtime.failure(['/usr/bin/xl'], 1, None), 'xl failed with exit status 1')

    def test_failed_step_joins_a_wrapped_ansible_message(self):
        import platform_update_runtime
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'build.log'
            with path.open('w') as log:
                log.write("fatal: [boxa-dom0]: FAILED! => \n    assertion: template_build.rc | default(1) == 0\n"
                          "    msg: 'Candidate construction failed on boxa-dom0: vm-template-build-dom0: RuntimeError:\n"
                          "        candidate base boot tests failed (console log vm-test-x.log): AttributeError:\n"
                          "        module ''service_finalizer'' has no attribute ''accounts''. No release was accepted.'\n"
                          "\nPLAY RECAP ****\n")
                message = platform_update_runtime.failure(
                    ['ansible-playbook', '-i', 'hosts', 'ansible/playbooks/74-platform-update-template.yml'], 2, log)
            self.assertEqual(message, 'ansible-playbook 74-platform-update-template.yml failed with exit status 2: '
                             'Candidate construction failed on boxa-dom0: vm-template-build-dom0: RuntimeError: '
                             'candidate base boot tests failed (console log vm-test-x.log): AttributeError: '
                             "module 'service_finalizer' has no attribute 'accounts'. No release was accepted.; "
                             'full log on the controller: ' + str(path))


class DeclaredGuests(unittest.TestCase):
    """After a host reboot, the job starts the declared guests, not the guests that ran before."""
    def setUp(self):
        self.native = module()

    def openrc(self, root, started=(), starting=(), failed=(), services=None):
        for state, names in (('started', started), ('starting', starting), ('failed', failed)):
            (root / 'run' / state).mkdir(parents=True, exist_ok=True)
            for name in names: (root / 'run' / state / name).touch()
        (root / 'init.d').mkdir(exist_ok=True)
        for name in self.native.RECOVERY_SERVICES if services is None else services:
            (root / 'init.d' / name).touch()

    def start(self, root, names, running, create=None):
        real = Path
        def path(*parts):
            text = str(real(*parts))
            for prefix, target in (('/etc/init.d', root / 'init.d'), ('/etc/xen', root / 'xen')):
                if text == prefix or text.startswith(prefix + '/'): return real(str(target) + text[len(prefix):])
            return real(*parts)
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            code, stderr = (create or {}).get(argv[-1].rsplit('/', 1)[-1][:-4], (0, ''))
            return subprocess_result(code, stderr)
        with patch.object(self.native, 'OPENRC', root / 'run'), patch.object(self.native, 'Path', side_effect=path), \
                patch.object(self.native, 'domains', return_value={name: 'uuid' for name in running}), \
                patch.object(self.native.subprocess, 'run', side_effect=run):
            return self.native.start_guests(names), calls

    def test_no_guest_starts_before_the_recovery_services_and_the_autostart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.openrc(root)
            result, calls = self.start(root, ['air'], [])
            self.assertEqual(result, {'state': 'waiting', 'reason': 'klokast-vm-update-recovery has not started'})
            self.openrc(root, started=['klokast-vm-update-recovery'], starting=['xendomains'])
            result, calls = self.start(root, ['air'], [])
            self.assertEqual(result['reason'], 'xendomains has not finished the boot autostart')
            self.assertEqual(calls, [])

    def test_only_declared_guests_that_do_not_run_are_started(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.openrc(root, started=['xendomains', *self.native.RECOVERY_SERVICES])
            (root / 'xen').mkdir()
            for name in ('air', 'print', 'exit'): (root / 'xen' / (name + '.cfg')).touch()
            result, calls = self.start(root, ['air', 'exit', 'ops', 'print'], ['air', 'old'],
                                       create={'exit': (1, 'libxl: error: no memory')})
        # A guest that runs is not started again, and an undeclared guest is not touched.
        self.assertEqual([c[-1].rsplit('/', 1)[-1] for c in calls], ['exit.cfg', 'print.cfg'])
        self.assertEqual(result['started'], ['print'])
        self.assertEqual(result['failed'], {'exit': 'libxl: error: no memory',
                                            'ops': 'no Xen definition ' + str(root / 'xen/ops.cfg')})

    def test_a_failed_autostart_does_not_block_the_declared_guests(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.openrc(root, started=self.native.RECOVERY_SERVICES, failed=['xendomains'])
            (root / 'xen').mkdir(); (root / 'xen' / 'air.cfg').touch()
            result, _calls = self.start(root, ['air'], [])
        self.assertEqual((result['state'], result['started']), ('done', ['air']))
        self.assertEqual(result['autostart'], [])

    def test_host_verification_no_longer_compares_the_guests_of_the_old_boot(self):
        source = (ROOT / 'ansible/roles/dom0-update/files/dom0_update.py').read_text()
        verify = source[source.index('def verify('):source.index('def check_overlay(')]
        self.assertNotIn('domains()', verify)
        with patch.object(self.native, 'identity', return_value='node'), \
                patch.object(self.native, 'domains', side_effect=AssertionError('guests are not compared')), \
                patch.object(self.native, 'commit_boot_outputs') as commit:
            self.native.persist_runtime({'tailscale_id': 'node', 'domains': {'old': 'uuid'}})
        commit.assert_called_once()

    def test_a_retry_without_a_pending_transaction_stages_the_current_helper(self):
        # A frozen copy from an earlier failed try made the retry run the old reboot test.
        import yaml
        tasks = yaml.safe_load((ROOT / 'ansible/playbooks/74-dom0-update.yml').read_text())[0]['tasks']
        pending = next(t for t in tasks if t['name'] == 'Inspect the pending host transaction')
        self.assertEqual(pending['ansible.builtin.stat']['path'], '/mnt/dom0_data/klokast-dom0-updates/pending.json')
        copies = [t for t in tasks if 'ansible.builtin.copy' in t and 'src' in t['ansible.builtin.copy']]
        self.assertEqual(len(copies), 3)
        # Only the helper of a pending reboot test of the same operation is staged again.
        self.assertEqual(copies[0]['ansible.builtin.copy']['force'],
                         '{{ not dom0_update_pending.stat.exists or dom0_update_pending_reboot_test }}')
        self.assertIn("dom0_update_pending_value.get('operation') == dom0_update_operation",
                      copies[0]['vars']['dom0_update_pending_reboot_test'])
        for task in copies[1:]:
            self.assertEqual(task['ansible.builtin.copy']['force'], '{{ not dom0_update_pending.stat.exists }}')
        for task in copies:
            self.assertEqual(task['when'], "dom0_update_action in ['prepare', 'status']")

    def test_selection_installs_the_vm_recovery_files_of_one_revision(self):
        # A new engine with the older native module failed boot recovery and fenced every guest.
        import yaml
        tasks = yaml.safe_load((ROOT / 'ansible/playbooks/74-dom0-update.yml').read_text())[0]['tasks']
        task = next(t for t in tasks if t['name'] == 'Stage the matching VM recovery files for persistence during selection')
        staged = {item['prefix']: item['src'] for item in task['loop']}
        self.assertEqual(staged, self.native.VM_RECOVERY_FILES)
        installed = yaml.safe_load((ROOT / 'ansible/roles/vm-update-recovery/tasks/main.yml').read_text())
        role = {'vm-update-transaction'} | set(next(t for t in installed if t['name'] ==
                                                   'Install the transaction engine and native operations')['loop'])
        self.assertEqual(set(staged.values()), role)
        for name in staged.values():
            self.assertTrue((ROOT / 'ansible/roles/vm-update-recovery/files' / name).is_file())
        source = (ROOT / 'ansible/roles/dom0-update/files/dom0_update.py').read_text()
        select = source[source.index('def select('):source.index('def verify(')]
        self.assertIn('for prefix, name in VM_RECOVERY_FILES.items():', select)
        self.assertLess(select.index('VM_RECOVERY_FILES'), select.index("run(['lbu', 'commit', '-d'])"))

    def test_an_abort_restores_the_vm_recovery_files_as_one_set(self):
        # Selection installs the set, so the abort must restore the set, not only the engine.
        source = (ROOT / 'ansible/roles/dom0-update/files/dom0_update.py').read_text()
        prepare = source[source.index('def prepare('):source.index('def select(')]
        abort = source[source.index('def abort('):source.index('def test_reboot(')]
        self.assertIn("shutil.copy2('/usr/local/sbin/' + name, recovery / ('before-vm-' + prefix + '.py'))", prepare)
        self.assertIn("restore(recovery / ('before-vm-' + prefix + '.py'), Path('/usr/local/sbin') / name)", abort)
        self.assertNotIn('vm_update_engine.py', prepare + abort)

    def test_a_held_transaction_lock_is_named_in_the_refusal(self):
        import contextlib
        import fcntl
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            for name in ('klokast-vm-updates', 'klokast-vm-templates'):
                (data / name).mkdir()
            with patch.object(self.native, 'BASE', data / 'klokast-dom0-updates'), \
                    open(data / 'klokast-vm-updates/transaction.lock', 'a') as worker:
                # The reboot worker holds this lock while it stops the guests.
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with contextlib.ExitStack() as stack, self.assertRaisesRegex(
                        RuntimeError, '^another dom0, VM or image build operation holds .*/klokast-vm-updates/transaction.lock$'):
                    self.native.hold_locks(stack)
                self.assertTrue(dom0_updates.booting(UpdateError(
                    'failed with exit status 2: another dom0, VM or image build operation holds ' + worker.name)))
                fcntl.flock(worker, fcntl.LOCK_UN)
                with contextlib.ExitStack() as stack:
                    self.native.hold_locks(stack)

    def test_the_playbook_and_the_helper_refuse_invalid_guest_names(self):
        playbook = (ROOT / 'ansible/playbooks/74-dom0-update.yml').read_text()
        self.assertIn("'start-guests'", playbook)
        self.assertIn("select('match', '^[a-z][a-z0-9-]{0,30}$')", playbook)
        for value in ('air,air', 'Air', 'air;reboot', '../ops'):
            with patch.object(sys, 'argv', ['helper', 'start-guests', '--box', 'boxa', '--operation', 'a' * 24,
                                            '--guests', value]):
                with self.assertRaisesRegex(RuntimeError, 'invalid Xen guest names'):
                    self.native.main()

    def test_declared_guests_are_the_platform_roles_and_the_app_vms_of_the_box(self):
        import machine_status
        declared = ['boxa-air', 'boxb-air', 'boxa-dom0', 'boxa-ops', 'boxa-router']
        plan = {'app_vm_specs': [
            {'node': 'boxa', 'runtime_state': 'running', 'tailnet_hostname': 'boxa-print', 'guest_spec': {'guest_name': 'print'}},
            {'node': 'boxa', 'runtime_state': 'stopped', 'tailnet_hostname': 'boxa-exit', 'guest_spec': {'guest_name': 'exit'}},
            {'node': 'boxb', 'runtime_state': 'running', 'tailnet_hostname': 'boxb-exit', 'guest_spec': {'guest_name': 'exit'}}]}
        with patch.object(machine_status, 'machines', return_value=declared):
            guests = machine_status.declared_guests({}, plan, 'boxa')
        self.assertEqual(guests, {'router': 'boxa-router', 'air': 'boxa-air', 'ops': 'boxa-ops', 'print': 'boxa-print'})

    GUESTS = {'air': 'boxa-air', 'ops': 'boxa-ops', 'print': 'boxa-print'}

    def run_stage(self, results, online, seconds=None, held=frozenset()):
        published, actions = [], []
        def step(box, operation, action, directory, image=None, sha512=None, guests=()):
            actions.append((action, list(guests))); return results.pop(0)
        clock = iter(range(0, 100000, 60))
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(dom0_updates.machine_status, 'resource_plan', return_value={}), \
                patch.object(dom0_updates.machine_status, 'declared_guests', return_value=self.GUESTS), \
                patch.object(dom0_updates.machine_status, 'health_stopped', return_value=set(held)), \
                patch.object(dom0_updates, 'step', side_effect=step), \
                patch.object(dom0_updates, 'connected', side_effect=online), \
                patch.object(dom0_updates, 'progress', side_effect=published.append), \
                patch.object(dom0_updates, 'GUEST_SECONDS', seconds or dom0_updates.GUEST_SECONDS), \
                patch.object(dom0_updates.time, 'sleep'), \
                patch.object(dom0_updates.time, 'monotonic', side_effect=lambda: next(clock)):
            try:warnings, self.absent = dom0_updates.reconcile_guests('boxa', 'a' * 24, Path(directory), {'instance': {}}, True)
            except RuntimeError as error:return error, published, actions
            return warnings, published, actions

    def done(self, **values):
        return dict({'state': 'done', 'started': [], 'failed': {}, 'running': ['air', 'ops', 'print'],
                     'autostart': ['air', 'ops', 'print']}, **values)

    def test_the_job_reports_each_vm_as_it_comes_online(self):
        waiting = {'state': 'waiting', 'reason': 'xendomains has not finished the boot autostart'}
        online = [set(), {'boxa-air', 'k001-ops'}, {'boxa-air'}, {'boxa-air', 'boxa-ops', 'boxa-print'}]
        warnings, published, actions = self.run_stage([waiting, waiting, self.done(started=['print'])], online)
        self.assertEqual(warnings, ['The job started boxa-print, which Xen did not start at boot.'])
        self.assertEqual(actions, [('start-guests', ['air', 'ops', 'print'])] * 3)
        self.assertEqual(published, [
            'starting the VMs of boxa-dom0: boxa-air, boxa-ops, boxa-print',
            'waiting for Xen to start the VMs of boxa-dom0: xendomains has not finished the boot autostart',
            'started boxa-print, which Xen did not start at boot',
            '0 of 3 VMs of boxa-dom0 are online; waiting for boxa-air, boxa-ops, boxa-print',
            '1 of 3 VMs of boxa-dom0 are online; waiting for boxa-ops, boxa-print',
            'all 3 VMs of boxa-dom0 are online: boxa-air, boxa-ops, boxa-print'])

    def test_a_vm_that_its_health_check_stopped_stays_stopped(self):
        done = self.done(running=['air', 'ops'], autostart=['air', 'ops'])
        warnings, _published, actions = self.run_stage([done], lambda: {'boxa-air', 'boxa-ops'}, held={'print', 'exit'})
        self.assertEqual(actions, [('start-guests', ['air', 'ops'])])
        self.assertEqual(warnings, ['boxa-print stays stopped: its health check stopped it. Restart it with `kk restart boxa-print`'])

    def test_autostart_links_are_compared_with_the_declaration(self):
        done = self.done(autostart=['air', 'old', 'ops'])
        warnings, _published, _actions = self.run_stage([done], lambda: set(self.GUESTS.values()))
        self.assertEqual(warnings, [
            'Xen does not start boxa-print at boot: /etc/xen/auto/print.cfg is missing on boxa-dom0.',
            '/etc/xen/auto/old.cfg on boxa-dom0 starts the VM old at each boot, but the Platform does not declare it.'])

    def test_undeclared_vms_are_stopped_after_the_declared_vms_are_online(self):
        done = self.done(running=['air', 'old', 'ops', 'print', 'test'])
        stopped = {'state': 'done', 'stopped': ['old', 'test'], 'failed': {}}
        warnings, published, actions = self.run_stage([done, stopped], lambda: set(self.GUESTS.values()))
        self.assertEqual(actions[-1], ('stop-guests', ['old', 'test']))
        self.assertEqual(published[-2:], ['all 3 VMs of boxa-dom0 are online: boxa-air, boxa-ops, boxa-print',
                                          'stopping old, test on boxa-dom0, which the Platform does not declare'])
        self.assertEqual(warnings, ['The job stopped the VM old, test on boxa-dom0, which the Platform does not declare.'])

    def test_a_vm_that_does_not_stop_fails_the_job_without_a_forced_destroy(self):
        done = self.done(running=['air', 'old', 'ops', 'print'])
        stopped = {'state': 'done', 'stopped': [], 'failed': {'old': 'did not shut down within 4 minutes'}}
        error, _published, _actions = self.run_stage([done, stopped], lambda: set(self.GUESTS.values()))
        self.assertIn('cannot stop old (did not shut down within 4 minutes) on boxa-dom0, which the Platform does '
                      'not declare. The job never force-destroys a VM', str(error))

    def test_a_base_vm_that_does_not_come_online_fails_the_job_by_name(self):
        error, published, actions = self.run_stage([self.done(running=['air', 'old', 'ops', 'print'])],
                                                   lambda: {'boxa-air', 'boxa-print'}, seconds=180)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn('boxa-ops did not come online within 3 minutes after the reboot of boxa-dom0. '
                      'Check that it runs in xl list on boxa-dom0', str(error))
        self.assertIn('Restart job ' + 'a' * 24 + ' when they answer: kk reboot boxa-dom0', str(error))
        self.assertEqual(published[-1], '2 of 3 VMs of boxa-dom0 are online; waiting for boxa-ops')
        # Nothing is stopped while a base VM is not online.
        self.assertEqual([a for a, _ in actions], ['start-guests'])

    def test_another_vm_that_does_not_come_online_is_a_named_warning(self):
        # doc/dom0-updates.md#guest-restart-and-acceptance: only the base VMs gate the acceptance.
        stopped = {'state': 'done', 'stopped': ['old'], 'failed': {}}
        warnings, published, actions = self.run_stage([self.done(running=['air', 'old', 'ops', 'print']), stopped],
                                                      lambda: {'boxa-air', 'boxa-ops'}, seconds=180)
        self.assertEqual(warnings[0], 'boxa-print did not come online within 3 minutes after the reboot of '
                         'boxa-dom0. The update continues without it. Check that it runs in xl list on boxa-dom0, '
                         'and read its console with xl console NAME.')
        self.assertEqual(self.absent, {'boxa-print'})
        self.assertEqual(published[-2], '2 of 3 VMs of boxa-dom0 are online; waiting for boxa-print')
        self.assertEqual(actions[-1], ('stop-guests', ['old']))

    def test_a_base_vm_that_xen_cannot_start_fails_the_job_by_name(self):
        done = self.done(started=['air'], failed={'ops': 'libxl: error: no memory', 'print': 'libxl: error: no memory'})
        error, _published, _actions = self.run_stage([done], lambda: set())
        self.assertIn('Xen could not start boxa-ops (libxl: error: no memory) on boxa-dom0', str(error))
        self.assertNotIn('boxa-print', str(error))

    def test_another_vm_that_xen_cannot_start_is_a_named_warning(self):
        done = self.done(started=['air'], failed={'print': 'libxl: error: no memory'}, running=['air', 'ops'])
        warnings, published, _actions = self.run_stage([done], lambda: {'boxa-air', 'boxa-ops'})
        self.assertTrue(warnings[0].startswith('Xen could not start boxa-print on boxa-dom0: libxl: error: no memory. '
                                               'The update continues without it.'), warnings)
        self.assertEqual(self.absent, {'boxa-print'})
        self.assertEqual(published[-1], 'all 2 VMs of boxa-dom0 are online: boxa-air, boxa-ops')

    def test_a_reboot_that_never_ends_the_autostart_names_the_cause(self):
        waiting = {'state': 'waiting', 'reason': 'klokast-vm-update-recovery has not started'}
        error, _published, _actions = self.run_stage([waiting] * 10, lambda: set(), seconds=180)
        self.assertIn('Xen did not start the VMs of boxa-dom0 within 3 minutes: klokast-vm-update-recovery '
                      'has not started. Inspect the host console.', str(error))

    def test_the_helper_stops_only_the_named_running_guests_cleanly(self):
        calls = []
        states = iter([{'old': 'u', 'gone': 'u', 'air': 'u'}, {'old': 'u', 'bad': 'u'}, {'old': 'u'}, {}, {}, {}])
        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess_result(1 if argv[-1] == 'bad' else 0, 'cannot shut down' if argv[-1] == 'bad' else '')
        with patch.object(self.native, 'domains', side_effect=lambda: next(states)), \
                patch.object(self.native.subprocess, 'run', side_effect=run), patch.object(self.native.time, 'sleep'):
            result = self.native.stop_guests(['old', 'bad', 'missing'])
        self.assertEqual(calls, [['xl', 'shutdown', 'old']])
        self.assertEqual(result, {'state': 'done', 'stopped': ['old'], 'failed': {}})
        source = (ROOT / 'ansible/roles/dom0-update/files/dom0_update.py').read_text()
        stop = source[source.index('def stop_guests('):source.index('def accept(')]
        self.assertNotIn('destroy', stop.split('"""')[2])

    def test_the_helper_reports_a_guest_that_does_not_shut_down(self):
        clock = iter([0, 0, 300, 300])
        with patch.object(self.native, 'domains', return_value={'old': 'u'}), \
                patch.object(self.native.subprocess, 'run', return_value=subprocess_result(0, '')), \
                patch.object(self.native.time, 'sleep'), \
                patch.object(self.native.time, 'monotonic', side_effect=lambda: next(clock)):
            result = self.native.stop_guests(['old'])
        self.assertEqual(result['failed'], {'old': 'did not shut down within 4 minutes'})


def subprocess_result(code, stderr):
    import subprocess
    return subprocess.CompletedProcess([], code, '', stderr)


if __name__ == '__main__': unittest.main()
