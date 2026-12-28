"""Runner images must qualify without a server or bootstrap SSH dependency."""
import json
from pathlib import Path
import tempfile
import tarfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_infrastructure_guest import load, ROOT
import infrastructure_images
import vm_control_configuration
import vm_template_inputs

SOURCE={'repository':'https://github.com/klokast/klokast-air','commit':'a'*40}


class RunnerImageTests(unittest.TestCase):
    def setUp(self):
        # The controller reads the pin from its validated Instance.
        patcher=patch.object(infrastructure_images,'runner_source',return_value=SOURCE);patcher.start();self.addCleanup(patcher.stop)

    def test_air_capsule_contains_enrollment_code_and_rendered_firewall(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary)
            (directory/'inputs.json').write_text(json.dumps({'keys':{},'packages':[], 'codex':{'file':'codex.tar.gz'},
                                                             'air_root':{'source':SOURCE,'sha512':'checked by verify_inputs'}}))
            (directory/'codex.tar.gz').write_bytes(b'synthetic Codex archive')
            frozen={'etc/motd':{'content':'frozen\n','mode':0o644}}
            (directory/'air-root.json').write_text(json.dumps(frozen))
            job=ROOT/'ansible/roles/vm-template-builder/files/vm-template-build-guest'
            output=directory/'capsule.tar'
            with patch.object(vm_template_inputs,'verify_inputs'):
                vm_template_inputs.capsule(directory,output,job,job,expected_profile='air-alpine-v1')
            with tarfile.open(output) as archive:
                for name in ('guest_enrollment.py','guest-enrollment.openrc','air-firewall.nft'):
                    self.assertIn(name,archive.getnames())
                firewall=archive.extractfile('air-firewall.nft').read().decode()
                self.assertEqual(firewall,vm_template_inputs.air_firewall(ROOT))
                # The capsule carries the root files that the inputs froze; it reads no source again.
                self.assertEqual(json.loads(archive.extractfile('air-root.json').read()),frozen)

    def test_a_capsule_of_inputs_without_frozen_root_files_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary)
            (directory/'inputs.json').write_text(json.dumps({'keys':{},'packages':[],'codex':{'file':'codex.tar.gz'}}))
            job=ROOT/'ansible/roles/vm-template-builder/files/vm-template-build-guest'
            with patch.object(vm_template_inputs,'verify_inputs'), \
                    self.assertRaisesRegex(vm_template_inputs.UpdateError,'no frozen root files'):
                vm_template_inputs.capsule(directory,directory/'capsule.tar',job,job,expected_profile='air-alpine-v1')

    def test_runner_configuration_does_not_read_controller_ssh_credentials(self):
        view={'registry':{'boxes':{'boxa':{'bootstrap_dns':['1.1.1.1','8.8.8.8']}}}}
        with patch.object(vm_control_configuration.Path,'home',side_effect=AssertionError('SSH key must not be read')):
            value=vm_control_configuration.guest_config('boxa','air',view=view)
        self.assertNotIn('public_key',value);self.assertNotIn('bootstrap_source',value)
        self.assertEqual(value['role'],'air')
        # The runner has a private IPv6 for Tailscale UDP only (doc/architecture.md#runner-ipv6).
        self.assertEqual((value['address6'],value['gateway6']),('fd09:bc4e:6b1a:175::11/64','fd09:bc4e:6b1a:175::254'))

    def test_firewall_is_the_managed_recipe_without_underlay_ssh(self):
        firewall=vm_template_inputs.air_firewall(ROOT)
        self.assertNotIn('tcp dport 22',firewall)
        self.assertNotIn('platform-bootstrap-ssh',firewall)
        self.assertIn('tailscale-management-input',firewall)
        self.assertIn('udp dport 41641',firewall)
        self.assertIn('policy drop',firewall)

    def test_firewall_lets_ipv6_carry_only_tailscale_udp(self):
        import yaml
        firewall=vm_template_inputs.air_firewall(ROOT)
        policy=yaml.safe_load((ROOT/'ansible/inventory-policy/group_vars/all.yml').read_text())
        # Each runner of the zone has the same firewall, so its rules name the prefix of the zone.
        zone=policy['platform_zones']['usr']
        address=policy['platform_air']['ipv6_address'].rsplit('::',1)[0]+'::/'+str(zone['ipv6_prefix_length'])
        self.assertEqual(yaml.safe_load((ROOT/'ansible/inventory-policy/group_vars/air.yml').read_text())
                         ['podman_vm_firewall_tailscale_ipv6'],address)
        self.assertIn('ip6 daddr '+address+' udp dport 41641 accept',
                      firewall.split('chain input {',1)[1].split('chain forward {',1)[0])
        output=firewall.split('chain output {',1)[1]
        icmp=output.index('meta l4proto ipv6-icmp accept')
        egress=output.index('ip6 saddr '+address+' udp sport 41641 accept')
        stun=output.index('ip6 saddr '+address+' udp dport 3478 accept')
        reject=output.index('meta nfproto ipv6 reject with icmpx admin-prohibited')
        self.assertLess(max(icmp,egress,stun),reject)

    def test_enrollment_and_firewall_sources_invalidate_image_reuse(self):
        profile=json.loads((ROOT/'ansible/update-profiles/air-alpine-v1.json').read_text())
        def qualify(harness='claude'):return infrastructure_images.qualify_profile(profile,repo=ROOT,harness=harness)
        qualified=qualify()
        self.assertEqual((qualified['airunner_source'],qualified['harness']),(SOURCE,'claude'))
        # A new runner pin is a new profile: image reuse compares its digest (profile_sha512).
        from platform_updates import digest
        with patch.object(infrastructure_images,'runner_source',return_value=dict(SOURCE,commit='b'*40)):
            self.assertNotEqual(digest(qualify()),digest(qualified))
        # An image of another harness has another profile, so no runner can take it.
        self.assertNotEqual(digest(qualify('codex')),digest(qualified))
        with self.assertRaisesRegex(ValueError,"unknown harness 'mistral'"):qualify('mistral')
        with self.assertRaisesRegex(RuntimeError,'requires its harness'):qualify(None)
        controller=json.loads((ROOT/'ansible/update-profiles/ops-alpine-v1.json').read_text())
        with self.assertRaisesRegex(RuntimeError,'only a runner image'):
            infrastructure_images.qualify_profile(controller,repo=ROOT,harness='claude')
        original=Path.read_bytes
        for relative in ('guest_enrollment.py','guest-enrollment.openrc','air.yml','nftables.nft.j2',
                         'ssh-crypto-policy.conf','air-update'):
            def read(path):
                return original(path)+(b'\n# changed\n' if path.name==relative else b'')
            with self.subTest(relative=relative),patch.object(Path,'read_bytes',read):
                altered=qualify()
                self.assertNotEqual(altered['recipe_sha512'],qualified['recipe_sha512'])
        # mosh pulls in the SSH client; freeze() requires it in the closure.
        self.assertNotIn('openssh',profile['packages'])
        self.assertFalse({'build-base','nodejs','npm','py3-pip','wget','zsh'}&set(profile['packages']))

    def test_runner_image_has_the_controller_test_toolchain_packages(self):
        profile=json.loads((ROOT/'ansible/update-profiles/air-alpine-v1.json').read_text())
        controller=json.loads((ROOT/'ansible/update-profiles/ops-alpine-v1.json').read_text())
        # ansible pulls in Python, Jinja2 and PyYAML.
        toolchain={'ansible','py3-pygithub'}
        self.assertLessEqual(toolchain,set(profile['packages']))
        self.assertLessEqual(toolchain,set(controller['packages']))
        for name in ('repositories','repository_origin'):
            self.assertEqual(profile[name],controller[name])

    def test_air_personalization_never_enables_sshd_or_installs_authorized_keys(self):
        module=load('air_personalization_test',ROOT/'ansible/roles/vm-template-builder/files/vm_infrastructure_personalize.py')
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            for name,content in {'etc/klokast-template.json':'{"profile":"air-alpine-v1"}','etc/klokast-claude.json':'{}',
                                 'usr/local/libexec/air-firewall.nft':vm_template_inputs.air_firewall(ROOT)}.items():
                path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(content)
            value={'role':'air','box':'boxa','agent_uid':1004,'agent_gid':1004,
                   'address':'192.168.175.11/24','gateway':'192.168.175.254',
                   'address6':'fd09:bc4e:6b1a:175::11/64','gateway6':'fd09:bc4e:6b1a:175::254',
                   'runner_files':{'etc/gitconfig': '[user]\n', 'etc/claude-code/managed-settings.json': '{}',
                                   'etc/klokast/dns-filter.nft': 'destroy table inet klokast_dns\n',
                                   'etc/network/if-up.d/10-klokast-dns': '#!/bin/sh\n'}}
            with patch.object(module,'Path',side_effect=lambda p:root/str(p).lstrip('/')), \
                    patch.object(module,'put',side_effect=lambda p,c,mode=0o644:self.put(root,p,c)), \
                    patch.object(module,'account'),patch.object(module,'run') as run:
                module.finalize(value,'a'*128)
            self.assertFalse((root/'home/neo/.ssh/authorized_keys').exists())
            self.assertTrue((root/'etc/network/interfaces').read_text().endswith(
                'iface eth0 inet6 static\n    address fd09:bc4e:6b1a:175::11/64\n    gateway fd09:bc4e:6b1a:175::254\n'))
            # The rendered runner files replace the generic DNS hook.
            for name,content in value['runner_files'].items():
                self.assertEqual((root/name).read_text(),content)
            self.assertFalse((root/'etc/ssh/sshd_config.d').exists())
            self.assertNotIn('platform-bootstrap-ssh',(root/'etc/nftables.nft').read_text())
            self.assertNotIn(['rc-update','add','sshd','default'],[c.args[0] for c in run.call_args_list])
            self.assertIn(['rc-update','add','guest-enrollment','default'],[c.args[0] for c in run.call_args_list])

    def test_gateway_and_controller_personalization_never_enable_sshd(self):
        module=load('service_personalization_test',ROOT/'ansible/roles/vm-template-builder/files/vm_infrastructure_personalize.py')
        common={'kind':'klokast.infrastructure-config.v1','box':'boxa','agent_uid':1004,'agent_gid':1004,
                'bootstrap_dns':['1.1.1.1','8.8.8.8']}
        values={'vpn-egress':dict(common,role='vpn-egress',bridge='br-dmz',address='192.168.200.41/24',gateway='192.168.200.254',
                                  address6='fd09:bc4e:6b1a:200::41/64',gateway6='fd09:bc4e:6b1a:200::1'),
                'ops':dict(common,role='ops',bridge='br-ops',address='192.168.125.10/24',gateway='192.168.125.254',
                           bootstrap_source='192.168.125.1')}
        for role,value in values.items():
            with self.subTest(role=role),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary)
                self.put(root,'etc/klokast-template.json','{"profile":"'+role+'-alpine-v1"}')
                self.assertEqual(module.validate(value),value)
                with patch.object(module,'Path',side_effect=lambda p:root/str(p).lstrip('/')), \
                        patch.object(module,'put',side_effect=lambda p,c,mode=0o644:self.put(root,p,c)), \
                        patch.object(module,'account'),patch.object(module,'run') as run:
                    module.finalize(value,'a'*128)
                commands=[c.args[0] for c in run.call_args_list]
                self.assertFalse((root/'home/neo/.ssh/authorized_keys').exists())
                self.assertFalse((root/'etc/ssh/sshd_config.d').exists())
                firewall=(root/'etc/nftables.nft').read_text()
                self.assertNotIn('platform-bootstrap-ssh',firewall)
                self.assertFalse(any('iifname' in line and 'tcp dport 22' in line for line in firewall.splitlines()))
                self.assertIn('policy drop',firewall)
                self.assertNotIn(['rc-update','add','sshd','default'],commands)
                self.assertIn(['rc-update','add','guest-enrollment','default'],commands)
                if role=='vpn-egress':
                    # Only the gateway has a private IPv6 link (doc/architecture.md#gateway-ipv6).
                    self.assertTrue((root/'etc/network/interfaces').read_text().endswith(
                        'iface eth0 inet6 static\n    address fd09:bc4e:6b1a:200::41/64\n    gateway fd09:bc4e:6b1a:200::1\n'))
        for value in (dict(values['ops'],address6='fd09:bc4e:6b1a:125::10/64',gateway6='fd09:bc4e:6b1a:125::254'),
                      dict(values['vpn-egress'],address6='2001:db8::41/64',gateway6='2001:db8::1'),
                      dict(values['vpn-egress'],gateway6='fd09:bc4e:6b1a:201::1'),
                      {k:v for k,v in values['vpn-egress'].items() if k!='gateway6'}):
            with self.assertRaises((RuntimeError,ValueError)):
                module.validate(value)
        for name in ('ops-alpine-v1','vpn-egress-alpine-v1','air-alpine-v1','router-alpine-v3'):
            packages=json.loads((ROOT/'ansible/update-profiles'/(name+'.json')).read_text())['packages']
            self.assertFalse({'openssh','openssh-server','openssh-openrc'}&set(packages),name)

    def test_controller_configuration_has_no_first_contact_key(self):
        view={'registry':{'boxes':{'boxa':{'bootstrap_dns':['1.1.1.1','8.8.8.8']}}}}
        with patch.object(vm_control_configuration.Path,'home',side_effect=AssertionError('SSH key must not be read')):
            value=vm_control_configuration.guest_config('boxa','ops',view=view)
        self.assertNotIn('public_key',value)
        self.assertEqual(value['bootstrap_source'],'192.168.125.1')

    @staticmethod
    def put(root,name,content):
        path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(content)


if __name__=='__main__':unittest.main()
