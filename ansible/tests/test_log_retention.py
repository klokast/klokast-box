"""Log retention deletes only expired log files and whole old evidence entries."""
from contextlib import redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import log_retention as retention
import platform_logs

NOW = 2_000_000_000
OLD = NOW - 30 * 86400
NEW = NOW - 86400


class RetentionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.prefix = os.path.realpath(directory.name)

    def file(self, path, when=OLD, text='x'):
        target = Path(self.prefix + path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        os.utime(target, (when, when))
        return target

    def clean(self, machine='boxa-ops', apply=True):
        return retention.clean(machine, apply, self.prefix, NOW)

    def test_runs_keep_the_newest_runs_and_never_delete_records(self):
        root = '/var/lib/klokast/updates/discovery/router/'
        logs = [self.file(root + '%02d/render.log' % n, OLD + n) for n in range(12)]
        records = [self.file(root + '%02d/arguments.json' % n, OLD + n) for n in range(12)]
        recent = self.file(root + '00/late.log', NEW)
        result = self.clean()
        # The recent file makes run 00 the newest, so runs 01 and 02 are outside the newest 10.
        self.assertEqual(result['deleted']['files'], 2)
        self.assertFalse(logs[1].exists() or logs[2].exists())
        self.assertTrue(all(p.exists() for p in records + logs[3:] + [recent, logs[0]]))

    def test_loose_controller_logs_expire_by_age(self):
        loose = self.file('/home/smith/private/klokast/k002-ops-update-20261114T085049Z.log')
        fresh = self.file('/home/smith/private/klokast/today.log', NEW)
        self.clean()
        self.assertFalse(loose.exists()); self.assertTrue(fresh.exists())

    def test_evidence_is_plain_scratch_and_emptied_directories_go(self):
        base = '/home/smith/private/klokast/evidence/'
        old = self.file(base + 'repro-matrix/out/result.json')
        kept = self.file(base + 'audit/KEEP'); fresh = self.file(base + 'current/new.md', NEW)
        result = self.clean()
        self.assertFalse(old.exists() or kept.exists() or old.parent.parent.exists())
        self.assertTrue(fresh.exists() and Path(self.prefix + base).is_dir())
        self.assertEqual(result['deleted']['files'], 2)

    def test_journal_entries_stay_and_other_journal_files_expire(self):
        journal = '/var/lib/klokast/operations-journal/'
        note = self.file(journal + 'cases/router-updater/20260901T000000Z-XXabCdEf.md')
        forum = self.file(journal + 'forum/router-updater/20260901T000000Z-abandoned-seed.md')
        raw = self.file(journal + 'cases/router-updater/images-plan.log')
        code = self.file(journal + 'cases/vm-nightly/public-tests/internal/README.md')
        fresh = self.file(journal + 'cases/vm-nightly/today.log', NEW)
        recovery = self.file('/var/lib/klokast/updates/recovery/1/step.log')
        result = self.clean()
        self.assertTrue(note.exists() and forum.exists() and fresh.exists() and recovery.exists())
        self.assertFalse(raw.exists() or code.exists() or code.parent.exists())
        groups = {r['rule']: r for r in result['roots'] if r['root'].endswith('/operations-journal')}
        self.assertEqual(groups['audit']['children'], {'cases': 1, 'forum': 1})
        self.assertEqual((groups['age']['files'], groups['age']['expire']), (3, 2))

    def test_dry_run_plans_without_deleting(self):
        loose = self.file('/home/smith/private/klokast/old.log')
        result = self.clean(apply=False)
        self.assertTrue(loose.exists())
        self.assertEqual((result['totals']['expire'], result['deleted']['files']), (1, 0))

    def test_unregistered_logs_are_reported_and_kept(self):
        stray = self.file('/srv/app/debug.log')
        result = self.clean('boxa-vpn-egress')
        self.assertTrue(stray.exists())
        self.assertEqual([r['path'] for r in result['unregistered']], [str(stray)])

    def test_dom0_test_runs_and_old_xen_logs_expire(self):
        test = self.file('/mnt/dom0_data/klokast-vm-recovery-tests/a/state/operations/b/run.log')
        for n in range(retention.RUNS): self.file('/mnt/dom0_data/klokast-vm-recovery-tests/n%d/run.log' % n, NEW)
        xen = self.file('/var/log/xen/qemu-dm-old.log')
        self.clean('boxa-dom0')
        self.assertFalse(test.exists() or xen.exists())

    def test_air_tool_logs_and_old_handoff_exports_expire(self):
        mcp = self.file('/home/agent/.cache/claude-cli-nodejs/-home-agent-src/mcp-logs-claude-artifacts/a.jsonl')
        npm = self.file('/home/agent/.npm/_logs/2026-10-01-debug-0.log')
        exports = [self.file('/home/agent/.local/state/klokast/handoffs/%024x/export.json' % n, OLD + n)
                   for n in range(retention.RUNS + 1)]
        self.clean('boxa-air')
        self.assertFalse(mcp.exists() or npm.exists() or exports[0].exists())
        self.assertTrue(all(p.exists() for p in exports[1:]))

    def test_links_and_changed_files_are_never_deleted(self):
        outside = self.file('/etc/secret.log')
        link = Path(self.prefix + '/home/smith/private/klokast/link.log')
        link.parent.mkdir(parents=True, exist_ok=True); link.symlink_to(outside)
        self.clean()
        self.assertTrue(outside.exists() and link.is_symlink())
        target = self.file('/home/smith/private/klokast/old.log')
        _, _, rows, units = retention.scan('boxa-ops', self.prefix, NOW)
        os.utime(target, (OLD + 5, OLD + 5))
        with self.assertRaisesRegex(RuntimeError, 'changed after the scan'): retention.remove(units[0], rows)
        self.assertTrue(target.exists())

    def test_check_accepts_only_listed_files(self):
        log = self.file('/var/lib/klokast/ops-nightly/20261101T000000.000000Z.log')
        secret = self.file('/var/lib/klokast/ops-nightly/credentials.json')
        self.assertEqual(retention.check('boxa-ops', str(log), self.prefix)['path'], str(log))
        for path in (str(secret), str(log.parent) + '/../ops-nightly/' + log.name, 'relative.log'):
            with self.assertRaises(ValueError): retention.check('boxa-ops', path, self.prefix)

    def test_large_files_are_flagged(self):
        self.file('/var/log/messages', NEW)
        with patch.object(retention, 'LARGE', 0):
            _, found, rows, _ = retention.scan('boxa-router', self.prefix, NOW)
        self.assertEqual(retention.summary('boxa-router', found, rows)['totals']['large'], 1)

    def test_a_refusal_prints_its_cause_for_the_controller(self):
        import contextlib, io, json
        output = io.StringIO()
        with patch.object(retention.socket, 'gethostname', return_value='boxa-dom0'), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = retention.main(['--machine', 'boxa-dom0', 'check', '/etc/shadow'])
        value = json.loads(output.getvalue())
        self.assertEqual((code, value['state']), (1, 'failed'))
        self.assertIn('not a log file that the retention policy lists: /etc/shadow', value['error'])

    def test_machine_names_select_the_role(self):
        self.assertEqual(retention.role_of('k001-vpn-egress'), 'vpn-egress')
        with self.assertRaises(ValueError): retention.role_of('k001-print')


class CodexSessionTests(unittest.TestCase):
    """Old Codex sessions leave through codex delete; linked or open sessions stay."""
    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.prefix = os.path.realpath(directory.name)
        self.home = Path(self.prefix + '/home/agent/.codex')
        (self.home / 'sessions').mkdir(parents=True)
        self.db = sqlite3.connect(self.home / 'state_5.sqlite')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT, updated_at INTEGER, attached_thread_parent_id TEXT)')
        self.deleted = []
        def delete(prefix, session):
            self.deleted.append(session)
            row = self.db.execute('SELECT rollout_path FROM threads WHERE id=?', (session,)).fetchone()
            os.unlink(prefix + row[0])
        mock = patch.object(retention, 'codex_delete', side_effect=delete); mock.start(); self.addCleanup(mock.stop)

    def session(self, number, when, parent=None, attached=None, first=None):
        session = '00000000-0000-0000-0000-%012d' % number
        path = '/home/agent/.codex/sessions/2026/10/01/rollout-%s.jsonl' % session
        meta = {'type': 'session_meta', 'payload': {'id': session}}
        if parent: meta['payload']['history_base'] = {'thread_id': parent}
        target = Path(self.prefix + path); target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((first if first is not None else json.dumps(meta)) + '\n')
        os.utime(target, (when, when))
        self.db.execute('INSERT INTO threads VALUES (?,?,?,?)', (session, path, when, attached)); self.db.commit()
        return session, target

    def clean(self):
        return retention.clean('boxa-air', True, self.prefix, NOW)

    def test_old_sessions_are_deleted_natively(self):
        old, old_file = self.session(1, OLD)
        new, new_file = self.session(2, NEW)
        result = self.clean()
        self.assertEqual((self.deleted, result['deleted']['sessions']), ([old], 1))
        self.assertTrue(new_file.exists())

    def test_fork_and_attachment_links_keep_old_sessions(self):
        parent, _ = self.session(1, OLD)
        self.session(2, NEW, parent=parent)
        ancestor, _ = self.session(3, OLD)
        middle, _ = self.session(4, OLD, parent=ancestor)
        self.session(5, NEW, attached=middle)
        self.clean()
        self.assertEqual(self.deleted, [])

    def test_a_live_writer_keeps_its_session(self):
        session, _ = self.session(1, OLD)
        locks = self.home / 'thread-writer-locks'; locks.mkdir()
        with open(locks / (session + '.lock'), 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.clean()
        self.assertEqual(self.deleted, [])

    def test_unknown_lineage_keeps_every_session(self):
        self.session(1, OLD)
        self.session(2, NEW, first='not json')
        self.clean()
        self.assertEqual(self.deleted, [])

    def test_unindexed_old_rollout_is_a_plain_file(self):
        orphan = Path(self.prefix + '/home/agent/.codex/sessions/2026/09/01/rollout-orphan.jsonl')
        orphan.parent.mkdir(parents=True); orphan.write_text('{}\n'); os.utime(orphan, (OLD, OLD))
        self.clean()
        self.assertFalse(orphan.exists() or orphan.parent.exists())
        self.assertEqual(self.deleted, [])

    def test_a_delete_that_keeps_the_file_is_an_error(self):
        self.session(1, OLD)
        with patch.object(retention, 'codex_delete'):
            result = self.clean()
        self.assertIn('codex delete kept the session file', result['errors'][0])


class RunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.prefix = os.path.realpath(directory.name)

    def clean(self, apply=True, days=retention.DAYS):
        return retention.clean('boxa-air', apply, self.prefix, NOW, days)


class PromptHistoryTests(RunnerTests):
    """The prompt history has no native age limit: retention rewrites it under the lock of the harness."""
    FORMATS = (('.claude', lambda when: {'display': 'x', 'timestamp': when * 1000}),
               ('.codex', lambda when: {'session_id': 's', 'ts': when, 'text': 'x'}))

    def history(self, home, lines):
        path = Path(self.prefix + retention.AGENT, home, 'history.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join((line if isinstance(line, str) else json.dumps(line)) + '\n' for line in lines))
        path.chmod(0o600)
        return path

    def test_old_prompts_go_and_new_prompts_stay(self):
        for home, entry in self.FORMATS:
            with self.subTest(home=home):
                path = self.history(home, [entry(OLD), entry(OLD + 1), entry(NEW)])
                before = path.read_bytes()
                planned = self.clean(apply=False)
                self.assertEqual((planned['totals']['expire_prompts'], planned['deleted']['prompts']), (2, 0))
                self.assertEqual(path.read_bytes(), before)
                result = self.clean()
                self.assertEqual((result['deleted']['prompts'], result['errors']), (2, []))
                self.assertEqual(path.read_text(), json.dumps(entry(NEW)) + '\n')
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual([p.name for p in path.parent.iterdir()], ['history.jsonl'])
                path.unlink()

    def test_the_declared_days_limit_prompts_and_not_logs(self):
        path = self.history('.claude', [{'timestamp': OLD * 1000}, {'timestamp': NEW * 1000}])
        log = Path(self.prefix + '/home/agent/.npm/_logs/a.log'); log.parent.mkdir(parents=True); log.write_text('x')
        os.utime(log, (OLD, OLD))
        self.assertEqual(self.clean(days=60)['deleted']['prompts'], 0)
        self.assertFalse(log.exists())
        self.assertEqual(self.clean(days=1)['deleted']['prompts'], 1)
        self.assertIn(str(NEW * 1000), path.read_text())

    def test_an_unknown_format_keeps_each_prompt(self):
        path = self.history('.claude', [{'timestamp': OLD * 1000}, {'time': NEW}])
        result = self.clean()
        self.assertIn('line 2 has no time in a known format; no prompt was deleted', result['errors'][0])
        self.assertEqual(len(path.read_text().splitlines()), 2)
        self.assertFalse(Path(str(path) + '.lock').exists())

    def test_an_interrupted_line_expires_with_the_line_before_it(self):
        path = self.history('.codex', [{'ts': OLD}, '{"ts": 19', {'ts': NEW}, '{"ts"'])
        self.assertEqual(self.clean()['deleted']['prompts'], 2)
        self.assertEqual(path.read_text(), '{"ts": %d}\n{"ts"\n' % NEW)

    def test_a_lock_of_the_harness_keeps_the_file(self):
        claude = self.history('.claude', [{'timestamp': OLD * 1000}]); os.mkdir(str(claude) + '.lock')
        codex = self.history('.codex', [{'ts': OLD}])
        with codex.open('rb') as held, patch.object(retention, 'LOCK_SECONDS', 0):
            fcntl.flock(held, fcntl.LOCK_SH)
            result = self.clean()
        self.assertEqual(len([e for e in result['errors'] if 'the history lock is still in use after 0 s' in e]), 2)
        self.assertTrue(claude.read_text() and codex.read_text())
        self.assertTrue(Path(str(claude) + '.lock').exists())

    def test_a_link_is_not_followed(self):
        target = Path(self.prefix, 'target'); target.write_text('{"timestamp": %d}\n' % (OLD * 1000))
        path = self.history('.claude', []); path.unlink(); path.symlink_to(target)
        self.assertEqual(len(self.clean()['errors']), 1)
        self.assertTrue(target.read_text() and path.is_symlink())

    def test_the_instance_field_and_its_default(self):
        self.assertEqual(retention.runner_days({}), 14)
        self.assertEqual(retention.runner_days({'airunner-retention-days': 30}), 30)
        schema = json.loads((ROOT / 'schemas/klokast-instance-v1.schema.json').read_text())
        self.assertIn(retention.FIELD, schema['properties'])
        self.assertIn('%d without this field' % retention.DAYS, schema['properties'][retention.FIELD]['description'])


class OpenDiscussionTests(RunnerTests):
    """Claude Code deletes an old transcript also while its session is open (k002-air, 2026-12-31)."""
    OPEN, CLOSED = '11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'

    def file(self, path, text):
        target = Path(self.prefix + retention.AGENT, path)
        target.parent.mkdir(parents=True, exist_ok=True); target.write_text(text); os.utime(target, (OLD, OLD))
        return target

    def test_the_transcript_of_an_open_discussion_gets_the_current_time(self):
        transcripts = [self.file('.claude/projects/-home-agent/%s.jsonl' % s, '{}\n') for s in (self.OPEN, self.CLOSED)]
        self.file(retention.LIVE + '/boot.json', json.dumps({'workspace': {'claude': [self.OPEN, '../' + self.CLOSED]}}))
        self.file(retention.LIVE + '/shells.json', json.dumps({'workspace': {}}))
        self.clean(apply=False)
        self.assertEqual([p.stat().st_mtime for p in transcripts], [OLD, OLD])
        result = self.clean()
        self.assertEqual([p.stat().st_mtime for p in transcripts], [NOW, OLD])
        self.assertEqual((result['open_discussions'], result['errors']), (1, []))
        # The nightly record shows the number, and only for a runner.
        self.assertEqual(platform_logs.summary_line(result)['open_discussions'], 1)
        self.assertNotIn('open_discussions', platform_logs.summary_line({'machine': 'boxa-dom0', 'state': 'reachable'}))
        # A message after the start of this run is newer than the run.
        os.utime(transcripts[0], (NOW + 5, NOW + 5)); self.clean()
        self.assertEqual(transcripts[0].stat().st_mtime, NOW + 5)

    def test_an_unreadable_record_is_an_error(self):
        for text in ('{', '[]', '{"workspace": {"claude": 1}}'):
            with self.subTest(text=text):
                path = self.file(retention.LIVE + '/boot.json', text)
                self.assertIn(str(path) + ': cannot renew the open discussions: ', self.clean()['errors'][0])


class RunnerAccountTests(unittest.TestCase):
    """Root on a runner must not follow paths that the agent controls."""

    def main(self, machine, uid):
        steps = []
        account = type('P', (), {'pw_name': 'agent', 'pw_uid': 1004, 'pw_gid': 1004, 'pw_dir': '/home/agent'})()
        with patch.object(retention.socket, 'gethostname', return_value=machine), \
                patch.object(retention.os, 'umask'), patch.object(retention.os, 'geteuid', return_value=uid), \
                patch.object(retention.pwd, 'getpwnam', return_value=account), \
                patch.object(retention.os, 'initgroups', side_effect=lambda *a: steps.append(('initgroups', *a))), \
                patch.object(retention.os, 'setgid', side_effect=lambda *a: steps.append(('setgid', *a))), \
                patch.object(retention.os, 'setuid', side_effect=lambda *a: steps.append(('setuid', *a))), \
                patch.dict(os.environ, HOME='/root'), redirect_stdout(io.StringIO()), \
                patch.object(retention, 'clean', side_effect=lambda *a, **k: steps.append(('clean', os.environ['HOME'])) or {}):
            self.assertEqual(retention.main(['--machine', machine, 'clean', '--apply']), 0)
        return steps

    def test_a_runner_leaves_root_before_it_reads_a_path(self):
        self.assertEqual(self.main('boxa-air', 0), [
            ('initgroups', 'agent', 1004), ('setgid', 1004), ('setuid', 1004), ('clean', '/home/agent')])
        self.assertEqual(self.main('boxa-air', 1004)[0][0], 'clean')
        self.assertEqual(self.main('boxa-dom0', 0), [('clean', '/root')])

    def test_each_deletion_rule_of_a_runner_is_below_its_home(self):
        for entry in retention.POLICY:
            if entry.rule != 'audit' and {'air', '*'} & set(entry.roles):
                self.assertTrue(entry.root.startswith(retention.AGENT + '/'), entry)

    def test_the_native_command_deletes_a_session(self):
        with patch.object(retention.subprocess, 'run', return_value=type('R', (), {'returncode': 0})()) as run:
            retention.codex_delete('', '00000000-0000-0000-0000-000000000001')
        self.assertEqual(run.call_args.args[0], [retention.CODEX, 'delete', '--force', '00000000-0000-0000-0000-000000000001'])


if __name__ == '__main__': unittest.main()
