import importlib.machinery
import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
import ops_vpn_proxy

loader = importlib.machinery.SourceFileLoader('public_tool_download', str(REPO / 'ansible/bin/public-tool-download'))
spec = importlib.util.spec_from_loader(loader.name, loader)
tool = importlib.util.module_from_spec(spec)
loader.exec_module(tool)

URL = 'https://galaxy.ansible.com/api/v3/archive.tar.gz'


class PublicToolDownload(unittest.TestCase):
    def run_tool(self, argv, execute=None, direct=0):
        with patch.object(tool.ops_vpn_proxy, 'execute', side_effect=execute) as gateway, \
                patch.object(tool.subprocess, 'run', return_value=subprocess.CompletedProcess([], direct)) as run, \
                patch('sys.stderr') as stderr:
            status = tool.main(argv)
        messages = ''.join(call.args[0] for call in stderr.write.call_args_list)
        return status, gateway, run, messages

    def test_a_declared_client_downloads_through_its_own_gateway_only_when_it_works(self):
        status, gateway, run, messages = self.run_tool(['--gateway-box', 'boxa', '--output', '/tmp/x', URL],
                                                        execute=lambda box, command, target: 0)
        self.assertEqual(status, 0)
        self.assertEqual(gateway.call_args.args[0], 'boxa')
        self.assertEqual(gateway.call_args.kwargs, {'target': 'boxa-vpn-egress'})
        command = gateway.call_args.args[1]
        self.assertEqual(command[0], 'curl')
        self.assertEqual(command[-3:], ['--output', '/tmp/x', URL])
        self.assertIn('=https', command)
        run.assert_not_called()
        self.assertIn('through boxa-vpn-egress', messages)

    def test_a_failed_gateway_attempt_is_retried_once_directly(self):
        for failure in (lambda box, command, target: 35, RuntimeError('VPN SSH tunnel to boxa-vpn-egress failed')):
            with self.subTest(failure=failure):
                status, gateway, run, messages = self.run_tool(['--gateway-box', 'boxa', '--output', '/tmp/x', URL],
                                                                execute=failure, direct=0)
                self.assertEqual(status, 0)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0], gateway.call_args.args[1])
                self.assertIn('retry once with direct access', messages)

    def test_an_undeclared_controller_downloads_directly_and_reports_the_curl_status(self):
        status, gateway, run, messages = self.run_tool(['--output', '/tmp/x', URL], direct=28)
        self.assertEqual(status, 28)
        gateway.assert_not_called()
        self.assertIn('with direct access', messages)

    def test_only_https_urls_are_accepted(self):
        with self.assertRaises(SystemExit), patch('sys.stderr'):
            tool.main(['--output', '/tmp/x', 'http://example.invalid/x'])

    def test_execute_uses_the_named_gateway_without_reading_the_guard(self):
        class Tunnel:
            def __init__(self, box, target): self.args = (box, target)
            def __enter__(self): return 1, type('P', (), {'poll': lambda self: None})()
            def __exit__(self, *exc): return False
        seen = []
        with patch.object(ops_vpn_proxy, 'tunnel', side_effect=lambda box, target: seen.append((box, target)) or Tunnel(box, target)), \
                patch.object(ops_vpn_proxy, 'authorize', side_effect=AssertionError('authorize must not run')):
            self.assertEqual(ops_vpn_proxy.execute('boxa', [sys.executable, '-c', 'pass'], target='boxa-vpn-egress'), 0)
        self.assertEqual(seen, [('boxa', 'boxa-vpn-egress')])


if __name__ == '__main__':
    unittest.main()
