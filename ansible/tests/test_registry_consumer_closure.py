#!/usr/bin/env python3
"""Regression checks for adopted registry consumers with no legacy file."""

import importlib.util
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL = Path("/home/smith/private/klokast/platform-resources.yml")


def load(name, relative):
    loader = SourceFileLoader(name, str(REPO_ROOT / relative))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class RegistryConsumerClosureTest(unittest.TestCase):
    def test_core_consumers_default_to_the_canonical_source_selector(self):
        resources = load("closure_resources", "ansible/bin/platform-resources")
        with patch.object(resources.sys, "argv", ["platform-resources", "show"]):
            self.assertEqual(Path(resources.parse_args().registry), CANONICAL)

        mapper = load("closure_mapper", "ansible/bin/platform-map")
        args = mapper.build_parser().parse_args(["refresh"])
        self.assertEqual(args.resources_registry, CANONICAL)

    def test_platform_check_does_not_require_the_selector_to_exist(self):
        text = (REPO_ROOT / "ansible/bin/platform-check").read_text(encoding="utf-8")
        self.assertNotIn('if [ ! -f "$registry" ]', text)
        self.assertIn(str(CANONICAL), text)


if __name__ == "__main__":
    unittest.main()
