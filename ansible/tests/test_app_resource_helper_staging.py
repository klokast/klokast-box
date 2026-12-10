"""Each app-resource apply or verification runs its own staged helper copy.

A replaced guest root has no installed helper, so no build or replacement path
must provide one, and verification must not require one.
"""
from pathlib import Path
import sys
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))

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


if __name__ == '__main__':
    unittest.main()
