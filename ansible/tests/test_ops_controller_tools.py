"""Controller tool setup must not turn standby installation into activation."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ansible/lib"))
import platform_source as source
TASKS = ROOT / 'ansible/roles/ops-controller/tasks'


class InstallationBoundaryTests(unittest.TestCase):
    def test_batch_module_install_is_atomic_idempotent_and_does_not_follow_links(self):
        task = yaml.safe_load((TASKS / 'development-modules.yml').read_text())[0]
        namespace = {'__name__': 'fixture'}
        exec(task['ansible.builtin.command']['argv'][3], namespace)
        install = namespace['install']
        with tempfile.TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ('source', 'target'))
            for root in (source, target):
                (root / 'app_support').mkdir(parents=True)
            (source / 'core.py').write_text('approved source')
            (source / 'app_support/shared.py').write_text('approved support')
            outside = Path(directory) / 'outside'; outside.write_text('keep outside')
            (target / 'core.py').symlink_to(outside)
            owner = (os.getuid(), os.getgid())
            self.assertEqual(install(source, target, owner), ['core.py', 'app_support/shared.py'])
            self.assertEqual(outside.read_text(), 'keep outside')
            self.assertFalse((target / 'core.py').is_symlink())
            self.assertEqual((target / 'core.py').stat().st_mode & 0o777, 0o644)
            self.assertEqual(install(source, target, owner), [])
            (source / 'core.py').write_text('new source')
            (source / 'unsafe.py').symlink_to(outside)
            with self.assertRaisesRegex(RuntimeError, 'regular file'):
                install(source, target, owner)
            self.assertEqual((target / 'core.py').read_text(), 'approved source')
            (source / 'unsafe.py').unlink()
            with patch('os.replace', side_effect=OSError('interrupted')):
                with self.assertRaisesRegex(OSError, 'interrupted'):
                    install(source, target, owner)
            self.assertEqual((target / 'core.py').read_text(), 'approved source')
            self.assertEqual(list(target.glob('.module-*')), [])

    def test_collection_tools_read_only_the_private_collection_path(self):
        # Alpine's ansible package can bundle the same community.general
        # version in site-packages; galaxy then skips the private install.
        tasks = {task['name']: task for task in
                 yaml.safe_load((TASKS / 'ansible-toolchain.yml').read_text())}
        private = '/usr/local/share/klokast/ansible/{{ ops_collection_version }}'
        for name in ('Install only the resolved archive without resolving dependencies',
                     'Verify installed collection files offline against the resolved manifest',
                     'Require the installed doas pipelining option before activation'):
            self.assertEqual(tasks[name]['environment'],
                             {'ANSIBLE_COLLECTIONS_PATH': private,
                              'ANSIBLE_COLLECTIONS_SCAN_SYS_PATH': 'false'}, name)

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
