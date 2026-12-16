"""Controller checkouts: public bundle reconstruction and Instance convergence.

These native shell fixtures run the checked-in task scripts. They must not
inspect the executing host's real guard, Instance, or credential files.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]


class PublicGitTests(unittest.TestCase):
    def test_bundle_reconstruction_allows_normal_fast_forward_pull(self):
        with tempfile.TemporaryDirectory(prefix='controller-public-git-test-') as directory:
            root = Path(directory)
            origin, checkout, bundle = root / 'origin', root / 'checkout', root / 'source.bundle'
            def git(*args):
                return subprocess.run(['git', *map(str, args)], capture_output=True,
                                      text=True, check=True).stdout.strip()
            git('init', '--initial-branch=main', origin)
            git('-C', origin, 'config', 'user.name', 'Fixture')
            git('-C', origin, 'config', 'user.email', 'fixture@example.invalid')
            (origin / 'implementation').write_text('frozen')
            git('-C', origin, 'add', 'implementation')
            git('-C', origin, 'commit', '-m', 'frozen')
            frozen = git('-C', origin, 'rev-parse', 'HEAD')
            git('-C', origin, 'bundle', 'create', bundle, 'HEAD')
            (origin / 'implementation').write_text('next')
            git('-C', origin, 'commit', '-am', 'next')
            tasks = yaml.safe_load((ROOT / 'ansible/roles/ops-controller/tasks/public-revision.yml').read_text())
            installed, transfer = tasks[0], next(task for task in tasks if 'block' in task)
            script = next(task['ansible.builtin.shell'] for task in transfer['block']
                          if 'ansible.builtin.shell' in task)
            script = script.replace('https://github.com/klokast/klokast-box.git', str(origin))
            def read():
                return subprocess.run(['sh', '-s'], input=installed['ansible.builtin.shell'], text=True,
                                      capture_output=True, check=True, env=dict(os.environ, REPO=str(checkout))).stdout.strip()
            # No checkout yet: the transfer runs.
            self.assertEqual(read(), '')
            self.assertEqual(transfer['when'], "ops_public_installed.stdout != 'main ' ~ ops_controller_frozen_commit")
            subprocess.run(['sh', '-s'], input=script, text=True, capture_output=True, check=True,
                           env=dict(os.environ, REPO=str(checkout), BUNDLE=str(bundle), EXPECTED=frozen))
            self.assertEqual(git('-C', checkout, 'rev-parse', 'HEAD'), frozen)
            # A clean checkout on main at the frozen commit skips the transfer.
            self.assertEqual(read(), 'main ' + frozen)
            (checkout / 'implementation').write_text('local')
            self.assertEqual(read(), '')
            git('-C', checkout, 'checkout', '--', 'implementation')
            git('-C', checkout, 'pull', '--ff-only')
            self.assertEqual(git('-C', checkout, 'rev-parse', 'HEAD'),
                             git('-C', origin, 'rev-parse', 'HEAD'))


class InstanceGitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='controller-git-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.origin = self.root / 'origin'
        self.checkout = self.root / 'controller/instance'
        self.checkout.parent.mkdir()
        self.git('init', '--initial-branch=main', str(self.origin))
        self.git('-C', str(self.origin), 'config', 'user.name', 'Fixture')
        self.git('-C', str(self.origin), 'config', 'user.email', 'fixture@example.invalid')
        (self.origin / 'klokast-instance.json').write_text('{}')
        (self.origin / 'controller-only-secret').write_text('must never transfer')
        self.commit('initial')
        tasks = yaml.safe_load((ROOT / 'ansible/roles/ops-controller/tasks/instance.yml').read_text())
        block = next(task['block'] for task in tasks if 'block' in task)
        self.script = next(task['ansible.builtin.shell'] for task in block if 'ansible.builtin.shell' in task)
        # These native shell fixtures must not inspect the executing host's
        # real controller guard, Instance, or credential files.
        self.guard=self.root/'guard';self.guard.write_text('#!/bin/sh\nexit 1\n');self.guard.chmod(0o700)
        self.key=self.root/'instance-key'
        self.script=self.script.replace('/usr/local/sbin/klokast-controller-guard',str(self.guard))
        self.script=self.script.replace('/usr/local/sbin/platform-source',str(self.guard))
        self.script=self.script.replace('/home/smith/.ssh/github-klokast-instance-write',str(self.key))

    def git(self, *args):
        return subprocess.run(['git', *args], capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, message):
        self.git('-C', str(self.origin), 'add', 'klokast-instance.json')
        self.git('-C', str(self.origin), 'commit', '-m', message)

    def converge(self):
        return subprocess.run(['sh', '-s'], input=self.script, text=True, capture_output=True,
                              env=dict(os.environ, INSTANCE_DIR=str(self.checkout),
                                       INSTANCE_ORIGIN=str(self.origin), GIT_SSH_COMMAND='ssh', FROZEN_COMMIT=''))

    def test_clone_fetches_git_content_without_private_tree_or_git_copy(self):
        self.assertEqual(self.converge().returncode, 0)
        self.assertTrue((self.checkout / '.git').is_dir())
        self.assertFalse((self.checkout / 'controller-only-secret').exists())
        (self.origin / 'klokast-instance.json').write_text('{"new":true}')
        self.commit('update')
        self.assertEqual(self.converge().returncode, 0)
        self.assertEqual((self.checkout / 'klokast-instance.json').read_text(), '{"new":true}')
        self.assertEqual(self.git('-C', str(self.checkout), 'config', 'core.sshCommand'), 'ssh')

    def test_owning_controller_selects_its_independent_git_key(self):
        self.guard.write_text('#!/bin/sh\nexit 0\n')
        self.key.write_text('synthetic key fixture');self.key.chmod(0o600)
        self.assertEqual(self.converge().returncode,0)
        self.assertIn('-i '+str(self.key),self.git('-C',str(self.checkout),'config','core.sshCommand'))
        self.assertEqual(self.key.read_text(),'synthetic key fixture')

    def test_local_edits_and_divergent_commits_are_preserved(self):
        self.assertEqual(self.converge().returncode, 0)
        document = self.checkout / 'klokast-instance.json'
        document.write_text('{"local":true}')
        self.assertNotEqual(self.converge().returncode, 0)
        self.assertEqual(document.read_text(), '{"local":true}')
        self.git('-C', str(self.checkout), 'config', 'user.name', 'Fixture')
        self.git('-C', str(self.checkout), 'config', 'user.email', 'fixture@example.invalid')
        self.git('-C', str(self.checkout), 'add', '.')
        self.git('-C', str(self.checkout), 'commit', '-m', 'local')
        (self.origin / 'klokast-instance.json').write_text('{"upstream":true}')
        self.commit('upstream')
        head = self.git('-C', str(self.checkout), 'rev-parse', 'HEAD')
        self.assertNotEqual(self.converge().returncode, 0)
        self.assertEqual(self.git('-C', str(self.checkout), 'rev-parse', 'HEAD'), head)

    def test_frozen_replacement_source_survives_upstream_advance_but_not_local_drift(self):
        self.assertEqual(self.converge().returncode, 0)
        frozen = self.git('-C', str(self.checkout), 'rev-parse', 'HEAD')
        (self.origin / 'klokast-instance.json').write_text('{"upstream":true}')
        self.commit('new public generation')
        tasks = yaml.safe_load((ROOT / 'ansible/roles/ops-controller-verification/tasks/main.yml').read_text())
        task = next(t for t in tasks if t['name'] == 'Read ops controller repository state')
        script = task['ansible.builtin.command']['argv'][4]
        def check(expected):
            return subprocess.run(['sh', '-c', script, 'source-check', str(self.checkout), str(self.origin), expected],
                                  text=True, capture_output=True).returncode
        self.assertNotEqual(check(self.git('-C', str(self.origin), 'rev-parse', 'HEAD')), 0)
        self.assertEqual(check(frozen), 0)
        self.assertNotEqual(check('0' * 40), 0)
        (self.checkout / 'klokast-instance.json').write_text('{"dirty":true}')
        self.assertNotEqual(check(frozen), 0)


if __name__ == '__main__':
    unittest.main()
