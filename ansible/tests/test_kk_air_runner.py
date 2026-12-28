"""kk air add and kk air remove: the declaration, the access list, the order and the refusals."""
import contextlib
import copy
import importlib.machinery
import importlib.util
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
sys.path.insert(0, str(ROOT / 'klokast-dev/lib'))
import air  # noqa: E402
import air_runner  # noqa: E402
import air_runner_change as change  # noqa: E402

AIR = {'harness': 'claude', 'privilege': 'klokast'}
INSTANCE = {'boxes': {'boxa': {}, 'boxb': {}}, 'airunners': {'boxb-air': AIR}}


class DeclarationTest(unittest.TestCase):
    def requested(self, instance=INSTANCE, **request):
        return change.requested(request, copy.deepcopy(instance))

    def test_the_first_runner_has_no_number_and_the_next_ones_take_the_lowest_free_one(self):
        self.assertEqual(self.requested(action='add', name='boxa-air', harness='codex'),
                         (None, {'harness': 'codex', 'privilege': 'klokast'}))
        used = dict(INSTANCE, airunners={'boxb-air': AIR, 'boxb-air-x': dict(AIR, number=2), 'boxb-air-z': dict(AIR, number=4)})
        self.assertEqual(self.requested(used, action='add', name='boxb-air-y', harness='claude')[1]['number'], 3)
        full = dict(INSTANCE, airunners={'boxb-air-n%d' % n: dict(AIR, number=n) for n in range(2, 10)})
        with self.assertRaisesRegex(change.ChangeError, 'maximum number'):
            self.requested(full, action='add', name='boxb-air-y', harness='claude')

    def test_bad_requests_are_refused(self):
        for request, message in (
                (dict(action='add', name='boxc-air', harness='claude'), 'declared box'),
                (dict(action='add', name='boxa-ops', harness='claude'), 'BOX-air'),
                (dict(action='add', name='boxb-air', harness='codex'), 'declared with the harness claude'),
                (dict(action='add', name='boxa-air', harness='claude', privilege='project'), 'also has a harness'),
                (dict(action='drop', name='boxa-air'), 'add or remove')):
            with self.subTest(request=request), self.assertRaisesRegex(change.ChangeError, message):
                self.requested(**request)
        with self.assertRaisesRegex(ValueError, "unknown harness 'mistral'; supported: claude, codex"):
            self.requested(action='add', name='boxa-air', harness='mistral')
        with self.assertRaisesRegex(change.ChangeError, 'older list'):
            self.requested(dict(INSTANCE, airunners=['boxb-air']), action='add', name='boxa-air', harness='claude')

    def test_publish_needs_the_approved_report_and_edits_only_the_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / change.klokast_instance.INSTANCE_PATH).write_text(json.dumps(INSTANCE))
            request = {'action': 'add', 'name': 'boxa-air', 'harness': 'claude'}
            report = change.prepare(request, root)
            self.assertTrue(report['changed'])
            with self.assertRaisesRegex(change.ChangeError, 'changed after the confirmation'):
                change.publish(request, root, 'x')
            with patch.object(change.air_source_change, 'publish_instance') as publish:
                change.publish(request, root, report['approval'])
            value = copy.deepcopy(INSTANCE); publish.call_args.args[2](value)
            self.assertEqual(value['airunners'], {'boxb-air': AIR, 'boxa-air': AIR})
            removal = {'action': 'remove', 'name': 'boxb-air'}
            with patch.object(change.air_source_change, 'publish_instance') as publish:
                change.publish(removal, root, change.prepare(removal, root)['approval'])
            value = copy.deepcopy(INSTANCE); publish.call_args.args[2](value)
            self.assertEqual(value['airunners'], {})


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.events, self.keys = [], [{'id': 7}]
        self.report = {'changed': True, 'approval': 'A'}
        self.found = ({'repositories': ['o/klokast-plan'], 'unpushed': {}}, None)
        self.admin, self.fail = True, None
        client, connectors = air_runner.client, air_runner.connectors

        def remote(user, host, argv, **options):
            if argv[0] == air_runner.AIRUNNER:
                # Ansible prints its output before the result.
                self.assertTrue(options.get('last_json'))
            step = Path(argv[0]).name + ' ' + argv[1]
            self.events.append((host, step))
            if step == self.fail:
                raise RuntimeError(host + ': native text')
            return self.report

        def gh(*argv):
            self.events.append(('gh', argv[-1]))
            return json.dumps({'permissions': {'admin': self.admin}})
        for target, name, value in (
                (client, 'authority', lambda instance: {'owners': {'boxa': 'boxb'}, 'platform_owner': 'boxb'}),
                (client, 'declared_boxes', lambda instance: ['boxa']), (client, 'remote', remote),
                (client, 'image_update', lambda args: self.events.append(('job', args.target)) or 0),
                (connectors, 'publish', lambda instance, owner, argv, data: self.events.append(('publish', json.loads(data)['action']))),
                (connectors, 'gh', gh), (connectors, 'confirm', lambda question: True),
                (connectors, 'grant_key', lambda repository, name: self.events.append(('grant', repository))),
                (connectors, 'deploy_keys', lambda repository, title: self.keys),
                (air, 'forget_host', lambda name: None),
                (air_runner, 'inventory', lambda name: self.found)):
            p = patch.object(target, name, value); p.start(); self.addCleanup(p.stop)

    def run_air(self, *argv, answer='boxa-air-x'):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), patch('builtins.input', return_value=answer):
            code = air.main(['--instance', 'fixture', *argv])
        return code, output.getvalue(), errors.getvalue()

    def test_add_checks_everything_then_publishes_creates_and_grants(self):
        code, output, errors = self.run_air('add', 'boxa-air-x', '--harness', 'claude', '--repo', 'o/klokast-plan')
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.events, [('gh', 'repos/o/klokast-plan'), ('boxb-ops', 'platform-connector airunner-inspect'),
                                       ('boxb-ops', 'airunner check'), ('publish', 'add'), ('job', 'boxa-air-x'),
                                       ('grant', 'o/klokast-plan')])
        for text in ('root access to the Platform', 'push to klokast/klokast-box', 'push to o/klokast-plan', 'kk air boxa-air-x'):
            self.assertIn(text, output)

    def test_a_failed_check_or_a_refusal_changes_nothing(self):
        for name, setup in (('admin', lambda: setattr(self, 'admin', False)),
                            ('dom0', lambda: (setattr(self, 'admin', True), setattr(self, 'fail', 'airunner check'))),
                            ('declared', lambda: (setattr(self, 'fail', None), self.report.update(changed=False)))):
            setup(); self.events.clear()
            with self.subTest(name=name):
                code, _, errors = self.run_air('add', 'boxa-air-x', '--harness', 'claude', '--repo', 'o/klokast-plan')
                self.assertEqual(code, 2); self.assertTrue(errors)
                self.assertFalse([e for e in self.events if e[0] in ('publish', 'job', 'grant')])
        self.report.update(changed=True); self.events.clear()
        with patch.object(air_runner.connectors, 'confirm', return_value=False):
            self.assertEqual(self.run_air('add', 'boxa-air-x', '--harness', 'claude')[0], 1)
        self.assertNotIn('publish', [e[0] for e in self.events])
        code, _, errors = self.run_air('add', 'boxa-air-x', '--harness', 'mistral')
        self.assertEqual(code, 2); self.assertIn('supported: claude, codex', errors)

    def test_remove_publishes_deletes_the_keys_and_then_the_vm(self):
        code, output, errors = self.run_air('remove', 'boxa-air-x')
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.events, [('boxb-ops', 'platform-connector airunner-inspect'), ('publish', 'remove'),
                                       ('gh', 'repos/o/klokast-plan/keys/7'), ('boxb-ops', 'airunner remove')])
        self.assertIn('boxa-air-x is removed', output)

    def test_remove_stops_for_work_that_is_not_pushed_or_unknown(self):
        for found, text in ((({'repositories': [], 'unpushed': {'/home/agent/src/a': '2 commits'}}, None), 'Not pushed: /home/agent/src/a: 2 commits'),
                            ((None, 'ssh: native text'), 'klokast runner boxa-air-x')):
            self.found = found; self.events.clear()
            with self.subTest(text=text):
                code, output, _ = self.run_air('remove', 'boxa-air-x')
                self.assertEqual(code, 1); self.assertIn(text, output); self.assertIn('--discard', output)
                self.assertNotIn('publish', [e[0] for e in self.events])
                self.assertEqual(self.run_air('remove', 'boxa-air-x', '--discard')[0], 0)

    def test_remove_needs_the_typed_name_and_continues_an_interrupted_removal(self):
        self.assertEqual(self.run_air('remove', 'boxa-air-x', answer='yes')[0], 1)
        self.assertNotIn('publish', [e[0] for e in self.events])
        self.fail = 'airunner remove'
        code, _, errors = self.run_air('remove', 'boxa-air-x')
        self.assertEqual(code, 2); self.assertIn('native text', errors); self.assertIn('finish it with `kk air remove boxa-air-x`', errors)
        self.fail = None; self.report.update(changed=False); self.found = (None, 'no answer'); self.events.clear()
        self.assertEqual(self.run_air('remove', 'boxa-air-x')[0], 0)
        self.assertEqual([e[1] for e in self.events], ['platform-connector airunner-inspect', 'airunner remove'])


