# Platform Map

## 70. `70-platform-map.yml`

Purpose:
- Collect read-only facts for the current Platform state.
- Feed `ansible/bin/platform-map refresh`, which writes the ignored summary
  file `/var/lib/klokast/platform-map/current.json`.

The playbook targets the `dom0` hosts for storage, LVM, Xen domain, and RAM
capacity facts.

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
- `all`: run map validation, dom0 and router checks, registry-backed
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
- `air`: `ansible/bin/airunner verify` for each declared runner of the box.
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

## WAN uplink change

`74-dom0-wan-uplink.yml` installs the `dom0-wan-uplink` role on existing dom0
hosts, one at a time, from the owner of the box. It stops before any change
when a dom0 has a pending update or other unsaved changes. See
[WAN uplink change](../../doc/architecture.md#wan-uplink-change).

## Zone port rules

`74-dom0-zone-ports.yml` installs the `dom0-zone-ports` role on existing dom0
hosts, one at a time, from the owner of the box, and applies the rules to the
running guests without a restart. It stops before any change when a dom0 has a
pending update or other unsaved changes, or when the Xen configuration of a
connector VM has no address: rebuild that VM first. See
[flow control inside a zone](../../doc/architecture.md#flow-control-inside-a-zone).

## k002 CPU frequency

`74-k002-xen-cpufreq.yml` makes k002-dom0 load `xen-acpi-processor` at each
boot, so that Xen raises the CPU above the 800 MHz that the k002 firmware
selects. It accepts no other box: a driver that reports no turbo states can
reduce the speed of a box whose firmware already uses turbo. Run it again after
a reinstallation of k002. `doas xenpm get-cpufreq-para 0` on dom0 shows the
result.

## Dom0 clock

The dom0 policy declares the dom0 clock. The Linux argument `clocksource=xen`
in `dom0_linux_args` replaces the TSC clocksource, which drifted on k001 in
September 2026. A change of this argument is an image change, so each dom0
gets it at its next dom0 update. The `dom0-time` role declares BusyBox `ntpd`
with `dom0_ntpd_opts`, the `time.cloudflare.com` source of the controllers,
and the `-S` hook of the [boot history](../../doc/platform-updates.md#boot-history).
Provisioning installs the role in `23-dom0-xen-host.yml`. `74-dom0-time.yml`
applies it to existing dom0 hosts, one at a time, from the owner of the box.
It stops before any change when a dom0 has a pending update or other unsaved
changes. After a boot with `clocksource=xen`, it also removes the manual
`klokast-dom0-xen-clocksource` boot service of the September incident. The
dom0 health check fails when `ntpd` or its source differs from the
declaration, or when a dom0 that booted with the declared arguments uses
another clocksource. It warns while the manual service remains.

## Dom0 data growth

`72-dom0-data-grow.yml` grows the existing dom0 data volume and its ext4
filesystem to `dom0_data_lv_size`, without shrinking or formatting it. It uses
the `dom0-storage` role without the other Xen host tasks of
`23-dom0-xen-host.yml`. The guardian of the box runs it.

## VM inspection setup

`74-platform-update-discovery.yml` creates private inspection directories.
See [VM images and replacement](../../doc/platform-updates.md) for commands and
recovery dependencies.

## Legacy VM deletion

`75-legacy-vm-retirement.yml` removes one stopped legacy VM that no
declaration uses, and its exclusive storage, on a development deployment:

- an app VM of application `APP`: its disk `lv_<APP>_<VM>`, configuration,
  autostart link, boot files, convergence marker and Debian image manifest;
- the retired Podman template (application `podman`, VM `template`): its disk
  `lv_podman_template` and the Alpine installer inputs in
  `/mnt/dom0_data/xen_images` that built it. It has no configuration.

Run it from the owner of the box with the execution inventory. Set
`legacy_vm_box`, `legacy_vm_app` and `legacy_vm_name`. The default reports the
plan, with the disk UUID and the configuration SHA-512. To delete, run it
again with `legacy_vm_lv_uuid` and `legacy_vm_config_sha512` from that plan
(an empty value when there is no configuration) and the Boolean
`legacy_vm_apply: true`. It persists dom0 after the deletion. This is data
deletion; it does not create a backup.

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg ansible-playbook -i ansible/execution-inventory/hosts \
  ansible/playbooks/75-legacy-vm-retirement.yml \
  -e legacy_vm_box=BOX -e legacy_vm_app=APP -e legacy_vm_name=VM
```

The playbook refuses an active application, a running guest, a changed disk
identity or configuration, snapshots, an open disk, a mounted or loop-attached
file, and references from other Xen configurations. Review retained copies
separately. After deletion, remove the obsolete Instance application entry and
verify that its exact Tailnet identity is absent. Record the deletion in the
operations journal.
