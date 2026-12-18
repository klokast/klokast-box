#!/usr/bin/env python3
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "apps" / "immich" / "bin" / "immich-install-from-controller"


class ImmichInstallFromControllerTest(unittest.TestCase):
    def test_dry_run_is_controller_local_and_redacted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            home.mkdir()
            env = os.environ.copy()
            env["HOME"] = str(home)
            result = subprocess.run(
                [
                    str(SCRIPT),
                    "--active-master",
                    "boxa",
                    "--passive-backup",
                    "boxb",
                    "--dry-run",
                ],
                check=False,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout + result.stderr
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("Repository:", output)
        self.assertIn("Registry:", output)
        self.assertIn("Secrets:", output)
        self.assertNotIn("RESTIC", script)
        self.assertIn("doas -u minion", script)
        self.assertIn("/home/minion/.ansible/cp", script)
        self.assertIn("/home/minion/.ansible/facts", script)
        self.assertIn("ANSIBLE_LOCAL_TEMP=/home/minion/.ansible/tmp", script)
        self.assertIn("ANSIBLE_SSH_CONTROL_PATH_DIR=/home/minion/.ansible/cp", script)
        self.assertIn("ANSIBLE_CACHE_PLUGIN_CONNECTION=/home/minion/.ansible/facts", script)
        self.assertIn('doas install -o minion -g minion -m 0644 "$work_tmp/.klokast-approved-commit"', script)
        self.assertIn('if doas test -d "$app_workspace"', script)
        self.assertNotIn("tailscale ssh", script)
        self.assertFalse((home / "private").exists())

    def test_the_retained_secret_file_is_read_as_data(self):
        script = SCRIPT.read_text(encoding="utf-8")
        start = script.index("load_secret_file() {")
        function = script[start:script.index("\n}\n", start) + 3]
        good = "IMMICH_POSTGRES_PASSWORD=" + "a1" * 24 + "\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "ran"
            for content, code in ((good, 0),
                                  (good + "touch " + str(marker) + "\n", 1),
                                  ("IMMICH_POSTGRES_PASSWORD=$(touch " + str(marker) + ")\n", 1),
                                  ("IMMICH_RESTIC_PASSWORD=" + "b" * 48 + "\n", 1),
                                  ("", 1)):
                path = Path(tmpdir) / "k001-k002.env"
                path.write_text(content)
                result = subprocess.run(
                    ["bash", "-c", 'die() { echo "$*" >&2; exit 1; }\n' + function +
                     'secrets_path=$1\nload_secret_file\nprintf %s "$IMMICH_POSTGRES_PASSWORD"', "test", str(path)],
                    check=False, text=True, capture_output=True)
                self.assertEqual(result.returncode, code, (content, result.stderr))
                if code == 0:
                    self.assertEqual(result.stdout, "a1" * 24)
                self.assertFalse(marker.exists(), content)


if __name__ == "__main__":
    unittest.main()
