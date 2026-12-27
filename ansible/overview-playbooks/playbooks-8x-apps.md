# 80-platform-resources.yml

Applies platform-owned app resource policy on the router, from a deployment
registry compiled by `ansible/bin/platform-resources`. It renders router include files from symbolic
app zone declarations, then records apply provenance under
`/etc/klokast/platform-resources/`.

The TCB boundary for this flow is defined in `doc/architecture.md`.

- `router-accepted-health-verification`: checks the router services before a
  change.
- `app-resources`: applies keyed router-forward snippets under
  `/etc/klokast/app-resources/router-forward.d/`, which the router firewall
  includes.
- `platform-resources-metadata`: records the apply provenance.
- `app-resources-verification`: checks persisted include files and the live
  nftables ruleset for every expected compiled rule.

# 81-platform-resources-verify.yml

Verification-only variant of `80-platform-resources.yml`. It checks the
persisted and live platform-resource rules on the router without a change.


# 82-bootstrap-iso-debian-builder.yml

No host. The play targets the `backend` group, and the shared `bak` VMs that
formed it are removed. See the
[bootstrap ISO status](../../apps/bootstrap-iso-debian/build-bootstrap-iso.md).

# Dedicated App VMs

An application requests a dedicated VM through the `app_vm` resource type. An
`app_vm` is deployable only from the image of a
[connector](../../doc/connectors.md). The compiler renders its firewall grants and
Tailnet tag from the app manifest plus the private deployment registry.

The per-user Debian app VM type `per_user_app_vm` and its playbook
`79-platform-app-vms.yml` are retired; the compiler refuses the type.

# Future storage-aware application playbooks

Application playbooks that need placement decisions from available box SSD
capacity should run `roles/storage-inspection` against the candidate dom0 hosts.
The role is read-only and publishes structured facts for disks, partitions,
volume groups, logical volumes, mounts, and the managed Platform SSD layout.
