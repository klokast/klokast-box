"""The guardian holds the run lock and the operation lock of the guarded controller."""
import contextlib
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import guardian_locks


def free(path):
    descriptor = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def held(path):
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        yield
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def guardian_work(caller, *argv):
    """Run a process whose arguments name guardian work on CALLER, as ps shows it."""
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', *argv, '--box', caller])
    try:
        yield
    finally:
        process.kill(); process.wait()


def script(seconds, caller, *paths):
    return subprocess.run(['sh', '-s', '--', str(seconds), caller, *paths], input=guardian_locks.SCRIPT,
                          text=True, capture_output=True, timeout=60)


POPEN = subprocess.Popen


def local_ssh(argv, **kwargs):
    """Run the remote command of tailscale ssh on this machine."""
    assert argv[:3] == ['tailscale', 'ssh', 'smith@boxa-ops'], argv
    return POPEN(argv[3:], **kwargs)


class LockScript(unittest.TestCase):
    def test_the_script_holds_both_locks_until_the_connection_ends(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [str(Path(directory) / name) for name in ('run.lock', 'operation.lock')]
            process = subprocess.Popen(['sh', '-s', '--', '5', 'k9q1', *paths], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            process.stdin.write(guardian_locks.SCRIPT); process.stdin.flush()
            self.assertEqual(process.stdout.readline().strip(), 'locked')
            self.assertEqual([free(path) for path in paths], [False, False])
            process.stdin.close(); process.wait(timeout=10)
            self.assertEqual([free(path) for path in paths], [True, True])
            process.stdout.close(); process.stderr.close()

    def test_a_busy_controller_stops_the_wait_with_its_cause(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'run.lock')
            with held(path):
                result = script(0, 'k9q1', path)
        self.assertEqual(result.returncode, 75)
        self.assertIn('another operation still holds ' + path, result.stderr)

    def test_the_end_of_the_connection_stops_the_wait(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'run.lock')
            started = time.monotonic()
            with held(path):
                # subprocess.run closes stdin after the script, as a closed session does.
                result = script(3600, 'k9q1', path)
        self.assertEqual(result.returncode, 75)
        self.assertLess(time.monotonic() - started, 30)
        self.assertNotIn('still holds', result.stderr)

    def test_guardian_work_on_the_box_of_the_caller_refuses_at_once(self):
        for argv, work in ((('vm-image-update', 'worker', '--role', 'dom0'), 'a kk update k9q1-dom0 job'),
                           (('vm-image-update', 'worker', '--role', 'ops'), 'a kk update k9q1-ops job'),
                           (('/usr/local/sbin/ops-controller-nightly', '--guardian'), 'its nightly guardian run')):
            with self.subTest(work=work), tempfile.TemporaryDirectory() as directory, guardian_work('k9q1', *argv):
                path = str(Path(directory) / 'run.lock')
                result = script(3600, 'k9q1', path)
                self.assertEqual(result.returncode, 75)
                self.assertIn('this controller updates k9q1 now (' + work + ')', result.stderr)
                self.assertTrue(free(path))

    def test_owner_work_and_other_boxes_do_not_refuse(self):
        for argv in (('vm-image-update', 'worker', '--role', 'dmz'),
                     ('ops-controller-nightly', '--services')):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as directory, guardian_work('k9q1', *argv), \
                    guardian_work('k9q2', 'vm-image-update', 'worker', '--role', 'dom0'):
                process = subprocess.Popen(['sh', '-s', '--', '5', 'k9q1', str(Path(directory) / 'run.lock')],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                process.stdin.write(guardian_locks.SCRIPT); process.stdin.flush()
                self.assertEqual(process.stdout.readline().strip(), 'locked')
                process.stdin.close(); process.wait(timeout=10); process.stdout.close(); process.stderr.close()


class Hold(unittest.TestCase):
    def locks(self, directory):
        paths = tuple(str(Path(directory) / name) for name in ('run.lock', 'operation.lock'))
        return paths, patch.object(guardian_locks, 'LOCKS', paths)

    def test_hold_yields_with_both_locks_and_opens_them_at_the_end(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(None):
            paths, locks = self.locks(directory)
            with locks, patch.object(guardian_locks.subprocess, 'Popen', side_effect=local_ssh):
                with guardian_locks.hold('boxa', 'boxb'):
                    self.assertEqual([free(path) for path in paths], [False, False])
            self.assertEqual([free(path) for path in paths], [True, True])

    def test_the_check_stops_the_wait_and_ends_the_session(self):
        class Stop(Exception):
            pass
        calls = []
        def check():
            calls.append(1)
            if len(calls) == 2: raise Stop()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(None):
            paths, locks = self.locks(directory)
            started = time.monotonic()
            with locks, held(paths[0]), patch.object(guardian_locks.subprocess, 'Popen', side_effect=local_ssh):
                with self.assertRaises(Stop):
                    with guardian_locks.hold('boxa', 'boxb', check=check):
                        self.fail('the locks are held by another operation')
            self.assertLess(time.monotonic() - started, 40)
            # The script stopped while it waited for the first lock; it never took the second one.
            self.assertFalse(Path(paths[1]).exists())

    def test_a_refusal_names_its_cause(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(None), \
                guardian_work('boxb', 'vm-image-update', 'worker', '--role', 'dom0'):
            paths, locks = self.locks(directory)
            with locks, patch.object(guardian_locks.subprocess, 'Popen', side_effect=local_ssh):
                with self.assertRaisesRegex(RuntimeError, r'boxa-ops did not give its nightly and operation locks: '
                                            r'this controller updates boxb now \(a kk update boxb-dom0 job\)'):
                    with guardian_locks.hold('boxa', 'boxb'):
                        self.fail('the guarded controller updates the box of its guardian')


if __name__ == '__main__':
    unittest.main()
