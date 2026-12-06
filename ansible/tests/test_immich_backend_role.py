#!/usr/bin/env python3
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
TASKS = REPO_ROOT / "apps" / "immich" / "ansible" / "roles" / "immich-backend" / "tasks" / "main.yml"
DEFAULTS = REPO_ROOT / "apps" / "immich" / "ansible" / "roles" / "immich-backend" / "defaults" / "main.yml"
DEPLOY_TEMPLATE = REPO_ROOT / "apps" / "immich" / "ansible" / "roles" / "immich-backend" / "templates" / "immich-backend-deploy.sh.j2"
POSTGRES_ENV = REPO_ROOT / "apps" / "immich" / "ansible" / "roles" / "immich-backend" / "templates" / "immich-postgres.env.j2"


class ImmichBackendRoleTest(unittest.TestCase):
    def test_restic_is_retired_and_its_files_are_removed(self):
        # doc/cryptography.md does not permit restic.
        tasks = TASKS.read_text(encoding="utf-8")
        defaults = DEFAULTS.read_text(encoding="utf-8")
        templates = TASKS.parents[1] / "templates"

        self.assertNotIn("IMMICH_RESTIC", tasks + defaults)
        self.assertNotIn("restic snapshots", tasks)
        for name in ("immich-backup-run.sh.j2", "immich-restic.env.j2", "immich-periodic-backup.j2"):
            self.assertFalse((templates / name).exists(), name)
        self.assertIn("- name: Remove the retired restic backup files", tasks)
        for path in ("/etc/periodic/hourly/immich-backup", "/usr/local/sbin/immich-backup-run",
                     '"{{ immich_env_root }}/restic.env"', '"{{ immich_service_root }}/ssh"'):
            self.assertIn("    - " + path + "\n", tasks)
        self.assertIn("regexp: ' immich-restic '", tasks)
        self.assertIn("when: immich_retired_restic_sshd_policy.changed", tasks)

    def test_deploy_owns_postgres_and_valkey_named_volumes(self):
        deploy = DEPLOY_TEMPLATE.read_text(encoding="utf-8")
        postgres_env = POSTGRES_ENV.read_text(encoding="utf-8")

        self.assertIn("PGDATA=/var/lib/postgresql/data/pgdata", postgres_env)
        self.assertIn("ensure_volume_owner() {", deploy)
        self.assertIn('-v "$volume:/target"', deploy)
        self.assertIn('-c "chown -R $uid:$gid /target"', deploy)
        self.assertIn("postgres_runtime_uid=$(image_user_id \"$immich_postgres_ref\" postgres u)", deploy)
        self.assertIn("postgres_runtime_gid=$(image_user_id \"$immich_postgres_ref\" postgres g)", deploy)
        self.assertIn("valkey_runtime_uid=$(image_user_id \"$valkey_ref\" valkey u)", deploy)
        self.assertIn("valkey_runtime_gid=$(image_user_id \"$valkey_ref\" valkey g)", deploy)
        self.assertIn(
            'ensure_volume_owner "$volume_postgres" "$postgres_runtime_uid" "$postgres_runtime_gid"',
            deploy,
        )
        self.assertIn(
            'ensure_volume_owner "$volume_valkey" "$valkey_runtime_uid" "$valkey_runtime_gid"',
            deploy,
        )
        self.assertLess(
            deploy.index('ensure_volume_owner "$volume_postgres"'),
            deploy.index("podman_cmd pod create"),
        )
        self.assertLess(
            deploy.index('ensure_volume_owner "$volume_valkey"'),
            deploy.index("podman_cmd pod create"),
        )


if __name__ == "__main__":
    unittest.main()
