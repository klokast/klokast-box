"""The check of a connector commit that a maintainer runs before a release."""
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import re
import tempfile
import unittest
from platform_resource_test_support import REPO_ROOT
import connector_check
import connector_source
from test_connector_source import git

EXAMPLE = re.search(r'```yaml\n(schema_version: 1\napp: notes\n.*?)```', (REPO_ROOT / 'doc/connectors.md').read_text(), re.DOTALL)[1]


class ConnectorCheckTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        git(self.root, 'init', '-q', '-b', 'main')

    def commit(self, manifest=EXAMPLE, script='#!/sbin/openrc-run\nstart() {\n\treturn 0\n}\n'):
        (self.root / 'vm').mkdir(exist_ok=True)
        (self.root / 'platform-resources.yml').write_text(manifest)
        (self.root / 'vm/notes.openrc').write_text(script)
        git(self.root, 'add', '.')
        git(self.root, 'commit', '-q', '--allow-empty', '-m', 'x')

    def refused(self, message):
        shown, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(shown), redirect_stderr(errors):
            status = connector_check.main([str(self.root)])
        self.assertEqual((status, shown.getvalue()), (1, ''))
        self.assertIn(message, errors.getvalue())

    def test_the_example_of_the_document_is_a_complete_manifest(self):
        self.commit()
        lines = connector_check.check(self.root)
        self.assertIn('  Tailnet machine {box}-notes: access from group:family to {box}-notes, TCP 80', lines)
        self.assertFalse([line for line in lines if 'Leave out' in line or 'working tree' in line])

    def test_it_names_the_fields_to_leave_out_and_uncommitted_changes(self):
        self.commit(EXAMPLE.replace('      zone: dmz\n', '      zone: dmz\n      privilege: none\n').replace('    - id: web\n', '    - id: web\n      required: true\n'))
        (self.root / 'later').write_text('x')
        lines = connector_check.check(self.root)
        self.assertIn('Leave out these fields; a later release refuses them: privilege, required', lines)
        self.assertIn('The working tree has changes that are not in this commit.', lines)

    def test_it_names_the_files_that_delete_the_filter_of_the_platform(self):
        self.commit(script='#!/sbin/openrc-run\nstart() {\n\tnft flush ruleset\n}\n')
        self.assertIn('Remove `flush ruleset`: it deletes the filter of the Platform: vm/notes.openrc', connector_check.check(self.root))

    def test_it_compiles_each_value_of_each_feature(self):
        manifest = {'features': [{'id': 'door', 'type': 'boolean'}, {'id': 'size', 'type': 'integer', 'minimum': 1, 'maximum': 9},
                                 {'id': 'mode', 'type': 'enum', 'values': ['a', 'b', 'c']}, {'id': 'name', 'type': 'text'}]}
        sets = connector_check.parameter_sets(manifest)
        self.assertEqual(sets[0], {'door': False, 'size': 1, 'mode': 'a'})
        self.assertEqual(sets[-1], {'door': True, 'size': 9, 'mode': 'c'})
        for name, values in (('door', {False, True}), ('size', {1, 9}), ('mode', {'a', 'b', 'c'})):
            self.assertEqual({chosen[name] for chosen in sets}, values)
        # The grant on the operation port is refused only when the feature enables it.
        feature = 'features:\n  - {id: door, type: boolean, resource_bindings: {"true": [web]}}\n'
        self.commit(EXAMPLE.replace('resources:\n', feature + 'resources:\n').replace('tcp_ports: [80]', 'tcp_ports: [7700]'))
        self.refused('with the parameters door=true: platform-resources: ')

    RECIPE = '''        service: notes
        accounts: [{name: notes, number: 2001}, {name: web, number: 2002}]
        operations: [{id: health, input: none, rationale: The state.}]
        operation_program: {path: /etc/init.d/notes, user: notes}
'''

    def test_the_recipe_names_the_accounts_and_the_program_of_the_operations(self):
        manifest = EXAMPLE.replace('        service: notes\n', self.RECIPE).replace('/etc/init.d/notes', '/usr/local/libexec/notes')
        self.commit(manifest)
        self.assertIn('  VM server: the operation health (kk app notes health) sends no input to the VM; the controllers reach it '
                      'on TCP 7700 through the Tailnet', connector_check.check(self.root))
        for old, new, message in (
                ('path: /usr/local/libexec/notes', 'path: /usr/local/libexec/other', 'no entry of files has the target /usr/local/libexec/other'),
                ('mode: "0755"', 'mode: "0644"', 'and the mode 0755'),
                ('        operations: [{id: health, input: none, rationale: The state.}]\n', '', 'operation_program needs operations'),
                ('user: notes', 'user: root', "operation_program.user: 'root' does not match"),
                ('number: 2002', 'number: 2001', 'each account needs its own number'),
                ('name: web', 'name: notes', 'each account needs its own name'),
                ('number: 2002', 'number: 105', '105 is less than the minimum of 2000')):
            with self.subTest(new=new):
                self.commit(manifest.replace(old, new))
                self.refused(message)

    def test_it_refuses_what_a_controller_refuses(self):
        copied = connector_source.copy_text
        for manifest, script, message in (
                (EXAMPLE.replace('zone: dmz', 'zone: ops'), None, "refuses $.resources.compute.0.zone: 'ops' is not one of ["),
                (EXAMPLE.replace('target: /etc/init.d/notes', 'target: /etc/hosts'), None, "files.0.target: '/etc/hosts' does not match"),
                (EXAMPLE.replace('vm/notes.openrc', 'vm/other'), None, 'vm/other of connector commit'),
                (EXAMPLE.replace('target: /etc/init.d/notes', 'target: /usr/local/libexec/app-selftest'), None, 'belongs to the Platform'),
                (EXAMPLE, '#!/sbin/openrc-run\nstart() {\n', 'vm/notes.openrc is not a valid shell script: ')):
            with self.subTest(message=message):
                self.commit(manifest, script or '#!/sbin/openrc-run\n')
                self.refused(message)
        self.assertIs(connector_source.copy_text, copied)


if __name__ == '__main__':
    unittest.main()
