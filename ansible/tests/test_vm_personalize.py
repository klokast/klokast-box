"""Test clone personalization and refusal of ambiguous persistent state."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/roles/vm-retained-data/files'))
sys.path.insert(0, str(REPO / 'ansible/roles/vm-personalize/files'))
import vm_personalize as p


import vm_personalize_test
from vm_personalize_test import fixture


class Personalization(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'root'; self.root.mkdir()
        self.retained = Path(temp.name) / 'retained'
        self.request = fixture(self.root, self.retained)
        for key, value in (('ROOT', self.root), ('RETAINED', self.retained)):
            mock = patch.object(p, key, value); mock.start(); self.addCleanup(mock.stop)
        mock = patch.object(p, 'mounted'); mock.start(); self.addCleanup(mock.stop)
        # Native tests verify filesystem mounts and numeric chown. Local tests
        # run as the developer, never request controller or root privileges.
        owner = patch.object(p.os, 'chown'); self.owner = owner.start(); self.addCleanup(owner.stop)
        commands = patch.object(p.data, 'run'); self.commands = commands.start(); self.addCleanup(commands.stop)

    def test_request_without_the_retired_ipv6_include_is_accepted(self):
        # A newer controller stops writing the comment-only include (phase 2 of PATHS-7).
        request = copy.deepcopy(self.request); request['files'].pop(p.RETIRED_INCLUDE)
        p.validate(request)
        request['files']['etc/klokast/unknown.nft'] = '# x\n'
        with self.assertRaisesRegex(p.PersonalizeError, 'exact supported file set'): p.validate(request)

    def run_personalize(self):
        return p.personalize(self.request, time.monotonic() + 60)

    def test_exact_packages_numeric_ownership_and_retained_identity(self):
        db = (self.root / 'lib/apk/db/installed').read_bytes()
        identity = (self.retained / p.IDENTITY).read_bytes()
        receipt = self.run_personalize()
        self.assertFalse(receipt['adoption_accepted']); self.assertTrue(receipt['packages_unchanged'])
        self.assertEqual(p.data.runtime_identity(self.root), self.request['runtime'])
        self.assertEqual((self.root / 'lib/apk/db/installed').read_bytes(), db)
        self.assertEqual((self.retained / p.IDENTITY).read_bytes(), identity)
        for key, relative in p.data.SSH_IDENTITIES.items():
            self.assertEqual((self.root / relative).read_bytes(), (self.retained / key).read_bytes())
            self.assertIn(key, receipt['ssh_public_sha512'])
            self.assertNotIn('PRIVATE KEY', json.dumps(receipt))
        self.assertFalse(any((self.root / 'var/lib/tailscale').iterdir()))
        self.assertIn('--state=/srv/retained/platform-tailscale-state', (self.root / 'etc/conf.d/tailscale').read_text())
        self.assertIn(self.request['retained_uuid'], (self.root / 'etc/fstab').read_text())
        self.owner.assert_called_once_with(self.root / 'home/neo', 2000, 2000)
        self.assertTrue(all(call.args[0][0] == 'sync' for call in self.commands.call_args_list))
        self.assertFalse((self.root / '.klokast-personalize-pending').exists())
        with self.assertRaisesRegex(p.PersonalizeError, 'already personalized'): self.run_personalize()

    def test_wrong_package_marker_or_retained_identity_refused_before_writes(self):
        for field, value in (('inputs_sha512', 'f' * 128), ('packages', {'linux-virt': '9-r0', 'tailscale': '2-r0', 'podman': '3-r0'}),
                             ('runtime', dict(self.request['runtime'], uid=2001))):
            with self.subTest(field=field):
                changed = copy.deepcopy(self.request); changed[field] = value
                with self.assertRaises(p.PersonalizeError): p.personalize(changed, time.monotonic() + 60)
                self.assertFalse((self.root / '.klokast-personalize-pending').exists())
        self.assertNotIn('neo:', (self.root / 'etc/passwd').read_text())

    def test_explicit_native_profile_is_bound(self):
        marker_path = self.root / 'etc/klokast-template.json'
        marker = json.loads(marker_path.read_text())
        marker['profile'] = 'air-alpine-v1'
        marker_path.write_text(json.dumps(marker))
        for selected in (None, 'ops-alpine-v1', 'unknown', ['air-alpine-v1']):
            changed = copy.deepcopy(self.request)
            if selected is None: del changed['image_profile']
            else: changed['image_profile'] = selected
            with self.subTest(selected=selected), self.assertRaises(p.PersonalizeError):
                p.personalize(changed, time.monotonic() + 60)
            self.assertFalse((self.root / '.klokast-personalize-pending').exists())
        self.request['image_profile'] = 'air-alpine-v1'
        result = self.run_personalize()
        self.assertEqual(result['profile'], 'air-alpine-v1')
        self.assertFalse(result['adoption_accepted'])

    def test_vpn_egress_profile_personalizes_clone(self):
        marker_path = self.root / 'etc/klokast-template.json'
        marker = json.loads(marker_path.read_text())
        marker['profile'] = 'vpn-egress-alpine-v1'
        marker_path.write_text(json.dumps(marker))
        self.request['image_profile'] = 'vpn-egress-alpine-v1'
        result = self.run_personalize()
        self.assertEqual(result['profile'], 'vpn-egress-alpine-v1')
        self.assertTrue(result['packages_unchanged'])
        self.assertFalse(result['adoption_accepted'])

    def test_runner_image_without_podman_receives_no_container_configuration(self):
        self.request['packages'] = {'linux-virt': '1-r0', 'tailscale': '2-r0', 'openresolv': '3-r0'}
        (self.root / 'lib/apk/db/installed').write_text(
            ''.join('P:' + k + '\nV:' + v + '\n\n' for k, v in self.request['packages'].items()))
        for name in p.CONTAINER_FILES:
            del self.request['files'][name]
        # The controller image must keep its container runtime.
        with self.assertRaisesRegex(p.PersonalizeError, 'complete frozen package set'):
            p.validate(self.request)
        marker_path = self.root / 'etc/klokast-template.json'
        marker_path.write_text(json.dumps(dict(json.loads(marker_path.read_text()), profile='air-alpine-v1')))
        self.request['image_profile'] = 'air-alpine-v1'
        changed = copy.deepcopy(self.request); changed['files'][p.CONTAINER_FILES[0]] = '# container file\n'
        with self.assertRaisesRegex(p.PersonalizeError, 'exact supported file set'):
            p.validate(changed)
        self.assertTrue(self.run_personalize()['packages_unchanged'])
        self.assertEqual(sorted(v.name for v in (self.root / 'etc/runlevels/default').iterdir()),
                         ['networking', 'nftables', 'tailscale'])
        self.assertFalse((self.root / 'etc/containers').exists())

    def test_only_container_host_profiles_require_podman(self):
        request = copy.deepcopy(self.request)
        request['packages'] = {'linux-virt': '1-r0', 'tailscale': '2-r0', 'openresolv': '3-r0'}
        for name in p.CONTAINER_FILES:
            del request['files'][name]
        for profile in ('ops-alpine-v1', 'air-alpine-v1', 'vpn-egress-alpine-v1'):
            changed = copy.deepcopy(request)
            changed['image_profile'] = profile
            with self.subTest(profile=profile):
                if profile in ('air-alpine-v1', 'vpn-egress-alpine-v1'):
                    p.validate(changed)
                else:
                    with self.assertRaisesRegex(p.PersonalizeError, 'complete frozen package set'):
                        p.validate(changed)

    def test_removed_shared_profile_is_refused(self):
        with self.assertRaisesRegex(p.PersonalizeError, 'unsupported personalization image profile'):
            p.validate(dict(self.request, image_profile='shared-alpine-v1'))

    def test_personalization_fixture_matches_the_approved_file_set(self):
        sys.path.insert(0, str(REPO / 'ansible/lib'))
        import vm_template_inputs
        with tempfile.TemporaryDirectory() as temporary:
            for packages in ({'linux-virt': '1', 'podman': '1'}, {'linux-virt': '1'}):
                with self.subTest(podman='podman' in packages):
                    output = Path(temporary) / ('podman' if 'podman' in packages else 'plain')
                    vm_template_inputs.personalization_fixture(REPO, output, containers='podman' in packages)
                    files = json.loads(output.read_text())
                    self.assertEqual(set(files), set(p.approved_files(packages)))
                    # The in-guest test request must accept the controller fixture.
                    self.assertEqual(files['etc/hostname'], vm_personalize_test.HOSTNAME + '\n')
                    request = copy.deepcopy(self.request)
                    request.update(files=files, packages=dict(packages, tailscale='1', openresolv='1'),
                                   image_profile='ops-alpine-v1' if 'podman' in packages else 'air-alpine-v1')
                    p.validate(request)

    def test_removed_zone_roles_are_refused(self):
        for role in ('bak', 'dmz', 'iot'):
            changed = copy.deepcopy(self.request); changed['role'] = role
            changed['files']['etc/hostname'] = 'boxa-' + role + '\n'
            with self.subTest(role=role), self.assertRaisesRegex(p.PersonalizeError, 'machine'):
                p.validate(changed)

    def test_path_injection_and_extra_files_are_refused(self):
        for name in ('etc/../shadow', 'etc/init.d/arbitrary', 'etc/apk/repositories', '/outside'):
            changed = copy.deepcopy(self.request); changed['files'][name] = 'bad\n'
            with self.assertRaises(p.PersonalizeError): p.validate(changed)
        changed = copy.deepcopy(self.request); changed['files']['etc/hostname'] = 'other-ops\n'
        with self.assertRaises(p.PersonalizeError): p.validate(changed)

    def test_account_collision_and_subordinate_overlap_are_refused(self):
        with (self.root / 'etc/passwd').open('a') as stream:
            stream.write('other:x:2000:100:Other:/var/empty:/sbin/nologin\n')
        with self.assertRaisesRegex(p.PersonalizeError, 'overlaps'): self.run_personalize()
        self.assertFalse((self.root / '.klokast-personalize-pending').exists())

    def test_changed_identity_and_incomplete_copy_are_refused(self):
        identity = self.retained / p.IDENTITY
        identity.write_bytes(b'changed-identity')
        with self.assertRaisesRegex(p.PersonalizeError, 'final-sync receipt'): self.run_personalize()
        self.assertFalse((self.root / '.klokast-personalize-pending').exists())
        original = p.data.read_record(self.retained / '.klokast-final-result.json')
        original['entries'][p.IDENTITY] = p.data.tree(identity, time.monotonic() + 60)
        original['receipt_sha512'] = p.data.digest({k: v for k, v in original.items() if k != 'receipt_sha512'})
        (self.retained / '.klokast-final-result.json').write_text(json.dumps(original))
        self.request['retained_receipt_sha512'] = original['receipt_sha512']
        (self.retained / '.klokast-final-pending').touch()
        with self.assertRaisesRegex(p.PersonalizeError, 'final-sync receipt'): self.run_personalize()

    def test_identity_permissions_and_symlinks_are_refused(self):
        identity = self.retained / p.IDENTITY
        identity.chmod(0o644)
        with self.assertRaisesRegex(p.PersonalizeError, 'not private'): self.run_personalize()
        identity.chmod(0o600)
        outside = self.root.parent / 'outside'; outside.mkdir()
        (self.root / 'etc/network').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(p.PersonalizeError): self.run_personalize()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertTrue((self.root / '.klokast-personalize-pending').exists())

    def test_interruption_poison_prevents_partial_clone_reuse(self):
        with patch.object(p, 'put', side_effect=InterruptedError('test interruption')):
            with self.assertRaises(InterruptedError): self.run_personalize()
        with self.assertRaisesRegex(p.PersonalizeError, 'interrupted'): self.run_personalize()
        self.assertFalse((self.root / 'etc/klokast-personalization.json').exists())

    def test_changed_or_unrecorded_ssh_key_refused_before_writes(self):
        key = self.retained / 'platform-ssh-rsa'
        key.write_bytes((self.retained / 'platform-ssh-ed25519').read_bytes())
        with self.assertRaisesRegex(p.PersonalizeError, 'SSH host key'):
            self.run_personalize()
        self.assertFalse((self.root / '.klokast-personalize-pending').exists())
        final_path = self.retained / '.klokast-final-result.json'
        final = p.data.read_record(final_path)
        final['entries']['platform-ssh-rsa'] = p.data.tree(key, time.monotonic() + 60)
        final['receipt_sha512'] = p.data.digest({k: v for k, v in final.items() if k != 'receipt_sha512'})
        final_path.write_text(json.dumps(final))
        self.request['retained_receipt_sha512'] = final['receipt_sha512']
        with self.assertRaisesRegex(p.PersonalizeError, 'wrong algorithm'):
            self.run_personalize()
        self.assertFalse((self.root / '.klokast-personalize-pending').exists())

    def test_old_contract_cannot_omit_ssh_identity(self):
        self.request['kind'] = 'klokast.vm-personalize.v1'
        with self.assertRaisesRegex(p.PersonalizeError, 'request'):
            self.run_personalize()
        self.assertFalse((self.root / '.klokast-personalize-pending').exists())

    def test_template_host_key_is_refused(self):
        destination = self.root / 'etc/ssh/ssh_host_rsa_key'
        destination.parent.mkdir()
        destination.write_text('unapproved key')
        with self.assertRaisesRegex(p.PersonalizeError, 'generic template contains'):
            self.run_personalize()
        self.assertFalse((self.root / '.klokast-personalize-pending').exists())


if __name__ == '__main__':
    unittest.main()
