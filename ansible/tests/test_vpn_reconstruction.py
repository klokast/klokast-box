"""Clean VPN inputs, identity copying, rebuild and scoped nightly selection."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_infrastructure_guest import ROOT, load
sys.path.insert(0,str(ROOT/'ansible/roles/vm-template-builder/files'))
import vm_vpn_reconstruct as guest
import vm_guest_identity as identity
import vpn_egress_provisioning as vpn
import vm_service_updates as updates
from test_routing_profile import FR


class CleanIdentity(unittest.TestCase):
    def test_only_allowed_identity_survives_package_configuration_and_state_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            source=Path(temporary)/'old';target=Path(temporary)/'new';target.mkdir()
            for name in (*identity.REQUIRED, 'etc/machine-id', 'etc/init.d/vpn-egress','usr/local/bin/mihomo','etc/vpn-egress/config.yml',
                         'opt/extra','home/neo/extra','lib/apk/db/installed','var/lib/vpn-egress/cache'):
                path=source/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('old '+name)
            packages=target/'lib/apk/db/installed';packages.parent.mkdir(parents=True);packages.write_text('qualified packages')
            copied=guest.preserve_identity(source,target)
            self.assertEqual(set(copied),identity.REQUIRED|{'etc/machine-id'})
            self.assertEqual(packages.read_text(),'qualified packages')
            for name in ('etc/init.d/vpn-egress','usr/local/bin/mihomo','etc/vpn-egress','opt','home','var/lib/vpn-egress'):
                self.assertFalse((target/name).exists(),name)
            for name in identity.REQUIRED:self.assertEqual((source/name).read_bytes(),(target/name).read_bytes())

    def test_legacy_machine_id_absence_is_preserved_explicitly(self):
        with tempfile.TemporaryDirectory() as temporary:
            source=Path(temporary)/'old';target=Path(temporary)/'new'
            for name in identity.REQUIRED:
                path=source/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('identity')
            extra=target/'etc/machine-id';extra.parent.mkdir(parents=True);extra.write_text('new identity must not replace recorded absence')
            guest.preserve_identity(source,target)
            self.assertFalse(extra.exists())

    def test_missing_or_linked_identity_is_not_inferred(self):
        for linked in (False, True):
            with tempfile.TemporaryDirectory() as temporary:
                source=Path(temporary)/'old';target=Path(temporary)/'new';source.mkdir();target.mkdir()
                if linked:
                    path=source/'var/lib/tailscale/tailscaled.state';path.parent.mkdir(parents=True);path.symlink_to('/etc/passwd')
                with self.assertRaisesRegex(RuntimeError,'identity'):guest.preserve_identity(source,target)

    def test_domain_list_is_validated_before_it_can_seed_the_new_cache(self):
        self.assertEqual(vpn.validate_domain_list(b'payload: ["+.example.org", example.net]')['payload'][1],'example.net')
        for data in (b'payload: []',b'payload: ["IP-CIDR,0.0.0.0/0,DIRECT"]',b'payload: [null]',b'[]'):
            with self.subTest(data=data),self.assertRaises(ValueError):vpn.validate_domain_list(data)
        selected=dict(FR,**{'domain-list-url':'https://example.org/domains.yaml'})
        with patch.object(vpn,'download',side_effect=RuntimeError('unavailable')):
            with self.assertRaisesRegex(RuntimeError,'unavailable'):vpn.domain_list(selected)
        self.assertIsNone(vpn.domain_list(FR))


class ServiceAccount(unittest.TestCase):
    """A fresh image gets the recorded numeric identities of the VPN account and its named primary group."""
    def account(self, users, groups):
        def user(key):
            if key not in users: raise KeyError(key)
            return users[key]
        def group(key):
            if key not in groups: raise KeyError(key)
            return groups[key]
        commands = []
        with patch.object(guest.pwd, 'getpwuid', side_effect=user), patch.object(guest.pwd, 'getpwnam', side_effect=user), \
                patch.object(guest.grp, 'getgrgid', side_effect=group), patch.object(guest.grp, 'getgrnam', side_effect=group), \
                patch.object(guest.personalize, 'run', side_effect=commands.append):
            guest.service_account(102, 103)
        return commands

    def test_missing_account_and_group_are_created_with_the_recorded_ids(self):
        self.assertEqual([argv[:3] for argv in self.account({}, {})], [['addgroup', '-g', '103'], ['adduser', '-D', '-H']])
        self.assertIn('vpn-egress', self.account({}, {})[1][-2:])

    def test_an_identity_conflict_refuses_before_any_change(self):
        other = SimpleNamespace(gr_name='other', gr_gid=103)
        moved = SimpleNamespace(gr_name='vpn-egress', gr_gid=104)
        for groups in ({103: other}, {'vpn-egress': moved}):
            with self.subTest(groups=groups), self.assertRaisesRegex(RuntimeError, 'group identity'):
                self.account({}, groups)
        with self.assertRaisesRegex(RuntimeError, 'account identity'):
            self.account({102: SimpleNamespace(pw_name='neo', pw_uid=102, pw_gid=1000)}, {})


class DomainListDownloads(unittest.TestCase):
    """The controller downloads the list once; its router selects the path."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache = Path(temporary.name) / 'cache'
        self.profile = dict(FR, **{'domain-list-url': 'https://example.org/domains.yaml'})
        self.valid = b'payload: ["+.example.org", example.net]'
        patcher = patch.object(vpn, 'CACHE', self.cache)
        patcher.start(); self.addCleanup(patcher.stop)

    def test_valid_list_creates_a_private_verified_cache(self):
        with patch.object(vpn, 'download', return_value=self.valid) as download:
            path = vpn.domain_list(self.profile)
        self.assertEqual(download.call_args.args, (self.profile['domain-list-url'], 4 * 1024 * 1024))
        self.assertEqual(download.call_args.kwargs, {'public_redirects': True})
        self.assertEqual(path.read_bytes(), self.valid)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_one_failed_attempt_keeps_the_native_reason_without_cache_or_retry(self):
        for failure, reason in ((RuntimeError('VPN download from example.org failed: curl: (28) timeout'), 'curl: \\(28\\) timeout'),
                                (b'payload: []', 'from https://example.org/domains.yaml is invalid: .*nonempty'),
                                (b'payload: [', "domain-only YAML list \\(line 1, column 11: expected the node content, but found '<stream end>'\\)$")):
            kwargs = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure}
            with self.subTest(failure=failure), patch.object(vpn, 'download', **kwargs) as download:
                with self.assertRaisesRegex(RuntimeError, reason):
                    vpn.domain_list(self.profile)
                self.assertEqual(download.call_count, 1)
                self.assertFalse(self.cache.exists())


