"""The live converge of the controller network: see ops_network_guest.py."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'ansible/roles/vm-template-builder/files')]
import ops_network_guest as guest

GATEWAY = 'fd09:bc4e:6b1a:125::254'


class DefaultRoute6Tests(unittest.TestCase):
    def converge(self, routes):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return json.dumps(routes) if argv[:3] == ['/sbin/ip', '-j', '-6'] else ''
        with patch.object(guest, 'run', side_effect=run):
            guest.default_route6()
        return calls[1:]

    def test_the_route_of_ifup_is_kept_and_another_removed(self):
        # ifup adds metric 1 onlink at boot; an earlier converge added metric 1024.
        calls = self.converge([{'dst': 'default', 'gateway': GATEWAY, 'dev': 'eth0', 'metric': 1, 'flags': ['onlink']},
                               {'dst': 'default', 'gateway': GATEWAY, 'dev': 'eth0', 'metric': 1024, 'flags': []}])
        self.assertEqual(calls, [
            ['/sbin/ip', '-6', 'route', 'del', 'default', 'via', GATEWAY, 'dev', 'eth0', 'metric', '1024'],
            ['/sbin/ip', '-6', 'route', 'replace', 'default', 'via', GATEWAY, 'dev', 'eth0', 'metric', '1', 'onlink']])

    def test_a_route_without_gateway_is_removed_and_none_is_added(self):
        calls = self.converge([{'dst': 'default', 'dev': 'eth0', 'metric': 1024}])
        self.assertEqual(calls[0], ['/sbin/ip', '-6', 'route', 'del', 'default', 'dev', 'eth0', 'metric', '1024'])
        self.assertEqual(self.converge([])[0][4:], ['default', 'via', GATEWAY, 'dev', 'eth0', 'metric', '1', 'onlink'])


class GlobalAddresses6Tests(unittest.TestCase):
    def test_the_entries_that_the_scope_filter_excludes_are_skipped(self):
        # Output of `ip -j -6 address show dev eth0 scope global` on k002-ops, 2026-12-14.
        output = ('[{"ifindex":2,"ifname":"eth0","addr_info":[{"family":"inet6","local":"fd09:bc4e:6b1a:125::10",'
                  '"prefixlen":64,"scope":"global"},{}]}]')
        self.assertEqual(guest.global_addresses6(output), ['fd09:bc4e:6b1a:125::10/64'])
        self.assertEqual(guest.global_addresses6('[{"ifname":"eth0","addr_info":[{}]}]'), [])


if __name__ == '__main__':
    unittest.main()
