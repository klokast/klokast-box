"""Router selection and acceptance use the shared flow and native evidence."""
import copy
import hashlib
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'lib'))
import vm_router_updates as router
import vm_service_probe
import vm_service_runtime
import vm_service_execution


class RouterUpdates(unittest.TestCase):
    def setUp(self):
        self.contract=dict(kind='klokast.router-retained-state.v1',box='boxa',filesystem_uuid='12345678-1234-1234-1234-123456789abc',
                           accounts=dict(dnsmasq_uid=100,dnsmasq_gid=100,tailscale_gid=101))
        self.before=dict(identity=dict(machine_key='a'*64,machine_id=None,ssh_keys={},duid='b'*64,privacy_secret='c'*64),
                         accounts={'neo':[1000,1000]},router_accounts=self.contract['accounts'],persistent_storage=None)
        files={'etc/dnsmasq.conf':'dhcp-leasefile=/var/lib/misc/dnsmasq.leases\n','etc/nftables.nft':'# policy\n'}
        self.recipe=dict(files=files)
        evidence=dict(kernel_release='test',packages_sha256='d'*64,tailscale_version='1.2.3',
                      tailscale_sha256='e'*64,tailscaled_sha256='f'*64)
        self.state=dict(role='router',new_uuid='candidate',requested_configuration=dict(router_state=self.contract,
                        router_configuration=self.recipe,image_evidence=evidence,before=self.before))
        self.after=dict(self.before,persistent_storage=dict(self.contract,mounted=True),retained_uuid=self.contract['filesystem_uuid'],
            xen_uuid='candidate',kernel='test',packages_sha256='d'*64,tailscale_version='1.2.3',tailscale_sha256='e'*64,
            tailscaled_sha256='f'*64,configuration_files={'etc/nftables.nft':hashlib.sha256(b'# policy\n').hexdigest(),
            'etc/dnsmasq.conf':hashlib.sha256(b'dhcp-leasefile=/srv/retained/dnsmasq/dnsmasq.leases\n').hexdigest()},
            **dict.fromkeys(('kernel_modules','online','firewall','forwarding','wan','service'),True))

    def test_router_selects_native_profile_and_never_podman_probe(self):
        self.assertEqual(vm_service_runtime.profile('router'),'router-alpine-v3')
        import authority_fixture
        # The guardian of a box replaces its router; a box without a guardian cannot replace it.
        self.assertEqual(vm_service_runtime.target(authority_fixture.view('boxa'),'boxb','router'),'running')
        with self.assertRaisesRegex(RuntimeError,'belong to its guardian boxb-ops'):
            vm_service_runtime.target(authority_fixture.view('boxa'),'boxa','router')
        view=authority_fixture.view('boxa',authority_fixture.instance(('boxa',),boxes=('boxa',)))
        with self.assertRaisesRegex(RuntimeError,'boxa has no guardian'):
            vm_service_runtime.target(view,'boxa','router')
        with patch.object(router,'probe',return_value=self.after) as probe:
            self.assertEqual(vm_service_probe.probe('boxa','router'),self.after)
            probe.assert_called_once_with('boxa',repair=False)

    def test_migration_freezes_source_but_reattachment_keeps_the_exact_contract(self):
        source=dict(assignment_sha256='a'*64,generation_sha256='b'*64,topology_sha256='c'*64)
        with patch.object(router,'render',return_value=(self.recipe,{'policy':'frozen'})):
            config,values=router.configuration('boxa',self.before,dict(router_source=source),{})
            self.assertEqual(config['router_source'],source)
            self.assertEqual(config['router_state']['accounts'],self.contract['accounts'])
            config,_=router.configuration('boxa',self.after,dict(assignment={'stage':'complete'}),{})
            self.assertEqual(config['router_state'],self.contract)
            self.assertIsNone(config['router_source'])
            with self.assertRaisesRegex(RuntimeError,'disagree'):router.configuration('boxa',self.after,{}, {})
            with self.assertRaisesRegex(RuntimeError,'legacy source'):router.configuration('boxa',self.before,{}, {})

    def test_router_acceptance_preserves_absence_and_checks_native_image(self):
        checks=vm_service_probe.verify(self.before,self.after,self.state)
        self.assertTrue(checks['retained_state']);self.assertNotIn('workloads_unchanged',checks)
        for change in ({'retained_uuid':None},{'tailscaled_sha256':'other'},{'wan':False},
                       {'identity':dict(self.before['identity'],machine_id='new')},
                       {'configuration_files':dict(self.after['configuration_files'],**{'etc/nftables.nft':'other'})}):
            with self.subTest(change=change),self.assertRaises(RuntimeError):
                vm_service_probe.verify(self.before,dict(self.after,**change),self.state)

    def test_failed_router_network_verification_cannot_submit_acceptance(self):
        state=dict(self.state,journal={'stage':'booted'},reboot_verification={'status':'complete'})
        variables=dict(service_configuration=state['requested_configuration'],service_receipt={},router_verification={})
        with patch.object(vm_service_runtime,'step',return_value=state) as step, \
             patch.object(vm_service_runtime,'wait_probe',return_value=self.after), \
             patch.object(vm_service_runtime,'authority',return_value='running'), \
             patch.object(router,'verify_network',side_effect=RuntimeError('router policy failed')):
            with self.assertRaisesRegex(RuntimeError,'router policy failed.*--resume'):
                vm_service_execution.finish('boxa','router',Path('/frozen'),variables,{},'a'*24,'b'*24,'c'*64)
        self.assertEqual([c.args[2] for c in step.call_args_list],['prepare','advance'])



