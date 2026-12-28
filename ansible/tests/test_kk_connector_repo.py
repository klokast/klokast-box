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

KEY = 'ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBApgPRl+yABFRENbK3ean/U1RbA/D/pr3TX1DtnmXkuN4/SiqCT0F4iUhAbXSTZ04G0k/8pfCcYw+p2r90C3T6V8aFD7VD0yN3Qx8i4S5ARf5iwYJl457l51xYAhJ4SXDQ=='


class RunnerKeyTest(unittest.TestCase):
    def test_the_runner_makes_one_key_per_repository_and_deletes_it(self):
        with tempfile.TemporaryDirectory() as directory:
            keys = Path(directory) / 'klokast-connectors'
            first = runner.public('klokast/klokast-print', keys)
            self.assertTrue(cc.runner_key_valid(first['public_key']), first['public_key'])
            self.assertEqual(first['path'], str(keys / 'klokast/klokast-print'))
            self.assertEqual(oct((keys / 'klokast').stat().st_mode & 0o777), '0o700')
            self.assertEqual(runner.public('klokast/klokast-print', keys), first)
            self.assertEqual(runner.delete('klokast/klokast-print', keys), {'deleted': True})
            self.assertFalse((keys / 'klokast').exists())
            self.assertEqual(runner.delete('klokast/klokast-print', keys), {'deleted': False})
            # The clone pushes with this key and its key type only.
            clone = Path(directory) / 'clone'
            subprocess.run(['git', 'init', '-q', str(clone)], check=True)
            runner.public('klokast/klokast-print', keys)
            runner.configure('klokast/klokast-print', clone, keys)
            config = lambda name: subprocess.run(['git', '-C', str(clone), 'config', '--get', name], capture_output=True,
                                                 text=True).stdout.strip()
            self.assertEqual(config('remote.origin.url'), 'git@github.com:klokast/klokast-print.git')
            command = config('core.sshCommand')
            self.assertIn('-i %s -o IdentitiesOnly=yes' % (keys / 'klokast/klokast-print'), command)
            self.assertIn('-o PubkeyAcceptedAlgorithms=ecdsa-sha2-nistp384', command)
            self.assertNotIn('ed25519', command)
            self.assertIn('-o KexAlgorithms=mlkem768x25519-sha256', command)
            runner.delete('klokast/klokast-print', keys)
            with self.assertRaisesRegex(RuntimeError, r'no ecdsa-sha2-nistp384 key for klokast/klokast-print \(it has none\)'):
                runner.configure('klokast/klokast-print', clone, keys)
            for bad in ('klokast', 'klokast/../x', '../x/y', 'klokast/x.git', 'a/b/c', '-x/y'):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    runner.key_path(bad, keys)


