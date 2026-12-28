"""reinstall-box with stand-in tools: the ISO check comes before the erasure of the box."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
RECORD = '#!/bin/sh\necho "${0##*/} $*" >>"$CALLS"\n'


class ReinstallBox(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ('ansible/bin', 'path', 'tmp'):
            (self.root / name).mkdir(parents=True)
        shutil.copy(REPO / 'ansible/bin/reinstall-box', self.root / 'ansible/bin')
        (self.root / 'hosts').touch()
        for name in ('ssh', 'ssh-keygen', 'tailscale'):
            self.command('path/' + name, RECORD)
        self.command('ansible/bin/decommission-box', RECORD + 'exit 3\n')
        self.command('ansible/bin/provision-box', RECORD)

    def command(self, name, text):
        (self.root / name).write_text(text)
        (self.root / name).chmod(0o755)

    def reinstall(self, *args):
        calls = self.root / 'calls'
        result = subprocess.run(
            ['bash', self.root / 'ansible/bin/reinstall-box', '--box', 'boxa', '--inventory', self.root / 'hosts',
             '--magicdns-suffix', 'example.ts.net', '--yes', *args], capture_output=True, text=True,
            env={**os.environ, 'PATH': f"{self.root / 'path'}:{os.environ['PATH']}", 'CALLS': str(calls),
                 'TMPDIR': str(self.root / 'tmp')})
        return result, calls.read_text().splitlines() if calls.exists() else []

    def test_a_refused_iso_leaves_the_box_as_it_is(self):
        self.command('ansible/bin/nanokvm-virtual-media', RECORD + 'echo "remote_error=wrong SHA-512" >&2\nexit 1\n')
        result, calls = self.reinstall()
        self.assertEqual(result.returncode, 1)
        self.assertIn('wrong SHA-512', result.stderr)
        self.assertEqual([call.split()[:2] for call in calls], [['nanokvm-virtual-media', '--load-bootstrap-iso']])

    def test_the_box_is_erased_only_after_the_iso_is_loaded(self):
        self.command('ansible/bin/nanokvm-virtual-media', RECORD)
        result, calls = self.reinstall()
        self.assertEqual(result.returncode, 3)
        self.assertEqual([call.split()[0] for call in calls], ['nanokvm-virtual-media', 'decommission-box'])

    def test_the_plan_runs_nothing(self):
        self.command('ansible/bin/nanokvm-virtual-media', RECORD)
        result, calls = self.reinstall('--dry-run-plan')
        self.assertEqual((result.returncode, calls), (0, []))
        self.assertIn('--load-bootstrap-iso', result.stdout)


if __name__ == '__main__':
    unittest.main()
