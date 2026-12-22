#!/usr/bin/env python3
import importlib.util
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "ansible" / "bin" / "platform-image-build"
MUSIC_CTL = REPO_ROOT / "apps" / "music" / "bin" / "musicctl"


def load_module(path, name):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class PlatformImageBuildTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_module(SCRIPT, "platform_image_build")

    def app_specs(self, app):
        app_dir = REPO_ROOT / "apps" / app
        _path, manifest, upstream, _built = self.mod.load_manifest(app_dir)
        return self.mod.selected_specs(app_dir, manifest, upstream, set())

    def test_music_manifest_resolves_pinned_base_images(self):
        for app in ("music",):
            specs = self.app_specs(app)
            self.assertEqual(len(specs), 1)
            self.assertIn("ALPINE_IMAGE", specs[0]["build_args"])
            self.assertGreaterEqual(len(specs[0]["build_args"]["ALPINE_IMAGE"]), 2)
            self.assertRegex(
                specs[0]["build_args"]["ALPINE_IMAGE"][0],
                r"^docker\.io/library/alpine@sha256:[0-9a-f]{64}$",
            )
            self.assertRegex(
                specs[0]["build_args"]["ALPINE_IMAGE"][1],
                r"^docker\.1ms\.run/library/alpine@sha256:[0-9a-f]{64}$",
            )

    def test_rejects_unpinned_required_upstream_images(self):
        with self.assertRaises(SystemExit):
            self.mod.resolve_build_args(
                {"alpine": {"canonical": "docker.io/library/alpine", "digest": ""}},
                {"build_args": {"ALPINE_IMAGE": "alpine"}},
                "test-image",
            )

    def test_deploy_templates_do_not_build_on_target(self):
        templates = [
            REPO_ROOT
            / "apps"
            / "music"
            / "ansible"
            / "roles"
            / "music-backend"
            / "templates"
            / "music-backend-deploy.sh.j2",
        ]
        for template in templates:
            text = template.read_text(encoding="utf-8")
            self.assertNotIn("podman_cmd build", text)
            self.assertIn("podman_cmd image exists", text)

    def test_builder_uses_chroot_isolation(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('"--isolation=chroot"', text)

    def test_archive_upload_does_not_depend_on_remote_variables(self):
        text = SCRIPT.read_text(encoding="utf-8")
        upload_body = text.split("def upload_archive", 1)[1].split("def artifact_path", 1)[0]
        self.assertIn('"dd"', upload_body)
        self.assertIn("remote_script", upload_body)
        self.assertNotIn('"sh", "-c"', upload_body)


class AppControlImageBuildTest(unittest.TestCase):
    def test_music_install_uses_platform_image_build_commands(self):
        ctl = load_module(MUSIC_CTL, "music_ctl")
        # A fixture Tailnet name: the test does not read the Tailscale state of the machine that runs it.
        with patch.object(ctl, "run") as run, patch.object(ctl, "magicdns_suffix", return_value="fixture.ts.net"):
            ctl.build_and_load_images("boxa")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn("fixture.ts.net", commands[0])
        self.assertEqual(commands[0][-1], "build")
        self.assertEqual(commands[1][-1], "load")
        self.assertIn("platform-image-build", commands[0][0])
        self.assertIn("music", commands[0])



class ControllerGuardTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_module(SCRIPT, "platform_image_build_guard")

    def test_build_refuses_without_the_controller_guard(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(self.mod, "CONTROLLER_GUARD", Path(temporary) / "missing-guard"), \
                patch.object(self.mod, "run") as run:
            with self.assertRaises(SystemExit):
                self.mod.ensure_controller("boxa")
            run.assert_not_called()

    def test_build_asks_the_guard_for_the_owner_of_the_box(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = Path(temporary) / "guard"
            guard.write_text("#!/bin/sh\nexit 0\n")
            guard.chmod(0o700)
            with patch.object(self.mod, "CONTROLLER_GUARD", guard), patch.object(self.mod, "run") as run, \
                    patch.object(self.mod.getpass, "getuser", return_value="smith"):
                self.mod.ensure_controller("boxa")
            run.assert_called_once_with([str(guard), "--require-box", "boxa"])


if __name__ == "__main__":
    unittest.main()
