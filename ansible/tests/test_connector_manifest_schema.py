"""The connector manifest schema v1 (schemas/klokast-connector-manifest-v1.schema.json, plan MANIFEST)."""
from contextlib import redirect_stderr
import copy
import io
import unittest
import yaml
from connector_fixture import EXIT_MANIFEST, MANIFESTS
from platform_resource_test_support import REPO_ROOT
import platform_resource_model as model


def errors(manifest):
    import klokast_instance
    value = {k: v for k, v in manifest.items() if k != '_manifest_path'}
    return klokast_instance.schema_errors(value, klokast_instance.MANIFEST_SCHEMA)


class ManifestSchema(unittest.TestCase):
    def test_the_schema_accepts_each_connector_and_the_base_has_no_manifest(self):
        for app, text in MANIFESTS.items():
            with self.subTest(connector=app):
                self.assertEqual(errors(yaml.safe_load(text)), [])
        self.assertEqual(list((REPO_ROOT / 'apps').glob('*/platform-resources.yml')), [])

    def test_unknown_fields_raw_network_and_ops_placement_are_refused(self):
        base = self.pilot()
        cases = {
            '$': lambda m: m.update(owner='smith'),  # an unknown field is reported at its parent
            '$.resources.compute.0.zone': lambda m: m['resources']['compute'][0].update(zone='ops'),
            '$.resources.network.0': lambda m: m['resources']['network'][0].update(ip='10.0.0.1'),
            '$.resources.compute.0': lambda m: m['resources']['compute'][0].update(type='podman_workload'),
            '$.resources.network.0.tcp_ports.0': lambda m: m['resources']['network'][0].update(tcp_ports=[0]),
            '$.resources.tailnet.0': lambda m: m['resources']['tailnet'][0].update(tag='tag:app-exit-node'),
            '$.schema_version': lambda m: m.update(schema_version=2),
        }
        for location, change in cases.items():
            manifest = copy.deepcopy(base); change(manifest)
            with self.subTest(location=location):
                self.assertIn(location, errors(manifest))

    def test_no_manifest_text_can_control_a_terminal(self):
        import klokast_instance
        for text in ('Clean.\\e[2K\\e[1A', 'Clean.\\u202eevil', 'One line.\\nAnother line.', '\\x9b2J'):
            manifest = EXIT_MANIFEST.replace('Tailnet members select this VM as their exit node.', '"' + text + '"')
            self.assertNotEqual(manifest, EXIT_MANIFEST)
            with self.subTest(text=text), self.assertRaises(klokast_instance.InstanceError) as caught:
                klokast_instance.read_manifest(manifest, 'exit-node@test')
            self.assertIn('exit-node@test has a control or format character in', str(caught.exception))
            self.assertTrue(str(caught.exception).isprintable())
        with self.assertRaisesRegex(klokast_instance.InstanceError, 'control or format character'):
            klokast_instance.read_manifest('app: x\n"\\u202ekey": 1\n', 'x@test')

    def pilot(self):
        # The manifest of the exit-node connector (MOVE-1), as the connector repository holds it.
        return yaml.safe_load(EXIT_MANIFEST)

    def test_the_exit_pilot_types_pass_and_unsafe_file_targets_are_refused(self):
        self.assertEqual(errors(self.pilot()), [])
        for target in ('/etc/klokast-infrastructure.json', '/etc/ssh/sshd_config', '/etc/fstab', '/etc/hostname',
                       '/usr/bin/tailscale', '/root/.profile', '/etc/apk/repositories', '/usr/local/../bin/x',
                       '/etc//passwd', '/etc//ssh/sshd_config', '/etc/passwd/', '/etc/hostname/', '/usr/local//x'):
            manifest = self.pilot()
            manifest['resources']['compute'][0]['image']['files'][0]['target'] = target
            with self.subTest(target=target):
                self.assertIn('$.resources.compute.0.image.files.0.target', errors(manifest))
        for source in ('../secret', '/etc/passwd', 'vm/../../x'):
            manifest = self.pilot()
            manifest['resources']['compute'][0]['image']['files'][0]['source'] = source
            with self.subTest(source=source):
                self.assertIn('$.resources.compute.0.image.files.0.source', errors(manifest))

    def test_only_an_internet_grant_takes_port_ranges(self):
        manifest = self.pilot()
        manifest['resources']['network'][0].update(tcp_ports=[80, '1024-65535'], udp_ports=['1024-65535'])
        self.assertEqual(errors(manifest), [])
        for value in ('1024-', '0-90', '01-90', '1024:65535', '80', '100000-100001'):
            manifest['resources']['network'][0]['tcp_ports'] = [value]
            with self.subTest(value=value):
                self.assertTrue(errors(manifest))
        manifest = self.pilot()
        manifest['resources']['tailnet'][0]['grants'] = [{'src': 'group:family', 'tcp_ports': ['1024-65535']}]
        self.assertTrue(errors(manifest))

    def test_a_grant_can_name_the_vms_of_the_same_application(self):
        manifest = self.pilot()
        manifest['resources']['tailnet'][0]['grants'] = [{'src': 'self', 'tcp_ports': [8730]}]
        self.assertEqual(errors(manifest), [])
        for value in ('self-other', 'other', 'self '):
            manifest['resources']['tailnet'][0]['grants'][0]['src'] = value
            with self.subTest(value=value):
                self.assertTrue(errors(manifest))

    def test_a_data_disk_needs_its_vm_and_its_size(self):
        manifest = self.pilot()
        manifest['datasets'] = [{'id': 'chain', 'type': 'durable_user_data', 'rationale': 'Chain.', 'vm': 'exit', 'size': '40G'}]
        self.assertEqual(errors(manifest), [])
        for change in ({'size': '40GiB'}, {'size': '0G'}, {'vm': 'Exit'}):
            broken = self.pilot()
            broken['datasets'] = [dict(manifest['datasets'][0], **change)]
            with self.subTest(change=change):
                self.assertTrue(errors(broken))
        for missing in ('vm', 'size'):
            broken = self.pilot()
            broken['datasets'] = [{k: v for k, v in manifest['datasets'][0].items() if k != missing}]
            with self.subTest(missing=missing):
                self.assertTrue(errors(broken))

    def test_a_parameter_has_its_type_rules_and_can_size_the_data_disk(self):
        good = [{'id': 'prune-mib', 'type': 'integer', 'minimum': 550, 'maximum': 100000, 'default': 10000},
                {'id': 'rpcauth', 'type': 'text', 'max_length': 200},
                {'id': 'lan', 'type': 'boolean', 'default': False},
                {'id': 'mode', 'type': 'enum', 'values': ['a', 'b'], 'default': 'a'}]
        manifest = self.pilot()
        manifest['features'] = good
        manifest['datasets'] = [{'id': 'chain', 'type': 'durable_user_data', 'rationale': 'C.', 'vm': 'exit', 'size_feature': 'prune-mib'}]
        self.assertEqual(errors(manifest), [])
        for index, change in ((0, {'default': None}), (0, {'resource_bindings': {'true': ['exit-egress']}}), (0, {'values': ['a']}),
                              (1, {'max_length': 300}), (1, {'default': 'a b'}), (1, {'minimum': 1}),
                              (2, {'default': 'no'}), (3, {'max_length': 5})):
            broken = copy.deepcopy(manifest)
            broken['features'][index].update(change)
            broken['features'][index] = {k: v for k, v in broken['features'][index].items() if v is not None}
            with self.subTest(index=index, change=change):
                self.assertTrue(errors(broken))
        both = copy.deepcopy(manifest)
        both['datasets'][0]['size'] = '40G'
        self.assertTrue(errors(both))

    def test_a_container_image_has_a_digest_and_a_known_registry(self):
        good = 'ghcr.io/team/app-server@sha256:' + 'a' * 64
        for image, valid in ((good, True), ('docker.io/library/redis@sha256:' + 'a' * 64, True), ('ghcr.io/team/app:v1', False),
                             ('quay.io/team/app@sha256:' + 'a' * 64, False), ('ghcr.io/../app@sha256:' + 'a' * 64, False),
                             ('ghcr.io/team/app@sha256:' + 'a' * 63, False)):
            manifest = yaml.safe_load(EXIT_MANIFEST)
            manifest['resources']['compute'][0]['image']['containers'] = [{'name': 'server', 'image': image}]
            with self.subTest(image=image):
                self.assertEqual(errors(manifest) == [], valid)
        vm = self.pilot()['resources']['compute'][0]
        images = [{'name': 'server', 'image': good}]
        for change, containers, message in (({'lv_size': '12G'}, images, None), ({'lv_size': '65G'}, images, 'from 4G to 64G'),
                                            ({'lv_size': '12G'}, [], 'lv_size must be 4G'), ({}, images * 2, 'its own name')):
            resource = dict(vm, **change, image=dict(vm['image'], **({'containers': containers} if containers else {})))
            with self.subTest(change=change, count=len(containers)):
                if message is None:
                    self.assertEqual(model.app_vm_image('demo', {'source': {}}, resource)['containers'], images)
                    continue
                output = io.StringIO()
                with redirect_stderr(output), self.assertRaises(SystemExit):
                    model.app_vm_image('demo', {'source': {}}, resource)
                self.assertIn(message, output.getvalue())

    def test_only_a_connector_can_declare_an_image_and_its_vm_has_one_safe_name(self):
        vm = self.pilot()['resources']['compute'][0]
        self.assertEqual(model.app_vm_image('exit-node', {'source': {}}, vm)['service'], 'exit-node')
        for entry, change, message in (({}, {}, 'only a connector'), ({'source': {}}, {'lv_size': '20G'}, 'lv_size must be 4G'),
                                       ({'source': {}}, {'hostname_suffix': 'ops'}, 'Platform guest'),
                                       ({'source': {}}, {'hostname_suffix': 'my-app'}, 'no dash')):
            stderr = io.StringIO()
            with self.subTest(message=message), redirect_stderr(stderr), self.assertRaises(SystemExit):
                model.app_vm_image('exit-node', entry, dict(vm, **change))
            self.assertIn(message, stderr.getvalue())

    def test_a_field_that_the_platform_derives_is_refused(self):
        # The end of CONNECTOR-8: version 1 names nothing that has no effect or that the Platform derives.
        import klokast_instance
        fields = {(): ('risk_class', 'default_isolation'),
                  ('compute', 0): ('privilege', 'lifecycle', 'isolation', 'guest_os', 'container_runtime', 'tailnet_tag_default'),
                  ('network', 0): ('required', 'enabled_by_default', 'from_zone'), ('network', 1): ('required', 'enabled_by_default'),
                  ('tailnet', 0): ('required', 'enabled_by_default', 'hostname_pattern', 'tag', 'tag_default', 'tag_pattern')}
        for place, names in fields.items():
            for name in names:
                manifest = self.pilot()
                (manifest['resources'][place[0]][place[1]] if place else manifest)[name] = 'x'
                with self.subTest(name=name, place=place), self.assertRaisesRegex(
                        klokast_instance.InstanceError, "'" + name + "' was unexpected"):
                    klokast_instance.connector_manifest('exit-node', yaml.safe_dump(manifest), 'a' * 40)

    def test_each_vm_answers_the_health_check(self):
        for change, message in ((lambda image: image.pop('operations'), "'operations' is a required property"),
                                (lambda image: image.pop('operation_program'), "'operation_program' is a required property")):
            manifest = self.pilot(); change(manifest['resources']['compute'][0]['image'])
            import klokast_instance
            with self.subTest(message=message), self.assertRaisesRegex(klokast_instance.InstanceError, message):
                klokast_instance.connector_manifest('exit-node', yaml.safe_dump(manifest), 'a' * 40)
        vm = self.pilot()['resources']['compute'][0]
        vm['image']['operations'][0]['id'] = 'status'
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            model.app_vm_image('exit-node', {'source': {}}, vm)
        self.assertIn('the health check needs an operation health with `input: none`', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
