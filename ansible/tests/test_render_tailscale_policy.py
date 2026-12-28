#!/usr/bin/env python3
import hashlib
import importlib.machinery
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import platform_resource_model


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "ansible" / "bin" / "render-tailscale-policy"
TEMPLATE = REPO_ROOT / "klokast-ops" / "tailscale" / "policy.hujson.j2"
LOADER = importlib.machinery.SourceFileLoader("render_tailscale_policy", str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
MODULE = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(MODULE)


class RenderTailscalePolicyTest(unittest.TestCase):
    def test_byte_preserving_pilot_template_is_fixed(self):
        self.assertEqual(
            hashlib.sha512(TEMPLATE.read_bytes()).hexdigest(),
            "054b518ae54d1645b58540435c1242d39fa23e2c41edc2be5996c4a918ab27a2"
            "da62713ac035953f96c3805aa5dd144dd80b6c52816afc3b2f27e522dce16999",
        )


    def test_the_policy_names_only_accounts_that_exist_and_no_public_service(self):
        text = TEMPLATE.read_text()
        # In "ssh", each rule gives its accounts; root is only on the NanoKVM and the bootstrap host.
        rules = text[text.index('"ssh": ['):text.index('"tests": [')]
        accounts = {name for users in re.findall(r'"users":\s*\[([^]]*)\]', rules) for name in re.findall(r'"([^"]+)"', users)}
        self.assertEqual(accounts, {'root', 'neo', 'smith', 'minion', 'agent'})
        self.assertNotIn('funnel', text)
        # A device with one of these tags has its access without a new check of a person.
        for tag in ('ops', 'airunner', 'vm', 'dom0', 'vpn-egress', 'bootstrap'):
            self.assertIn(f'"tag:{tag}": ["tag:ops"],', text)

    def deployment(self, root):
        path = root / "deployment.yml"
        path.write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "tailnet": {
                        "magicdns_suffix": "example.ts.net",
                        "groups": {
                            "operators": ["admin@example.com"],
                            "family": ["admin@example.com", "family@example.com"],
                        },
                    },
                    "boxes": {"boxa": {"site": "site-a"}},
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_renders_private_group_membership(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = MODULE.load_deployment(self.deployment(root))
            rendered = MODULE.render(MODULE.DEFAULT_TEMPLATE, deployment)

        self.assertIn('"group:operators": ["admin@example.com"]', rendered)
        self.assertIn(
            '"group:family": ["admin@example.com", "family@example.com"]',
            rendered,
        )
        # The operator test login is the source of the five SSH tests. Without a
        # connector it has no access test, and no list of the policy is empty.
        self.assertEqual(rendered.count('"src":   "admin@example.com"'), 3)
        self.assertEqual(rendered.count('"src": "admin@example.com"'), 2)
        self.assertNotIn('"src":    "admin@example.com"', rendered)
        self.assertNotRegex(rendered, r"\[\s*\]")
        self.assertNotIn("{{", rendered)

    def test_installed_cli_uses_ansible_template_destination(self):
        import json
        entries = json.loads((REPO_ROOT / "ansible/roles/ops-controller/files/tree-files.json").read_text())["files"]
        destinations = {
            Path(entry["destination"]).name: Path(entry["destination"])
            for entry in entries if Path(entry["destination"]).name in {SCRIPT.name, TEMPLATE.name}
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            installed_script = root / destinations[SCRIPT.name].relative_to("/")
            installed_template = root / destinations[TEMPLATE.name].relative_to("/")
            installed_script.parent.mkdir(parents=True)
            installed_template.parent.mkdir(parents=True)
            shutil.copyfile(SCRIPT, installed_script)
            shutil.copyfile(TEMPLATE, installed_template)
            deployment_path = self.deployment(root)
            output = root / "candidate.body"
            result = subprocess.run(
                [sys.executable, str(installed_script),
                 "--deployment-config", str(deployment_path), "--output", str(output)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                output.read_text(),
                MODULE.render(TEMPLATE, MODULE.load_deployment(deployment_path)),
            )
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_rejects_groups_without_an_operator_family_test_login(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = self.deployment(root)
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            data["tailnet"]["groups"]["family"] = ["family@example.com"]
            path.write_text(yaml.safe_dump(data), encoding="utf-8")

            with self.assertRaises(SystemExit):
                MODULE.load_deployment(path)

    def test_oob_web_access_is_operator_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = MODULE.load_deployment(self.deployment(root))
            rendered = MODULE.render(MODULE.DEFAULT_TEMPLATE, deployment)

        operator_oob_grant = re.compile(
            r'"src": \["group:operators"\],\s*'
            r'"dst": \["tag:oob"\],\s*'
            r'"ip": \[\s*'
            r'"tcp:22",\s*'
            r'"tcp:80",\s*'
            r'"tcp:443",\s*'
            r'"udp:60000-61000",\s*'
            r'\]',
        )
        ops_oob_grant = re.compile(
            r'"src": \["tag:ops"\],\s*'
            r'"dst": \["tag:oob"\],\s*'
            r'"ip":\s*\["tcp:22"\]',
        )
        airunner_oob_grant = re.compile(
            r'"src": \["tag:airunner"\][^}]*'
            r'"dst": \["tag:oob"\]',
        )
        wildcard_oob_grant = re.compile(
            r'"dst": \["tag:oob"\][^}]*'
            r'"ip":\s*\["\*"\]',
        )
        airunner_oob_denies = re.compile(
            r'"src":\s+"tag:airunner",\s*'
            r'"accept":\s*\["tag:ops:22"\],\s*'
            r'"deny":\s*\['
            r'(?=[^]]*"tag:oob:22")'
            r'(?=[^]]*"tag:oob:80")'
            r'(?=[^]]*"tag:oob:443")',
        )

        self.assertRegex(rendered, operator_oob_grant)
        self.assertRegex(rendered, ops_oob_grant)
        self.assertNotRegex(rendered, airunner_oob_grant)
        self.assertNotRegex(rendered, wildcard_oob_grant)
        self.assertRegex(rendered, airunner_oob_denies)

    def test_rejects_unknown_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = self.deployment(root)
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            data["credential"] = "forbidden"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")

            with self.assertRaises(SystemExit):
                MODULE.load_deployment(path)

    def test_instance_and_legacy_render_exact_same_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = MODULE.load_deployment(self.deployment(root))
            instance_path = root / "klokast-instance.json"
            instance_path.write_text(
                """{
  "schema-version": 1,
  "tailscale": {
    "tailnet-dns-name": "example.ts.net",
    "members": {
      "family@example.com": {"roles": ["family"]},
      "admin@example.com": {"roles": ["operator", "family"]}
    }
  }
}\n""",
                encoding="utf-8",
            )
            instance = MODULE.load_instance(instance_path)
            self.assertEqual(
                MODULE.render(MODULE.DEFAULT_TEMPLATE, deployment),
                MODULE.render(MODULE.DEFAULT_TEMPLATE, instance),
            )

    def test_connector_tags_come_only_from_their_compiled_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = MODULE.load_deployment(self.deployment(root))
            path = root / "connectors.json"
            plain = MODULE.render(TEMPLATE, deployment)
            # Without an exit node there is no exit grant, no route approval and no tag:exit.
            self.assertNotIn("tag:app-", plain)
            self.assertNotIn("tag:exit", plain)
            self.assertNotIn("autogroup:internet", plain)
            self.assertNotIn("autoApprovers", plain)
            path.write_text('[{"tag": "tag:app-exit-node", "exit_node": true, "grants": [], "operations": false}, '
                            '{"tag": "tag:app-demo", "exit_node": false, "grants": [], "operations": false}]')
            deployment["connectors"] = MODULE.load_connectors(path)
            rendered = MODULE.render(TEMPLATE, deployment)
            self.assertIn('"tag:app-demo": ["tag:ops"],', rendered)
            # Only the declared exit node gets the exit grant and the route approval.
            # Tailscale answers exit DNS only for a client that the grant allows TCP 53 to the internet.
            self.assertIn('"dst": ["autogroup:internet"],\n\t\t\t"ip":  ["tcp:53", "tcp:80", "tcp:443", "udp:443"],\n'
                          '\t\t\t"via": ["tag:app-exit-node"],', rendered)
            self.assertIn('"exitNode": ["tag:app-exit-node"]', rendered)
            self.assertNotIn("tag:exit", rendered)
            self.assertEqual(rendered.count('"tag:app-demo:22"'), 3)
            self.assertNotIn('"dst": ["tag:app-demo"]', rendered)
            self.assertEqual(rendered.count('"tag:app-demo"'), 2)
            # A connector without a grant gives the operator test login only a deny list.
            import json, re
            policy = json.loads(re.sub(r",(\s*[\]}])", r"\1", re.sub(r"(?m)^\s*//.*$", "", rendered)))
            login = deployment["operator_test_login"]
            self.assertEqual([sorted(t) for t in policy["tests"] if t["src"] == login], [["deny", "src"]])
            self.assertNotRegex(rendered, r"\[\s*\]")
            for bad in ('[{"tag": "tag:ops", "exit_node": true, "grants": [], "operations": false}]',
                        '[{"tag": "tag:app-x\\"", "exit_node": true, "grants": [], "operations": false}]',
                        '[{"tag": "tag:app-x", "exit_node": true}]', '[{"tag": "tag:app-x"}]', '{}',
                        '[{"tag": "tag:app-x", "exit_node": true, "grants": []}]',
                        '[{"tag": "tag:app-x", "exit_node": true, "grants": [], "operations": 1}]'):
                path.write_text(bad)
                with self.subTest(bad=bad), self.assertRaises(SystemExit):
                    MODULE.load_connectors(path)

    def test_a_connector_grant_reaches_only_its_own_tag_and_gets_its_tests(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = MODULE.load_deployment(self.deployment(root))
            path = root / "connectors.json"
            grant = '{"src": ["group:family"], "ip": ["tcp:631"]}'
            # The same identity on two boxes gives one grant.
            path.write_text('[{"tag": "tag:app-print", "exit_node": false, "grants": [%s], "operations": false}, '
                            '{"tag": "tag:app-print", "exit_node": false, "grants": [%s], "operations": false}]' % (grant, grant))
            deployment["connectors"] = MODULE.load_connectors(path)
            rendered = MODULE.render(TEMPLATE, deployment)
            self.assertEqual(rendered.count('\t\t\t"src": ["group:family"],\n\t\t\t"dst": ["tag:app-print"],\n'
                                            '\t\t\t"ip":  ["tcp:631"],'), 1)
            # The operator test login is in the group and reaches the port; the machine tags do not.
            self.assertEqual(rendered.count('"tag:app-print:631"'), 4)
            # The rendered policy stays valid HuJSON: without comments and final commas it is JSON.
            import json, re
            policy = json.loads(re.sub(r",(\s*[\]}])", r"\1", re.sub(r"(?m)^\s*//.*$", "", rendered)))
            self.assertIn({"src": ["group:family"], "dst": ["tag:app-print"], "ip": ["tcp:631"]}, policy["grants"])
            login = deployment["operator_test_login"]
            self.assertIn("tag:app-print:631", next(t for t in policy["tests"] if t["src"] == login and "accept" in t)["accept"])
            for tag in ("tag:ops", "tag:airunner", "tag:vm"):
                self.assertIn("tag:app-print:631", next(t for t in policy["tests"] if t["src"] == tag)["deny"], tag)
            for bad in ('{"src": ["tag:ops"], "ip": ["tcp:631"]}', '{"src": ["group:family"], "ip": ["udp:631"]}',
                        '{"src": ["group:family"], "ip": ["tcp:65536"]}', '{"src": [], "ip": ["tcp:631"]}',
                        '{"src": ["group:family"], "ip": ["tcp:631"], "dst": ["tag:ops"]}'):
                path.write_text('[{"tag": "tag:app-print", "exit_node": false, "grants": [%s], "operations": false}]' % bad)
                with self.subTest(bad=bad), self.assertRaises(SystemExit):
                    MODULE.load_connectors(path)

    def test_only_the_vms_of_one_application_reach_its_own_port(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = MODULE.load_deployment(self.deployment(root))
            path = root / "connectors.json"
            grants = '[{"src": ["group:family"], "ip": ["tcp:2283"]}, {"src": ["self"], "ip": ["tcp:8730"]}]'
            path.write_text('[{"tag": "tag:app-photos", "exit_node": false, "grants": %s, "operations": false}, '
                            '{"tag": "tag:app-photos", "exit_node": false, "grants": %s, "operations": false}, '
                            '{"tag": "tag:app-demo", "exit_node": false, "grants": [], "operations": false}]' % (grants, grants))
            deployment["connectors"] = MODULE.load_connectors(path)
            rendered = MODULE.render(TEMPLATE, deployment)
            import json, re
            policy = json.loads(re.sub(r",(\s*[\]}])", r"\1", re.sub(r"(?m)^\s*//.*$", "", rendered)))
            self.assertNotIn('"self"', rendered)
            self.assertEqual([grant for grant in policy["grants"] if "tcp:8730" in grant["ip"]],
                             [{"src": ["tag:app-photos"], "dst": ["tag:app-photos"], "ip": ["tcp:8730"]}])
            tests = {t["src"]: t for t in policy["tests"]}
            self.assertEqual(tests["tag:app-photos"], {"src": "tag:app-photos", "accept": ["tag:app-photos:8730"]})
            self.assertEqual(tests["tag:app-demo"], {"src": "tag:app-demo", "deny": ["tag:app-photos:8730"]})
            for source in ("tag:ops", "tag:airunner", "tag:vm", deployment["operator_test_login"]):
                self.assertIn("tag:app-photos:8730", tests[source]["deny"], source)
            self.assertEqual(tests[deployment["operator_test_login"]]["accept"], ["tag:app-photos:2283"])
            # `self` never opens the operation port, and a tag cannot stand in its place.
            for bad in ('{"src": ["self"], "ip": ["tcp:7700"]}', '{"src": ["tag:app-photos"], "ip": ["tcp:8730"]}'):
                path.write_text('[{"tag": "tag:app-demo", "exit_node": false, "grants": [%s], "operations": false}]' % bad)
                with self.subTest(bad=bad), self.assertRaises(SystemExit):
                    MODULE.load_connectors(path)
            self.assertEqual(MODULE.CONNECTOR_GRANT_SOURCES, platform_resource_model.CONNECTOR_GRANT_SOURCES)

    def test_only_the_controllers_reach_the_operation_port(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = MODULE.load_deployment(self.deployment(root))
            path = root / "connectors.json"
            # The same identity on two boxes, one of them with operations, gives one grant.
            path.write_text('[{"tag": "tag:app-site", "exit_node": false, "grants": [], "operations": true}, '
                            '{"tag": "tag:app-site", "exit_node": false, "grants": [], "operations": false}, '
                            '{"tag": "tag:app-demo", "exit_node": false, "grants": [], "operations": false}]')
            deployment["connectors"] = MODULE.load_connectors(path)
            rendered = MODULE.render(TEMPLATE, deployment)
            import json, re
            policy = json.loads(re.sub(r",(\s*[\]}])", r"\1", re.sub(r"(?m)^\s*//.*$", "", rendered)))
            self.assertEqual([grant for grant in policy["grants"] if "tag:ops" in grant["src"] and
                              any(dst.startswith("tag:app-") for dst in grant["dst"])],
                             [{"src": ["tag:ops"], "dst": ["tag:app-site"], "ip": ["tcp:7700"]}])
            self.assertNotIn("tag:app-demo:7700", rendered)
            self.assertIn("tag:app-site:7700", next(t for t in policy["tests"] if t["src"] == "tag:ops")["accept"])
            login = deployment["operator_test_login"]
            for source in ("group:operators", "tag:airunner", "tag:vm", login):
                self.assertTrue(any(t["src"] == source and "tag:app-site:7700" in t.get("deny", ()) for t in policy["tests"]),
                                source)
            # A connector grant cannot open the operation port to a group.
            path.write_text('[{"tag": "tag:app-site", "exit_node": false, "grants": '
                            '[{"src": ["group:family"], "ip": ["tcp:7700"]}], "operations": false}]')
            with self.assertRaises(SystemExit):
                MODULE.load_connectors(path)
            self.assertEqual(MODULE.OPERATION_PORT, platform_resource_model.OPERATION_PORT)

    def test_an_instance_with_a_connector_is_not_rendered_without_its_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "i.json").write_text(
                '{"schema-version": 1, "tailscale": {"tailnet-dns-name": "example.ts.net", "members": '
                '{"admin@example.com": {"roles": ["operator", "family"]}}}, '
                '"apps": {"demo": {"desired-state": "present", "source": {}}}}')
            result = subprocess.run([sys.executable, str(SCRIPT), "--instance", str(root / "i.json"), "--output", str(root / "o")],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--connectors", result.stderr)
            self.assertFalse((root / "o").exists())

    def test_the_apply_ignores_only_the_layout_that_tailscale_gives_a_policy(self):
        sys.path.insert(0, str(REPO_ROOT / "ansible/lib"))
        import platform_network
        sent = b'{\n\t"tag:exit": ["tag:ops"],\n\t"x": "a  b \\" c"}\n'
        stored = b'{\n\t"tag:exit":          ["tag:ops"],\n\t"x":  "a  b \\" c"}'
        self.assertTrue(platform_network.same(sent, stored))
        for changed in (stored.replace(b"a  b", b"a b"), stored.replace(b'\\" c', b'\\"  c'),
                        stored.replace(b'"tag:ops"', b'"tag:op s"'), stored.replace(b"tag:ops", b"tag:vm")):
            self.assertFalse(platform_network.same(sent, changed), changed)

    def test_cli_inputs_are_mutually_exclusive(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("add_mutually_exclusive_group(required=True)", source)


if __name__ == "__main__":
    unittest.main()
