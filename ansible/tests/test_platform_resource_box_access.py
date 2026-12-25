"""Box access policy, capabilities, shared guests and box-level resources."""
from platform_resource_test_support import ResourceTestCase, REPO_ROOT
import io
import json
import re
import unittest
from contextlib import redirect_stderr
import platform_resource_model as model
import platform_resource_compiler as compiler


class BoxAccessTest(ResourceTestCase):
    def test_selected_capability_is_required_on_every_placement_box(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "boxes": {
                    "boxa": {
                        "access": {
                            "available_capabilities": ["overlay", "edge-ingress"],
                            "enabled_capabilities": ["overlay", "edge-ingress"],
                        }
                    },
                    "boxb": {
                        "access": {
                            "available_capabilities": ["overlay"],
                            "enabled_capabilities": ["overlay"],
                        }
                    },
                },
                "apps": {
                    "nextcloud": {
                        "enabled": True,
                        "placement": {"active_master": "boxa", "passive_backup": "boxb"},
                        "resources": {"cloudflare-tunnel-egress": True},
                    }
                },
            }
        )
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                compiler.compile_registry(path, ["nextcloud"], repo_root=REPO_ROOT)

    def test_required_capability_fails_closed(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "apps": {
                    "static-site": {
                        "enabled": True,
                        "placement": {"active_master": "boxa"},
                        "resources": {},
                    }
                },
            }
        )
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                compiler.compile_registry(path, ["static-site"], repo_root=REPO_ROOT)

    def test_registry_rejects_the_removed_shared_guests_field(self):
        for shared_guests, expected in (
            ({"iot": {"runtime_state": "stopped"}}, "unsupported field(s): shared_guests"),
        ):
            with self.subTest(shared_guests=shared_guests):
                path = self.write_registry(
                    {
                        "schema_version": 1,
                        "apps": {},
                        "boxes": {"boxa": {"shared_guests": shared_guests}},
                    }
                )
                with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()) as stderr:
                    compiler.compile_registry(path, [], repo_root=REPO_ROOT)
                self.assertIn(expected, stderr.getvalue())

    def test_box_config_compile_tolerates_missing_manifest_for_stopped_app(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "apps": {
                    "private-missing-app": {
                        "enabled": True,
                        "runtime_state": "stopped",
                    }
                },
                "boxes": {"boxa": {"dhcp_reservations": []}},
            }
        )

        compiled = compiler.compile_box_registry_plan(path, repo_root=REPO_ROOT)
        self.assertEqual(compiled["box_configs"]["boxa"]["dhcp_reservations"], [])

    def test_box_dhcp_reservation_compiles_without_apps(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "boxes": {
                    "boxa": {
                        "dhcp_reservations": [
                            {
                                "hostname": "flint2",
                                "mac": "02:00:00:00:00:01",
                                "ipv4_address": "10.10.30.2",
                            }
                        ],
                    }
                },
            }
        )
        compiled = compiler.compile_registry(path, [], repo_root=REPO_ROOT)
        self.assertEqual(compiled["boxes"], [])
        self.assertEqual(
            compiled["box_configs"]["boxa"]["dhcp_reservations"],
            [
                {
                    "hostname": "flint2",
                    "mac": "02:00:00:00:00:01",
                    "ipv4_address": "10.10.30.2",
                }
            ],
        )
        self.assertEqual(
            compiler.router_managed_dhcp_hosts(compiled),
            [
                {
                    "node": "boxa",
                    "name": "flint2",
                    "mac": "02:00:00:00:00:01",
                    "address": "10.10.30.2",
                    "app": "",
                    "resource": "box-dhcp-reservation",
                }
            ],
        )
        self.assertEqual(compiler.boxes_for_scope(compiled), ["boxa"])

    def test_box_dhcp_reservation_rejects_invalid_identity_fields(self):
        cases = [
            ("hostname", "not_a_hostname"),
            ("mac", "not-a-mac"),
            ("ipv4_address", "not-an-ip"),
        ]
        for key, value in cases:
            reservation = {
                "hostname": "flint2",
                "mac": "02:00:00:00:00:01",
                "ipv4_address": "10.10.30.2",
            }
            reservation[key] = value
            path = self.write_registry(
                {
                    "schema_version": 1,
                    "boxes": {
                        "boxa": {
                            "dhcp_reservations": [reservation],
                        }
                    },
                }
            )
            with self.subTest(key=key):
                with self.assertRaises(SystemExit):
                    with redirect_stderr(io.StringIO()):
                        compiler.compile_registry(path, [], repo_root=REPO_ROOT)

    def test_box_access_rejects_enabled_unavailable_capability(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "boxes": {
                    "boxb": {
                        "access": {
                            "available_capabilities": ["overlay"],
                            "enabled_capabilities": ["overlay", "local-lan"],
                        }
                    }
                },
                "apps": {},
            }
        )
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                compiler.compile_registry(path, [], repo_root=REPO_ROOT)

    def test_ap_uplink_box_config_selects_box_without_apps(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "boxes": {
                    "boxa": {
                        "access": {
                            "available_capabilities": [
                                "overlay",
                                "ap-uplink",
                                "direct-egress",
                            ],
                            "enabled_capabilities": [
                                "overlay",
                                "ap-uplink",
                                "direct-egress",
                            ],
                        },
                        "dom0_bridge_ports": {"lan": ["eth2"]},
                    }
                },
                "apps": {},
            }
        )
        compiled = compiler.compile_registry(path, [], repo_root=REPO_ROOT)

        self.assertEqual(
            compiled["box_configs"]["boxa"]["access"]["enabled_capabilities"],
            ["overlay", "ap-uplink", "direct-egress"],
        )
        self.assertNotIn("policy", compiled["box_configs"]["boxa"]["access"])
        self.assertEqual(
            compiled["box_configs"]["boxa"]["dom0_bridge_ports"],
            {"lan": ["eth2"]},
        )
        self.assertEqual(compiler.boxes_for_scope(compiled), ["boxa"])

    def test_box_access_rejects_prohibited_available_capability(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "boxes": {
                    "boxb": {
                        "access": {
                            "available_capabilities": ["overlay", "direct-egress"],
                            "enabled_capabilities": ["overlay"],
                            "prohibited_capabilities": ["direct-egress"],
                        }
                    }
                },
                "apps": {},
            }
        )
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                compiler.compile_registry(path, [], repo_root=REPO_ROOT)

    def test_box_access_rejects_removed_policy_field(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "boxes": {
                    "boxb": {
                        "access": {
                            "available_capabilities": ["overlay"],
                            "enabled_capabilities": ["overlay"],
                            "policy": {"public-ingress": "direct-ingress"},
                        }
                    }
                },
                "apps": {},
            }
        )
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                compiler.compile_registry(path, [], repo_root=REPO_ROOT)

    def test_box_bridge_ports_reject_unknown_bridge_key(self):
        # dom0 reads none of these keys, so their ports would be ignored.
        for key in ("unknown", "backend", "wan", "ops", "household", "admin", "ap-uplink"):
            with self.subTest(key=key):
                path = self.write_registry(
                    {
                        "schema_version": 1,
                        "boxes": {
                            "boxa": {
                                "dom0_bridge_ports": {
                                    key: ["eth3"],
                                },
                            },
                        },
                        "apps": {},
                    }
                )
                with self.assertRaises(SystemExit):
                    with redirect_stderr(io.StringIO()):
                        compiler.compile_registry(path, [], repo_root=REPO_ROOT)

    def test_bridge_port_keys_are_the_keys_that_dom0_reads(self):
        schema = json.loads((REPO_ROOT / "schemas/klokast-instance-v1.schema.json").read_text())
        substrate = schema["$defs"]["substrate"]["properties"]
        schema_keys = set(substrate["bridge-ports"]["propertyNames"]["enum"])
        dom0_text = (REPO_ROOT / "ansible/inventory-policy/group_vars/dom0.yml").read_text()
        dom0_keys = set(re.findall(r"dom0_bridge_physical_ports\.([a-z-]+)", dom0_text))
        model_keys = model.dom0_bridge_keys(model.load_topology(repo_root=REPO_ROOT))
        self.assertEqual(schema_keys, dom0_keys)
        self.assertEqual(model_keys, dom0_keys)

    def test_box_access_requires_one_exact_configured_box(self):
        compiled = {"box_configs": {"boxa": {}}}
        self.assertEqual(
            compiler.selected_box_access_box(compiled, ["boxa"]), "boxa"
        )
        for requested in ([], ["boxa", "boxb"], ["boxb"]):
            with self.subTest(requested=requested):
                with self.assertRaises(SystemExit):
                    with redirect_stderr(io.StringIO()):
                        compiler.selected_box_access_box(compiled, requested)

    def test_box_access_router_vars_contain_only_selected_router_inputs(self):
        compiled = {
            "compiler_version": model.COMPILER_VERSION,
            "registry_sha512": "a" * 128,
            "managed_iot_devices": [],
            "box_configs": {
                "boxa": {
                    "access": {
                        "available_capabilities": ["overlay"],
                        "enabled_capabilities": ["overlay"],
                        "prohibited_capabilities": ["local-lan"],
                    },
                    "dhcp_reservations": [
                        {
                            "hostname": "device-a",
                            "mac": "02:00:00:00:00:01",
                            "ipv4_address": "192.0.2.1",
                        }
                    ],
                },
                "boxb": {
                    "access": model.default_box_access(),
                    "dhcp_reservations": [],
                },
            },
        }
        value = compiler.box_access_router_vars(compiled, "boxa")
        self.assertEqual(set(value), {
            "platform_resources_box_access", "router_managed_dhcp_hosts",
        })
        self.assertEqual(set(value["platform_resources_box_access"]), {"boxa"})
        self.assertEqual(
            {item["node"] for item in value["router_managed_dhcp_hosts"]},
            {"boxa"},
        )
        runner = {"runner": "192.168.175.11", "runner6": "fd09:bc4e:6b1a:175::11",
                  "router6": "fd09:bc4e:6b1a:175::254/64", "nat_port": 41643}
        compiled["air_ipv6"] = {"boxb": runner}
        self.assertNotIn("router_air_ipv6", compiler.box_access_router_vars(compiled, "boxa"))
        self.assertEqual(compiler.box_access_router_vars(compiled, "boxb")["router_air_ipv6"], runner)

    def test_runner_ipv6_router_input_only_for_a_declared_runner(self):
        # doc/architecture.md#runner-ipv6
        topology = model.load_topology(repo_root=REPO_ROOT)
        registry = {"boxes": {"boxa": {}, "boxb": {}}, "airunners": ["boxb-air"]}
        value = compiler.air_ipv6(registry, topology)
        self.assertEqual(value, {"boxb": {"runner": "192.168.175.11", "runner6": "fd09:bc4e:6b1a:175::11",
                                          "router6": "fd09:bc4e:6b1a:175::254/64", "nat_port": 41643}})
        self.assertEqual(compiler.air_ipv6({"boxes": {"boxa": {}}, "airunners": []}, topology), {})
        self.assertEqual(compiler.air_ipv6({"boxes": {"boxa": {}}, "airunners": ["boxc-air"]}, topology), {})
        for change in ({"ipv6_address": "2001:db8::11"}, {"ipv6_address": "fd09:bc4e:6b1a:176::11"},
                       {"tailscale_nat_port": 41642}, {"tailscale_nat_port": "41643"}):
            broken = dict(topology, air=dict(topology["air"], **change))
            with self.subTest(change=change), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                compiler.air_ipv6(registry, broken)


if __name__ == "__main__":
    unittest.main()
