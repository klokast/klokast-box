# Platform Map

## 70. `70-platform-map.yml`

Purpose:
- Collect read-only facts for the current Platform state.
- Feed `ansible/bin/platform-map refresh`, which writes the ignored summary
  file `/var/lib/klokast/platform-map/current.json`.

The playbook targets:
- `dom0` hosts for storage, LVM, Xen domain, and RAM capacity facts.
- `podman_vms` hosts for rootless Podman runtime, container, pod, volume,
  filesystem, and RAM facts.

The CLI also collects local deployment-server facts, Tailscale status, Hetzner
metadata when available, and NanoKVM/OOB status from the controller.

Typical usage:

```sh
ansible/bin/platform-map refresh --boxes boxa,boxb
ansible/bin/platform-map show
ansible/bin/platform-map validate
ansible-inventory -i ansible/bin/platform-map --list
```

Local operator facts that cannot be inferred automatically, such as which box a
NanoKVM is physically connected to, can be kept in the ignored file
`~/private/klokast/platform-map-overrides.yml`:

```yaml
oob_devices:
  oob:
    connected_box: boxa
boxes:
  boxa:
    site: site-a
  boxb:
    site: site-b
```

The summary file and host artifacts may contain internal hostnames, Tailscale
addresses, provider metadata, and capacity data. They are runtime state and must
not be committed.

## 72. Platform check playbooks

Purpose:
- Run read-only steady-state health checks for infrastructure targets.
- Feed `ansible/bin/platform-check --box <box> [--target <target>]`.

Targets:
- `all`: run map validation, dom0, router, Podman VM checks, registry-backed
  resource verification when a private registry is available, and ops checks
  when the box has an expected or present `<box>-ops` VM.
- `dom0`: `72-platform-check-dom0.yml`, using `dom0-health-verification`.
  The dom0 check includes the NanoKVM recovery invariant: `neo` must have a
  usable local console password hash, `root` must be locked, and `wheel` must
  retain passwordless `doas`.
  For a guest with a boot assignment from the update system, the check reads
  the disks and boot files from `vm-update-transaction assignment-status` and
  the memory and vCPU count from the Xen definition of the guest. For a guest
  without an assignment, it reads the size and the volume from the inventory
  declaration and the boot files from the Xen definition.
  The check accepts one `https://HOST/alpine` mirror on the managed release
  branch; the saved mirror choice does not decide the result.
- `router`: `72-platform-check-router.yml`, using `router-verification`.
- `podman`: `72-platform-check-podman.yml`, using
  `podman-vm-health-verification` for `bak`, `dmz`, and `iot`.
- `ops`: `72-platform-check-ops.yml`, using `ops-controller-verification`.
- `map`: run `platform-map refresh/show/validate` under the
  `the private platform-check run directory` artifact directory.
- `resources`: run `platform-resources verify` against the private registry.

The dom0 target verifies:
- dom0 hostname, Alpine OS identity, diskless persistence, EFI/apkovl state,
  GRUB loader handoff, and Tailscale `tag:dom0` readiness.
- Xen runtime, dom0 data mount, required core guest LVs, boot artifacts,
  autostart configs, and live guest memory/vCPU declarations.
- The PVH-only invariant: no QEMU packages, executables, processes, HVM config,
  or Xen `device_model` config are allowed on dom0.
- Bridge runtime: expected bridges exist, the default route uses `br-wan`, and
  the WAN bridge has an attached physical port.

The router target verifies hostname, service state, route tables, dnsmasq,
nftables config/live rules, app-resource includes, and Tailscale readiness.

The Podman target verifies hostname, Alpine identity, Tailscale `tag:vm`,
rootless Podman/cgroup/network backend, VM firewall baseline, routes, memory,
filesystems, and current Podman container/pod/volume inventory. It does not
start probe containers.

The ops target verifies hostname, Alpine identity, Tailscale `tag:ops`, local
automation users, controller tools, checked-out repo presence, wrapper
executability, and root-secret file ownership/modes without reading secret
contents.

Steady-state Platform VMs, including `<box>-ops`, use Tailscale SSH for
operator and Ansible access. Raw OpenSSH on TCP port 22 is intentionally stopped
after Tailscale SSH is active. When `platform-check --target ops` runs on the
active `<box>-ops` controller itself, the wrapper checks that host with a local
Ansible connection instead of probing port 22.

Typical usage on the Ansible controller:

```sh
ansible/bin/platform-check --box boxa
ansible/bin/platform-check --box boxa --target all
ansible/bin/platform-check --box boxa --target dom0
ansible/bin/platform-check --box boxa --target router
ansible/bin/platform-check --box boxa --target podman
ansible/bin/platform-check --box boxa --target map --remote-scope dom0
ansible/bin/platform-check --box boxa --target resources \
  --resources-registry ~/private/klokast/platform-resources.yml
ansible/bin/platform-check --box boxa --target dom0 -- -vvv
```

Typical usage from `<box>-air` as `agent`:

```sh
ansible/bin/platform-check-remote --box boxa
ansible/bin/platform-check-remote --box boxa --target all
ansible/bin/platform-check-remote --box boxa --target dom0
ansible/bin/platform-check-remote --no-pull --box boxa --target dom0 -- --syntax-check
```

`--resources-registry auto` is the default. On a controller it uses
`~/private/klokast/platform-resources.yml` when present; use
`--resources-registry none` to disable registry-backed expectations.

`platform-map` storage inspection is read-only. `lsblk` and `findmnt` improve
diagnostics when present, but dom0 checks also use `/proc/mounts`, `blkid`, and
LVM output. Missing `lsblk` or `findmnt` is not by itself a failed health check
when the managed layout confidence remains `exact`.

Future `platform-check` targets should keep the same split:
- `platform-map` discovers and summarizes state.
- `platform-check` runs live read-only assertions and exits nonzero on broken
  infrastructure invariants.


## 76. `76-platform-logs.yml`

Runs the checked-in [log retention policy](../ansible.md#log-retention) on dom0
and the declared running VMs except the controllers. `ansible/bin/platform-logs`
starts it on the owner of each box with `logs_action` set to `scan`, `files`,
`clean`, `apply` or `fetch`, and reads the result of each machine from its own
owner-only `logs_output` directory. `fetch` copies only one file that the scan
lists. Do not run the playbook directly.

## Boot history

`74-dom0-boot-history.yml` installs the `dom0-boot-history` role on existing
dom0 hosts, one at a time. It stops before any change when a dom0 has a pending
update or other unsaved changes. `76-boot-history.yml` adds the boots that the
controller observed; `ansible/bin/boot-history check` starts it. See
[boot history](../../doc/platform-updates.md#boot-history).

## k002 CPU frequency

`74-k002-xen-cpufreq.yml` makes k002-dom0 load `xen-acpi-processor` at each
boot, so that Xen raises the CPU above the 800 MHz that the k002 firmware
selects. It accepts no other box: a driver that reports no turbo states can
reduce the speed of a box whose firmware already uses turbo. Run it again after
a reinstallation of k002. `doas xenpm get-cpufreq-para 0` on dom0 shows the
result.

## Dom0 clock

`74-platform-update-dom0-time.yml` is the only declaration of the k001-dom0
clock state: the boot service `klokast-dom0-xen-clocksource`, which selects
the Xen clocksource because the TSC clock of k001 drifted, and `ntpd` with
`time.cloudflare.com`. The `lbu` overlay keeps this state through dom0
updates. Set `update_time_box`; `update_time_clocksource: xen` is accepted
only for k001. The guardian of the box runs it.
`74-platform-update-dom0-clock-diagnostic.yml` and
`74-platform-update-dom0-ntp-query.yml` read the clock state and public NTP
replies, and change nothing. Moving this state into the dom0 declaration is
open work.

## Shared VM boot recovery

`74-platform-update-recovery.yml` installs the `vm-update-recovery` role: the
boot recovery service `klokast-vm-update-recovery`, which must succeed before
`xendomains` starts the guests. Dom0 updates require this service and refresh
its files, but no `provision-box` phase installs it. Run it once on a new
dom0, from the guardian of the box, before shared guest creation.

## Unused router preparation cleanup

`74-router-preparation-cleanup-plan.yml` reads the exact unused resources of a
router preparation that was never accepted. `74-router-preparation-cleanup-retire.yml`
retires them under a short grant for that plan. Set `router_cleanup_box`,
`router_cleanup_operation` and `router_cleanup_token`. They operate on the
legacy native router transactions; remove them with that path.

## Dom0 data growth

`72-dom0-data-grow.yml` grows the existing dom0 data volume and its ext4
filesystem to `dom0_data_lv_size`, without shrinking or formatting it. It uses
the `dom0-storage` role without the other Xen host tasks of
`23-dom0-xen-host.yml`. The guardian of the box runs it.

## VM inspection setup

`74-platform-update-discovery.yml` creates private inspection directories.
See [VM images and replacement](../../doc/platform-updates.md) for commands and
recovery dependencies.

## Legacy agent VM deletion

`75-legacy-agent-vm-retirement.yml` removes one stopped legacy OpenClaw
`agt-<slug>` VM on a development deployment. Run it from the owner of the box
with the execution inventory. Set `legacy_agent_box`, `legacy_agent_slug`,
`legacy_agent_config_sha256`, and `legacy_agent_lv_uuid` from current inspection.
The default is inspection only. Set the Boolean `legacy_agent_apply: true`
to delete the inspected disk, guest boot files, configuration, and image
manifest. This is data deletion; it does not create a backup.

The playbook refuses active application intent, running guests, autostart
entries, changed disk identities, snapshots, open disks, and references from
other Xen configurations. Review retained copies separately. After deletion,
remove the obsolete Instance application entry and verify that its exact
Tailnet identity is absent. Keep the deletion evidence in the controller journal.
