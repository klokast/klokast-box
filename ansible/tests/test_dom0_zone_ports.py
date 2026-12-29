"""Flow control inside a zone: doc/architecture.md#flow-control-inside-a-zone."""
import importlib.machinery
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'ansible/roles/dom0-zone-ports'
PLATFORM = {'vpn-egress': ['192.168.200.41', 'fd09::41']}
MACS = {'router': '00:16:3e:00:00:01', 'victim': '00:16:3e:00:00:02', 'attacker': '00:16:3e:00:00:03',
        'vpn-egress': '00:16:3e:00:00:04', 'undeclared': '00:16:3e:00:00:05', 'device': '00:16:3e:00:00:06'}
ADDRESSES = {'router': '192.168.200.1', 'victim': '192.168.200.2', 'attacker': '192.168.200.3',
             'vpn-egress': '192.168.200.41', 'undeclared': '192.168.200.5', 'device': '192.168.200.6'}
PORTS = {'router': 'vif1.0', 'victim': 'vif2.0', 'attacker': 'vif3.0', 'vpn-egress': 'vif4.0',
         'undeclared': 'vif5.0', 'device': 'eth2'}


def load():
    loader = importlib.machinery.SourceFileLoader('zone_ports', str(ROLE / 'files/klokast-zone-ports'))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader('zone_ports', loader))
    writes, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = writes
    return module


def xenstore():
    """The xenstore values of the guests of PORTS. Only connector VMs have an ip= in their vif."""
    values = {}
    for guest, port in PORTS.items():
        if port.startswith('vif'):
            domain = port[3:].split('.')[0]
            values[f'/local/domain/{domain}/name'] = guest
            values[f'/local/domain/0/backend/vif/{domain}/0/mac'] = MACS[guest].upper()
            if guest in ('victim', 'attacker'):
                values[f'/local/domain/0/backend/vif/{domain}/0/ip'] = ADDRESSES[guest]
    return values


class ZonePortsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.m = load()
        self.m.NET, self.m.LOCK, self.m.PLATFORM = self.root / 'net', self.root / 'lock', self.root / 'zone-ports.json'
        self.m.PLATFORM.write_text(json.dumps(PLATFORM))
        for port in PORTS.values():
            (self.m.NET / port).mkdir(parents=True)
        self.loaded = []
        for name, value in (('xenstore', xenstore), ('run', lambda argv, content=None: self.loaded.append(content))):
            patcher = patch.object(self.m, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_each_guest_gets_only_its_declared_addresses(self):
        elements = self.m.elements(self.m.ports(xenstore(), PLATFORM))
        self.assertEqual((elements['router'], elements['gateway']), ([('vif1.0',)], [('vif4.0',)]))
        self.assertEqual(elements['mac'], [('vif2.0', MACS['victim']), ('vif3.0', MACS['attacker']),
                                           ('vif4.0', MACS['vpn-egress'])])
        self.assertEqual(elements['ipv4'], [('vif2.0', '192.168.200.2'), ('vif3.0', '192.168.200.3'),
                                            ('vif4.0', '192.168.200.41')])
        self.assertEqual(elements['ipv6'], [('vif4.0', 'fd09::41'), ('vif4.0', 'fe80::/10')])
        # The vif of a connector VM declares its IPv4 and its IPv6 address: doc/architecture.md#connector-ipv6.
        both = dict(xenstore(), **{'/local/domain/0/backend/vif/2/0/ip': '192.168.200.2 fd09::2'})
        elements = self.m.elements(self.m.ports(both, PLATFORM))
        self.assertIn(('vif2.0', '192.168.200.2'), elements['ipv4'])
        self.assertEqual(elements['ipv6'][:2], [('vif2.0', 'fd09::2'), ('vif2.0', 'fe80::/10')])

    def test_a_platform_guest_ignores_the_address_of_its_vif(self):
        values = dict(xenstore(), **{'/local/domain/0/backend/vif/4/0/ip': '192.168.200.2'})
        self.assertEqual(self.m.ports(values, PLATFORM)['vif4.0']['addresses'],
                         [ipaddress.ip_address('192.168.200.41'), ipaddress.ip_address('fd09::41')])

    def test_the_gateway_and_the_dom0_rules_use_the_same_private_networks(self):
        sys.path.insert(0, str(ROOT / 'ansible/lib'))
        import platform_vpn_egress
        self.assertEqual(list(self.m.PRIVATE4), platform_vpn_egress.PRIVATE4)

    def test_a_stopped_guest_has_no_port(self):
        (self.m.NET / 'vif3.0').rmdir()
        self.assertNotIn('vif3.0', self.m.ports(xenstore(), PLATFORM))

    def test_apply_loads_the_rules_and_refuses_a_guest_without_an_address(self):
        self.m.main(['apply', 'vif2.0'])
        self.assertIn('destroy table bridge klokast', self.loaded[0])
        with self.assertRaisesRegex(RuntimeError, 'the guest undeclared on vif5.0 has no network: .* no ip= address'):
            self.m.main(['apply', 'vif5.0'])
        self.assertEqual(len(self.loaded), 2, 'the rules of the other guests must load')
        with self.assertRaisesRegex(RuntimeError, 'xenstore has no guest port vif9.0'):
            self.m.main(['apply', 'vif9.0'])
        for arguments in ([], ['stop'], ['check', 'vif2.0'], ['apply', 'vif2.0', 'x']):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(RuntimeError, 'usage'):
                self.m.main(arguments)

    def test_check_names_a_missing_rule_and_a_missing_element(self):
        found = self.m.ports({k: v for k, v in xenstore().items() if '/5/' not in k}, PLATFORM)
        chains = {chain: [comment for comment, _ in rules] for chain, (_, rules) in self.m.RULES.items()}
        sets = self.m.elements(found)
        with patch.object(self.m, 'live', lambda: (sets, chains)):
            self.assertEqual(self.m.check(found), [])
        with patch.object(self.m, 'live', lambda: (dict(sets, mac=[*sets['mac'], ('vif99.0', 'x')]), chains)):
            self.assertEqual(self.m.check(found), [], 'an element of a stopped guest is harmless')
        with patch.object(self.m, 'live', lambda: (dict(sets, ipv4=sets['ipv4'][1:]), dict(chains, zone=[]))):
            problems = self.m.check(found)
        self.assertEqual(len(problems), 2)
        self.assertIn('the live rules', problems[0])
        self.assertIn('the live set ipv4', problems[1])

    def test_the_hook_stops_the_start_of_a_guest_with_the_native_error(self):
        hook = (ROLE / 'files/klokast-zone-ports.hook').read_text()
        program = self.root / 'program'
        program.write_text('#!/bin/sh\necho "nft failed: cause" >&2\nexit 1\n')
        program.chmod(0o755)
        hook = hook.replace('/usr/local/sbin/klokast-zone-ports', str(program))
        (self.root / 'hook').write_text(hook)
        script = 'set -e\nfatal() { echo "FATAL $*"; exit 1; }\ntrap "echo trap" ERR\ncommand=%s dev=vif2.0\n. "$1"\necho started\n'
        for command, output in (('online', 'FATAL nft failed: cause\n'), ('offline', 'started\n')):
            shown = subprocess.run(['bash', '-c', script % command, 'bash', str(self.root / 'hook')],
                                   capture_output=True, text=True)
            self.assertEqual(shown.stdout, output, shown.stderr)

    @unittest.skipUnless(all(map(shutil.which, ('nft', 'brctl', 'unshare', 'mount'))) and
                         subprocess.run(['unshare', '-Urnm', 'true'], capture_output=True).returncode == 0,
                         'needs nft, brctl and user namespaces')
    def test_frames_on_a_real_bridge(self):
        shown = subprocess.run(['unshare', '-Urnm', 'sh', '-c', 'mount -t sysfs none /sys && exec "$@"', 'sh',
                                sys.executable, __file__, 'real-bridge'], capture_output=True, text=True, timeout=120)
        self.assertEqual(shown.returncode, 0, shown.stdout + shown.stderr)
        result = json.loads(shown.stdout)
        # Without the rules, each guest reaches each other guest: this proves that the test can see a frame.
        self.assertEqual(result['before']['attacker > victim'], ['device', 'router', 'undeclared', 'victim', 'vpn-egress'])
        self.assertEqual(result['after'], {
            'attacker > victim': ['router'],
            'attacker > router': ['router'],
            'attacker ipv6': [],
            'attacker as victim, ipv4': [],
            'attacker as victim, mac': [],
            'attacker as victim, arp address': [],
            'attacker as router, arp mac': [],
            'attacker arp': ['router'],
            'undeclared > router': [],
            'device > victim': ['router'],
            'vpn-egress as public web server': ['router'],
            'vpn-egress as victim': [],
            'attacker as public web server': [],
            'vpn-egress ipv6': ['router'],
            'vpn-egress link-local': ['router'],
            'vpn-egress as other ipv6': [],
            # The router answers a victim after the attacker sent a frame with the MAC address of the victim.
            'router > victim': ['victim'],
        })
        self.assertEqual(result['problems'], ['the guest undeclared on vif5.0 has no network: it is not a Platform '
                                              'guest in ' + result['platform'] + ', and its Xen vif has no ip= address'])


def real_bridge():
    """Send frames between network namespaces on one bridge, and print who receives each frame."""
    def attribute(kind, data):
        return struct.pack('HH', 4 + len(data), kind) + data + b'\0' * (-len(data) % 4)

    def veth(port, namespace):
        header = struct.pack('BxHiII', 0, 0, 0, 0, 0)
        peer = header + attribute(3, b'eth0\0') + attribute(28, struct.pack('I', namespace))
        body = header + attribute(3, port.encode() + b'\0') + attribute(18, attribute(1, b'veth') + attribute(2, attribute(1, peer)))
        with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0) as netlink:
            netlink.send(struct.pack('IHHII', 16 + len(body), 16, 0x605, 1, 0) + body)
            error = struct.unpack('i', netlink.recv(4096)[16:20])[0]
        if error:
            raise OSError(-error, 'veth ' + port)

    def command(*argv):
        subprocess.run(argv, check=True, capture_output=True, text=True)

    def mac(value):
        return bytes.fromhex(value.replace(':', ''))

    def frame(source, target, kind, payload):
        return mac(target) + mac(source) + struct.pack('!H', kind) + payload

    def ipv4(source, target):
        return struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(MARK), 0, 0, 64, 253, 0,
                           socket.inet_aton(source), socket.inet_aton(target)) + MARK

    def ipv6(source, target):
        return struct.pack('!IHBB16s16s', 6 << 28, len(MARK), 253, 64, socket.inet_pton(socket.AF_INET6, source),
                           socket.inet_pton(socket.AF_INET6, target)) + MARK

    def arp(source_mac, source, target):
        return struct.pack('!HHBBH6s4s6s4s', 1, 0x800, 6, 4, 2, mac(source_mac), socket.inet_aton(source),
                           b'\0' * 6, socket.inet_aton(target)) + MARK

    MARK = b'klokast-zone-ports-test'
    BROADCAST = 'ff:ff:ff:ff:ff:ff'
    home = os.open('/proc/self/ns/net', os.O_RDONLY)
    sockets = {}
    command('brctl', 'addbr', 'br-dmz')
    command('ip', 'link', 'set', 'br-dmz', 'up')
    for name, port in PORTS.items():
        os.unshare(os.CLONE_NEWNET)
        inside = os.open('/proc/self/ns/net', os.O_RDONLY)
        os.setns(home, os.CLONE_NEWNET)
        veth(port, inside)
        command('brctl', 'addif', 'br-dmz', port)
        command('ip', 'link', 'set', port, 'up')
        os.setns(inside, os.CLONE_NEWNET)
        command('ip', 'link', 'set', 'eth0', 'address', MACS[name])
        command('ip', 'link', 'set', 'eth0', 'up')
        sockets[name] = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
        sockets[name].bind(('eth0', 0))
        sockets[name].setblocking(False)
        os.setns(home, os.CLONE_NEWNET)
    time.sleep(0.5)

    def received(sender, content):
        def drain(name):
            seen = False
            while True:
                try:
                    data, address = sockets[name].recvfrom(2048)
                except BlockingIOError:
                    return seen
                seen = seen or (MARK in data and address[2] != socket.PACKET_OUTGOING)
        for name in sockets:
            drain(name)
        sockets[sender].send(content)
        time.sleep(0.1)
        return sorted(name for name in sockets if name != sender and drain(name))

    M, A = MACS, ADDRESSES
    module = load()
    module.LOCK = Path(tempfile.mkdtemp()) / 'lock'
    module.PLATFORM = module.LOCK.parent / 'zone-ports.json'
    module.PLATFORM.write_text(json.dumps(PLATFORM))
    module.xenstore = xenstore
    to_victim = frame(M['attacker'], BROADCAST, 0x800, ipv4(A['attacker'], A['victim']))
    before = {'attacker > victim': received('attacker', to_victim)}
    module.main(['apply'])
    after = {
        'attacker > victim': received('attacker', to_victim),
        'attacker > router': received('attacker', frame(M['attacker'], M['router'], 0x800, ipv4(A['attacker'], '192.0.2.1'))),
        'attacker ipv6': received('attacker', frame(M['attacker'], BROADCAST, 0x86dd, ipv6('fe80::3', 'ff02::1'))),
        'attacker as victim, ipv4': received('attacker', frame(M['attacker'], M['router'], 0x800, ipv4(A['victim'], '192.0.2.1'))),
        'attacker as victim, mac': received('attacker', frame(M['victim'], M['router'], 0x800, ipv4(A['attacker'], '192.0.2.1'))),
        'attacker as victim, arp address': received('attacker', frame(M['attacker'], BROADCAST, 0x806, arp(M['attacker'], A['victim'], A['router']))),
        'attacker as router, arp mac': received('attacker', frame(M['attacker'], BROADCAST, 0x806, arp(M['router'], A['attacker'], A['victim']))),
        'attacker arp': received('attacker', frame(M['attacker'], BROADCAST, 0x806, arp(M['attacker'], A['attacker'], A['router']))),
        'undeclared > router': received('undeclared', frame(M['undeclared'], M['router'], 0x800, ipv4(A['undeclared'], '192.0.2.1'))),
        'device > victim': received('device', frame(M['device'], BROADCAST, 0x800, ipv4(A['device'], A['victim']))),
        'vpn-egress as public web server': received('vpn-egress', frame(M['vpn-egress'], M['router'], 0x800, ipv4('192.0.2.1', A['router']))),
        'vpn-egress as victim': received('vpn-egress', frame(M['vpn-egress'], M['router'], 0x800, ipv4(A['victim'], A['router']))),
        'attacker as public web server': received('attacker', frame(M['attacker'], M['router'], 0x800, ipv4('192.0.2.1', A['router']))),
        'vpn-egress ipv6': received('vpn-egress', frame(M['vpn-egress'], M['router'], 0x86dd, ipv6('fd09::41', 'fd09::1'))),
        'vpn-egress link-local': received('vpn-egress', frame(M['vpn-egress'], M['router'], 0x86dd, ipv6('fe80::216', 'fd09::1'))),
        'vpn-egress as other ipv6': received('vpn-egress', frame(M['vpn-egress'], M['router'], 0x86dd, ipv6('fd09::42', 'fd09::1'))),
        'router > victim': received('router', frame(M['router'], M['victim'], 0x800, ipv4('192.0.2.1', A['victim']))),
    }
    print(json.dumps({'before': before, 'after': after, 'platform': str(module.PLATFORM),
                      'problems': module.check(module.ports(xenstore(), PLATFORM))}))


if __name__ == '__main__':
    if sys.argv[1:] == ['real-bridge']:
        real_bridge()
    else:
        unittest.main()
