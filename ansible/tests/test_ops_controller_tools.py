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
    def test_collection_tools_read_only_the_private_collection_path(self):
        # Alpine's ansible package can bundle the same community.general
        # version in site-packages; galaxy then skips the private install.
        sys.path.insert(0, str(ROOT / 'ansible/roles/vm-template-builder/files'))
        import vm_control_personalize as guest
        private = Path('/usr/local/share/klokast/ansible/1.2.3')
        with patch.object(guest.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='ok', stderr='')) as run:
            self.assertEqual(guest.ansible_tool(['ansible-galaxy', 'collection', 'list'], private), 'ok')
        environment = run.call_args.kwargs['env']
        self.assertEqual((environment['ANSIBLE_COLLECTIONS_PATH'], environment['ANSIBLE_COLLECTIONS_SCAN_SYS_PATH']),
                         (str(private), 'false'))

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
