"""Exercise the MacBook dispatcher without private state or network access."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class ClientDispatchTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='kk-clients-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / 'checkout with spaces'
        self.kk = self.repo / 'klokast-dev/bin/kk'
        self.kk.parent.mkdir(parents=True)
        shutil.copy2(ROOT / 'klokast-dev/bin/kk', self.kk)
        shutil.copytree(ROOT / 'klokast-dev/lib', self.repo / 'klokast-dev/lib')
        # The runner commands read the harness catalog and the runner names of the same checkout.
        (self.repo / 'ansible/lib').mkdir(parents=True, exist_ok=True)
        for name in ('harness_catalog.py', 'vm_lifecycle_roles.py'):
            shutil.copy2(ROOT / 'ansible/lib' / name, self.repo / 'ansible/lib' / name)
        self.environment = os.environ.copy()
        self.environment.update(GIT_AUTHOR_NAME='fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                                GIT_COMMITTER_NAME='fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
        # kk answers from the published main, so the worktree is a clone of a local origin.
        self.origin = self.root / 'origin.git'
        self.git('init', '--quiet', '--bare', '-b', 'main', str(self.origin))
        self.instance = self.root / 'private instance'
        self.git('init', '--quiet', '-b', 'main', str(self.instance))
        self.git('-C', str(self.instance), 'remote', 'add', 'origin', str(self.origin))
        self.value = {'schema-version': 1,
                      'tailscale': {'tailnet-dns-name': 'fixture.ts.net'},
                      'apps': {'sample-tool': {'desired-state': 'present'}}}
        self.write_instance()
        self.marker = self.root / 'client.json'
        self.environment.pop('KLOKAST_INSTANCE', None)
        self.environment['KLOKAST_TEST_MARKER'] = str(self.marker)
        self.environment['KLOKAST_TAILNET_SUFFIX'] = 'wrong.ts.net'
        self.client('sample-tool')

    def git(self, *args):
        subprocess.run(['git', *args], env=self.environment, check=True, capture_output=True)

    def write_instance(self, root=None, content=None):
        """Publish the Instance: kk refuses an unpublished worktree."""
        root = root or self.instance
        (root / 'klokast-instance.json').write_text(json.dumps(self.value) if content is None else content)
        self.git('-C', str(root), 'add', 'klokast-instance.json')
        self.git('-C', str(root), 'commit', '--quiet', '--allow-empty', '-m', 'fixture')
        self.git('-C', str(root), 'push', '--quiet', 'origin', 'HEAD:main')

    def client(self, app):
        client = self.repo / 'apps' / app / 'bin' / (app + '-client')
        client.parent.mkdir(parents=True, exist_ok=True)
        client.write_text(f'#!{sys.executable}\n' + '''import json, os, pathlib, sys
value = {"argv": sys.argv[1:], "input": sys.stdin.read(),
         "instance": os.environ["KLOKAST_INSTANCE"],
         "suffix": os.environ["KLOKAST_TAILNET_SUFFIX"]}
pathlib.Path(os.environ["KLOKAST_TEST_MARKER"]).write_text(json.dumps(value))
print("client stdout")
print("client stderr", file=sys.stderr)
sys.exit(int(os.environ.get("KLOKAST_TEST_EXIT", "0")))
''')
        client.chmod(0o755)
        return client

    def run_kk(self, *args, select=True, input=''):
        prefix = ['--instance', str(self.instance)] if select else []
        return subprocess.run([str(self.kk), *prefix, *args], env=self.environment,
                              cwd=self.root, input=input, capture_output=True,
                              text=True, check=False)

    def rejected(self, result, message):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(message, result.stderr)
        self.assertFalse(self.marker.exists())

    def test_generic_dispatch_preserves_streams_arguments_and_context(self):
        arguments = ['command', 'two words', '', '$(touch injected)', '; exit 9',
                     '--instance', 'client option', '--help']
        result = self.run_kk('app', 'sample-tool', *arguments, input='input to application\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'client stdout\n')
        self.assertEqual(result.stderr, 'client stderr\n')
        recorded = json.loads(self.marker.read_text())
        self.assertEqual(recorded['argv'], arguments)
        self.assertEqual(recorded['input'], 'input to application\n')
        self.assertEqual(recorded['instance'], str(self.instance))
        self.assertEqual(recorded['suffix'], 'fixture.ts.net')
        self.assertFalse((self.root / 'injected').exists())

    def test_a_change_published_elsewhere_is_used_without_a_manual_pull(self):
        other = self.root / 'other clone'
        self.git('clone', '--quiet', str(self.origin), str(other))
        self.value['apps']['sample-tool']['desired-state'] = 'absent'
        self.write_instance(other)
        result = self.run_kk('app', 'sample-tool', 'command')
        self.rejected(result, 'declared absent')
        self.assertIn('Instance worktree updated to GitHub main', result.stderr)

    def test_application_exit_status_is_preserved(self):
        self.environment['KLOKAST_TEST_EXIT'] = '37'
        self.assertEqual(self.run_kk('app', 'sample-tool', 'fail').returncode, 37)

    def test_environment_selection_and_explicit_precedence(self):
        self.environment['KLOKAST_INSTANCE'] = str(self.instance)
        self.assertEqual(self.run_kk('app', 'sample-tool', 'command', select=False).returncode, 0)
        self.environment['KLOKAST_INSTANCE'] = str(self.root / 'does-not-exist')
        self.assertEqual(self.run_kk('app', 'sample-tool', 'command').returncode, 0)

    def test_no_command_and_help_are_owned_by_client(self):
        for arguments in ([], ['--help']):
            with self.subTest(arguments=arguments):
                result = self.run_kk('app', 'sample-tool', *arguments)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(self.marker.read_text())['argv'], arguments)

    def test_wrapper_help_and_missing_arguments(self):
        self.assertEqual(self.run_kk('--help', select=False).returncode, 0)
        self.assertEqual(self.run_kk(select=False).returncode, 2)
        self.rejected(self.run_kk('--instance', select=False), 'needs a worktree path')
        self.rejected(self.run_kk('--bogus', select=False), 'unknown wrapper option')
        self.rejected(self.run_kk('app', 'sample-tool', select=False), 'select a private Instance')

    def test_command_help_needs_no_instance(self):
        for command in (['update', '--list', '-h'], ['update', '--help'], ['reboot', '-h'],
                        ['vpn', '-h'], ['status', '-h'], ['boots', '-h'], ['log', '-h'], ['air', '-h']):
            result = self.run_kk(*command, select=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.startswith('usage: kk ' + command[0]), result.stdout)
        self.assertIn('columns of --list:', self.run_kk('update', '-h', select=False).stdout)
        # Without help, the command still needs the Instance.
        self.rejected(self.run_kk('update', '--list', select=False), 'select a private Instance')

    def test_an_application_with_a_connector_runs_no_client_of_this_computer(self):
        # The stub shows the dispatch; test_app_operation.py tests the operation client itself.
        (self.repo / 'klokast-dev/lib/app_operation.py').write_text(
            'import sys\nprint("operation", *sys.argv[1:], sys.stdin.read())\n')
        self.value['apps']['sample-tool']['source'] = {}
        self.write_instance()
        result = self.run_kk('app', 'sample-tool', 'tunnel-token', input='value')
        self.assertEqual((result.returncode, result.stdout), (
            0, 'operation --instance %s sample-tool tunnel-token value\n' % self.instance.resolve()), result.stderr)
        self.assertFalse(self.marker.exists())
        self.value['apps']['sample-tool']['desired-state'] = 'absent'
        self.write_instance()
        self.rejected(self.run_kk('app', 'sample-tool', 'tunnel-token'), 'declared absent')

    def test_undeclared_and_absent_apps_do_not_execute(self):
        self.rejected(self.run_kk('app', 'other', 'command'), 'not declared in Instance')
        self.value['apps']['sample-tool']['desired-state'] = 'absent'
        self.write_instance()
        self.rejected(self.run_kk('app', 'sample-tool', 'command'), 'declared absent')

    def test_removed_platform_command_dispatches_no_client(self):
        self.client('platform')
        self.value['apps']['platform'] = {'desired-state': 'present'}
        self.write_instance()
        for arguments in ([], ['--help'], ['handoff'], ['maintain']):
            with self.subTest(arguments=arguments):
                self.rejected(self.run_kk('platform', *arguments), 'unknown command: platform')
                self.assertFalse(self.marker.exists())

    def test_application_named_as_a_kk_command_runs_only_through_app(self):
        for name in ('platform', 'update', 'status', 'app'):
            with self.subTest(name=name):
                self.client(name)
                self.value['apps'][name] = {'desired-state': 'present'}
                self.write_instance()
                result = self.run_kk('app', name, 'command')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(self.marker.read_text())['argv'], ['command'])
                self.marker.unlink()

    def test_short_application_form_is_rejected_with_the_new_form(self):
        self.rejected(self.run_kk('sample-tool', 'command'), 'kk app APPLICATION COMMAND')
        self.rejected(self.run_kk('app'), 'List the declared applications with: kk status')

    def test_app_list_option_is_removed(self):
        self.rejected(self.run_kk('app', '--list'), 'List them with: kk status')
        self.assertFalse(self.marker.exists())

    def test_invalid_application_names_do_not_execute(self):
        for name in ('../sample-tool', '/bin/sh', 'sample/tool', 'Sample', '.',
                     'x;touch injected', 'a' * 128):
            with self.subTest(name=name):
                self.rejected(self.run_kk('app', name, 'command'), 'invalid application name')

    def test_missing_and_nonexecutable_client(self):
        self.value['apps']['nextcloud'] = {'desired-state': 'present'}
        self.write_instance()
        self.rejected(self.run_kk('app', 'nextcloud', 'command'), 'client interface unavailable')
        self.client('sample-tool').chmod(0o644)
        self.rejected(self.run_kk('app', 'sample-tool', 'command'), 'not executable')

    def test_client_cannot_resolve_outside_application(self):
        client = self.repo / 'apps/sample-tool/bin/sample-tool-client'
        outside = self.root / 'outside-client'
        client.rename(outside)
        client.symlink_to(outside)
        self.rejected(self.run_kk('app', 'sample-tool', 'command'), 'inside its application directory')

    def test_instance_read_and_parse_errors(self):
        path = self.instance / 'klokast-instance.json'
        for content in ('{', '{"apps": {}, "apps": {}}', '{"value": NaN}',
                        '[]', '{"schema-version": true}', '{"schema-version": 2}'):
            with self.subTest(content=content):
                self.write_instance(content=content)
                self.rejected(self.run_kk('app', 'sample-tool', 'command'), 'kk:')
        path.unlink()
        self.rejected(self.run_kk('app', 'sample-tool', 'command'), 'cannot read Instance')

    def test_instance_symlink_loop_has_an_expressive_error(self):
        loop = self.root / 'loop'
        loop.symlink_to(loop)
        result = self.run_kk('--instance', str(loop), 'app', 'sample-tool', 'command', select=False)
        self.rejected(result, 'cannot read Instance')
        self.assertNotIn('Traceback', result.stderr)

    def test_invalid_dispatch_fields(self):
        for change in (lambda value: value.update(apps=[]),
                       lambda value: value['apps'].update({'sample-tool': []}),
                       lambda value: value['apps']['sample-tool'].update({'desired-state': 'other'}),
                       lambda value: value['apps'].update({'../unsafe': {'desired-state': 'present'}}),
                       lambda value: value.update(tailscale=None),
                       lambda value: value['tailscale'].update({'tailnet-dns-name': 'not-a-tailnet'})):
            with self.subTest(change=change):
                original = json.loads(json.dumps(self.value))
                change(self.value)
                self.write_instance()
                self.rejected(self.run_kk('app', 'sample-tool', 'command'), 'kk:')
                self.value = original

    def test_existing_torrent_client_uses_instance_dns(self):
        self.value['apps']['torrent'] = {'desired-state': 'present'}
        self.write_instance()
        client = self.client('torrent')
        shutil.copy2(ROOT / 'apps/torrent/bin/torrent-client', client)
        result = self.run_kk('app', 'torrent', 'status', '--to', 'boxb')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'https://boxb-torrent.fixture.ts.net\n')


if __name__ == '__main__':
    unittest.main()
