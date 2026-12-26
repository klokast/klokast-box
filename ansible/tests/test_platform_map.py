#!/usr/bin/env python3
import importlib.util
import hashlib
import json
import os
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "ansible" / "bin" / "platform-map"
sys.path.insert(0, str(REPO_ROOT / "ansible" / "lib"))
import platform_map_summary  # noqa: E402


def load_module():
    loader = SourceFileLoader("platform_map", str(SCRIPT))
    spec = importlib.util.spec_from_loader("platform_map", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class PlatformMapTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.summary = platform_map_summary

    def test_expect_usr_override_is_rejected(self):
        with self.assertRaises(SystemExit):
            self.summary.summarize_box('boxa', tailnet_index={}, remote_facts={},
                                   overrides={'boxes': {'boxa': {'expect_usr': True}}})

    def test_old_map_cannot_emit_fixed_usr_inventory(self):
        summary = self.summarize(expected_app_vms=self.expected_app_vms())
        summary['machines']['usr'] = {'hostname': 'boxa-usr'}
        inventory = self.mod.dynamic_inventory({'boxes': {'boxa': summary}})
        self.assertNotIn('usr', inventory)
        self.assertNotIn('podman_vms', inventory)
        self.assertNotIn('boxa-usr', inventory['_meta']['hostvars'])
        self.assertIn('boxa-usr-alice', inventory['app_vms']['hosts'])

    def peer(self, hostname, tags=None, online=True):
        return {
            "name": hostname,
            "hostname": hostname,
            "dns_name": f"{hostname}.example.ts.net",
            "names": [hostname, f"{hostname}.example.ts.net"],
            "online": online,
            "tags": sorted(tags or []),
            "tailscale_ips": [],
        }

    def test_cloud_provider_catalog_is_strict_and_has_initial_entries(self):
        self.assertEqual(set(self.mod.CLOUD_PROVIDERS), {"hetzner", "vultr"})
        self.assertEqual(self.mod.CLOUD_PROVIDERS["hetzner"]["domain"], "hetzner.com")
        self.assertEqual(self.mod.CLOUD_PROVIDERS["vultr"]["domain"], "vultr.com")
        with self.assertRaises(SystemExit):
            self.mod.validate_cloud_provider_catalog(
                {"vultr": {"name": "vultr", "domain": "vultr.com", "comment": "", "region": "icn"}}
            )

    def test_supported_cloud_ops_hosts_are_not_discovered_as_boxes(self):
        tailnet = {
            "peers": [
                self.peer("boxa-ops", ["tag:ops"]),
                self.peer("vultr-ops", ["tag:infra"]),
                self.peer("hetzner-ops", ["tag:infra"]),
            ]
        }
        self.assertEqual(self.mod.discover_boxes_from_tailnet(tailnet), ["boxa"])

    def observation_source(self):
        peers = [
            self.peer("boxa-router", ["tag:vm"]),
            self.peer("boxa-dom0", ["tag:dom0"]),
        ]
        return {
            "schema_version": 1,
            "generated_at": "2026-08-10T12:00:00Z",
            "source_host": "boxa-ops",
            "deployment_server": {
                "hostname": "boxa-ops",
                "user": "private-user",
                "provider": {"public_ipv4": "192.0.2.10", "location": {"city": "Private"}},
            },
            "tailnet": {
                "available": True,
                "magicdns_suffix": "private.example.ts.net",
                "peers": peers,
            },
            "boxes": {
                "boxa": {
                    "name": "boxa",
                    "overrides": {"site": "private-site"},
                    "podman": {"bak": {"containers": [{"name": "private-container"}]}},
                    "dom0": {
                        "reachable": True,
                        "storage": {"logical_volumes": [{"name": "private-volume"}]},
                        "xen": {
                            "available": True,
                            "domains": [
                                {"name": "Domain-0", "id": 0, "memory_mib": 1024, "vcpus": 2, "state": "r-----", "time_s": "1.0"},
                                {"name": "router", "id": 1, "memory_mib": 512, "vcpus": 1, "state": "-b----", "time_s": "1.0"},
                            ],
                            "config_files": ["/etc/xen/router.cfg", "/etc/xen/bak.cfg"],
                            "autostart_files": ["/etc/xen/auto/router.cfg"],
                            "expected_guests": {"router": {"private": "desired-state"}},
                        },
                    },
                    "findings": [{"message": "private log-like detail"}],
                }
            },
            "findings": [],
            "warnings": ["private warning"],
            "artifact_dir": "/private/path",
        }

    def write_source(self, value):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(directory))
        path = directory / "current.json"
        path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return path

    def test_observation_export_is_deterministic_redacted_and_separates_xen_state(self):
        source = self.observation_source()
        path = self.write_source(source)
        first = self.mod.export_observation(path)
        second = self.mod.export_observation(path)
        self.assertEqual(first, second)
        self.assertEqual(first["source_map_sha512"], hashlib.sha512(path.read_bytes()).hexdigest())
        self.assertEqual(first["boxes"][0]["configured_guests"], ["bak", "router"])
        self.assertEqual(first["boxes"][0]["autostart_guests"], ["router"])
        self.assertEqual(first["boxes"][0]["running_guests"], ["router"])
        encoded = json.dumps(first, sort_keys=True)
        for sensitive in ("private-user", "192.0.2.10", "Private", "private-container", "private-volume", "desired-state", "/private/path"):
            self.assertNotIn(sensitive, encoded)
        unhashed = dict(first)
        generation = unhashed.pop("generation_sha512")
        self.assertEqual(generation, self.mod.canonical_observation_hash(unhashed))

    def test_observation_export_rejects_duplicate_tailnet_identity(self):
        source = self.observation_source()
        source["tailnet"]["peers"].append(self.peer("boxa-router", ["tag:vm"]))
        with self.assertRaises(SystemExit):
            self.mod.export_observation(self.write_source(source))

    def test_observation_export_rejects_ambiguous_controller_and_bad_xen_path(self):
        source = self.observation_source()
        source["deployment_server"]["hostname"] = "boxb-ops"
        with self.assertRaises(SystemExit):
            self.mod.export_observation(self.write_source(source))
        source = self.observation_source()
        source["boxes"]["boxa"]["dom0"]["xen"]["autostart_files"] = ["/etc/xen/router.cfg"]
        with self.assertRaises(SystemExit):
            self.mod.export_observation(self.write_source(source))

    def test_observation_export_rejects_source_symlink(self):
        target = self.write_source(self.observation_source())
        link = target.parent / "link.json"
        link.symlink_to(target)
        with self.assertRaises(SystemExit):
            self.mod.export_observation(link)

    def tailnet_index(
        self,
        include_app_vm=True,
        app_vm_tags=None,
        include_ops=True,
        include_oob=False,
        extra_peers=None,
    ):
        peers = [
            self.peer("boxa-dom0", ["tag:dom0"]),
            self.peer("boxa-router", ["tag:vm"]),
        ]
        if include_ops:
            peers.append(self.peer("boxa-ops", ["tag:ops"]))
        if include_oob:
            peers.append(self.peer("oob", ["tag:oob"]))
        if include_app_vm:
            peers.append(
                self.peer(
                    "boxa-usr-alice",
                    app_vm_tags or ["tag:user-shell-alice", "tag:vm"],
                )
            )
        peers.extend(extra_peers or [])
        return self.summary.peer_index({"peers": peers})

    def dom0_fact(self, include_ops=True, include_app_domain=True):
        expected_guests = {
            "router": {"guest_name": "router", "memory_mb": 512, "vcpus": 1, "autostart": True},
        }
        live_domains = [
            "Name                                        ID   Mem VCPUs      State   Time(s)",
            "Domain-0                                     0  1024     2     r-----      10.0",
            "router                                       1   512     1     -b----       1.0",
        ]
        if include_ops:
            expected_guests["ops"] = {"guest_name": "ops", "memory_mb": 4096, "vcpus": 2, "autostart": True}
            live_domains.append("ops                                          6  4096     2     -b----       1.0")
        if include_app_domain:
            live_domains.append("usr-alice                                    7  4096     4     -b----       1.0")
        return {
            "inventory_hostname": "boxa-dom0",
            "xen": {
                "expected_guests": expected_guests,
                "xl_info_rc": "0",
                "xl_info_stdout": "total_memory           : 32768\nfree_memory            : 8192\n",
                "xl_list_stdout": "\n".join(live_domains),
            },
        }

    def expected_app_vms(self):
        return {
            "boxa-usr-alice": {
                "node": "boxa",
                "app": "user-shell",
                "resource": "user-runtime",
                "hostname": "boxa-usr-alice",
                "tailnet_hostname": "boxa-usr-alice",
                "guest_name": "usr-alice",
                "user_slug": "alice",
                "tailscale_login": "alice@example.com",
                "site_role": "active",
                "zone": "usr",
                "vm_ipv4_address": "192.168.175.20",
                "expected_tags": ["tag:user-shell-alice", "tag:vm"],
                "memory_mb": 4096,
                "vcpus": 4,
                "autostart": True,
            }
        }

    def summarize(
        self,
        expected_app_vms=None,
        expected_tailnet_hostnames=None,
        app_vm_tags=None,
        include_app_vm=True,
        include_ops=True,
        include_oob=False,
        extra_peers=None,
        devices_known=True,
    ):
        def index(include_app_vm):
            return self.tailnet_index(
                include_app_vm=include_app_vm,
                app_vm_tags=app_vm_tags,
                include_ops=include_ops,
                include_oob=include_oob,
                extra_peers=extra_peers,
            )
        return self.summary.summarize_box(
            "boxa",
            # The Tailnet policy hides an app VM from the controller; only the device list shows it.
            tailnet_index=index(False),
            device_index=index(include_app_vm) if devices_known else None,
            remote_facts={"boxa-dom0": self.dom0_fact(include_ops=include_ops)},
            overrides={},
            expected_app_vms=expected_app_vms or {},
            expected_tailnet_hostnames=expected_tailnet_hostnames or set(),
        )

    def test_expected_app_vm_xen_domain_validates_cleanly(self):
        summary = self.summarize(expected_app_vms=self.expected_app_vms())
        codes = [item["code"] for item in summary["findings"]]
        self.assertNotIn("unmanaged_xen_domain", codes)
        self.assertNotIn("unexpected_tailscale_machine", codes)
        self.assertTrue(summary["app_vms"]["boxa-usr-alice"]["tailscale"]["tags_ok"])
        self.assertTrue(summary["app_vms"]["boxa-usr-alice"]["xen"]["running"])

    def test_an_absent_app_vm_is_reported_and_an_unknown_one_is_not(self):
        summary = self.summarize(expected_app_vms=self.expected_app_vms(), include_app_vm=False)
        self.assertEqual([item["code"] for item in summary["findings"] if item["scope"] == "boxa-usr-alice"],
                         ["missing_tailscale_machine", "vm_not_enrolled_to_tailscale"])
        summary = self.summarize(expected_app_vms=self.expected_app_vms(), devices_known=False)
        self.assertEqual([item for item in summary["findings"] if item["scope"] == "boxa-usr-alice"], [])
        self.assertIsNone(summary["app_vms"]["boxa-usr-alice"]["tailscale"]["present"])
        self.assertTrue(summary["app_vms"]["boxa-usr-alice"]["xen"]["running"])

    def build_with_devices(self, returncode, stdout="", stderr=""):
        """Build a map whose controller sees no app VM; the arguments are the result of ts-devices-list."""
        plan = {"platform_map": {"app_vms": list(self.expected_app_vms().values())}}
        result = self.mod.subprocess.CompletedProcess(["doas"], returncode, stdout=stdout, stderr=stderr)
        with patch.object(self.mod, "collect_local_facts", return_value={}), \
                patch.object(self.mod, "run_command", return_value=result) as run:
            summary = self.mod.build_summary(
                boxes=["boxa"], tailnet={"peers": [self.peer("oob", ["tag:oob"])]},
                remote_facts={"boxa-dom0": self.dom0_fact()}, overrides={}, platform_resources_plan=plan,
                artifact_dir=Path("/nonexistent"), probe_oob_ssh=False, warnings=[])
        run.assert_called_once_with(["doas", "-n", "/usr/local/sbin/ts-devices-list"], timeout=60)
        return summary

    def test_the_device_list_shows_an_app_vm_that_the_controller_cannot_reach(self):
        device = {"hostname": "boxa-usr-alice", "name": "boxa-usr-alice.example.ts.net", "connectedToControl": True,
                  "tags": ["tag:user-shell-alice", "tag:vm"]}
        summary = self.build_with_devices(0, stdout=json.dumps({"devices": [device]}))
        self.assertEqual(summary["boxes"]["boxa"]["app_vms"]["boxa-usr-alice"]["tailscale"],
                         {"present": True, "online": True, "dns_name": "boxa-usr-alice.example.ts.net",
                          "tags": ["tag:user-shell-alice", "tag:vm"], "missing_tags": [], "tags_ok": True})
        self.assertNotIn("boxa-usr-alice", [item["scope"] for item in self.mod.all_findings(summary)])
        self.assertEqual(summary["findings"], [])

    def test_a_leftover_machine_that_the_controller_cannot_reach_is_undeclared(self):
        def device(name, hostname, online):
            return {"hostname": hostname, "name": name + ".example.ts.net", "connectedToControl": online, "tags": ["tag:app-demo"]}
        devices = [device("boxa-usr-alice", "boxa-usr-alice", True), device("boxa-old", "boxa-old", False),
                   # A second identity of a declared VM keeps its hostname; its Tailnet name differs.
                   device("boxa-usr-alice-1", "boxa-usr-alice", False), device("boxb-old", "boxb-old", True)]
        summary = self.build_with_devices(0, stdout=json.dumps({"devices": devices}))
        self.assertEqual([item["scope"] for item in self.mod.all_findings(summary) if item["code"] == "unexpected_tailscale_machine"],
                         ["boxa-old", "boxa-usr-alice-1"])
        self.assertTrue(summary["boxes"]["boxa"]["app_vms"]["boxa-usr-alice"]["tailscale"]["online"])

    def test_a_failed_device_list_is_an_unknown_state_with_its_native_error(self):
        for returncode, stdout, stderr, expected in (
                (22, "", "curl: (22) The requested URL returned error: 403", "exit status 22: curl: (22) The requested URL returned error: 403"),
                (0, "{}", "", "gave no device list: KeyError 'devices'")):
            with self.subTest(expected=expected):
                summary = self.build_with_devices(returncode, stdout, stderr)
                self.assertEqual([item["code"] for item in summary["findings"]], ["tailnet_devices_unavailable"])
                self.assertIn(expected, summary["findings"][0]["message"])
                self.assertNotIn("boxa-usr-alice", [item["scope"] for item in self.mod.all_findings(summary)])

    def test_stopped_expected_app_vm_can_be_offline_and_absent(self):
        expected = self.expected_app_vms()
        expected["boxa-usr-alice"]["runtime_state"] = "stopped"
        expected["boxa-usr-alice"]["autostart"] = False
        summary = self.summary.summarize_box(
            "boxa",
            tailnet_index=self.tailnet_index(include_app_vm=False),
            device_index=self.tailnet_index(include_app_vm=False),
            remote_facts={
                "boxa-dom0": self.dom0_fact(include_app_domain=False),
            },
            overrides={},
            expected_app_vms=expected,
            expected_tailnet_hostnames=set(),
        )
        codes = [item["code"] for item in summary["findings"]]
        self.assertNotIn("missing_tailscale_machine", codes)
        self.assertNotIn("offline_tailscale_machine", codes)
        self.assertNotIn("missing_xen_domain", codes)
        self.assertFalse(summary["app_vms"]["boxa-usr-alice"]["xen"]["running"])

    def test_guest_without_declared_size_counts_at_its_live_memory(self):
        fact = self.dom0_fact(include_app_domain=False)
        del fact["xen"]["expected_guests"]["router"]["memory_mb"]
        del fact["xen"]["expected_guests"]["router"]["vcpus"]
        fact["xen"]["xl_list_stdout"] = fact["xen"]["xl_list_stdout"].replace(
            "router                                       1   512", "router                                       1   768")
        summary = self.summary.summarize_box(
            "boxa",
            tailnet_index=self.tailnet_index(include_app_vm=False),
            remote_facts={"boxa-dom0": fact},
            overrides={},
        )
        self.assertEqual(
            summary["capacity"]["memory"]["expected_guest_memory_mib"],
            768 + 4096,
        )

    def test_platform_map_app_vm_plan_preserves_runtime_state(self):
        plan = {
            "platform_map": {
                "app_vms": [
                    {
                        "node": "boxa",
                        "hostname": "boxa-usr-alice",
                        "tailnet_hostname": "boxa-usr-alice",
                        "guest_name": "usr-alice",
                        "runtime_state": "stopped",
                    }
                ]
            }
        }
        app_vms = self.summary.platform_map_app_vms_from_plan(plan)
        self.assertEqual(app_vms[0]["runtime_state"], "stopped")

    def test_absent_optional_ops_vm_does_not_create_missing_findings(self):
        summary = self.summarize(include_ops=False, include_app_vm=False)
        scopes = [item["scope"] for item in summary["findings"]]
        self.assertNotIn("boxa-ops", scopes)
        self.assertNotIn("ops", summary["machines"])

    def test_absent_optional_usr_vm_does_not_create_missing_findings(self):
        summary = self.summarize(
            include_ops=False,
            include_app_vm=False,
        )
        scopes = [item["scope"] for item in summary["findings"]]
        self.assertNotIn("boxa-usr", scopes)
        self.assertNotIn("usr", summary["machines"])

    def test_unknown_oob_physical_connection_is_informational(self):
        summary = self.summarize(include_app_vm=False, include_oob=True)
        codes = [item["code"] for item in summary["findings"]]
        self.assertNotIn("oob_connected_box_unknown", codes)

    def test_unexpected_app_vm_xen_domain_is_reported_without_compiled_state(self):
        summary = self.summarize()
        findings = [
            item
            for item in summary["findings"]
            if item["code"] == "unmanaged_xen_domain"
        ]
        self.assertEqual(len(findings), 1)
        self.assertIn("usr-alice", findings[0]["message"])

    def test_app_vm_tailnet_tags_are_checked_against_compiled_expectations(self):
        summary = self.summarize(
            expected_app_vms=self.expected_app_vms(),
            app_vm_tags=["tag:vm"],
        )
        findings = [
            item
            for item in summary["findings"]
            if item["code"] == "app_vm_tailnet_tags_mismatch"
        ]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["missing_tags"], ["tag:user-shell-alice"])

    def test_expected_app_vms_can_be_loaded_from_platform_resource_plan(self):
        plan = {
            "platform_map": {
                "app_vms": [
                    {
                        "node": "boxa",
                        "app": "user-shell",
                        "resource": "user-runtime",
                        "hostname": "boxa-usr-alice",
                        "tailnet_hostname": "boxa-usr-alice",
                        "guest_name": "usr-alice",
                        "user_slug": "alice",
                        "expected_tags": ["tag:vm", "tag:user-shell-alice"],
                        "memory_mb": 4096,
                        "vcpus": 4,
                        "autostart": True,
                    }
                ]
            }
        }
        by_box = self.summary.expected_app_vms_by_box_from_plans([plan])
        self.assertEqual(by_box["boxa"]["boxa-usr-alice"]["guest_name"], "usr-alice")
        self.assertEqual(
            by_box["boxa"]["boxa-usr-alice"]["expected_tags"],
            ["tag:user-shell-alice", "tag:vm"],
        )

    def test_expected_resource_tailnet_hosts_are_not_unexpected(self):
        summary = self.summarize(
            include_app_vm=False,
            include_ops=False,
            expected_tailnet_hostnames={"boxa-audio", "boxa-music"},
            extra_peers=[
                self.peer("boxa-audio", ["tag:streamer"]),
                self.peer("boxa-music", ["tag:music"]),
            ],
        )
        findings = [
            item
            for item in summary["findings"]
            if item["code"] == "unexpected_tailscale_machine"
        ]
        self.assertEqual(findings, [])

    def test_declared_air_vm_is_required_and_exactly_tagged(self):
        guest = {'node': 'boxa', 'hostname': 'boxa-air', 'guest_name': 'air', 'memory_mb': 4096, 'vcpus': 2}
        declared = {'air': guest}
        missing = self.summary.summarize_box('boxa', tailnet_index={}, remote_facts={}, overrides={}, expected_air=declared)
        self.assertIn('boxa-air', missing['expected_hosts'])
        inventory = self.mod.dynamic_inventory({'boxes': {'boxa': missing}})
        self.assertEqual(inventory['air']['hosts'], ['boxa-air'])
        self.assertTrue(any(f['scope'] == 'boxa-air' and f['code'] == 'missing_tailscale_machine' for f in missing['findings']))
        peer = self.peer('boxa-air', ['tag:airunner', 'tag:ops'])
        wrong = self.summary.summarize_box('boxa', tailnet_index={'boxa-air': peer}, remote_facts={}, overrides={}, expected_air=declared)
        self.assertTrue(any(f['code'] == 'airunner_tags' for f in wrong['findings']))
        plans = [{'box_configs': {'boxa': {}}, 'platform_map': {'airunners': [guest]}},
                 {'box_configs': {'boxa': {}}, 'platform_map': {'airunners': []}}]
        self.assertEqual(self.summary.expected_air_by_box_from_plans(plans), {})

    def test_retired_runner_container_names_are_unexpected(self):
        summary = self.summarize(
            include_app_vm=False,
            extra_peers=[
                self.peer("boxa-ops-airunner", ["tag:airunner"]),
                self.peer("boxa-ops-airunner-candidate", ["tag:infra"]),
            ],
        )
        findings = [
            item
            for item in summary["findings"]
            if item["code"] == "unexpected_tailscale_machine"
        ]
        self.assertEqual(len(findings), 2)

    def test_expected_tailnet_hosts_load_from_platform_resource_plan(self):
        plan = {
            "tailnet_resources": [
                {"node": "boxa", "hostname": "boxa-music"},
                {"node": "", "hostname": "photos"},
                {"node": "boxa", "hostname": "{box}-usr-{slug}"},
            ],
            "platform_map": {
                "managed_iot_devices": [
                    {"node": "boxa", "hostname": "boxa-audio"},
                ],
            },
        }
        by_box = self.summary.expected_tailnet_hostnames_by_box_from_plans([plan])
        self.assertEqual(by_box["boxa"], {"boxa-audio", "boxa-music"})

    def test_ansible_control_path_dir_stays_short(self):
        path = self.mod.ansible_ssh_control_path_dir()
        self.assertEqual(path, Path("/tmp") / f"klokast-platform-map-ssh-{os.getuid()}")
        self.assertLess(len(str(path / "31b2341e46.YQuNWlZVxP8dQpgh")), 100)

    def test_refresh_invalidates_prior_summary_and_host_facts(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            artifact_dir = Path(raw_directory)
            output = artifact_dir / "current.json"
            hosts = artifact_dir / "hosts"
            hosts.mkdir()
            output.write_text('{"generated_at":"old"}\n', encoding="utf-8")
            (hosts / "boxa-dom0.json").write_text('{"old":true}\n', encoding="utf-8")
            override = artifact_dir / "overrides.yml"
            override.write_text("boxes: {}\n", encoding="utf-8")

            self.mod.prepare_refresh_artifacts(artifact_dir, output)

            self.assertFalse(output.exists())
            self.assertEqual(list(hosts.glob("*.json")), [])
            self.assertTrue(override.exists())

    def test_ansible_collection_has_bounded_ssh_connections(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            artifact_dir = Path(raw_directory)
            warnings = []
            completed = self.mod.subprocess.CompletedProcess([], 0)
            with (
                patch.object(self.mod, "shutil_which", return_value=True),
                patch.object(self.mod, "render_inventory"),
                patch.object(self.mod, "run_command", return_value=completed) as run,
            ):
                self.mod.run_ansible_collection(
                    ["boxa"],
                    base_inventory=Path("inventory"),
                    magicdns_suffix="example.ts.net",
                    artifact_dir=artifact_dir,
                    remote_scope="full",
                    verbose=False,
                    warnings=warnings,
                )

            environment = run.call_args.kwargs["env"]
            self.assertEqual(environment["ANSIBLE_TIMEOUT"], "8")
            self.assertEqual(environment["ANSIBLE_SSH_RETRIES"], "0")
            ssh_args = environment["ANSIBLE_SSH_COMMON_ARGS"]
            self.assertIn("-o ConnectTimeout=8", ssh_args)
            self.assertIn("-o ConnectionAttempts=1", ssh_args)
            self.assertIn("-o ServerAliveInterval=5", ssh_args)
            self.assertIn("-o ServerAliveCountMax=2", ssh_args)
            self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
