"""The event log of a controller: one syslog-style line per event, read by kk log."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ansible/lib'))
import platform_events as events

LINE = r'^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z k001-ops '


class EventLog(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'events.log'
        for target, name, value in ((events, 'PATH', self.path), (events.socket, 'gethostname', lambda: 'k001-ops.tail0.ts.net')):
            mock = patch.object(target, name, value); mock.start(); self.addCleanup(mock.stop)

    def test_an_event_is_one_line_with_time_host_and_subject(self):
        line = events.record('k001-dom0', 'update failed:\n  Traceback \x1b[31mred\tend')
        self.assertRegex(line, LINE + r'k001-dom0: update failed: Traceback \[31mred end$')
        self.assertEqual(self.path.read_text(), line + '\n')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(len(events.record('k001', 'x' * 5000)) < events.TEXT_LIMIT + 60)

    def test_an_invalid_subject_is_refused(self):
        for subject in ('K001', 'k001 x', '', '-k001', 'k001:'):
            with self.assertRaises(ValueError): events.record(subject, 'x')

    def test_a_machine_without_the_state_directory_records_nothing(self):
        with patch.object(events, 'PATH', self.path.parent / 'absent' / 'events.log'):
            self.assertIsNone(events.record('k001', 'x'))

    def test_a_full_log_is_renamed_and_a_new_one_starts(self):
        with patch.object(events, 'LIMIT', 200):
            first = [events.record('k001', 'event %d' % i) for i in range(5)]
            last = events.record('k001', 'after the limit')
        self.assertEqual(self.path.read_text(), last + '\n')
        self.assertEqual(self.path.with_name('events.log.1').read_text(), ''.join(line + '\n' for line in first))
        # The reader returns both files, the older one first.
        self.assertEqual(events.read()['lines'], first + [last])

    def test_read_selects_by_time_target_and_count_and_skips_invalid_lines(self):
        self.path.write_text('2026-11-30T16:08:01Z k002-ops platform: started update plan x\n'
                             'garbage\n'
                             '2026-11-30T16:08:02Z k002-ops k001-dom0: update started\n'
                             '2026-11-30T16:08:03Z k002-ops k0010-dmz: update started\n'
                             '2026-11-30T16:08:04Z k001-ops k001: the owner run ended: complete\n')
        lines = lambda **kw: [line[17:19] for line in events.read(**kw)['lines']]
        self.assertEqual(lines(), ['01', '02', '03', '04'])
        self.assertEqual(lines(target='k001'), ['02', '04'])
        self.assertEqual(lines(target='k001-dom0'), ['02'])
        self.assertEqual(lines(since='2026-11-30T16:08:03Z'), ['03', '04'])
        self.assertEqual(lines(lines=1), ['04'])
        self.assertRegex(events.read()['now'], r'^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z$')
        with self.assertRaises(ValueError): events.read(since='2026-11-30 16:08:03')
        with self.assertRaises(ValueError): events.read(target='K001')

    def test_a_published_stage_is_an_event_of_the_named_machine(self):
        import platform_maintenance
        progress = self.path.parent / 'progress.json'
        with patch.dict(os.environ, KLOKAST_PROGRESS=str(progress), KLOKAST_EVENT_SUBJECT='k001-air'):
            platform_maintenance.progress('image build: run the boot tests')
        self.assertRegex(self.path.read_text(), LINE + r'k001-air: image build: run the boot tests\n$')
        self.assertEqual(json.loads(progress.read_text())['progress'], 'image build: run the boot tests')
        os.environ.pop('KLOKAST_EVENT_SUBJECT', None)
        with patch.dict(os.environ, KLOKAST_PROGRESS=str(progress)):
            platform_maintenance.progress('no subject')
        self.assertNotIn('no subject', self.path.read_text())

    def test_each_job_state_change_and_new_check_is_an_event(self):
        import vm_image_update as update
        record = {'operation': 'c' * 24, 'box': 'k001', 'role': 'dmz', 'state': 'waiting', 'reason': 'checking', 'checks': []}
        job = self.path.parent / 'image-job.json'
        update.save(job, dict(record))
        update.save(job, dict(record))
        update.save(job, dict(record, checks=['No other update work is ongoing: OK']))
        update.save(job, dict(record, state='failed', error='AIR became busy', checks=['No other update work is ongoing: OK']))
        messages = [line.split(': ', 1)[1] for line in self.path.read_text().splitlines()]
        self.assertEqual(messages, ['update job ' + 'c' * 24 + ': waiting: checking', 'No other update work is ongoing: OK',
                                    'update job ' + 'c' * 24 + ': failed: AIR became busy'])
        self.assertTrue(all(' k001-ops k001-dmz: ' in line for line in self.path.read_text().splitlines()))


if __name__ == '__main__': unittest.main()
