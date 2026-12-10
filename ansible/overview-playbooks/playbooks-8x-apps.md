# Nextcloud

Nextcloud v2 owns its runner and installer under `apps/nextcloud-v2/`.
Its installer is
[`apps/nextcloud-v2/ansible/playbooks/82-klokast-node.yml`](../../apps/nextcloud-v2/ansible/playbooks/82-klokast-node.yml).
See the [application instructions](../../apps/nextcloud-v2/README.md).

# 80-platform-resources.yml

Applies platform-owned app resource policy on the router, from a deployment
registry compiled by `ansible/bin/platform-resources`. This is the preferred
control-plane path for app work. It renders router include files from symbolic
app zone declarations, then records apply provenance under
`/etc/klokast/platform-resources/`.

The TCB boundary for this flow is defined in `doc/architecture.md`. App
install playbooks verify and consume applied resources; they do not own raw
topology, Tailnet ownership, dom0 state, or privileged builder placement.

- `router-accepted-health-verification`: checks the router services before a
  change.
- `app-resources`: applies keyed router-forward snippets under
  `router-forward.d/`, behind the stable
  `/etc/klokast/app-resources/router-forward.nft` anchor.
- `platform-resources-metadata`: records the apply provenance.
- `app-resources-verification`: checks persisted include files and the live
  nftables ruleset for every expected compiled rule.

App install playbooks must not mutate router or VM firewall policy directly.
They should verify that required app resources are already applied.

# 81-platform-resources-verify.yml

Verification-only variant of `80-platform-resources.yml`. It checks the
persisted and live platform-resource rules on the router without a change.


# 82-bootstrap-iso-debian-builder.yml

No host. The play targets the `backend` group, and the shared `bak` VMs that
formed it are removed. See the
[bootstrap ISO status](../../apps/bootstrap-iso-debian/build-bootstrap-iso.md).

# Dedicated App VMs

An application requests a dedicated VM through the `app_vm` resource type. An
`app_vm` is deployable only as an appliance (`print-server`, `exit-node`)
through its fixed image workflow. The compiler renders its firewall grants and
Tailnet tags from the app manifest plus the private deployment registry.
App-specific automation then consumes the approved grant; it does not mutate
dom0/router/firewall baselines directly.

The per-user Debian app VM type `per_user_app_vm` and its playbook
`79-platform-app-vms.yml` are retired; the compiler refuses the type.

# Future storage-aware application playbooks

Application playbooks that need placement decisions from available box SSD
capacity should run `roles/storage-inspection` against the candidate dom0 hosts.
The role is read-only and publishes structured facts for disks, partitions,
volume groups, logical volumes, mounts, and the managed Platform SSD layout.
