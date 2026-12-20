# 6x Ops Controller

## Controller creation

No playbook creates a controller. The guardian of the box creates it in the
common VM transaction with `ansible/bin/platform-update create`; see
[VM creation](../../doc/platform-updates.md#vm-creation). The accepted router
must already have the `ops` control-network VIF, interface configuration and
egress policy; see [controller IPv6](../../doc/architecture.md#controller-ipv6).

The finalizer of a created controller makes its Instance read key,
`/home/smith/.ssh/github-klokast-instance`. Register its public key as a
read-only deploy key of the private Instance repository and install the
separate OAuth credentials from the operator workstation; see
[independent controller setup](../../doc/platform-deploy.md#independent-controller-setup).

For ordinary Instance Git authoring on the active development controller, use
`68-ops-instance-git.yml`. It prepares a controller-held SSH key and configures
the existing checkout after GitHub access is verified. See
[development Instance Git access](../../doc/platform-syscalls.md#development-instance-git-access)
for registration, invocation and revocation.

Trust boundary:

- `<box>-ops` belongs to the Control TCB.
- app manifests cannot place workloads in the `ops` control zone.
- AI runners provide a remote terminal to the controller. They hold no
  Platform private state or controller credentials.

## Controller package policy

The controller APK world is an exact allowlist. Verification refuses
unexpected world entries; investigate their origin, add justified packages to
the allowlist, and replace the controller.

Controllers from `ops-alpine-v1` also retain that image profile's package list.
This keeps the matching kernel modules, initramfs tools, and ext4 recovery tools
installed. Creation and verification share this policy. Verification checks
that modules for the running Xen kernel and `fsck.ext4` are present before
replacement acceptance.

A configuration change of an existing controller is a replacement.