class OfflineReplacementInputs(unittest.TestCase):
    """A gateway replacement uses only the copies that deploy or configure validated."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache = Path(temporary.name)
        self.profile = dict(FR, **{'domain-list-url': 'https://example.org/domains.yaml'})
        self.private = {'subscription_url': 'https://subscription.example/token'}
        self.binary = self.cache / 'mihomo'
        patcher = patch.object(vpn, 'CACHE', self.cache)
        patcher.start(); self.addCleanup(patcher.stop)

    def test_downloads_write_the_copies_that_a_replacement_reads(self):
        with patch.object(vpn, 'download', return_value=b'proxies: [fixture]') as download, \
                patch.object(vpn, 'validate_subscription') as validate:
            written = vpn.subscription_seed(self.private, self.binary)
            download.reset_mock()
            self.assertEqual(vpn.subscription_seed(self.private, self.binary, offline=True), written)
        download.assert_not_called()
        self.assertEqual(validate.call_args.args[0], b'proxies: [fixture]')
        self.assertEqual((written.name, written.stat().st_mode & 0o777), ('subscription-validated.yaml', 0o600))
        valid = b'payload: ["+.example.org", example.net]'
        with patch.object(vpn, 'download', return_value=valid):
            written = vpn.domain_list(self.profile)
        with patch.object(vpn, 'download') as download:
            self.assertEqual(vpn.domain_list(self.profile, offline=True), written)
        download.assert_not_called()
        self.assertEqual(written.name, 'domain-list-' + hashlib.sha256(self.profile['domain-list-url'].encode()).hexdigest() + '.yaml')

    def test_a_replacement_without_validated_copies_names_the_missing_file(self):
        with patch.object(vpn, 'download') as download:
            with self.assertRaisesRegex(RuntimeError, 'no validated subscription copy in .*subscription-validated.yaml; '
                                        'a gateway replacement does not download; run platform-vpn-egress configure'):
                vpn.subscription_seed(self.private, self.binary, offline=True)
            with self.assertRaisesRegex(RuntimeError, 'no validated copy of the selected domain list in .*domain-list-'):
                vpn.domain_list(self.profile, offline=True)
            (self.cache / ('domain-list-' + hashlib.sha256(self.profile['domain-list-url'].encode()).hexdigest() + '.yaml')).write_bytes(b'payload: []')
            with self.assertRaisesRegex(RuntimeError, 'domain list copy .* is invalid'):
                vpn.domain_list(self.profile, offline=True)
            private = self.cache / 'openclaw-vpn.yml'
            private.write_text('schema_version: 1\nenabled: true\nsubscription_url: https://subscription.example/token\n'
                               'mihomo: {download_url: https://example.org/mihomo.gz, sha512: "' + 'a' * 128 + '"}\n')
            private.chmod(0o600)
            with patch.object(vpn, 'PRIVATE', private), \
                    self.assertRaisesRegex(RuntimeError, 'pinned Mihomo archive is not cached in .*mihomo.gz'):
                vpn.private_config(offline=True)
        download.assert_not_called()


class RebuildAndSelection(unittest.TestCase):
    def test_same_image_rebuild_prepares_current_inputs_and_starts_clean_reconstruction(self):
        before={'root_partition':'','accounts':{'neo':[1000,1000],'vpn-egress':[102,103]},'source_files':{},'workloads':{},
                'mihomo_sha512':'f'*128}
        receipt={'files':{'inputs.json':{'profile_sha512':'qualified'},'release-evidence.json':{'kernel_release':'6.test','packages':{}}}}
        snapshot={'instance':{'boxes':{'boxa':{'routing-profile':FR}}},
                  'rendered':{'projection':{'registry':{'boxes':{'boxa':{}}},'registry_sha512':'registry'}}}
        observed={'pending':[],'installed':{'image':'a'*24},'state':'complete','removed_disks':['/dev/vg0/old_root']}
        def step(box,role,action,**kwargs):
            # After the retirement, the status reports the accepted replacement.
            if action=='retire': observed['assignment']={'stage':'complete'}
            return observed
        cleanup={'status':'complete','retired_candidates':['b'*24],'unknown_unchanged':[],'log':'/cleanup.log'}
        with tempfile.TemporaryDirectory() as temporary:
            catalog=Path(temporary);(catalog/'build.lock').touch()
            patches=[patch.object(updates,'authority',return_value=None),
                patch.object(updates.inputs,'revision',return_value='c'*40),
                patch.object(updates,'step',side_effect=step),
                patch.object(updates.images,'local_action',side_effect=[{'state':'candidate-reused','operation_id':'a'*24},receipt,cleanup]),
                patch.object(updates.vm_local_images,'validate'),patch.object(updates.vm_local_images,'import_receipt'),
                patch.object(updates.images,'qualify_profile',return_value={}),
                patch.object(updates,'digest',return_value='qualified'),
                patch.object(updates.vm_service_probe,'probe',return_value=before),
                patch.object(updates.platform_source,'snapshot',return_value=snapshot),
                patch.object(updates.model,'registry_box_configs',return_value={'boxa':{'vpn_egress':{}}}),
                patch.object(updates.vpn_routing_runtime,'installed_profiles',return_value={}),
                patch.object(updates.vpn_routing_runtime,'installed_air_bootstrap',return_value={}),
                patch.object(updates.vpn_egress_provisioning,'prepare_configuration',return_value={'vpn_egress_binary':'fixture','vpn_egress_config':{}}),
                patch.object(updates.vpn_egress_provisioning,'creation_config',return_value={'role':'vpn-egress'}),
                patch.object(updates.inputs,'freeze',return_value=(catalog,'e'*128)),patch.object(updates.inputs,'save'),
                patch.object(updates,'finish_frozen',return_value={'state':'complete','replaced':True}),
                patch.object(updates.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext),
                patch.object(updates.configuration_identity,'describe',return_value=('d'*128,{'role vm-dns':'e'*128})),
                patch.object(updates.vpn_egress_provisioning,'replacement_service',return_value={'mihomo_sha512':'f'*128})]
            with contextlib.ExitStack() as stack:
                mocks=[stack.enter_context(p) for p in patches]
                # The fixed discovery catalog is the existing controller-local lock path.
                original_path=updates.Path
                def paths(value):return catalog if value=='/var/lib/klokast/updates/discovery' else original_path(value)
                stack.enter_context(patch.object(updates,'Path',side_effect=paths))
                result=updates.execute('boxa','vpn-egress',rebuild=True)
            self.assertTrue(result['replaced'])
            self.assertEqual(result['retirement'],{'state':'complete','removed_disks':['/dev/vg0/old_root']})
            self.assertEqual([c.args for c in mocks[2].call_args_list[-2:]],[('boxa','vpn-egress','retire'),('boxa','vpn-egress','status')])
            self.assertEqual(mocks[3].call_args_list[0].args[3],'prepare')
            # The image of the retired root is deleted on the owner; the accepted image stays.
            mocks[3].assert_called_with('boxa','vpn-egress-alpine-v1','c'*40,'cleanup','a'*24)
            self.assertEqual((result['images']['state'],result['images']['removed_images']),('complete',['b'*24]))
            mocks[8].assert_called_once_with('boxa','vpn-egress',repair=True)
            variables=mocks[15].call_args.args[1]
            self.assertIn('vpn_creation',variables['service_configuration'])
            self.assertEqual(variables['service_configuration']['vpn_service'],{'mihomo_sha512':'f'*128})
            # The next update compares this recorded identity with the declared one.
            self.assertEqual(variables['service_configuration']['configuration_sha512'],'d'*128)
            self.assertIn('vpn_runtime',variables);self.assertIn('vpn_network',variables)
            # A replacement must work while the gateway is down, so it never downloads.
            prepare=mocks[[v.attribute for v in patches].index('prepare_configuration')]
            self.assertEqual(prepare.call_args.kwargs,{'offline':True})

    def test_rebuild_cannot_select_resume_or_an_unsupported_role(self):
        with self.assertRaises(RuntimeError):updates.execute('boxa','vpn-egress',rebuild=True,resume='a'*24)
        with self.assertRaises(RuntimeError):updates.execute('boxa','unknown',rebuild=True)

    def test_nightly_role_selection_excludes_every_other_role(self):
        nightly=load('vpn_nightly_selection',ROOT/'ansible/bin/ops-controller-nightly')
        import authority_fixture
        instance=authority_fixture.instance(('boxa',),boxes=('boxa','boxb'),airunners=[])
        instance['boxes']['boxa']['vpn-egress']={'clients':[]}
        view=authority_fixture.view('boxa',instance)
        with patch.object(updates,'execute',return_value={'state':'planned'}) as execute, \
             patch.object(updates,'authority'),patch.object(nightly.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext):
            nightly.service_runs(view,['boxa','boxb'],True,roles=['vpn-egress','vpn-egress'])
        execute.assert_called_once_with('boxa','vpn-egress',dry_run=True,lock_held=True)



URL = 'https://subscription.example.org/api/v1/client/subscribe?token=fixture-subscription-token'
SECRET = 'fixture-controller-secret-0123456789'


class GatewayService(unittest.TestCase):
    """The finalizer makes a complete gateway root; the record stays on the gateway data LV."""

    def setUp(self):
        import platform_vpn_egress as public
        self.public = public
        self.directory = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(__import__('shutil').rmtree, self.directory)
        self.config = public.render_config(URL, '192.168.200.41', ['192.168.200.1'], SECRET, profile=FR)
        binary = self.directory / 'mihomo'; binary.write_bytes(b'\x7fELF pinned fixture')
        self.values = {'vpn_egress_config': self.config, 'vpn_egress_binary': str(binary),
                       'vpn_egress_dns_address': '192.168.200.41', 'vpn_egress_router_address': '192.168.200.1',
                       'vpn_egress_private4': public.PRIVATE4, 'vpn_egress_private6': public.PRIVATE6, 'vpn_egress_redirect_port': public.REDIRECT_PORT,
                       'vpn_egress_uid': 102, 'vpn_egress_bootstrap_dns': FR['bootstrap-dns']}
        self.service = vpn.replacement_service(self.values, repo=ROOT)
        self.record = json.loads(public.record_bytes(URL, SECRET))
        self.old = self.directory / 'old'; self.new = self.directory / 'new'; self.new.mkdir()
        files = {'etc/vpn-egress/config.yml': __import__('yaml').safe_dump(self.config, sort_keys=False),
                 'usr/local/bin/mihomo': binary.read_text(errors='replace'),
                 'var/lib/vpn-egress/proxies/' + hashlib.sha256(URL.encode()).hexdigest() + '.yaml': 'proxies: []\n',
                 'var/lib/vpn-egress/rules/selected.yaml': 'payload: [example.org]\n',
                 'var/lib/vpn-egress/cache.db': 'unrelated state\n'}
        for name, content in files.items():
            path = self.old / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(content)
        (self.old / 'usr/local/bin/mihomo').write_bytes(binary.read_bytes())
        self.value = {'box': 'boxa', 'role': 'vpn-egress', 'accounts': {'neo': [1000, 1000], 'vpn-egress': [102, 103]},
                      'source_files': {'etc/vpn-egress/config.yml': 'a' * 128},
                      'vpn_service': self.service, 'vpn_storage': {'uuid': '0f4a7bd0-3d3c-4c5e-9a43-111111111111', 'initialize': True}}

    def install(self):
        commands = []
        with patch.object(guest, 'attach_data', side_effect=lambda storage, data, device: data.mkdir(parents=True, exist_ok=True)), \
                patch.object(guest.personalize, 'run', side_effect=lambda argv, **kwargs: commands.append(argv)), \
                patch.object(guest.os, 'chown'):
            guest.install_service(self.old, self.value, root=self.new)
        return commands

    def test_public_inputs_hold_no_record_value_and_rebuild_the_exact_configuration(self):
        text = json.dumps(self.service)
        for private in (SECRET, 'fixture-subscription-token', 'subscription.example.org'):
            self.assertNotIn(private, text)
        public = json.loads(self.service['config'])
        assembled = guest.assemble_config(public, self.record)
        self.assertEqual(assembled, self.config)
        # Mihomo reads nameserver-policy in order: the subscription host matches first.
        self.assertEqual(list(assembled['dns']['nameserver-policy']), list(self.config['dns']['nameserver-policy']))
        self.assertEqual(guest.config_digest(assembled), self.service['config_sha512'])
        other = dict(self.record, secret='another-controller-secret-0123456789')
        self.assertNotEqual(guest.config_digest(guest.assemble_config(public, other)), self.service['config_sha512'])
        firewall = self.service['files']['etc/nftables.nft']
        self.assertIn('meta skuid 102 ', firewall); self.assertIn('ip saddr 192.168.200.1 ip daddr 192.168.200.41', firewall)
        self.assertEqual(self.service['mihomo_sha512'], hashlib.sha512(b'\x7fELF pinned fixture').hexdigest())
        self.assertTrue(guest.validate_service(self.value))

    def test_the_frozen_verification_keeps_the_dns_policy_order(self):
        # On 2026-12-06 the frozen inputs sorted the expected policy keys, and the
        # verification refused a gateway whose configuration had the rendered order.
        import yaml
        topology = {'vpn_egress': {'zone': 'dmz', 'ipv4_address': '192.168.200.41'},
                    'zones': {'dmz': {'router_ipv4_address': '192.168.200.1'}}}
        for selected in (FR, dict(FR, **{'domain-list-url': 'https://lists.example.org/fr.yaml'})):
            expected = json.loads(json.dumps(vpn.variables('boxa', {}, topology, selected), sort_keys=True))['vpn_egress_expected_dns']
            config = self.public.render_config(URL, '192.168.200.41', ['192.168.200.1'], SECRET, profile=selected)
            written = yaml.safe_load(yaml.safe_dump(config, sort_keys=False))
            self.assertEqual([[k, v] for k, v in written['dns']['nameserver-policy'].items()],
                             [['subscription.example.org', selected['bootstrap-dns']]] + expected['nameserver-policy'])
            # Creation configures from frozen values: the role gets the rendered order back.
            frozen = json.loads(json.dumps({'vpn_egress_config': config,
                'vpn_egress_expected_dns': vpn.variables('boxa', {}, topology, selected)['vpn_egress_expected_dns']}, sort_keys=True))
            restored = vpn.ordered(frozen)['vpn_egress_config']['dns']['nameserver-policy']
            self.assertEqual(list(restored.items()), list(config['dns']['nameserver-policy'].items()))
        playbook = (ROOT / 'ansible/playbooks/69-vpn-egress-verify.yml').read_text()
        self.assertIn("+ expected_dns['nameserver-policy'], 'Subscription bootstrap", playbook)

    def test_the_root_has_each_file_that_the_health_probe_requires(self):
        # On 2026-12-06 a booted gateway lacked the DNS filter that only the removed
        # configure step wrote, and its probe failed. Account files come from the image.
        import ast, re
        import vm_service_probe
        names = ast.literal_eval(re.search(r"files = \{n:sha\('/'\+n\) for n in (\([^)]*\))", vm_service_probe.ROOT).group(1))
        written = set(guest.SERVICE_FILES) | {'etc/fstab', 'etc/passwd', 'etc/group', 'etc/shadow',
                                               'etc/hostname', 'etc/network/interfaces'}
        self.assertLessEqual(set(names), written)
        hook = self.service['files']['etc/network/if-up.d/10-klokast-dns']
        self.assertIn('# bootstrap-dns: ' + ' '.join(FR['bootstrap-dns']) + '\n', hook)
        self.assertIn('/usr/sbin/nft -f /etc/klokast/dns-filter.nft', hook)

    def test_first_migration_seeds_the_data_lv_and_installs_a_complete_root(self):
        commands = self.install()
        self.assertEqual(json.loads((self.new / 'srv/retained/vpn-egress-record.json').read_text()), self.record)
        import yaml
        self.assertEqual(yaml.safe_load((self.new / 'etc/vpn-egress/config.yml').read_text()), self.config)
        state = self.new / 'srv/retained/vpn-egress'
        # The rule cache of the old root is not named by this configuration: the update deletes it.
        self.assertNotIn('rule-providers', [k for k, v in self.config.items() if v])
        self.assertEqual(sorted(str(p.relative_to(state)) for p in state.rglob('*') if p.is_file()),
                         ['proxies/' + hashlib.sha256(URL.encode()).hexdigest() + '.yaml'])
        self.assertEqual((self.new / 'usr/local/bin/mihomo').read_bytes(), b'\x7fELF pinned fixture')
        for name, mode in guest.SERVICE_FILES.items():
            self.assertEqual(((self.new / name).read_text(), (self.new / name).stat().st_mode & 0o777),
                             (self.service['files'][name], mode))
        self.assertIn('/srv/retained/vpn-egress /var/lib/vpn-egress none bind 0 0\n', (self.new / 'etc/fstab').read_text())
        self.assertEqual(commands, [['umount', str(self.new / 'srv/retained')]])

    def test_a_later_replacement_reads_the_record_on_the_data_lv(self):
        # The state directory on the data LV belongs to the service account; here, the test user.
        self.value['accounts']['vpn-egress'] = [os.getuid(), os.getgid()]
        self.value['vpn_storage']['initialize'] = False
        data = self.new / 'srv/retained'; (data / 'vpn-egress').mkdir(parents=True)
        (data / 'vpn-egress-record.json').write_text(json.dumps(dict(self.record, secret='another-controller-secret-0123456789')))
        with self.assertRaisesRegex(RuntimeError, 'record differs from the controller record'): self.install()
        self.assertFalse((self.new / 'etc/vpn-egress/config.yml').exists())
        (data / 'vpn-egress-record.json').write_text(json.dumps(self.record))
        self.install()
        self.assertTrue((self.new / 'etc/vpn-egress/config.yml').exists())

    def test_each_update_deletes_only_the_caches_that_the_configuration_does_not_name(self):
        profile = dict(FR, **{'domain-list-url': 'https://example.org/domains.yaml'})
        self.values['vpn_egress_config'] = self.public.render_config(URL, '192.168.200.41', ['192.168.200.1'], SECRET,
                                                                     profile=profile)
        self.value['vpn_service'] = vpn.replacement_service(self.values, repo=ROOT)
        self.value['accounts']['vpn-egress'] = [os.getuid(), os.getgid()]
        self.value['vpn_storage']['initialize'] = False
        state = self.new / 'srv/retained/vpn-egress'
        current = 'proxies/' + hashlib.sha256(URL.encode()).hexdigest() + '.yaml'
        [rules] = [provider['path'][2:] for provider in self.values['vpn_egress_config']['rule-providers'].values()]
        for name in (current, 'proxies/ordered.yaml', rules, 'proxies/' + 'b' * 64 + '.yaml', 'rules/' + 'c' * 64 + '.yaml'):
            (state / name).parent.mkdir(parents=True, exist_ok=True); (state / name).write_text('x\n')
        (state / 'cache.db').write_text('mihomo state\n')
        (self.new / 'srv/retained/vpn-egress-record.json').write_text(json.dumps(self.record))
        self.install()
        # The old subscription and list caches are gone; the current ones and Mihomo's own state stay.
        self.assertEqual(sorted(str(p.relative_to(state)) for p in state.rglob('*') if p.is_file()),
                         sorted(['cache.db', current, 'proxies/ordered.yaml', rules]))
        (state / 'rules/link').symlink_to(self.directory)
        with self.assertRaisesRegex(RuntimeError, 'not a regular file: rules/link'): self.install()

    def test_another_mihomo_build_or_a_linked_cache_is_refused(self):
        (self.old / 'usr/local/bin/mihomo').write_bytes(b'\x7fELF other build')
        with self.assertRaisesRegex(RuntimeError, 'another Mihomo build'): self.install()
        rules = self.old / 'var/lib/vpn-egress/rules'
        __import__('shutil').rmtree(rules); rules.symlink_to(self.directory)
        __import__('shutil').rmtree(self.new); self.new.mkdir()
        with self.assertRaisesRegex(RuntimeError, 'not a directory'): self.install()

    def test_a_first_migration_requires_the_checksum_of_the_old_configuration(self):
        self.value['source_files'] = {}
        with self.assertRaisesRegex(RuntimeError, 'checksum of the old gateway configuration'):
            guest.validate_service(self.value)
        self.value['vpn_service'] = dict(self.service, config=json.dumps(self.config))
        with self.assertRaisesRegex(RuntimeError, 'inputs are invalid'):
            guest.validate_service(self.value)
