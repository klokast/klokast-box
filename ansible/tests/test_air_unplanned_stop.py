"""The live workspace record of a runner and its restore after an unplanned stop."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
sys.path.insert(0, str(REPO / 'ansible/tests'))
import live_tmux_guard  # noqa: F401  Before the workspace code.
import air_image_workspace as image
import air_workspace as helper
import codex_workspace as workspace

SESSION = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'
BOOT = '33333333-3333-4333-8333-333333333333'
EARLIER = '44444444-4444-4444-8444-444444444444'


def pane(sid=None, index=0, source='%2'):
    value = {'index': index, 'source_pane': source, 'cwd': '/home/agent', 'discussion': None, 'active': True,
             'cell': [0, 0, 120, 40]}
    if sid: value['claude'] = sid
    return value


def saved_workspace(boot, *sids):
    panes = [pane(sid, i, '%' + str(i)) for i, sid in enumerate(sids)]
    return {'version': 1, 'operation': image.recovery_operation(boot), 'discussions': [], 'phase': 'inventoried',
            'scope': None, 'claude': sorted(s for s in sids if s),
            'sessions': [{'name': 'main', 'windows': [
                {'index': i, 'name': 'w%d' % i, 'layout': 'abcd,120x40,0,0,%d' % i, 'active': i == 0,
                 'width': 120, 'height': 40, 'panes': [p]} for i, p in enumerate(panes)]}]}


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'boot_id').write_text(BOOT + '\n')
        (self.root / 'softlevel').write_text('default')
        for target, name, value in ((workspace, 'ROOT', self.root / 'handoffs'), (workspace, 'HOME', self.root / '.codex'),
                                    (workspace, 'BOOT_ID', self.root / 'boot_id'), (image, 'RUNLEVEL', self.root / 'softlevel'),
                                    (helper, 'STATE', self.root / 'state')):
            mock = patch.object(target, name, value); mock.start(); self.addCleanup(mock.stop)
        (self.root / '.claude/projects/-home-agent').mkdir(parents=True)

    def transcript(self, sid):
        (self.root / '.claude/projects/-home-agent' / (sid + '.jsonl')).write_text(
            '{"parentUuid":null,"type":"user","message":{"role":"user","content":"hi"}}\n')

    def record_of(self, boot):
        return json.loads((image.live() / (boot + '.json')).read_text())


class LiveInventory(Base):
    def tmux(self, command, cwd='/home/agent'):
        listing = '\t'.join(['main', '1', 'Claude', 'abcd,120x40,0,0,2', '1', '0', '%2', command,
                             cwd, 'title', '1', '120', '40', '0', '0', '120', '40'])
        def run(*args, check=True):
            if args[0] == 'list-panes': return Mock(returncode=0, stdout=listing + '\n', stderr='')
            if args[0] == 'display-message': return Mock(returncode=0, stdout='30\n', stderr='')
            return Mock(returncode=0, stdout='', stderr='')
        return run

    def inventory(self, record, clients, cwd='/home/agent'):
        rows = {30: dict(parent=1, argv=['-bash']), 40: dict(parent=30, argv=['claude'])}
        with patch.object(workspace, 'tmux', side_effect=self.tmux('claude', cwd)), \
                patch('air_workspace.processes', return_value=rows), \
                patch('air_workspace.claude_clients', return_value=clients):
            return workspace.inventory('a' * 24, record=record)

    def test_a_starting_client_is_recorded_from_its_hook_before_its_pid_record(self):
        # At SessionStart the new client has no PID record yet.
        value = self.inventory({'started': {'%2': SESSION}, 'ended': set()}, {40: {'session': None}})
        self.assertEqual((value['claude'], value['sessions'][0]['windows'][0]['panes'][0]['claude']), ([SESSION], SESSION))

    def test_a_session_that_the_user_ends_leaves_the_record_while_its_client_runs(self):
        # At SessionEnd the client and its PID record still exist.
        value = self.inventory({'started': {}, 'ended': {SESSION}}, {40: {'session': SESSION}})
        self.assertNotIn('claude', value)
        self.assertNotIn('claude', value['sessions'][0]['windows'][0]['panes'][0])

    def test_the_record_keeps_a_session_without_a_conversation_yet(self):
        # The first prompt writes the conversation without a hook; the restore checks it.
        value = self.inventory({'started': {}, 'ended': set()}, {40: {'session': SESSION}})
        self.assertEqual(value['claude'], [SESSION])

    def test_an_agent_pane_outside_the_home_is_recorded_as_a_shell(self):
        value = self.inventory({'started': {}, 'ended': set()}, {40: {'session': SESSION}}, cwd='/tmp')
        p = value['sessions'][0]['windows'][0]['panes'][0]
        self.assertEqual((p.get('claude'), p['cwd']), (None, '/home/agent'))
        # A planned checkpoint still refuses it: that pane cannot resume.
        with self.assertRaisesRegex(RuntimeError, 'outside the runner home'):
            self.inventory(None, {40: {'session': SESSION, 'status': 'idle'}}, cwd='/tmp')


class Record(Base):
    def hook(self, event, **values):
        return json.dumps(dict(values, session_id=SESSION, hook_event_name=event))

    def test_hook_events_change_only_the_pane_and_session_that_they_name(self):
        with patch.dict(os.environ, TMUX_PANE='%7'):
            self.assertEqual(image.hook_event(self.hook('SessionStart', source='clear')),
                             {'started': {'%7': SESSION}, 'ended': set()})
            for reason in ('prompt_input_exit', 'clear', 'logout'):
                self.assertEqual(image.hook_event(self.hook('SessionEnd', reason=reason)),
                                 {'started': {}, 'ended': {SESSION}})
            # A signal, for example the stop of the VM, keeps the discussion in the record.
            self.assertIsNone(image.hook_event(self.hook('SessionEnd', reason='other')))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(image.hook_event(self.hook('SessionStart', source='startup'))['started'], {})
        with self.assertRaisesRegex(RuntimeError, 'no session ID'):
            image.hook_event(json.dumps({'hook_event_name': 'SessionStart', 'session_id': '../x'}))

    def test_each_boot_writes_its_own_record(self):
        with patch.object(workspace, 'inventory', return_value=saved_workspace(BOOT, SESSION)) as inventory:
            self.assertTrue(image.record())
        self.assertEqual(inventory.call_args.args[0], image.recovery_operation(BOOT))
        self.assertEqual(self.record_of(BOOT)['workspace']['claude'], [SESSION])
        self.assertEqual(oct((image.live() / (BOOT + '.json')).stat().st_mode & 0o777), '0o600')

    def test_a_shutdown_does_not_change_the_record(self):
        for level in ('shutdown', 'reboot'):
            (self.root / 'softlevel').write_text(level)
            with patch.object(workspace, 'inventory') as inventory:
                self.assertFalse(image.record())
            inventory.assert_not_called()

    def test_a_planned_checkpoint_owns_the_workspace_until_the_old_vm_stops(self):
        operation = 'a' * 24
        (self.root / 'state').mkdir()
        (self.root / 'state/maintenance.json').write_text(json.dumps({'operation': operation, 'owner': 'air'}))
        folder = workspace.ROOT / 'workspaces' / operation; folder.mkdir(parents=True)
        (folder / 'image.json').write_text(json.dumps({'phase': 'closed', 'boot_id': BOOT}))
        with patch.object(workspace, 'inventory') as inventory:
            self.assertFalse(image.record())
        inventory.assert_not_called()
        # After the reboot, the restore of the planned checkpoint is the workspace of the new boot.
        (folder / 'image.json').write_text(json.dumps({'phase': 'closed', 'boot_id': EARLIER}))
        with patch.object(workspace, 'inventory', return_value=saved_workspace(BOOT)):
            self.assertTrue(image.record())

    def hold(self, name):
        """Lock a file of the live directory as another writer does."""
        image.live().mkdir(parents=True, exist_ok=True)
        fd = os.open(image.live() / name, os.O_RDWR | os.O_CREAT); self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_tmux_event_merges_into_the_writer_that_waits(self):
        # A restore makes many tmux events at once; the waiting writer takes its inventory after them.
        self.hold('.waiting')
        with patch.object(workspace, 'inventory') as inventory:
            self.assertFalse(image.record())
        inventory.assert_not_called()

    def test_a_claude_code_hook_never_merges(self):
        # Its session is in the hook input only.
        self.hold('.waiting')
        hook = json.dumps({'session_id': SESSION, 'hook_event_name': 'SessionStart'})
        with patch.dict(os.environ, TMUX_PANE='%7'), \
                patch.object(workspace, 'inventory', return_value=saved_workspace(BOOT, SESSION)) as inventory:
            self.assertTrue(image.record(hook))
        self.assertEqual(inventory.call_args.kwargs['record']['started'], {'%7': SESSION})

    def test_the_writer_lets_the_next_event_wait_before_its_inventory(self):
        def inventory(*args, **kwargs):
            # An event during this inventory can be missing from it, so its writer must wait.
            self.hold('.waiting')
            return saved_workspace(BOOT)
        with patch.object(workspace, 'inventory', side_effect=inventory):
            self.assertTrue(image.record())


class Recover(Base):
    def write_record(self, boot, value):
        image.live().mkdir(parents=True)
        (image.live() / (boot + '.json')).write_text(json.dumps({'boot_id': boot, 'workspace': value}))

    def test_the_record_of_an_earlier_boot_starts_again_once(self):
        self.transcript(SESSION); self.transcript(OTHER)
        self.write_record(EARLIER, saved_workspace(EARLIER, SESSION, OTHER, None))
        (image.live() / (BOOT + '.json')).write_text('{}')
        started = []
        # OTHER already runs in a new pane; it is not started twice.
        with patch.object(workspace, 'claude_live', return_value={OTHER}), \
                patch.object(workspace, 'restore', side_effect=lambda value, op: started.append((value, op))), \
                patch('sys.stderr', new_callable=io.StringIO) as error:
            result = image.recover()
        operation = image.recovery_operation(EARLIER)
        self.assertEqual(result, {'restored': [operation]})
        value, op = started[0]
        self.assertEqual((op, value['claude']), (operation, [SESSION]))
        panes = [w['panes'][0] for w in value['sessions'][0]['windows']]
        self.assertEqual([p.get('claude') for p in panes], [SESSION, None, None])
        self.assertIn('starting again the 3 tmux windows and 1 discussions that were open when boot ' + EARLIER, error.getvalue())
        # The record became a save; the record of this boot stays.
        self.assertFalse((image.live() / (EARLIER + '.json')).exists())
        self.assertTrue((image.live() / (BOOT + '.json')).exists())
        saved = json.loads((workspace.ROOT / 'workspaces' / operation / 'image.json').read_text())
        self.assertEqual((saved['phase'], saved['stop'], saved['boot_id']), ('restored', 'unplanned', EARLIER))
        with patch.object(workspace, 'restore') as restore:
            self.assertEqual(image.recover(), {'restored': []})
        restore.assert_not_called()

    def test_a_session_without_a_conversation_restores_as_a_shell(self):
        self.write_record(EARLIER, saved_workspace(EARLIER, SESSION))
        with patch.object(workspace, 'claude_live', return_value=set()), \
                patch.object(workspace, 'restore') as restore, contextlib.redirect_stderr(io.StringIO()):
            image.recover()
        self.assertEqual(restore.call_args.args[0]['claude'], [])

    def test_an_empty_workspace_starts_nothing(self):
        self.write_record(EARLIER, dict(saved_workspace(EARLIER), sessions=[]))
        with patch.object(workspace, 'claude_live', return_value=set()), patch.object(workspace, 'restore') as restore:
            self.assertEqual(image.recover(), {'restored': []})
        restore.assert_not_called()

    def test_a_failed_start_names_its_discussions_and_is_not_repeated(self):
        self.transcript(SESSION)
        self.write_record(EARLIER, saved_workspace(EARLIER, SESSION))
        with patch.object(workspace, 'claude_live', return_value=set()), \
                patch.object(workspace, 'restore', side_effect=RuntimeError('the restored discussions did not start in 90 seconds')), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'did not start again: the restored discussions did not start in 90 '
                                        'seconds. Its save: .*image.json. Open its discussions with claude --resume '
                                        'or codex resume: ' + SESSION):
                image.recover()
            saved = json.loads((workspace.ROOT / 'workspaces' / image.recovery_operation(EARLIER) / 'image.json').read_text())
            self.assertEqual(saved['phase'], 'failed')
            with patch.object(workspace, 'restore') as restore:
                image.recover()
            restore.assert_not_called()

    def test_a_planned_checkpoint_replaces_the_record_of_its_boot(self):
        self.transcript(SESSION)
        self.write_record(BOOT, saved_workspace(BOOT, SESSION))
        (image.live() / (EARLIER + '.json')).write_text(json.dumps({'boot_id': EARLIER,
                                                                      'workspace': saved_workspace(EARLIER, OTHER)}))
        value = saved_workspace(BOOT, SESSION)
        with patch.object(image, 'inspect', return_value={'threads': [], 'claude': [SESSION]}), \
                patch.object(workspace, 'inventory', return_value=value), \
                patch.object(workspace, 'frozen_tuis', return_value=contextlib.nullcontext()), \
                patch.object(workspace, 'claude_live', return_value=set()), \
                patch.object(workspace, 'codex_binary', return_value='/test/codex'), \
                patch.object(image, 'stop_daemon'), patch.object(workspace, 'tmux'):
            saved = image.checkpoint('a' * 24)
        self.assertEqual(saved['boot_id'], BOOT)
        self.assertEqual(sorted(p.name for p in image.live().glob('*.json')), [])
        # A record of an earlier boot that nobody opened waits for the next login.
        pending = json.loads((workspace.ROOT / 'workspaces' / image.recovery_operation(EARLIER) / 'image.json').read_text())
        self.assertEqual((pending['phase'], pending['stop']), ('closed', 'unplanned'))


class Helper(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        mock = patch.object(helper, 'STATE', self.directory); mock.start(); self.addCleanup(mock.stop)
        (self.directory / 'workspace.lock').touch()

    def open(self, results):
        calls = []
        def call(argv, **kwargs):
            calls.append(argv); return results.pop(0)
        with patch.object(helper.os, 'geteuid', return_value=1004), patch.object(helper.pwd, 'getpwnam') as user, \
                patch.object(helper, 'status', return_value=dict(available=True, maintenance=False, reservation=None)), \
                patch.object(helper.subprocess, 'call', side_effect=call), \
                patch('sys.stderr', new_callable=io.StringIO) as error:
            user.return_value.pw_uid = 1004
            code = helper.main(['open'])
        return code, calls, error.getvalue()

    def test_open_restores_an_unplanned_stop_before_it_attaches(self):
        code, calls, _ = self.open([0, 0])
        self.assertEqual(code, 0)
        self.assertEqual(calls[0], ['python3', helper.IMAGE_WORKSPACE, 'recover'])
        self.assertEqual(calls[1][:4], ['tmux', '-u', 'new-session', '-A'])

    def test_a_failed_restore_leaves_the_error_on_the_screen_of_a_plain_shell(self):
        code, calls, error = self.open([1])
        self.assertEqual((code, len(calls)), (1, 1))
        self.assertIn('the workspace of the previous boot did not start again', error)

    def test_only_agent_records_the_workspace(self):
        with patch.object(helper.os, 'geteuid', return_value=0), patch.object(helper.pwd, 'getpwnam') as user, \
                patch.object(helper.os, 'execvp') as execute, contextlib.redirect_stderr(io.StringIO()):
            user.return_value.pw_uid = 1004
            self.assertEqual(helper.main(['record']), 1)
        execute.assert_not_called()
        with patch.object(helper.os, 'geteuid', return_value=1004), patch.object(helper.pwd, 'getpwnam') as user, \
                patch.object(helper.os, 'execvp') as execute:
            user.return_value.pw_uid = 1004
            helper.main(['record', '--claude-hook'])
        execute.assert_called_once_with('python3', ['python3', helper.IMAGE_WORKSPACE, 'record', '--claude-hook'])


class ImageHooks(unittest.TestCase):
    def test_tmux_records_each_change_of_the_workspace(self):
        conf = (REPO / 'ansible/roles/vm-template-builder/files/air-root/tmux.conf').read_text()
        hooks = {line.split()[2] for line in conf.splitlines() if line.startswith('set-hook -g ')}
        self.assertEqual(hooks, {'after-new-session', 'after-new-window', 'after-split-window', 'after-kill-pane',
                                 'after-swap-window', 'window-linked', 'pane-exited', 'window-unlinked',
                                 'window-renamed', 'window-layout-changed', 'session-renamed', 'session-closed'})
        for line in conf.splitlines():
            if line.startswith('set-hook'):
                # -E shows the error text of a failed hook; tmux drops it without -E.
                self.assertTrue(line.endswith('"run-shell -b -E \'/usr/local/bin/klokast-air-workspace record\'"'), line)

    def test_a_record_writes_nothing_to_the_pane_or_the_conversation(self):
        # tmux showed {"recorded": true} in the pane at each event (2026-12-09).
        for argv, hook in ((['record'], None), (['record', '--claude-hook'], '{"hook_event_name": "SessionEnd"}')):
            with patch.object(sys, 'argv', ['klokast-air-workspace'] + argv), \
                    patch.object(image, 'record', return_value=True) as record, \
                    patch('sys.stdin', io.StringIO(hook or '')), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                image.main()
            record.assert_called_once_with(hook)
            self.assertEqual(out.getvalue(), '', argv)


if __name__ == '__main__':
    unittest.main()
