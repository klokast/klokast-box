"""The controller sits behind the router of its box: its recipe and the dom0 NIC topology."""
from pathlib import Path
import sys
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'ansible/roles/vm-template-builder/files'),
                str(ROOT / 'ansible/roles/vm-update-recovery/files')]
import ops_network
import vm_update_engine as engine


def value(box='boxa'):
    return {'box': box, 'role': 'ops', 'bridge': 'br-ops', 'address': '192.168.125.10/24',
            'gateway': '192.168.125.254', 'bootstrap_source': '192.168.125.1'}


class RecipeTests(unittest.TestCase):
    def test_the_controller_routes_through_the_router_and_asks_it_for_dns(self):
        files = ops_network.files(value())
        interfaces = files['etc/network/interfaces'][0]
        self.assertIn('gateway 192.168.125.254', interfaces)
        self.assertNotIn('eth1', interfaces)
        # Openresolv builds resolv.conf; Tailscale forwards other names to the router entry.
        self.assertNotIn('etc/resolv.conf', files)
        hook, mode = files['etc/network/if-up.d/10-klokast-dns']
        self.assertEqual(mode, 0o755)
        self.assertIn('[ "${IFACE:-}" = eth0 ] || exit 0', hook)
        # openresolv must own resolv.conf before it adds the entry, or Tailscale uses direct mode.
        self.assertTrue(hook.endswith("/usr/sbin/resolvconf -u\n"
                                      "/usr/sbin/resolvconf -a eth0.klokast <<'DNS'\nnameserver 192.168.125.254\nDNS\n"))
        self.assertNotIn('1.1.1.1', hook)
        firewall = files['etc/nftables.nft'][0]
        self.assertIn('policy drop', firewall)
        self.assertNotIn('eth1', firewall)
        # Only the router answers DNS, and only dom0 accepts management SSH.
        self.assertIn('ip daddr 192.168.125.254 meta l4proto { tcp, udp } th dport 53 accept', firewall)
        self.assertIn('ip daddr 192.168.125.1 tcp dport 22 accept', firewall)
        self.assertNotIn('5353', firewall)

    def test_ipv6_carries_only_tailscale_udp_through_the_router(self):
        # See doc/architecture.md#controller-ipv6.
        files = ops_network.files(value())
        interfaces = files['etc/network/interfaces'][0]
        self.assertTrue(interfaces.endswith('    pre-up /sbin/sysctl -q -p /etc/sysctl.d/92-klokast-ops-network.conf\n'
                                            'iface eth0 inet6 static\n    address fd09:bc4e:6b1a:125::10/64\n'
                                            '    gateway fd09:bc4e:6b1a:125::254\n'))
        self.assertNotIn('disable_ipv6=1', interfaces)
        sysctl = files['etc/sysctl.d/92-klokast-ops-network.conf'][0].splitlines()
        # No router advertisement may configure eth0 before IPv6 starts.
        self.assertEqual(sysctl[2:], ['net.ipv6.conf.eth0.accept_ra=0', 'net.ipv6.conf.eth0.autoconf=0',
                                      'net.ipv6.conf.eth0.disable_ipv6=0'])
        self.assertIn('net.ipv6.conf.all.forwarding=0', sysctl)
        output = files['etc/nftables.nft'][0].split('chain output {', 1)[1]
        reject = output.index('oifname "eth0" meta nfproto ipv6 reject')
        self.assertLess(output.index('meta l4proto ipv6-icmp accept'), reject)
        self.assertLess(output.index('meta nfproto ipv6 udp sport 41641 accept'), reject)
        self.assertLess(output.index('meta nfproto ipv6 udp dport 3478 accept'), reject)
        # Every other eth0 rule after the reject sees only IPv4.
        self.assertLess(reject, output.index('tcp dport { 80, 443, 5000 }'))
        self.assertIn('meta l4proto ipv6-icmp accept', files['etc/nftables.nft'][0].split('chain forward', 1)[0])

    def test_the_recipe_matches_the_platform_allocation(self):
        ops = yaml.safe_load((ROOT / 'ansible/inventory-policy/group_vars/all.yml').read_text())['platform_control_zones']['ops']
        self.assertEqual(ops_network.ADDRESS, ops['vm_ipv4_address'] + '/24')
        self.assertEqual(ops_network.ROUTER, ops['router_ipv4_address'])
        self.assertEqual(ops_network.DOM0, ops['dom0_ipv4_address'])
        self.assertEqual(ops_network.ADDRESS6, ops['vm_ipv6_address'] + '/' + str(ops['ipv6_prefix_length']))
        self.assertEqual(ops_network.ROUTER6, ops['router_ipv6_address'])

    def test_the_recipe_refuses_another_link_or_gateway(self):
        for key, bad in (('bridge', 'br-wan'), ('address', '192.168.125.11/24'), ('gateway', '192.168.125.1'),
                         ('bootstrap_source', '192.168.125.254'), ('role', 'air'), ('box', 'Box A')):
            with self.subTest(key=key), self.assertRaises(ValueError):
                ops_network.validate(dict(value(), **{key: bad}))

    def test_the_marker_holds_only_the_network_fields(self):
        self.assertEqual(ops_network.network_value(dict(value(), agent_uid=1004)), value())


