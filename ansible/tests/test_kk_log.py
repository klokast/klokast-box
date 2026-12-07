"""kk log merges the event logs of the controllers; kk log files asks each controller for its own files and for the files of the boxes that it owns."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'klokast-dev/lib'))
import log_client as logs
import authority_fixture

# Each controller owns its box; boxa is the platform owner.
AUTHORITY = authority_fixture.GUARD_MODULE.authority(authority_fixture.instance(('boxa', 'boxb')))

TOTALS = {'files': 3, 'bytes': 10, 'expire': 1, 'expire_bytes': 4, 'unregistered': 0, 'large': 0}


def machine(name, **extra):
    return dict({'machine': name, 'state': 'reachable', 'totals': dict(TOTALS), 'roots': [], 'unregistered': [],
                 'large': [], 'days': 14, 'runs': 10}, **extra)


class KkLogFilesTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        def remote(user, host, argv, **kwargs):
            self.calls.append((host, argv))
            if argv[0].endswith('klokast-controller-guard'):
                return authority_fixture.status(host[:-4])
            scope = argv[argv.index('--scope') + 1]
            return {'log': '/run.log', 'machines': [machine(host)] if scope == 'local' else [machine(host[:-4] + '-dom0')]}
        for target, name, value in ((logs.client, 'remote', remote),
                                    (logs.client, 'declared_controllers', lambda instance: ['boxa', 'boxb']),
                                    (logs.client, 'declared_boxes', lambda instance: ['boxa', 'boxb']),
                                    (logs.client, 'authority', lambda instance: AUTHORITY)):
            mock = patch.object(target, name, side_effect=value); mock.start(); self.addCleanup(mock.stop)

    def run_kk(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = logs.main(['--instance', '/fixture', *argv])
        return code, output.getvalue()

    def test_report_covers_each_controller_and_the_boxes_that_it_owns(self):
        code, text = self.run_kk('files')
        self.assertEqual(code, 0, text)
        scans = [(host, argv[argv.index('--scope') + 1]) for host, argv in self.calls if 'scan' in argv]
        self.assertEqual(scans, [('boxa-ops', 'local'), ('boxb-ops', 'local'), ('boxa-ops', 'platform'), ('boxb-ops', 'platform')])
        for name in ('boxa-ops', 'boxb-ops', 'boxa-dom0', 'boxb-dom0', 'Operations journal'): self.assertIn(name, text)

    def test_an_unreachable_owner_is_named(self):
        remote = logs.client.remote.side_effect
        def unreachable(user, host, argv, **kwargs):
            if host == 'boxb-ops': raise RuntimeError('no route to host')
            return remote(user, host, argv, **kwargs)
        logs.client.remote.side_effect = unreachable
        code, text = self.run_kk('files')
        self.assertEqual(code, 1, text)
        self.assertIn('boxb-ops does not answer, so the logs of the boxes that it owns are not shown', text)

    def test_clean_plans_unless_apply_is_given(self):
        code, text = self.run_kk('clean')
        self.assertIn('Nothing was deleted', text)
        self.assertFalse(any('--apply' in argv for _, argv in self.calls))
        self.calls.clear(); self.run_kk('clean', '--apply')
        self.assertEqual(sum('--apply' in argv for _, argv in self.calls), 4)

    def test_files_of_one_machine_are_listed(self):
        with patch.object(logs, 'listing', return_value=0) as listing:
            code, text = self.run_kk('files', 'boxa-dom0', '--expired')
        self.assertEqual(code, 0, text)
        listing.assert_called_once_with('/fixture', 'boxa-dom0', True)
        code, text = self.run_kk('files', '--expired')
        self.assertEqual(code, 2); self.assertIn('--expired needs a MACHINE', text)

    def test_machines_route_to_their_controller(self):
        self.assertEqual(logs.route('/fixture', 'boxb-ops'), ('boxb', 'local'))
        self.assertEqual(logs.route('/fixture', 'boxb-dom0'), ('boxb', 'platform'))
        self.assertEqual(logs.route('/fixture', 'boxa-dmz'), ('boxa', 'platform'))
        with self.assertRaises(ValueError): logs.route('/fixture', 'boxc-ops')

    def test_contents_never_reach_a_machine_other_than_the_macbook(self):
        with patch.object(logs.platform, 'system', return_value='Linux'), tempfile.TemporaryDirectory() as directory:
            code, text = self.run_kk('get', 'boxa-dom0', '/var/log/messages', '--to', directory)
            self.assertEqual(code, 2); self.assertIn('only on the operator MacBook', text)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_journal_shows_entries_and_expiring_other_files(self):
        journal = '/var/lib/klokast/operations-journal'
        roots = [{'root': journal, 'rule': 'audit', 'files': 3, 'bytes': 30, 'expire': 0, 'oldest': 1, 'newest': 2,
                  'children': {'cases': 2, 'forum': 1}},
                 {'root': journal, 'rule': 'age', 'files': 5, 'bytes': 50, 'expire': 4, 'oldest': 1, 'newest': 2}]
        with patch.object(logs, 'collect', return_value=([machine('boxa-ops', roots=roots)], [], [])):
            code, text = self.run_kk('files')
        self.assertEqual(code, 0, text)
        self.assertRegex(text, r'boxa-ops\s+platform owner\s+2\s+1\s+30 B .* 5 \(50 B\), 4 expired')

    def test_unregistered_files_need_attention(self):
        with patch.object(logs, 'collect', return_value=([machine('boxa-ops', unregistered=[{'path': '/srv/x.log', 'bytes': 1}],
                                                                   totals=dict(TOTALS, unregistered=1))], [], [])):
            code, text = self.run_kk('files')
        self.assertEqual(code, 1); self.assertIn('unregistered /srv/x.log', text)


T = '2026-11-30T16:08:%02dZ'
# Each controller serves only its own event log.
EVENTS = {'boxa': [T % 1 + ' boxa-ops platform: started update plan ' + 'f' * 24, T % 4 + ' boxa-ops boxb-dom0: update started',
                   T % 4 + ' boxa-ops boxb-dom0: update job x: waiting'],
          'boxb': [T % 2 + ' boxb-ops boxb: started the owner run', T % 3 + ' boxb-ops boxb-dmz: update started',
                   'not a log line', T % 5 + ' boxb-ops boxb-dmz: escape \x1b[2J']}


class KkLogEventTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.events = {box: list(lines) for box, lines in EVENTS.items()}
        self.tasks = {}
        def remote(user, host, argv, **kwargs):
            box = host[:-4]
            self.calls.append((host, argv[1:]))
            if isinstance(self.events[box], Exception): raise self.events[box]
            option = lambda name: argv[argv.index(name) + 1] if name in argv else None
            lines = [l for l in self.events[box] if l[:20] >= (option('--since') or '')]
            if option('--target'): lines = [l for l in lines if ' ' + option('--target') in l]
            if option('--lines'): lines = lines[-int(option('--lines')):]
            value = {'now': max([option('--since') or T % 0, *(l[:20] for l in self.events[box] if l[:1] == '2')]), 'lines': lines}
            # A controller checkout older than the task lines answers without tasks.
            if box in self.tasks: value['tasks'] = self.tasks[box]
            return value
        for name, value in (('remote', remote), ('declared_controllers', lambda instance: ['boxa', 'boxb']),
                            ('declared_boxes', lambda instance: ['boxa', 'boxb']), ('local_host', lambda: 'macbook')):
            mock = patch.object(logs.client, name, side_effect=value); mock.start(); self.addCleanup(mock.stop)

    def run_kk(self, *argv):
        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = logs.main(['--instance', '/fixture', *argv])
        return code, output.getvalue(), error.getvalue()

    def test_the_logs_of_all_controllers_merge_in_time_order(self):
        code, text, error = self.run_kk()
        self.assertEqual(code, 0, error)
        self.assertEqual(text.splitlines(), [T % 1 + ' boxa-ops platform: started update plan ' + 'f' * 24,
                                             T % 2 + ' boxb-ops boxb: started the owner run',
                                             T % 3 + ' boxb-ops boxb-dmz: update started',
                                             T % 4 + ' boxa-ops boxb-dom0: update started',
                                             T % 4 + ' boxa-ops boxb-dom0: update job x: waiting'])
        # A line that is not a log line, or that holds a control character, is not printed.
        self.assertNotIn('\x1b', text)
        self.assertEqual([argv for _, argv in self.calls], [['events', '--lines', '50']] * 2)

    def test_lines_and_target_select_the_events(self):
        code, text, error = self.run_kk('boxb-dom0', '-n', '1')
        self.assertEqual(code, 0, error)
        self.assertEqual(text.splitlines(), [T % 4 + ' boxa-ops boxb-dom0: update job x: waiting'])
        self.assertEqual([argv for _, argv in self.calls], [['events', '--target', 'boxb-dom0', '--lines', '1']] * 2)
        self.calls.clear()
        self.assertEqual(self.run_kk('boxb')[0], 0)
        self.assertEqual(self.calls[0][1][:3], ['events', '--target', 'boxb'])

    def test_a_target_must_be_a_declared_box_or_machine(self):
        for target in ('boxc', 'boxa-web', 'boxc-dom0'):
            code, text, error = self.run_kk(target)
            self.assertEqual(code, 2, target); self.assertIn('kk log: ', error)
        self.assertEqual(self.calls, [])

    def test_a_silent_controller_is_named_and_fails_the_command(self):
        self.events['boxb'] = RuntimeError('boxb-ops: timeout')
        code, text, error = self.run_kk()
        self.assertEqual(code, 1)
        self.assertEqual(len(text.splitlines()), 3)
        self.assertIn(' macbook kk: boxb-ops does not answer, so its events are not shown', error)

    def test_follow_prints_each_new_line_once_until_ctrl_c(self):
        polls = []
        def sleep(seconds):
            polls.append(seconds)
            if len(polls) == 1: self.events['boxb'].append(T % 6 + ' boxb-ops boxb-dmz: update complete')
            if len(polls) == 2: raise KeyboardInterrupt
        with patch.object(logs.time, 'sleep', side_effect=sleep):
            code, text, error = self.run_kk('-f', '-n', '2')
        self.assertEqual(code, 130)
        lines = [line for line in text.splitlines() if line]
        self.assertEqual(lines, [T % 4 + ' boxa-ops boxb-dom0: update started', T % 4 + ' boxa-ops boxb-dom0: update job x: waiting',
                                 T % 6 + ' boxb-ops boxb-dmz: update complete'])
        # The next reads ask each controller from the time at which its previous read started.
        self.assertEqual([argv for _, argv in self.calls[2:]], [['events', '--since', T % 4], ['events', '--since', T % 5]])

    def test_follow_tells_after_a_quiet_time_that_it_still_reads_the_controllers(self):
        clock = [1000.0]
        polls = []
        def sleep(seconds):
            polls.append(seconds); clock[0] += seconds
            if len(polls) == 21: self.events['boxb'].append(T % 6 + ' boxb-ops boxb-dmz: update complete')
            if len(polls) == 22: self.events['boxb'] = RuntimeError('boxb-ops: timeout')
            if len(polls) == 45: raise KeyboardInterrupt
        with patch.object(logs.time, 'sleep', side_effect=sleep), patch.object(logs.time, 'monotonic', side_effect=lambda: clock[0]):
            code, text, error = self.run_kk('-f', '-n', '2')
        self.assertEqual(code, 130)
        quiet = [line.split(' kk: ', 1)[1] for line in text.splitlines() if ' macbook kk: ' in line]
        # One line after each 5 minutes without an event; a new event starts the count again, and the line
        # names only the controllers that answer.
        self.assertEqual(quiet, ['no new event for 5 min; boxa-ops, boxb-ops answer. Waiting.',
                                 'boxb-ops does not answer; a dom0 update can reboot it. Retrying. Cause: boxb-ops: timeout',
                                 'no new event for 5 min; boxa-ops answers. Waiting.'])

    def test_follow_shows_the_task_of_a_running_job_instead_of_the_quiet_line(self):
        clock = [1000.0]
        polls = []
        job = lambda task, seconds: {'subject': 'boxa-ops', 'stage': 'configuring the replacement boxa-ops', 'task': task,
                                     'stage_seconds': 600 + seconds, 'task_seconds': seconds}
        self.tasks['boxb'] = [job('ops-controller : Read the package policy', 5)]
        def sleep(seconds):
            polls.append(seconds); clock[0] += seconds
            # A task that changes within a minute is not printed; after a minute the current one is.
            if len(polls) == 2: self.tasks['boxb'] = [job('ops-controller : Install the toolchain', 0)]
            if len(polls) == 3: self.tasks['boxb'] = [job('ops-controller : Clone the repositories', 0)]
            if len(polls) == 4: self.tasks['boxb'] = [job('ops-controller : Clone the repositories', 400), {'subject': 'bad'}]
            if len(polls) == 26: self.tasks['boxb'] = []
            if len(polls) == 45: raise KeyboardInterrupt
        with patch.object(logs.time, 'sleep', side_effect=sleep), patch.object(logs.time, 'monotonic', side_effect=lambda: clock[0]):
            code, text, error = self.run_kk('-f', '-n', '2')
        self.assertEqual(code, 130)
        shown = [line.split(' kk: ', 1)[1] for line in text.splitlines() if ' macbook kk: ' in line]
        # Only a line that repeats the previous line of the job tells the times; the quiet line
        # comes back only 5 minutes after the last task line of the ended job.
        self.assertEqual(shown, ['boxa-ops: Configuring the replacement boxa-ops: ops-controller : Read the package policy',
                                 'boxa-ops: Configuring the replacement boxa-ops: ops-controller : Clone the repositories',
                                 'boxa-ops: Configuring the replacement boxa-ops (16 min in this stage): '
                                 'ops-controller : Clone the repositories (this task for 6 min)',
                                 'no new event for 5 min; boxa-ops, boxb-ops answer. Waiting.'])

    def test_all_saves_the_merged_events_in_a_new_file_on_the_macbook(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(logs.platform, 'system', return_value='Darwin'):
            code, text, error = self.run_kk('--all', '--to', directory)
            self.assertEqual(code, 0, error)
            files = list(Path(directory).iterdir())
            self.assertEqual(len(files), 1); self.assertRegex(files[0].name, r'^klokast-events-[0-9]{8}T[0-9]{6}Z\.log$')
            self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
            self.assertEqual(files[0].read_text().splitlines()[0], T % 1 + ' boxa-ops platform: started update plan ' + 'f' * 24)
            self.assertEqual(len(files[0].read_text().splitlines()), 5)
            self.assertIn(str(files[0]) + ' (5 events)', text)
        self.assertEqual([argv for _, argv in self.calls], [['events']] * 2)

    def test_all_runs_only_on_the_macbook(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(logs.platform, 'system', return_value='Linux'):
            code, text, error = self.run_kk('--all', '--to', directory)
            self.assertEqual(code, 2); self.assertIn('only on the operator MacBook', error)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_options_that_do_not_fit_are_refused(self):
        for argv in (['--all', '-n', '5'], ['--to', '/tmp'], ['-f', '--all'], ['-n', '0']):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()): logs.main(['--instance', '/fixture', *argv])


if __name__ == '__main__': unittest.main()
