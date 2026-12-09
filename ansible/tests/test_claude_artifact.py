"""Claude Code image inputs, binary extraction and runner discussion restore."""
import contextlib
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
sys.path.insert(0, str(REPO / 'ansible/tests'))
import live_tmux_guard  # noqa: F401  Before the workspace code.
import claude_artifact
import air_image_workspace as image
import codex_workspace as workspace
from platform_updates import UpdateError

SESSION = '11111111-1111-4111-8111-111111111111'


def package(version='2.1.311-r1', binary=b'#!/bin/sh\n'):
    """A minimal APK v2 layout: concatenated gzip tar segments."""
    output = io.BytesIO()
    for members in ((('.PKGINFO', ('pkgname = claude-code\npkgver = ' + version + '\narch = x86_64\n').encode()),),
                    (('usr/bin/claude', binary),)):
        segment = io.BytesIO()
        with tarfile.open(fileobj=segment, mode='w') as archive:
            for name, content in members:
                item = tarfile.TarInfo(name); item.size = len(content); item.mode = 0o755
                archive.addfile(item, io.BytesIO(content))
        output.write(gzip.compress(segment.getvalue()))
    return output.getvalue()


def frozen(directory, version='2.1.311-r1'):
    root = Path(directory) / 'claude'; root.mkdir()
    data = package(version)
    (root / ('claude-code-' + version + '.apk')).write_bytes(data)
    (root / 'APKINDEX.tar.gz').write_bytes(b'signed index')
    (root / claude_artifact.KEY_NAME).write_bytes(claude_artifact.KEY)
    return {'version': version, 'repository': claude_artifact.REPOSITORY,
            'file': 'claude/claude-code-' + version + '.apk', 'bytes': len(data),
            'sha512': hashlib.sha512(data).hexdigest(),
            'index_sha512': hashlib.sha512(b'signed index').hexdigest()}


class Artifact(unittest.TestCase):
    def test_pinned_key_and_versions_compare_numerically(self):
        self.assertEqual(hashlib.sha512(claude_artifact.KEY).hexdigest(), claude_artifact.KEY_SHA512)
        self.assertGreater(claude_artifact.version('2.1.311-r1'), claude_artifact.version('2.1.99'))
        self.assertEqual(claude_artifact.version('2.1.311 '[:-1]), claude_artifact.version('2.1.311-r2'))
        with self.assertRaisesRegex(UpdateError, 'unsupported'):
            claude_artifact.version('2.1.311-beta')

    def test_frozen_package_index_and_key_are_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            record = frozen(directory)
            claude_artifact.verify(directory, record)
            for change in ({'repository': 'https://example.invalid/apk'}, {'file': 'claude/other.apk'},
                           {'sha512': '0' * 128}, {'index_sha512': '0' * 128}, {'extra': True}):
                with self.assertRaises(UpdateError):
                    claude_artifact.verify(directory, dict(record, **change))
            (Path(directory) / 'claude' / claude_artifact.KEY_NAME).write_bytes(b'other key')
            with self.assertRaisesRegex(UpdateError, 'pinned key'):
                claude_artifact.verify(directory, record)

    def test_unexpected_artifact_file_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            record = frozen(directory)
            (Path(directory) / 'claude/extra').write_text('')
            with self.assertRaisesRegex(UpdateError, 'set changed'):
                claude_artifact.verify(directory, record)

    def test_stable_selection_requires_one_exact_package(self):
        resolver = claude_artifact.Resolver.__new__(claude_artifact.Resolver)
        for output, expected in (('claude-code-2.1.311-r1\n', '2.1.311-r1'), ('', None),
                                 ('claude-code-2.1.311-r1\nclaude-code-2.1.312-r1\n', None),
                                 ('claude-code-2.1.311\n', None)):
            with patch.object(resolver, 'apk', return_value=output, create=True):
                if expected:
                    self.assertEqual(resolver.latest(), expected)
                else:
                    with self.assertRaises(UpdateError):
                        resolver.latest()

    def test_a_failed_apk_step_names_only_the_http_status(self):
        resolver = claude_artifact.Resolver.__new__(claude_artifact.Resolver)
        resolver.options = ['/sbin/apk']
        for stderr, expected in (
                ('WARNING: updating and opening https://x/APKINDEX.tar.gz?t=SECRET: HTTP 403: Forbidden <b>\n',
                 'Claude Code APK update failed (exit 1); downloads.claude.ai answered HTTP 403: '
                 'it refuses the network path in use'),
                ('ERROR: HTTP 503: Service Unavailable\n',
                 'Claude Code APK update failed (exit 1); downloads.claude.ai answered HTTP 503'),
                ('ERROR: DNS lookup error\n', 'Claude Code APK update failed (exit 1)')):
            with self.subTest(stderr=stderr), \
                    patch.object(claude_artifact.subprocess, 'run', return_value=Mock(returncode=1, stdout='', stderr=stderr)):
                with self.assertRaises(UpdateError) as caught:
                    resolver.apk('update', timeout=1)
                self.assertEqual(str(caught.exception), expected)


