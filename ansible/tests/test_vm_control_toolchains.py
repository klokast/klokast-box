import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
import vm_control_toolchains as toolchains

GO = [{'version': 'go1.27.4', 'stable': True, 'files': [
    {'os': 'linux', 'arch': 'amd64', 'kind': 'archive', 'filename': 'go1.27.4.linux-amd64.tar.gz', 'sha256': 'a' * 64}]}]
RESPONSES = {
    'https://go.dev/dl/?mode=json': GO,
    toolchains.GALAXY: {'highest_version': {'version': '14.1.0'}},
    toolchains.GALAXY + 'versions/14.1.0/': {'artifact': {'filename': 'community-general-14.1.0.tar.gz', 'sha256': 'b' * 64}},
}


class ControllerToolchains(unittest.TestCase):
    def setUp(self):
        toolchains.RESOLVED = None
        self.addCleanup(setattr, toolchains, 'RESOLVED', None)

    def test_metadata_goes_through_the_declared_gateway_once_per_process(self):
        with patch.object(toolchains.ops_vpn_proxy, 'public_download',
                          side_effect=lambda action, description: action()) as gateway, \
                patch.object(toolchains, 'metadata', side_effect=RESPONSES.__getitem__) as read:
            first = toolchains.resolve()
            first['go']['version'] = 'changed by a caller'
            second = toolchains.resolve()
        gateway.assert_called_once()
        self.assertEqual(read.call_count, 3)
        self.assertEqual(second['go']['version'], 'go1.27.4')
        self.assertEqual(second['collection']['artifact']['sha256'], 'b' * 64)

    def test_a_failed_resolution_is_not_kept(self):
        failures = [RuntimeError('gateway failed')]
        def download(action, description):
            if failures: raise failures.pop()
            return action()
        with patch.object(toolchains.ops_vpn_proxy, 'public_download', side_effect=download), \
                patch.object(toolchains, 'metadata', side_effect=RESPONSES.__getitem__):
            with self.assertRaisesRegex(RuntimeError, 'gateway failed'):
                toolchains.resolve()
            self.assertEqual(toolchains.resolve()['go']['version'], 'go1.27.4')

    def test_a_failed_download_names_the_host_and_the_curl_error(self):
        failed = subprocess.CompletedProcess([], 35, '', 'curl: (35) Recv failure: Connection reset by peer\n')
        with patch.object(toolchains.subprocess, 'run', return_value=failed):
            with self.assertRaisesRegex(RuntimeError, r'from go\.dev \(curl exit status 35: curl: \(35\) Recv failure: '
                                                      r'Connection reset by peer\); no replacement was started'):
                toolchains.metadata('https://go.dev/dl/?mode=json')

    def test_a_response_that_is_not_json_is_named(self):
        page = subprocess.CompletedProcess([], 0, '<html>blocked</html>', '')
        with patch.object(toolchains.subprocess, 'run', return_value=page):
            with self.assertRaisesRegex(RuntimeError, r'from galaxy\.ansible\.com \(the response is not JSON\)'):
                toolchains.metadata(toolchains.GALAXY)


if __name__ == '__main__':
    unittest.main()
