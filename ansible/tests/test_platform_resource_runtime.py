"""Resource runtime regression tests."""
import argparse
from platform_resource_test_support import ResourceTestCase, REPO_ROOT, load_reconcile_module
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
import yaml
import platform_resource_model as model
import platform_resource_compiler as compiler
import platform_resource_runtime as runtime


class ResourceRuntimeTest(ResourceTestCase):
    def test_shared_guest_apply_holds_the_installed_update_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            lock = Path(temporary) / 'operation.lock'
            lock.touch()
            lock.chmod(0o660)
            original_lstat, original_fstat = Path.lstat, os.fstat
            def lstat(path):
                value = list(original_lstat(path))
                if Path(path) == lock.parent:
                    value[4] = 0
                return os.stat_result(value)
            def fstat(descriptor):
                value = list(original_fstat(descriptor))
                value[4] = 0
                return os.stat_result(value)
            with patch.object(runtime, 'VM_UPDATE_INSTALL_LOCK', lock), \
                    patch.object(Path, 'lstat', autospec=True, side_effect=lstat), \
                    patch.object(os, 'fstat', side_effect=fstat):
                with runtime.vm_update_installation_lock():
                    with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        with runtime.vm_update_installation_lock():
                            pass

    def test_a_waiting_check_runs_while_another_process_holds_the_update_lock(self):
        import fcntl
        with tempfile.TemporaryDirectory() as temporary:
            lock = Path(temporary) / 'operation.lock'
            lock.touch()
            lock.chmod(0o660)
            original_lstat, original_fstat = Path.lstat, os.fstat
            def lstat(path):
                value = list(original_lstat(path))
                if Path(path) == lock.parent:
                    value[4] = 0
                return os.stat_result(value)
            def fstat(descriptor):
                value = list(original_fstat(descriptor))
                value[4] = 0
                return os.stat_result(value)
            other = os.open(lock, os.O_RDWR)
            fcntl.flock(other, fcntl.LOCK_EX)
            calls = []
            def waiting():
                # The holder ends after the second check; the wait then takes the lock.
                calls.append(1)
                if len(calls) == 2:
                    os.close(other)
            with patch.object(runtime, 'VM_UPDATE_INSTALL_LOCK', lock), \
                    patch.object(Path, 'lstat', autospec=True, side_effect=lstat), \
                    patch.object(os, 'fstat', side_effect=fstat), patch.object(runtime.time, 'sleep'):
                with runtime.vm_update_installation_lock(wait=True, waiting=waiting):
                    self.assertEqual(len(calls), 2)
                # An exception of the check stops the wait.
                with runtime.vm_update_installation_lock():
                    with self.assertRaises(KeyboardInterrupt):
                        with runtime.vm_update_installation_lock(wait=True, waiting=Mock(side_effect=KeyboardInterrupt)):
                            pass

    def test_apply_converges_router_topology_before_resources(self):
        compiled = self.compiled_for_run()
        with patch.object(runtime.subprocess, "run") as run:
            runtime.run_ansible("apply", compiled, "example.ts.net", "abc123", repo_root=REPO_ROOT)

        playbook_calls = [
            call.args[0]
            for call in run.call_args_list
            if call.args[0] and call.args[0][0] == "ansible-playbook"
        ]
        self.assertEqual(len(playbook_calls), 2)
        first_cmd = playbook_calls[0]
        second_cmd = playbook_calls[1]
        self.assertIn("31-vm-router.yml", " ".join(map(str, first_cmd)))
        self.assertEqual(first_cmd[first_cmd.index("--limit") + 1], "boxa,boxb")
        self.assertIn("80-platform-resources.yml", " ".join(map(str, second_cmd)))
        self.assertEqual(second_cmd[second_cmd.index("--limit") + 1], "boxa-router")

    def test_verify_does_not_converge_router_topology(self):
        compiled = self.compiled_for_run()
        with patch.object(runtime.subprocess, "run") as run:
            runtime.run_ansible("verify", compiled, "example.ts.net", repo_root=REPO_ROOT)

        playbook_calls = [
            call.args[0]
            for call in run.call_args_list
            if call.args[0] and call.args[0][0] == "ansible-playbook"
        ]
        self.assertEqual(len(playbook_calls), 1)
        cmd = playbook_calls[0]
        self.assertNotIn("31-vm-router.yml", " ".join(map(str, cmd)))
        self.assertIn("81-platform-resources-verify.yml", " ".join(map(str, cmd)))
        self.assertEqual(cmd[cmd.index("--limit") + 1], "boxa-router")

    def test_app_scoped_apply_skips_unrelated_app_vm_convergence(self):
        compiled = self.compiled_for_run()
        compiled["apps"] = {
            "torrent": {"boxes": ["boxa"]},
            "user-shell": {"boxes": ["boxa"]},
        }
        compiled["app_vm_specs"] = [
            {"app": "user-shell", "inventory_hostname": "boxa-usr-alice"}
        ]

        with patch.object(runtime.subprocess, "run") as run:
            runtime.run_ansible(
                "apply",
                compiled,
                "example.ts.net",
                "abc123",
                scope_apps=["torrent"], repo_root=REPO_ROOT
            )

        playbook_calls = [
            call.args[0]
            for call in run.call_args_list
            if call.args[0] and call.args[0][0] == "ansible-playbook"
        ]
        joined_calls = "\n".join(" ".join(map(str, call)) for call in playbook_calls)
        self.assertEqual(len(playbook_calls), 2)
        self.assertIn("31-vm-router.yml", joined_calls)
        self.assertIn("80-platform-resources.yml", joined_calls)

    def test_an_apply_on_one_box_reaches_only_its_router(self):
        path = self.write_registry({"schema_version": 1, "boxes": {"boxa": {}, "boxb": {}}, "apps": {}})
        compiled = compiler.compile_registry(path, [], repo_root=REPO_ROOT)
        compiled["apps"] = {"photos": {"enabled": True, "boxes": ["boxa", "boxb"]}}
        def limits(**options):
            with patch.object(runtime.subprocess, "run") as run:
                runtime.run_ansible("apply", compiled, "example.ts.net", "abc123", scope_apps=["photos"], repo_root=REPO_ROOT, **options)
            calls = [list(map(str, call.args[0])) for call in run.call_args_list]
            self.assertEqual(any("boxa" in part for call in calls for part in call), not options)
            return [call[call.index("--limit") + 1] for call in calls if call[0] == "ansible-playbook"]
        self.assertEqual(limits(box="boxb"), ["boxb", "boxb-router"])
        self.assertEqual(limits(), ["boxa,boxb", "boxa-router,boxb-router"])

    def test_alpine_app_vms_outside_the_appliance_workflow_are_refused(self):
        # The Podman template clone that built these VMs is retired.
        manifest = {"schema_version": 1, "app": "demo", "placement_mode": "single_box", "_manifest_path": "test://demo",
                    "resources": {"compute": [{"id": "vm", "type": "app_vm", "zone": "dmz", "guest_os": "alpine",
                                               "privilege": "unprivileged", "lifecycle": "steady"}]}}
        path = self.write_registry({"schema_version": 1, "apps": {"demo": {
            "enabled": True, "placement": {"active_master": "boxb"},
            "app_vms": {"vm": {"boxb": {"vm_ipv4_address": "192.168.200.30"}}}}}})
        error = io.StringIO()
        with patch.object(compiler.model, "app_manifest", return_value=manifest), \
                patch.object(compiler.model, "validate_manifest_schema"), \
                redirect_stderr(error), self.assertRaises(SystemExit):
            compiler.compile_registry(path, ["demo"], repo_root=REPO_ROOT)
        self.assertIn("apps.demo: its Alpine app VM ", error.getvalue())
        self.assertIn("only the image of a connector builds an app VM", error.getvalue())

    def test_platform_resources_inventory_does_not_override_dom0_remote_tmp(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output = Path(tmpdir) / "boxa.yml"
            original_run = runtime.subprocess.run

            def fake_run(argv, **_kwargs):
                rendered_output = Path(argv[argv.index("--output") + 1])
                rendered_output.write_text(
                    """---
all:
  children:
    k001_dom0:
      hosts:
        boxa-dom0:
          node_name: boxa
""",
                    encoding="utf-8",
                )

            runtime.subprocess.run = fake_run
            try:
                runtime.render_inventory("boxa", output, "example.ts.net", repo_root=REPO_ROOT)
            finally:
                runtime.subprocess.run = original_run

            inventory = yaml.safe_load(output.read_text(encoding="utf-8"))

        self.assertNotIn(
            "ansible_remote_tmp",
            inventory["all"]["children"]["k001_dom0"]["hosts"]["boxa-dom0"],
        )

    def test_platform_resources_inventory_passes_dom0_bridge_ports(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output = Path(tmpdir) / "boxb.yml"
            calls = []
            original_run = runtime.subprocess.run

            def fake_run(argv, **_kwargs):
                calls.append(argv)
                rendered_output = Path(argv[argv.index("--output") + 1])
                rendered_output.write_text("---\nall: {}\n", encoding="utf-8")

            runtime.subprocess.run = fake_run
            try:
                runtime.render_inventory(
                    "boxb",
                    output,
                    "example.ts.net",
                    {"boxb": {"dom0_bridge_ports": {"iot": ["eth3"]}}}, repo_root=REPO_ROOT
                )
            finally:
                runtime.subprocess.run = original_run

        self.assertIn("--dom0-bridge-port", calls[0])
        index = calls[0].index("--dom0-bridge-port")
        self.assertEqual(calls[0][index + 1], "iot=eth3")

    def test_platform_resources_vars_marks_desired_json_unsafe(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output = Path(tmpdir) / "extra-vars.yml"
            runtime.write_platform_resources_vars(
                output,
                {"plain": "value"},
                '{"config_path": "{{ xen_guest_config_dir }}/usr-alice.cfg"}',
            )
            text = output.read_text(encoding="utf-8")

        self.assertIn("plain: value\n", text)
        self.assertIn("platform_resources_desired_json: !unsafe |-\n", text)
        self.assertIn('  {"config_path": "{{ xen_guest_config_dir }}/usr-alice.cfg"}\n', text)

    def test_app_scoped_reconcile_mutates_only_selected_resource_key_files(self):
        reconciler = load_reconcile_module()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "app-resources"
            self.configure_reconciler_root(reconciler, root)
            selected_rule = {
                "node": "boxa",
                "app": "selected",
                "resource": "web",
                "in_interface": "eth2",
                "out_interface": "eth3",
                "source": "192.168.200.10",
                "destination": "192.168.100.10",
                "protocol": "tcp",
                "ports": [8080],
                "comment": "selected-web",
            }
            other_rule = dict(selected_rule)
            other_rule.update(
                {
                    "app": "other",
                    "resource": "admin",
                    "ports": [9443],
                    "comment": "other-admin",
                }
            )
            desired = self.desired_for_rules([selected_rule, other_rule])
            args = argparse.Namespace(
                scope_app=[],
                node_name="boxa",
                node_role="router",
            )
            with redirect_stdout(io.StringIO()):
                reconciler.apply_resources(desired, args)
            other_files = sorted((root / "router-forward.d").glob("*.nft"))
            other_content_before = {
                path.name: path.read_text(encoding="utf-8") for path in other_files
            }

            selected_rule_changed = dict(selected_rule)
            selected_rule_changed["ports"] = [8081]
            desired_changed = self.desired_for_rules([selected_rule_changed, other_rule])
            args.scope_app = ["selected"]
            with redirect_stdout(io.StringIO()):
                reconciler.apply_resources(desired_changed, args)

            other_after = {
                path.name: path.read_text(encoding="utf-8")
                for path in (root / "router-forward.d").glob("*.nft")
                if "other" in path.read_text(encoding="utf-8")
            }
            self.assertEqual(
                {
                    name: content
                    for name, content in other_content_before.items()
                    if "other" in content
                },
                other_after,
            )
            rendered = "\n".join(
                path.read_text(encoding="utf-8")
                for path in (root / "router-forward.d").glob("*.nft")
            )
            self.assertIn("8081", rendered)
            self.assertNotIn(" 8080 accept", rendered)

    def test_full_and_app_scoped_apply_converge_to_same_snippets(self):
        reconciler = load_reconcile_module()
        rule_a = {
            "node": "boxa",
            "app": "app-a",
            "resource": "web",
            "in_interface": "eth2",
            "out_interface": "eth3",
            "source": "192.168.200.10",
            "destination": "192.168.100.10",
            "protocol": "tcp",
            "ports": [8080],
            "comment": "app-a-web",
        }
        rule_b = dict(rule_a)
        rule_b.update({"app": "app-b", "ports": [9443], "comment": "app-b-web"})
        desired = self.desired_for_rules([rule_a, rule_b])
        with tempfile.TemporaryDirectory() as full_tmp, tempfile.TemporaryDirectory() as scoped_tmp:
            full_root = Path(full_tmp) / "app-resources"
            scoped_root = Path(scoped_tmp) / "app-resources"
            args = argparse.Namespace(scope_app=[], node_name="boxa", node_role="router")

            self.configure_reconciler_root(reconciler, full_root)
            with redirect_stdout(io.StringIO()):
                reconciler.apply_resources(desired, args)
            full_files = {
                path.name: path.read_text(encoding="utf-8")
                for path in (full_root / "router-forward.d").glob("*.nft")
            }

            self.configure_reconciler_root(reconciler, scoped_root)
            args.scope_app = ["app-a"]
            with redirect_stdout(io.StringIO()):
                reconciler.apply_resources(desired, args)
            args.scope_app = ["app-b"]
            with redirect_stdout(io.StringIO()):
                reconciler.apply_resources(desired, args)
            scoped_files = {
                path.name: path.read_text(encoding="utf-8")
                for path in (scoped_root / "router-forward.d").glob("*.nft")
            }

            self.assertEqual(full_files, scoped_files)

    def test_scoped_verification_checks_only_selected_live_rules(self):
        reconciler = load_reconcile_module()
        selected = {
            'node': 'boxa', 'app': 'platform', 'resource': 'runner-web',
            'in_interface': 'eth5', 'out_interface': 'eth0',
            'source': '192.168.175.11', 'destination': '',
            'protocol': 'tcp', 'ports': [443], 'comment': 'runner-web',
        }
        other = dict(selected, app='other', resource='other-web', ports=[8443])
        desired = self.desired_for_rules([selected, other])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.configure_reconciler_root(reconciler, root / 'resources')
            nft = root / 'nft'; nft.touch()
            args = argparse.Namespace(scope_app=['platform'], node_name='boxa', node_role='router', nft=nft)
            with redirect_stdout(io.StringIO()):
                reconciler.apply_resources(desired, args)
            identity = next(item['rendered_rule_identity'] for item in
                            desired['app_resource_effective_files'] if item['owners'] == ['platform'])
            with patch.object(reconciler.subprocess, 'run', return_value=
                              subprocess.CompletedProcess([], 0, identity, '')), redirect_stdout(io.StringIO()):
                reconciler.verify_resources(desired, args)
                args.scope_app = []
                with self.assertRaises(SystemExit):
                    reconciler.verify_resources(desired, args)
                args.scope_app = ['platform']
            with patch.object(reconciler.subprocess, 'run', return_value=
                              subprocess.CompletedProcess([], 0, '', '')), redirect_stdout(io.StringIO()), \
                    self.assertRaises(SystemExit):
                reconciler.verify_resources(desired, args)

    def test_verification_needs_the_declared_state_not_an_apply_record(self):
        # A replaced guest root has the declared snippets but no apply record.
        reconciler = load_reconcile_module()
        rule = {
            'node': 'boxa', 'app': 'platform', 'resource': 'runner-web',
            'in_interface': 'eth5', 'out_interface': 'eth0',
            'source': '192.168.175.11', 'destination': '',
            'protocol': 'tcp', 'ports': [443], 'comment': 'runner-web',
        }
        desired = self.desired_for_rules([rule])
        identity = desired['app_resource_effective_files'][0]['rendered_rule_identity']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.configure_reconciler_root(reconciler, root / 'resources')
            nft = root / 'nft'; nft.touch()
            args = argparse.Namespace(scope_app=[], node_name='boxa', node_role='router', nft=nft)
            live = subprocess.CompletedProcess([], 0, identity, '')
            with patch.object(reconciler.subprocess, 'run', return_value=live), \
                    redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                reconciler.verify_resources(desired, args)
            self.assertIn('missing snippet', output.getvalue())
            with redirect_stdout(io.StringIO()):
                reconciler.apply_resources(desired, args)
            with patch.object(reconciler.subprocess, 'run', return_value=live), \
                    redirect_stdout(io.StringIO()) as output:
                reconciler.verify_resources(desired, args)
            self.assertEqual(json.loads(output.getvalue()), {'checked': 1, 'ok': True})
            self.assertFalse(any(root.rglob('last-applied.json')))

    def test_box_access_runs_only_one_router_playbook(self):
        compiled = {
            "compiler_version": model.COMPILER_VERSION,
            "registry_sha512": "a" * 128,
            "managed_iot_devices": [],
            "box_configs": {
                "boxa": {
                    "access": model.default_box_access(),
                    "dhcp_reservations": [],
                }
            },
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".run" / "platform-resources").mkdir(parents=True)
            with patch.object(
                runtime, "render_inventory"
            ), patch.object(runtime.subprocess, "run") as runner:
                runtime.run_box_access(
                    "apply", compiled, "boxa", "example.ts.net", "b" * 40, repo_root=root
                )
        command = runner.call_args.args[0]
        self.assertIn(str(root / "ansible" / "playbooks" / "32-platform-box-access.yml"), command)
        self.assertEqual(command[command.index("--limit") + 1], "boxa-router")
        joined = " ".join(command)
        self.assertNotIn("platform-resources.yml", joined)
        self.assertNotIn("shared-guests", joined)
        self.assertNotIn("dom0", joined)

    def test_box_access_check_mode_is_limited_to_the_same_router_playbook(self):
        compiled = {
            "compiler_version": model.COMPILER_VERSION,
            "registry_sha512": "a" * 128,
            "managed_iot_devices": [],
            "box_configs": {
                "boxb": {
                    "access": model.default_box_access(),
                    "dhcp_reservations": [],
                }
            },
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".run" / "platform-resources").mkdir(parents=True)
            with patch.object(
                runtime, "render_inventory"
            ), patch.object(runtime.subprocess, "run") as runner:
                runtime.run_box_access(
                    "apply", compiled, "boxb", "example.ts.net", "b" * 40,
                    check_mode=True, repo_root=root,
                )
        command = runner.call_args.args[0]
        self.assertIn("--check", command)
        self.assertEqual(command[command.index("--limit") + 1], "boxb-router")

    def test_box_access_check_mode_runs_read_only_verification(self):
        playbook = yaml.safe_load(
            (REPO_ROOT / "ansible" / "playbooks" / "32-platform-box-access.yml").read_text(
                encoding="utf-8"
            )
        )
        tasks = playbook[0]["tasks"]
        verification = next(
            task
            for task in tasks
            if task.get("name") == "Verify the selected router configuration and declared paths"
        )
        controller_ping = next(
            task
            for task in tasks
            if task.get("name") == "Check controller reachability to the selected router"
        )
        self.assertIs(verification["check_mode"], False)
        self.assertIs(controller_ping["check_mode"], False)

    def test_box_access_probe_accepts_direct_and_derp_but_not_unknown_replies(self):
        play = yaml.safe_load((REPO_ROOT / "ansible/playbooks/32-platform-box-access.yml").read_text())[0]
        tasks = play["tasks"]
        probe = next(task for task in tasks if task.get("register") == "platform_box_access_controller_ping")
        self.assertEqual(probe["ansible.builtin.command"]["argv"], [
            "tailscale", "ping", "--c", "1", "--until-direct=false", "--timeout=5s", "{{ ansible_host }}",
        ])
        self.assertNotIn("failed_when", probe)
        self.assertNotIn("ignore_errors", probe)
        self.assertEqual(probe["delegate_to"], "localhost")
        validation = next(task for task in tasks if task["name"] == "Require a recognized reply from the selected router")
        notice = tasks[-1]
        self.assertEqual(validation["ansible.builtin.assert"]["that"], [
            "platform_box_access_controller_ping.stdout_lines | length == 1",
            "platform_box_access_controller_ping.stdout is match(platform_box_access_reply_pattern)",
        ])
        pattern = play["vars"]["platform_box_access_reply_pattern"].replace("{{ platform_box_access_router_hostname | regex_escape }}", re.escape("boxa-router")).replace("{{ platform_magicdns_suffix | regex_escape }}", re.escape("example.ts.net"))
        self.assertNotIn("{{", pattern)
        self.assertEqual(notice["when"], "'via DERP(' in platform_box_access_controller_ping.stdout")
        def accepted(output):
            return len(output.splitlines()) == 1 and re.match(pattern, output) is not None
        for endpoint in ("DERP(nue)", "192.0.2.1:41641", "[2001:db8::1]:41641"):
            output = f"pong from boxa-router (100.64.0.1) via {endpoint} in 291ms"
            with self.subTest(endpoint=endpoint):
                self.assertTrue(accepted(output))
                self.assertEqual("via DERP(" in output, endpoint.startswith("DERP"))
        valid = "pong from boxa-router (100.64.0.1) via DERP(nue) in 291ms"
        self.assertTrue(accepted(valid.replace("boxa-router", "boxa-router.example.ts.net")))
        for output in ("", "ping timed out", "100.64.0.1 is local Tailscale IP", valid.replace("boxa-router", "boxb-router"), valid.replace("DERP(nue)", "unknown"), valid + "\n" + valid, valid + " unexpected"):
            with self.subTest(output=output):
                self.assertFalse(accepted(output))
        role = next(task for task in tasks if task.get("ansible.builtin.import_role", {}).get("name") == "router-verification")
        self.assertLess(tasks.index(role), tasks.index(probe))
        self.assertNotIn("ignore_errors", role)


if __name__ == "__main__":
    unittest.main()