class BuildGuest(unittest.TestCase):
    def guest(self):
        loader = importlib.machinery.SourceFileLoader(
            'claude_build_guest', str(REPO / 'ansible/roles/vm-template-builder/files/vm-template-build-guest'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec); loader.exec_module(module)
        return module

    def test_only_the_verified_binary_is_installed_outside_the_package_database(self):
        guest = self.guest()
        with tempfile.TemporaryDirectory() as directory:
            inputs = Path(directory) / 'inputs'; inputs.mkdir()
            root = Path(directory) / 'root'; root.mkdir()
            record = frozen(inputs)
            with patch.object(guest, 'INPUT', inputs), patch.object(guest, 'ROOT', root), \
                    patch.object(guest, 'run', return_value='2.1.311 (Claude Code)') as run:
                guest.install_claude(record)
            self.assertEqual((root / 'opt/claude/bin/claude').read_bytes(), b'#!/bin/sh\n')
            self.assertEqual(str((root / 'usr/local/bin/claude').readlink()), '/opt/claude/bin/claude')
            self.assertEqual(json.loads((root / 'etc/klokast-claude.json').read_text()), record)
            self.assertFalse((root / 'lib/apk').exists())
            self.assertIn('--version', run.call_args.args[0])

    def test_changed_package_or_identity_is_refused(self):
        guest = self.guest()
        with tempfile.TemporaryDirectory() as directory:
            inputs = Path(directory) / 'inputs'; inputs.mkdir()
            root = Path(directory) / 'root'; root.mkdir()
            record = frozen(inputs)
            with patch.object(guest, 'INPUT', inputs), patch.object(guest, 'ROOT', root):
                with self.assertRaisesRegex(RuntimeError, 'checksum'):
                    guest.install_claude(dict(record, sha512='0' * 128))
                with self.assertRaisesRegex(RuntimeError, 'identity'):
                    guest.install_claude(dict(record, version='2.1.312-r1', file=record['file']))


class RunnerActivity(unittest.TestCase):
    def client(self, home, pid, status='idle', start='77', session=SESSION, kind='interactive', **extra):
        (home / 'sessions').mkdir(parents=True, exist_ok=True)
        (home / 'sessions' / (str(pid) + '.json')).write_text(json.dumps(
            {'pid': pid, 'sessionId': session, 'cwd': '/home/agent/repo', 'procStart': start,
             'kind': kind, 'status': status, **extra}))

    def test_background_session_is_a_client_and_its_hosts_are_not(self):
        import air_workspace
        rows = {50: dict(parent=1, owned=True, argv=['/usr/bin/claude', 'daemon', 'run', '--origin', 'transient'], state='S', start='1'),
                51: dict(parent=50, owned=True, argv=['claude', 'bg-pty-host', '--bg-pty-host', '/tmp/p.sock'], state='S', start='2'),
                52: dict(parent=51, owned=True, argv=['/usr/bin/claude', '--session-id', SESSION, '--fork-session'], state='S', start='3'),
                53: dict(parent=50, owned=True, argv=['claude', 'bg-spare', '--bg-spare', '/tmp/s.sock'], state='S', start='4')}
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.client(home, 52, start='3', kind='bg')
            clients = air_workspace.claude_clients(rows, home)
        self.assertEqual(clients, {52: {'session': SESSION, 'status': 'idle', 'cwd': '/home/agent/repo', 'kind': 'bg', 'parked': None, 'started': None}})
        self.assertFalse(air_workspace.claude_helper(['claude', 'daemon', 'stop']))

    def test_claimed_spare_with_its_title_in_argv0_is_a_background_client(self):
        # Claude Code 2.1.323 on k002-air: a host sets 'claude bg-spare' in argv[0]
        # and a claimed spare writes the PID record of its background session.
        import air_workspace
        rows = {50: dict(parent=1, owned=True, argv=['/opt/claude/bin/claude', 'daemon', 'run'], state='S', start='1'),
                51: dict(parent=50, owned=True, argv=['claude bg-pty-host', '--bg-pty-host', '/tmp/p.sock'], state='S', start='2'),
                52: dict(parent=51, owned=True, argv=['claude bg-spare', '--bg-spare', '/tmp/s.sock'], state='S', start='3'),
                53: dict(parent=50, owned=True, argv=['claude bg-spare', '--bg-spare', '/tmp/t.sock'], state='S', start='4')}
        self.assertTrue(air_workspace.claude_helper(rows[51]['argv']))
        self.assertFalse(air_workspace.claude_helper(['claude daemon', 'stop']))
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            for status in ('idle', 'busy'):
                self.client(home, 52, status=status, start='3', kind='bg')
                clients = air_workspace.claude_clients(rows, home)
                self.assertEqual(clients, {52: {'session': SESSION, 'status': status, 'cwd': '/home/agent/repo',
                                                'kind': 'bg', 'parked': None, 'started': None}})
                with patch('air_workspace.processes', return_value=rows), \
                        patch('air_workspace.claude_clients', return_value=clients), \
                        patch.object(image, 'tmux_panes', return_value=[]):
                    if status == 'idle':
                        self.assertEqual(image.inspect_claude('bg'), [SESSION])
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'PID 52 \\(no tmux window\\) is busy'):
                            image.inspect_claude('bg')

    def test_only_the_native_probe_decides_image_replacement(self):
        # Status lists every process that is not an idle shell. Replacement ends them.
        import air_workspace
        value = dict(attached=0, busy_pids=[50, 52, 99], codex_threads=[], sessions=[])
        native = Mock(returncode=0, stdout=json.dumps(dict(threads=[], latest=0, claude=[], claude_background=[])))
        refused = Mock(returncode=1, stdout='', stderr='AIR image workspace: agent work runs outside a turn: PID 41 bash')
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(air_workspace, 'STATE', Path(directory)), \
                patch.object(air_workspace, 'status', side_effect=lambda: dict(value)):
            with patch.object(air_workspace, 'run', return_value=native):
                checked = air_workspace.image_idle()
            self.assertEqual((checked['idle'], checked['busy_pids'], checked['busy_work']), (True, [], []))
            with patch.object(air_workspace, 'run', return_value=refused):
                checked = air_workspace.image_idle()
            self.assertEqual((checked['idle'], checked['reason']), (False, 'agent work runs outside a turn: PID 41 bash'))
            # The final check detaches each tmux client.
            value['attached'] = 1
            with patch.object(air_workspace, 'run', return_value=native):
                self.assertTrue(air_workspace.image_idle()['idle'])

    def test_only_a_matching_process_record_reports_its_status(self):
        import air_workspace
        rows = {40: dict(parent=1, owned=True, argv=['claude'], state='S', start='77'),
                41: dict(parent=1, owned=True, argv=['/usr/local/bin/claude', '--resume', SESSION], state='S', start='78'),
                42: dict(parent=1, owned=False, argv=['claude'], state='S', start='79')}
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.client(home, 40)
            self.client(home, 41, start='1')  # A reused PID cannot inherit another record.
            clients = air_workspace.claude_clients(rows, home)
        self.assertEqual(clients[40], {'session': SESSION, 'status': 'idle', 'cwd': '/home/agent/repo', 'kind': 'interactive',
                                       'parked': None, 'started': None})
        self.assertEqual(clients[41]['status'], 'unknown')
        # The start time is a positive integer of milliseconds.
        for value, started in ((1796812092779, 1796812092779), ('1', None), (True, None), (0, None)):
            with tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                self.client(home, 40, startedAt=value)
                self.assertEqual(air_workspace.claude_clients(rows, home)[40]['started'], started)
        # The agent view names the background job of its conversation; only a job ID is accepted.
        for job, parked in (('7f7056d5', '7f7056d5'), ('../../x', None), (7, None)):
            with tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                self.client(home, 40, parkedJobId=job)
                self.assertEqual(air_workspace.claude_clients(rows, home)[40]['parked'], parked)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.client(home, 40)
            record = json.loads((home/'sessions'/'40.json').read_text()); del record['status']
            (home/'sessions'/'40.json').write_text(json.dumps(record))
            self.assertEqual(air_workspace.claude_clients(rows, home)[40]['status'], 'unknown')
        self.assertNotIn(42, clients)

    def test_busy_or_unknown_claude_blocks_replacement(self):
        for status, text in (('busy', 'is busy'), ('waiting', 'is waiting'),
                             ('unknown', 'records no status yet and has a conversation: its first turn can run')):
            with patch('air_workspace.processes', return_value={}), \
                    patch.object(workspace, 'claude_transcript', return_value=True), \
                    patch.object(image, 'tmux_panes', return_value=[]), \
                    patch('air_workspace.claude_clients', return_value={40: {'session': SESSION, 'status': status, 'kind': 'interactive'}}):
                with self.assertRaisesRegex(RuntimeError, 'Claude Code discussion is active.*PID 40 \\(no tmux window\\) '+text):
                    image.inspect_claude()
        # An idle client, or a client without a conversation, for example on the session picker, runs no turn.
        for status, transcript in (('idle', True), ('unknown', False)):
            with patch('air_workspace.processes', return_value={}), \
                    patch.object(workspace, 'claude_transcript', return_value=transcript), \
                    patch('air_workspace.claude_clients', return_value={40: {'session': SESSION, 'status': status, 'kind': 'interactive'}}):
                self.assertEqual(image.inspect_claude(), [SESSION])
        # A client that waits before its first message, for example on the
        # "Resume this conversation?" dialog after a restore, has started no turn.
        waiting = {'session': SESSION, 'status': 'waiting', 'kind': 'interactive', 'started': 1000}
        for message, started, idle in ((False, 1000, True), (True, 1000, False), (False, None, False)):
            with patch('air_workspace.processes', return_value={}), patch.object(image, 'tmux_panes', return_value=[]), \
                    patch.object(workspace, 'claude_message_since', return_value=message) as since, \
                    patch('air_workspace.claude_clients', return_value={40: dict(waiting, started=started)}):
                if idle:
                    self.assertEqual(image.inspect_claude(), [SESSION])
                    since.assert_called_once_with(SESSION, 1000)
                else:
                    with self.assertRaisesRegex(RuntimeError, 'PID 40 \\(no tmux window\\) is waiting'):
                        image.inspect_claude()
        # A busy client always runs a turn.
        with patch('air_workspace.processes', return_value={}), patch.object(image, 'tmux_panes', return_value=[]), \
                patch.object(workspace, 'claude_message_since', return_value=False), \
                patch('air_workspace.claude_clients', return_value={40: dict(waiting, status='busy')}):
            with self.assertRaisesRegex(RuntimeError, 'PID 40 \\(no tmux window\\) is busy'):
                image.inspect_claude()
        with patch('air_workspace.processes', return_value={}), patch.object(image, 'tmux_panes', return_value=[]), \
                patch('air_workspace.claude_clients', return_value={40: {'session': None, 'status': 'unknown', 'kind': None}}):
            with self.assertRaisesRegex(RuntimeError, 'PID 40 \\(no tmux window\\) has no session record'):
                image.inspect_claude()

    def test_only_agent_work_outside_a_turn_blocks_replacement(self):
        import air_workspace
        own = dict(owned=True, state='S')
        rows = {1: dict(parent=0, owned=False, argv=['init'], state='S'),
                10: dict(own, parent=1, argv=['-bash']), 11: dict(own, parent=10, argv=['vim', 'notes']),
                12: dict(own, parent=10, argv=['ansible-playbook', 'x.yml']),
                40: dict(own, parent=10, argv=['claude']),
                41: dict(own, parent=40, argv=['/bin/bash', '-c', 'make test']), 42: dict(own, parent=41, argv=['make', 'test']),
                43: dict(own, parent=40, argv=['/opt/claude/bin/claude', 'daemon', 'run']),
                44: dict(own, parent=43, argv=['claude bg-spare', '--bg-spare', '/tmp/s.sock']),
                45: dict(own, parent=44, argv=['sleep', '600']),
                46: dict(own, parent=40, argv=['zombie'], state='Z'),
                60: dict(own, parent=1, argv=['codex', 'exec', 'review']),
                61: dict(own, parent=1, argv=['codex', 'app-server', 'daemon', 'pid-update-loop']),
                62: dict(own, parent=61, argv=['node', 'mcp-server']),
                70: dict(own, parent=40, argv=['/bin/bash', '-c', 'klokast-air-workspace image-idle']),
                71: dict(own, parent=70, argv=['python3', 'probe'])}
        clients = {40: {'session': SESSION, 'status': 'idle', 'kind': 'interactive'},
                   44: {'session': 'bg', 'status': 'idle', 'kind': 'bg'}}
        # Each command is named once; the probe and its ancestors are not work.
        self.assertEqual(air_workspace.agent_work(rows, clients, [], probe=71), [(41, 40), (45, 44), (60, None)])
        for pid, row in rows.items():row['name'] = Path(row['argv'][0]).name[:15]
        with patch('air_workspace.processes', return_value=rows), patch('air_workspace.claude_clients', return_value=clients), \
                patch.object(image.os, 'getpid', return_value=71), \
                patch.object(image, 'tmux_panes', return_value=[['10', 'main:2', 'claude', '/home/agent', 't', '0']]):
            with self.assertRaisesRegex(RuntimeError, r'^agent work runs outside a turn: PID 41 bash runs for Claude Code PID 40 in '
                                        r'tmux window main:2 "claude" of detached session "main" \(tmux attach -t main\), '
                                        r'PID 45 sleep runs for Claude Code PID 44 in a background session, '
                                        r'PID 60 codex is a Codex run without an open discussion; wait for it or stop it$'):
                image.inspect_work({'threads': []})
            del rows[41], rows[42], rows[45], rows[60]
            image.inspect_work({'threads': []})


