"""A connector VM build records what it installed; a retirement reads only that record."""
import contextlib
import fcntl
import json
from pathlib import Path
import subprocess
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
    def test_the_guest_gets_only_the_compiled_values_of_its_app_on_its_box(self):
        compiled = {'managed_iot_devices': [
            {'app': 'demo', 'node': 'boxa', 'resource': 'printer', 'ipv4_address': '192.168.150.78'},
            {'app': 'demo', 'node': 'boxb', 'resource': 'printer', 'ipv4_address': '192.168.150.79'},
            {'app': 'other', 'node': 'boxa', 'resource': 'camera', 'ipv4_address': '192.168.150.80'}],
            'lan_print_services': [{'app': 'demo', 'node': 'boxa', 'subnet': '192.168.1.0/24', 'port': 631},
                                   {'app': 'other', 'node': 'boxb', 'subnet': '192.168.2.0/24', 'port': 631}],
            'tailnet_resources': [
                {'app': 'demo', 'node': 'boxa', 'grants': [{'src': 'group:family', 'tcp_ports': [8080, 80]}, {'src': 'self', 'ports': [80]}]},
                {'app': 'demo', 'node': 'boxb', 'grants': [{'src': 'group:family', 'tcp_ports': [81]}]},
                {'app': 'other', 'node': 'boxa', 'grants': [{'src': 'group:family', 'tcp_ports': [82]}]}]}
        suffix = subprocess.CompletedProcess([], 0, stdout='example.ts.net\n', stderr='')
        with mock.patch.object(connector_vm.subprocess, 'run', return_value=suffix):
            self.assertEqual(connector_vm.guest_values('demo', 'boxa', 'boxa-demo', compiled),
                             {'dns_name': 'boxa-demo.example.ts.net', 'devices': {'printer': '192.168.150.78'},
                              'lan_subnet': '192.168.1.0/24', 'tailnet_ports': [80, 8080], 'lan_ports': [631]})
            other = connector_vm.guest_values('demo', 'boxb', 'boxb-demo', compiled)
            self.assertEqual((other['lan_subnet'], other['tailnet_ports'], other['lan_ports']), ('', [81], []))
        broken = subprocess.CompletedProcess([], 1, stdout='', stderr='tailscale: not running')
        with mock.patch.object(connector_vm.subprocess, 'run', return_value=broken), \
                self.assertRaisesRegex(RuntimeError, 'tailscale: not running'):
            connector_vm.guest_values('demo', 'boxa', 'boxa-demo', compiled)

    def test_the_guest_learns_its_role_and_the_vm_on_the_other_box(self):
        specs = [{'app': 'demo', 'node': 'boxa', 'node_hostname': 'boxa-demo'}, {'app': 'demo', 'node': 'boxb', 'node_hostname': 'boxb-demo'}]
        placement = {'mode': 'active-passive', 'active': 'boxb', 'passive': 'boxa'}
        self.assertEqual(connector_vm.site(placement, 'boxa', specs, 'demo'), {'role': 'passive', 'peer': 'boxb-demo'})
        self.assertEqual(connector_vm.site(placement, 'boxb', specs, 'demo'), {'role': 'active', 'peer': 'boxa-demo'})
        for other in ({'mode': 'single-box', 'box': 'boxa'}, {'mode': 'multi-box', 'boxes': ['boxa', 'boxb']}):
            self.assertEqual(connector_vm.site(other, 'boxa', specs, 'demo'), {'role': '', 'peer': ''})

    def test_the_health_check_shows_the_answer_of_the_operation_health(self):
        spec = {'node_hostname': 'boxa-demo', 'tailnet_tag': 'tag:app-demo', 'image': {'operations': [{'id': 'health', 'input': 'none'}]}}
        peer = {'HostName': 'boxa-demo', 'Tags': ['tag:app-demo'], 'Online': True, 'TailscaleIPs': ['100.64.0.7']}
        def shown(answer, status={'Peer': {'x': peer}}, spec=spec):
            sent = []
            def exchange(address, port, request):
                sent.append((address, port, request))
                return answer
            with mock.patch.object(connector_vm.connector_operation, 'tailnet_status', lambda: status), \
                    mock.patch.object(connector_vm.connector_operation, 'exchange', exchange):
                return [(c['name'], c['state'], c['detail']) for c in connector_vm.application_health(spec)], sent
        self.assertEqual(shown(b'Copy of 03:04 UTC,\n12 files\nok\n'),
                         ([('Application', 'ok', 'Copy of 03:04 UTC, 12 files')], [('100.64.0.7', 7700, b'health\n')]))
        self.assertEqual(shown(b'The last copy is 4 days old\n')[0], [('Application', 'failed', 'The last copy is 4 days old')])
        found, sent = shown(b'ok\n', status={'Peer': {}})
        self.assertEqual((found[0][1], sent), ('failed', []))
        self.assertIn('no answer to the operation health: the controller sees 0 Tailnet machines named boxa-demo', found[0][2])
        # An application without this operation has no such check.
        self.assertEqual(shown(b'ok\n', spec=dict(spec, image={'operations': [{'id': 'publish', 'input': 'none'}]})), ([], []))

    def test_the_driver_gets_the_data_disk_and_the_guest_its_directory(self):
        guest = {'guest_name': 'node', 'memory_mb': 4096, 'vcpus': 2, 'installed': {'required_lvs': [
                 '/dev/vg0/lv_demo_node', '/dev/vg0/lv_data.demo.chain']},
                 'network_interfaces': 'iface eth0 inet static\n    gateway 192.168.200.1\n'}
        spec = {'app': 'demo', 'node': 'boxa', 'image': {'service': 'demo', 'packages': []}, 'guest_spec': guest,
                'node_hostname': 'boxa-node', 'tailnet_tag': 'tag:app-demo', 'exit_node': False, 'tailscale_port': 42002,
                'data': {'dataset': 'chain', 'lv': 'lv_data.demo.chain', 'size': '40G', 'mount': '/var/lib/data/chain'}}

        def context(spec):
            shown = subprocess.CompletedProcess([], 0, stdout=json.dumps({'app_vm_specs': [spec]}), stderr='')
            with mock.patch.object(connector_vm.platform_source, 'snapshot',
                                   return_value={'instance': {'apps': {'demo': {'source': SOURCE}}}}), \
                    mock.patch.object(connector_vm.subprocess, 'run', return_value=shown), \
                    mock.patch.object(connector_vm, 'guest_values', return_value={}):
                return connector_vm.context('demo', 'boxa')

        _, _, vm, config = context(spec)
        self.assertEqual((vm['lv'], vm['data'], config['data_dir']),
                         ('lv_demo_node', {'lv': 'lv_data.demo.chain', 'size': '40G'}, '/var/lib/data/chain'))
        _, _, vm, config = context({k: v for k, v in spec.items() if k != 'data'})
        self.assertEqual(('data' in vm, config['data_dir']), (False, ''))
        self.assertEqual(('containers_root' in vm, config['containers']), (False, []))
        images = [{'name': 'server', 'image': 'ghcr.io/team/app@sha256:' + 'a' * 64}]
        _, _, vm, config = context(dict(spec, image=dict(spec['image'], containers=images), guest_spec=dict(guest, lv_size='12G')))
        self.assertEqual((vm['containers_root'], config['containers']), ('12G', images))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.calls = []
        for patch in (
                mock.patch.object(connector_vm, 'RECORDS', self.root),
                mock.patch.object(connector_vm.appliance_build, 'build', self.fake_build),
                mock.patch.object(connector_vm.appliance_build, 'retire',
                                  lambda kind, box, hostname, tag, vm: self.calls.append(('retire', box, hostname, tag, vm['name']))),
                mock.patch.object(connector_vm.connector_source, 'copy_path', lambda app, source: self.root),
                mock.patch.object(connector_vm, 'wait_enrolled', self.fake_wait)):
            patch.start()
            self.addCleanup(patch.stop)

    def fake_wait(self, app, box, hostname, tag):
        # The record exists before the wait, so a VM that does not enroll can be retired.
        self.calls.append(('wait', hostname, tag, (self.root / (hostname.removeprefix('boxa-') + '.json')).exists()))

    def fake_build(self, kind, box, config, spec, tag, files, vm, packages):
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
        record = json.loads((self.root / 'demo.json').read_text())
        self.assertEqual(record, {'app': 'demo', 'box': 'boxa', 'hostname': 'boxa-demo', 'tag': 'tag:app-demo',
                                  'vm': {'name': 'demo', 'lv': 'lv_demo_demo', 'memory': 512, 'vcpus': 1}})
        self.assertEqual((self.root / 'demo.json').stat().st_mode & 0o777, 0o600)

    def test_a_retirement_needs_no_declaration_in_the_instance(self):
        self.build('demo')
        self.calls.clear()
        self.retire()
        self.assertEqual(self.calls, [('retire', 'boxa', 'boxa-demo', 'tag:app-demo', 'demo')])
        self.assertFalse((self.root / 'demo.json').exists())
        with self.assertRaisesRegex(SystemExit, 'no VM of demo on boxa is recorded'):
            self.retire()

    def test_a_renamed_vm_retires_the_previous_name_first(self):
        self.build('demo')
        self.calls.clear()
        self.build('web')
        self.assertEqual(self.calls, [('retire', 'boxa', 'boxa-demo', 'tag:app-demo', 'demo'), ('build', 'boxa', 'web'),
                                      ('wait', 'boxa-web', 'tag:app-demo', True)])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['web.json'])

    def test_a_failed_build_keeps_the_previous_record(self):
        self.build('demo')
        with mock.patch.object(connector_vm.appliance_build, 'build', side_effect=RuntimeError('build failed')):
            with self.assertRaisesRegex(RuntimeError, 'build failed'):
                self.build('demo')
        self.assertTrue((self.root / 'demo.json').exists())

    def test_a_record_of_another_app_or_an_invalid_record_is_not_used(self):
        self.build('demo')
        with self.assertRaisesRegex(SystemExit, 'no VM of other on boxa'):
            self.retire('other')
        (self.root / 'web.json').write_text(json.dumps({'app': 'demo', 'box': 'boxa', 'vm': {'name': 'demo'},
                                                        'hostname': 'x', 'tag': 'tag:app-demo'}))
        with self.assertRaisesRegex(RuntimeError, 'invalid connector VM record: .*web.json'):
            self.retire()


