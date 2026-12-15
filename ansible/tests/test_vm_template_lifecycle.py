"""Latest input selection and controller-side template retention orchestration."""
import contextlib
import copy
import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_platform_updates import load_cli as load_module

def load_cli():
    return load_module("platform_update_images")
from router_release_fixtures import branch
import platform_update_metadata as metadata
from platform_updates import (UpdateError, digest, no_application_release, BASE_BUILD_TESTS,
                              BASE_BOOT_TESTS, OPENRC_TESTS, PERSONALIZED_TESTS, RETIRED_BOOT_TESTS)

NOW = dt.datetime(2026, 10, 7, 12, tzinfo=dt.timezone.utc)


class LatestTemplateTests(unittest.TestCase):
    def test_stable_released_today_and_numeric_order_without_delay(self):
        releases = {'release_branches': [branch('v3.9'), branch('v3.24', '2026-10-07'),
                                        branch('v3.25', '2026-10-08'), {'rel_branch': 'edge'}]}
        self.assertEqual(metadata.newest_stable_branch(releases, NOW, 0), 'v3.24')
        releases['release_branches'][1]['repos'][1]['eol_date'] = '2026-10-07'
        self.assertEqual(metadata.newest_stable_branch(releases, NOW, 0), 'v3.24')

    def test_bad_metadata_cannot_choose_older_branch_silently(self):
        for value in ({}, {'release_branches': []},
                      {'release_branches': [branch('v3.23'), {'rel_branch': 'v3.24'}]},
                      {'release_branches': [branch('v3.24'), branch('v3.24')]}):
            with self.subTest(value=value), self.assertRaises(UpdateError):
                metadata.newest_stable_branch(value, NOW, 0)

    def test_latest_release_ignores_calendar_dates_and_incomplete_history(self):
        current=branch('v3.24','2026-06-09')
        current['repos'][1]['eol_date']='2026-11-01'
        ancient={'rel_branch':'v2.0','eol_date':'2012-01-01'}
        observed=dt.datetime(2026,11,5,tzinfo=dt.timezone.utc)
        self.assertEqual(metadata.newest_stable_branch({'release_branches':[current,ancient]},observed,0),'v3.24')
        current.pop('eol_date');current['repos'][1].pop('eol_date')
        current['releases']=[{'version':'3.24.3','date':'2026-10-21'}]
        self.assertEqual(metadata.newest_stable_branch({'release_branches':[current]},observed,0),'v3.24')

    def test_new_release_is_selected_immediately_and_prerelease_is_ignored(self):
        current=branch('v3.24')
        upcoming=branch('v3.25','2026-10-07')
        releases={'release_branches':[current,upcoming,{'rel_branch':'edge'}]}
        self.assertEqual(metadata.newest_stable_branch(releases,NOW,0),'v3.25')
        upcoming['releases']=[{'version':'3.25.0_rc1','date':'2026-10-07'}]
        self.assertEqual(metadata.newest_stable_branch(releases,NOW,0),'v3.24')
        upcoming['releases']=[]
        self.assertEqual(metadata.newest_stable_branch(releases,NOW,0),'v3.24')

    def test_invalid_latest_candidate_never_selects_an_older_branch(self):
        for field,value in (('arches',['aarch64']),('repos',[{'name':'main'}]),('git_branch','master'),('releases',None),('releases',[{'version':'3.24.1','date':'bad'}]),('releases',[{'version':'3.99.0','date':'2026-01-01'}])):
            latest=branch('v3.24');latest[field]=value
            with self.subTest(field=field),self.assertRaises(UpdateError):
                metadata.newest_stable_branch({'release_branches':[branch('v3.23'),latest]},NOW,0)

    def test_inputs_only_resolves_fresh_each_time_without_cleanup(self):
        cli = load_cli()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            releases = {'release_branches': [branch('v3.24', '2026-10-07')]}
            def freeze(_directory, profile, selected, _commit, **options):
                # Every profile freezes the signed upstream Tailscale component.
                self.assertTrue(callable(options.pop('component_resolver')))
                self.assertEqual(options, {'expected_profile': profile['profile'], 'apk_network_timeout': 10, 'cache_root': root})
                if profile['profile'] in ('air-alpine-v1', 'ops-alpine-v1', 'vpn-egress-alpine-v1'):
                    self.assertRegex(profile['recipe_sha512'], '^[0-9a-f]{128}$')
                version = str(frozen.call_count)
                return {'inputs_sha512': version * 64, 'profile': profile['profile'],
                        'architecture': profile['architecture'], 'branch': selected,
                        'packages': [{'name': 'podman', 'version': version}]}
            with patch.object(cli, 'STATE', root), patch.object(cli, 'CACHE', root), \
                    patch.object(cli.platform_source, 'require_local_image'), patch.object(cli, 'image_preflight'), patch.object(cli, 'command', return_value='a' * 40), \
                    patch.object(cli, 'now', return_value=NOW), \
                    patch.object(cli, 'mirror_stable_branch', return_value=('v3.24', 'b' * 128)) as fetch, \
                    patch.object(cli.vm_template_inputs, 'freeze_local', side_effect=freeze) as frozen, \
                    patch.object(cli.vm_template_inputs, 'capsule', return_value={}), \
                    patch.object(cli.vm_template_inputs, 'bootstrap', return_value={}), \
                    patch.object(cli, 'reusable_template') as reuse, \
                    patch.object(cli, 'cleanup_template') as cleanup:
                first = cli.prepare('boxa', 'ops-alpine-v1', inputs_only=True)
                second = cli.prepare('boxa', 'ops-alpine-v1', inputs_only=True)
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(frozen.call_count, 2)
                self.assertEqual(first['branch'], 'v3.24')
                self.assertNotEqual(first['inputs_sha512'], second['inputs_sha512'])
                for name in ('air-alpine-v1', 'ops-alpine-v1', 'vpn-egress-alpine-v1'):
                    self.assertEqual(cli.prepare('boxa', inputs_only=True, profile_name=name)['profile'], name)
                cleanup.assert_not_called()
                reuse.assert_not_called()

    def test_download_or_signature_failure_does_not_run_build_or_cleanup(self):
        cli = load_cli()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for stage in ('metadata', 'packages'):
                with self.subTest(stage=stage), \
                        patch.object(cli, 'STATE', root), patch.object(cli, 'CACHE', root), \
                        patch.object(cli.platform_source, 'require_local_image'), patch.object(cli, 'image_preflight'), patch.object(cli, 'command', return_value='a' * 40) as command, \
                        patch.object(cli, 'mirror_stable_branch', return_value=('v3.24', 'b' * 128),
                                     side_effect=UpdateError('download failed') if stage == 'metadata' else None), \
                        patch.object(cli.vm_template_inputs, 'freeze_local', side_effect=UpdateError('signature failed')), \
                        patch.object(cli, 'reusable_template') as reuse, \
                        patch.object(cli, 'cleanup_template') as cleanup:
                    with self.assertRaises(UpdateError): cli.prepare('boxa', 'ops-alpine-v1')
                    cleanup.assert_not_called()
                    reuse.assert_not_called()
                    self.assertFalse(any(c.args[0][0] == 'ansible-playbook' for c in command.call_args_list))

    def test_cli_rejects_branch_and_reports_cleanup_failure(self):
        from test_infrastructure_guest import load, ROOT
        cli = load('template_update_command', ROOT/'ansible/bin/platform-update')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit), \
                patch.object(cli.images, 'prepare') as prepare:
            cli.main(['prepare', '--box', 'boxa', '--profile', 'ops-alpine-v1', '--branch', 'v3.23'])
        prepare.assert_not_called()
        with patch.object(cli.images, 'prepare', return_value={'state': 'candidate-built', 'cleanup': {'status': 'deferred'}}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['prepare', '--box', 'boxa', '--profile', 'ops-alpine-v1']), 1)
        self.assertEqual(json.loads(output.getvalue())['state'], 'candidate-built')


class TemplateReuseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cli = load_cli()
        self.old = 'a' * 24
        self.new = 'b' * 24
        self.directory = self.root / 'builds' / self.old; self.directory.mkdir(parents=True)
        self.result = self.root / 'builds' / self.new; self.result.mkdir()
        self.inputs = {'kind': 'klokast.vm-template-inputs.v1', 'engine_commit': 'a' * 40,
            'profile': 'ops-alpine-v1', 'architecture': 'x86_64', 'branch': 'v3.24',
            'indexes': {'main': 'c' * 128, 'community': 'd' * 128},
            'packages': [{'name': name, 'version': '1-r0', 'architecture': 'x86_64', 'origin': name,
                          'file': 'packages/' + name + '-1-r0.apk', 'bytes': 100, 'sha512': 'e' * 128}
                         for name in ('alpine-base', 'linux-virt', 'openssl', 'podman', 'tailscale')]}
        self.seal(self.inputs)
        component = {'operation_id': self.old, 'inputs_sha512': self.inputs['inputs_sha512'],
                     'success': True, 'kernel_release': 'test-kernel'}
        self.candidate = {'kind': 'klokast.vm-template-candidate.v1', 'box': 'boxa',
            'operation_id': self.old, 'inputs_sha512': self.inputs['inputs_sha512'],
            'success': True, 'accepted': False, 'validation': 'base-boot-tested',
            'kernel_release': 'test-kernel', 'modules_release': 'test-kernel',
            'tests': dict.fromkeys(BASE_BUILD_TESTS, True),
            'artifacts': {name: {'sha512': 'c' * 128, 'bytes': 100} for name in ('root', 'kernel', 'initramfs')},
            'boot_test': {**component, 'tests': dict.fromkeys(BASE_BOOT_TESTS, True),
                'openrc_test': {**component, 'tests': dict.fromkeys(OPENRC_TESTS, True)}}}
        boot = self.candidate['boot_test']
        release = no_application_release(self.inputs, self.candidate, boot['openrc_test'], {})
        self.outcome = {'state': 'candidate-built', 'operation_id': self.old, 'accepted': False,
            'inputs_sha512': self.inputs['inputs_sha512'], 'artifacts': self.candidate['artifacts'],
            'cleanup': {'status': 'deferred', 'complete': False, 'error': 'protected records'}}
        records = {'selection.json': {'observed_at': '2026-10-07T10:00:00Z'},
            'inputs.json': self.inputs, 'candidate.json': self.candidate,
            'release-evidence.json': release, 'build-result.json': self.outcome,
            'request.json': {'kind': 'klokast.vm-template-build-request.v1', 'box': 'boxa',
                            'operation_id': self.old, 'inputs_sha512': self.inputs['inputs_sha512']},
            'lifecycle.json': {'stage': 'cleaned', 'domain': 'vm-build-' + self.old},
            'test-lifecycle.json': {'stage': 'cleaned', 'domain': 'vm-test-' + self.old,
                'openrc_domain': 'vm-openrc-' + self.old}}
        for name, value in records.items(): self.cli.write(self.directory / name, value)
        self.verification = {'box': 'boxa', 'current': self.old, 'verified': True,
            'candidate_sha512': digest(self.candidate), 'artifacts': self.candidate['artifacts']}

    def seal(self, inputs):
        inputs.pop('inputs_sha512', None)
        inputs['inputs_sha512'] = digest(inputs)

    def verify_command(self, argv, **kwargs):
        if argv[0] == 'git': return 'b' * 40
        if argv[0] != 'ansible-playbook': return '{}'
        args = json.loads(Path(argv[-1][1:]).read_text())
        self.assertEqual(args['cleanup_action'], 'verify')
        self.assertEqual(args['cleanup_current'], self.old)
        self.cli.write(Path(args['cleanup_result_dir']) / 'cleanup-verify.json', self.verification)
        return '{}'

    def reuse(self, inputs=None):
        with patch.object(self.cli, 'STATE', self.root), \
                patch.object(self.cli, 'command', side_effect=self.verify_command) as command:
            return self.cli.reusable_template('boxa', inputs or self.inputs, self.result), command

    def test_unrelated_code_indexes_and_same_version_package_bytes_do_not_rebuild(self):
        fresh = copy.deepcopy(self.inputs)
        fresh.update(engine_commit='b' * 40, indexes={'new-main': 'f' * 128, 'new-community': 'e' * 128})
        fresh['packages'][0]['sha512'] = 'f' * 128
        fresh['packages'].reverse()
        self.seal(fresh)
        result, command = self.reuse(fresh)
        self.assertEqual(result['state'], 'candidate-reused')
        self.assertEqual(result['operation_id'], self.old)
        self.assertEqual(result['inputs_sha512'], self.inputs['inputs_sha512'])
        self.assertEqual(result['result_directory'], str(self.result))
        self.assertEqual(result['image_result_directory'], str(self.directory))
        self.assertEqual(result['cleanup']['status'], 'not-run')
        self.assertEqual(result['previous_cleanup']['status'], 'deferred')
        command.assert_called_once()

    def test_guest_recipe_change_requires_new_qualification(self):
        fresh = dict(self.inputs, profile_sha512='f' * 128)
        self.seal(fresh)
        result, command = self.reuse(fresh)
        self.assertIsNone(result)
        command.assert_not_called()

    def test_os_branch_os_package_dependency_and_package_set_changes_require_build(self):
        for change in ('branch', 'os-package', 'dependency', 'added', 'removed'):
            fresh = copy.deepcopy(self.inputs)
            if change == 'branch': fresh['branch'] = 'v3.25'
            elif change == 'os-package': fresh['packages'][0]['version'] = '2-r0'
            elif change == 'dependency': fresh['packages'][2]['version'] = '2-r0'
            elif change == 'added': fresh['packages'].append({**fresh['packages'][0], 'name': 'new-dependency'})
            else: fresh['packages'].pop(2)
            self.seal(fresh)
            with self.subTest(change=change):
                result, command = self.reuse(fresh)
                self.assertIsNone(result); command.assert_not_called()

    def test_runner_reuse_requires_current_codex_artifact_and_sandbox_evidence(self):
        self.inputs.update(profile='air-alpine-v1', codex={'version': '1.2.3', 'sha256': 'f' * 64})
        self.seal(self.inputs)
        self.candidate['inputs_sha512'] = self.inputs['inputs_sha512']
        self.candidate['boot_test']['native_tools'] = {
            'codex_version': '1.2.3', 'codex_sha256': 'f' * 64, 'sandbox': True, 'native_tools': True}
        boot = self.candidate['boot_test']
        release = no_application_release(self.inputs, self.candidate, boot['openrc_test'], {})
        for name, value in {'inputs.json': self.inputs, 'candidate.json': self.candidate,
                            'release-evidence.json': release,
                            'build-result.json': {**self.outcome, 'inputs_sha512': self.inputs['inputs_sha512']},
                            'request.json': {**self.cli.load(self.directory / 'request.json'),
                                             'inputs_sha512': self.inputs['inputs_sha512']}}.items():
            self.cli.write(self.directory / name, value)
        self.verification['candidate_sha512'] = digest(self.candidate)
        self.assertEqual(self.reuse()[0]['state'], 'candidate-reused')
        for change in ({'version': '1.2.4'}, {'sha512': '0' * 128}):
            fresh = copy.deepcopy(self.inputs)
            fresh['codex'].update(change)
            self.seal(fresh)
            self.assertIsNone(self.reuse(fresh)[0])
        boot['native_tools']['sandbox'] = False
        self.cli.write(self.directory / 'candidate.json', self.candidate)
        self.assertIsNone(self.reuse()[0])

    def test_wrong_scope_diagnostic_failed_release_and_incomplete_cleanup_cannot_reuse(self):
        for name, change in (
                ('request.json', {'box': 'boxb'}),
                ('inputs.json', {'profile': 'router-alpine-v2'}), ('inputs.json', {'architecture': 'aarch64'}),
                ('release-evidence.json', {'kernel_release': 'other'}),
                ('test-lifecycle.json', {'stage': 'allocated'}), ('candidate.json', {'success': False})):
            path = self.directory / name; original = self.cli.load(path)
            self.cli.write(path, {**original, **change})
            with self.subTest(name=name, change=change):
                result, command = self.reuse()
                self.assertIsNone(result); command.assert_not_called()
            self.cli.write(path, original)

    def test_missing_or_damaged_image_rebuilds_but_uncertain_verification_fails(self):
        for reason in ('missing', 'damaged'):
            self.verification = {'box': 'boxa', 'current': self.old, 'verified': False, 'reason': reason}
            with self.subTest(reason=reason): self.assertIsNone(self.reuse()[0])
        for change in ({'reason': 'unknown'}, {'verified': 'true'}, {'current': self.new}):
            self.verification.update(change)
            with self.subTest(change=change), self.assertRaises(UpdateError): self.reuse()
        with patch.object(self.cli, 'STATE', self.root), \
                patch.object(self.cli, 'command', side_effect=UpdateError('target unavailable')), \
                self.assertRaises(UpdateError):
            self.cli.reusable_template('boxa', self.inputs, self.result)

    def test_changed_dom0_metadata_cannot_claim_matching_image(self):
        self.verification['candidate_sha512'] = '0' * 128
        with self.assertRaises(UpdateError): self.reuse()

    def test_latest_qualified_build_uses_recorded_time_and_not_directory_name(self):
        older = self.root / 'builds' / ('f' * 24); older.mkdir()
        for path in self.directory.iterdir():
            if not path.is_file(): continue
            if path.name == 'inputs.json':
                self.cli.write(older / path.name, self.inputs)
                continue
            text = path.read_text().replace(self.old, older.name)
            (older / path.name).write_text(text)
        candidate = self.cli.load(older / 'candidate.json'); boot = candidate['boot_test']
        release = no_application_release(self.inputs, candidate, boot['openrc_test'], {})
        self.cli.write(older / 'release-evidence.json', release)
        self.cli.write(older / 'build-result.json', {**self.outcome, 'operation_id': older.name})
        self.cli.write(older / 'selection.json', {'observed_at': '2026-10-06T10:00:00Z'})
        result, _command = self.reuse()
        self.assertEqual(result['operation_id'], self.old)
        self.cli.write(older / 'selection.json', {'observed_at': '2026-10-07T11:00:00Z'})
        self.old = older.name
        self.verification.update(current=self.old, candidate_sha512=digest(candidate))
        self.assertEqual(self.reuse()[0]['operation_id'], older.name)

    def test_cleanup_removes_only_old_incomplete_builds_that_dom0_does_not_hold(self):
        builds = self.root / 'builds'
        def build(name, age, **records):
            directory = builds / name; directory.mkdir(exist_ok=True)
            for filename, value in records.items(): self.cli.write(directory / filename, value)
            os.utime(directory, (age, age))
            return directory
        failed = build('1' * 24, 100, **{'request.json': {'box': 'boxa'}})
        interrupted = build('2' * 24, 100)
        on_dom0 = build('3' * 24, 100)
        unknown = build('4' * 24, 100)
        other_box = build('5' * 24, 100, **{'build-result.json': {'state': 'candidate-built'},
                                            'request.json': {'box': 'boxb'}, 'inputs.json': self.inputs})
        reused = build('6' * 24, 100, **{'build-result.json': {'state': 'candidate-reused'}})
        os.utime(self.directory, (100, 100)); os.utime(self.result, (100, 100))
        recent = [build('%024x' % (0xf0 + i), 1000 + i) for i in range(self.cli.log_retention.RUNS)]
        cleanup = {'kept_candidates': [self.old, on_dom0.name], 'references': [],
                   'unknown_unchanged': [{'operation_id': unknown.name, 'reason': 'x'}]}
        with patch.object(self.cli, 'STATE', self.root), contextlib.redirect_stderr(io.StringIO()) as log:
            removed = self.cli.remove_incomplete_builds('boxa', self.old, self.inputs, cleanup)
        self.assertEqual(removed, sorted([failed.name, interrupted.name, self.result.name]))
        self.assertIn('removed 3 build directories with incomplete evidence', log.getvalue())
        for kept in (self.directory, on_dom0, unknown, other_box, reused, *recent):
            self.assertTrue(kept.is_dir(), kept.name)
        for gone in (failed, interrupted, self.result):
            self.assertFalse(gone.exists(), gone.name)

    def retired_generation(self):
        """Return the candidate as an image qualified before 2026-12-15, with personalization evidence."""
        candidate = copy.deepcopy(self.candidate); boot = candidate['boot_test']
        boot['tests'].update(dict.fromkeys(RETIRED_BOOT_TESTS, True))
        boot['personalized_test'] = {**boot['openrc_test'], 'tests': dict.fromkeys(PERSONALIZED_TESTS, True)}
        lifecycle = self.cli.load(self.directory / 'test-lifecycle.json')
        self.cli.write(self.directory / 'test-lifecycle.json', {**lifecycle,
            'personalize_domain': 'vm-personalize-' + self.old, 'profile_domain': 'vm-profile-' + self.old})
        return candidate

    def test_image_qualified_before_the_primitive_removal_stays_reusable(self):
        # Rollback and --rebuild --image reuse an image with the removed personalization tests.
        candidate = self.retired_generation(); boot = candidate['boot_test']
        release = no_application_release(self.inputs, candidate, boot['openrc_test'], boot['personalized_test'])
        self.assertTrue(RETIRED_BOOT_TESTS | PERSONALIZED_TESTS <= set(release['tests']))
        self.cli.write(self.directory / 'candidate.json', candidate)
        self.cli.write(self.directory / 'release-evidence.json', release)
        self.assertIsNotNone(self.cli.saved_image(self.directory, 'boxa', 'ops-alpine-v1', 'x86_64'))
        # Without its personalized evidence, the old generation is incomplete.
        with self.assertRaisesRegex(UpdateError, 'component evidence'):
            no_application_release(self.inputs, candidate, boot['openrc_test'], {})
        # A new image must not carry personalized evidence or its test domains.
        with self.assertRaisesRegex(UpdateError, 'component evidence'):
            no_application_release(self.inputs, self.candidate, self.candidate['boot_test']['openrc_test'],
                                   boot['personalized_test'])
        self.cli.write(self.directory / 'candidate.json', self.candidate)
        self.cli.write(self.directory / 'release-evidence.json', no_application_release(
            self.inputs, self.candidate, self.candidate['boot_test']['openrc_test'], {}))
        with self.assertRaisesRegex(UpdateError, 'cleanup'):
            self.cli.saved_image(self.directory, 'boxa', 'ops-alpine-v1', 'x86_64')

    def test_saved_v2_image_stays_qualified_only_with_its_restore_evidence(self):
        # Running VMs need the evidence of images qualified before v3.
        candidate = self.retired_generation(); boot = candidate['boot_test']
        boot['tests']['backup_restore'] = True
        boot['maintenance_restore'] = {'operation_id': self.old, 'success': True}
        release = no_application_release(self.inputs, candidate, boot['openrc_test'],
                                         boot['personalized_test'], legacy=True)
        self.assertEqual(release['kind'], 'klokast.vm-release.v2')
        self.cli.write(self.directory / 'candidate.json', candidate)
        # A record from before 2026-12-15 has the self-seal; readers ignore it.
        self.cli.write(self.directory / 'release-evidence.json', dict(release, release_sha512='0' * 128))
        self.cli.write(self.directory / 'build-result.json',
                       {**self.outcome, 'release_evidence_sha512': '0' * 128})
        lifecycle = self.cli.load(self.directory / 'test-lifecycle.json')
        self.cli.write(self.directory / 'test-lifecycle.json', {**lifecycle, 'restore_domain': 'vm-restore-' + self.old})
        self.assertIsNotNone(self.cli.saved_image(self.directory, 'boxa', 'ops-alpine-v1', 'x86_64'))
        for change in ({'success': False}, None):
            altered = copy.deepcopy(candidate)
            if change is None: del altered['boot_test']['maintenance_restore']
            else: altered['boot_test']['maintenance_restore'].update(change)
            self.cli.write(self.directory / 'candidate.json', altered)
            with self.subTest(change=change), self.assertRaises(self.cli.EVIDENCE_ERRORS):
                self.cli.saved_image(self.directory, 'boxa', 'ops-alpine-v1', 'x86_64')

    def test_prepare_reuses_before_capsule_bootstrap_or_guest_and_removes_only_new_cache(self):
        self.result.rmdir()  # prepare owns the new request directory.
        cache = self.root / 'cache'; cache.mkdir()
        unrelated = cache / 'unrelated'; unrelated.mkdir()
        with patch.object(self.cli, 'STATE', self.root), patch.object(self.cli, 'CACHE', cache), \
                patch.object(self.cli.platform_source, 'require_local_image'), patch.object(self.cli, 'image_preflight'), \
                patch.object(self.cli.secrets, 'token_hex', return_value=self.new), \
                patch.object(self.cli, 'command', side_effect=self.verify_command) as command, \
                patch.object(self.cli, 'mirror_stable_branch', return_value=('v3.24', 'e' * 128)) as fetch, \
                patch.object(self.cli.vm_template_inputs, 'freeze_local', return_value=self.inputs) as freeze, \
                patch.object(self.cli.vm_template_inputs, 'capsule') as capsule, \
                patch.object(self.cli.vm_template_inputs, 'bootstrap') as bootstrap, \
                patch.object(self.cli, 'cleanup_template') as cleanup:
            result = self.cli.prepare('boxa', 'ops-alpine-v1')
        self.assertEqual(result['state'], 'candidate-reused')
        fetch.assert_called_once(); freeze.assert_called_once()
        capsule.assert_not_called(); bootstrap.assert_not_called(); cleanup.assert_not_called()
        self.assertEqual(sum(call.args[0][0] == 'ansible-playbook' for call in command.call_args_list), 1)
        self.assertFalse((cache / ('build-' + self.new)).exists())
        self.assertTrue(unrelated.exists()); self.assertTrue(self.directory.exists())
        self.assertEqual(self.cli.load(self.directory / 'build-result.json'), self.outcome)
        self.assertEqual(self.cli.load(self.result / 'build-result.json'), result)


