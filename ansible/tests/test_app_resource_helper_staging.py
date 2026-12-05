"""Each app-resource apply or verification runs its own staged helper copy.

A replaced guest root has no installed helper, so no build or replacement path
must provide one, and verification must not require one.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import platform_resource_runtime as runtime

INSTALLED = '/usr/local/libexec/klokast-app-resources-reconcile'


def block(path, name):
    tasks = yaml.safe_load((ROOT / path).read_text())
    return next(task for task in tasks if task.get('name') == name)


class RoleStaging(unittest.TestCase):
    CASES = (
        ('ansible/roles/app-resources/tasks/main.yml',
         'Reconcile app-resource rules with a temporary desired ledger', 'app_resources_work',
         'reconcile-app-resources.py'),
        ('ansible/roles/app-resources-verification/tasks/main.yml',
         'Verify app-resource rules with a temporary desired ledger', 'app_resources_verify_work',
         '{{ role_path }}/../app-resources/files/reconcile-app-resources.py'),
    )

    def test_roles_neither_install_nor_require_an_installed_helper(self):
        for path, _, _, _ in self.CASES:
            with self.subTest(path=path):
                self.assertNotIn(INSTALLED, (ROOT / path).read_text())
                self.assertNotIn('/usr/local/libexec', (ROOT / path).read_text())

    def test_each_run_stages_the_helper_in_its_own_directory_and_removes_it(self):
        for path, name, work, source in self.CASES:
            with self.subTest(path=path):
                tasks = block(path, name)
                allocate = tasks['block'][0]['ansible.builtin.tempfile']
                self.assertEqual((allocate['state'], allocate['path']), ('directory', '/run'))
                self.assertEqual(tasks['block'][0]['register'], work)
                helper = next(t['ansible.builtin.copy'] for t in tasks['block']
                              if t.get('ansible.builtin.copy', {}).get('dest', '').endswith('/reconcile.py'))
                self.assertEqual((helper['src'], helper['owner'], helper['mode']), (source, 'root', '0600'))
                run = next(t['ansible.builtin.command']['argv'] for t in tasks['block']
                           if 'argv' in t.get('ansible.builtin.command', {}))
                self.assertIn(work + ".path ~ '/reconcile.py'", run)
                self.assertIn(work + ".path ~ '/desired.json'", run)
                remove, rmdir = tasks['always']
                self.assertEqual(remove['loop'], ['desired.json', 'reconcile.py'])
                self.assertEqual(rmdir['ansible.builtin.command']['argv'], ['rmdir', '{{ ' + work + '.path }}'])


class PodmanStaging(unittest.TestCase):
    """Run the guest script with a fake doas that executes without privilege."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cache = self.base / 'cache'
        self.parent = self.cache / 'klokast-platform-resources'
        self.parent.mkdir(parents=True)
        self.run_dir = self.base / 'run'
        self.run_dir.mkdir()
        (self.base / 'etc').mkdir()
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        self.log = self.base / 'doas.log'
        doas = bin_dir / 'doas'
        doas.write_text(
            '#!' + sys.executable + '\n'
            'import os, sys\n'
            'args = sys.argv[1:]\n'
            "if args[:1] == ['-n']: args = args[1:]\n"
            "open(os.environ['FAKE_DOAS_LOG'], 'a').write(' '.join(args) + '\\n')\n"
            "if args[0] == '/usr/sbin/nft': sys.exit(0)\n"
            "if args[0] == '/usr/bin/python3': args = [sys.executable] + args[1:]\n"
            "if args[0] == 'install':\n"
            "    rest, clean = iter(args[1:]), ['install']\n"
            '    for a in rest:\n'
            "        if a in ('-o', '-g'): next(rest); continue\n"
            '        clean.append(a)\n'
            '    args = clean\n'
            'os.execvp(args[0], args)\n')
        doas.chmod(0o755)
        self.env = dict(os.environ, PATH=str(bin_dir) + ':' + os.environ['PATH'], FAKE_DOAS_LOG=str(self.log))
        script = runtime.podman_resource_remote_script()
        for old, new in (('/home/neo/.cache/klokast-platform-resources', str(self.parent)),
                         ('/home/neo/.cache', str(self.cache)),
                         ('/run/klokast-platform-resources-', str(self.run_dir) + '/klokast-platform-resources-'),
                         ('/etc/klokast/platform-resources', str(self.base / 'etc/platform-resources')),
                         ('if [ ! -x /usr/sbin/nft ] || [ ! -f /etc/nftables.nft ]; then', 'if false; then')):
            self.assertIn(old, script)
            script = script.replace(old, new)
        self.script = script

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, mode, verify_rc):
        stage = self.parent / (mode + '-run')
        stage.mkdir()
        files = [stage / n for n in ('desired.json', 'klokast-app-resources-reconcile', 'last-applied.json')]
        files[0].write_text('{}\n')
        files[2].write_text('{}\n')
        files[1].write_text(
            'import json, sys\n'
            "open(" + repr(str(self.base / 'helper-path')) + ", 'w').write(sys.argv[0])\n"
            "if sys.argv[1] == 'apply': print(json.dumps({'changed': False})); sys.exit(0)\n"
            "if " + str(verify_rc) + ": print('rule router-forward-x differs', file=sys.stderr)\n"
            'sys.exit(' + str(verify_rc) + ')\n')
        result = subprocess.run(['sh', '-s', '--', str(stage), *map(str, files), mode, 'boxa', 'dmz'],
                                input=self.script, text=True, capture_output=True, env=self.env, check=False)
        return result, stage, files

    def assert_clean(self, stage, files):
        self.assertFalse(any(path.exists() for path in files))
        self.assertFalse(stage.exists())
        self.assertEqual(list(self.run_dir.iterdir()), [])

    def test_apply_runs_a_root_owned_copy_and_removes_it(self):
        result, stage, files = self.run_script('apply', 0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_clean(stage, files)
        ran = (self.base / 'helper-path').read_text()
        self.assertTrue(ran.startswith(str(self.run_dir) + '/klokast-platform-resources-'), ran)
        self.assertTrue(ran.endswith('/reconcile.py'))
        log = self.log.read_text()
        self.assertIn('install -o root -g root -m 0600 ' + str(files[1]) + ' ' + ran, log)
        self.assertNotIn('libexec', log)

    def test_failed_verification_keeps_the_error_and_removes_the_copy(self):
        result, stage, files = self.run_script('verify', 3)
        self.assertEqual(result.returncode, 3)
        self.assertIn('rule router-forward-x differs', result.stderr)
        self.assert_clean(stage, files)


if __name__ == '__main__':
    unittest.main()
