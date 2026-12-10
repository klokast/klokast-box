#!/usr/bin/env python3
import copy
import datetime as dt
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import tarfile
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "ansible/lib"))
import platform_updates as u
import platform_update_metadata as m

NOW = dt.datetime(2026, 9, 17, 2, 0, tzinfo=dt.timezone.utc)


def load_cli(name):
    loader = SourceFileLoader("platform_update_cli", str(REPO / "ansible/lib" / (name + ".py")))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class EvidenceTests(unittest.TestCase):
    def test_command_selects_repository_ansible_configuration(self):
        cli = load_cli('platform_update_runtime')
        for inherited in ({}, {'ANSIBLE_CONFIG': '/unrelated/ansible.cfg'}):
            with self.subTest(inherited=inherited), patch.dict(cli.os.environ, inherited, clear=True):
                selected = cli.command([sys.executable, '-c',
                    'import os; print(os.environ["ANSIBLE_CONFIG"])'])
                self.assertEqual(selected.strip(), str(REPO / 'ansible/ansible.cfg'))

    def test_adjacent_branch_selection_ignores_expired_source_and_skips_no_branch(self):
        releases = {'release_branches': [
            {'rel_branch': 'v3.23', 'git_branch': '3.23-stable',
             'branch_date': '2025-12-03', 'eol_date': '2027-11-01',
             'arches': ['x86_64'], 'repos': [{'name': 'main'},
                                              {'name': 'community', 'eol_date': '2026-05-01'}],
             'releases': [{'version': '3.23.6', 'date': '2026-09-17'}]},
            {'rel_branch': 'v3.24', 'git_branch': '3.24-stable',
             'branch_date': '2026-06-09', 'eol_date': '2028-06-01',
             'arches': ['x86_64'], 'repos': [{'name': 'main'},
                                              {'name': 'community', 'eol_date': '2026-11-01'}],
             'releases': [{'version': '3.24.0', 'date': '2026-06-09'}, {'version': '3.24.2', 'date': '2026-09-17'}]}]}
        self.assertEqual(m.adjacent_stable_branch('v3.23', releases, NOW), 'v3.24')
        self.assertEqual(m.supported_stable_branch('v3.24', releases, NOW), 'v3.24')
        self.assertIsNone(m.adjacent_stable_branch('v3.21', releases, NOW))
        changed = copy.deepcopy(releases)
        changed['release_branches'][1]['repos'][1]['eol_date'] = '2026-05-01'
        self.assertIsNone(m.adjacent_stable_branch('v3.23', changed, NOW))
        self.assertIsNone(m.supported_stable_branch('v3.24', changed, NOW))
        changed = copy.deepcopy(releases)
        changed['release_branches'][1]['arches'] = ['aarch64']
        self.assertIsNone(m.adjacent_stable_branch('v3.23', changed, NOW))
        changed = copy.deepcopy(releases)
        changed['release_branches'].append(changed['release_branches'][1])
        self.assertIsNone(m.adjacent_stable_branch('v3.23', changed, NOW))


