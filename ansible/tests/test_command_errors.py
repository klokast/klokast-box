"""Controller command helpers keep the native error text (AGENTS.md: clear errors)."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import command_failure
import ops_replacement
import platform_source


class CommandErrorTests(unittest.TestCase):
    def test_ops_replacement_keeps_stdout_when_stderr_is_empty(self):
        # ansible reports an unreachable host on stdout, with exit status 4.
        with self.assertRaises(RuntimeError) as caught:
            ops_replacement.command(['sh', '-c', 'echo "boxa-dom0 | UNREACHABLE! => ssh: timed out"; exit 4'])
        message = str(caught.exception)
        self.assertIn('exit status 4', message)
        self.assertIn('UNREACHABLE! => ssh: timed out', message)

    def test_ops_replacement_keeps_stderr(self):
        with self.assertRaises(RuntimeError) as caught:
            ops_replacement.command(['sh', '-c', 'echo out; echo "native cause" >&2; exit 2'])
        self.assertIn('exit status 2: native cause', str(caught.exception))
        self.assertEqual(ops_replacement.command(['sh', '-c', 'echo ok']), 'ok\n')

    def test_platform_source_keeps_the_findings_of_klokast_check(self):
        # klokast check writes its findings to stdout and nothing to stderr.
        with self.assertRaises(platform_source.SourceError) as caught:
            platform_source.command(['sh', '-c', 'echo "klokast-instance.json$.apps.music: schema.invalid"; exit 2'])
        message = str(caught.exception)
        self.assertIn('command failed: sh: exit status 2', message)
        self.assertIn('$.apps.music: schema.invalid', message)

    def test_a_key_error_names_its_type_and_code_line(self):
        # A record in an old format gave only "platform-update: 'sha512'".
        def read(record):
            return record['mihomo']['sha512']
        try:
            read({'mihomo': {'sha256': 'a' * 64}})
        except KeyError as error:
            message = command_failure.exception(error)
        self.assertRegex(message, r"^KeyError 'sha512' at test_command_errors\.py:\d+ in read$")

    def test_other_errors_keep_their_own_text(self):
        self.assertEqual(command_failure.exception(RuntimeError('router data is not initialized')),
                         'router data is not initialized')
        self.assertEqual(command_failure.exception(RuntimeError()), 'no message')


if __name__ == '__main__':
    unittest.main()
