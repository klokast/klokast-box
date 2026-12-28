"""kk air on the MacBook, and the base rules of the runner image files; klokast-air tests the workspace itself."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
sys.path.insert(0, str(ROOT / 'ansible/roles/vm-template-builder/files'))


def load(name, path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


air = load('client_air', ROOT / 'klokast-dev/lib/air.py')


class ClientTest(unittest.TestCase):
    def status(self, **kwargs):
        return dict(dict(available=True, workspace=False, maintenance=False), **kwargs)

    def test_the_only_runner_needs_no_name_and_several_are_listed(self):
        self.assertEqual(air.select(['k002-air']), 'k002-air')
        self.assertEqual(air.select(['k002-air', 'k002-air-vibe'], 'k002-air-vibe'), 'k002-air-vibe')
        with self.assertRaisesRegex(ValueError, 'name the runner: kk air NAME. The Instance declares k001-air, k002-air'):
            air.select(['k001-air', 'k002-air'])
        with self.assertRaisesRegex(ValueError, 'declares no runner'):
            air.select([])
        with self.assertRaisesRegex(ValueError, 'k003-air is not a declared runner'):
            air.select(['k001-air'], 'k003-air')

    def test_an_unusable_runner_names_its_cause(self):
        closed = self.status(maintenance=True, reservation={'operation': 'a' * 24, 'owner': 'air'})
        with patch.object(air, 'probe', return_value=closed), self.assertRaisesRegex(
                ValueError, 'k001-air is not usable: closed for runner replacement operation ' + 'a' * 24 +
                '; it opens again when that operation ends'):
            air.usable('k001-air')
        with patch.object(air, 'probe', return_value=self.status(available=False, error='SSH connection failed')), \
                self.assertRaisesRegex(ValueError, 'k001-air is not usable: SSH connection failed'):
            air.usable('k001-air')

    def test_the_instance_gives_the_runner_names(self):
        declared = {'harness': 'claude', 'privilege': 'klokast'}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'klokast-instance.json'
            value = {'schema-version': 1, 'boxes': {'k001': {}, 'k002': {}}, 'airunners': {'k002-air': declared, 'k001-air': declared}}
            path.write_text(json.dumps(value))
            self.assertEqual(air.runners(directory), ['k001-air', 'k002-air'])
            path.write_text(json.dumps(dict(value, airunners=['k001-air'])))
            with self.assertRaisesRegex(ValueError, 'must be the map'):
                air.runners(directory)

    def test_mosh_preserves_ssh_configuration_and_clients(self):
        with patch.object(air.shutil, 'which', return_value='/usr/bin/mosh'), patch.object(air.subprocess, 'run') as run:
            run.return_value.returncode = 0
            self.assertEqual(air.attach('k001-air'), 0)
            args = run.call_args.args[0]
            self.assertIn('agent@k001-air', args)
            self.assertEqual(args[-2:], [air.HELPER, 'open'])
            self.assertNotIn('-d', args)
            self.assertFalse(any('ProxyCommand' in value for value in args))

    def test_probe_separates_transport_command_timeout_and_response_failures(self):
        failures = [
            (subprocess.CompletedProcess([], 255, '', 'Permission denied'), 'SSH connection failed (exit 255): Permission denied'),
            (subprocess.CompletedProcess([], 1, '', 'cannot inspect tmux sessions: access denied'), 'remote workspace status command failed (exit 1)'),
            (subprocess.CompletedProcess([], 0, 'not JSON', ''), 'remote workspace status is invalid JSON'),
            (subprocess.CompletedProcess([], 0, '[]', ''), 'incompatible workspace status'),
            (subprocess.TimeoutExpired('ssh', 20), 'probe timed out after 20 seconds'),
            (FileNotFoundError('ssh is missing'), 'could not run the local SSH probe'),
        ]
        for result, message in failures:
            with self.subTest(message=message):
                kwargs = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
                with patch.object(air.subprocess, 'run', **kwargs):
                    value = air.probe('k001-air')
                self.assertFalse(value['available'])
                self.assertIn(message, value['error'])

    def test_probe_accepts_readiness_details_and_older_helpers(self):
        value = dict(schema_version=1, hostname='k001-air', attached=0, busy_pids=[], **self.status())
        for details in ({}, {'readiness_errors': ['runner repository is missing: /test/repo']}):
            expected = dict(value, **details)
            with patch.object(air.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(expected), '')):
                self.assertEqual(air.probe('k001-air'), expected)

    def test_list_shows_the_closing_operation_and_a_missing_prerequisite(self):
        values = {'k001-air': self.status(attached=1, busy_pids=[], maintenance=True,
                                          reservation={'operation': 'replacement-id', 'owner': 'air'}),
                  'k001-air-x': self.status(attached=0, busy_pids=[], available=False,
                                            readiness_errors=['required runner command is missing: mosh-server'])}
        with patch.object(air, 'runners', return_value=sorted(values)), patch.object(air, 'probe', side_effect=values.__getitem__), \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(air.main(['--instance', 'fixture', 'list']), 0)
        self.assertIn('k001-air available=True closed=True workspace=False attached=1 work=0 closed_by=replacement-id', output.getvalue())
        self.assertIn('error=required runner command is missing: mosh-server', output.getvalue())


class RunnerFileRules(unittest.TestCase):
    def test_runner_files_are_root_owned_and_no_home_startup_file_is_retained(self):
        import yaml
        import vm_template_inputs
        import vm_infrastructure_storage as storage
        import vm_infrastructure_personalize as personalize
        targets = (*vm_template_inputs.AIR_BASE_FILES, *vm_template_inputs.AIR_RUNNER_TARGETS)
        # The image owns these files as root files outside the retained home.
        self.assertTrue(all(name.startswith(('etc/', 'usr/local/')) for name in targets), targets)
        self.assertEqual(sorted(vm_template_inputs.AIR_RUNNER_MODES.values()), [0o644, 0o755])
        # The controller renders only the files that depend on Instance values.
        self.assertFalse([f for f in personalize.RUNNER_FILES if f.startswith(targets)])
        tasks = yaml.safe_load((ROOT / 'ansible/roles/air-candidate/tasks/main.yml').read_text())
        written = [t['ansible.builtin.copy']['dest'] for t in tasks if 'ansible.builtin.copy' in t]
        self.assertEqual(written, ['{{ air_candidate_result }}'])
        self.assertFalse(any(m in t for t in tasks for m in ('ansible.builtin.file', 'ansible.builtin.blockinfile', 'ansible.builtin.template')))
        startup = {'.bashrc', '.bash_profile', '.profile', '.tmux.conf', '.gitconfig', '.local/bin'}
        self.assertEqual(startup & set(storage.AIR_HOME), set())


if __name__ == '__main__':
    unittest.main()