class MetadataErrorTests(unittest.TestCase):
    def test_a_failed_metadata_read_names_the_url_and_the_native_error(self):
        opener = type('Opener', (), {'open': lambda self, url, timeout: (_ for _ in ()).throw(
            OSError('[Errno -3] Temporary failure in name resolution'))})()
        with patch.object(m.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaisesRegex(u.UpdateError, 'from https://example.invalid/releases.json: '
                                        'OSError: .Errno -3. Temporary failure in name resolution'):
                m.read_json('https://example.invalid/releases.json')


class MirrorBranchTests(unittest.TestCase):
    """The stable branch comes from the selected mirror of the box, not from an official site."""
    def read(self, body):
        response = type('Response', (), {'__enter__': lambda self: self, '__exit__': lambda self, *a: None,
                                          'read': lambda self, limit: body})()
        opener = type('Opener', (), {'open': lambda self, url, timeout: response})()
        with patch.object(m.alpine_mirrors, 'read', return_value={'primary': 'https://mirrors.ustc.edu.cn/alpine'}), \
                patch.object(m.urllib.request, 'build_opener', return_value=opener):
            return m.mirror_stable_branch()

    def test_the_branch_comes_from_the_release_record_of_the_mirror(self):
        body = b'---\n-\n  branch: v3.25\n  version: 3.25.0\n-\n  branch: v3.25\n  version: 3.25.0\n'
        branch, checksum = self.read(body)
        self.assertEqual(branch, 'v3.25'); self.assertEqual(len(checksum), 128)
        for body, message in ((b'-\n  branch: v3.25\n-\n  branch: v3.24\n', 'one stable branch: v3.24, v3.25'),
                              (b'-\n  branch: edge\n', 'one stable branch: edge'),
                              (b'{a: [', 'not valid YAML')):
            with self.subTest(message=message), self.assertRaisesRegex(u.UpdateError, message):
                self.read(body)


class SafetyRulesTests(unittest.TestCase):
    def test_dependencies_are_closed_acyclic_and_independent(self):
        graph = {v:[] for v in ("controller", "dom0", "dns", "artifacts", "recovery")}
        u.check_dependencies("boxa-ops", graph)
        for edge in ("boxa-ops", "missing", "artifacts"):
            bad = copy.deepcopy(graph); bad["artifacts"] = [edge]
            with self.assertRaises(u.UpdateError): u.check_dependencies("boxa-ops", bad)
        bad = copy.deepcopy(graph); bad["dns"]=["controller"]; bad["controller"]=["dns"]
        with self.assertRaises(u.UpdateError): u.check_dependencies("boxa-ops", bad)

    def test_failure_at_every_stage_preserves_post_acceptance_writes(self):
        for stage in u.STAGES:
            action = u.recovery_action({"stage":stage})
            if u.STAGES.index(stage) >= u.STAGES.index("accepted"):
                self.assertEqual(action, "preserve-production-data")
            elif stage == "stopped":
                self.assertEqual(action, "restart-recorded-old-release")
            elif u.STAGES.index(stage) >= u.STAGES.index("checkpointed"):
                self.assertEqual(action, "restore-recorded-checkpoint-and-old-release")
        with self.assertRaises(u.UpdateError): u.recovery_action({"stage":"unknown"})

    def test_deadline_and_acceptance_cannot_be_bypassed(self):
        journal = {"stage":"staged", "deadline":u.timestamp(NOW + dt.timedelta(minutes=30))}
        with self.assertRaises(u.UpdateError): u.transition(journal, "booted", NOW)
        with self.assertRaises(u.UpdateError): u.transition(journal, "armed", NOW + dt.timedelta(minutes=30))
        journal["stage"]="tested"
        with self.assertRaises(u.UpdateError): u.transition(journal, "accepted", NOW)
        journal.update(checks_passed=True, checkpoint_healthy=True)
        accepted = u.transition(journal, "accepted", NOW)
        self.assertEqual(u.transition(accepted, "opened", NOW + dt.timedelta(hours=3))["stage"], "opened")

    def test_release_requires_matching_boot_artifacts(self):
        artifacts = {v:"a"*128 for v in ("root", "kernel", "initramfs")}
        release = {"kind":"klokast.vm-release.v1", "engine_commit":"a"*40, "profile":"ops-alpine-v1", "branch":"v3.23", "architecture":"x86_64",
                   "packages":{v:"1" for v in ("linux-virt", "tailscale", "podman")}, "artifacts":artifacts, "kernel_release":"6.12-virt", "modules_release":"6.12-virt", "inputs_sha512":"b"*128,
                   "tests":{v:True for v in ("boot", "kernel_modules", "tailscale", "rootless_podman", "firewall", "application_compatibility", "no_machine_identity")}}
        release["release_sha512"] = u.digest(release)
        u.validate_release(release, "a"*40, "ops-alpine-v1", artifacts)
        for change in ({"modules_release":"old"}, {"branch":"latest-stable"}, {"engine_commit":"b"*40}, {"packages":{}}, {"tests":{}}):
            bad = {**release, **change}
            with self.subTest(change=change), self.assertRaises(u.UpdateError): u.validate_release(bad, "a"*40, "ops-alpine-v1", artifacts)
        with self.assertRaises(u.UpdateError): u.validate_release(release, "a"*40, "ops-alpine-v1", {**artifacts, "kernel":"c"*128})

    def test_no_application_release_binds_full_manifest_and_records_omitted_app_tests(self):
        manifest = [{'name': name, 'version': '1-r0', 'origin': name,
                     'architecture': 'x86_64', 'file': 'packages/' + name + '-1-r0.apk',
                     'bytes': 100, 'sha512': 'd' * 128}
                    for name in ('linux-virt', 'podman', 'tailscale')]
        inputs = {'kind': 'klokast.vm-template-inputs.v1', 'engine_commit': 'a' * 40,
                  'profile': 'ops-alpine-v1', 'branch': 'v3.24',
                  'architecture': 'x86_64', 'packages': manifest}
        inputs['inputs_sha512'] = u.digest(inputs)
        candidate = {'success': True, 'accepted': False,
                     'inputs_sha512': inputs['inputs_sha512'],
                     'tests': {'package_closure': True, 'no_machine_identity': True},
                     'artifacts': {name: {'sha512': 'c' * 128, 'bytes': 100}
                                   for name in ('root', 'kernel', 'initramfs')},
                     'kernel_release': '6.18-virt', 'modules_release': '6.18-virt',
                     'boot_test': {'success': True, 'tests': dict.fromkeys((
                         'boot', 'kernel_modules', 'tailscale_offline', 'rootless_podman',
                         'nftables_kernel', 'retained_data_copy', 'retained_data_stage',
                         'retained_identity', 'retained_partition', 'personalization'), True)}}
        normal = {'success': True, 'tests': dict.fromkeys((
            'openrc_boot', 'cgroup_v2', 'kernel_modules', 'tailscale_offline',
            'default_rootless_podman'), True)}
        personalized = {'success': True, 'tests': dict.fromkeys((
            'personalized_boot', 'configuration', 'retained_mount', 'runtime_identity',
            'tailscale_retained_state', 'firewall', 'default_rootless_podman',
            'packages_unchanged'), True)}
        release = u.no_application_release(inputs, candidate, normal, personalized)
        self.assertEqual(release['kind'], 'klokast.vm-release.v3')
        self.assertEqual(set(release['component_sha512']), {'candidate', 'openrc', 'personalized'})
        self.assertNotIn('backup_restore', release['tests'])
        self.assertEqual(release['application_tests'], {'status': 'not-run', 'executed': False})
        self.assertEqual(release['package_manifest'], manifest)
        for change in ({'application_tests': {'status': 'passed', 'executed': False}},
                       {'tests': {**release['tests'], 'application_compatibility': True}},
                       {'package_manifest': manifest[:-1]},
                       {'packages': {'podman': '1-r0'}},
                       {'artifacts': {'root': release['artifacts']['root']}},
                       {'component_sha512': {**release['component_sha512'], 'openrc': '0' * 128}},
                       {'component_sha512': {**release['component_sha512'], 'maintenance_restore': '0' * 128}},
                       {'kind': 'klokast.vm-release.v2'}):
            with self.subTest(change=change), self.assertRaises(u.UpdateError):
                u.validate_no_application_release({**release, **change}, inputs, candidate,
                                                   normal, personalized, None)
        with self.assertRaises(u.UpdateError):
            u.validate_no_application_release(release, {**inputs, 'branch': 'v3.23'},
                                               candidate, normal, personalized, None)
        failed_boot = copy.deepcopy(candidate)
        failed_boot['boot_test']['tests']['kernel_modules'] = False
        with self.assertRaises(u.UpdateError):
            u.no_application_release(inputs, failed_boot, normal, personalized)
        # An image qualified before v3 keeps its v2 record with the old restore evidence.
        old = copy.deepcopy(candidate)
        old['boot_test']['tests']['backup_restore'] = True
        old['boot_test']['maintenance_restore'] = {'success': True}
        legacy = u.no_application_release(inputs, old, normal, personalized, legacy=True)
        self.assertEqual(legacy['kind'], 'klokast.vm-release.v2')
        self.assertIs(legacy['tests']['backup_restore'], True)
        self.assertEqual(legacy['component_sha512']['maintenance_restore'], u.digest({'success': True}))
        with self.assertRaises(u.UpdateError):
            u.no_application_release(inputs, old, normal, personalized)
        for change in ({'maintenance_restore': {'success': False}}, {'maintenance_restore': None},
                       {'tests': candidate['boot_test']['tests']}):
            bad = copy.deepcopy(old)
            bad['boot_test'].update(change)
            if bad['boot_test']['maintenance_restore'] is None: del bad['boot_test']['maintenance_restore']
            with self.subTest(legacy=change), self.assertRaises(u.UpdateError):
                u.no_application_release(inputs, bad, normal, personalized, legacy=True)

    def test_runner_release_without_podman_has_no_container_tests(self):
        self.assertEqual(u.image_tests(u.NO_APPLICATION_TESTS, {'linux-virt', 'podman'}), u.NO_APPLICATION_TESTS)
        self.assertEqual(u.NO_APPLICATION_TESTS - u.image_tests(u.NO_APPLICATION_TESTS, {'linux-virt'}), u.CONTAINER_TESTS)
        manifest = [{'name': name, 'version': '1-r0', 'origin': name, 'architecture': 'x86_64',
                     'file': 'packages/' + name + '-1-r0.apk', 'bytes': 100, 'sha512': 'd' * 128}
                    for name in ('linux-virt', 'openresolv', 'tailscale')]
        def evidence(profile, container_tests):
            inputs = {'kind': 'klokast.vm-template-inputs.v1', 'engine_commit': 'a' * 40, 'profile': profile,
                      'branch': 'v3.24', 'architecture': 'x86_64', 'packages': manifest}
            if profile == 'air-alpine-v1':
                inputs['codex'] = {'version': '1.2.3', 'sha256': 'f' * 64}
            inputs['inputs_sha512'] = u.digest(inputs)
            def tests(names):
                return dict.fromkeys(names if container_tests else u.image_tests(names, ()), True)
            candidate = {'success': True, 'accepted': False, 'inputs_sha512': inputs['inputs_sha512'],
                         'tests': {'package_closure': True, 'no_machine_identity': True},
                         'artifacts': {name: {'sha512': 'c' * 128, 'bytes': 100} for name in ('root', 'kernel', 'initramfs')},
                         'kernel_release': '6.18-virt', 'modules_release': '6.18-virt',
                         'boot_test': {'success': True, 'tests': tests(u.BASE_BOOT_TESTS),
                                       'native_tools': {'codex_version': '1.2.3', 'codex_sha256': 'f' * 64,
                                                        'sandbox': True, 'native_tools': True}}}
            return (inputs, candidate, {'success': True, 'tests': tests(u.OPENRC_TESTS)},
                    {'success': True, 'tests': tests(u.PERSONALIZED_TESTS)})
        release = u.no_application_release(*evidence('air-alpine-v1', False))
        self.assertFalse(u.CONTAINER_TESTS & set(release['tests']))
        for profile, container_tests in (('air-alpine-v1', True), ('ops-alpine-v1', False)):
            with self.subTest(profile=profile, container_tests=container_tests), self.assertRaises(u.UpdateError):
                u.no_application_release(*evidence(profile, container_tests))

    def test_only_container_host_releases_require_podman(self):
        manifest = [{'name': name, 'version': '1-r0', 'origin': name, 'architecture': 'x86_64',
                     'file': 'packages/' + name + '-1-r0.apk', 'bytes': 100, 'sha512': 'd' * 128}
                    for name in ('linux-virt', 'openresolv', 'tailscale')]
        def evidence(profile):
            inputs = {'kind': 'klokast.vm-template-inputs.v1', 'engine_commit': 'a' * 40, 'profile': profile,
                      'branch': 'v3.24', 'architecture': 'x86_64', 'packages': manifest}
            inputs['inputs_sha512'] = u.digest(inputs)
            def tests(names):
                return dict.fromkeys(u.image_tests(names, ()), True)
            candidate = {'success': True, 'accepted': False, 'inputs_sha512': inputs['inputs_sha512'],
                         'tests': {'package_closure': True, 'no_machine_identity': True},
                         'artifacts': {name: {'sha512': 'c' * 128, 'bytes': 100} for name in ('root', 'kernel', 'initramfs')},
                         'kernel_release': '6.18-virt', 'modules_release': '6.18-virt',
                         'boot_test': {'success': True, 'tests': tests(u.BASE_BOOT_TESTS)}}
            return (inputs, candidate, {'success': True, 'tests': tests(u.OPENRC_TESTS)},
                    {'success': True, 'tests': tests(u.PERSONALIZED_TESTS)})
        # The VPN gateway runs no containers.
        release = u.no_application_release(*evidence('vpn-egress-alpine-v1'))
        self.assertFalse(u.CONTAINER_TESTS & set(release['tests']))
        with self.assertRaisesRegex(u.UpdateError, 'package identities differ'):
            u.no_application_release(*evidence('ops-alpine-v1'))


class ControllerTests(unittest.TestCase):
    def test_prepare_accepts_complete_stage_evidence_and_refuses_missing_or_failed_stage(self):
        cli = load_cli("platform_update_images")
        operation = 'a' * 24
        packages = [{'name': name, 'version': '1', 'origin': name, 'architecture': 'x86_64',
                     'file': 'packages/' + name + '-1.apk', 'bytes': 100, 'sha512': 'd' * 128}
                    for name in ('linux-virt', 'podman', 'tailscale')]
        inputs = {'kind': 'klokast.vm-template-inputs.v1', 'engine_commit': 'a' * 40,
                  'profile': 'ops-alpine-v1', 'branch': 'v3.23', 'architecture': 'x86_64',
                  'packages': packages}
        inputs['inputs_sha512'] = u.digest(inputs)
        for mode in ('valid', 'cleanup-failed', 'missing-stage', 'failed-stage', 'missing-identity', 'failed-identity',
                     'missing-partition', 'failed-partition', 'missing-openrc', 'failed-openrc',
                     'changed-openrc-input', 'missing-openrc-cleanup', 'missing-personalization', 'failed-personalization',
                     'missing-profile', 'failed-profile', 'changed-profile-receipt', 'missing-profile-cleanup',
                     'old-backup-restore'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                def command(argv, **kwargs):
                    if argv[0] == 'git':
                        return '' if 'status' in argv else 'a' * 40
                    if argv[0] == 'ansible-playbook':
                        arguments = json.loads(Path(argv[-1][1:]).read_text())
                        if arguments.get('cleanup_action') == 'verify':
                            candidate = cli.load(root / 'builds' / operation / 'candidate.json')
                            cli.write(Path(arguments['cleanup_result_dir']) / 'cleanup-verify.json',
                                      {'box': 'boxa', 'current': operation, 'verified': True,
                                       'candidate_sha512': u.digest(candidate), 'artifacts': candidate['artifacts']})
                            return '{}'
                        tests = dict.fromkeys(('boot', 'kernel_modules', 'tailscale_offline', 'rootless_podman',
                                               'nftables_kernel', 'retained_data_copy', 'retained_data_stage', 'retained_identity', 'retained_partition', 'personalization'), True)
                        if mode == 'missing-stage':
                            del tests['retained_data_stage']
                        if mode == 'failed-stage':
                            tests['retained_data_stage'] = False
                        if mode == 'missing-identity':
                            del tests['retained_identity']
                        if mode == 'failed-identity':
                            tests['retained_identity'] = False
                        if mode == 'missing-partition':
                            del tests['retained_partition']
                        if mode == 'failed-partition':
                            tests['retained_partition'] = False
                        if mode == 'missing-personalization':
                            del tests['personalization']
                        if mode == 'failed-personalization':
                            tests['personalization'] = False
                        if mode == 'old-backup-restore':
                            # The removed restore test must not qualify a new image.
                            tests['backup_restore'] = True
                        candidate = {'kind': 'klokast.vm-template-candidate.v1', 'accepted': False,
                                     'success': True, 'box': 'boxa', 'validation': 'base-boot-tested',
                                     'operation_id': operation, 'inputs_sha512': inputs['inputs_sha512'],
                                     'packages': {row['name']: row['version'] for row in packages},
                                     'kernel_release': 'test-kernel', 'modules_release': 'test-kernel',
                                     'tests': {'package_closure': True, 'no_machine_identity': True},
                                     'artifacts': {name: {'sha512': 'c' * 128, 'bytes': 100}
                                                   for name in ('root', 'kernel', 'initramfs')},
                                     'boot_test': {'kind': 'klokast.vm-template-test-result.v1', 'success': True,
                                         'operation_id': operation, 'inputs_sha512': inputs['inputs_sha512'],
                                         'kernel_release': 'test-kernel', 'tested_root_sha512': 'c' * 128,
                                         'tests': tests, 'infrastructure_storage': dict.fromkeys((
                                             'copy_verified', 'numeric_ownership', 'sqlite', 'symlinks',
                                             'hardlinks', 'resume', 'no_reseed', 'wrong_volume_refused'), True)}}
                        normal = {'kind': 'klokast.vm-template-openrc-test.v1', 'success': mode != 'failed-openrc',
                                  'operation_id': operation, 'inputs_sha512': inputs['inputs_sha512'],
                                  'kernel_release': 'test-kernel', 'tests': dict.fromkeys(('openrc_boot', 'cgroup_v2',
                                      'kernel_modules', 'tailscale_offline', 'default_rootless_podman'), True)}
                        if mode == 'changed-openrc-input': normal['inputs_sha512'] = '0' * 128
                        if mode != 'missing-openrc': candidate['boot_test']['openrc_test'] = normal
                        prepared = {'kind': 'klokast.vm-template-personalize-stage.v1', 'success': True,
                                    'operation_id': operation, 'inputs_sha512': inputs['inputs_sha512'],
                                    'production_data_used': False, 'source_root_sha512': 'c' * 128,
                                    'request_sha512': '1' * 128, 'receipt_sha512': '2' * 128}
                        profile = {**prepared, 'kind': 'klokast.vm-template-personalized-test.v1',
                                   'kernel_release': 'test-kernel', 'success': mode != 'failed-profile',
                                   'tests': dict.fromkeys(('personalized_boot', 'configuration', 'retained_mount',
                                       'runtime_identity', 'tailscale_retained_state', 'firewall', 'default_rootless_podman', 'packages_unchanged'), True)}
                        if mode == 'changed-profile-receipt': profile['receipt_sha512'] = '0' * 128
                        candidate['boot_test']['personalization_stage'] = prepared
                        if mode != 'missing-profile': candidate['boot_test']['personalized_test'] = profile
                        directory = root / 'builds' / operation
                        (directory / 'candidate.json').write_text(json.dumps(candidate))
                        for filename, domain in (('lifecycle.json', 'vm-build-'), ('test-lifecycle.json', 'vm-test-')):
                            record = {'stage': 'cleaned', 'domain': domain + operation}
                            if filename == 'test-lifecycle.json' and mode != 'missing-openrc-cleanup':
                                record['openrc_domain'] = 'vm-openrc-' + operation
                            if filename == 'test-lifecycle.json' and mode != 'missing-profile-cleanup':
                                record['personalize_domain'] = 'vm-personalize-' + operation
                                record['profile_domain'] = 'vm-profile-' + operation
                            (directory / filename).write_text(json.dumps(record))
                    return '{}'
                with patch.object(cli, 'STATE', root), patch.object(cli, 'CACHE', root), \
                        patch.object(cli.platform_source, 'require_local_image'), patch.object(cli, 'image_preflight'), patch.object(cli, 'command', side_effect=command), \
                        patch.object(cli, 'mirror_stable_branch', return_value=('v3.23', 'd' * 128)) as select, \
                        patch.object(cli, 'cleanup_template', return_value={'status': 'deferred' if mode == 'cleanup-failed' else 'complete',
                                     'complete': mode != 'cleanup-failed', 'retired_candidates': [], 'kept_candidates': [], 'references': [], 'unknown_unchanged': []}) as cleanup, \
                        patch.object(cli, 'clean_template_cache') as cache_cleanup, \
                        patch.object(cli.secrets, 'token_hex', return_value=operation) as tokens, \
                        patch.object(cli.vm_template_inputs, 'freeze_local', return_value=inputs), \
                        patch.object(cli.vm_template_inputs, 'capsule', return_value={}) as capsule, \
                        patch.object(cli.vm_template_inputs, 'personalization_fixture'), \
                        patch.object(cli.vm_template_inputs, 'bootstrap', return_value={}) as bootstrap:
                    if mode in ('valid', 'cleanup-failed'):
                        result = cli.prepare('boxa', 'ops-alpine-v1')
                        self.assertEqual(result['state'], 'candidate-built')
                        self.assertFalse(result['accepted'])
                        self.assertTrue(result['base_tests']['retained_data_stage'])
                        self.assertTrue(result['base_tests']['retained_identity'])
                        self.assertTrue(result['openrc_tests']['default_rootless_podman'])
                        select.assert_called_once_with('x86_64')
                        self.assertEqual(result['branch'], 'v3.23')
                        self.assertEqual(bootstrap.call_args.kwargs['tools'], cli.vm_template_inputs.BUILDER)
                        release = json.loads((root / 'builds' / operation / 'release-evidence.json').read_text())
                        self.assertEqual(result['release_evidence_sha512'], release['release_sha512'])
                        self.assertEqual(release['application_tests'], {'status': 'not-run', 'executed': False})
                        cleanup.assert_called_once_with('boxa', operation, root / 'builds' / operation)
                        if mode == 'cleanup-failed': cache_cleanup.assert_not_called()
                        else:
                            cache_cleanup.assert_called_once_with('boxa', [operation], retired=[])
                            self.assertEqual(result['cleanup']['status'], 'complete')
                            self.assertEqual(result['cleanup']['removed_builds'], [])
                        if mode == 'valid':
                            tokens.return_value = 'b' * 24
                            reused = cli.prepare('boxa', 'ops-alpine-v1')
                            self.assertEqual(reused['state'], 'candidate-reused')
                            self.assertEqual(reused['operation_id'], operation)
                            self.assertEqual(reused['release_evidence_sha512'], result['release_evidence_sha512'])
                            capsule.assert_called_once(); bootstrap.assert_called_once()
                            cleanup.assert_called_once()
                    else:
                        with self.assertRaisesRegex(u.UpdateError, 'candidate or cleanup evidence'):
                            cli.prepare('boxa', 'ops-alpine-v1')
                        cleanup.assert_not_called(); cache_cleanup.assert_not_called()

    def test_guard_refuses_legacy_unconfigured_authority(self):
        cli = load_cli("platform_update_runtime")
        with patch.object(cli, "command", return_value=json.dumps({"active":True, "configured":False})):
            with self.assertRaises(u.UpdateError): cli.require_controller()

    def test_duplicate_json_fields_are_rejected(self):
        with self.assertRaises(u.UpdateError): json.loads('{"enabled":false,"enabled":true}', object_pairs_hook=u.unique_object)


if __name__ == "__main__": unittest.main()
