"""A failed SSH dial is an error with its native text; no request is repeated."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'lib'))
import vm_service_probe as probe
import infrastructure_images as images


class ProbeTransport(unittest.TestCase):
    def result(self, value=None, error=''):
        return subprocess.CompletedProcess([], 255 if error else 0,
            json.dumps(value) if value is not None else '', error)

    def root(self):
        return self.result({'identity': {'hostname': 'boxa-bak', 'tailscale_hostname': 'boxa-bak'},
            'retained_uuid': None, 'online': True})

    @patch.object(probe.subprocess, 'run')
    def test_probe_collects_root_state_then_workloads(self, run):
        run.side_effect = [self.root(), self.result({'running': []})]
        value = probe.probe('boxa', 'bak', repair=True)
        self.assertEqual(value['workloads'], {'running': []})
        self.assertEqual(run.call_count, 2)

    @patch.object(probe.subprocess, 'run')
    def test_failed_dial_or_guest_check_is_an_error_with_its_native_text(self, run):
        for error in ('dial failure: i/o timeout', 'shared guest subordinate numeric ownership differs'):
            with self.subTest(error=error):
                run.reset_mock(); run.return_value = self.result(error=error)
                with self.assertRaisesRegex(RuntimeError, 'service probe failed for boxa-bak: ' + error):
                    probe.probe('boxa', 'bak', repair=True)
                self.assertEqual(run.call_count, 1)


class ReceiptTransport(unittest.TestCase):
    def setUp(self):
        self.failed = subprocess.CompletedProcess([], 255, '', 'dial failure: i/o timeout')
        for target, name, options in ((images.subprocess, 'run', {}),
                (images.socket, 'gethostname', {'return_value': 'boxb-ops'})):
            context = patch.object(target, name, **options)
            setattr(self, name, context.start()); self.addCleanup(context.stop)

    def receipt(self):
        return images.local_action('boxa', 'shared-alpine-v1', 'a'*40, 'image-receipt', 'b'*24)

    def test_receipt_reads_the_single_json_answer(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, '{"files":{}}', '')
        self.assertEqual(self.receipt(), {'files': {}})

    def test_no_image_action_is_repeated_after_a_dial_failure(self):
        self.run.return_value = self.failed
        with self.assertRaisesRegex(RuntimeError, 'local image image-receipt failed: dial failure: i/o timeout'):
            self.receipt()
        self.assertEqual(self.run.call_count, 1); self.run.reset_mock()
        for action in ('prepare', 'cleanup-before', 'cleanup'):
            with self.subTest(action=action), self.assertRaises(RuntimeError):
                images.local_action('boxa', 'shared-alpine-v1', 'a'*40, action,
                                    None if action == 'prepare' else 'b'*24)
            self.assertEqual(self.run.call_count, 1); self.run.reset_mock()

    def test_failure_detail_starts_at_a_whole_line(self):
        stage = 'platform-update: freeze template inputs for v3.24; operation ' + 'c'*24
        # The last 1200 characters start inside the stage line.
        self.run.return_value = subprocess.CompletedProcess([], 1, '', 'x'*500 + '\n' + stage + '\n' + 'y'*1150)
        with self.assertRaises(RuntimeError) as failure:
            self.receipt()
        self.assertEqual(str(failure.exception), 'local image image-receipt failed: ' + 'y'*1150)

    def test_receipt_validation_failure_stops_without_retry(self):
        self.run.return_value = subprocess.CompletedProcess([], 2, '', 'image receipt differs from qualification')
        with self.assertRaises(RuntimeError):self.receipt()
        self.assertEqual(self.run.call_count, 1)