ROUTER = ['bridge=br-wan,mac=02:00:00:00:00:01', 'bridge=br-lan,mac=02:00:00:00:00:02',
          'bridge=br-dmz,mac=02:00:00:00:00:03']


class TopologyTests(unittest.TestCase):
    def test_a_router_gains_its_controller_link_last_and_keeps_its_other_nics(self):
        new = engine.network_interfaces('router', 'boxa', ROUTER)
        self.assertEqual(new[:-1], ROUTER)
        self.assertEqual(new[-1], engine.control_link('boxa'))
        self.assertTrue(new[-1].startswith('bridge=br-ops,mac=02:'))
        self.assertNotEqual(engine.control_link('boxa'), engine.control_link('boxb'))
        # The next replacement keeps the same NICs.
        self.assertEqual(engine.network_interfaces('router', 'boxa', new), new)

    def test_a_router_nic_on_br_ops_must_be_the_last_and_only_one(self):
        link = engine.control_link('boxa')
        for old in ([link] + ROUTER, ROUTER + [link, link]):
            with self.subTest(old=old), self.assertRaisesRegex(engine.Refused, 'router NICs on br-ops'):
                engine.network_interfaces('router', 'boxa', old)

    def test_the_controller_keeps_only_its_link_to_the_router(self):
        ops = 'bridge=br-ops,mac=02:aa:aa:aa:aa:aa'
        self.assertEqual(engine.network_interfaces('ops', 'boxa', [ops, 'bridge=br-wan,mac=02:bb:bb:bb:bb:bb']), [ops])
        self.assertEqual(engine.network_interfaces('ops', 'boxa', [ops]), [ops])
        for old in (['bridge=br-wan,mac=02:bb:bb:bb:bb:bb', ops], [ops, 'bridge=br-dmz,mac=02:cc:cc:cc:cc:cc']):
            with self.subTest(old=old), self.assertRaisesRegex(engine.Refused, 'controller NICs'):
                engine.network_interfaces('ops', 'boxa', old)

    def test_other_roles_keep_their_nics_and_invalid_lists_are_refused(self):
        self.assertEqual(engine.network_interfaces('dmz', 'boxa', ROUTER[2:]), ROUTER[2:])
        self.assertIsNone(engine.network_interfaces('air', 'boxa', None))
        for old in (None, [], [1]):
            with self.subTest(old=old), self.assertRaises(engine.Refused):
                engine.network_interfaces('router', 'boxa', old)


if __name__ == '__main__':
    unittest.main()
