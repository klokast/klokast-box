import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ansible/lib'))
import command_failure


class CommandFailure(unittest.TestCase):
    def test_the_last_stderr_lines_name_the_cause(self):
        result = subprocess.CompletedProcess([], 2, 'out\n', 'one\ntwo\n\nthree\nfour\n')
        self.assertEqual(command_failure.detail(result), 'exit status 2: two | three | four')

    def test_stdout_names_the_cause_when_stderr_is_empty(self):
        result = subprocess.CompletedProcess([], 1, b'fatal: [k001-dom0]: FAILED!\n', b'')
        self.assertEqual(command_failure.detail(result), 'exit status 1: fatal: [k001-dom0]: FAILED!')
        self.assertEqual(command_failure.detail(subprocess.CompletedProcess([], 3, '', '')), 'exit status 3')

    def test_a_failed_check_a_timeout_and_another_error_are_named(self):
        error = subprocess.CalledProcessError(128, ['git'], output='', stderr='fatal: not a git repository\n')
        self.assertEqual(command_failure.detail(error), 'exit status 128: fatal: not a git repository')
        self.assertEqual(command_failure.detail(subprocess.TimeoutExpired(['curl'], 60)), 'timed out after 60 s')
        self.assertEqual(command_failure.detail(OSError(2, 'No such file')), '[Errno 2] No such file')

    def test_secret_values_are_replaced_and_the_rest_stays(self):
        result = subprocess.CompletedProcess([], 22, '', 'curl: (22) 403 for https://x.example/token?k=abc\n')
        self.assertEqual(command_failure.detail(result, ['https://x.example/token?k=abc', '/token?k=abc', '']),
                         'exit status 22: curl: (22) 403 for [redacted]')

    def test_control_characters_cannot_reach_the_terminal(self):
        result = subprocess.CompletedProcess([], 1, '', 'bad \x1b[2Jname\n')
        self.assertEqual(command_failure.detail(result), 'exit status 1: bad ?[2Jname')


if __name__ == '__main__':
    unittest.main()