class ControllerCleanupTests(unittest.TestCase):
    def test_plan_and_apply_bind_exact_build_and_checksum(self):
        cli = load_cli()
        operation = 'a' * 24
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            calls = []
            def command(argv, **kwargs):
                args = json.loads(Path(argv[-1][1:]).read_text())
                calls.append(args)
                action = args['cleanup_action']
                if action == 'plan':
                    value = {'box': 'boxa', 'current': operation, 'removals': [], 'references': ['b' * 24]}
                    value['plan_sha512'] = digest(value)
                else:
                    value = {'complete': True, 'current': operation,
                             'plan_sha512': args['cleanup_plan_sha512'], 'retired_candidates': []}
                (root / ('cleanup-' + action + '.json')).write_text(json.dumps(value))
            with patch.object(cli, 'command', side_effect=command):
                result = cli.cleanup_template('boxa', operation, root)
            self.assertEqual(result['status'], 'complete')
            # The build directory removal keeps the evidence of each image that a VM references.
            self.assertEqual(result['references'], ['b' * 24])
            self.assertEqual([v['cleanup_action'] for v in calls], ['plan', 'apply'])
            self.assertTrue(all(v['cleanup_current'] == operation for v in calls))

    def test_changed_plan_prevents_apply(self):
        cli = load_cli()
        operation = 'a' * 24
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            value = {'box': 'boxa', 'current': 'b' * 24, 'removals': []}
            value['plan_sha512'] = digest(value)
            (root / 'cleanup-plan.json').write_text(json.dumps(value))
            with patch.object(cli, 'command') as command:
                result = cli.cleanup_template('boxa', operation, root)
            self.assertEqual(command.call_count, 1)
            self.assertEqual(result['status'], 'deferred')

    def test_refused_cleanup_preserves_build_and_returns_diagnostics(self):
        cli = load_cli()
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(cli, 'command', side_effect=UpdateError('protected operation records')):
            result = cli.cleanup_template('boxa', 'a' * 24, Path(temporary))
            self.assertEqual(result['status'], 'deferred')
            self.assertIn('protected operation', result['error'])

    def test_cache_cleanup_retains_evidence_and_rejects_aliases(self):
        cli = load_cli()
        operation = 'a' * 24
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence = root / 'builds' / operation; evidence.mkdir(parents=True)
            work = root / ('build-' + operation); work.mkdir()
            request = {'box': 'boxa', 'operation_id': operation}
            for directory in (work, evidence):
                (directory / 'request.json').write_text(json.dumps(request))
            with patch.object(cli, 'CACHE', root), patch.object(cli, 'STATE', root):
                cli.clean_template_cache('boxa', [operation])
                self.assertFalse(work.exists()); self.assertTrue(evidence.exists())
                work.symlink_to(evidence)
                with self.assertRaisesRegex(UpdateError, 'unsafe'):
                    cli.clean_template_cache('boxa', [operation])
                self.assertTrue((evidence / 'request.json').exists())

    def test_foreign_cache_requires_retirement_and_matching_original_request(self):
        cli = load_cli()
        operation = 'a' * 24
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence = root / 'builds' / operation; evidence.mkdir(parents=True)
            work = root / ('build-' + operation); work.mkdir()
            original = {'box': 'original-box', 'operation_id': operation}
            for directory in (work, evidence):
                (directory / 'request.json').write_text(json.dumps(original))
            with patch.object(cli, 'CACHE', root), patch.object(cli, 'STATE', root):
                with self.assertRaisesRegex(UpdateError, 'retained request'):
                    cli.clean_template_cache('boxa', [operation])
                (work / 'request.json').write_text(json.dumps(dict(original, box='another-box')))
                with self.assertRaisesRegex(UpdateError, 'retained request'):
                    cli.clean_template_cache('boxa', [operation], retired=[operation])
                self.assertTrue(work.exists())
                (work / 'request.json').write_text(json.dumps(original))
                cli.clean_template_cache('boxa', [operation], retired=[operation])
                self.assertFalse(work.exists())
                self.assertEqual(json.loads((evidence / 'request.json').read_text()), original)


if __name__ == '__main__': unittest.main()
