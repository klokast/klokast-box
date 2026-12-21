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
                mock.patch.object(connector_vm.connector_source, 'copy_path', lambda app, source: self.root)):
            patch.start()
            self.addCleanup(patch.stop)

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
        self.assertEqual(self.calls, [('retire', 'boxa', 'boxa-demo', 'tag:app-demo', 'demo'), ('build', 'boxa', 'web')])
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


if __name__ == '__main__':
    unittest.main()