class GuardianPath(unittest.TestCase):
    """Each step of a router replacement requires the guardian; initial provisioning keeps the owner."""
    ROOT = Path(__file__).resolve().parents[2]

    def test_the_dom0_step_requires_the_guardian_for_each_guarded_vm(self):
        import platform_source
        playbook = (self.ROOT/'ansible/playbooks/74-vm-service-update.yml').read_text()
        guarded = [role for role in platform_source.GUARDED_ROLES if role != 'dom0']
        expected = "guardians if service_role in " + repr(guarded) + " else"
        self.assertEqual(playbook.count(expected), 2)
        self.assertIn("name: router-update-recovery\n      vars:\n        router_controller_authority: guardian", playbook)

    def test_shared_router_roles_select_the_authority_of_their_caller(self):
        expected = ("\"{{ '--require-guardian' if router_controller_authority | default('owner') == 'guardian' "
                    "else '--require-box' }}\"")
        for name in ('router/tasks/candidate-render.yml', 'router-update-recovery/tasks/main.yml'):
            with self.subTest(name=name):
                self.assertIn(expected, (self.ROOT/'ansible/roles'/name).read_text())
        source = (self.ROOT/'ansible/lib/vm_router_updates.py').read_text()
        self.assertIn("router_controller_authority='guardian'", source)
        self.assertNotIn('router_controller_authority', (self.ROOT/'ansible/bin/provision-router').read_text())


class ClearProbeErrors(unittest.TestCase):
    """A failed router health check names the command and keeps its native output."""

    def run_gateway_check(self, flags, *, refuse=False):
        import struct, types
        sent = []
        class UDP:
            def __enter__(self): return self
            def __exit__(self, *error): return False
            def settimeout(self, value): pass
            def sendto(self, data, address): sent.append((data, address))
            def recv(self, size): return struct.pack('>HHHHHH', 0x6b6b, flags, 1, 1, 0, 0)
        class Connection:
            def close(self): sent.append('closed')
        def connect(address, timeout):
            if refuse: raise ConnectionRefusedError(111, 'Connection refused')
            sent.append(address)
            return Connection()
        fake = types.SimpleNamespace(AF_INET=2, SOCK_DGRAM=2, socket=lambda *args: UDP(), create_connection=connect)
        with patch.dict(sys.modules, socket=fake), patch.object(sys, 'argv', ['-', '192.168.200.41', '7892']):
            exec(router.GATEWAY_CHECK, {})
        return sent

    def test_a_redirecting_router_needs_a_gateway_that_serves_the_live_router(self):
        sent = self.run_gateway_check(0x8180)
        self.assertEqual(sent[0][1], ('192.168.200.41', 53))
        self.assertIn(b'\x04pkgs\x09tailscale\x03com\x00', sent[0][0])
        self.assertEqual(sent[1:], [('192.168.200.41', 7892), 'closed'])
        with self.assertRaisesRegex(SystemExit, 'answered pkgs.tailscale.com with DNS rcode 2 and 1 records'):
            self.run_gateway_check(0x8182)
        with self.assertRaisesRegex(SystemExit, r'192.168.200.41:7892 failed: \[Errno 111\] Connection refused'):
            self.run_gateway_check(0x8180, refuse=True)

    def test_the_router_build_refuses_a_gateway_that_is_not_ready(self):
        import subprocess
        import vpn_routing_runtime
        redirect = {'gateway': '192.168.200.41'}
        with patch.object(vpn_routing_runtime, 'remote', return_value={'state': 'booted'}), \
                patch.object(router.subprocess, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'boxa-vpn-egress is in state booted on boxa-dom0'):
                router.require_gateway('boxa', redirect)
        run.assert_not_called()
        failed = subprocess.CompletedProcess([], 1, '', 'DNS query for pkgs.tailscale.com to gateway 192.168.200.41:53 failed: timed out\n')
        with patch.object(vpn_routing_runtime, 'remote', return_value={'state': 'ready'}), \
                patch.object(router.subprocess, 'run', return_value=failed) as run:
            with self.assertRaisesRegex(RuntimeError, r'boxa-router cannot use boxa-vpn-egress \(exit status 1: DNS query .* timed out\); '
                                        'run platform-vpn-egress configure --box boxa'):
                router.require_gateway('boxa', redirect)
        self.assertEqual(run.call_args.args[0], ['tailscale', 'ssh', 'neo@boxa-router', 'python3', '-', '192.168.200.41', '7892'])
        self.assertEqual(run.call_args.kwargs['input'], router.GATEWAY_CHECK)
        with patch.object(vpn_routing_runtime, 'remote', return_value={'state': 'complete'}), \
                patch.object(router.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')):
            router.require_gateway('boxa', redirect)

    def test_the_router_probe_names_the_command_and_its_output(self):
        source = router.PROBE.split('def run(argv):', 1)[1].split('def sha(path):', 1)[0]
        namespace = {}
        exec('import subprocess\ndef run(argv):' + source, namespace)
        with self.assertRaisesRegex(RuntimeError, r'router probe failed: sh -c .* exited 3: unknown interface eth6'):
            namespace['run'](['sh', '-c', 'echo "unknown interface eth6" >&2; exit 3'])

    def test_the_health_wait_keeps_the_last_probe_error(self):
        cause = RuntimeError('router probe failed: rc-service dnsmasq status exited 3:  * status: crashed')
        clock = iter([0, 400])
        with patch.object(vm_service_probe, 'probe', side_effect=cause), \
                patch.object(vm_service_runtime.time, 'monotonic', side_effect=lambda: next(clock)), \
                patch.object(vm_service_runtime.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'within five minutes: router probe failed: rc-service dnsmasq'):
                vm_service_runtime.wait_probe('boxa', 'router')

if __name__=='__main__':unittest.main()
