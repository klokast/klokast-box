#!/usr/bin/env python3
"""Boot removal of the earlier-boot rootless Podman runtime state of smith."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1] /
          'roles/ops-controller/files/klokast-controller-runtime.openrc')


class ControllerRuntimeOpenrcTest(unittest.TestCase):
    def run_clear(self, root, podman_running=False):
        uid = os.getuid()
        # The function runs against a private copy of /tmp.
        function = SCRIPT.read_text().split('\n', 1)[1].replace('/tmp/storage-run-', f'{root}/storage-run-')
        (root / 'function.sh').write_text(function)
        harness = (f'eerror() {{ echo "$*"; }}; einfo() {{ :; }}; id() {{ echo {uid}; }}\n'
                   f'pgrep() {{ return {0 if podman_running else 1}; }}\n'
                   f'. "{root}/function.sh"; clear_podman_runroot\n')
        return subprocess.run(['sh', '-c', harness], capture_output=True, text=True), root / f'storage-run-{uid}'

    def test_removes_earlier_boot_state_and_refuses_unsafe_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result, runroot = self.run_clear(root)
            self.assertEqual(result.returncode, 0, result.stdout)
            runroot.mkdir(mode=0o700)
            (runroot / 'libpod/tmp').mkdir(parents=True)
            result, _ = self.run_clear(root, podman_running=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Podman processes are running', result.stdout)
            self.assertTrue(runroot.is_dir())
            result, _ = self.run_clear(root)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertFalse(runroot.exists())
            victim = root / 'victim'
            victim.mkdir()
            runroot.symlink_to(victim)
            result, _ = self.run_clear(root)
            self.assertIn('symbolic link', result.stdout)
            self.assertTrue(victim.is_dir())
            runroot.unlink()
            runroot.mkdir()
            runroot.chmod(0o755)
            result, _ = self.run_clear(root)
            self.assertIn('mode 0700', result.stdout)
            self.assertTrue(runroot.is_dir())

    def test_start_removes_the_runroot_after_creating_controller_storage(self):
        text = SCRIPT.read_text()
        self.assertIn('checkpath -d -o smith:smith -m 0700 /run/klokast && clear_podman_runroot', text)
        self.assertIn('before cron', text)


if __name__ == '__main__':
    unittest.main()
