"""New WAN leases after a change of the upstream LAN: doc/architecture.md#wan-uplink-change."""
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'ansible/roles/dom0-wan-uplink'
DOWN = ('2: eth0: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500 qdisc mq master br-wan state DOWN '
        'mode DEFAULT group default qlen 1000\\    link/ether a8:b8:e0:03:ea:03 brd ff:ff:ff:ff:ff:ff\n')
UP = ('2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq master br-wan state UP '
      'mode DEFAULT group default qlen 1000\\    link/ether a8:b8:e0:03:ea:03 brd ff:ff:ff:ff:ff:ff\n')
VIF_DOWN = '9: vif46.0: <BROADCAST,MULTICAST> mtu 1500 qdisc noop master br-wan state DOWN mode DEFAULT\n'
ACCEPTED = {'managed': True, 'selection': 'accepted', 'stage': 'complete', 'runtime': 'running',
            'configuration_drift': False, 'autostart_drift': False, 'role': 'router'}


def load_helper():
    loader = importlib.machinery.SourceFileLoader('wan_uplink', str(ROLE / 'files/klokast-wan-uplink'))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader('wan_uplink', loader))
    writes, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = writes
    return module


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.m = load_helper()
        for name in ('net', 'run', 'proc'):
            (self.root / name).mkdir()
        self.m.NET, self.m.PIDS, self.m.PROC = self.root / 'net', self.root / 'run', self.root / 'proc'
        self.m.STATE = self.root / 'run/klokast-wan-network'
        bridge = self.m.NET / 'br-wan/brif'
        bridge.mkdir(parents=True)
        for port in ('eth0', 'vif46.0'):
            (bridge / port).mkdir()
        self.output = io.StringIO()
        stdout = patch('sys.stdout', self.output)
        stdout.start()
        self.addCleanup(stdout.stop)

    def udhcpc(self, pid='3638', name='udhcpc'):
        (self.m.PIDS / 'udhcpc.br-wan.pid').write_text(pid + '\n')
        (self.m.PROC / pid).mkdir()
        (self.m.PROC / pid / 'comm').write_text(name + '\n')


class CarrierTest(Fixture):
    def test_reads_lower_up_of_the_port_only(self):
        self.assertTrue(self.m.carrier(UP, 'eth0'))
        self.assertFalse(self.m.carrier(DOWN, 'eth0'))
        self.assertIsNone(self.m.carrier(VIF_DOWN, 'eth0'))
        self.assertIsNone(self.m.carrier('Deleted ' + UP, 'eth0'))

    def test_uplink_is_the_one_port_that_is_not_a_guest(self):
        self.assertEqual(self.m.uplink('br-wan'), 'eth0')
        (self.m.NET / 'br-wan/brif/eth1').mkdir()
        with self.assertRaisesRegex(self.m.Failure, r"exactly one physical port, not \['eth0', 'eth1'\]"):
            self.m.uplink('br-wan')
        with self.assertRaisesRegex(self.m.Failure, 'cannot read the ports of br-missing: .*No such file'):
            self.m.uplink('br-missing')


class WatchTest(Fixture):
    def watch(self, initial, lines, stopped=0, error=''):
        class Monitor:
            def __init__(self, argv, **kwargs):
                assert argv == ['/sbin/ip', '-o', 'monitor', 'link']
                self.stdout, self.stderr = iter(lines), io.StringIO(error)

            def wait(self):
                return stopped
        renewals = []
        with patch.object(self.m.subprocess, 'Popen', Monitor), \
                patch.object(self.m, 'run', return_value=initial), \
                patch.object(self.m, 'renew', side_effect=renewals.append):
            with self.assertRaises(self.m.Failure) as caught:
                self.m.watch('br-wan')
        return renewals, str(caught.exception)

    def test_renews_only_when_the_carrier_comes_back(self):
        renewals, error = self.watch(UP, [UP, VIF_DOWN, DOWN, DOWN, UP, UP, DOWN, UP], 1, 'monitor ended')
        self.assertEqual(renewals, ['br-wan', 'br-wan'])
        self.assertEqual(error, 'ip monitor link stopped with exit code 1: monitor ended')
        self.assertIn('watching the carrier of eth0 on br-wan: up', self.output.getvalue())
        self.assertIn('eth0 lost its carrier', self.output.getvalue())

    def test_a_port_without_carrier_at_start_renews_at_the_first_carrier(self):
        renewals, _ = self.watch(DOWN, [UP])
        self.assertEqual(renewals, ['br-wan'])

    def test_refuses_a_link_report_without_the_port(self):
        renewals, error = self.watch(VIF_DOWN, [UP])
        self.assertEqual((renewals, error), ([], 'ip link show did not report eth0'))


