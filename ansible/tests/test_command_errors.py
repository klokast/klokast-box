"""Controller command helpers keep the native error text (AGENTS.md: clear errors)."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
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


if __name__ == '__main__':
    unittest.main()
