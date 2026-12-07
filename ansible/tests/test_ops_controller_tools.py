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


class ToolsWrapperTests(unittest.TestCase):
    def invoke(self, *options, local=False):
        with tempfile.TemporaryDirectory(prefix='controller-tools-test-') as directory:
            work = Path(directory)
            commands = work / 'bin'
            commands.mkdir()
            for name in ('ansible-playbook', 'ansible-inventory'):
                command = commands / name
                command.write_text('#!/bin/sh\nexit 0\n')
                command.chmod(0o755)
            if local:
                command = commands / 'hostname'
                command.write_text('#!/bin/sh\nprintf "%s\\n" boxa-ops\n')
                command.chmod(0o755)
                command = commands / 'ansible-inventory'
                command.write_text('#!/usr/bin/env python3\nimport sys,yaml,json\n'
                    'paths=[sys.argv[i+1] for i,a in enumerate(sys.argv[:-1]) if a=="-i"]\n'
                    'v=yaml.safe_load(open(paths[-1]))\n'
                    'print(json.dumps(v["all"].get("hosts",{})),file=sys.stderr)\n')
            env = dict(os.environ, PATH=str(commands) + ':' + os.environ['PATH'],
                       HOME=str(work), KLOKAST_MAGICDNS_SUFFIX='example.ts.net')
            return subprocess.run(
                ['bash', str(ROOT / 'ansible/bin/converge-ops-controller'),
                 '--box', 'boxa', '--connection-user', 'smith', '--dry-run-plan', *options],
                env=env, text=True, capture_output=True)

    def test_tools_only_selects_narrow_playbook_and_one_host(self):
        result = self.invoke('--tools-only')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('67-ops-controller-tools.yml', result.stdout)
        self.assertNotIn('67-ops-controller-converge.yml', result.stdout)
        self.assertIn('--limit boxa-ops', result.stdout)
        self.assertIn('ControlMaster=auto', result.stdout)
        self.assertIn('ControlPersist=60s', result.stdout)

    def test_default_keeps_full_controller_convergence(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('67-ops-controller-converge.yml', result.stdout)
        self.assertNotIn('67-ops-controller-tools.yml', result.stdout)
        self.assertIn('ControlMaster=auto', result.stdout)

    def test_local_transport_is_scoped_to_controller_inventory(self):
        result = self.invoke(local=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        hosts = json.loads(result.stderr)
        self.assertEqual(list(hosts), ['boxa-ops'])
        self.assertEqual(hosts['boxa-ops']['ansible_connection'], 'local')
        self.assertNotIn('ansible_connection', result.stdout)

    def test_tools_only_rejects_package_pruning(self):
        result = self.invoke('--tools-only', '--prune-package-drift')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('does not allow package pruning', result.stderr)
        self.assertNotIn('Command:', result.stdout)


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

    def test_tools_playbook_uses_only_shared_local_installers(self):
        play = yaml.safe_load((ROOT / 'ansible/playbooks/67-ops-controller-tools.yml').read_text())[0]
        imports = [task['ansible.builtin.import_tasks'] for task in play['tasks']
                   if 'ansible.builtin.import_tasks' in task]
        self.assertEqual(imports, ['../roles/ops-controller/tasks/package-policy.yml',
                                  '../roles/ops-controller/tasks/packages.yml',
                                  '../roles/ops-controller/tasks/ansible-toolchain.yml',
                                  '../roles/ops-controller/tasks/development-tools.yml'])
        tasks = yaml.safe_load((TASKS / 'development-tools.yml').read_text())
        self.assertFalse(any('ansible.builtin.blockinfile' in task for task in tasks))
        activation = yaml.safe_load((TASKS / 'development-activation.yml').read_text())
        self.assertEqual(activation[0]['ansible.builtin.import_tasks'],
                         '../../platform-update-discovery/tasks/main.yml')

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
