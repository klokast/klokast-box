"""kk air on the MacBook, and the base rules of the runner image files; klokast-air tests the workspace itself."""
import io
import json
import os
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


class SelectionTest(unittest.TestCase):
    def status(self, **kwargs):
        return dict(dict(available=True, workspace=False, maintenance=False), **kwargs)

    def choose(self, values, explicit=None):
        return air.choose(['k002', 'k001'], explicit, values.__getitem__)

    def instance(self, countries, llms=None, suffix='fixture.ts.net'):
        value = {'tailscale': {'tailnet-dns-name': suffix}, 'boxes': {b: {'country': c} for b, c in countries.items()}}
        if llms is not None: value['airunner-llms'] = llms
        return value

    def test_preferred_first_and_backup_only_when_it_is_not_usable(self):
        values = {'k001': self.status(), 'k002': self.status()}
        self.assertEqual(self.choose(values), 'k002')
        values['k002']['available'] = False
        with patch('sys.stderr', new_callable=io.StringIO) as notice:
            self.assertEqual(self.choose(values), 'k001')
        self.assertIn('skipped k002-air', notice.getvalue())
        values['k002']['available'] = True
        self.assertEqual(self.choose(values), 'k002')
        with self.assertRaisesRegex(ValueError, 'unavailable|probe failed'):
            values['k002']['available'] = False
            self.choose(values, explicit='k002')

    def test_a_closed_runner_is_skipped(self):
        values = {'k001': self.status(), 'k002': self.status()}
        values['k002'].update(maintenance=True, reservation={'operation': 'a' * 24, 'owner': 'dom0'})
        with patch('sys.stderr', new_callable=io.StringIO) as notice:
            self.assertEqual(self.choose(values), 'k001')
        self.assertIn('skipped k002-air: closed for dom0 update operation ' + 'a' * 24, notice.getvalue())

    def test_unsupported_country_goes_last_whatever_the_hash(self):
        for suffix in ('one.ts.net', 'two.ts.net', 'three.ts.net', 'four.ts.net'):
            order, reasons = air.preference(self.instance({'k001': 'CN', 'k002': 'FR'}, ['claude', 'codex'], suffix),
                                            ['k001', 'k002'])
            self.assertEqual(order, ['k002', 'k001'])
        self.assertIn('Anthropic and OpenAI do not support CN', reasons['k001'])
        order, reasons = air.preference(self.instance({'k001': 'AF', 'k002': 'FR'}, ['codex']), ['k001', 'k002'])
        self.assertEqual(reasons['k001'], 'supported by the LLM providers')
        order, _ = air.preference(self.instance({'k001': 'AF', 'k002': 'FR'}, ['claude']), ['k001', 'k002'])
        self.assertEqual(order, ['k002', 'k001'])

    def test_provider_country_comes_first(self):
        order, reasons = air.preference(self.instance({'k001': 'FR', 'k002': 'US', 'k003': 'DE'}, ['claude', 'codex']),
                                        ['k001', 'k002', 'k003'])
        self.assertEqual(order[0], 'k002')
        self.assertEqual(reasons['k002'], 'in US, the country of the LLM providers')

    def test_stable_hash_selects_among_equal_runners(self):
        value = self.instance({'k001': 'FR', 'k002': 'DE', 'k003': 'IT'}, ['claude'])
        first = air.preference(value, ['k001', 'k002', 'k003'])[0]
        self.assertEqual(air.preference(value, ['k003', 'k001', 'k002'])[0], first)
        self.assertEqual(sorted(first), ['k001', 'k002', 'k003'])
        # A new runner takes the first place only when its own hash wins.
        grown = air.preference(dict(value, boxes=dict(value['boxes'], k004={'country': 'ES'})),
                               ['k001', 'k002', 'k003', 'k004'])[0]
        self.assertEqual([b for b in grown if b != 'k004'], first)

    def test_unknown_client_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'unknown LLM client'):
            air.preference(self.instance({'k001': 'FR'}, ['gemini']), ['k001'])

    def test_explicit_requires_declaration(self):
        with self.assertRaisesRegex(ValueError, 'not declared'):
            self.choose({}, explicit='k003')

    def test_explicit_closed_runner_names_its_closing_operation(self):
        values = {'k001': self.status(workspace=True), 'k002': self.status()}
        values['k001'].update(maintenance=True, reservation={'operation': 'a' * 24, 'owner': 'air'})
        with self.assertRaisesRegex(ValueError, 'k001-air: closed for runner replacement operation ' + 'a' * 24 +
                                    '; it opens again when that operation ends'):
            self.choose(values, explicit='k001')

    def test_mosh_preserves_ssh_configuration_and_clients(self):
        with patch.object(air.shutil, 'which', return_value='/usr/bin/mosh'), patch.object(air.subprocess, 'run') as run:
            run.return_value.returncode = 0
            self.assertEqual(air.attach('k001'), 0)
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
                    value = air.probe('k001')
                self.assertFalse(value['available'])
                self.assertIn(message, value['error'])

    def test_probe_accepts_readiness_details_and_older_helpers(self):
        value = dict(schema_version=1, hostname='k001-air', attached=0, busy_pids=[], **self.status())
        for details in ({}, {'readiness_errors': ['runner repository is missing: /test/repo']}):
            expected = dict(value, **details)
            with patch.object(air.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(expected), '')):
                self.assertEqual(air.probe('k001'), expected)

    def test_status_shows_the_closing_operation_and_a_missing_prerequisite(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, XDG_CONFIG_HOME=temporary):
            instance = Path(temporary) / 'instance'
            instance.mkdir()
            (instance / 'klokast-instance.json').write_text(json.dumps({
                'schema-version': 1, 'tailscale': {'tailnet-dns-name': 'fixture.ts.net'},
                'boxes': {'k001': {'country': 'CN'}, 'k002': {'country': 'FR'}}, 'airunners': ['k001-air', 'k002-air'],
                'airunner-llms': ['claude', 'codex']}))
            values = {
                'k001': dict(self.status(), attached=1, busy_pids=[]),
                'k002': dict(self.status(), attached=0, busy_pids=[]),
            }
            values['k001'].update(maintenance=True, reservation={'operation': 'replacement-id', 'owner': 'air'})
            values['k002'].update(available=False, readiness_errors=['required runner command is missing: mosh-server'])
            with patch.object(air, 'probe', side_effect=values.__getitem__), patch('sys.stdout', new_callable=io.StringIO) as output:
                self.assertEqual(air.main(['--instance', str(instance), '--status']), 0)
            self.assertIn('closed=True workspace=False attached=1 work=0 closed_by=replacement-id', output.getvalue())
            self.assertIn('error=required runner command is missing: mosh-server', output.getvalue())
            self.assertTrue(output.getvalue().startswith('Preferred runner: k002-air (supported by the LLM providers)'))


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
