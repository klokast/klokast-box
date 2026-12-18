"""The private dom0 console file holds only values that cannot hold an Ansible template."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_infrastructure_guest import ROOT  # noqa: F401  (adds ansible/lib to the import path)
import dom0_console

HASH = '$6$' + 'saltsalt' + '$' + 'a' * 86


class ConsoleFile(unittest.TestCase):
    def write(self, text, mode=0o600):
        directory = Path(tempfile.mkdtemp()); self.addCleanup(__import__('shutil').rmtree, directory)
        path = directory / 'dom0-console.yml'; path.write_text(text); path.chmod(mode)
        return path

    def test_only_box_names_and_sha512_crypt_hashes_pass(self):
        path = self.write('dom0_console_password_hashes:\n  k001: "' + HASH + '"\n  k002: "$6$rounds=5000$s$' + 'b' * 86 + '"\n')
        self.assertEqual(sorted(dom0_console.check(path)), ['k001', 'k002'])
        template = "{{ lookup('pipe', 'id') }}"
        for text, message in (
                ('dom0_console_password_hashes:\n  k001: "' + template + '"\n', 'console hash of k001 is not SHA-512 crypt'),
                ('dom0_console_password_hashes:\n  k001: "$y$j9T$salt$hash"\n', 'not SHA-512 crypt'),
                ('dom0_console_password_hashes:\n  "' + template + '": "' + HASH + '"\n', 'not a box name'),
                ('dom0_console_password_hashes: {}\nansible_ssh_common_args: "' + template + '"\n', 'must hold only'),
                ('dom0_console_password_hashes: [k001]\n', 'must hold only'),
                ('dom0_console_password_hashes:\n  k001: "' + HASH + '\n bad: [', 'invalid YAML at line')):
            with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, message) as caught:
                dom0_console.check(self.write(text))
            self.assertNotIn('saltsalt', str(caught.exception)); self.assertNotIn('lookup', str(caught.exception))
        with self.assertRaisesRegex(RuntimeError, 'only its owner can read'):
            dom0_console.check(self.write('dom0_console_password_hashes: {}\n', mode=0o644))

    def test_the_command_exits_with_the_error_and_provision_box_checks_before_ansible(self):
        bad = self.write('dom0_console_password_hashes:\n  k001: plain\n')
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'ansible/lib/dom0_console.py'), str(bad)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('dom0 console vars: ' + str(bad) + ': the console hash of k001', result.stderr)
        text = (ROOT / 'ansible/bin/provision-box').read_text()
        check = text.index('python3 -I "$ANSIBLE_DIR/lib/dom0_console.py" "$DOM0_CONSOLE_VARS"')
        # The check runs after the preflight and before the installation lock that precedes every phase.
        self.assertLess(text.index('\npreflight\n'), check)
        self.assertLess(check, text.index('platform_installation_lock || die'))
        self.assertEqual(text.count('cmd+=(-e "@$DOM0_CONSOLE_VARS")'), 1)


if __name__ == '__main__':
    unittest.main()
