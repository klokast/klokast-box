"""Resource ownership, cleanup scopes, grants and host limits."""
from platform_resource_test_support import ResourceTestCase, REPO_ROOT
import io
import unittest
from contextlib import redirect_stderr
import yaml
import platform_resource_compiler as compiler


class ResourceOwnershipTest(ResourceTestCase):
    def test_disabled_nextcloud_v2_compiles_cleanup_scopes_for_deprovision(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "boxes": {
                    "boxa": {
                        "access": {
                            "available_capabilities": ["overlay", "edge-ingress"],
                            "enabled_capabilities": ["overlay", "edge-ingress"],
                        }
                    }
                },
                "apps": {
                    "nextcloud-v2": {
                        "enabled": False,
                        "placement": {"active_master": "boxa", "passive_backup": "boxb"},
                        "resources": {"cloudflare-tunnel-egress": True},
                    }
                },
            }
        )
        compiled = compiler.compile_registry(path, ["nextcloud-v2"], repo_root=REPO_ROOT)
        self.assert_no_raw_rule_arrays(compiled)
        self.assertEqual(compiled["apps"]["nextcloud-v2"]["boxes"], ["boxa", "boxb"])
        self.assertEqual(
            compiled["app_resource_cleanup_scopes"],
            [
                {
                    "schema_version": 1,
                    "node": "boxa",
                    "app": "nextcloud-v2",
                    "host_roles": ["router"],
                    "reason": "disabled-app",
                },
                {
                    "schema_version": 1,
                    "node": "boxb",
                    "app": "nextcloud-v2",
                    "host_roles": ["router"],
                    "reason": "disabled-app",
                },
            ],
        )

    def test_disabled_legacy_app_without_manifest_compiles_cleanup_only(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "apps": {
                    "retained-legacy-app": {
                        "enabled": False,
                        "placement": {
                            "active_master": "boxa",
                            "passive_backup": "boxb",
                        },
                        "resources": {"retained-resource": True},
                        "cleanup": {"required": True},
                    }
                },
            }
        )

        compiled = compiler.compile_registry(path, [], repo_root=REPO_ROOT)

        self.assertNotIn("retained-legacy-app", compiled["manifest_paths"])
        self.assertEqual(
            compiled["apps"]["retained-legacy-app"],
            {
                "enabled": False,
                "runtime_state": "stopped",
                "boxes": ["boxa", "boxb"],
                "placement": {
                    "active_master": "boxa",
                    "passive_backup": "boxb",
                },
                "resources": [],
                "tailnet_resources": [],
                "isolation": "",
                "resource_flags": {"retained-resource": True},
                "controls": {},
                "app_vms": [],
                "managed_iot_devices": [],
            },
        )
        self.assertEqual(len(compiled["app_resource_cleanup_scopes"]), 2)
        self.assertEqual(compiled["app_resource_claims"], [])
        self.assertEqual(compiled["app_resource_effective_files"], [])
        self.assertEqual(compiled["tailnet_resources"], [])
        self.assertEqual(compiled["app_vm_specs"], [])
        self.assertEqual(compiled["managed_iot_devices"], [])

    def test_uninstalling_last_owner_removes_effective_resource(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "apps": {
                    "nextcloud-v2": {
                        "enabled": False,
                        "placement": {"active_master": "boxa", "passive_backup": "boxb"},
                        "resources": {},
                    }
                },
            }
        )
        compiled = compiler.compile_registry(path, [], repo_root=REPO_ROOT)
        self.assertEqual(compiled["app_resource_effective_files"], [])

    def test_exclusive_conflicts_fail_before_apply(self):
        rule = {
            "node": "boxa",
            "app": "app-a",
            "resource": "shared",
            "in_interface": "eth2",
            "out_interface": "eth3",
            "source": "192.168.200.10",
            "destination": "192.168.100.10",
            "protocol": "tcp",
            "ports": [8080],
            "exclusive": True,
            "comment": "app-a-shared",
        }
        other = dict(rule)
        other["app"] = "app-b"
        other["comment"] = "app-b-shared"
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                compiler.build_app_resource_ledger([rule, other])

    def test_duplicate_shareable_claims_create_one_effective_resource_with_two_owners(self):
        rule = dict(self.run_router_rule(), app="app-a", comment="app-a-router")
        other = dict(rule, app="app-b", comment="app-b-router")
        shared = compiler.build_app_resource_ledger([rule, other])["effective_files"]
        self.assertEqual([item["owners"] for item in shared], [["app-a", "app-b"]])
        self.assertIn("klokast-router-forward-", shared[0]["rendered_rule_identity"])
        # Without the second owner, the same effective resource stays with one owner.
        self.assertEqual([item["owners"] for item in compiler.build_app_resource_ledger([rule])["effective_files"]],
                         [["app-a"]])

    def test_disabled_static_site_compiles_single_cleanup_scope(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "apps": {
                    "static-site": {
                        "enabled": False,
                        "placement": {"active_master": "boxa"},
                        "resources": {},
                    }
                },
            }
        )
        compiled = compiler.compile_registry(path, ["static-site"], repo_root=REPO_ROOT)
        self.assert_no_raw_rule_arrays(compiled)
        self.assertEqual(compiled["apps"]["static-site"]["boxes"], ["boxa"])
        self.assertEqual(
            compiled["app_resource_cleanup_scopes"],
            [
                {
                    "schema_version": 1,
                    "node": "boxa",
                    "app": "static-site",
                    "host_roles": ["router"],
                    "reason": "disabled-app",
                }
            ],
        )
        self.assertEqual(
            ",".join(compiler.resource_hosts_for_scope(compiled)),
            "boxa-router",
        )

    def test_disabled_immich_compiles_cleanup_scopes_for_deprovision(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "apps": {
                    "immich": {
                        "enabled": False,
                        "placement": {"active_master": "boxa", "passive_backup": "boxb"},
                    }
                },
            }
        )
        compiled = compiler.compile_registry(path, ["immich"], repo_root=REPO_ROOT)
        self.assert_no_raw_rule_arrays(compiled)
        self.assertEqual(compiled["apps"]["immich"]["boxes"], ["boxa", "boxb"])
        self.assertEqual(
            compiled["app_resource_cleanup_scopes"],
            [
                {
                    "schema_version": 1,
                    "node": "boxa",
                    "app": "immich",
                    "host_roles": ["router"],
                    "reason": "disabled-app",
                },
                {
                    "schema_version": 1,
                    "node": "boxb",
                    "app": "immich",
                    "host_roles": ["router"],
                    "reason": "disabled-app",
                },
            ],
        )


if __name__ == "__main__":
    unittest.main()