class RenewTest(Fixture):
    def test_releases_then_discovers(self):
        self.udhcpc()
        with patch.object(self.m.os, 'kill') as kill:
            self.m.renew('br-wan')
        self.assertEqual([c.args for c in kill.call_args_list], [(3638, signal.SIGUSR2), (3638, signal.SIGUSR1)])

    def test_refuses_a_pid_file_of_another_process(self):
        self.udhcpc(name='sh')
        with patch.object(self.m.os, 'kill') as kill, \
                self.assertRaisesRegex(self.m.Failure, "names process '3638', which is not udhcpc"):
            self.m.renew('br-wan')
        kill.assert_not_called()

    def test_names_a_missing_pid_file(self):
        with self.assertRaisesRegex(self.m.Failure, 'cannot find the DHCP client of br-wan: .*udhcpc.br-wan.pid'):
            self.m.renew('br-wan')


class BoundTest(Fixture):
    def lease(self, router='192.168.8.1', serverid='192.168.8.1', subnet='255.255.255.0'):
        return {'interface': 'br-wan', 'router': router, 'serverid': serverid, 'subnet': subnet, 'ip': '192.168.8.110'}

    def test_restarts_the_router_only_on_another_network(self):
        with patch.object(self.m, 'restart_router') as restart:
            self.m.bound('br-wan', self.lease())
            self.m.bound('br-wan', dict(self.lease(), ip='192.168.8.111'))
            restart.assert_not_called()
            self.m.bound('br-wan', self.lease('192.168.3.1', '192.168.3.1'))
            restart.assert_called_once_with()
        self.assertEqual(json.loads(self.m.STATE.read_text())['router'], '192.168.3.1')
        self.assertEqual(self.m.STATE.stat().st_mode & 0o777, 0o600)
        self.assertIn('first lease of this boot on br-wan', self.output.getvalue())
        self.assertIn('the lease of br-wan moved from', self.output.getvalue())

    def test_refuses_another_interface(self):
        with self.assertRaisesRegex(self.m.Failure, "interface 'eth0', not br-wan"):
            self.m.bound('br-wan', dict(self.lease(), interface='eth0'))
        self.assertFalse(self.m.STATE.exists())

    def test_restarts_an_accepted_running_router(self):
        calls = []

        def run(argv, timeout):
            calls.append(argv)
            return json.dumps(ACCEPTED) if 'assignment-status' in argv else ''
        with patch.object(self.m, 'run', side_effect=run):
            self.m.restart_router()
        self.assertEqual(calls, [['/usr/local/sbin/vm-update-transaction', 'assignment-status', '--role', 'router'],
                                 ['/usr/sbin/xl', 'reboot', 'router']])

    def test_keeps_a_router_that_is_not_accepted_and_running(self):
        for change in ({'stage': 'booted'}, {'selection': 'new'}, {'runtime': 'stopped'},
                       {'configuration_drift': True}, {'managed': False}):
            calls = []

            def run(argv, timeout):
                calls.append(argv)
                return json.dumps(dict(ACCEPTED, **change))
            with self.subTest(change=change), patch.object(self.m, 'run', side_effect=run):
                with self.assertRaisesRegex(self.m.Failure, 'keeps its old WAN lease: ' + str(change).replace('{', r'\{')):
                    self.m.restart_router()
                self.assertEqual(len(calls), 1)

    def test_names_a_status_that_is_not_json(self):
        with patch.object(self.m, 'run', return_value='Refused: budget'), \
                self.assertRaisesRegex(self.m.Failure, 'not JSON: .*: Refused: budget'):
            self.m.restart_router()

    def test_run_keeps_the_native_error(self):
        with self.assertRaisesRegex(self.m.Failure, r'sh -c echo no >&2; exit 3 failed with exit code 3: no'):
            self.m.run(['sh', '-c', 'echo no >&2; exit 3'], 10)

    def test_main_reports_the_failure_and_its_mode(self):
        stderr = io.StringIO()
        with patch('sys.stderr', stderr), patch.dict(os.environ, {'interface': 'eth0'}):
            self.assertEqual(self.m.main(['x', 'bound', 'br-wan']), 1)
            self.assertEqual(self.m.main(['x', 'bound', 'eth0']), 2)
        self.assertIn("error: bound br-wan: udhcpc reported interface 'eth0', not br-wan", stderr.getvalue())