class RepoCommandTest(unittest.TestCase):
    def setUp(self):
        known = mock.patch.object(cc.air, 'learn_host'); known.start(); self.addCleanup(known.stop)
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.instance = Path(directory.name)
        (self.instance / 'klokast-instance.json').write_text(json.dumps({
            'schema-version': 1, 'tailscale': {'tailnet-dns-name': 'example.ts.net'},
            'airunners': {'k002-air': {'harness': 'claude', 'privilege': 'klokast'}}, 'boxes': {'k002': {}}}))
        self.calls, self.keys, self.held = [], [], {}
        patcher = mock.patch.object(cc.subprocess, 'run', side_effect=self.run_command)
        patcher.start(); self.addCleanup(patcher.stop)
        for name, value in (('which', lambda name: '/opt/homebrew/bin/gh'),):
            patcher = mock.patch.object(cc.shutil, name, side_effect=value); patcher.start(); self.addCleanup(patcher.stop)

    def run_command(self, argv, **kwargs):
        self.calls.append(argv)
        out = lambda value: subprocess.CompletedProcess(argv, 0, stdout=json.dumps(value), stderr='')
        if argv[0] == 'ssh' and argv[-1].startswith('find .ssh '):
            return subprocess.CompletedProcess(argv, 0, stderr='', stdout=''.join(
                '.ssh/klokast-connectors/%s.pub:%s\n' % item for item in self.held.items()))
        if argv[0] == 'ssh':
            action = argv[-1].split()[4]
            return out({'public_key': KEY, 'path': '/x'} if action == 'public' else {'deleted': True})
        if argv[:2] == ['gh', 'api'] and len(argv) == 3:
            return out(self.keys)
        return out({})

    def kk(self, *argv, answer='y'):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cc.sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value=answer) as question, redirect_stdout(stdout), redirect_stderr(stderr):
            code = cc.main(['--instance', str(self.instance), 'repo', *argv])
        self.asked = question.called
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

    def test_create_without_a_runner_gives_no_key(self):
        code, out, err = self.kk('create', 'family/klokast-site', '--description', 'Family website')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('Push access: only your GitHub access; no runner gets a key', out)
        self.assertEqual(self.calls, [['gh', 'repo', 'create', 'family/klokast-site', '--public', '--description', 'Family website']])
        for action in ('grant', 'revoke'):
            with self.subTest(action=action), self.assertRaises(SystemExit):
                self.kk(action, 'family/site')
        self.assertEqual(len(self.calls), 1)

    def test_a_refusal_changes_nothing(self):
        code, out, _ = self.kk('create', 'klokast/klokast-print', '--runner', 'k002-air', answer='n')
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('Nothing was changed.', out)

    def test_a_new_grant_asks_before_the_runner_makes_its_key(self):
        code, out, err = self.kk('grant', 'klokast/klokast-exit', '--runner', 'k002-air', answer='n')
        self.assertEqual((code, err, self.asked), (1, '', True))
        self.assertIn('Nothing was changed.', out)
        # Only reads: the public keys of the runner, then the deploy keys.
        self.assertEqual([call[0] for call in self.calls], ['ssh', 'gh'])
        self.assertTrue(self.calls[0][-1].startswith('find .ssh '))
        self.assertEqual(self.github(), [['api', 'repos/klokast/klokast-exit/keys']])
        code, out, err = self.kk('grant', 'klokast/klokast-exit', '--runner', 'k002-air')
        self.assertEqual((code, err, self.asked), (0, '', True))
        self.assertEqual(self.github()[-1][:4], ['api', '--method', 'POST', 'repos/klokast/klokast-exit/keys'])
        self.assertNotIn('already granted', out)

    def test_a_grant_that_exists_or_would_fail_asks_nothing(self):
        repository, revoke = 'klokast/klokast-exit', 'kk connector repo revoke klokast/klokast-exit --runner k002-air, then kk connector repo grant'
        deploy = lambda **change: [{'id': 7, 'title': 'klokast runner k002-air', 'key': KEY, 'read_only': False, **change}]
        ed25519 = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5' + 'A' * 48
        absent = 'has a deploy key titled "klokast runner k002-air" (ID 7), but k002-air does not have that key. Replace it: ' + revoke
        for name, held, keys, message in (
                ('granted', KEY, deploy(), None),
                ('the runner has no key', None, deploy(), absent),
                ('the runner has another key', KEY, deploy(key=KEY[:-3] + 'A=='), absent),
                ('read-only', KEY, deploy(read_only=True), 'is read-only. Replace it: ' + revoke),
                ('old key type', ed25519, [], 'k002-air has a ssh-ed25519 key for klokast/klokast-exit, not ecdsa-sha2-nistp384. '
                                              'Replace it: ' + revoke)):
            with self.subTest(name):
                self.calls, self.keys, self.held = [], keys, {repository: held} if held else {}
                code, out, err = self.kk('grant', repository, '--runner', 'k002-air')
                self.assertFalse(self.asked)
                self.assertEqual(code, 2 if message else 0)
                self.assertIn(message or '', err)
                self.assertEqual('(already granted)' in out, message is None)
                # Nothing was changed: no key helper on the runner, no write to GitHub.
                self.assertNotIn(cc.RUNNER_TOOL, str(self.calls))
                self.assertNotIn('--method', str(self.calls))

    def test_a_grant_to_a_runner_that_does_not_answer_names_it_and_asks_nothing(self):
        cc.subprocess.run.side_effect = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 255, stdout='', stderr='ssh: timed out')
        code, _, err = self.kk('grant', 'klokast/klokast-exit', '--runner', 'k002-air')
        self.assertEqual((code, self.asked), (2, False))
        self.assertIn('k002-air: its keys were not read, so nothing was changed: ssh: timed out', err)

    def test_the_grant_checks_the_key_again_after_the_question(self):
        # `kk air add` and `create` grant without the check before the question.
        self.keys = [{'id': 7, 'title': 'klokast runner k002-air', 'key': KEY, 'read_only': True}]
        with self.assertRaisesRegex(RuntimeError, 'is read-only'):
            cc.grant_key('klokast/klokast-exit', 'k002-air')
        self.assertNotIn('--method', str(self.calls))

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

    def test_create_refuses_a_name_without_the_klokast_prefix_and_says_why(self):
        code, out, err = self.kk('create', 'klokast/air', '--runner', 'k002-air')
        self.assertEqual(code, 2)
        self.assertIn("the repository name 'air' does not start with 'klokast-'", err)
        self.assertIn('Nothing was created. Use, for example: kk connector repo create klokast/klokast-air', err)
        self.assertEqual(self.calls, [])
        # An existing repository keeps its name: grant and revoke do not check it.
        self.assertNotIn('does not start with', self.kk('grant', 'klokast/air', '--runner', 'k002-air')[2])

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


