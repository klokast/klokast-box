#!/usr/bin/env python3
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
DOM0_HEALTH_PROGRAM = (
    REPO_ROOT / "ansible" / "roles" / "dom0-health-verification" / "files" / "dom0_health.py"
)
# Each program that writes the Xen configuration of a guest.
XEN_GUEST_WRITERS = [
    REPO_ROOT / "ansible" / "roles" / path
    for path in (
        "appliance/files/appliance-dom0.py",
        "dom0-image-builder/files/dom0-build-host",
        "infrastructure-guest/files/infrastructure-guest-dom0",
        "vm-template-builder/files/vm-template-build-dom0",
    )
]
DOM0_PLAYBOOK_OVERVIEW = (
    REPO_ROOT / "ansible" / "overview-playbooks" / "playbooks-2x-dom0.md"
)


class Dom0RebootSafetyTest(unittest.TestCase):
    def test_dom0_health_fails_dirty_lbu_status(self):
        text = DOM0_HEALTH_PROGRAM.read_text(encoding="utf-8")

        self.assertIn('lbu_status = capture(["lbu", "status"])', text)
        self.assertIn('lbu_status["stdout"].strip() == ""', text)
        self.assertIn("lbu status is not clean", text)

    def test_dom0_health_fails_tailscale_dns_fight(self):
        text = DOM0_HEALTH_PROGRAM.read_text(encoding="utf-8")

        self.assertIn("tailscale_dns_health", text)
        self.assertIn("resolv\\.conf overwritten|dns-fight", text)
        self.assertIn("Tailscale DNS health entries", text)

    def test_dom0_health_requires_tailscale_openrc_boot_enablement(self):
        text = DOM0_HEALTH_PROGRAM.read_text(encoding="utf-8")

        self.assertIn('Path("/etc/runlevels/default/tailscale")', text)
        self.assertIn('os.path.realpath(tailscale_openrc_path)', text)
        self.assertIn("Tailscale is not enabled in the OpenRC default runlevel", text)

    def test_xen_guest_configs_stay_pvh_without_device_model(self):
        for path in XEN_GUEST_WRITERS:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertRegex(text, r"type = [\'\"]pvh[\'\"]")
                self.assertNotIn("device_model", text)
                self.assertNotRegex(text, r"builder *= *[\'\"]hvm")

    def test_dom0_docs_explain_expected_xen_qemu_warning(self):
        text = DOM0_PLAYBOOK_OVERVIEW.read_text(encoding="utf-8")

        self.assertIn("qemu-xen is unavailable", text)
        self.assertIn("type = \"pvh\"", text)
        self.assertIn("no QEMU packages, binaries, or", text)
        self.assertIn("Do not add `device_model_version`", text)


if __name__ == "__main__":
    unittest.main()
