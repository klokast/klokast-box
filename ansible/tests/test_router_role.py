#!/usr/bin/env python3
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
ROLE = REPO_ROOT / "ansible" / "roles" / "router"
ROUTER_VARS = (
    REPO_ROOT / "ansible" / "inventory-policy" / "group_vars" / "router.yml"
).read_text(encoding="utf-8")
ROUTER_TEMPLATE = (ROLE / "templates" / "nftables.nft.j2").read_text(
    encoding="utf-8"
)
ROUTER_VERIFY = (
    REPO_ROOT / "ansible" / "roles" / "router-verification" / "tasks" / "main.yml"
).read_text(encoding="utf-8")
ROUTER_PLAYBOOK = (
    REPO_ROOT / "ansible" / "playbooks" / "31-vm-router.yml"
).read_text(encoding="utf-8")
ANSIBLE_CONFIG = (REPO_ROOT / "ansible" / "ansible.cfg").read_text(encoding="utf-8")


def rendered_router_files(*, runner=True):
    """The router files that image qualification renders from the same templates."""
    sys.path.insert(0, str(REPO_ROOT / "ansible" / "lib"))
    import router_template_inputs
    files = {}
    with patch("router_personalize.validate", side_effect=lambda value: files.update(value["files"])):
        router_template_inputs.personalization_fixture(REPO_ROOT, {"inputs_sha512": "x", "packages": []},
                                                       runner=runner)
    return files


class RouterRoleTest(unittest.TestCase):
    def test_sysctl_service_is_enabled_in_boot_runlevel(self):
        tasks = "\n".join((ROLE / "tasks" / name).read_text(encoding="utf-8")
                          for name in ("render.yml", "activate.yml"))
        self.assertIn("net.ipv4.ip_forward", tasks)
        self.assertIn("/sbin/rc-update", tasks)
        self.assertIn("- sysctl", tasks)
        self.assertIn("- boot", tasks)
        self.assertIn("name: sysctl", tasks)

    def test_tailscale_wan_egress_uses_source_ports_and_stun(self):
        rules = yaml.safe_load(ROUTER_VARS)['router_tailscale_udp_egress_rules']
        # Each zone VM gets its Tailscale grants from its own declaration.
        expected = [{'interface': '{{ platform_control_zones.ops.router_interface }}',
              'source': '{{ platform_control_zones.ops.vm_ipv4_address }}',
              'source_ports': [41641], 'destination_ports': [3478]}]
        self.assertCountEqual(rules, expected)
        self.assertIn("udp sport", ROUTER_TEMPLATE)
        self.assertIn("rule.source_ports", ROUTER_TEMPLATE)
        self.assertIn("udp dport", ROUTER_TEMPLATE)
        self.assertIn("rule.destination_ports", ROUTER_TEMPLATE)
        self.assertIn("managed-vm-tailscale-source-egress", ROUTER_TEMPLATE)
        self.assertIn("managed-vm-tailscale-stun-egress", ROUTER_TEMPLATE)
        self.assertNotIn("managed-vm-tailscale-udp{{ rule.port }}-egress", ROUTER_TEMPLATE)

    def test_router_verification_rejects_legacy_tailscale_wan_rule(self):
        self.assertIn("managed-vm-tailscale-source-egress", ROUTER_VERIFY)
        self.assertIn("managed-vm-tailscale-stun-egress", ROUTER_VERIFY)
        self.assertIn(
            "'\"managed-vm-tailscale-udp41641-egress\" not in verify_router_nft_conf.stdout'",
            ROUTER_VERIFY,
        )
        self.assertIn(
            "'\"managed-vm-tailscale-udp41641-egress\" not in verify_router_nft_ruleset.stdout'",
            ROUTER_VERIFY,
        )

    def test_the_router_serves_the_controller_link_and_verifies_it(self):
        # The controller of the box routes and resolves through the router; see
        # doc/architecture.md#controller-network.
        interfaces = (ROLE / "templates" / "interfaces.j2").read_text(encoding="utf-8")
        self.assertIn(
            "auto {{ router_ops_interface }}\n"
            "iface {{ router_ops_interface }} inet static\n"
            "    address {{ router_ops_ipv4_address }}\n"
            "    netmask {{ router_ops_ipv4_netmask }}\n", interfaces)
        internal = yaml.safe_load(ROUTER_VARS)['router_base_internal_interfaces']
        self.assertIn("{{ platform_control_zones.ops.router_interface }}", internal)
        self.assertIn("verify_router_ip_route.stdout is search((router_ops_ipv4_address", ROUTER_VERIFY)
        self.assertIn('("interface=" ~ router_ops_interface) in verify_router_dnsmasq_conf.stdout', ROUTER_VERIFY)
        self.assertNotIn("is not search((router_ops_ipv4_address", ROUTER_VERIFY)
        # The controller's public traffic leaves through the router.
        for source in ("verify_router_nft_conf", "verify_router_nft_ruleset"):
            self.assertIn("'\"ops-vm-wan-web-egress-tcp\" in " + source + ".stdout'", ROUTER_VERIFY)
        self.assertNotIn('"ops-vm-wan-web-egress-tcp" not in', ROUTER_VERIFY)
        rules = yaml.safe_load(ROUTER_VARS)['router_base_wan_web_egress_rules']
        self.assertIn('ops-vm-wan-web-egress', [rule['comment'] for rule in rules])

    def test_controller_temp_paths_are_user_scoped(self):
        self.assertIn("fact_caching_connection = ~/.ansible/facts", ANSIBLE_CONFIG)
        self.assertIn("local_tmp = ~/.ansible/tmp", ANSIBLE_CONFIG)
        self.assertNotIn("fact_caching_connection = /tmp/", ANSIBLE_CONFIG)
        self.assertNotIn("local_tmp = /tmp/", ANSIBLE_CONFIG)
        self.assertNotIn('ansible_remote_tmp: /tmp/', ROUTER_PLAYBOOK)