class RepoListTest(unittest.TestCase):
    """kk connector repo list: a grant is valid when GitHub and the runner have the same key."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.instance = Path(directory.name)
        static = {'repository': 'https://github.com/klokast/klokast-static', 'commit': 'c' * 40}
        (self.instance / 'klokast-instance.json').write_text(json.dumps({
            'schema-version': 1, 'boxes': {'k001': {}, 'k002': {}}, 'airunners': {'k001-air': {}, 'k002-air': {}},
            'apps': {'static-site': {'desired-state': 'present', 'source': static,
                                     'features': {'repository': 'https://github.com/fam/site-a', 'size': 3}}}}))
        subprocess.run(['git', 'init', '-q', str(self.instance)], check=True)
        subprocess.run(['git', '-C', str(self.instance), 'remote', 'add', 'origin',
                        'ssh://git@ssh.github.com:443/fam/klokast-instance.git'], check=True)
        self.repositories = {'fam/klokast-instance': 'ADMIN', 'fam/site-a': 'ADMIN', 'klokast/klokast-static': 'ADMIN',
                             'klokast/klokast-air': 'ADMIN', 'klokast/klokast-exit': 'ADMIN'}
        self.keys = {'fam/klokast-instance': [self.key('k002-ops', 'OPS', read_only=True)],
                     'fam/site-a': [self.key('klokast runner k002-air', 'A', last_used='2026-12-28T01:02:03Z')],
                     'klokast/klokast-air': [self.key('klokast runner k002-air', 'AIR')]}
        self.held = {'k001-air': {}, 'k002-air': {'fam/site-a': 'A', 'klokast/air': 'AIR'}}
        self.calls = []
        for target, name, value in ((cc.air, 'learn_host', None), (cc.shutil, 'which', '/usr/bin/gh')):
            patcher = mock.patch.object(target, name, return_value=value); patcher.start(); self.addCleanup(patcher.stop)
        self.real = subprocess.run

    @staticmethod
    def key(title, value, read_only=False, last_used=None):
        return {'id': 7, 'title': title, 'key': 'ecdsa-sha2-nistp384 ' + value, 'read_only': read_only, 'last_used': last_used}

    def row(self, name):
        return {'nameWithOwner': name, 'visibility': 'PUBLIC', 'isArchived': False, 'viewerPermission': self.repositories[name]}

    def run_command(self, argv, **kwargs):
        if argv[0] == 'git':
            return self.real(argv, **kwargs)
        self.calls.append(argv)
        done = lambda text: subprocess.CompletedProcess(argv, 0, stdout=text, stderr='')
        if argv[0] == 'ssh':
            held = self.held[argv[-2].removeprefix('agent@')]
            if held is None:
                return subprocess.CompletedProcess(argv, 255, stdout='', stderr='ssh: connect timed out')
            return done(''.join('.ssh/klokast-connectors/%s.pub:ecdsa-sha2-nistp384 %s agent@x\n' % item for item in held.items()))
        if argv[1:3] == ['repo', 'list']:
            return done(json.dumps([self.row(name) for name in self.repositories if name.startswith(argv[3] + '/')]))
        if argv[1:3] == ['repo', 'view']:
            return done(json.dumps(self.row({'klokast/air': 'klokast/klokast-air'}[argv[3]])))
        self.assertEqual((argv[:2], len(argv)), (['gh', 'api'], 3))  # a read
        return done(json.dumps(self.keys.get(argv[2][len('repos/'):-len('/keys')], [])))

    def list(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cc.subprocess, 'run', side_effect=self.run_command), redirect_stdout(stdout), redirect_stderr(stderr):
            code = cc.main(['--instance', str(self.instance), 'repo', 'list'])
        self.assertEqual(stderr.getvalue(), '')
        text = stdout.getvalue()
        return code, text, {line.split()[0]: [cell for cell in line.split('  ') if cell.strip()] for line in text.splitlines() if '/' in line.split(' ')[0]}

    def cells(self, rows, name):
        return [cell.strip() for cell in rows[name]][1:]

    def test_each_repository_shows_its_use_and_the_access_of_each_runner(self):
        code, text, rows = self.list()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.cells(rows, 'fam/site-a'), ['public', 'static-site content', '-', 'push, used 2026-12-28', '-'])
        self.assertEqual(self.cells(rows, 'fam/klokast-instance'), ['public', 'Instance', '-', '-', 'k002-ops (read, never used)'])
        self.assertEqual(self.cells(rows, 'klokast/klokast-static'), ['public', 'static-site', '-', '-', '-'])
        self.assertEqual(self.cells(rows, 'klokast/klokast-exit'), ['public', '-', '-', '-', '-'])
        self.assertLess(text.index('# Family repositories (fam)'), text.index('# Klokast repositories (klokast)'))

    def test_a_renamed_repository_keeps_its_grant_and_names_the_revoke_command(self):
        code, text, rows = self.list()
        self.assertEqual((code, self.cells(rows, 'klokast/klokast-air')[3]), (0, 'push, never used'))
        self.assertIn('Warning: klokast/klokast-air: k002-air keeps its key under the old name; revoke it with '
                      '`kk connector repo revoke klokast/air --runner k002-air`', text)

    def test_a_grant_with_one_side_missing_needs_attention(self):
        self.held['k002-air'] = {'klokast/air': 'AIR', 'klokast/klokast-exit': 'EXIT'}
        code, text, rows = self.list()
        self.assertEqual((code, self.cells(rows, 'fam/site-a')[3]), (1, 'broken'))
        self.assertIn('fam/site-a: k002-air does not have the private key of its deploy key', text)
        self.assertEqual(self.cells(rows, 'klokast/klokast-exit')[3], '-')
        self.assertIn('klokast/klokast-exit: k002-air has a key that GitHub does not accept', text)

    def test_a_key_of_an_undeclared_runner_names_its_deletion(self):
        self.keys['klokast/klokast-exit'] = [self.key('klokast runner k009-air', 'OLD')]
        code, text, _ = self.list()
        self.assertEqual(code, 1)
        self.assertIn('`gh api --method DELETE repos/klokast/klokast-exit/keys/7`', text)

    def test_what_cannot_be_read_is_unknown_with_its_cause_not_absent(self):
        self.held['k002-air'] = None
        self.repositories['klokast/klokast-exit'] = 'READ'
        code, text, rows = self.list()
        self.assertEqual(code, 1)
        self.assertIn('k002-air: its keys were not read: ssh: connect timed out', text)
        self.assertEqual(self.cells(rows, 'fam/site-a')[3], 'push, used 2026-12-28 (runner not read)')
        self.assertEqual(self.cells(rows, 'klokast/klokast-exit')[2:], ['?', '?', '?'])
        self.assertIn('not an administrator of these repositories, so it cannot read their grants: klokast/klokast-exit', text)
        self.assertNotIn(['gh', 'api', 'repos/klokast/klokast-exit/keys'], self.calls)


class NewRpcauthTest(unittest.TestCase):
    """kk connector --new-rpcauth: the password stays on the Mac and in Apple Passwords."""

    def test_the_line_is_the_one_of_bitcoin_core(self):
        # The vector of test/functional/rpc_users.py of Bitcoin Core v32.1.
        self.assertEqual(cc.rpcauth_line('rt', 'cA773lm788buwYe4g4WT+05pKyNruVKjQ25x3n0DQcM=', '93648e835a54c573682c2eb19f882535'),
                         'rt:93648e835a54c573682c2eb19f882535$7681e9c5b74bdd85e78166031d2058e1069b3ed7ed967c93fc63abba06f31144')

    def run_add(self, pasted, confirmed=True, extra=()):
        clips, remote = [], []
        def fake_remote(user, host, argv, data=None, **_):
            remote.append((argv[-1] if argv[-1] in ('inspect',) else argv[1], json.loads(data) if data else None))
            if argv[1] == 'inspect':
                return {'confirm': True, 'approval': 'a', 'source': {}, 'request': json.loads(data)}
            if argv[1] == 'sync':
                return {}
            raise RuntimeError('the fake publication failed')
        argv = ['add', 'bitcoin', '--repository', 'https://example.com/b', '--commit', 'c' * 40, '--box', 'k002',
                '--new-rpcauth', 'rpcauth=sparrow', *extra]
        with mock.patch.object(cc.client, 'authority', return_value={'platform_owner': 'k002'}), \
                mock.patch.object(cc.client, 'declared_controllers', return_value=['k002']), \
                mock.patch.object(cc.client, 'remote', side_effect=fake_remote), \
                mock.patch.object(cc, 'show'), mock.patch.object(cc, 'confirm', return_value=confirmed), \
                mock.patch.object(cc, 'clipboard', side_effect=clips.append), \
                mock.patch.object(cc.sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value=''), \
                mock.patch.object(cc.getpass, 'getpass', side_effect=lambda prompt: pasted(clips)), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cc.main(argv)
        return code, clips, remote, err.getvalue()

    def test_a_correct_copy_publishes_only_the_rpcauth_line(self):
        code, clips, remote, err = self.run_add(lambda clips: clips[0])
        # The fake publication fails after the check: the request was sent to publish.
        self.assertIn('the fake publication failed', err)
        password = clips[0]
        self.assertEqual((len(password), clips[1:]), (43, ['']))
        request = remote[0][1]
        line = request['features']['rpcauth']
        self.assertRegex(line, r'^sparrow:[0-9a-f]{32}\$[0-9a-f]{64}$')
        self.assertNotIn(password, json.dumps(request))
        salt = line.split(':')[1].split('$')[0]
        self.assertEqual(cc.rpcauth_line('sparrow', password, salt), line)

    def test_a_wrong_copy_or_a_refusal_publishes_nothing(self):
        code, clips, remote, err = self.run_add(lambda clips: 'other')
        self.assertEqual(code, 2)
        self.assertIn('the pasted password differs from the new one; nothing was published', err)
        self.assertEqual([step for step, _ in remote], ['inspect', 'sync'])
        self.assertEqual(clips[1:], [''])
        code, clips, remote, _ = self.run_add(lambda clips: clips[0], confirmed=False)
        self.assertEqual((code, clips, [step for step, _ in remote]), (1, [], ['inspect']))

    def test_bad_arguments_make_no_password(self):
        for extra, message in ((('--set', 'rpcauth=x'), 'with --set or with --new-rpcauth, not both'),
                               (('--new-rpcauth', 'other=b'), 'give --new-rpcauth once')):
            code, clips, remote, err = self.run_add(lambda clips: clips[0], extra=extra)
            self.assertEqual((code, clips, remote), (2, [], []))
            self.assertIn(message, err)
        with self.assertRaisesRegex(ValueError, 'ID=USER'):
            cc.new_rpcauth(['rpcauth=a b'])


class ApplyStopTest(unittest.TestCase):
    def test_a_stopped_apply_names_the_publication_and_the_remaining_steps(self):
        def fake_remote(user, host, argv, data=None, **_):
            if argv[1] == 'inspect':
                return {'confirm': False, 'approval': 'a', 'source': {}, 'request': json.loads(data)}
            if argv[1] == 'sync':
                return {}
            if argv[1] == 'publish':
                return {'changed': True, 'commit': '59fd2e655d37' + '0' * 28, 'implementation': 'd' * 40,
                        'vm_boxes': ['k002'], 'previous_boxes': []}
            raise RuntimeError('k002-ops: the command failed with exit status 1')
        with mock.patch.object(cc.client, 'authority', return_value={'platform_owner': 'k002'}), \
                mock.patch.object(cc.client, 'declared_controllers', return_value=['k002']), \
                mock.patch.object(cc.client, 'remote', side_effect=fake_remote), mock.patch.object(cc, 'show'), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cc.main(['update', 'bitcoin', '--commit', 'c' * 40])
        self.assertEqual(code, 2)
        text = err.getvalue()
        self.assertIn('the Instance is published (59fd2e655d37), but the apply stopped: k002-ops: the command failed', text)
        network = text.index('platform-apply network --json')
        job = text.index('platform-connector-vm apply --app bitcoin --box k002 --commit ' + 'd' * 40)
        self.assertLess(network, job)
        self.assertEqual(cc.apply_steps('k002', {'name': 'b', 'action': 'remove'},
                                        {'implementation': 'e', 'previous_boxes': ['k001'], 'vm_boxes': []})[0],
                         '`tailscale ssh smith@k001-ops %s/ansible/bin/platform-connector-vm apply --app b --box k001 --commit e --remove`'
                         % cc.client.REMOTE_REPO)


if __name__ == '__main__':
    unittest.main()