class BuildOrderTest(unittest.TestCase):
    def test_a_failed_download_leaves_the_previous_vm(self):
        build = connector_vm.appliance_build
        config = {'hostname': 'boxa-demo', 'tag': 'tag:app-demo', 'data_dir': '',
                  'containers': [{'name': 'server', 'image': 'ghcr.io/team/app@sha256:' + 'a' * 64}]}
        for failed in ('container_images.fetch', 'vm_template_inputs.freeze_local'):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                patch = lambda owner, name, value: stack.enter_context(mock.patch.object(owner, name, value))
                patch(build, 'require_controller', lambda *a: None)
                patch(build, 'root', lambda kind, vm=None: Path(directory) / 'vm')
                patch(build, 'cache', lambda: Path(directory))
                patch(build, 'mirror_stable_branch', lambda architecture: ('v3.25', None))
                patch(build.platform_source, 'implementation', lambda: {'commit': 'c' * 40, 'dirty': False})
                patch(build.platform_resource_runtime, 'vm_update_installation_lock', contextlib.nullcontext)
                patch(build.subprocess, 'check_output', lambda *a, **k: '{}')
                patch(build.vm_local_images, 'inventory', lambda *a: 'inventory')
                patch(build.container_images, 'fetch', lambda *a: [])
                changed = [patch(build, name, mock.Mock()) for name in ('playbook', 'revoke')]
                patch(getattr(build, failed.split('.')[0]), failed.split('.')[1],
                      mock.Mock(side_effect=connector_vm.UpdateError('native cut')))
                stack.enter_context(mock.patch('sys.stdout'))
                with self.assertRaisesRegex(connector_vm.UpdateError, 'native cut'):
                    build.build('app', 'boxa', config, {}, 'tag:app-demo', {}, {'name': 'demo'})
                for call in changed:
                    call.assert_not_called()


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


