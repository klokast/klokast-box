"""platform-resources finds the Tailnet suffix like the other controller tools.

A placeholder default made every host name unresolvable on a controller
without KLOKAST_MAGICDNS_SUFFIX.
"""
import argparse
import importlib.machinery
import importlib.util
import io
import os
from contextlib import redirect_stderr
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'ansible/bin/platform-resources'


def load():
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader('platform_resources_cli', str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class MagicDnsSuffix(unittest.TestCase):
    def setUp(self):
        self.cli = load()

    def test_no_placeholder_default(self):
        self.assertNotIn('example.ts.net', SCRIPT.read_text())
        with patch.object(sys, 'argv', ['platform-resources', 'lint']):
            self.assertIsNone(self.cli.parse_args().magicdns_suffix)

    def test_an_explicit_suffix_needs_no_discovery(self):
        with patch.object(self.cli.subprocess, 'run') as run:
            self.assertEqual(self.cli.magicdns_suffix(argparse.Namespace(magicdns_suffix='given.ts.net')),
                             'given.ts.net')
        run.assert_not_called()

    def test_discovery_uses_the_shared_tool(self):
        with patch.dict(os.environ, KLOKAST_MAGICDNS_SUFFIX='fixture.ts.net'):
            args = argparse.Namespace(magicdns_suffix=None)
            self.assertEqual(self.cli.magicdns_suffix(args), 'fixture.ts.net')
            self.assertEqual(args.magicdns_suffix, 'fixture.ts.net')

    def test_failed_discovery_keeps_the_tool_error(self):
        stderr = io.StringIO()
        with patch.dict(os.environ, KLOKAST_MAGICDNS_SUFFIX='invalid'), redirect_stderr(stderr), \
                self.assertRaises(SystemExit):
            self.cli.magicdns_suffix(argparse.Namespace(magicdns_suffix=None))
        self.assertIn('MagicDNS suffix discovery failed', stderr.getvalue())
        self.assertIn('invalid MagicDNS suffix: invalid', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
