#!/usr/bin/env python3
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]


class AppOpenRcTemplateTest(unittest.TestCase):
    def test_immich_private_ingress_allows_slow_sidecar_startup(self):
        tasks = (
            REPO_ROOT
            / "apps/immich/ansible/roles/immich-private-ingress/tasks/main.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("retries: 120", tasks)
        self.assertIn("delay: 5", tasks)
        self.assertIn("immich_private_ingress_tailscale_container_name", tasks)


if __name__ == "__main__":
    unittest.main()
