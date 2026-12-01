"""Nightly command parsing must not run the MacBook installer."""
import importlib.util
import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'klokast-dev/lib'))
import platform_client as client

class NightlyClientTests(unittest.TestCase):
    def test_save_and_read(self):
        for argv,tail in [(['setup','--update-time','04:30'],['update-time','04:30']),(['status','--update-time'],['update-time'])]:
            # The platform owner publishes the nightly time, whatever box the operator names.
            with patch.object(client,'authority',return_value={'platform_owner':'boxb'}), patch.object(client,'remote',return_value={'time':'04:30'}) as remote, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(client.main(['--instance','/fixture',*argv]),0)
                self.assertEqual(remote.call_args.args[1],'boxb-ops')
                self.assertEqual(remote.call_args.args[2][1:],tail)
    def test_invalid_time_and_conflicting_target_do_not_connect(self):
        for argv in [['setup','--update-time','24:00'],['setup','--update-time','4:30'],['status','boxa-ops','--update-time']]:
            with patch.object(client,'authority') as authority,patch.object(client,'remote') as remote,contextlib.redirect_stderr(io.StringIO()):
                self.assertNotEqual(client.main(argv),0)
                authority.assert_not_called();remote.assert_not_called()


class NightlyIssueTests(unittest.TestCase):
    def test_a_skipped_run_and_the_run_warnings_are_warnings(self):
        run = {'state': 'skipped', 'reason': 'k002-ops runs its nightly guardian run on k001',
               'warnings': ['the guardian check failed (timeout); the owner run continued']}
        issues, warnings = client.nightly_issues('k001', 'owner', 'k001', run)
        self.assertEqual(issues, [])
        self.assertEqual(warnings, [
            'The nightly owner run of k001 on k001-ops was skipped: k002-ops runs its nightly guardian run on k001',
            'The nightly owner run of k001 on k001-ops: the guardian check failed (timeout); the owner run continued'])
