"""Resource model regression tests."""
from platform_resource_test_support import ResourceTestCase, REPO_ROOT
import io
import unittest
from contextlib import redirect_stderr
import platform_resource_model as model
import platform_resource_guests as guests


class ResourceModelTest(ResourceTestCase):
    def test_shared_zone_vm_compute_is_rejected(self):
        manifest = self.user_shell_manifest()
        for zone in ('usr', 'bak', 'dmz', 'iot'):
            for kind in model.SHARED_VM_COMPUTE_TYPES:
                manifest['resources']['compute'] = [{'id': 'runtime', 'type': kind, 'zone': zone}]
                with self.subTest(zone=zone, kind=kind), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    model.refuse_shared_vm_compute('user-shell', manifest)
        manifest['resources']['compute'] = [{'id': 'runtime', 'type': 'app_vm', 'zone': 'usr'}]
        model.refuse_shared_vm_compute('user-shell', manifest)

    def test_dedicated_app_cannot_recreate_fixed_usr_name(self):
        manifest = {'resources': {'compute': [{'id': 'runtime', 'type': 'app_vm', 'zone': 'usr',
                                             'hostname_suffix': 'usr', 'lv_size': model.IMAGE_LV_SIZE,
                                             'image': {'packages': [], 'service': 'demo', 'files': [{'source': 'vm/operation', 'target': '/usr/local/libexec/demo/operation', 'mode': '0755'}],
                                              'operations': [{'id': 'health', 'input': 'none', 'rationale': 'State.'}], 'operation_program': {'path': '/usr/local/libexec/demo/operation', 'user': 'nobody'}}}]}}
        entry = {'enabled': True, 'source': {'repository': 'https://github.com/klokast/demo', 'commit': '0' * 40}, 'app_vms': {'runtime': {'boxa': {'vm_ipv4_address': '192.168.175.20'}}}}
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            guests.selected_app_vms('demo', manifest, entry, ['boxa'], model.load_topology(repo_root=REPO_ROOT))
        self.assertIn('cannot recreate the retired shared usr VM', stderr.getvalue())

    def test_legacy_raw_topology_fields_are_rejected(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        resource = {
            "id": "bad-flow",
            "type": "wan_egress",
            "router": {"in_interface": "eth2"},
            "from_zone": "dmz",
            "tcp_ports": [443],
        }
        stderr = io.StringIO()
        with self.assertRaises(SystemExit), redirect_stderr(stderr):
            model.validate_network_resource_shape("badapp", resource, topology)
        self.assertIn("router", stderr.getvalue())

    def test_app_manifest_cannot_declare_tailnet_tag_ownership(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        manifest = {
            "_manifest_path": "test",
            "resources": {
                "tailnet": [
                    {
                        "id": "bad-ingress",
                        "tag_default": "tag:bad",
                        "tag_owners": ["tag:vm"],
                    }
                ]
            },
        }
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_manifest_resources("badapp", manifest, topology)

    def test_app_manifest_cannot_use_reserved_control_tailnet_tag(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        manifest = {
            "_manifest_path": "test",
            "resources": {
                "tailnet": [
                    {
                        "id": "bad-ingress",
                        "tag_default": "tag:vpn-egress",
                    }
                ]
            },
        }
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_manifest_resources("badapp", manifest, topology)

    def test_app_manifest_cannot_default_app_vm_to_reserved_control_tailnet_tag(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        manifest = {
            "_manifest_path": "test",
            "resources": {
                "compute": [
                    {
                        "id": "bad-vm",
                        "type": "app_vm",
                        "zone": "dmz",
                        "tailnet_tag_default": "tag:ops",
                    }
                ]
            },
        }
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_manifest_resources("badapp", manifest, topology)

    def test_app_manifest_cannot_place_privileged_builder_directly(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        manifest = {
            "_manifest_path": "test",
            "resources": {
                "compute": [
                    {
                        "id": "bad-builder",
                        "type": "ephemeral_privileged_builder",
                        "zone": "bak",
                        "builder_host": "boxa-bak",
                    }
                ]
            },
        }
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_manifest_resources("badapp", manifest, topology)

    def test_app_manifest_rejects_unknown_resource_section(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        manifest = {
            "_manifest_path": "test",
            "resources": {
                "network": [],
                "sudoers": [{"id": "bad"}],
            },
        }
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_manifest_resources("badapp", manifest, topology)

    def test_app_manifest_accepts_a_strict_dataset_catalog_entry(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        manifest = {
            "_manifest_path": "test",
            "datasets": [
                {
                    "id": "library",
                    "type": "durable_user_data",
                    "rationale": "Preserve user media after service removal.",
                }
            ],
            "resources": {},
        }
        model.validate_manifest_resources("music", manifest, topology)

    def test_app_manifest_rejects_a_duplicate_dataset_id(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        dataset = {
            "id": "library",
            "type": "durable_user_data",
            "rationale": "Preserve user media after service removal.",
        }
        manifest = {
            "_manifest_path": "test",
            "datasets": [dataset, dict(dataset)],
            "resources": {},
        }
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_manifest_resources("music", manifest, topology)

    def test_app_manifest_rejects_unknown_compute_field(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        manifest = {
            "_manifest_path": "test",
            "resources": {
                "compute": [
                    {
                        "id": "runtime",
                        "type": "podman_workload",
                        "zone": "bak",
                        "shell_command": "doas nft flush ruleset",
                    }
                ]
            },
        }
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_manifest_resources("badapp", manifest, topology)

    def test_app_manifest_rejects_unknown_tailnet_grant_field(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        manifest = {
            "_manifest_path": "test",
            "resources": {
                "tailnet": [
                    {
                        "id": "ingress",
                        "tag_default": "tag:bad",
                        "grants": [
                            {
                                "src": "group:family",
                                "ports": [443],
                                "users": ["root"],
                            }
                        ],
                    }
                ]
            },
        }
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_manifest_resources("badapp", manifest, topology)

    def test_unknown_zone_is_rejected(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        resource = {
            "id": "bad-flow",
            "type": "wan_egress",
            "from_zone": "internet",
            "tcp_ports": [443],
        }
        stderr = io.StringIO()
        with self.assertRaises(SystemExit), redirect_stderr(stderr):
            model.validate_network_resource_shape("badapp", resource, topology)
        self.assertIn("bad-flow.from_zone", stderr.getvalue())

    def test_ops_role_hostname_is_not_accepted_as_box_name(self):
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                model.validate_box("boxa-ops", "apps.example.placement.active_master")


if __name__ == "__main__":
    unittest.main()
