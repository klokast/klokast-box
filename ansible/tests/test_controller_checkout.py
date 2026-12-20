import contextlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import controller_checkout as checkout


def run(*argv, cwd):
    subprocess.run(argv, cwd=cwd, check=True, capture_output=True)


class ControllerCheckout(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.upstream, self.repo = root / 'upstream', root / 'repo'
        self.upstream.mkdir()
        run('git', 'init', '-q', '-b', 'main', cwd=self.upstream)
        run('git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'one', cwd=self.upstream)
        run('git', 'clone', '-q', str(self.upstream), str(self.repo), cwd=root)
        run('git', 'remote', 'set-url', 'origin', checkout.ORIGIN, cwd=self.repo)
        run('git', 'config', 'url.' + str(self.upstream) + '.insteadOf', checkout.ORIGIN, cwd=self.repo)
        run('git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'two', cwd=self.upstream)
        self.identity = patch.multiple(checkout, socket=unittest.mock.DEFAULT, pwd=unittest.mock.DEFAULT)
        mocks = self.identity.start()
        mocks['socket'].gethostname.return_value = 'boxa-ops.example'
        mocks['pwd'].getpwuid.return_value.pw_name = 'smith'
        self.guard = patch.object(checkout.platform_source, 'require_controller', return_value={'configured': True})
        self.guard.start()
        self.lock = patch.object(checkout.runtime, 'vm_update_installation_lock', side_effect=lambda: contextlib.nullcontext())
        self.lock.start()

    def tearDown(self):
        self.lock.stop()
        self.guard.stop()
        self.identity.stop()
        self.temp.cleanup()

    def head(self, path):
        return subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip()

    def test_the_checkout_fetches_once_and_fast_forwards(self):
        value = checkout.update(self.repo)
        self.assertEqual((value['commit'], value['controller']), (self.head(self.upstream), 'boxa-ops'))

    def test_a_current_checkout_needs_no_lock(self):
        # A running operation keeps its checkout; a current checkout does not change, so the update succeeds.
        checkout.update(self.repo)
        with patch.object(checkout.runtime, 'vm_update_installation_lock', side_effect=SystemExit(1)):
            value = checkout.update(self.repo)
        self.assertEqual(value['commit'], value['previous'])

    def test_local_changes_or_divergence_leave_the_checkout_unchanged(self):
        (self.repo / 'local').write_text('edit')
        before = self.head(self.repo)
        with patch.object(checkout, 'git', wraps=checkout.git) as git, self.assertRaisesRegex(RuntimeError, 'local changes'):
            checkout.update(self.repo)
        self.assertFalse(any('fetch' in call.args for call in git.call_args_list))
        (self.repo / 'local').unlink()
        run('git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'mine', cwd=self.repo)
        before = self.head(self.repo)
        with self.assertRaisesRegex(RuntimeError, 'cannot fast-forward'):
            checkout.update(self.repo)
        self.assertEqual(self.head(self.repo), before)

    def test_only_smith_on_a_controller_with_the_public_origin(self):
        with patch.object(checkout.pwd, 'getpwuid') as user:
            user.return_value.pw_name = 'agent'
            with self.assertRaisesRegex(RuntimeError, 'as smith'): checkout.update(self.repo)
        run('git', 'remote', 'set-url', 'origin', 'https://example.invalid/x.git', cwd=self.repo)
        with self.assertRaisesRegex(RuntimeError, 'origin is not'): checkout.update(self.repo)

    def test_a_controller_that_is_not_configured_keeps_its_checkout(self):
        before = self.head(self.repo)
        with patch.object(checkout.platform_source, 'require_controller',
                          side_effect=FileNotFoundError(2, 'No such file', '/usr/local/sbin/klokast-controller-guard')), \
                patch.object(checkout, 'git', wraps=checkout.git) as git, \
                self.assertRaisesRegex(RuntimeError, 'boxa-ops is not a configured controller.*resume it on the guardian'):
            checkout.update(self.repo)
        self.assertFalse(any('fetch' in call.args for call in git.call_args_list))
        self.assertEqual(self.head(self.repo), before)

    def test_a_running_operation_keeps_the_checkout(self):
        before = self.head(self.repo)
        @contextlib.contextmanager
        def held():
            raise SystemExit(1)
            yield
        with patch.object(checkout.runtime, 'vm_update_installation_lock', side_effect=held), \
                self.assertRaisesRegex(RuntimeError, 'operation runs on boxa-ops and uses this checkout'):
            checkout.update(self.repo)
        self.assertEqual(self.head(self.repo), before)


if __name__ == '__main__':
    unittest.main()