class HostKeyTest(unittest.TestCase):
    def test_the_key_of_a_new_runner_comes_from_the_network_map_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path, run, lookups = Path(directory) / '.ssh/known_hosts', subprocess.run, []
            subprocess.run(['ssh-keygen', '-q', '-t', 'rsa', '-b', '3072', '-N', '', '-f', directory + '/key'], check=True)
            line = 'boxa-air-x ' + ' '.join(Path(directory, 'key.pub').read_text().split()[:2]) + '\n'
            def fake(argv, **kwargs):
                if argv[0] == 'ssh-keygen': return run(argv, **kwargs)
                lookups.append(argv[-1]); return subprocess.CompletedProcess(argv, 0, line, '')
            with patch.object(air, 'known_hosts', return_value=path), patch.object(air.subprocess, 'run', side_effect=fake):
                air.learn_host('boxa-air-x'); air.learn_host('boxa-air-x')
                self.assertEqual((path.read_text(), lookups), (line, ['boxa-air-x']))
                path.write_text('other ssh-rsa AAAA\n' + line)
                air.forget_host('boxa-air-x')
                self.assertEqual(path.read_text(), 'other ssh-rsa AAAA\n')


class InventoryTest(unittest.TestCase):
    def test_a_runner_without_a_published_host_key_gives_the_error_text(self):
        with patch.object(air, 'learn_host', side_effect=RuntimeError('matches 0 peers')), patch.object(air_runner.subprocess, 'run') as run:
            self.assertEqual(air_runner.inventory('boxa-air-x'), (None, 'matches 0 peers'))
        run.assert_not_called()

    def test_each_kind_of_lost_work_is_named(self):
        loader = importlib.machinery.SourceFileLoader('runner_connector_key_air', str(ROOT / 'klokast-dev/bin/runner-connector-key'))
        tool = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader)); loader.exec_module(tool)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); keys = root / 'keys'; sources = root / 'src'
            (keys / 'o').mkdir(parents=True); (keys / 'o/klokast-plan.pub').write_text('k')
            def git(clone, *argv):
                subprocess.run(['git', '-C', str(clone), '-c', 'user.name=t', '-c', 'user.email=t@localhost', *argv], check=True, capture_output=True)
            origin = root / 'origin'; origin.mkdir(); git(origin, 'init', '-q', '-b', 'main'); git(origin, 'commit', '-q', '--allow-empty', '-m', 'a')
            for name in ('group/clean', 'dirty'):
                (sources / name).parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(['git', 'clone', '-q', str(origin), str(sources / name)], check=True, capture_output=True)
            dirty = sources / 'dirty'; git(dirty, 'commit', '-q', '--allow-empty', '-m', 'b'); (dirty / 'new').write_text('x')
            self.assertEqual(tool.inventory(keys, sources),
                             {'repositories': ['o/klokast-plan'], 'unpushed': {str(dirty): '1 commit, 1 changed file'}})

    def test_the_command_prints_the_inventory(self):
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run([sys.executable, '-I', '-B', str(ROOT / 'klokast-dev/bin/runner-connector-key'), 'inventory'],
                                    env={'HOME': home, 'PATH': os.environ['PATH']}, capture_output=True, text=True, timeout=60)
        self.assertEqual((result.returncode, result.stderr, json.loads(result.stdout or 'null')),
                         (0, '', {'repositories': [], 'unpushed': {}}))


if __name__ == '__main__':
    unittest.main()
