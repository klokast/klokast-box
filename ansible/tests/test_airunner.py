"""The runner command of the controller: preflight, removal order and refusals."""
import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch
from test_infrastructure_guest import load, ROOT


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.cli = load('airunner_cli_test', ROOT / 'ansible/bin/airunner')
        self.view = {'registry': {'boxes': {'boxa': {}}, 'airunners': ['boxa-air']}}

    def run_cli(self, *argv, **patches):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(self.cli, 'desired', return_value=self.view))
            stack.enter_context(patch.object(self.cli.runtime, 'require_box_owner'))
            stack.enter_context(patch.object(self.cli.runtime, 'vm_update_installation_lock', side_effect=contextlib.nullcontext))
            for name, value in patches.items():
                stack.enter_context(patch.object(self.cli, name, value))
            stack.enter_context(contextlib.redirect_stdout(output)); stack.enter_context(contextlib.redirect_stderr(errors))
            return self.cli.main(list(argv)), output.getvalue(), errors.getvalue()

    def test_a_name_must_be_a_runner_of_a_declared_box(self):
        for name in ('boxa', 'boxa-ops', 'boxa-air-', 'boxa-air-UP', 'boxa-air-thirteenchars1'):
            with self.subTest(name=name), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.cli.main(['check', '--name', name])
        code, _, error = self.run_cli('check', '--name', 'boxb-air')
        self.assertEqual(code, 1); self.assertIn('box of the runner is not declared: boxb', error)

    def test_check_reads_the_git_credential_before_dom0_and_keeps_the_error(self):
        import vm_service_runtime
        with patch.object(self.cli.inputs, 'run', side_effect=RuntimeError('ksa-air-git: App is missing')), \
                patch.object(vm_service_runtime, 'step') as step:
            code, _, error = self.run_cli('check', '--name', 'boxa-air-new')
        self.assertEqual(code, 1); self.assertIn('App is missing', error); step.assert_not_called()
        with patch.object(self.cli.inputs, 'run', return_value=''), \
                patch.object(vm_service_runtime, 'step', return_value={'state': 'ready'}) as step:
            code, output, _ = self.run_cli('check', '--name', 'boxa-air-new')
        self.assertEqual((code, json.loads(output)), (0, {'state': 'ready'}))
        step.assert_called_once_with('boxa', 'air-new', 'creation-check')

    def test_removal_ends_the_git_access_first_then_the_vm_the_device_and_the_rules(self):
        import vm_service_runtime
        import vm_service_updates
        events = []
        with patch.object(vm_service_runtime, 'authority', side_effect=lambda *a: events.append(a)), \
                patch.object(self.cli.inputs, 'run', side_effect=lambda argv: events.append(argv[-3:]) or '{"key_ids": []}'), \
                patch.object(vm_service_updates, 'remove', side_effect=lambda *a: events.append('vm') or {'state': 'removed'}):
            code, output, error = self.run_cli(
                'remove', '--name', 'boxa-air-old', ansible=lambda play, values, hosts, step=None: events.append((play, values['airunner_name'], hosts)),
                network=lambda *a: events.append('network'))
        self.assertEqual(code, 0, error)
        self.assertEqual(events, [('boxa', 'air-old', 'remove'), ['revoke', '--runner', 'boxa-air-old'], 'vm',
                                  ('69-air-remove.yml', 'boxa-air-old', 'localhost'), 'network'])
        self.assertEqual(json.loads(output)['state'], 'removed')

    def test_a_declared_runner_is_not_removed(self):
        import vm_service_runtime
        view = {'instance': {'boxes': {'boxa': {}}, 'airunners': {'boxa-air': {'harness': 'claude', 'privilege': 'klokast'}}}}
        with patch.object(vm_service_runtime.platform_source, 'snapshot', return_value=view), \
                patch.object(self.cli.inputs, 'run') as run:
            code, _, error = self.run_cli('remove', '--name', 'boxa-air')
        self.assertEqual(code, 1); self.assertIn('boxa-air', error); run.assert_not_called()

    def test_a_held_operation_lock_stops_the_removal(self):
        with patch.object(self.cli, 'desired', return_value=self.view), patch.object(self.cli.runtime, 'require_box_owner'), \
                patch.object(self.cli.runtime, 'vm_update_installation_lock', side_effect=RuntimeError('operation busy')), \
                patch.object(self.cli, 'remove') as remove, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(self.cli.main(['remove', '--name', 'boxa-air-old']), 1)
        remove.assert_not_called(); self.assertIn('operation busy', error.getvalue())

    def test_network_passes_matching_compiler_metadata_to_verification(self):
        compiled = {'registry_sha512': 'a' * 128, 'compiler_version': 7}
        with patch.object(self.cli.compiler, 'compile_registry', return_value=compiled), \
                patch.object(self.cli, 'ansible') as ansible:
            self.cli.network('boxa', self.view)
        variables = ansible.call_args.args[1]
        self.assertEqual(ansible.call_args.kwargs['hosts'], 'boxa-router')
        self.assertEqual(json.loads(variables['platform_resources_desired_json']), compiled)
        self.assertEqual(variables['platform_resources_registry_sha512'], compiled['registry_sha512'])

    def test_a_step_shows_one_line_and_the_native_output_only_after_a_failure(self):
        for code in (0, 2):
            with self.subTest(code=code), contextlib.redirect_stderr(io.StringIO()) as error, patch.object(
                    self.cli.subprocess, 'run', return_value=subprocess.CompletedProcess([], code, 'TASK [x]\nfatal: native text\n')):
                if code:
                    with self.assertRaisesRegex(RuntimeError, 'exit status 2: .*native text'):
                        self.cli.ansible('p.yml', {}, hosts='boxa-router', step='removing rules')
                else:
                    self.cli.ansible('p.yml', {}, hosts='boxa-router', step='removing rules')
            self.assertEqual(error.getvalue(), 'airunner: removing rules\n' + ('TASK [x]\nfatal: native text\n' if code else ''))


if __name__ == '__main__': unittest.main()
