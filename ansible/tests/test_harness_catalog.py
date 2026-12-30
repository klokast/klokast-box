"""The harness catalog, and the code that cannot import it."""
import json
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
sys.path.insert(0, str(ROOT / 'ansible/roles/vm-template-builder/files'))
import harness_catalog as catalog  # noqa: E402
import update_history  # noqa: E402

BUILDER = ROOT / 'ansible/roles/vm-template-builder/files'


class Catalog(unittest.TestCase):
    def test_each_harness_has_a_release_module(self):
        for name in catalog.NAMES:
            module = catalog.artifact(name)
            for function in ('latest', 'version', 'resolve', 'verify', 'files'):
                self.assertTrue(callable(getattr(module, function)), name + ' ' + function)

    def test_an_unknown_harness_error_lists_the_supported_names(self):
        with self.assertRaisesRegex(ValueError, "unknown harness 'mistral'; supported: claude, codex"):
            catalog.harness('mistral')

    def test_versions_of_the_program_output(self):
        self.assertEqual(catalog.installed_version('claude', '2.1.3 (Claude Code)\n'), '2.1.3')
        self.assertEqual(catalog.installed_version('codex', 'codex-cli 0.179.0\n'), '0.179.0')
        for output in ('', 'codex-cli 0.1.0-alpha'):
            with self.assertRaisesRegex(ValueError, 'cannot read the Codex version'):
                catalog.installed_version('codex', output)

    def test_versions_of_an_image_and_of_a_recorded_configuration(self):
        self.assertEqual(catalog.frozen_versions({'codex': {'version': '1.2.3'}}), {'codex': '1.2.3'})
        self.assertEqual(catalog.recorded_versions({'claude_version': '2.1.3-r1', 'codex_version': '1.2.3', 'x': 1}),
                         {'claude': '2.1.3-r1', 'codex': '1.2.3'})


class StandaloneCode(unittest.TestCase):
    """dom0, the image builder and the guests get single files, so they repeat the names."""

    def test_the_public_image_profile_names_no_harness(self):
        profile = json.loads((ROOT / 'ansible/update-profiles/air-alpine-v1.json').read_text())
        self.assertFalse({'harness', *catalog.NAMES} & set(profile))

    def test_the_boot_keeps_the_state_of_the_harness_of_the_image(self):
        import tempfile
        import vm_infrastructure_storage as storage
        self.assertEqual(storage.AIR_HARNESS_HOME, {name: catalog.harness(name)['state'] for name in catalog.NAMES})
        with tempfile.TemporaryDirectory() as directory:
            etc = Path(directory)
            with self.assertRaisesRegex(RuntimeError, 'contains no harness; the home was not changed'):
                storage.air_home(etc)
            (etc / 'klokast-claude.json').touch()
            self.assertEqual(storage.air_home(etc), storage.AIR_HOME + ('.claude', '.claude.json'))
            (etc / 'klokast-codex.json').touch()
            self.assertEqual(storage.air_home(etc), storage.AIR_HOME + ('.claude', '.claude.json', '.codex'))

    def test_update_history_and_status_packages(self):
        packages = {name: catalog.harness(name)['package'] for name in catalog.NAMES}
        self.assertEqual({k: v for k, v in update_history.UPSTREAM.items() if k != 'tailscale'}, packages)
        status = (ROOT / 'ansible/lib/machine_status.py').read_text()
        tools = re.search(r'for tool in ([a-z ]+); do', status).group(1).split()
        self.assertEqual(set(tools) - {'tailscale'}, set(catalog.NAMES))

    def test_builder_smoke_test_and_checks_name_each_harness(self):
        files = [BUILDER / 'vm-template-build-guest', BUILDER / 'vm-template-smoke-guest',
                 ROOT / 'ansible/lib/vm_control_probe.py', ROOT / 'ansible/roles/air-verification/tasks/main.yml']
        for path in files:
            text = path.read_text()
            for name in catalog.NAMES:
                self.assertIn('klokast-' + name + '.json', text, str(path))

    def test_release_evidence_names_the_checksum(self):
        import platform_updates
        self.assertEqual(platform_updates.HARNESS_CHECKSUMS,
                         {name: catalog.harness(name)['checksum'] for name in catalog.NAMES})

    def test_retention_covers_the_state_of_each_harness(self):
        import log_retention
        paths = [rule.root for rule in log_retention.POLICY]
        for name in catalog.NAMES:
            state = log_retention.AGENT + '/' + catalog.harness(name)['state'][0]
            self.assertTrue(any(path == state for path in paths), state)
            history = [rule.root + '/history.jsonl' for rule in log_retention.POLICY if rule.rule == 'history']
            self.assertIn(log_retention.AGENT + '/' + catalog.harness(name)['prompt_history'], history)
        self.assertEqual(set(log_retention.REWRITE), {catalog.harness(name)['state'][0] for name in catalog.NAMES})

    def test_no_shared_python_code_names_a_harness_program(self):
        """Controller code reads the catalog; only the listed files repeat a program path."""
        allowed = {'harness_catalog.py', 'vm_control_probe.py', 'log_retention.py'}
        found = {path.name for path in (ROOT / 'ansible/lib').glob('*.py')
                 if any(catalog.harness(name)['program'] in path.read_text() for name in catalog.NAMES)}
        self.assertEqual(found - allowed, set())


if __name__ == '__main__':
    unittest.main()
