import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
import vm_control_toolchains as toolchains

RESPONSES = {
    toolchains.GALAXY: {'highest_version': {'version': '14.1.0'}},
    toolchains.GALAXY + 'versions/14.1.0/': {'artifact': {'filename': 'community-general-14.1.0.tar.gz', 'sha256': 'b' * 64}},
}


class ControllerToolchains(unittest.TestCase):
    def setUp(self):
        toolchains.RESOLVED = None
        self.addCleanup(setattr, toolchains, 'RESOLVED', None)

    def test_metadata_is_read_once_per_process(self):
        with patch.object(toolchains, 'metadata', side_effect=RESPONSES.__getitem__) as read:
            first = toolchains.resolve()
            first['collection']['version'] = 'changed by a caller'
            second = toolchains.resolve()
        self.assertEqual(read.call_count, 2)
        self.assertEqual(second, {'collection': {'version': '14.1.0', 'artifact': {
            'filename': 'community-general-14.1.0.tar.gz', 'sha256': 'b' * 64}}})

    def test_a_failed_resolution_is_not_kept(self):
        failures = [RuntimeError('gateway failed')]
        def metadata(url):
            if failures: raise failures.pop()
            return RESPONSES[url]
        with patch.object(toolchains, 'metadata', side_effect=metadata):
            with self.assertRaisesRegex(RuntimeError, 'gateway failed'):
                toolchains.resolve()
            self.assertEqual(toolchains.resolve()['collection']['version'], '14.1.0')

    def test_a_failed_download_names_the_host_and_the_curl_error(self):
        failed = subprocess.CompletedProcess([], 35, '', 'curl: (35) Recv failure: Connection reset by peer\n')
        with patch.object(toolchains.subprocess, 'run', return_value=failed):
            with self.assertRaisesRegex(RuntimeError, r'from galaxy\.ansible\.com \(curl exit status 35: curl: \(35\) '
                                                      r'Recv failure: Connection reset by peer\); no replacement was started'):
                toolchains.metadata(toolchains.GALAXY)

    def test_a_response_that_is_not_json_is_named(self):
        page = subprocess.CompletedProcess([], 0, '<html>blocked</html>', '')
        with patch.object(toolchains.subprocess, 'run', return_value=page):
            with self.assertRaisesRegex(RuntimeError, r'from galaxy\.ansible\.com \(the response is not JSON\)'):
                toolchains.metadata(toolchains.GALAXY)


if __name__ == '__main__':
    unittest.main()