class InstallationTest(unittest.TestCase):
    def test_role_persists_and_verifies_all_files(self):
        tasks = (ROLE / 'tasks/main.yml').read_text()
        loop = next(t for t in yaml.safe_load(tasks) if t['name'] == 'Include the WAN uplink files in diskless persistence')
        files = ['usr/local/sbin/klokast-wan-uplink', 'etc/init.d/klokast-wan-uplink',
                 'etc/udhcpc/post-bound/klokast-wan-network']
        self.assertEqual(loop['loop'], files)
        for path in files + ['etc/runlevels/default/klokast-wan-uplink']:
            self.assertIn(f'$0 == "{path}"', tasks)
        self.assertIn('dom0-persist.yml', tasks)
        self.assertTrue(os.access(ROLE / 'files/klokast-wan-uplink', os.X_OK))

    def test_service_runs_once_and_logs_its_errors(self):
        service = (ROLE / 'templates/klokast-wan-uplink.openrc.j2').read_text()
        self.assertIn('command_args="watch {{ dom0_wan_bridge_name }}"', service)
        self.assertIn('error_logger="logger -t klokast-wan-uplink -p daemon.err"', service)
        self.assertNotIn('supervise', service)
        self.assertNotIn('respawn', service)

    def test_hook_acts_only_for_the_wan_bridge(self):
        hook = (ROLE / 'templates/klokast-wan-network.j2').read_text()
        self.assertIn('[ "$interface" = "{{ dom0_wan_bridge_name }}" ] || exit 0', hook)
        self.assertIn('klokast-wan-uplink bound "$interface" 2>&1 | logger -t klokast-wan-uplink', hook)

    def test_provisioning_and_existing_hosts_install_the_role(self):
        bridges = yaml.safe_load((ROOT / 'ansible/playbooks/26-dom0-network-bridges.yml').read_text())[0]['tasks']
        task = next(t for t in bridges if t.get('ansible.builtin.import_role', {}).get('name') == 'dom0-wan-uplink')
        self.assertEqual(task['vars'], {'dom0_wan_uplink_start': False})
        play = yaml.safe_load((ROOT / 'ansible/playbooks/74-dom0-wan-uplink.yml').read_text())[0]
        self.assertEqual(play['roles'], ['dom0-wan-uplink'])
        self.assertIn('--require-box', play['pre_tasks'][0]['ansible.builtin.command'])

    def test_dom0_health_requires_the_watcher(self):
        health = (ROOT / 'ansible/roles/dom0-health-verification/files/dom0_health.py').read_text()
        self.assertIn('"/etc/udhcpc/post-bound/klokast-wan-network"', health)
        self.assertIn('capture(["rc-service", "klokast-wan-uplink", "status"])', health)


class RouterNameTest(unittest.TestCase):
    def test_router_sends_its_system_name(self):
        lines = (ROOT / 'ansible/roles/router/templates/dhcpcd.conf.j2').read_text().splitlines()
        self.assertIn('hostname', lines)

    def test_ops_has_no_wan_port(self):
        specs = yaml.safe_load((ROOT / 'ansible/inventory-policy/group_vars/vm_dom0.yml').read_text())
        self.assertEqual([v['bridge'] for v in specs['node_xen_guest_specs']['ops']['vifs']],
                         ['{{ platform_control_zones.ops.bridge }}'])


if __name__ == '__main__':
    unittest.main()
