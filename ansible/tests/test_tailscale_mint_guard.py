"""ts-authkey-mint asks the controller guard before it reads a provider secret."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
MINT = ROOT / 'klokast-ops/tailscale/bin/ts-authkey-mint'
ARGV = [str(MINT), '--purpose', 'ops', '--hostname', 'boxb-ops', '--tags', 'tag:ops']


class MintGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.calls = self.root / 'guard-calls'
        self.guard = self.root / 'guard'

    def stub(self, code):
        # The stub records its arguments; it never reads the host's real Instance.
        # Like the real guard, it prints its status on stdout when it accepts.
        self.guard.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >>"' + str(self.calls) + '"\n'
                              'echo "hostname=fixture configured=true"\n'
                              'echo "klokast-controller-guard: fixture refused" >&2\nexit ' + str(code) + '\n')
        self.guard.chmod(0o700)

    def mint(self, secret):
        return subprocess.run(ARGV, capture_output=True, text=True,
                              env=dict(os.environ, KLOKAST_CONTROLLER_GUARD=str(self.guard),
                                       TS_AUTHKEY_SECRET_FILE=str(secret)))

    def test_a_refusing_guard_stops_before_the_provider_secret(self):
        self.stub(78)
        secret = self.root / 'policy.env'
        secret.write_text('TAILNET_ID="fixture"\nTS_OAUTH_CLIENT_ID="client"\nTS_OAUTH_CLIENT_SECRET="fixture-secret"\n')
        secret.chmod(0o600)
        result = self.mint(secret)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('fixture refused', result.stderr)
        self.assertNotIn('fixture-secret', result.stdout + result.stderr)
        self.assertEqual(self.calls.read_text(), '--require-controller\n')
        # The guard comes first: a missing secret is not reported.
        result = self.mint(self.root / 'missing.env')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('not readable', result.stderr)

    def test_an_accepting_guard_reaches_the_secret_check(self):
        self.stub(0)
        result = self.mint(self.root / 'missing.env')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--require-controller', self.calls.read_text())
        self.assertIn('secret file not readable', result.stderr)
        # Stdout returns only the key: the guard status never becomes part of it.
        self.assertEqual(result.stdout, '')

    def test_an_ai_runner_identity_requires_a_development_deployment(self):
        # Production has no AI runner, so the guard must also confirm the lifecycle.
        secret = self.root / 'policy.env'
        secret.write_text('TAILNET_ID="fixture"\nTS_OAUTH_CLIENT_ID="client"\nTS_OAUTH_CLIENT_SECRET="fixture-secret"\n')
        secret.chmod(0o600)
        self.stub(78)
        for argv in (['--purpose', 'airunner', '--hostname', 'boxb-air', '--tags', 'tag:airunner'],
                     ['--purpose', 'infra-agent', '--hostname', 'cloud-ops', '--tags', 'tag:infra-agent'],
                     ['--purpose', 'ops', '--hostname', 'cloud-ops', '--tags', 'tag:ops,tag:infra-agent']):
            with self.subTest(argv=argv):
                self.calls.unlink(missing_ok=True)
                result = subprocess.run([str(MINT), *argv], capture_output=True, text=True,
                                        env=dict(os.environ, KLOKAST_CONTROLLER_GUARD=str(self.guard),
                                                 TS_AUTHKEY_SECRET_FILE=str(secret)))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls.read_text(), '--require-controller --require-development\n')
                self.assertNotIn('fixture-secret', result.stdout + result.stderr)
        # Other identities do not depend on the lifecycle.
        self.calls.unlink()
        self.mint(secret)
        self.assertEqual(self.calls.read_text(), '--require-controller\n')

    def test_a_missing_guard_never_allows_minting(self):
        result = subprocess.run(ARGV, capture_output=True, text=True,
                                env=dict(os.environ, KLOKAST_CONTROLLER_GUARD=str(self.root / 'missing-guard')))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('guard is missing', result.stderr)


if __name__ == '__main__':
    unittest.main()
