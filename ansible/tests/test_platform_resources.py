"""Resource compiler tests for each application's declared resources."""
from platform_resource_test_support import ResourceTestCase, REPO_ROOT
import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch
import yaml
import platform_resource_model as model
import platform_resource_compiler as compiler
import platform_resource_runtime as runtime
from pathlib import Path


class ResourceCompilerTest(ResourceTestCase):
    def compile_connectors(self, registry, apps=()):
        import connector_fixture
        import connector_source
        with patch.object(connector_source, 'copy_text', side_effect=connector_fixture.copy_text):
            return compiler.compile_registry(self.write_registry(registry), list(apps), repo_root=REPO_ROOT)

    def test_lan_printing_requires_capability_and_compiles_reconstructable_files(self):
        from connector_fixture import source
        registry = {'schema_version': 1, 'boxes': {'boxa': {
            'rg_lan': {'ipv4_cidr': '192.168.1.0/24'},
            'access': {'available_capabilities': ['overlay', 'rg-lan'], 'enabled_capabilities': ['overlay', 'rg-lan']}}},
            'apps': {'print-server': {'enabled': True, 'placement': {'boxes': ['boxa']}, 'source': source('print-server'),
                'app_vms': {'cups': {'boxa': {'vm_ipv4_address': '192.168.100.30'}}},
                # The Instance projection gives a feature and the resource that it binds.
                'resources': {'lan-printing': True}, 'features': {'lan-printing': True}, 'devices': {'printer': {'boxa': {
                    'hostname': 'boxa-iot-printer', 'ipv4_address': '192.168.150.78', 'mac': '02:00:00:00:00:78'}}}}}}
        registry['boxes']['boxb'] = {}
        compiled = self.compile_connectors(registry)
        self.assertEqual(compiled['lan_print_services'][0]['hostname'], 'boxa-print')
        self.assertFalse(any(r.get('resource') == 'app-vm-bootstrap-ssh' for r in compiled['app_resource_claims']))
        self.assertEqual(compiled['app_vm_specs'][0]['advertised_tags'], ['tag:app-print-server'])
        self.assertEqual(compiled['app_vm_specs'][0]['user']['system_user'], '')
        self.assertEqual(set(compiled['lan_print_router_files']), {'boxa', 'boxb'})
        self.assertNotIn('etc/avahi/services/klokast-printer.service', compiled['lan_print_router_files']['boxb'])
        self.assertEqual(compiled['tailnet_resources'][0]['hostname'], 'boxa-print')
        transport = [c for c in compiled['app_resource_claims'] if c['resource'] == 'print-transport']
        self.assertTrue(transport)
        for claim in transport:
            self.assertIn('192.168.0.0/16', claim['normalized']['destination_exclusions'])
        files = compiled['lan_print_router_files']['boxa']
        advertisement = files['etc/avahi/services/klokast-printer.service']
        self.assertIn('_universal._sub._ipp._tcp', advertisement)
        self.assertNotIn('_cups._sub._ipp._tcp', advertisement)
        self.assertIn('pdl=application/pdf,image/urf', advertisement)
        self.assertIn('URF=V1.4,CP1,W8,PQ3-4-5,SRGB24,RS360,DM1,FN3', advertisement)
        self.assertIn('dnat to 192.168.100.30:631', files['etc/klokast/app-resources/lan-print-nat.nft'])
        self.assertTrue(any(row['normalized']['ports'] == [631] for row in compiled['app_resource_claims']))
        # A plan for another application keeps the LAN files of the print server: the router files serve all applications.
        registry['apps']['exit-node'] = {'enabled': True, 'placement': {'boxes': ['boxa']}, 'resources': {},
                                         'source': source('exit-node'),
                                         'app_vms': {'exit': {'boxa': {'vm_ipv4_address': '192.168.200.50'}}}}
        scoped = self.compile_connectors(registry, ['exit-node'])
        self.assertEqual(list(scoped['apps']), ['exit-node'])
        self.assertEqual(scoped['lan_print_router_files'], compiled['lan_print_router_files'])
        self.assertEqual(scoped['lan_print_services'], compiled['lan_print_services'])
        del registry['apps']['exit-node']
        registry['apps']['print-server']['features']['lan-printing'] = False
        registry['apps']['print-server']['resources']['lan-printing'] = False
        disabled = self.compile_connectors(registry)
        self.assertEqual(disabled['lan_print_services'], [])
        self.assertNotIn('etc/avahi/services/klokast-printer.service', disabled['lan_print_router_files']['boxa'])
        registry['apps']['print-server']['features']['lan-printing'] = True
        registry['apps']['print-server']['resources']['lan-printing'] = True
        registry['boxes']['boxa']['access']['enabled_capabilities'] = ['overlay']
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.compile_connectors(registry)

    def test_usr_network_requires_a_dedicated_source(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        resource = {'id': 'web', 'type': 'wan_egress', 'from_zone': 'usr', 'tcp_ports': [443]}
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            compiler.compile_resource_for_box('user-shell', 'boxa', resource, [], topology)
        rules = []
        compiler.compile_resource_for_box('user-shell', 'boxa', resource, rules, topology,
                                         sources=[{'slug': 'alice', 'vm_ipv4_address': '192.168.175.20'}])
        self.assertEqual(rules[0]['source'], '192.168.175.20')

    def test_an_internet_grant_can_have_port_ranges(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        def compiled(ports):
            rules = []
            resource = {'id': 'peers', 'type': 'wan_egress', 'from_zone': 'dmz', 'tcp_ports': ports}
            model.validate_network_resource_shape('demo', resource, topology)
            compiler.compile_resource_for_box('demo', 'boxa', resource, rules, topology,
                                             sources=[{'slug': '', 'vm_ipv4_address': '192.168.200.20'}])
            return compiler.build_resource_claim('router-forward', rules[0])
        claim = compiled(['1024-65535', 443, 80])
        self.assertEqual(claim['normalized']['ports'], [80, 443, '1024-65535'])
        self.assertIn(' tcp dport { 80, 443, 1024-65535 } accept ', claim['content'])
        for ports, message in ((['1024-65535', 6881], 'port 6881 twice'), (['80-90', '90-99'], 'port 90 twice'),
                               (['90-80'], 'invalid port range: 90-80'), (['80-80'], 'invalid port range'),
                               (['1-70000'], 'invalid TCP/UDP port: 70000'), (['0-9'], 'invalid TCP/UDP port: 0'), (['80'], 'integer ports only')):
            stderr = io.StringIO()
            with self.subTest(ports=ports), redirect_stderr(stderr), self.assertRaises(SystemExit):
                compiled(ports)
            self.assertIn(message, stderr.getvalue())

    def test_usr_shared_destination_is_rejected(self):
        resource = {'id': 'ingress', 'type': 'realm_to_zone_tcp', 'from_realm': 'household', 'to_zone': 'usr', 'ports': [443]}
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            compiler.compile_resource_for_box('user-shell', 'boxa', resource, [], model.load_topology(repo_root=REPO_ROOT))

    def test_print_server_compiles_backend_to_iot_printer_resources(self):
        from connector_fixture import source
        compiled = self.compile_connectors(
            {
                "schema_version": 1,
                "apps": {
                    "print-server": {
                        "enabled": True,
                        "placement": {"boxes": ["boxb"]},
                        "source": source("print-server"),
                        "app_vms": {"cups": {"boxb": {"vm_ipv4_address": "192.168.100.30"}}},
                        "devices": {
                            "printer": {
                                "boxb": {
                                    "mac": "02:00:00:00:00:02",
                                    "ipv4_address": "192.168.150.78",
                                    "hostname": "boxb-printer",
                                },
                            }
                        },
                        "resources": {},
                    }
                },
            },
            ["print-server"],
        )
        self.assertEqual(compiled["apps"]["print-server"]["boxes"], ["boxb"])
        self.assertEqual(compiled["apps"]["print-server"]["resources"], ["print-transport", "printer-ipp"])
        self.assertEqual(
            compiled["apps"]["print-server"]["tailnet_resources"],
            ["print-ingress"],
        )
        self.assertEqual(len(compiled["managed_iot_devices"]), 1)
        self.assertEqual(compiled["managed_iot_devices"][0]["hostname"], "boxb-printer")
        self.assertEqual(
            compiled["managed_iot_devices"][0]["ipv4_address"],
            "192.168.150.78",
        )
        # The printer is a LAN device: it has no Tailnet identity.
        self.assertEqual(compiled["managed_iot_devices"][0]["tailnet_tag"], "")
        self.assertEqual(
            compiler.router_managed_dhcp_hosts(compiled),
            [
                {
                    "node": "boxb",
                    "name": "boxb-printer",
                    "mac": "02:00:00:00:00:02",
                    "address": "192.168.150.78",
                    "app": "print-server",
                    "resource": "printer",
                },
            ],
        )
        router_claims = self.claims_for_comment(
            compiled, "app-print-server-printer-ipp-cups-router"
        )
        self.assertEqual(len(router_claims), 1)
        self.assertEqual(router_claims[0]["normalized"]["in_interface"], "eth3")
        self.assertEqual(router_claims[0]["normalized"]["out_interface"], "eth4")
        self.assertEqual(router_claims[0]["normalized"]["source"], "192.168.100.30")
        self.assertEqual(router_claims[0]["normalized"]["destination"], "192.168.150.78")
        self.assertEqual(router_claims[0]["normalized"]["ports"], [631])
        self.assertEqual(
            [(item["hostname"], item["tag"]) for item in compiled["tailnet_resources"]],
            [("boxb-print", "tag:app-print-server")],
        )

    def test_exit_node_connector_compiles_public_only_dmz_web_egress(self):
        import connector_source
        from connector_fixture import EXIT_COMMIT, EXIT_MANIFEST
        entry = {"enabled": True, "placement": {"boxes": ["boxb"]}, "resources": {},
                 "source": {"repository": "git@github.com:klokast/klokast-exit.git", "commit": EXIT_COMMIT},
                 "app_vms": {"exit": {"boxb": {"vm_ipv4_address": "192.168.200.50"}}}}
        registry = {"registry": {"schema_version": 1, "apps": {"exit-node": entry}},
                    "registry_path": "x", "registry_sha512": "0" * 128}
        with patch.object(connector_source, "copy_text", return_value=EXIT_MANIFEST):
            compiled = compiler.compile_registry(Path("x"), [], repo_root=REPO_ROOT, registry_input=registry)
        self.assertEqual(sorted(compiled["apps"]["exit-node"]["resources"]), ["exit-approval", "exit-egress"])
        specs = [spec for spec in compiled["app_vm_specs"] if spec["app"] == "exit-node"]
        self.assertEqual([(spec["node_hostname"], spec["node_domain_role"]) for spec in specs],
                         [("boxb-exit", "dmz")])
        # A headless VM from the connector image: no guest account or tag:vm.
        self.assertEqual((specs[0]["advertised_tags"], specs[0]["exit_node"]), (["tag:app-exit-node"], True))
        self.assertEqual(specs[0]["user"]["system_user"], "")
        self.assertIn(" ro ", specs[0]["guest_spec"]["installed"]["extra"] + " ")
        claims = [claim for claim in compiled["app_resource_claims"]
                  if claim["app"] == "exit-node" and claim["resource"] == "exit-egress"]
        self.assertEqual(sorted((c["normalized"]["protocol"], tuple(c["normalized"]["ports"])) for c in claims),
                         [("tcp", (80, 443)), ("udp", (443, 3478, 41641))])
        for claim in claims:
            self.assertEqual(claim["normalized"]["source"], "192.168.200.50")
            self.assertEqual(claim["normalized"]["destination_exclusions"],
                             list(compiler.NON_PUBLIC_DESTINATIONS))
        self.assertEqual(
            [(item["hostname"], item["tag"]) for item in compiled["tailnet_resources"]],
            [("boxb-exit", "tag:app-exit-node")],
        )

    def test_a_connector_dataset_on_its_vm_compiles_a_data_disk_that_the_vm_rename_keeps(self):
        import connector_source
        from connector_fixture import EXIT_COMMIT, EXIT_MANIFEST
        manifest = yaml.safe_load(EXIT_MANIFEST)
        manifest["datasets"] = [{"id": "chain", "type": "durable_user_data", "rationale": "Pruned chain.",
                                 "vm": "exit", "size": "40G"}]
        entry = {"enabled": True, "placement": {"boxes": ["boxb"]}, "resources": {},
                 "source": {"repository": "git@github.com:klokast/klokast-exit.git", "commit": EXIT_COMMIT},
                 "app_vms": {"exit": {"boxb": {"vm_ipv4_address": "192.168.200.50"}}}}
        registry = {"registry": {"schema_version": 1, "apps": {"exit-node": entry}},
                    "registry_path": "x", "registry_sha512": "0" * 128}

        def compiled_with(value):
            with patch.object(connector_source, "copy_text", return_value=yaml.safe_dump(value)):
                return compiler.compile_registry(Path("x"), [], repo_root=REPO_ROOT, registry_input=registry)

        spec = next(s for s in compiled_with(manifest)["app_vm_specs"] if s["app"] == "exit-node")
        self.assertEqual(spec["data"], {"dataset": "chain", "lv": "lv_data.exit-node.chain", "size": "40G",
                                        "mount": "/var/lib/data/chain"})
        installed = spec["guest_spec"]["installed"]
        self.assertEqual(installed["required_lvs"], ["/dev/vg0/lv_exit_node_exit", "/dev/vg0/lv_data.exit-node.chain"])
        self.assertEqual(installed["disks"], ["phy:/dev/vg0/lv_exit_node_exit,xvda,w",
                                              "phy:/dev/vg0/lv_data.exit-node.chain,xvdb,w"])
        renamed = yaml.safe_load(yaml.safe_dump(manifest))
        renamed["resources"]["compute"][0]["hostname_suffix"] = "node"
        renamed["resources"]["tailnet"][0]["hostname_pattern"] = "{box}-node"
        spec = next(s for s in compiled_with(renamed)["app_vm_specs"] if s["app"] == "exit-node")
        self.assertEqual((spec["guest_spec"]["guest_name"], spec["data"]["lv"]), ("node", "lv_data.exit-node.chain"))
        without = yaml.safe_load(EXIT_MANIFEST)
        spec = next(s for s in compiled_with(without)["app_vm_specs"] if s["app"] == "exit-node")
        self.assertNotIn("data", spec)
        self.assertEqual(spec["guest_spec"]["installed"]["required_lvs"], ["/dev/vg0/lv_exit_node_exit"])
        for change, message in (({"size": None}, "refuses $.datasets.0"), ({"vm": "other"}, "names no app_vm"),
                                ({"size": "40"}, "refuses $.datasets.0")):
            broken = yaml.safe_load(yaml.safe_dump(manifest))
            for key, value in change.items():
                if value is None:
                    del broken["datasets"][0][key]
                else:
                    broken["datasets"][0][key] = value
            stderr = io.StringIO()
            with self.subTest(message=message), redirect_stderr(stderr), self.assertRaises(SystemExit):
                compiled_with(broken)
            self.assertIn(message, stderr.getvalue())
        two = yaml.safe_load(yaml.safe_dump(manifest))
        two["datasets"].append(dict(two["datasets"][0], id="index"))
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            compiled_with(two)
        self.assertIn("one data disk, not 2", stderr.getvalue())
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            model.app_vm_data_disk("demo", manifest, {"id": "exit"}, None)
        self.assertIn("only a connector VM with an image", stderr.getvalue())

    def test_connector_parameters_reach_the_vm_spec_and_can_size_the_data_disk(self):
        import connector_source
        from connector_fixture import EXIT_COMMIT, EXIT_MANIFEST
        manifest = yaml.safe_load(EXIT_MANIFEST)
        manifest["features"] = [{"id": "disk-gib", "type": "integer", "minimum": 10, "maximum": 100, "default": 40},
                                {"id": "auth", "type": "text", "max_length": 100},
                                {"id": "lan", "type": "boolean"}]
        manifest["datasets"] = [{"id": "chain", "type": "durable_user_data", "rationale": "Chain.",
                                 "vm": "exit", "size_feature": "disk-gib"}]

        def spec(features):
            entry = {"enabled": True, "placement": {"boxes": ["boxb"]}, "resources": {}, "features": features,
                     "source": {"repository": "git@github.com:klokast/klokast-exit.git", "commit": EXIT_COMMIT},
                     "app_vms": {"exit": {"boxb": {"vm_ipv4_address": "192.168.200.50"}}}}
            registry = {"registry": {"schema_version": 1, "apps": {"exit-node": entry}},
                        "registry_path": "x", "registry_sha512": "0" * 128}
            with patch.object(connector_source, "copy_text", return_value=yaml.safe_dump(manifest)):
                compiled = compiler.compile_registry(Path("x"), [], repo_root=REPO_ROOT, registry_input=registry)
            return next(s for s in compiled["app_vm_specs"] if s["app"] == "exit-node")

        found = spec({})
        self.assertEqual((found["features"], found["data"]["size"]), ({"disk-gib": 40, "lan": False}, "40G"))
        found = spec({"disk-gib": 60, "auth": "u:s$h", "lan": True})
        self.assertEqual((found["features"], found["data"]["size"]), ({"disk-gib": 60, "auth": "u:s$h", "lan": True}, "60G"))
        manifest["datasets"][0]["size_feature"] = "auth"
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            spec({})
        self.assertIn("names no integer feature", stderr.getvalue())

    def test_a_home_lan_port_forwards_only_the_rg_lan_subnet_to_the_connector_vm(self):
        import connector_source
        from connector_fixture import EXIT_COMMIT, EXIT_MANIFEST
        manifest = yaml.safe_load(EXIT_MANIFEST)
        manifest["resources"]["network"].append({"id": "rpc-lan", "type": "rg_lan_tcp", "port": 8332, "required": False,
                                                 "requires_capability": "rg-lan", "rationale": "Wallets on the home LAN."})
        manifest["features"] = [{"id": "lan-rpc", "type": "boolean", "default": False,
                                 "resource_bindings": {"true": ["rpc-lan"]}}]
        capabilities = ["overlay", "rg-lan"]
        box = {"rg_lan": {"ipv4_cidr": "192.168.1.0/24"},
               "access": {"available_capabilities": capabilities, "enabled_capabilities": capabilities}}

        def compiled_with(value, resources, box=box):
            entry = {"enabled": True, "placement": {"boxes": ["boxb"]}, "resources": resources,
                     "source": {"repository": "git@github.com:klokast/klokast-exit.git", "commit": EXIT_COMMIT},
                     "app_vms": {"exit": {"boxb": {"vm_ipv4_address": "192.168.200.50"}}}}
            registry = {"registry": {"schema_version": 1, "boxes": {"boxb": box}, "apps": {"exit-node": entry}},
                        "registry_path": "x", "registry_sha512": "0" * 128}
            with patch.object(connector_source, "copy_text", return_value=yaml.safe_dump(value)):
                return compiler.compile_registry(Path("x"), [], repo_root=REPO_ROOT, registry_input=registry)

        off = compiled_with(manifest, {})
        self.assertNotIn("lan_tcp_services", off)
        self.assertEqual(off["lan_print_router_files"]["boxb"]["etc/klokast/app-resources/lan-print-nat.nft"],
                         "# LAN print forwarding disabled.\n")
        on = compiled_with(manifest, {"rpc-lan": True})
        self.assertEqual(on["lan_tcp_services"], [{"node": "boxb", "app": "exit-node", "resource": "rpc-lan",
                                                   "subnet": "192.168.1.0/24", "interface": "eth0",
                                                   "backend": "192.168.200.50", "port": 8332}])
        nat = on["lan_print_router_files"]["boxb"]["etc/klokast/app-resources/lan-print-nat.nft"]
        self.assertIn('iifname "eth0" ip saddr 192.168.1.0/24 fib daddr type local tcp dport 8332 '
                      'dnat to 192.168.200.50:8332 comment "klokast-lan-tcp-exit-node-rpc-lan"', nat)
        self.assertTrue(nat.startswith("chain lan_tcp_prerouting {"))
        claims = [c["normalized"] for c in on["app_resource_claims"] if c["resource"] == "rpc-lan"]
        self.assertEqual([(c["source"], c["destination"], c["ports"]) for c in claims], [("192.168.1.0/24", "192.168.200.50", [8332])])
        for change, message in (({"port": 631}, "631 is the port of LAN printing"),):
            broken = yaml.safe_load(yaml.safe_dump(manifest))
            broken["resources"]["network"][-1].update(change)
            stderr = io.StringIO()
            with self.subTest(change=change), redirect_stderr(stderr), self.assertRaises(SystemExit):
                compiled_with(broken, {"rpc-lan": True})
            self.assertIn(message, stderr.getvalue())
        two = yaml.safe_load(yaml.safe_dump(manifest))
        two["resources"]["network"].append(dict(two["resources"]["network"][-1], id="rpc-two"))
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            compiled_with(two, {"rpc-lan": True, "rpc-two": True})
        self.assertIn("each home LAN port of a box belongs to one application", stderr.getvalue())
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            compiled_with(manifest, {"rpc-lan": True}, dict(box, rg_lan={}))
        self.assertIn("requires a declared private RG LAN IPv4 subnet", stderr.getvalue())

    def test_the_removal_of_an_undeclared_app_selects_only_its_router(self):
        path = self.write_registry({"schema_version": 1, "boxes": {"boxa": {}}, "apps": {}})
        compiled = compiler.compile_registry(path, [], repo_root=REPO_ROOT)
        box = "boxa"
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            compiler.boxes_for_scope(compiled, ["exit-node"])
        removal = compiler.undeclared_app_removal(compiled, "exit-node", box)
        self.assertEqual(compiler.boxes_for_scope(removal, ["exit-node"]), [box])
        self.assertEqual(compiler.resource_hosts_for_scope(removal, ["exit-node"]), [box + "-router"])
        self.assertEqual(removal["app_resource_cleanup_scopes"][-1]["reason"], "undeclared-app")
        self.assertNotIn("app_resource_cleanup_scopes", set(compiled) - set(removal))
        self.assertEqual(compiled["app_resource_cleanup_scopes"], [])
        for app, where, message in (("exit-node", "nowhere", "registry has no box nowhere"), ("../x", box, "")):
            stderr = io.StringIO()
            with self.subTest(app=app), redirect_stderr(stderr), self.assertRaises(SystemExit):
                compiler.undeclared_app_removal(compiled, app, where)
            self.assertIn(message, stderr.getvalue())
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            compiler.undeclared_app_removal(dict(compiled, apps={"print-server": {}}), "print-server", box)
        self.assertIn("apps.print-server is declared", stderr.getvalue())

    def test_a_connector_that_needs_a_shared_zone_vm_is_refused(self):
        import connector_source
        from connector_fixture import EXIT_COMMIT, EXIT_MANIFEST
        manifest = yaml.safe_load(EXIT_MANIFEST)
        manifest["resources"] = {"compute": [{"id": "web", "type": "podman_workload", "zone": "dmz",
                                              "privilege": "rootless", "lifecycle": "steady"}]}
        entry = {"enabled": True, "placement": {"boxes": ["boxb"]},
                 "source": {"repository": "git@github.com:klokast/klokast-exit.git", "commit": EXIT_COMMIT}}
        registry = {"registry": {"schema_version": 1, "boxes": {"boxb": {}}, "apps": {"exit-node": entry}},
                    "registry_path": "x", "registry_sha512": "0" * 128}
        stderr = io.StringIO()
        with (patch.object(connector_source, "copy_text", return_value=yaml.safe_dump(manifest)),
              redirect_stderr(stderr), self.assertRaises(SystemExit)):
            compiler.compile_registry(Path("x"), ["exit-node"], repo_root=REPO_ROOT, registry_input=registry)
        self.assertIn("refuses $.resources.compute.0.type", stderr.getvalue())

    def test_a_disabled_app_without_a_manifest_compiles(self):
        # An inactive entry of the Instance can name an application that the base no longer has.
        path = self.write_registry({"schema_version": 1, "boxes": {}, "apps": {"old-builder": {
            "enabled": False, "placement": {"builder_box": ""},
            "ephemeral": {"privileged_approval": False, "expires_at": "", "cleanup_required": True}}}})
        compiled = compiler.compile_registry(path, [], repo_root=REPO_ROOT)
        self.assertFalse(compiled["apps"]["old-builder"]["enabled"])
        self.assertEqual(compiled["apps"]["old-builder"]["boxes"], [])

    def test_retired_per_user_app_vm_type_is_refused(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            model.validate_manifest_resources(
                "user-shell", self.user_shell_manifest(compute_type="per_user_app_vm"),
                model.load_topology(repo_root=REPO_ROOT))
        self.assertIn("unsupported compute resource type for user-shell.runtime: per_user_app_vm", stderr.getvalue())

    def test_legacy_agent_zones_are_rejected(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        model.validate_manifest_resources("user-shell", self.user_shell_manifest(), topology)
        for zone in ("agt", "agent"):
            with self.subTest(zone=zone), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                model.validate_manifest_resources("user-shell", self.user_shell_manifest(zone=zone), topology)

    def test_registry_cannot_assign_app_vm_reserved_control_tailnet_tag(self):
        manifest = {
            "schema_version": 1,
            "app": "badapp",
            "placement_mode": "single_box",
            "_manifest_path": "test://badapp/platform-resources.yml",
            "resources": {
                "compute": [
                    {
                        "id": "runtime",
                        "type": "app_vm",
                        "zone": "dmz",
                    }
                ]
            },
        }
        path = self.write_registry(
            {
                "schema_version": 1,
                "apps": {
                    "badapp": {
                        "enabled": True,
                        "placement": {"active_master": "boxb"},
                        "app_vms": {
                            "runtime": {
                                "boxb": {
                                    "vm_ipv4_address": "192.168.200.30",
                                    "tailnet_tag": "tag:ops",
                                }
                            }
                        },
                    }
                },
            }
        )
        with patch.object(model, "app_manifest", return_value=manifest):
            with self.assertRaises(SystemExit):
                with redirect_stderr(io.StringIO()):
                    compiler.compile_registry(path, [], repo_root=REPO_ROOT)

    def test_missing_platform_resources_manifest_is_rejected(self):
        path = self.write_registry(
            {
                "schema_version": 1,
                "apps": {
                    "missingapp": {
                        "enabled": True,
                        "placement": {"active_master": "boxa", "passive_backup": "boxb"},
                    }
                },
            }
        )
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                compiler.compile_registry(path, ["missingapp"], repo_root=REPO_ROOT)


class DeclaredContainersTest(unittest.TestCase):
    def test_a_workload_lists_distinct_container_names_in_its_zone(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        base = {"id": "web", "type": "podman_workload", "zone": "dmz", "privilege": "rootless", "lifecycle": "steady"}
        model.validate_compute_resource_shape("demo", dict(base, containers=["demo-web", "demo-db"]), topology)
        for containers in (["demo-web", "demo-web"], ["Demo_web"], "demo-web", ["demo web"]):
            with self.subTest(containers=containers), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                model.validate_compute_resource_shape("demo", dict(base, containers=containers), topology)
        without_zone = {k: v for k, v in base.items() if k != "zone"}
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            model.validate_compute_resource_shape("demo", dict(without_zone, containers=["demo-web"]), topology)


if __name__ == "__main__":
    unittest.main()
