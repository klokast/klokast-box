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
import ops_vpn_proxy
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
        with patch.object(vpn,'download',side_effect=RuntimeError('unavailable')), \
                patch.object(ops_vpn_proxy, 'ENABLED', False):
            with self.assertRaisesRegex(RuntimeError,'unavailable or invalid'):vpn.domain_list(selected)
        self.assertIsNone(vpn.domain_list(FR))


class DomainListDownloads(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache = Path(temporary.name) / 'cache'
        self.profile = dict(FR, **{'domain-list-url': 'https://example.org/domains.yaml'})
        self.valid = b'payload: ["+.example.org", example.net]'
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(vpn, 'CACHE', self.cache))
        # Gateway repair downloads the domain list, so it retries directly.
        for name, value in (('ENABLED', True), ('DIRECT_RETRY', True), ('ACTIVE_PORT', None), ('UNDECLARED', set())):
            self.stack.enter_context(patch.object(ops_vpn_proxy, name, value))
        self.stack.enter_context(patch.object(ops_vpn_proxy, 'authorize', return_value='boxa-vpn-egress'))
        self.stack.enter_context(patch.object(ops_vpn_proxy.socket, 'gethostname', return_value='boxa-ops'))
        self.stack.enter_context(patch.dict(os.environ, {}, clear=True))
        @contextlib.contextmanager
        def tunnel(box, target):
            self.assertEqual((box, target), ('boxa', 'boxa-vpn-egress'))
            yield 12345, None
        self.tunnel = self.stack.enter_context(patch.object(ops_vpn_proxy, 'tunnel', side_effect=tunnel))

    def test_valid_list_uses_declared_gateway_and_creates_private_verified_cache(self):
        def download(url, limit, **kwargs):
            self.assertEqual(os.environ['https_proxy'], 'http://127.0.0.1:12345')
            self.assertEqual((url, limit, kwargs), (self.profile['domain-list-url'], 4 * 1024 * 1024,
                                                   {'public_redirects': True}))
            return self.valid
        with patch.object(vpn, 'download', side_effect=download):
            path = vpn.domain_list(self.profile)
        self.assertEqual(path.read_bytes(), self.valid)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('https_proxy', os.environ)

    def test_failed_or_invalid_gateway_response_retries_directly_before_caching(self):
        for first in (RuntimeError('private transport details'), b'payload: []', b'payload: ['):
            calls = []
            def download(*args, **kwargs):
                calls.append(os.environ.get('https_proxy'))
                if len(calls) == 1:
                    if isinstance(first, Exception):
                        raise first
                    return first
                self.assertFalse(self.cache.exists())
                return self.valid
            with self.subTest(first=first), patch.object(vpn, 'download', side_effect=download), \
                    contextlib.redirect_stderr(io.StringIO()):
                path = vpn.domain_list(self.profile)
                self.assertEqual(calls, ['http://127.0.0.1:12345', None])
                self.assertEqual(path.read_bytes(), self.valid)
                path.unlink()
                self.cache.rmdir()

    def test_both_paths_failing_report_safe_download_or_validation_reason_without_cache(self):
        for failure, reason in ((RuntimeError('private transport details'), 'HTTPS download failed'),
                                (b'payload: []', 'nonempty domain-only YAML list'),
                                (b'payload: [', 'nonempty domain-only YAML list')):
            kwargs = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure}
            with self.subTest(failure=failure), patch.object(vpn, 'download', **kwargs) as download, \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, reason) as error:
                    vpn.domain_list(self.profile)
                self.assertNotIn('private transport details', str(error.exception))
                self.assertEqual(download.call_count, 2)
                self.assertFalse(self.cache.exists())

    def test_null_list_does_not_open_a_tunnel(self):
        self.assertIsNone(vpn.domain_list(FR))
        self.tunnel.assert_not_called()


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
        with patch.object(vpn, 'download', return_value=valid), patch.object(ops_vpn_proxy, 'ENABLED', False):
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
                               'mihomo: {download_url: https://example.org/mihomo.gz, sha256: "' + 'a' * 64 + '"}\n')
            private.chmod(0o600)
            with patch.object(vpn, 'PRIVATE', private), \
                    self.assertRaisesRegex(RuntimeError, 'pinned Mihomo archive is not cached in .*mihomo.gz'):
                vpn.private_config(offline=True)
        download.assert_not_called()


class RebuildAndSelection(unittest.TestCase):
    def test_same_image_rebuild_prepares_current_inputs_and_starts_clean_reconstruction(self):
        before={'root_partition':'','accounts':{'neo':[1000,1000],'vpn-egress':[102,103]},'source_files':{},'workloads':{}}
        receipt={'files':{'inputs.json':{'profile_sha256':'qualified'},'release-evidence.json':{'kernel_release':'6.test','packages':{}}}}
        snapshot={'instance':{'boxes':{'boxa':{'routing-profile':FR}}},
                  'rendered':{'projection':{'registry':{'boxes':{'boxa':{}}},'registry_sha256':'registry'}}}
        with tempfile.TemporaryDirectory() as temporary:
            catalog=Path(temporary);(catalog/'build.lock').touch()
            patches=[patch.object(updates,'authority',return_value='running'),
                patch.object(updates.inputs,'revision',return_value='c'*40),
                patch.object(updates,'step',return_value={'pending':[],'installed':{'image':'a'*24},'state':'complete','removed_disks':['/dev/vg0/old_root']}),
                patch.object(updates.images,'local_action',side_effect=[{'state':'candidate-reused','operation_id':'a'*24},receipt]),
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
                patch.object(updates.inputs,'freeze',return_value=(catalog,'e'*64)),patch.object(updates.inputs,'save'),
                patch.object(updates,'finish_frozen',return_value={'state':'complete','replaced':True}),
                patch.object(updates.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext),
                patch.object(updates.configuration_identity,'describe',return_value=('d'*64,{'role vm-dns':'e'*64}))]
            with contextlib.ExitStack() as stack:
                mocks=[stack.enter_context(p) for p in patches]
                # The fixed discovery catalog is the existing controller-local lock path.
                original_path=updates.Path
                def paths(value):return catalog if value=='/var/lib/klokast/updates/discovery' else original_path(value)
                stack.enter_context(patch.object(updates,'Path',side_effect=paths))
                result=updates.execute('boxa','vpn-egress',rebuild=True)
            self.assertTrue(result['replaced'])
            self.assertEqual(result['retirement'],{'state':'complete','removed_disks':['/dev/vg0/old_root']})
            self.assertEqual(mocks[2].call_args.args,('boxa','vpn-egress','retire'))
            self.assertEqual(mocks[3].call_args_list[0].args[3],'prepare')
            mocks[8].assert_called_once_with('boxa','vpn-egress',repair=True)
            variables=mocks[15].call_args.args[1]
            self.assertIn('vpn_creation',variables['service_configuration'])
            # The next update compares this recorded identity with the declared one.
            self.assertEqual(variables['service_configuration']['configuration_sha256'],'d'*64)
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