class OpsIpv6Test(unittest.TestCase):
    """Ops has a private IPv6 for Tailscale UDP only; see doc/architecture.md#controller-ipv6."""

    @classmethod
    def setUpClass(cls):
        cls.files = rendered_router_files()
        cls.nft = cls.files["etc/nftables.nft"]

    def test_the_ops_link_has_a_private_ipv6_and_no_gateway(self):
        ops = self.files["etc/network/interfaces"].split("iface eth5 inet6 static\n", 1)[1]
        self.assertEqual(ops, "    address fd00:0:0:5::1/64\n")
        zones = yaml.safe_load((REPO_ROOT / "ansible/inventory-policy/group_vars/all.yml").read_text())
        address = zones["platform_control_zones"]["ops"]["vm_ipv6_address"]
        self.assertTrue(address.startswith("fd") and not address.startswith("fd7a:115c:a1e0:"))

    def test_only_ops_tailscale_udp_is_forwarded_over_ipv6(self):
        forward = self.nft.split("chain forward {", 1)[1].split("chain output {", 1)[0]
        egress = forward.index('udp sport 41641 accept comment "ops-tailscale-ipv6-egress"')
        stun = forward.index('udp dport 3478 accept comment "ops-tailscale-ipv6-stun-egress"')
        reject = forward.index('iifname "eth5" meta nfproto ipv6 reject with icmpx admin-prohibited')
        self.assertLess(forward.index("ct state { established, related } accept"), egress)
        self.assertLess(max(egress, stun), reject)
        self.assertIn('ip6 saddr fd00:0:0:5::10 oifname "eth0" udp sport 41641 accept', forward)

    def test_ops_tailscale_udp_leaves_from_one_fixed_router_port(self):
        nat4 = self.nft.split("table ip nat {", 1)[1].split("\n}\n", 1)[0]
        fixed = nat4.index('oifname "eth0" ip saddr 198.18.5.10 udp sport 41641 masquerade to :41642')
        self.assertLess(fixed, nat4.index('oifname "eth0" masquerade\n'))
        nat6 = self.nft.split("table ip6 nat {", 1)[1]
        self.assertIn('oifname "eth0" ip6 saddr fd00:0:0:5::10 udp sport 41641 masquerade to :41642', nat6)
        self.assertNotIn("41641 masquerade to :41641", self.nft)
        self.assertIn("destroy table ip6 nat", self.nft)

    def test_the_runner_ipv6_carries_only_its_tailscale_udp(self):
        # doc/architecture.md#runner-ipv6
        runner = self.files["etc/network/interfaces"].split("iface eth4 inet6 static\n", 1)[1]
        self.assertTrue(runner.startswith("    address fd00:0:0:4::254/64\n"))
        forward = self.nft.split("chain forward {", 1)[1].split("chain output {", 1)[0]
        egress = forward.index('ip6 saddr fd00:0:0:4::11 oifname "eth0" udp sport 41641 accept comment "air-tailscale-ipv6-egress"')
        stun = forward.index('ip6 saddr fd00:0:0:4::11 oifname "eth0" udp dport 3478 accept comment "air-tailscale-ipv6-stun-egress"')
        reject = forward.index('meta nfproto ipv6 reject with icmpx admin-prohibited comment "zone-other-ipv6"')
        self.assertLess(forward.index("ct state { established, related } accept"), egress)
        self.assertLess(max(egress, stun), reject)
        nat4 = self.nft.split("table ip nat {", 1)[1].split("\n}\n", 1)[0]
        fixed = nat4.index('oifname "eth0" ip saddr 198.18.4.11 udp sport 41641 masquerade to :41643')
        self.assertLess(fixed, nat4.index('oifname "eth0" masquerade\n'))
        nat6 = self.nft.split("table ip6 nat {", 1)[1]
        self.assertIn('oifname "eth0" ip6 saddr fd00:0:0:4::11 udp sport 41641 masquerade to :41643', nat6)
        # The STUN of the runner leaves with the rule of the zones, after its fixed port.
        self.assertLess(nat6.index('"air-tailscale-fixed-port"'), nat6.index('comment "zone-ipv6"'))
        self.assertIn("router_air_ipv6 is not defined", ROUTER_VERIFY)

    def test_each_vm_zone_has_a_private_ipv6_that_carries_only_what_a_rule_names(self):
        # doc/architecture.md#connector-ipv6
        interfaces = self.files["etc/network/interfaces"]
        for number in range(1, 5):
            self.assertIn(f"iface eth{number} inet6 static\n    address fd00:0:0:{number}::254/64\n", interfaces)
        forward = self.nft.split("chain forward {", 1)[1].split("chain output {", 1)[0]
        reject = forward.index('iifname { "eth1", "eth2", "eth3", "eth4" } meta nfproto ipv6 reject with icmpx admin-prohibited')
        self.assertLess(forward.index('include "'), reject)
        nat6 = self.nft.split("table ip6 nat {", 1)[1]
        # No fixed port here: masquerade keeps the port of each VM, because no two VMs of a box share one.
        self.assertIn('oifname "eth0" ip6 saddr { fd00:0:0:1::/64, fd00:0:0:2::/64, fd00:0:0:3::/64, fd00:0:0:4::/64 } '
                      'masquerade comment "zone-ipv6"', nat6)

    def test_ops_reaches_the_tailscale_port_of_each_vm_of_the_box(self):
        import jinja2
        zones = yaml.safe_load((REPO_ROOT / "ansible/inventory-policy/group_vars/all.yml").read_text())
        text = yaml.safe_load(ROUTER_VARS)["router_tailscale_interzone_udp_rules"]
        rules = yaml.safe_load(jinja2.Environment().from_string(text).render(zones))
        ports = {rule["comment"]: rule["port"] for rule in rules}
        self.assertEqual(ports["ops-dmz-tailscale-underlay"], "{ 41641, 42000-42255 }")
        self.assertEqual(ports["dmz-ops-tailscale-underlay"], 41641)
        bases = sorted(zone["tailscale_port_base"] for zone in zones["platform_zones"].values())
        self.assertEqual([b - a for a, b in zip(bases, bases[1:])], [256] * 3)

    def test_a_box_without_a_runner_gets_no_runner_ipv6(self):
        files = rendered_router_files(runner=False)
        for name in ("etc/nftables.nft", "etc/network/interfaces"):
            self.assertNotIn("air-", files[name])
            self.assertNotIn("fd00:0:0:4::11", files[name])
        self.assertIn("ops-tailscale-fixed-port", files["etc/nftables.nft"])

    def test_ipv6_forwarding_keeps_the_wan_a_host(self):
        sysctl = (ROLE / "tasks" / "candidate-render.yml").read_text(encoding="utf-8")
        lines = [line.strip() for line in sysctl.split("etc/sysctl.conf: |", 1)[1].splitlines()[1:4]]
        self.assertEqual(lines, ["net.ipv4.ip_forward=1", "net.ipv6.conf.all.forwarding=1",
                                 "net.ipv6.conf.{{ router_wan_interface }}.forwarding=0"])
        self.assertEqual(self.files["etc/sysctl.conf"].splitlines()[1:], ["net.ipv6.conf.all.forwarding=1",
                                                                         "net.ipv6.conf.eth0.forwarding=0"])
        render = yaml.safe_load((ROLE / "tasks" / "render.yml").read_text(encoding="utf-8"))
        task = next(t for t in render if t.get("name", "").startswith("Ensure IPv6 forwarding is enabled"))
        self.assertEqual([item["value"] for item in task["loop"]], ["1", "0"])
        self.assertIn("verify_router_ip6_forwarding.stdout_lines == ['1', '0']", ROUTER_VERIFY)

    @unittest.skipUnless(shutil.which("nft") and shutil.which("unshare"), "needs nft and unshare")
    def test_the_rendered_ruleset_is_valid_nftables(self):
        with tempfile.TemporaryDirectory() as temporary:
            for name, content in self.files.items():
                if name.endswith(".nft"):
                    target = Path(temporary) / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content.replace('"/etc/', '"' + temporary + '/etc/'))
            probe = subprocess.run(["unshare", "-rn", "true"], capture_output=True)
            if probe.returncode:
                self.skipTest("no unprivileged network namespace: " + probe.stderr.decode().strip())
            result = subprocess.run(["unshare", "-rn", "nft", "-c", "-f", temporary + "/etc/nftables.nft"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