class Workspace(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name, value in (('ROOT', self.root / 'handoffs'), ('HOME', self.root / '.codex')):
            mock = patch.object(image.workspace, name, value); mock.start(); self.addCleanup(mock.stop)
        mock = patch.object(image.workspace, 'codex_binary', return_value='/test/codex'); mock.start(); self.addCleanup(mock.stop)
        # A checkpoint must never signal a real client.
        mock = patch.object(image, 'stop_claude_clients'); self.stop_clients = mock.start(); self.addCleanup(mock.stop)
        (self.root / '.claude/projects/-home-agent-repo').mkdir(parents=True)

    def transcript(self, sid, text='{"parentUuid":null,"type":"user","message":{"role":"user","content":"hi"}}\n'):
        (self.root / '.claude/projects/-home-agent-repo' / (sid + '.jsonl')).write_text(text)

    def tmux(self, command, cwd='/home/agent'):
        listing = '\t'.join(['main', '1', 'Claude', 'abcd,120x40,0,0,2', '1', '0', '%2', command,
                             cwd, '✳ Work', '1', '120', '40', '0', '0', '120', '40'])
        def run(*args, check=True):
            if args[0] == 'list-panes':
                return Mock(returncode=0, stdout=listing + '\n', stderr='')
            if args[0] == 'display-message':
                return Mock(returncode=0, stdout='30\n', stderr='')
            return Mock(returncode=0, stdout='', stderr='')
        return run

    def test_same_machine_inventory_records_the_claude_discussion(self):
        self.transcript(SESSION)
        # The agent view starts the background supervisor below its pane; it is no client.
        rows = {30: dict(parent=1, argv=['-bash']), 40: dict(parent=30, argv=['claude']),
                41: dict(parent=40, argv=['/opt/claude/bin/claude', 'daemon', 'run'])}
        with patch.object(workspace, 'tmux', side_effect=self.tmux('claude')), \
                patch('air_workspace.processes', return_value=rows), \
                patch('air_workspace.claude_clients', return_value={40: {'session': SESSION, 'status': 'idle'}}):
            value = workspace.inventory('a' * 24)
        self.assertEqual(value['claude'], [SESSION])
        self.assertEqual(value['sessions'][0]['windows'][0]['panes'][0]['claude'], SESSION)
        self.assertNotIn('claude_client', value['sessions'][0]['windows'][0]['panes'][0])
        self.assertEqual(value['discussions'], [])

    def test_parked_conversation_resumes_in_the_pane_of_its_agent_view(self):
        parked = '22222222-2222-4222-8222-222222222222'
        job = self.root / '.claude/jobs/7f7056d5'; job.mkdir(parents=True)
        (job / 'state.json').write_text(json.dumps({'resumeSessionId': parked, 'state': 'stopped'}))
        self.transcript(SESSION); self.transcript(parked)
        rows = {30: dict(parent=1, argv=['-bash']), 40: dict(parent=30, argv=['claude'])}
        clients = {40: {'session': SESSION, 'status': 'idle', 'parked': '7f7056d5'}}
        with patch.object(workspace, 'tmux', side_effect=self.tmux('claude')), \
                patch('air_workspace.processes', return_value=rows), patch('air_workspace.claude_clients', return_value=clients):
            value = workspace.inventory('a' * 24)
        pane = value['sessions'][0]['windows'][0]['panes'][0]
        self.assertEqual((value['claude'], pane['claude'], pane['claude_client']), ([parked], parked, SESSION))
        order = []
        with patch.object(image, 'inspect', return_value={'threads': [], 'claude': [SESSION], 'claude_background': [parked]}), \
                patch.object(workspace, 'inventory', return_value=value), \
                patch.object(workspace, 'frozen_tuis', return_value=contextlib.nullcontext()), \
                patch.object(workspace, 'claude_live', return_value=set()), \
                patch.object(image, 'stop_daemon'), \
                patch.object(image, 'stop_claude_background', side_effect=lambda: order.append('stop')), \
                patch.object(image, 'wait_closed', side_effect=lambda sessions: order.append(sorted(sessions))), \
                patch.object(workspace, 'tmux', side_effect=lambda *a, **k: order.append(a[0])):
            saved = image.checkpoint('a' * 24)
        self.assertEqual(saved['phase'], 'closed')
        # The agent-view client and the parked session both end before the old VM stops.
        self.assertEqual(order, ['respawn-pane', 'stop', sorted([SESSION, parked])])
        self.stop_clients.assert_not_called()
        # Without a parked conversation, the pane resumes the client's own one.
        (job / 'state.json').write_text(json.dumps({'resumeSessionId': 'not-a-uuid'}))
        with patch.object(workspace, 'tmux', side_effect=self.tmux('claude')), \
                patch('air_workspace.processes', return_value=rows), patch('air_workspace.claude_clients', return_value=clients):
            value = workspace.inventory('a' * 24)
        self.assertEqual(value['claude'], [SESSION])

    def test_a_message_since_the_client_start_is_a_turn(self):
        start = 1796812092779  # 2026-12-09T10:28:12.779Z
        self.assertFalse(workspace.claude_message_since(SESSION, start))
        # A resumed client appends entries without a timestamp; older messages are not its turns.
        self.transcript(SESSION, '{"type":"user","timestamp":"2026-12-08T23:41:50.000Z","message":{}}\n'
                                 '{"type":"assistant","timestamp":"2026-12-08T23:41:57.967Z","message":{}}\n'
                                 '{"type":"cost-state"}\n{"type":"user","mess\n')
        self.assertFalse(workspace.claude_message_since(SESSION, start))
        for entry in ('{"type":"user","timestamp":"2026-12-09T10:28:12.779Z","message":{}}',
                      '{"type":"assistant","timestamp":"2026-12-09T11:00:00Z","message":{}}',
                      '{"type":"user","message":{}}', '{"type":"user","timestamp":"later","message":{}}'):
            self.transcript(SESSION, entry + '\n')
            self.assertTrue(workspace.claude_message_since(SESSION, start), entry)

    def test_a_conversation_is_a_transcript_with_a_user_message(self):
        self.assertFalse(workspace.claude_transcript(SESSION))
        self.transcript(SESSION, '{"type":"ai-title","sessionId":"%s"}\n' % SESSION)
        self.assertFalse(workspace.claude_transcript(SESSION))
        # A partly written line does not hide a later message.
        self.transcript(SESSION, '{"type":"user","mess\n{"parentUuid":null,"type":"user","message":{}}\n')
        self.assertTrue(workspace.claude_transcript(SESSION))

    def test_client_without_a_conversation_is_closed_not_resumed(self):
        # Claude Code writes title metadata before a message; `claude --resume` finds no conversation in it.
        rows = {30: dict(parent=1, argv=['-bash']), 40: dict(parent=30, argv=['claude'])}
        for transcript in (None, '{"type":"ai-title","sessionId":"%s"}\n' % SESSION):
            if transcript:self.transcript(SESSION, transcript)
            with patch.object(workspace, 'tmux', side_effect=self.tmux('claude')), \
                    patch('air_workspace.processes', return_value=rows), \
                    patch('air_workspace.claude_clients', return_value={40: {'session': SESSION, 'status': 'idle'}}):
                value = workspace.inventory('a' * 24)
            pane = value['sessions'][0]['windows'][0]['panes'][0]
            self.assertNotIn('claude', value)
            self.assertEqual((value['claude_unused'], pane.get('claude'), pane['claude_unused']), ([SESSION], None, SESSION))
        fenced = []
        def frozen_tuis(panes, program='codex'):
            fenced.append((program, panes)); return contextlib.nullcontext()
        with patch.object(image, 'inspect', return_value={'threads': [], 'claude': [SESSION]}), \
                patch.object(workspace, 'inventory', return_value=value), \
                patch.object(workspace, 'frozen_tuis', side_effect=frozen_tuis), \
                patch.object(workspace, 'claude_live', return_value=set()), \
                patch.object(image, 'stop_daemon'), patch.object(workspace, 'tmux') as tmux:
            saved = image.checkpoint('a' * 24)
        self.assertEqual(saved['phase'], 'closed')
        self.assertIn(('claude', ['%2']), fenced)
        tmux.assert_called_once_with('respawn-pane', '-k', '-t', '%2', '-c', '/home/agent', '/bin/bash -l')
        # A prompt sent before the fence writes a transcript; the client is then a discussion.
        with patch.object(image, 'inspect', return_value={'threads': [], 'claude': [SESSION]}), \
                patch.object(workspace, 'inventory', return_value=value), \
                patch.object(workspace, 'frozen_tuis', return_value=contextlib.nullcontext()), \
                patch.object(workspace, 'claude_transcript', return_value=True), \
                patch.object(image, 'stop_daemon') as stop, patch.object(workspace, 'tmux') as tmux:
            with self.assertRaisesRegex(RuntimeError, 'changed while fencing'):
                image.checkpoint('b' * 24)
            stop.assert_not_called();tmux.assert_not_called()

    def test_other_programs_in_panes_end_with_the_old_vm(self):
        rows = {30: dict(parent=1, argv=['-bash']), 31: dict(parent=30, argv=['vim'])}
        for cwd in ('/home/agent', '/tmp'):
            with patch.object(workspace, 'tmux', side_effect=self.tmux('vim', cwd)), \
                    patch('air_workspace.processes', return_value=rows):
                value = workspace.inventory('a' * 24)
            # The pane restores as a shell in the retained home.
            pane = value['sessions'][0]['windows'][0]['panes'][0]
            self.assertEqual((pane['discussion'], pane.get('claude'), pane['cwd']), (None, None, '/home/agent'))
        with patch.object(workspace, 'tmux', side_effect=self.tmux('claude', '/tmp')), \
                patch('air_workspace.processes', return_value={30: dict(parent=1, argv=['claude'])}), \
                patch('air_workspace.claude_clients', return_value={30: {'session': SESSION, 'status': 'idle'}}):
            with self.assertRaisesRegex(RuntimeError, 'outside the runner home'):
                workspace.inventory('a' * 24)

    def test_checkpoint_closes_idle_claude_panes_and_ends_idle_clients_outside_tmux(self):
        pane = {'index': 0, 'source_pane': '%2', 'cwd': '/home/agent', 'discussion': None, 'active': True, 'claude': SESSION}
        value = {'sessions': [{'name': 'main', 'windows': [{'panes': [pane]}]}], 'discussions': [], 'claude': [SESSION]}
        for observed, outside in (([SESSION], None), ([SESSION, 'other'], {'other'})):
            fenced = [];closed = []
            def frozen_tuis(panes, program='codex'):
                fenced.append((program, panes)); return contextlib.nullcontext()
            with tempfile.TemporaryDirectory() as directory, \
                    patch.object(image.workspace, 'ROOT', Path(directory)), \
                    patch.object(image, 'inspect', return_value={'threads': [], 'claude': observed}), \
                    patch.object(workspace, 'inventory', return_value=value), \
                    patch.object(workspace, 'frozen_tuis', side_effect=frozen_tuis), \
                    patch.object(image, 'wait_closed', side_effect=closed.append), \
                    patch.object(image, 'stop_daemon'), patch.object(workspace, 'tmux') as tmux:
                self.stop_clients.reset_mock()
                saved = image.checkpoint('a' * 24)
            self.assertEqual(saved['phase'], 'closed')
            self.assertIn(('claude', ['%2']), fenced)
            tmux.assert_called_once_with('respawn-pane', '-k', '-t', '%2', '-c', '/home/agent', '/bin/bash -l')
            # A client outside tmux has no pane to restore; its transcript stays for `claude --resume`.
            if outside:self.stop_clients.assert_called_once_with(outside)
            else:self.stop_clients.assert_not_called()
            self.assertEqual(closed, [set(observed)])

    def test_checkpoint_stops_idle_background_sessions_after_closing_panes(self):
        pane = {'index': 0, 'source_pane': '%2', 'cwd': '/home/agent', 'discussion': None, 'active': True, 'claude': SESSION}
        value = {'sessions': [{'name': 'main', 'windows': [{'panes': [pane]}]}], 'discussions': [], 'claude': [SESSION]}
        order = []
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(image.workspace, 'ROOT', Path(directory)), \
                patch.object(image, 'inspect', return_value={'threads': [], 'claude': [SESSION], 'claude_background': ['bg']}), \
                patch.object(workspace, 'inventory', return_value=value), \
                patch.object(workspace, 'frozen_tuis', return_value=contextlib.nullcontext()), \
                patch.object(workspace, 'claude_live', return_value=set()), \
                patch.object(image, 'stop_daemon'), \
                patch.object(image, 'stop_claude_background', side_effect=lambda: order.append('stop')), \
                patch.object(workspace, 'tmux', side_effect=lambda *a, **k: order.append(a[0])):
            saved = image.checkpoint('a' * 24)
        self.assertEqual((saved['phase'], saved['claude_background']), ('closed', ['bg']))
        self.assertEqual(order, ['respawn-pane', 'stop'])
        fenced = iter([{'threads': [], 'claude': [], 'claude_background': ['bg']},
                       {'threads': [], 'claude': [], 'claude_background': ['bg', 'new']}])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(image.workspace, 'ROOT', Path(directory)), \
                patch.object(image, 'inspect', side_effect=lambda: next(fenced)), \
                patch.object(workspace, 'inventory', return_value={'sessions': [], 'discussions': []}), \
                patch.object(workspace, 'frozen_tuis', return_value=contextlib.nullcontext()), \
                patch.object(image, 'stop_claude_background') as stop:
            with self.assertRaisesRegex(RuntimeError, 'changed while fencing'):
                image.checkpoint('b' * 24)
            stop.assert_not_called()

    def test_resumed_operation_checkpoint_discards_the_previous_start_receipt(self):
        pane = {'index': 0, 'source_pane': '%2', 'cwd': '/home/agent', 'discussion': None, 'active': True, 'claude': SESSION}
        value = {'sessions': [{'name': 'main', 'windows': [{'panes': [pane]}]}], 'discussions': [], 'claude': [SESSION]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(image.workspace, 'ROOT', Path(directory)), \
                patch.object(image, 'inspect', return_value={'threads': [], 'claude': [SESSION]}), \
                patch.object(workspace, 'inventory', return_value=value), \
                patch.object(workspace, 'frozen_tuis', return_value=contextlib.nullcontext()), \
                patch.object(workspace, 'claude_live', return_value=set()), \
                patch.object(image, 'stop_daemon'), patch.object(workspace, 'tmux') as tmux:
            folder = Path(directory) / 'workspaces' / ('a' * 24)
            folder.mkdir(parents=True)
            (folder / 'image.json').write_text(json.dumps({'phase': 'restored', 'workspace': {'sessions': []}}))
            receipt = folder / 'restored.json'
            receipt.write_text(json.dumps({'phase': 'starting'}))
            with self.assertRaisesRegex(RuntimeError, 'previous workspace start did not finish'):
                image.checkpoint('a' * 24)
            tmux.assert_not_called()
            receipt.write_text(json.dumps({'phase': 'complete', 'sessions': []}))
            saved = image.checkpoint('a' * 24)
            self.assertEqual(saved['workspace'], value)
            self.assertFalse(receipt.exists())

    def test_restore_resumes_the_same_claude_discussion(self):
        pane = {'index': 0, 'source_pane': '%2', 'cwd': '/home/agent', 'discussion': None, 'active': True, 'claude': SESSION}
        value = {'version': 1, 'operation': 'a' * 24, 'discussions': [], 'claude': [SESSION],
                 'sessions': [{'name': 'main', 'windows': [{'index': 1, 'name': 'Claude', 'layout': 'abcd,120x40,0,0,2',
                                                            'active': True, 'width': 120, 'height': 40, 'panes': [pane]}]}]}
        calls = []
        def tmux(*args, check=True):
            calls.append(args)
            if args[0] == 'has-session':
                return Mock(returncode=1)
            if args[0] in ('display-message', 'list-panes'):
                return Mock(returncode=0, stdout='1\n' if args[0] == 'display-message' else '%9\n')
            return Mock(returncode=0, stdout='')
        with patch.object(workspace, 'tmux', side_effect=tmux), \
                patch.object(workspace, 'codex_environment', return_value={}), \
                patch.object(workspace, 'claude_live', return_value={SESSION}), \
                patch.object(workspace, 'live_writers', return_value=set()), \
                patch.object(workspace, 'finish_restore', side_effect=lambda saved, receipt: saved):
            saved = workspace.restore(value, 'a' * 24)
        self.assertEqual(saved['claude'], [SESSION])
        respawn = next(c for c in calls if c[0] == 'respawn-pane')
        self.assertEqual(respawn[-1], '/usr/local/bin/claude --resume ' + SESSION)


if __name__ == '__main__':
    unittest.main()
