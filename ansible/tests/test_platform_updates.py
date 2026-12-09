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


def load_cli(name="platform_update_inspection"):
    loader = SourceFileLoader("platform_update_cli", str(REPO / "ansible/lib" / (name + ".py")))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    # Native fixtures declare these maintenance targets; controller source reads are external.
    module.selected_targets = lambda: (("k001", "dmz"), ("k002", "dmz"), ("k002", "iot"))
    return module


class EvidenceTests(unittest.TestCase):
    def test_command_selects_repository_ansible_configuration(self):
        cli = load_cli('platform_update_runtime')
        for inherited in ({}, {'ANSIBLE_CONFIG': '/unrelated/ansible.cfg'}):
            with self.subTest(inherited=inherited), patch.dict(cli.os.environ, inherited, clear=True):
                selected = cli.command([sys.executable, '-c',
                    'import os; print(os.environ["ANSIBLE_CONFIG"])'])
                self.assertEqual(selected.strip(), str(REPO / 'ansible/ansible.cfg'))

    def test_selected_assignment_reader_rejects_unknown_or_conflicting_state(self):
        cli = load_cli()
        unmanaged = {'kind': 'klokast.vm-boot-assignment.v1', 'role': 'dmz',
                     'managed': False}
        def native(value):
            return subprocess.CompletedProcess([], 0, json.dumps(value), '')
        with patch.object(cli.subprocess, 'run', return_value=native(unmanaged)) as command:
            self.assertEqual(cli.dom0_assignment_status('k001', 'dmz'), unmanaged)
            self.assertEqual(command.call_args.args[0],
                             ['tailscale', 'ssh', 'neo@k001-dom0', 'sh', '-s'])
            self.assertIn('assignment-status --role dmz', command.call_args.kwargs['input'])
        accepted = dict(unmanaged, managed=True, operation_id='a' * 24,
                        request_sha512='b' * 128, stage='complete', selection='accepted',
                        release_sha512='c' * 128, engine_commit='d' * 40,
                        profile='shared-alpine-v1', vm_uuid='11111111-1111-4111-8111-111111111111',
                        boot_configuration={'name': 'dmz'}, disks={'root': {}},
                        artifacts={'kernel': {}}, autostart=True, runtime='running',
                        configuration_sha512='e' * 128, configuration_drift=False,
                        autostart_drift=False)
        with patch.object(cli.subprocess, 'run', return_value=native(accepted)):
            self.assertEqual(cli.dom0_assignment_status('k001', 'dmz'), accepted)
        recovered = dict(accepted, stage='recovered', selection='recorded-previous')
        with patch.object(cli.subprocess, 'run', return_value=native(recovered)):
            self.assertEqual(cli.dom0_assignment_status('k001', 'dmz'), recovered)
        for changed in (
                dict(accepted, stage='recovered'),
                dict(accepted, stage='adopted', selection='recorded-previous'),
                dict(accepted, release_sha512=None),
                dict(accepted, configuration_drift='false'),
                dict(accepted, command='xl destroy dmz'),
                dict(unmanaged, release_sha512='c' * 128)):
            with self.subTest(changed=changed), patch.object(cli.subprocess, 'run',
                                                            return_value=native(changed)):
                with self.assertRaises(u.UpdateError):
                    cli.dom0_assignment_status('k001', 'dmz')
        with self.assertRaises(u.UpdateError):
            cli.dom0_assignment_status('k001', 'bak')

    def test_assignment_summary_keeps_missing_and_drifting_targets_critical(self):
        cli = load_cli()
        complete = {'managed': True, 'stage': 'complete', 'release_sha512': 'a' * 128,
                    'configuration_drift': False, 'autostart_drift': False,
                    'runtime': 'running'}
        with patch.object(cli, 'dom0_assignment_status', side_effect=[
                complete, dict(complete, configuration_drift=True), u.UpdateError('reader absent')]):
            entries, problems = cli.assignment_summary()
        self.assertEqual([entry['host'] for entry in entries],
                         ['k001-dmz', 'k002-dmz', 'k002-iot'])
        self.assertEqual([item['code'] for item in problems],
                         ['assignment.drift', 'assignment.reader-unavailable'])
        self.assertTrue(all(item['severity'] == 'critical' for item in problems))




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


    def metadata(self):
        return {"v3.23": {"observed_at": u.timestamp(NOW), "signature_verified": True,
            "releases": {"release_branches": [{"rel_branch": "v3.23", "eol_date": "2027-01-01", "repos": [{"name":"main"}, {"name":"community", "eol_date":"2027-01-01"}]}]},
            "indexes": {"main": {"linux-virt": {"version":"2", "origin":"linux-virt"}}, "community": {}},
            "security": {"main": {"packages": []}, "community": {"packages": []}}}}

    def fact(self):
        return {"observed_at": u.timestamp(NOW), "role":"bak", "os":{"id":"alpine"}, "architecture":"x86_64", "branch":"v3.23",
                "packages":{"linux-virt":{"version":"1", "origin":"linux-virt"}}, "configuration":{"status":"unknown"}}

    def assess(self, fact=None, metadata=None, compare=lambda a, b: "<"):
        return u.assess_host("boxa-bak", fact or self.fact(), metadata or self.metadata(), ["linux-virt"], compare, NOW)

    def test_updates_are_evidence_not_permission(self):
        result = self.assess()
        self.assertEqual(result["update_status"], "updates-available")
        self.assertFalse(result["replacement_ready"])
        self.assertEqual(len(result["updates"]), 1)

    def test_stale_unsigned_missing_and_future_metadata_are_unknown(self):
        for change in ({"signature_verified":False}, {"observed_at":"2026-09-15T02:00:00Z"}, {"observed_at":"2026-09-18T02:00:00Z"}, {"error":"signature failure"}, {"indexes":{}}):
            with self.subTest(change=change):
                metadata = self.metadata()
                metadata["v3.23"].update(change)
                self.assertEqual(self.assess(metadata=metadata)["update_status"], "unknown")

    def test_no_current_claim_when_comparison_fails(self):
        def fail(*args): raise u.UpdateError("APK failed")
        self.assertEqual(self.assess(compare=fail)["update_status"], "unknown")

    def test_missing_package_is_blocked(self):
        fact = self.fact()
        fact["packages"]["lost"] = {"version":"1", "origin":"lost"}
        self.assertEqual(self.assess(fact=fact)["update_status"], "blocked")

    def test_security_origin_applies_to_subpackages(self):
        metadata = self.metadata()
        metadata["v3.23"]["security"]["main"]["packages"] = [{"pkg":{"name":"linux-virt", "secfixes":{"2":["CVE-EXAMPLE"]}}}]
        result = self.assess(metadata=metadata)
        self.assertEqual(result["security_fixes"][0]["issues"], ["CVE-EXAMPLE"])
        self.assertIn("security.available", [v["code"] for v in result["findings"]])

    def test_main_support_never_extends_community(self):
        metadata = self.metadata()
        branch = metadata["v3.23"]["releases"]["release_branches"][0]
        branch["repos"][1]["eol_date"] = "2026-06-01"
        result = self.assess(metadata=metadata)
        self.assertEqual(result["support"], {"main":"supported", "community":"unsupported"})
        self.assertEqual(result["update_status"], "updates-available")
        del branch["repos"][1]["eol_date"]
        self.assertEqual(self.assess(metadata=metadata)["support"]["community"], "unknown")

    def test_inventory_all_profiles_without_replacement(self):
        for change in ({"role":"ops"}, {"role":"router"}, {"role":"dedicated"}, {"os":{"id":"debian"}}, {"os":{"id":"ubuntu"}}):
            fact = self.fact(); fact.update(change)
            result = self.assess(fact=fact)
            self.assertEqual(result["profile"], "unsupported")
            self.assertFalse(result["replacement_ready"])

    def test_apk_records_reject_ambiguous_versions_and_bad_formats(self):
        good = "P:linux-virt\nV:6.12.1-r0\no:linux-lts\nA:x86_64\n"
        self.assertEqual(u.parse_apk_database(good)["linux-virt"]["origin"], "linux-lts")
        for bad in ("", "ADB.bad", "P:a\n", "P:a\nP:b\nV:1", good + "\n" + good, "P:$(id)\nV:1"):
            with self.subTest(value=bad), self.assertRaises(u.UpdateError): u.parse_apk_database(bad)

    def test_multiple_index_versions_use_native_order(self):
        records="P:example\nV:9-r0\n\nP:example\nV:10-r0\n"
        calls=[]
        def compare(a,b):
            calls.append((a,b)); return "<"
        self.assertEqual(u.parse_apk_database(records, compare)["example"]["version"], "10-r0")
        self.assertEqual(calls, [("9-r0", "10-r0")])

    def test_health_thresholds_are_exact_and_do_not_mask_failure(self):
        report = {"kind":u.REPORT_KIND, "generated_at":u.timestamp(NOW - dt.timedelta(hours=30)), "findings":[], "hosts":[], "complete":True}
        verification = {"generated_at":u.timestamp(NOW - dt.timedelta(hours=30)), "findings":[]}
        self.assertEqual(u.health(report, verification, NOW), [])
        self.assertEqual(len(u.health(report, verification, NOW + dt.timedelta(seconds=1))), 2)
        verification["findings"] = [u.findings("replacement.failed", "failed", "critical")]
        self.assertIn("replacement.failed", [v["code"] for v in u.health(report, verification, NOW)])
        report["complete"] = False
        self.assertIn("discovery.incomplete", [v["code"] for v in u.health(report, verification, NOW)])

    def test_selected_release_health_keeps_excluded_vm_findings_in_inventory_only(self):
        report = {"kind": u.REPORT_KIND, "generated_at": u.timestamp(NOW),
                  "complete": True, "findings": [], "hosts": [
                      {"host": "k001-dmz", "findings": []},
                      {"host": "k001-bak", "findings": [
                          u.findings("backend.storage-unqualified", "excluded workload", "critical", "k001-bak")]},
                      {"host": "k001-iot", "findings": [
                          u.findings("replacement.stopped", "excluded stopped VM", "critical", "k001-iot")]}]}
        verification = {"generated_at": u.timestamp(NOW), "findings": []}
        self.assertEqual(len(u.health(report, verification, NOW)), 2)
        self.assertEqual(u.health(report, verification, NOW, selected_hosts={"k001-dmz"}), [])
        report['findings'] = [u.findings('discovery.partial', 'inventory incomplete', 'critical')]
        self.assertEqual([row['code'] for row in u.health(
            report, verification, NOW, selected_hosts={"k001-dmz"})], ['discovery.partial'])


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
    def test_one_branch_at_a_time(self):
        self.assertEqual(u.next_branch("v3.21", ["v3.23", "v3.24"]), "v3.21")
        self.assertEqual(u.next_branch("v3.21", ["v3.22", "v3.23"]), "v3.22")
        for value in ("edge", "latest-stable", "3.23", "v3.23/../../edge"):
            with self.assertRaises(u.UpdateError): u.next_branch(value, [])


    def test_dependencies_are_closed_acyclic_and_independent(self):
        graph = {v:[] for v in ("controller", "dom0", "dns", "artifacts", "recovery")}
        u.check_dependencies("boxa-bak", graph)
        for edge in ("boxa-bak", "missing", "artifacts"):
            bad = copy.deepcopy(graph); bad["artifacts"] = [edge]
            with self.assertRaises(u.UpdateError): u.check_dependencies("boxa-bak", bad)
        bad = copy.deepcopy(graph); bad["dns"]=["controller"]; bad["controller"]=["dns"]
        with self.assertRaises(u.UpdateError): u.check_dependencies("boxa-bak", bad)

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
        release = {"kind":"klokast.vm-release.v1", "engine_commit":"a"*40, "profile":"shared-alpine-v1", "branch":"v3.23", "architecture":"x86_64",
                   "packages":{v:"1" for v in ("linux-virt", "tailscale", "podman")}, "artifacts":artifacts, "kernel_release":"6.12-virt", "modules_release":"6.12-virt", "inputs_sha512":"b"*128,
                   "tests":{v:True for v in ("boot", "kernel_modules", "tailscale", "rootless_podman", "firewall", "application_compatibility", "no_machine_identity")}}
        release["release_sha512"] = u.digest(release)
        u.validate_release(release, "a"*40, "shared-alpine-v1", artifacts)
        for change in ({"modules_release":"old"}, {"branch":"latest-stable"}, {"engine_commit":"b"*40}, {"packages":{}}, {"tests":{}}):
            bad = {**release, **change}
            with self.subTest(change=change), self.assertRaises(u.UpdateError): u.validate_release(bad, "a"*40, "shared-alpine-v1", artifacts)
        with self.assertRaises(u.UpdateError): u.validate_release(release, "a"*40, "shared-alpine-v1", {**artifacts, "kernel":"c"*128})

    def test_no_application_release_binds_full_manifest_and_records_omitted_app_tests(self):
        manifest = [{'name': name, 'version': '1-r0', 'origin': name,
                     'architecture': 'x86_64', 'file': 'packages/' + name + '-1-r0.apk',
                     'bytes': 100, 'sha512': 'd' * 128}
                    for name in ('linux-virt', 'podman', 'tailscale')]
        inputs = {'kind': 'klokast.vm-template-inputs.v1', 'engine_commit': 'a' * 40,
                  'profile': 'shared-alpine-v1', 'branch': 'v3.24',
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
        for profile, container_tests in (('air-alpine-v1', True), ('shared-alpine-v1', False)):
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
        for profile in ('shared-alpine-v1', 'ops-alpine-v1'):
            with self.subTest(profile=profile), self.assertRaisesRegex(u.UpdateError, 'package identities differ'):
                u.no_application_release(*evidence(profile))


class ControllerTests(unittest.TestCase):
    def test_prepare_accepts_complete_stage_evidence_and_refuses_missing_or_failed_stage(self):
        cli = load_cli("platform_update_images")
        operation = 'a' * 24
        packages = [{'name': name, 'version': '1', 'origin': name, 'architecture': 'x86_64',
                     'file': 'packages/' + name + '-1.apk', 'bytes': 100, 'sha512': 'd' * 128}
                    for name in ('linux-virt', 'podman', 'tailscale')]
        inputs = {'kind': 'klokast.vm-template-inputs.v1', 'engine_commit': 'a' * 40,
                  'profile': 'shared-alpine-v1', 'branch': 'v3.23', 'architecture': 'x86_64',
                  'packages': packages}
        inputs['inputs_sha512'] = u.digest(inputs)
        for mode in ('valid', 'cleanup-failed', 'diagnostic', 'missing-stage', 'failed-stage', 'missing-identity', 'failed-identity',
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
                                         'tests': tests}}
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
                        if mode == 'diagnostic': candidate['boot_test']['application_test'] = {'tested': True}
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
                        patch.object(cli.vm_app_compatibility, 'prepare', return_value={'selection': {}}), \
                        patch.object(cli.vm_app_compatibility, 'verify_result'), \
                        patch.object(cli.secrets, 'token_hex', return_value=operation) as tokens, \
                        patch.object(cli.vm_template_inputs, 'freeze_local', return_value=inputs), \
                        patch.object(cli.vm_template_inputs, 'capsule', return_value={}) as capsule, \
                        patch.object(cli.vm_template_inputs, 'personalization_fixture'), \
                        patch.object(cli.vm_template_inputs, 'bootstrap', return_value={}) as bootstrap:
                    if mode in ('valid', 'cleanup-failed', 'diagnostic'):
                        result = cli.prepare('boxa', test_app='static-site-web' if mode == 'diagnostic' else None)
                        self.assertEqual(result['state'], 'candidate-built')
                        self.assertFalse(result['accepted'])
                        self.assertTrue(result['base_tests']['retained_data_stage'])
                        self.assertTrue(result['base_tests']['retained_identity'])
                        self.assertTrue(result['openrc_tests']['default_rootless_podman'])
                        select.assert_called_once_with('x86_64')
                        self.assertEqual(result['branch'], 'v3.23')
                        self.assertEqual(bootstrap.call_args.kwargs['tools'], cli.vm_template_inputs.BUILDER)
                        if mode == 'diagnostic':
                            cleanup.assert_not_called(); cache_cleanup.assert_not_called()
                            self.assertEqual(result['cleanup']['status'], 'not-run')
                        else:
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
                            reused = cli.prepare('boxa')
                            self.assertEqual(reused['state'], 'candidate-reused')
                            self.assertEqual(reused['operation_id'], operation)
                            self.assertEqual(reused['release_evidence_sha512'], result['release_evidence_sha512'])
                            capsule.assert_called_once(); bootstrap.assert_called_once()
                            cleanup.assert_called_once()
                    else:
                        with self.assertRaisesRegex(u.UpdateError, 'candidate or cleanup evidence'):
                            cli.prepare('boxa')
                        cleanup.assert_not_called(); cache_cleanup.assert_not_called()

    def test_scan_integrates_storage_refusals_and_catalog_without_adoption(self):
        from test_vm_storage_inventory import fact as storage_fact
        cli = load_cli()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'platform-map').mkdir()
            mapping = {'generated_at': u.timestamp(NOW), 'tailnet': {'magicdns_suffix': 'example.ts.net'},
                       'boxes': {'boxa': {'dom0': {'xen': {'available': True, 'domains': [{'name': 'bak'}]}}}}}
            (root / 'platform-map/current.json').write_text(json.dumps(mapping))
            def collect(targets, directory, log, suffix):
                value = {**storage_fact(), 'observed_at': u.timestamp(NOW),
                         'os': {'id': 'alpine', 'version_id': '3.23.0'}, 'architecture': 'x86_64',
                         'apk_database': 'P:linux-virt\nV:1\nA:x86_64\n'}
                (directory / 'boxa-bak.json').write_text(json.dumps(value))
            with patch.object(cli, 'STATE', root), patch.object(cli, 'CACHE', root), \
                    patch.object(cli, 'APPROVED_REPO', root), patch.object(cli, 'MAP', root / 'platform-map/current.json'), patch.object(cli, 'require_controller'), \
                    patch.object(cli, 'command', return_value='a' * 40), patch.object(cli, 'now', return_value=NOW), \
                    patch.object(cli, 'collect_facts', side_effect=collect), \
                    patch.object(cli, 'collect_branch', return_value={}):
                report = cli.scan(refresh=False)
            self.assertTrue(report['complete'])
            bak = next(host for host in report['hosts'] if host['host'] == 'boxa-bak')
            self.assertFalse(bak['replacement_ready'])
            self.assertFalse(bak['storage_assessment']['adoption_ready'])
            self.assertEqual(bak['storage_assessment']['volumes'][0]['catalog_match']['dataset'], 'library')
            self.assertIn('storage.adoption-unverified', {f['code'] for f in bak['findings']})
            self.assertEqual(json.loads((root / 'current.json').read_text()), report)
            stopped = next(host for host in report['hosts'] if host['host'] == 'boxa-iot')
            self.assertNotIn('storage_assessment', stopped)

    def test_collection_uses_tailnet_names_local_controller_and_preserves_stopped(self):
        cli = load_cli()
        with tempfile.TemporaryDirectory() as temporary, patch.object(cli, "command") as command, patch.object(cli.socket, "gethostname", return_value="boxa-ops"):
            root=Path(temporary)
            targets={"boxa-bak":{"role":"bak", "runtime":"running"}, "boxa-ops":{"role":"ops", "runtime":"running"}, "boxa-iot":{"role":"iot", "runtime":"stopped"}}
            cli.collect_facts(targets, root, None, "example.ts.net")
            hosts=json.loads((root / "inventory.json").read_text())["all"]["hosts"]
            self.assertNotIn("boxa-iot", hosts)
            self.assertEqual(hosts["boxa-bak"]["ansible_host"], "boxa-bak.example.ts.net")
            self.assertEqual(hosts["boxa-ops"]["ansible_connection"], "local")
            self.assertFalse(hosts['boxa-ops']['vm_update_shared_storage'])
            self.assertTrue(hosts['boxa-bak']['vm_update_shared_storage'])
            self.assertEqual(command.call_args[0][0][0], "ansible-playbook")

    def test_failed_source_reader_invalidates_the_previous_scan(self):
        cli = load_cli()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = {"kind":u.REPORT_KIND, "generated_at":u.timestamp(NOW), "hosts":[{"host":"old"}]}
            (root / "current.json").write_text(json.dumps(old))
            def command(argv, **kwargs):
                if str(argv[0]) == "git": return "a"*40
                raise u.UpdateError("source check failed")
            with patch.object(cli, "STATE", root), patch.object(cli, "CACHE", root), patch.object(cli, "require_controller"), patch.object(cli, "command", side_effect=command):
                report = cli.scan()
            self.assertFalse(report["complete"])
            self.assertEqual(report["hosts"], [])
            self.assertEqual(report["findings"][0]["code"], "discovery.failed")
            self.assertEqual(json.loads((root / "current.json").read_text()), report)

    def test_target_inventory_includes_stopped_and_unclassified_guests(self):
        cli = load_cli()
        mapping = {"boxes":{"boxa":{"machines":{"ops":{}}, "dom0":{"xen":{"available":True, "domains":[{"name":"Domain-0"}, {"name":"bak"}, {"name":"torrent"}], "config_files":["/etc/xen/iot.cfg"]}}, "app_vms":{"boxa-usr-test":{"app":"test"}}}}}
        targets = cli.targets_from_map(mapping)
        self.assertEqual(targets["boxa-bak"]["runtime"], "running")
        self.assertEqual(targets["boxa-iot"]["runtime"], "stopped")
        self.assertEqual(targets["boxa-torrent"]["role"], "unknown")
        self.assertEqual(targets["boxa-usr-test"]["role"], "dedicated")
        self.assertNotIn("boxa-Domain-0", targets)

    def test_guard_refuses_legacy_unconfigured_authority(self):
        cli = load_cli("platform_update_runtime")
        with patch.object(cli, "command", return_value=json.dumps({"active":True, "configured":False})):
            with self.assertRaises(u.UpdateError): cli.require_controller()

    def test_native_signature_failure_does_not_accept_evidence(self):
        profile = json.loads((REPO / "ansible/update-profiles/shared-alpine-v1.json").read_text())
        with patch.object(m.alpine_mirrors, "read", return_value={"primary": "https://dl-cdn.alpinelinux.org/alpine"}), tempfile.TemporaryDirectory() as temporary, patch.object(m, "fetch_json", return_value=({"release_branches":[{"rel_branch":"v3.23"}]}, "a"*128)), patch.object(m.Path, "glob", return_value=[Path("example.pub")]), patch.object(m.shutil, "copyfile"), patch.object(m.Path, "read_bytes", return_value=b"public-key"), patch.object(m, "invoke", side_effect=u.UpdateError("signature failure")):
            result = m.collect_branch("v3.23", temporary, profile, NOW)
            self.assertFalse(result["signature_verified"])
            self.assertIn("signature", result["error"])

    def test_a_failed_release_or_security_read_is_an_error_with_its_native_text(self):
        profile = json.loads((REPO / "ansible/update-profiles/shared-alpine-v1.json").read_text())
        index = io.BytesIO()
        with tarfile.open(fileobj=index, mode="w:gz") as stream:
            content = b"P:musl\nV:1.2.5-r0\nA:x86_64\n\n"
            member = tarfile.TarInfo("APKINDEX"); member.size = len(content); stream.addfile(member, io.BytesIO(content))
        def apk(argv, **kwargs):
            if "update" in argv:
                cache = Path(argv[argv.index("--cache-dir") + 1]); (cache / "APKINDEX.0.tar.gz").write_bytes(index.getvalue())
            return ""
        glob = m.Path.glob
        failure = u.UpdateError("official metadata could not be read from https://secdb.alpinelinux.org/v3.23/main.json: "
                                "URLError: <urlopen error timed out>")
        for name, reads in (("releases", [failure]), ("security", [({"release_branches": []}, "a" * 128), failure])):
            with self.subTest(read=name), tempfile.TemporaryDirectory() as temporary:
                key = Path(temporary) / "example.pub"; key.write_bytes(b"public-key")
                with patch.object(m.alpine_mirrors, "read", return_value={"primary": "https://mirrors.ustc.edu.cn/alpine"}), \
                        patch.object(m, "fetch_json", side_effect=reads), patch.object(m, "invoke", side_effect=apk), \
                        patch.object(m.Path, "glob", autospec=True,
                                     side_effect=lambda path, pattern: [key] if pattern == "*.pub" else glob(path, pattern)):
                    result = m.collect_branch("v3.23", temporary, profile, NOW)
            self.assertFalse(result["signature_verified"])
            self.assertIn("URLError: <urlopen error timed out>", result["error"])
            self.assertNotIn("security_unavailable", result); self.assertNotIn("release_metadata_unavailable", result)

    def test_duplicate_json_fields_are_rejected(self):
        with self.assertRaises(u.UpdateError): json.loads('{"enabled":false,"enabled":true}', object_pairs_hook=u.unique_object)


if __name__ == "__main__": unittest.main()
