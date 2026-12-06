# Router playbooks

The repository has no first router installer. The common router update
replaces an accepted router; see
[VM images and replacement](../../doc/platform-updates.md#provisioning-and-boot-recovery).

## 31-vm-router.yml

The playbook verifies the protected accepted router assignment, router
services, packages, kernel, and configuration. It makes no package or Xen
changes, and it refuses a box that has no accepted router.
`platform-resources apply` runs it to apply router topology for application
resources.
