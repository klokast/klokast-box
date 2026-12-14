"""Controller SSH to Tailnet hosts: network-map host keys, the same-box hop and path checks."""
import base64
from importlib.machinery import SourceFileLoader
import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / 'ansible/bin/platform-known-hosts'
POLICY = ROOT / 'ansible/inventory-policy/group_vars'
ED25519 = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl'


def rsa_key(bits):
    """An ssh-rsa public key line in wire format with a modulus of exactly this size."""
    def string(value):
        return len(value).to_bytes(4, 'big') + value
    modulus = (1 << (bits - 1)) | 1
    blob = string(b'ssh-rsa') + string((65537).to_bytes(3, 'big')) + string(b'\0' + modulus.to_bytes(bits // 8, 'big'))
    return 'ssh-rsa ' + base64.b64encode(blob).decode()


RSA = rsa_key(3072)
STATUS = {
    'MagicDNSSuffix': 'tail.ts.net',
    'Self': {'DNSName': 'boxb-ops.tail.ts.net.', 'TailscaleIPs': ['100.64.0.1']},
    'Peer': {
        'a': {'DNSName': 'boxa-air.tail.ts.net.', 'TailscaleIPs': ['100.64.0.2', 'fd7a::2'],
              'sshHostKeys': [ED25519, RSA + '\n'], 'Online': True},
        'b': {'DNSName': 'boxa-print.tail.ts.net.', 'TailscaleIPs': ['100.64.0.3'], 'Online': True},
        'c': {'DNSName': 'boxa-app.tail.ts.net.', 'TailscaleIPs': ['100.64.0.4'],
              'sshHostKeys': [ED25519, 'ssh-rsa AAAA AAAA'], 'Online': True},
        'd': {'DNSName': 'other.example.ts.net.', 'TailscaleIPs': ['100.64.0.5'],
              'sshHostKeys': [RSA], 'Online': True},
        'e': {'DNSName': 'boxa-dom0.tail.ts.net.', 'TailscaleIPs': ['100.64.0.6'],
              'sshHostKeys': [ED25519, rsa_key(2048)], 'Online': True},
        'f': {'DNSName': 'boxa-vpn-egress.tail.ts.net.', 'TailscaleIPs': ['100.64.0.7'],
              'sshHostKeys': [ED25519], 'Online': False},
    },
}


def load(path, name):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class KnownHostsCommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='known-hosts-test-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        (self.directory / 'status.json').write_text(json.dumps(STATUS))
        stub = self.directory / 'tailscale'
        stub.write_text('#!/bin/sh\n[ "$*" = "status --json" ] || exit 9\n'
                        'cat "$TEST_STATUS"\nexit "${TEST_STATUS_RC:-0}"\n')
        stub.chmod(0o755)
        self.env = {**os.environ, 'PATH': str(self.directory) + os.pathsep + os.environ['PATH'],
                    'TEST_STATUS': str(self.directory / 'status.json')}

    def run_helper(self, *args, **env):
        return subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True,
                              env={**self.env, **env}, check=False)

    def test_prints_only_the_published_rsa_key_under_the_requested_name(self):
        for name in ('boxa-air.tail.ts.net', 'boxa-air.tail.ts.net.', 'boxa-air', 'BOXA-AIR', '100.64.0.2'):
            with self.subTest(name=name):
                result = self.run_helper(name)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [name + ' ' + RSA])

    def test_reads_the_rsa_modulus_size_from_the_wire_format(self):
        helper = load(HELPER, 'platform_known_hosts')
        for bits in (2048, 3072, 4096):
            self.assertEqual(helper.rsa_bits(rsa_key(bits)), bits)
        for line in (ED25519, 'ssh-rsa AAAA', RSA + ' comment', RSA[:-8], 'ssh-rsa ' + base64.b64encode(
                b'\0\0\0\x07ssh-rsa\0\0\0\x01\x03').decode()):
            self.assertIsNone(helper.rsa_bits(line), line[:40])

    def test_refuses_names_that_do_not_select_one_key_holder(self):
        cases = {'boxa-print': 'publishes no SSH host key', 'nosuch': 'matches 0 peers',
                 'boxb-ops': 'is this machine', '100.64.0.1': 'is this machine',
                 'boxa-app': 'unsupported format', 'other': 'matches 0 peers',
                 'boxa-dom0': 'publishes a 2048-bit RSA SSH host key',
                 'boxa-vpn-egress': 'publishes 0 RSA SSH host keys',
                 '-oProxyCommand=x': 'usage', 'a b': 'not a Tailnet host name', '--check-all': 'usage'}
        for name, message in cases.items():
            with self.subTest(name=name):
                result = self.run_helper(name)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertIn(message, result.stderr)

    def test_a_failed_status_read_prints_no_key(self):
        for args in (['boxa-air'], ['--check']):
            with self.subTest(args=args):
                (self.directory / 'status.json').write_text(json.dumps(STATUS))
                result = self.run_helper(*args, TEST_STATUS_RC='1')
                self.assertEqual((result.returncode, result.stdout), (1, ''))
                self.assertIn('tailscale status failed', result.stderr)
                (self.directory / 'status.json').write_text('not json')
                result = self.run_helper(*args)
                self.assertEqual((result.returncode, result.stdout), (1, ''))
                self.assertIn('not valid JSON status', result.stderr)

    def test_check_names_each_ssh_peer_without_a_usable_rsa_key(self):
        result = self.run_helper('--check')
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        lines = result.stderr.splitlines()
        self.assertEqual([line.split()[1] for line in lines],
                         ['boxa-app.tail.ts.net', 'boxa-dom0.tail.ts.net', 'boxa-vpn-egress.tail.ts.net'])
        self.assertIn('2048-bit RSA SSH host key', lines[1])
        self.assertIn('doc/cryptography.md#rollout', lines[1])
        status = {**STATUS, 'Peer': {key: STATUS['Peer'][key] for key in ('a', 'b', 'd')}}
        (self.directory / 'status.json').write_text(json.dumps(status))
        result = self.run_helper('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('each Tailscale SSH peer publishes one RSA host key of 3072 bits or more', result.stdout)


class InventoryTransportTests(unittest.TestCase):
    def setUp(self):
        self.all = yaml.safe_load((POLICY / 'all.yml').read_text())
        self.environment = jinja2.Environment()

    def render(self, *, hop, node='boxa', controller='boxb-ops', groups=None):
        host_keys = self.environment.from_string(self.all['platform_tailnet_host_key_args']).render()
        return self.environment.from_string(self.all['ansible_ssh_common_args']).render(
            platform_tailnet_host_key_args=host_keys, platform_same_box_hop=hop, node_name=node,
            platform_controller_hostname=controller, platform_magicdns_suffix='tail.ts.net',
            groups={'ops': ['boxa-ops', 'boxb-ops']} if groups is None else groups,
            lookup=lambda *args: 'unused')

    def test_every_connection_checks_the_network_map_without_recorded_keys(self):
        arguments = shlex.split(self.render(hop=False))
        self.assertEqual(arguments, ['-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
                                     '-o', 'UserKnownHostsFile=/dev/null', '-o', 'GlobalKnownHostsFile=/dev/null',
                                     '-o', 'KnownHostsCommand=/usr/local/bin/platform-known-hosts %H'])

    def test_remote_guest_uses_the_same_box_ops_with_the_same_host_key_rule(self):
        arguments = shlex.split(self.render(hop=True))
        proxy = arguments[arguments.index('-o', 9) + 1]
        self.assertTrue(proxy.startswith('ProxyCommand=ssh '))
        inner = shlex.split(proxy[len('ProxyCommand='):])
        self.assertIn('KnownHostsCommand=/usr/local/bin/platform-known-hosts %%H', inner)
        self.assertIn('StrictHostKeyChecking=yes', inner)
        self.assertEqual(inner[-4:], ['smith', '-W', '[%h]:%p', 'boxa-ops.tail.ts.net'])
        self.assertNotIn('accept-new', proxy)

    def test_no_hop_on_the_same_box_for_public_hosts_or_without_ops(self):
        for case in ({'hop': True, 'controller': 'boxa-ops'}, {'hop': False},
                     {'hop': True, 'groups': {'ops': ['boxb-ops']}}, {'hop': True, 'groups': {}}):
            with self.subTest(case=case):
                self.assertNotIn('ProxyCommand', self.render(**case))

    def test_guest_groups_and_checks_share_one_hop_list(self):
        groups = {'air': 'air', 'vpn_egress': 'vpn-egress'}
        self.assertIs(self.all['platform_same_box_hop'], False)
        for path in POLICY.glob('*.yml'):
            if path.stem != 'all':
                expected = True if path.stem in groups else None
                self.assertIs(yaml.safe_load(path.read_text()).get('platform_same_box_hop'), expected, path.name)
        paths = load(ROOT / 'ansible/bin/platform-tailnet-paths', 'tailnet_paths')
        self.assertEqual(set(paths.GUESTS), set(groups.values()))

    def test_steady_state_wrappers_do_not_trust_on_first_use(self):
        for name in ('ansible/inventory-policy/group_vars/all.yml', 'ansible/inventory-policy/group_vars/vpn_egress.yml',
                     'ansible/bin/converge-ops-controller', 'ansible/bin/converge-ops-airunner',
                     'ansible/bin/archive-codex-sessions', 'ansible/bin/overlay-ipv6-ops',
                     'ansible/bin/overlay-ipv6-router', 'ansible/lib/platform_resource_runtime.py'):
            with self.subTest(name=name):
                self.assertNotIn('accept-new', (ROOT / name).read_text())


class PathCheckTests(unittest.TestCase):
    def setUp(self):
        self.paths = load(ROOT / 'ansible/bin/platform-tailnet-paths', 'tailnet_paths')
        self.status = {'Peer': {
            name: {'DNSName': name + '.tail.ts.net.', 'Online': name != 'boxa-vpn-egress'}
            for name in ('boxa-dom0', 'boxa-router', 'boxa-ops', 'boxa-air', 'boxa-vpn-egress', 'boxa-print', 'boxc-dom0')}}

    def test_classify_reads_the_last_reply(self):
        derp = 'pong from x (100.1.2.3) via DERP(nue) in 224ms'
        self.assertEqual(self.paths.classify(0, 'pong from x (100.1.2.3) via [2408::1]:41641 in 236ms'),
                         ('not-via-DERP', '[2408::1]:41641 236ms'))
        self.assertEqual(self.paths.classify(0, 'pong from x (100.1.2.3) via 192.168.1.39:41641 in 1ms')[0],
                         'not-via-DERP')
        # A Tailscale peer relay is a Klokast machine, not a DERP server.
        relay = 'pong from x (100.1.2.3) via peer-relay(198.51.100.7:41641:vni:3) in 240ms'
        self.assertEqual(self.paths.classify(1, relay + '\ndirect connection not established')[0], 'not-via-DERP')
        self.assertEqual(self.paths.classify(1, derp + '\n' + derp + '\ndirect connection not established'),
                         ('via-DERP', 'DERP(nue) 224ms'))
        self.assertEqual(self.paths.classify(0, derp + '\npong from x (100.1.2.3) via [2408::1]:41641 in 236ms')[0],
                         'not-via-DERP')
        self.assertEqual(self.paths.classify(1, 'no matching peer'), ('failed', 'no matching peer'))
        self.assertEqual(self.paths.classify(1, ''), ('failed', 'tailscale ping exit status 1'))

    def test_hop_script_sends_the_last_reply(self):
        with tempfile.TemporaryDirectory() as temporary:
            stub = Path(temporary) / 'tailscale'
            stub.write_text('#!/bin/sh\n'
                            'case "$*" in *boxa-air*) ;; *) echo "no matching peer"; exit 1 ;; esac\n'
                            'echo "pong from x (100.1.2.3) via DERP(nue) in 224ms"\n'
                            'echo "pong from x (100.1.2.3) via peer-relay(198.51.100.7:41641:vni:3) in 240ms"\n'
                            'echo "direct connection not established"; exit 1\n')
            stub.chmod(0o755)
            rows = subprocess.run(['sh', '-s', '--', 'boxa-air', 'boxa-gone'], input=self.paths.PING_SCRIPT,
                                  capture_output=True, text=True, check=True,
                                  env={'PATH': temporary + ':/usr/bin:/bin'}).stdout.splitlines()
        self.assertEqual(rows, ['boxa-air\t1\tpong from x (100.1.2.3) via peer-relay(198.51.100.7:41641:vni:3) in 240ms',
                                'boxa-gone\t1\tno matching peer'])

    def run_check(self, controller, local, remote):
        status = subprocess.CompletedProcess([], 0, json.dumps(self.status), '')
        def run(argv, **kwargs):
            if argv[:2] == ['tailscale', 'status']:
                return status
            if argv[:2] == ['tailscale', 'ssh']:
                self.remote_argv = argv
                rows = ''.join(f'{host}\t{rc}\t{line}\n' for host, (rc, line) in remote.items())
                return subprocess.CompletedProcess(argv, 0, rows, '')
            rc, line = local[argv[-1]]
            return subprocess.CompletedProcess(argv, rc, 'pong\n' + line + '\n', '')
        with patch.object(self.paths.socket, 'gethostname', return_value=controller), \
                patch.object(self.paths.subprocess, 'run', side_effect=run):
            return {item['host']: item for item in self.paths.check('boxa')}

    def test_remote_controller_checks_guests_from_their_ops(self):
        reply = (0, 'pong from x (100.1.2.3) via [2408::1]:41641 in 200ms')
        results = self.run_check('boxb-ops', {'boxa-dom0': reply, 'boxa-router': reply, 'boxa-ops': reply},
                                 {'boxa-air': (1, 'pong from x (100.1.2.3) via DERP(nue) in 224ms')})
        self.assertEqual(self.remote_argv[:5], ['tailscale', 'ssh', 'smith@boxa-ops', 'sh', '-s'])
        self.assertEqual(self.remote_argv[-1], 'boxa-air')
        self.assertEqual((results['boxa-air']['from'], results['boxa-air']['path']), ('boxa-ops', 'via-DERP'))
        self.assertEqual(results['boxa-vpn-egress']['path'], 'offline')
        self.assertEqual({results[h]['path'] for h in ('boxa-dom0', 'boxa-router', 'boxa-ops')}, {'not-via-DERP'})
        self.assertNotIn('boxa-print', results)
        self.assertNotIn('boxc-dom0', results)

    def test_same_box_controller_checks_guests_without_a_hop(self):
        reply = (0, 'pong from x (100.1.2.3) via 192.168.1.39:41641 in 1ms')
        self.status['Peer'].pop('boxa-ops')
        results = self.run_check('boxa-ops', {h: reply for h in ('boxa-dom0', 'boxa-router', 'boxa-air')}, {})
        self.assertEqual(results['boxa-air']['from'], 'boxa-ops')
        self.assertEqual(results['boxa-air']['path'], 'not-via-DERP')
        self.assertFalse(hasattr(self, 'remote_argv'))

    def test_an_offline_hop_fails_its_guests(self):
        self.status['Peer']['boxa-ops']['Online'] = False
        reply = (0, 'pong from x (100.1.2.3) via [2408::1]:41641 in 200ms')
        results = self.run_check('boxb-ops', {'boxa-dom0': reply, 'boxa-router': reply}, {})
        self.assertEqual(results['boxa-air']['path'], 'failed')
        self.assertIn('hop is unavailable', results['boxa-air']['detail'])

    def test_exit_status_reports_problems(self):
        with patch.object(self.paths, 'check', return_value=[{'host': 'boxa-air', 'from': 'boxa-ops',
                                                               'path': 'via-DERP', 'detail': 'x'}]):
            self.assertEqual(self.paths.main(['--box', 'boxa']), 1)
        with patch.object(self.paths, 'check', return_value=[{'host': 'boxa-air', 'from': 'boxa-ops',
                                                               'path': 'not-via-DERP', 'detail': 'x'}]):
            self.assertEqual(self.paths.main(['--box', 'boxa']), 0)
        self.assertEqual(self.paths.main(['--box', 'Box_A']), 2)


if __name__ == '__main__':
    unittest.main()
