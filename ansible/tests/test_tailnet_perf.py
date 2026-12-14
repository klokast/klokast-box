"""platform-tailnet-perf: doc/architecture.md#path-performance."""
from importlib.machinery import SourceFileLoader
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def load():
    loader = SourceFileLoader('tailnet_perf', str(ROOT / 'ansible/bin/platform-tailnet-perf'))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


DERP = 'pong from boxb-dom0 (100.64.0.2) via DERP(nue) in 170ms'
V6 = 'pong from boxb-dom0 (100.64.0.2) via [2001:db8::2]:41641 in 215.4ms'
V4 = 'pong from boxb-dom0 (100.64.0.2) via 192.0.2.7:41641 in 250ms'
LOST = 'ping "100.64.0.2" timed out'


class Limits:
    max_warm_up, max_loss, max_via_derp, max_path_changes, max_jitter, min_throughput = 30, 1.0, 0.0, 2, 50.0, 5.0


class PerfTests(unittest.TestCase):
    def setUp(self):
        self.perf = load()

    def test_series_keeps_replies_and_losses_in_order(self):
        events = self.perf.series('\n'.join([DERP, LOST, V6, 'pong from x (100.1.2.3) via 10.0.0.1:41641 in 850µs']))
        self.assertEqual(events, [{'via': 'DERP(nue)', 'ms': 170.0}, None, {'via': '[2001:db8::2]:41641', 'ms': 215.4},
                                  {'via': '10.0.0.1:41641', 'ms': 0.85}])
        self.assertEqual(self.perf.series('direct connection not established\nno reply'), [])

    def test_warm_up_ends_at_the_first_not_via_derp_reply(self):
        result = self.perf.summary(self.perf.series('\n'.join([DERP, DERP, LOST] + [V6] * 7)))
        self.assertEqual((result['pings'], result['replies'], result['warm_up_pings']), (10, 9, 3))
        self.assertEqual((result['steady_pings'], result['steady_loss_percent'], result['path_changes']), (7, 0.0, 0))
        self.assertEqual(result['latency_ms'], {'min': 215.4, 'p50': 215.4, 'p95': 215.4, 'max': 215.4})
        self.assertEqual(self.perf.failures({'path': result}, Limits), [])

    def test_steady_losses_derp_and_changes_fail(self):
        result = self.perf.summary(self.perf.series('\n'.join([V6, LOST, DERP, V4, V6, V4] + [V6] * 4)))
        self.assertEqual((result['steady_loss_percent'], result['steady_via_derp_percent'], result['path_changes']),
                         (10.0, 11.11, 5))
        problems = self.perf.failures({'path': result}, Limits)
        self.assertEqual([problem.split()[0] for problem in problems], ['loss', '11.11', '5'])

    def test_only_derp_replies_fail_without_steady_figures(self):
        result = self.perf.summary(self.perf.series('\n'.join([DERP] * 5)))
        self.assertFalse(result['not_via_derp'])
        self.assertEqual(self.perf.failures({'path': result}, Limits), ['no reply came not-via-DERP in 5 pings'])
        self.assertEqual(self.perf.summary([None, None])['loss_percent'], 100.0)

    def test_jitter_and_throughput_limits(self):
        lines = [V6.replace('215.4ms', str(200 + i) + 'ms') for i in range(20)] + [V6.replace('215.4ms', '400ms')] * 2
        result = {'path': self.perf.summary(self.perf.series('\n'.join(lines))),
                  'throughput': {'upload_mbit_s': 3.0, 'download_mbit_s': 9.0}}
        problems = self.perf.failures(result, Limits)
        self.assertTrue(problems[0].startswith('jitter (p95 - p50) 189.5 ms'))
        self.assertEqual(problems[1], 'upload 3.0 Mbit/s; limit 5.0 Mbit/s')

    def test_throughput_subtracts_the_empty_session(self):
        # Empty sessions, then three uploads and three downloads; one slow transfer each way.
        times = iter([1.0, 1.2, 3.0, 60.0, 3.0, 2.0, 2.0, 41.0])
        with patch.object(self.perf, 'session', side_effect=lambda target, remote, size: next(times)):
            result = self.perf.throughput('neo@boxb-dom0', 16 * self.perf.MIB)
        self.assertEqual(result['empty_session_s'], 1.0)
        self.assertEqual(result['upload_samples_mbit_s'], [67.11, 2.27, 67.11])
        self.assertEqual((result['upload_mbit_s'], result['download_mbit_s']), (67.11, 134.22))

    def test_arguments_and_users(self):
        with patch.object(self.perf.socket, 'gethostname', return_value='boxa-ops'):
            self.assertEqual(self.perf.main(['--to', 'boxb-vpn-egress']), 2)
            self.assertEqual(self.perf.main(['--to', 'boxb-dom0', '--pings', '5']), 2)
        with patch.object(self.perf.socket, 'gethostname', return_value='boxa-air'):
            self.assertEqual(self.perf.main(['--to', 'boxb-dom0']), 2)
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, '\n'.join([V6] * 10), '')
        with patch.object(self.perf.socket, 'gethostname', return_value='boxa-ops'), \
                patch.object(self.perf.subprocess, 'run', side_effect=run), \
                patch.object(self.perf, 'throughput', return_value={'upload_mbit_s': 20.0, 'download_mbit_s': 30.0,
                                                         'upload_samples_mbit_s': [20.0], 'download_samples_mbit_s': [30.0]}) as speed:
            self.assertEqual(self.perf.main(['--to', 'boxb-ops', '--pings', '10']), 0)
        self.assertEqual(calls[0][:4], ['tailscale', 'ping', '--until-direct=false', '--c'])
        speed.assert_called_once_with('smith@boxb-ops', 16 * self.perf.MIB, 3)

    def test_pings_without_a_reply_line_count_as_lost(self):
        with patch.object(self.perf.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0, V6 + '\n' + V6 + '\n', '')):
            self.assertEqual(self.perf.ping('boxb-dom0', 4), [{'via': '[2001:db8::2]:41641', 'ms': 215.4}] * 2 + [None] * 2)
        with patch.object(self.perf.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0, 'no matching peer\n', '')):
            with self.assertRaises(self.perf.PerfError):
                self.perf.ping('boxb-dom0', 4)


if __name__ == '__main__':
    unittest.main()
