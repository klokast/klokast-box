# Tailscale device lifecycle

The controller Ansible role installs `ts-devices-list` and
`ts-device-delete-stale` as root-owned wrappers, with narrow privilege rules.
Each controller holds its own root-only device OAuth credential.
See [credential setup](40-tailscale-wrapper-setup-policy.md).

Use the owning workflow for normal cleanup. The application removal
playbooks and the runner retirement playbooks use the `tailscale-stale-device`
role for the identity that they own. Each playbook previews first and deletes
only after its own confirmation variable is set.

The role deletes only exact-name offline matches with the expected tag. The
installed delete wrapper re-fetches and checks ID, hostname, tag, and offline
state before calling the API. Online devices and unknown state are preserved.

For whole-box decommission, use `ansible/bin/decommission-box --box BOX` and
its preview and operator gates. See the [CLI index](../../doc/cli-tools.md).
An OAuth authentication failure requires credential correction; do not substitute
an unrelated credential or add broad privileges.
