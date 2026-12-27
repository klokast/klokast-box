"""Controller tools read only their declared inputs."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ansible/lib"))
import platform_source as source


class InstallationBoundaryTests(unittest.TestCase):
    def test_the_finalizer_requires_the_pipelining_option_of_the_ansible_package(self):
        sys.path.insert(0, str(ROOT / 'ansible/roles/vm-template-builder/files'))
        import vm_control_personalize as guest
        for result, message in ((subprocess.CompletedProcess([], 0, '{"allow_pipelining": {}}', ''), None),
                                (subprocess.CompletedProcess([], 0, '{}', ''), 'no doas pipelining option'),
                                (subprocess.CompletedProcess([], 1, '', 'plugin was not found'), 'exit status 1: plugin was not found')):
            with self.subTest(message=message), patch.object(guest.subprocess, 'run', return_value=result):
                if message:
                    with self.assertRaisesRegex(RuntimeError, message):
                        guest.require_pipelining()
                else:
                    guest.require_pipelining()

    def test_undeclared_controller_source_reader_refuses_before_reading_instance(self):
        import subprocess as processes
        with patch.object(source.os, 'geteuid', return_value=1000), \
                patch.object(source.pwd, 'getpwuid', return_value=SimpleNamespace(pw_name='smith')), \
                patch.object(source.subprocess, 'run', return_value=processes.CompletedProcess(
                    [], 78, stdout=json.dumps({'schema_version': 2, 'configured': False, 'hostname': 'boxc-ops'}),
                    stderr='boxc is not in Instance controllers')) as guard, \
                patch.object(source, 'read_json') as reader:
            with self.assertRaises(source.SourceError):
                source.snapshot()
        reader.assert_not_called()
        self.assertIn('--require-controller', guard.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
