"""The Tailscale tools give curl each secret on stdin: every process can read the arguments of another."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[2] / 'klokast-ops/tailscale/bin'
CURL = '''#!/bin/sh
printf '%s\\n' "$*" >>"$LOG.arguments"
cat >>"$LOG.stdin"
case "$*" in *oauth/token*) printf '{"access_token": "token-value"}' ;; *) printf '{"devices": []}' ;; esac
'''


class TailscaleApiSecretTests(unittest.TestCase):
    def test_no_curl_argument_holds_a_secret(self):
        calls = 0
        for path in sorted(TOOLS.iterdir()):
            text = path.read_text().replace('\\\n', ' ')
            for call in re.findall(r'\bcurl (?:-|")[^\n]*', text):
                calls += 1
                with self.subTest(tool=path.name, call=call[:80]):
                    self.assertTrue(call.startswith('curl --config - '))
                    self.assertNotRegex(call, r'(?i)\$\{?\w*(token|secret|api_key)\b(?!_response)|authorization|\s-u\s')
        self.assertEqual(calls, 17)

    def test_a_tool_authenticates_through_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'curl').write_text(CURL)
            (root / 'curl').chmod(0o755)
            (root / 'devices.env').write_text(
                'TAILNET_ID=example.net\nTS_OAUTH_CLIENT_ID=client-id\nTS_OAUTH_CLIENT_SECRET=client-secret\n')
            result = subprocess.run(['bash', str(TOOLS / 'ts-devices-list')], capture_output=True, text=True, env={
                **os.environ, 'PATH': '%s:%s' % (root, os.environ['PATH']), 'LOG': str(root / 'log'),
                'TS_DEVICES_SECRET_FILE': str(root / 'devices.env')})
            self.assertEqual((result.returncode, result.stdout), (0, '{"devices": []}'), result.stderr)
            self.assertNotRegex((root / 'log.arguments').read_text(), 'client-secret|token-value')
            self.assertEqual((root / 'log.stdin').read_text(),
                             'user = "client-id:client-secret"\nheader = "Authorization: Bearer token-value"\n')


if __name__ == '__main__':
    unittest.main()