class ApplyJobTest(unittest.TestCase):
    COMMIT = 'f' * 40

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.jobs = Path(temporary.name)
        self.started = []
        for patch in (
                mock.patch.object(connector_vm, 'JOBS', self.jobs),
                mock.patch.object(connector_vm.platform_resource_runtime, 'require_box_owner'),
                mock.patch.object(connector_vm.platform_source, 'implementation', lambda: {'commit': self.COMMIT, 'dirty': False}),
                mock.patch.object(connector_vm, 'context'),
                mock.patch.object(connector_vm.subprocess, 'Popen', lambda argv, **options: self.started.append(argv[-3:]))):
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_job_starts_only_for_the_implementation_that_checked_the_change(self):
        record = connector_vm.start('demo', 'boxa', self.COMMIT)
        self.assertEqual((record['state'], record['step'], self.started), ('starting', 'router rules', [['worker', '--operation', record['operation']]]))
        self.assertEqual((self.jobs / record['operation'] / 'job.json').stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(RuntimeError, 'boxa-ops runs the implementation ffffffffffff, and the change was checked with aaaaaaaaaaaa'):
            connector_vm.start('demo', 'boxa', 'a' * 40)
        with mock.patch.object(connector_vm.platform_source, 'implementation', lambda: {'commit': self.COMMIT, 'dirty': True}), \
                self.assertRaisesRegex(RuntimeError, 'with local edits'):
            connector_vm.start('demo', 'boxa', self.COMMIT)
        with self.assertRaisesRegex(RuntimeError, 'invalid application name'):
            connector_vm.start('../x', 'boxa', self.COMMIT)

    def test_one_job_of_an_application_on_a_box_at_a_time(self):
        first = connector_vm.start('demo', 'boxa', self.COMMIT)
        with self.assertRaisesRegex(RuntimeError, 'the apply job %s of demo on boxa runs' % first['operation']):
            connector_vm.start('demo', 'boxa', self.COMMIT)
        connector_vm.start('other', 'boxa', self.COMMIT)
        # A job whose worker never took its lock is interrupted after the grace time; then a new one starts.
        with mock.patch.object(connector_vm.time, 'time', return_value=first['created_at'] + 61):
            self.assertEqual(connector_vm.status(first['operation'])['state'], 'interrupted')
            connector_vm.start('demo', 'boxa', self.COMMIT)

    def run_worker(self, applied=0, build=None):
        operation = connector_vm.start('demo', 'boxa', self.COMMIT)['operation']
        seen = []
        def run(argv, **options):
            seen.append((argv[1:], connector_vm.status(operation)['step']))
            return subprocess.CompletedProcess(argv, applied)
        with mock.patch.object(connector_vm.subprocess, 'run', run), \
                mock.patch.object(connector_vm.platform_source, 'snapshot',
                                  lambda: {'instance': {'apps': {'demo': {'desired-state': 'present'}}}}), \
                mock.patch.object(connector_vm, 'build', build or (lambda app, box: seen.append(('build', app, box)))):
            try:
                connector_vm.worker(operation)
            except (connector_vm.UpdateError, RuntimeError, SystemExit):
                pass
        return json.loads((self.jobs / operation / 'job.json').read_text()), seen

    def test_the_worker_applies_the_router_rules_then_builds_the_vm(self):
        record, seen = self.run_worker()
        self.assertEqual(seen, [(['--app', 'demo', '--approved-commit', self.COMMIT, '--box', 'boxa', 'apply'], 'router rules'), ('build', 'demo', 'boxa')])
        self.assertEqual((record['state'], record['step']), ('complete', 'VM build'))

    def test_a_failed_step_records_its_reason_and_the_end_of_the_log(self):
        record, seen = self.run_worker(applied=2)
        self.assertEqual(len(seen), 1)
        self.assertEqual((record['state'], record['step'], record['error']),
                         ('failed', 'router rules', 'platform-resources --app demo apply failed with exit status 2'))
        def refused(app, box):
            running = [p.parent for p in self.jobs.glob('*/job.json') if json.loads(p.read_text())['state'] == 'running']
            with open(running[0] / 'job.log', 'a') as log:
                log.write('platform-resources: the native reason\n')
            raise SystemExit(1)
        record, _ = self.run_worker(build=refused)
        self.assertEqual((record['state'], record['step'], record['error']), ('failed', 'VM build', 'the step stopped with exit status 1'))
        self.assertEqual(record['log_tail'], ['platform-resources: the native reason'])
        # A failed download of the build inputs has its own error type.
        record, _ = self.run_worker(build=mock.Mock(side_effect=connector_vm.UpdateError('cannot download x: native cut')))
        self.assertEqual((record['state'], record['error']), ('failed', 'cannot download x: native cut'))

    def test_a_running_job_without_its_worker_is_interrupted(self):
        operation = connector_vm.start('demo', 'boxa', self.COMMIT)['operation']
        directory = self.jobs / operation
        connector_vm.save(directory, dict(json.loads((directory / 'job.json').read_text()), state='running', step='VM build'))
        self.assertEqual(connector_vm.status(operation)['state'], 'interrupted')
        with open(directory / 'worker.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(connector_vm, 'worker_alive', lambda directory: True):
                self.assertEqual(connector_vm.status(operation)['state'], 'running')
        with self.assertRaisesRegex(RuntimeError, 'invalid apply operation'):
            connector_vm.status('../x')

    def test_a_removal_retires_the_recorded_vms_then_removes_the_router_rules(self):
        retired, ran = [], []
        def run(argv, **options):
            ran.append(argv[1:]); return subprocess.CompletedProcess(argv, 0)
        command = ['--box', 'boxa', 'apply-removal']
        for apps in ({}, {'demo': {'desired-state': 'absent', 'data': {'photos': {'box': 'boxa', 'retention': 'preserve'}}}}):
            retired.clear(); ran.clear()
            with mock.patch.object(connector_vm.platform_source, 'snapshot', lambda: {'instance': {'apps': apps}}), \
                    mock.patch.object(connector_vm, 'records', lambda app, box: [{'vm': {'name': 'demo'}}]), \
                    mock.patch.object(connector_vm, 'retire', lambda record: retired.append((record, list(ran)))), \
                    mock.patch.object(connector_vm.subprocess, 'run', run), mock.patch('sys.stdout'):
                operation = connector_vm.start('demo', 'boxa', self.COMMIT, 'remove')['operation']
                connector_vm.worker(operation)
            with self.subTest(apps=apps):
                # The VM goes first, while no router step has run.
                self.assertEqual(retired, [({'vm': {'name': 'demo'}}, [])])
                self.assertEqual(ran, [['--app', 'demo', '--approved-commit', self.COMMIT, *command]])
                record = connector_vm.status(operation)
                self.assertEqual((record['action'], record['state'], record['step']), ('remove', 'complete', 'router rules'))

    def test_a_removal_without_a_record_fails_while_the_tailnet_has_a_vm_of_the_application(self):
        ran = []
        def remove(devices):
            with mock.patch.object(connector_vm.platform_source, 'snapshot', lambda: {'instance': {'apps': {}}}), \
                    mock.patch.object(connector_vm, 'records', lambda app, box: []), \
                    mock.patch.object(connector_vm, 'tailnet_devices', lambda: devices), \
                    mock.patch.object(connector_vm.subprocess, 'run',
                                      lambda argv, **options: ran.append(argv) or subprocess.CompletedProcess(argv, 0)), \
                    mock.patch('sys.stdout'):
                operation = connector_vm.start('demo', 'boxa', self.COMMIT, 'remove')['operation']
                try:
                    connector_vm.worker(operation)
                except RuntimeError:
                    pass
                return connector_vm.status(operation)
        others = [{'hostname': 'boxb-demo', 'tags': ['tag:app-demo']}, {'hostname': 'boxa-other', 'tags': ['tag:app-other']}]
        record = remove(others + [{'hostname': 'boxa-web', 'tags': ['tag:app-demo']}])
        self.assertEqual((record['state'], record['step'], ran), ('failed', 'VM retirement', []))
        self.assertRegex(record['error'], 'no VM of demo on boxa is recorded in .*, but the Tailnet has boxa-web')
        # An application whose build never ran has no VM: its removal goes on.
        self.assertEqual((remove(others)['state'], len(ran)), ('complete', 1))

    def test_a_removal_never_starts_for_a_present_application(self):
        with mock.patch.object(connector_vm.platform_source, 'snapshot',
                               lambda: {'instance': {'apps': {'demo': {'desired-state': 'present'}}}}), \
                self.assertRaisesRegex(RuntimeError, 'demo is present in the Instance; publish its removal first'):
            connector_vm.start('demo', 'boxa', self.COMMIT, 'remove')
        self.assertEqual(list(self.jobs.glob('*/job.json')), [])


if __name__ == '__main__':
    unittest.main()
