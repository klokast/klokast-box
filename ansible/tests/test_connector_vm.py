"""A connector VM build records what it installed; a retirement reads only that record."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'ansible/lib'), str(ROOT / 'ansible/roles/appliance/files')]
import connector_vm  # noqa: E402

SOURCE = {'repository': 'git@github.com:example/demo.git', 'commit': 'a' * 40}


def declared(name):
    vm = {'name': name, 'lv': 'lv_demo_' + name, 'memory': 512, 'vcpus': 1}
    config = {'hostname': 'boxa-' + name, 'tag': 'tag:app-demo', 'packages': [], 'files': []}
    return {'image': {}}, SOURCE, vm, config


class ConnectorVmRecordTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.calls = []
        for patch in (
                mock.patch.object(connector_vm.appliance_build, 'root', lambda kind, vm: self.root / vm['name']),
                mock.patch.object(connector_vm.appliance_build, 'build', self.fake_build),
                mock.patch.object(connector_vm.appliance_build, 'retire',
                                  lambda kind, box, hostname, tag, vm: self.calls.append(('retire', box, hostname, tag, vm['name']))),
                mock.patch.object(connector_vm.connector_source, 'copy_path', lambda app, source: self.root),
                mock.patch.object(connector_vm, 'wait_enrolled', self.fake_wait)):
            patch.start()
            self.addCleanup(patch.stop)

    def fake_wait(self, app, box, hostname, tag):
        # The record exists before the wait, so a VM that does not enroll can be retired.
        self.calls.append(('wait', hostname, tag, (self.root / hostname.removeprefix('boxa-') / 'installed.json').exists()))

    def fake_build(self, kind, box, config, spec, tag, files, vm, packages):
        (self.root / vm['name']).mkdir(exist_ok=True)
        self.calls.append(('build', box, vm['name']))

    def build(self, name):
        with mock.patch.object(connector_vm, 'context', lambda app, box: declared(name)):
            connector_vm.build('demo', 'boxa')

    def retire(self, app='demo'):
        with mock.patch.object(sys, 'argv', ['platform-connector-vm', 'retire', '--app', app, '--box', 'boxa']), \
                mock.patch.object(connector_vm, 'context', side_effect=AssertionError('retire read the Instance')):
            connector_vm.main()

    def test_a_build_records_the_installed_vm(self):
        self.build('demo')
        record = json.loads((self.root / 'demo/installed.json').read_text())
        self.assertEqual(record, {'app': 'demo', 'box': 'boxa', 'hostname': 'boxa-demo', 'tag': 'tag:app-demo',
                                  'vm': {'name': 'demo', 'lv': 'lv_demo_demo', 'memory': 512, 'vcpus': 1}})
        self.assertEqual((self.root / 'demo/installed.json').stat().st_mode & 0o777, 0o600)

    def test_a_retirement_needs_no_declaration_in_the_instance(self):
        self.build('demo')
        self.calls.clear()
        self.retire()
        self.assertEqual(self.calls, [('retire', 'boxa', 'boxa-demo', 'tag:app-demo', 'demo')])
        self.assertFalse((self.root / 'demo/installed.json').exists())
        with self.assertRaisesRegex(SystemExit, 'no VM of demo on boxa is recorded'):
            self.retire()

    def test_a_renamed_vm_retires_the_previous_name_first(self):
        self.build('demo')
        self.calls.clear()
        self.build('web')
        self.assertEqual(self.calls, [('retire', 'boxa', 'boxa-demo', 'tag:app-demo', 'demo'), ('build', 'boxa', 'web'),
                                      ('wait', 'boxa-web', 'tag:app-demo', True)])
        self.assertEqual(sorted(p.parent.name for p in self.root.glob('*/installed.json')), ['web'])

    def test_a_failed_build_keeps_the_previous_record(self):
        self.build('demo')
        with mock.patch.object(connector_vm.appliance_build, 'build', side_effect=RuntimeError('build failed')):
            with self.assertRaisesRegex(RuntimeError, 'build failed'):
                self.build('demo')
        self.assertTrue((self.root / 'demo/installed.json').exists())

    def test_a_record_of_another_app_or_an_invalid_record_is_not_used(self):
        self.build('demo')
        with self.assertRaisesRegex(SystemExit, 'no VM of other on boxa'):
            self.retire('other')
        (self.root / 'web').mkdir()
        (self.root / 'web/installed.json').write_text(json.dumps({'app': 'demo', 'box': 'boxa', 'vm': {'name': 'demo'},
                                                                  'hostname': 'x', 'tag': 'tag:app-demo'}))
        with self.assertRaisesRegex(RuntimeError, 'invalid connector VM record: .*web/installed.json'):
            self.retire()


class RevokeTest(unittest.TestCase):
    """The revocation waits only while the stopped VM still shows online (exit status 5)."""
    DEVICES = json.dumps({'devices': [{'id': '7', 'hostname': 'boxa-demo', 'tags': ['tag:app-demo']}]})

    def revoke(self, codes, clock=None):
        build = connector_vm.appliance_build
        results = iter(codes)
        calls, sleeps = [], []

        def run(argv, **kwargs):
            calls.append(argv)
            code = next(results)
            return mock.Mock(returncode=code, stdout='', stderr='' if code == 0 else 'native refusal %d' % code)
        with mock.patch.object(build.subprocess, 'check_output', return_value=self.DEVICES), \
                mock.patch.object(build.subprocess, 'run', run), \
                mock.patch.object(build.time, 'sleep', sleeps.append), \
                mock.patch.object(build.time, 'monotonic', clock or (lambda: 10.0 * len(sleeps))):
            build.revoke('boxa-demo', 'tag:app-demo')
        return calls, sleeps

    def test_the_revocation_waits_until_the_vm_shows_offline(self):
        calls, sleeps = self.revoke([5, 5, 0])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][:3], ['doas', '/usr/local/sbin/ts-device-delete-stale', '--id'])

    def test_another_refusal_stops_at_once_with_its_native_text(self):
        with self.assertRaisesRegex(RuntimeError, 'native refusal 4'):
            self.revoke([4, 0])

    def test_the_wait_has_a_deadline(self):
        with self.assertRaisesRegex(RuntimeError, 'not revoked after 120 seconds .*native refusal 5'):
            self.revoke([5] * 40)


def device(tags=('tag:app-demo',), connected=True, hostname='boxa-demo.example.ts.net'):
    return {'hostname': hostname, 'tags': list(tags), 'connectedToControl': connected}


class EnrollmentWaitTest(unittest.TestCase):
    def wait(self, answers, deadline=300):
        """Run the wait with one device list for each read; return the sleeps."""
        clock, sleeps = [0], []
        def sleep(seconds):
            sleeps.append(seconds); clock[0] += seconds
        def read():
            answer = answers.pop(0)
            if isinstance(answer, Exception): raise answer
            return answer
        with mock.patch.object(connector_vm, 'tailnet_devices', read), \
                mock.patch.object(connector_vm.time, 'monotonic', lambda: clock[0]), \
                mock.patch.object(connector_vm.time, 'sleep', sleep), \
                mock.patch.object(connector_vm, 'ENROLL_DEADLINE', deadline), \
                mock.patch('sys.stdout'):
            connector_vm.wait_enrolled('demo', 'boxa', 'boxa-demo', 'tag:app-demo')
        return sleeps

    def test_the_build_ends_when_the_control_server_reports_the_identity_connected(self):
        self.assertEqual(self.wait([[], [device(connected=False)], [device(hostname='boxa-other'), device()]]), [10, 10])
        self.assertEqual(self.wait([[device()]]), [])

    def test_no_connected_identity_at_the_deadline_fails_with_the_state_and_how_to_inspect(self):
        for answers, state in (([[]] * 40, 'has no identity'),
                               ([[device(connected=False)]] * 40, 'not connected to the control server')):
            with self.subTest(state=state), self.assertRaises(RuntimeError) as raised:
                self.wait(answers)
            self.assertIn('boxa-demo ' + state if state == 'has no identity' else state, str(raised.exception))
            self.assertIn('300 seconds', str(raised.exception))
            self.assertIn('platform-connector-vm health --app demo --box boxa', str(raised.exception))

    def test_a_wrong_identity_or_an_unreadable_list_fails_at_once(self):
        for answers, message in (([[device(tags=('tag:vm',))]], 'enrolled with the tags tag:vm, not tag:app-demo'),
                                 ([[device(), device()]], '2 Tailnet identities are named boxa-demo'),
                                 ([OSError('doas: not permitted')], 'cannot read the Tailnet devices while boxa-demo enrolls: doas: not permitted')):
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                self.wait(answers)


if __name__ == '__main__':
    unittest.main()
