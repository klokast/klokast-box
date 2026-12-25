#!/usr/bin/env python3
"""kk app NAME OPERATION: the secret goes only to the stdin of the platform owner."""
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'klokast-dev/lib'))
import app_operation

OPERATIONS = [{'id': 'republish', 'input': 'none', 'rationale': 'Publish again.', 'boxes': ['k002']},
              {'id': 'tunnel-token', 'input': 'secret', 'max_bytes': 12, 'rationale': 'Set the token.', 'boxes': ['k002']}]


class Input(io.TextIOWrapper):
    def __init__(self, data, terminal=False):
        super().__init__(io.BytesIO(data))
        self.terminal = terminal

    def isatty(self):
        return self.terminal


class AppOperationTest(unittest.TestCase):
    def run_app(self, *argv, stdin=b'', terminal=False):
        calls = []

        def remote(user, host, command, *, data=None, **_):
            calls.append((user, host, command[1:], data))
            return OPERATIONS if command[1] == 'operations' else {'vm': 'k002-site', 'operation': 'x', 'answer': 'saved'}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(app_operation.client, 'remote', remote), \
                patch.object(app_operation.client, 'authority', return_value={'platform_owner': 'k002'}), \
                patch.object(app_operation.sys, 'stdin', Input(stdin, terminal)), \
                patch.object(app_operation.getpass, 'getpass', return_value='typed-token'), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = app_operation.main(list(argv))
        return code, calls, out.getvalue(), err.getvalue()

    def test_a_secret_is_on_stdin_and_in_no_argument_or_output(self):
        for stdin, terminal, value in ((b'piped-token\n', False, b'piped-token'), (b'piped-token\r\n', False, b'piped-token'),
                                       (b'', True, b'typed-token')):
            with self.subTest(stdin=stdin):
                code, calls, out, err = self.run_app('static-site', 'tunnel-token', stdin=stdin, terminal=terminal)
                self.assertEqual((code, err), (0, ''))
                self.assertEqual(calls[1], ('smith', 'k002-ops', ['operation', '--app', 'static-site', '--operation',
                                                                  'tunnel-token'], value))
                self.assertEqual(out, 'saved\nk002-site: the operation tunnel-token is complete.\n')

    def test_a_wrong_request_sends_nothing(self):
        for argv, stdin, message in ((('static-site', 'tunnel-token'), b'', 'needs a secret'),
                                     (('static-site', 'tunnel-token'), b'x' * 13, 'larger than 12 bytes'),
                                     (('static-site', 'other'), b'', 'Its operations: republish, tunnel-token')):
            with self.subTest(message=message):
                code, calls, _, err = self.run_app(*argv, stdin=stdin)
                self.assertEqual((code, len(calls)), (2, 1))
                self.assertIn(message, err)

    def test_an_operation_without_input_does_not_read_stdin(self):
        code, calls, _, _ = self.run_app('static-site', 'republish', '--box', 'k002', stdin=b'ignored')
        self.assertEqual((code, calls[1][2:]), (0, (['operation', '--app', 'static-site', '--operation', 'republish',
                                                     '--box', 'k002'], b'')))

    def test_without_an_operation_the_list_is_shown(self):
        code, calls, out, _ = self.run_app('static-site')
        self.assertEqual((code, len(calls)), (0, 1))
        self.assertIn('tunnel-token (secret input, on k002): Set the token.', out)


if __name__ == '__main__':
    unittest.main()
