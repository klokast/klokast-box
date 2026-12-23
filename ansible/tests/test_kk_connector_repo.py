"""kk connector repo: a connector repository on GitHub and the push key of one runner."""
import importlib.machinery
import importlib.util
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'klokast-dev/lib'))
import connector_client as cc  # noqa: E402

loader = importlib.machinery.SourceFileLoader('runner_connector_key', str(ROOT / 'klokast-dev/bin/runner-connector-key'))
runner = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(runner)

KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5' + 'A' * 48


class RunnerKeyTest(unittest.TestCase):
    def test_the_runner_makes_one_key_per_repository_and_deletes_it(self):
        with tempfile.TemporaryDirectory() as directory:
            keys = Path(directory) / 'klokast-connectors'
            first = runner.public('klokast/klokast-print', keys)
            self.assertTrue(first['public_key'].startswith('ssh-ed25519 '))
            self.assertEqual(first['path'], str(keys / 'klokast/klokast-print'))
            self.assertEqual(oct((keys / 'klokast').stat().st_mode & 0o777), '0o700')
            self.assertEqual(runner.public('klokast/klokast-print', keys), first)
            self.assertEqual(runner.delete('klokast/klokast-print', keys), {'deleted': True})
            self.assertFalse((keys / 'klokast').exists())
            self.assertEqual(runner.delete('klokast/klokast-print', keys), {'deleted': False})
            for bad in ('klokast', 'klokast/../x', '../x/y', 'klokast/x.git', 'a/b/c', '-x/y'):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    runner.key_path(bad, keys)


class RepoCommandTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.instance = Path(directory.name)
        (self.instance / 'klokast-instance.json').write_text(json.dumps({
            'schema-version': 1, 'tailscale': {'tailnet-dns-name': 'example.ts.net'},
            'airunners': ['k002-air'], 'boxes': {'k002': {}}}))
        self.calls, self.keys = [], []
        patcher = mock.patch.object(cc.subprocess, 'run', side_effect=self.run_command)
        patcher.start(); self.addCleanup(patcher.stop)
        for name, value in (('which', lambda name: '/opt/homebrew/bin/gh'),):
            patcher = mock.patch.object(cc.shutil, name, side_effect=value); patcher.start(); self.addCleanup(patcher.stop)

    def run_command(self, argv, **kwargs):
        self.calls.append(argv)
        out = lambda value: subprocess.CompletedProcess(argv, 0, stdout=json.dumps(value), stderr='')
        if argv[0] == 'ssh':
            action = argv[-1].split()[4]
            return out({'public_key': KEY, 'path': '/x'} if action == 'public' else {'deleted': True})
        if argv[:2] == ['gh', 'api'] and len(argv) == 3:
            return out(self.keys)
        return out({})

    def kk(self, *argv, answer='y'):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cc.sys.stdin, 'isatty', return_value=True), mock.patch('builtins.input', return_value=answer), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = cc.main(['--instance', str(self.instance), 'repo', *argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def github(self):
        return [call[1:] for call in self.calls if call[0] == 'gh']

    def test_create_confirms_then_creates_and_adds_a_write_key_of_the_runner(self):
        code, out, err = self.kk('create', 'klokast/klokast-print', '--runner', 'k002-air')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('Visibility: public', out)
        self.assertEqual(self.github(), [
            ['repo', 'create', 'klokast/klokast-print', '--public', '--description', 'Klokast connector'],
            ['api', 'repos/klokast/klokast-print/keys'],
            ['api', '--method', 'POST', 'repos/klokast/klokast-print/keys', '-f', 'title=klokast runner k002-air',
             '-f', 'key=' + KEY, '-F', 'read_only=false']])
        # The repository exists before the runner makes its key.
        self.assertEqual([call[0] for call in self.calls], ['gh', 'ssh', 'gh', 'gh'])
        self.assertEqual(self.calls[1][-2:], ['agent@k002-air', 'python3 -I -B ' + cc.RUNNER_TOOL + ' public klokast/klokast-print'])
        self.assertIn('k002-air can push to klokast/klokast-print with its deploy key SHA256:', out)

    def test_a_refusal_changes_nothing(self):
        code, out, _ = self.kk('create', 'klokast/klokast-print', '--runner', 'k002-air', answer='n')
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('Nothing was changed.', out)

    def test_grant_keeps_the_same_key_and_refuses_another_one(self):
        self.keys = [{'id': 7, 'title': 'klokast runner k002-air', 'key': KEY, 'read_only': False}]
        code, out, _ = self.kk('grant', 'klokast/klokast-exit', '--runner', 'k002-air')
        self.assertEqual(code, 0)
        self.assertIn('(already granted)', out)
        self.assertEqual(self.github(), [['api', 'repos/klokast/klokast-exit/keys']])
        self.keys = [{'id': 7, 'title': 'klokast runner k002-air', 'key': KEY[:-1] + 'B', 'read_only': False}]
        code, _, err = self.kk('grant', 'klokast/klokast-exit', '--runner', 'k002-air')
        self.assertEqual(code, 2)
        self.assertIn('another deploy key titled "klokast runner k002-air" (ID 7)', err)

    def test_revoke_deletes_the_github_key_before_the_runner_key(self):
        self.keys = [{'id': 7, 'title': 'klokast runner k002-air', 'key': KEY, 'read_only': False},
                     {'id': 8, 'title': 'other', 'key': KEY, 'read_only': True}]
        code, out, _ = self.kk('revoke', 'klokast/klokast-print', '--runner', 'k002-air')
        self.assertEqual(code, 0)
        kinds = [('gh-delete' if c[:4] == ['gh', 'api', '--method', 'DELETE'] else c[0]) for c in self.calls if c[0] != 'gh' or len(c) > 3]
        self.assertEqual(kinds, ['gh-delete', 'ssh'])
        self.assertEqual(self.github()[-1], ['api', '--method', 'DELETE', 'repos/klokast/klokast-print/keys/7'])
        self.assertIn('its key for klokast/klokast-print is deleted', out)

    def test_an_undeclared_runner_or_a_bad_name_runs_nothing(self):
        for argv, message in ((('grant', 'klokast/x', '--runner', 'k009-air'), 'not a declared runner; the Instance declares k002-air'),
                              (('grant', 'klokast/x.git', '--runner', 'k002-air'), 'must be OWNER/NAME')):
            code, _, err = self.kk(*argv)
            self.assertEqual(code, 2)
            self.assertIn(message, err)
        self.assertEqual(self.calls, [])

    def test_a_github_error_keeps_its_native_text(self):
        def refuse(argv, **kwargs):
            self.calls.append(argv)
            if argv[:2] == ['gh', 'repo']:
                return subprocess.CompletedProcess(argv, 1, stdout='', stderr='GraphQL: klokast-mac cannot create a repository for klokast.')
            return self.run_command(argv)
        cc.subprocess.run.side_effect = refuse
        code, _, err = self.kk('create', 'klokast/klokast-print', '--runner', 'k002-air')
        self.assertEqual(code, 2)
        self.assertIn('`gh repo create klokast/klokast-print` failed with exit status 1: GraphQL: klokast-mac cannot create', err)


if __name__ == '__main__':
    unittest.main()
