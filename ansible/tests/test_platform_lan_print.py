import sys
import unittest
from pathlib import Path
import xml.etree.ElementTree as ET
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import platform_lan_print as lan


class LANPrintTest(unittest.TestCase):
    def setUp(self):
        self.appliance = dict(app='demo-print',zone='bak',node_hostname='boxa-print',vm_ipv4_address='192.168.100.30')
        self.resource = dict(id='lan', queue='epson', service_name='Epson XP-55', model='Epson XP-55 Series',
                             formats=['application/pdf', 'image/urf'], urf='V1.4,CP1,W8,PQ3-4-5,SRGB24,RS360,DM1,FN3')
        self.topology = {'zones': {'bak': {'cidr': '192.168.100.0/24', 'vm_ipv4_address': '192.168.100.10',
            'role': 'backend', 'vm_interface': 'eth0', 'router_interface': 'eth3'}},
            'realms': {'wan': {'router_interface': 'eth0'}}}

    def test_discovery_and_ingress_share_one_endpoint(self):
        service, router, vm = lan.compile_service('boxa', {'rg_lan': {'ipv4_cidr': '192.168.1.0/24'}}, self.topology, self.appliance, self.resource)
        files = lan.router_files({'lan_print_services': [service]}, 'boxa')
        xml = ET.fromstring(files[lan.SERVICE])
        self.assertEqual(xml.findtext('service/port'), '631')
        self.assertEqual([t.text for t in xml.findall('service/txt-record')],
                         ['txtvers=1', 'qtotal=1', 'rp=printers/epson', 'ty=Epson XP-55 Series', 'pdl=application/pdf,image/urf',
                          'URF=V1.4,CP1,W8,PQ3-4-5,SRGB24,RS360,DM1,FN3'])
        self.assertEqual(xml.findtext('name'), 'Epson XP-55 (boxa)')
        # The rule names the application and its resource, not a fixed application.
        self.assertEqual((router['app'], router['resource'], router['comment']), ('demo-print', 'lan', 'demo-print-lan'))
        self.assertIn('host-name=boxa-print', files[lan.CONFIG])
        self.assertIn('allow-interfaces=eth0', files[lan.CONFIG])
        self.assertIn('enable-reflector=no', files[lan.CONFIG])
        # Only IPv4 is forwarded to the VM: an AAAA record would send clients to the router's IPv6 address.
        self.assertIn('use-ipv6=no\n', files[lan.CONFIG]);self.assertIn('publish-aaaa-on-ipv4=no\n', files[lan.CONFIG])
        self.assertIn('ip saddr 192.168.1.0/24 fib daddr type local', files[lan.NAT])
        self.assertIn('dnat to 192.168.100.30:631', files[lan.NAT])
        self.assertEqual(router['ports'], vm['ports'])
        self.assertEqual(vm['source'], '192.168.1.0/24')

    def test_announcement_values_cannot_change_the_avahi_file(self):
        import platform_resource_model as model
        model.validate_lan_print_announcement('demo.lan', self.resource)
        for name, value in (('queue', 'epson/../x'), ('service_name', 'Epson</name><x>'), ('model', 'XP-55\nty=x'),
                            ('urf', 'V1.4,<x>'), ('formats', ['text/html']), ('formats', []), ('model', ' Epson')):
            with self.subTest(name=name, value=value), self.assertRaises(SystemExit):
                model.validate_lan_print_announcement('demo.lan', dict(self.resource, **{name: value}))

    def test_missing_public_and_overlapping_subnets_fail(self):
        for subnet in ['', '0.0.0.0/0', '8.8.8.0/24', '192.168.100.0/24', '192.168.1.1/24']:
            with self.subTest(subnet=subnet), self.assertRaises(ValueError):
                lan.compile_service('boxa', {'rg_lan': {'ipv4_cidr': subnet}}, self.topology, self.appliance, self.resource)

    def test_disabled_or_other_box_has_no_advertisement_or_forwarding(self):
        service, _, _ = lan.compile_service('boxa', {'rg_lan': {'ipv4_cidr': '192.168.1.0/24'}}, self.topology, self.appliance, self.resource)
        for compiled in [{}, {'lan_print_services': [service]}]:
            files = lan.router_files(compiled, 'boxb')
            self.assertNotIn(lan.SERVICE, files)
            self.assertNotIn('dnat', files[lan.NAT])
            self.assertNotIn('accept', files[lan.INPUT])
