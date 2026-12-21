"""The connector manifest schema v1 (schemas/klokast-connector-manifest-v1.schema.json, plan MANIFEST)."""
from contextlib import redirect_stderr
import copy
import io
import unittest
from platform_resource_test_support import REPO_ROOT
import platform_resource_model as model

# The manifests whose compute needs a removed shared zone VM; the compiler refuses them when enabled.
NOT_DEPLOYABLE = {'bootstrap-iso-debian', 'immich', 'local-ingress', 'music', 'nextcloud-v2', 'static-site'}


def errors(manifest):
    import klokast_instance
    value = {k: v for k, v in manifest.items() if k != '_manifest_path'}
    return klokast_instance.schema_errors(value, klokast_instance.MANIFEST_SCHEMA)


class ManifestSchema(unittest.TestCase):
    def test_the_schema_accepts_exactly_the_deployable_manifests(self):
        apps = sorted(p.parent.name for p in (REPO_ROOT / 'apps').glob('*/platform-resources.yml'))
        self.assertIn('exit-node', apps)
        for app in apps:
            manifest = model.app_manifest(app, repo_root=REPO_ROOT)
            with self.subTest(app=app):
                if app in NOT_DEPLOYABLE:
                    self.assertTrue(errors(manifest))
                else:
                    self.assertEqual(errors(manifest), [])

    def test_unknown_fields_raw_network_and_ops_placement_are_refused(self):
        base = model.app_manifest('exit-node', repo_root=REPO_ROOT)
        cases = {
            '$': lambda m: m.update(owner='smith'),  # an unknown field is reported at its parent
            '$.resources.compute.0.zone': lambda m: m['resources']['compute'][0].update(zone='ops'),
            '$.resources.network.0': lambda m: m['resources']['network'][0].update(ip='10.0.0.1'),
            '$.resources.compute.0': lambda m: m['resources']['compute'][0].update(type='podman_workload'),
            '$.resources.network.0.tcp_ports.0': lambda m: m['resources']['network'][0].update(tcp_ports=[0]),
            '$.resources.tailnet.0.tag_default': lambda m: m['resources']['tailnet'][0].update(tag_default='ops'),
            '$.schema_version': lambda m: m.update(schema_version=2),
        }
        for location, change in cases.items():
            manifest = copy.deepcopy(base); change(manifest)
            with self.subTest(location=location):
                self.assertIn(location, errors(manifest))

    def pilot(self):
        # The exit-node pilot manifest (MOVE-1) with DEC-EXIT-RECIPE and DEC-EXIT-CAPABILITY.
        manifest = copy.deepcopy(model.app_manifest('exit-node', repo_root=REPO_ROOT))
        manifest['resources']['compute'][0]['image'] = {
            'packages': ['tailscale', 'nftables', 'iptables'],
            'files': [{'source': 'vm/exit.openrc', 'target': '/etc/init.d/exit', 'mode': '0755'},
                      {'source': 'vm/exit-start', 'target': '/usr/local/libexec/exit-start', 'mode': '0755'}],
            'service': 'exit'}
        manifest['resources']['network'].append(
            {'id': 'exit-approval', 'type': 'tailnet_exit_node', 'required': True, 'tailnet': 'exit-route',
             'rationale': 'Tailnet members select this VM as their exit node.'})
        return manifest

    def test_the_exit_pilot_types_pass_and_unsafe_file_targets_are_refused(self):
        self.assertEqual(errors(self.pilot()), [])
        for target in ('/etc/klokast-infrastructure.json', '/etc/ssh/sshd_config', '/etc/fstab', '/etc/hostname',
                       '/usr/bin/tailscale', '/root/.profile', '/etc/apk/repositories', '/usr/local/../bin/x'):
            manifest = self.pilot()
            manifest['resources']['compute'][0]['image']['files'][0]['target'] = target
            with self.subTest(target=target):
                self.assertIn('$.resources.compute.0.image.files.0.target', errors(manifest))
        for source in ('../secret', '/etc/passwd', 'vm/../../x'):
            manifest = self.pilot()
            manifest['resources']['compute'][0]['image']['files'][0]['source'] = source
            with self.subTest(source=source):
                self.assertIn('$.resources.compute.0.image.files.0.source', errors(manifest))

    def test_only_a_connector_can_declare_an_image_and_its_vm_has_one_safe_name(self):
        vm = self.pilot()['resources']['compute'][0]
        self.assertEqual(model.app_vm_image('exit-node', {'source': {}}, vm)['service'], 'exit')
        for entry, change, message in (({}, {}, 'only a connector'), ({'source': {}}, {'lv_size': '20G'}, 'lv_size must be 4G'),
                                       ({'source': {}}, {'hostname_suffix': 'ops'}, 'Platform guest'),
                                       ({'source': {}}, {'hostname_suffix': 'my-app'}, 'no dash')):
            stderr = io.StringIO()
            with self.subTest(message=message), redirect_stderr(stderr), self.assertRaises(SystemExit):
                model.app_vm_image('exit-node', entry, dict(vm, **change))
            self.assertIn(message, stderr.getvalue())

    def test_the_compiler_refuses_an_enabled_manifest_that_the_schema_refuses(self):
        manifest = model.app_manifest('exit-node', repo_root=REPO_ROOT)
        model.validate_manifest_schema('exit-node', manifest)
        manifest['resources']['compute'][0]['shell'] = '/bin/sh'
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            model.validate_manifest_schema('exit-node', manifest)
        self.assertIn('refuses $.resources.compute.0', stderr.getvalue())
        self.assertIn('apps/exit-node/platform-resources.yml', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
