"""The checks of a box after a nightly run and of one machine after its kk update job."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import update_checks as checks


class PathCheckTests(unittest.TestCase):
    def run_check(self, returncode, stdout='', stderr=''):
        done = checks.subprocess.CompletedProcess([], returncode, stdout, stderr)
        with patch.object(checks.subprocess, 'run', return_value=done) as run:
            return checks.path_check('boxb'), run.call_args.args[0]

    def test_via_derp_and_failed_paths_are_kept_apart(self):
        paths = [{'host': 'boxb-dom0', 'from': 'boxa-ops', 'path': 'not-via-DERP', 'detail': '[2001:db8::1]:41641 250ms'},
                 {'host': 'boxb-router', 'from': 'boxa-ops', 'path': 'via-DERP', 'detail': 'DERP(fra) 300ms'},
                 {'host': 'boxb-ops', 'from': 'boxa-ops', 'path': 'failed', 'detail': 'timed out'},
                 {'host': 'boxb-air', 'from': 'boxb-ops', 'path': 'offline', 'detail': 'skipped'}]
        result, argv = self.run_check(1, json.dumps({'box': 'boxb', 'paths': paths, 'problems': 2}))
        self.assertEqual(argv[1:], ['--box', 'boxb', '--json'])
        self.assertEqual(result, {'state': 'complete', 'box': 'boxb', 'via_derp': ['boxa-ops -> boxb-router: DERP(fra) 300ms'],
                                  'failed': ['boxa-ops -> boxb-ops: timed out']})

    def test_a_check_that_cannot_run_keeps_its_native_error(self):
        with self.assertRaisesRegex(RuntimeError, 'exit status 2: platform-tailnet-paths: no Tailnet machine of box boxb'):
            self.run_check(2, stderr='platform-tailnet-paths: no Tailnet machine of box boxb is in the network map\n')


class RelayCheckTests(unittest.TestCase):
    def test_the_gateway_of_the_owned_box_of_the_run_is_checked_and_a_failure_is_recorded(self):
        boxes = {'boxa': {'vpn-egress': {'clients': ['boxa-ops']}}, 'boxb': {'vpn-egress': {'clients': []}},
                 'boxc': {'vpn-egress': {'clients': []}}}
        snapshot = {'instance': {'boxes': boxes},
                    'controllers': {'local': 'boxa', 'owners': {'boxa': 'boxa', 'boxb': 'boxb', 'boxc': 'boxa'}}}
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            if argv[-1] == 'boxc': return subprocess.CompletedProcess(argv, 1, 'fatal: task\n', 'platform-vpn-egress: no gateway\n')
            return subprocess.CompletedProcess(argv, 0, '', '')
        with tempfile.TemporaryDirectory() as directory, patch.object(checks.events, 'PATH', Path(directory) / 'events.log'), \
                patch.object(checks.platform_source, 'snapshot', return_value=snapshot), \
                patch.object(checks.subprocess, 'run', side_effect=run), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            results = {box: checks.relay_check(box)['gateways'] for box in ('boxa', 'boxb', 'boxc')}
            events = [line.split(' ', 2)[2] for line in (Path(directory) / 'events.log').read_text().splitlines()]
        self.assertEqual(events, ['boxa-vpn-egress: relay check started', 'boxc-vpn-egress: relay check started'])
        # boxb belongs to boxb-ops, which checks its own gateway.
        self.assertEqual([c[1:] for c in calls], [['check', '--box', 'boxa'], ['check', '--box', 'boxc']])
        self.assertTrue(all(c[0].endswith('ansible/bin/platform-vpn-egress') for c in calls))
        self.assertEqual({box: [(r['box'], r['state']) for r in value] for box, value in results.items()},
                         {'boxa': [('boxa', 'complete')], 'boxb': [], 'boxc': [('boxc', 'failed')]})
        self.assertEqual(results['boxc'][0]['error'],
                         'RuntimeError: platform-vpn-egress check failed with exit status 1: platform-vpn-egress: no gateway')


class AfterUpdateTests(unittest.TestCase):
    """A requested job checks only the machine that it updated."""
    def setUp(self):
        for name, target, value in (('relay', 'relay_check', {'state': 'complete', 'gateways': [{'box': 'boxa', 'state': 'complete'}]}),
                                    ('path', 'path_check', {'state': 'complete', 'box': 'boxa', 'via_derp': [], 'failed': []})):
            mock = patch.object(checks, target, return_value=value); setattr(self, name, mock.start()); self.addCleanup(mock.stop)
        mock = patch.object(checks.machine_status, 'health_check', return_value={'failed': [], 'warnings': ['Disk /: 91% used']})
        self.health = mock.start(); self.addCleanup(mock.stop)
        mock = patch.object(checks, 'progress'); self.progress = mock.start(); self.addCleanup(mock.stop)

    def test_each_role_gets_the_checks_that_its_update_can_break(self):
        for role, expected in (('air', ['health']), ('air-dev', ['health']), ('vpn-egress', ['relay', 'health']),
                               ('router', ['Tailnet path']), ('ops', ['Tailnet path']), ('dom0', ['health', 'Tailnet path'])):
            with self.subTest(role=role):
                self.progress.reset_mock()
                self.assertEqual(checks.after_update('boxa', role), [])
                self.assertEqual([c.args[0] for c in self.progress.call_args_list],
                                 ['running the %s check after the update of boxa-%s' % (name, role) for name in expected])
        self.health.assert_called_with('boxa-dom0'); self.path.assert_called_with('boxa')

    def test_each_problem_is_named(self):
        self.relay.return_value = {'gateways': [{'box': 'boxa', 'state': 'failed', 'error': 'RuntimeError: no relay'}]}
        self.health.return_value = {'failed': ['Service: stopped'], 'warnings': [], 'health_error': 'no answer'}
        self.assertEqual(checks.after_update('boxa', 'vpn-egress'),
                         ['VPN relay check: RuntimeError: no relay', 'Health check: Service: stopped', 'Health check: no answer'])
        self.path.return_value = {'via_derp': ['boxb-ops -> boxa-router: DERP(fra)'], 'failed': ['boxb-ops -> boxa-ops: timed out']}
        self.assertEqual(checks.after_update('boxa', 'ops'), ['Path check: no reply on boxb-ops -> boxa-ops: timed out',
                         'Path check: via-DERP, expected not-via-DERP, boxb-ops -> boxa-router: DERP(fra)'])

    def test_a_check_that_cannot_run_does_not_stop_the_next_check(self):
        self.relay.side_effect = OSError('no program')
        self.health.return_value = {'failed': ['Service: stopped'], 'warnings': []}
        self.assertEqual(checks.after_update('boxa', 'vpn-egress'),
                         ['the relay check after the update failed: OSError: no program', 'Health check: Service: stopped'])


if __name__ == '__main__':
    unittest.main()
