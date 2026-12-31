# VM images and replacement

This document describes Platform image preparation and VM replacement.
[Dom0 updates](dom0-updates.md) describes the diskless host bundle and its
activation.

Run image preparation as `smith` on the target box's own `<box>-ops`. Run the
deployment commands on the owner of the box, or on its guardian for `ops`; see
[controller authority](architecture.md#authority). Template tests are explicit
operations. They do not replace running VMs. Image builds write evidence under
`/var/lib/klokast/updates/discovery`.
Downloaded inputs and template artifacts use
`/var/lib/klokast/updates/discovery/cache`, on the retained data volume of the
controller: its root is a RAM overlay, too small for image inputs. A preparation
needs 6 GiB free there.

Each image preparation keeps one copy of each Alpine package in
`/var/lib/klokast/updates/discovery/cache/packages/<name>/`. A copy stays until a
preparation resolves another version of that package. A later preparation
downloads the signed indexes again, lets `apk` check each copy against them,
and downloads only the packages that are absent or changed. Thus a copy that
an earlier root wrote is data, not trusted input. The image cleanup removes the
inputs of each retired image.

The builds of a box, connector VMs and dom0 included, also keep one copy of the
upstream Tailscale archive in `cache/tailscale/`, until a build resolves a newer
version. Each build still reads the latest version, the signing keys and the
signature of the archive from `pkgs.tailscale.com`, and
[verifies](#golden-image-builds-and-isolated-tests) the copy as a new download.
A copy that does not pass is deleted, and the build downloads the archive.

AIR input resolution and release freshness checks require the owning
controller's [public GitHub metadata token](../klokast-dev/runbooks/27-github-metadata.md).

## Alpine mirror selection

Each box stores its primary and fallback mirror selection on the controller's
retained data LV. The controller mounts it at `/srv/retained`
and binds `download-sources` to `/var/lib/klokast/download-sources`. The private
`alpine.json` record contains the box, country hint, selection time, URLs, and
measured transfer results. No daily benchmark runs. See the
[download source policy](architecture.md#public-download-sources).

The [creation](#vm-creation) of a controller makes this volume and measures
the mirrors once. A replacement keeps the volume and the selection.

On the target box's own controller, as `smith`:

```sh
ansible/bin/platform-update mirrors --box BOX
ansible/bin/platform-update mirrors --box BOX --refresh --country CN
```

The first command only reads the record. The second runs bounded HTTPS download
samples from the official mirror list and replaces the selection after at
least two mirrors with current indexes pass. Omit the
country if unknown. A failed refresh keeps the previous record. Before common
lifecycle migration, you can also repeat the setup playbook with
`-e alpine_mirror_refresh=true` to refresh the choice and apply it to controller
repositories; it uses the Instance country. After migration, use the mirror
command and the [common lifecycle](#controller-and-runner-lifecycle).

Image input resolution reads the newest stable branch and all packages from
the primary mirror of the box. A failed or stalled download measures the
mirrors again, as the refresh command above does. If the measurement selects a
new primary, the build resolves the inputs again from it, and its log names the
failed mirror with the native error of the download. If the measurement fails
or keeps the same primary, the build fails with both causes. Apply a new
primary to the other hosts of the box with `ansible/playbooks/66-alpine-mirrors.yml`. Image
input resolution publishes inputs only after APK verification succeeds. A
resumed image build uses its frozen bytes. Other host and container recipes use
the primary at provisioning; they do not run probes or
silently change package branches. OCI base-image pulls keep their own policy.

Controller replacement reattaches the same data LV. It does not copy its files.
Controller verification checks the filesystem identity and bind mount. If a
mount is missing, mirror reads fail rather than write a new record on the root
disk. Restore the recorded attachment with the setup playbook. A lost or changed
data LV requires operator recovery; automatic setup will not adopt a substitute.
Root-generation retirement never retires this data LV.

To apply the saved choice to existing, reachable hosts without installing or
upgrading packages, run `66-alpine-mirrors.yml` from the owner of each box with
explicit host limits. It preserves each repository branch and persists only
the repository file on diskless dom0. Exclude stopped guests; their next
provisioning uses the saved choice. It refuses to persist unrelated dom0 edits.

## Inspection

Use `platform-map` and `platform-check --box BOX --target router` for router
observations and health checks. Standalone router release comparisons are
retired.

## Golden-image builds and isolated tests

`ansible/bin/platform-update prepare --box BOX --profile PROFILE` builds the
Alpine golden image of one profile. It requires execution on `BOX-ops`, which must be a declared
controller. It does not contact another controller or require an Instance
checkout. An absent local controller has no fallback;
initial controller provisioning is separate work.

The local controller downloads public inputs and assembles the boot environment
as non-root `smith`. This account retains administrative authority; the UID is
not a security boundary. The boot environment of a golden-image build contains
only the builder tools (`BUILDER` in `ansible/lib/vm_template_inputs.py`) and
their dependencies. The image packages are in the input capsule, thus the
package set of a profile does not change the size of the boot environment.
Package installation scripts and filesystem
construction run only inside networkless Xen guests. Dom0 handles opaque
artifacts and guest lifecycle, not package extraction. Bulk inputs move only
between the local controller and its own dom0.

The preflight checks controller identity, the local Tailnet name, required
local tools, disk space, Xen capacity, and pending operations before downloads.
It uses a temporary inventory containing only the matching dom0. It does not
read private Instance inventory or provider credentials. The controller build
lock and dom0 build lock reject competing image mutations.

Provisioning commands request preparation on the target box's existing
controller. They receive only a bounded public qualification receipt. Use
`platform-update image-receipt --box BOX --operation-id ID` to export one
qualified build, and `platform-update image-receipt --box BOX --import` to read
that receipt from standard input. The matching local controller and the owner
or guardian of the box can exchange these receipts. Imports validate the box, build ID,
checksums, qualification, and completed guest cleanup. A conflicting or partial
local record stops the import. Original receipts remain in place. No image,
package archive, Instance checkout, credential, or private journal is copied.
This same interface moves historical public receipts to their owning box;
importing evidence does not authorize deployment.
Read-only receipt export validates the complete record set without taking the
build lock. Imports retain that lock. Deployment checks the actual image files
under the dom0 operation lock, even when a receipt was exported earlier.


Each invocation reads official Alpine release metadata and fresh,
signature-verified package
indexes. It selects the newest published stable branch, with no release delay.
Support-calendar dates do not change that selection. The selected branch must
provide the required architecture, both repositories and verified packages.
Unavailable or invalid inputs stop the build; they do not select an older branch. The command has no `--branch` option.
It fails if current upstream inputs cannot be verified.

The profiles are `air-alpine-v1` for the runner, `ops-alpine-v1` for the
controller, `vpn-egress-alpine-v1` for the VPN gateway and `router-alpine-v3`
for the router. `dom0-alpine-v1` prepares the [dom0 bundle](dom0-updates.md).
The option is mandatory. Each profile selects current stable Alpine and current
packages at build time. The runner profile also requires `--harness`, one name
of the [harness catalog](airunner.md#harness-catalog), and resolves its current
stable release: the Codex musl package from the official release metadata, with
its SHA-256 checksum, or Claude Code from Anthropic's signed APK index, with the
pinned key. It tests the native tools and the harness as an unprivileged user,
without authentication or deployment credentials; for Codex, it also tests the
sandbox.

Each profile also resolves the latest upstream stable Tailscale release from
`pkgs.tailscale.com`. The controller verifies the upstream signature of the
archive with
[`tailscale_distsign.py`](../ansible/lib/tailscale_distsign.py) and freezes
the archive, the binary hashes,
and the checked-in OpenRC service file. No profile requests the Alpine
`tailscale` package: an Alpine stable branch keeps an older Tailscale release.
The build guest installs the two binaries, the `tailscale` account, and the
service file. On the router, the binaries are in `/usr/local`. On all other
images, they are at the Alpine package paths `/usr/sbin/tailscaled` and
`/usr/bin/tailscale`, and the service accepts the same `/etc/conf.d/tailscale`
settings. These profiles request `openresolv` explicitly, because the Alpine
package no longer supplies it. An image-built VM gets a new Tailscale release
only through image replacement. Guests without a managed image must use the
supported image replacement workflow before client convergence. Client
convergence does not install Alpine Tailscale as a fallback.

The [dom0 bundle](dom0-updates.md#tailscale-in-the-bundle) carries its own
upstream Tailscale release.

Each box selects versions independently. No cross-box version alignment or
release delay is required. Profiles retain their own package sets and explicit
build commands; image preparation does not synchronize running VMs.

The command compares the selected Alpine branch and complete installed package
name/version set, including dependencies, with the latest qualified image for
the same box, profile, and architecture. If versions match, it verifies the
saved candidate metadata and the root, kernel, and initramfs bytes on dom0,
then reuses that image. Unrelated Klokast commits, package checksums, and whole package-index changes
do not trigger a rebuild. The signed package
downloads are still verified on every request. A version change or a missing
or damaged image starts a new build in a disposable, networkless Xen guest.
For runner images, a version or artifact checksum change of the harness of the
image also requires a new build, and only images with the same harness are
compared. Reuse requires the matching native test evidence.
For all images, a Tailscale version, signed archive, or OpenRC service change
also requires a new build. For router images, a retained-state recipe change
requires new native qualification. An image frozen with the Alpine Tailscale
package is not reused.
All profiles bind their image construction and finalization code. A change to that code requires new qualification.
Unsafe paths, unavailable storage, and uncertain verification fail the request.

The package profile contains package names. The built image's `/etc/apk/world`
also contains names without exact version constraints. Its input manifest
records the exact installed versions and checksums. The build verifies that
the root image, kernel, and modules match, then tests normal OpenRC boot. The
ops and runner images also test the retained-state migration of the production
storage code (`vm_control_storage_test.py`), and the gateway image tests its
service finalization. It tests rootless Podman and installs the container
configuration only when the frozen package set contains `podman`; the runner
profile does not.

The readers refuse the evidence of removed tests: the qualification-only
primitives `retained_data.py` and `vm_personalize.py` with their personalized
boot (removed 2026-12-15), and the full-disk backup restore of the release
kind `klokast.vm-release.v2`. No saved image had them on 2026-12-16.

After a new build passes controller validation, the command keeps that exact
successful local image and removes checked, unused older images of the same
profile and architecture from that box. This includes legacy copies built on
another box, but only when their original build and qualification records match
and their bytes pass verification. A foreign image cannot be selected as the
current replacement or reused for a new local build request.
Cached public inputs of a retired legacy copy are removed only when their
request matches its retained original build record.
Cleanup preserves referenced images, other profiles, incomplete or
unknown dom0 artifacts, and the compact build and cleanup records of complete
builds. Cleanup runs under
the existing local controller and dom0 locks. Completed VM
transaction records remain in place, and their image references are retained.
Pending transactions, invalid records, and active test guests prevent cleanup.
Retired test-only infrastructure records do not retain an image after their
disks and boot configuration are gone. Controller migration removes the obsolete
automatic-update policy pointer after preserving its recovery copy; that pointer
does not define development authority. Cleanup uses the deployment lifecycle
property defined in [controller operations](platform-syscalls.md).
The command reports deferred cleanup and returns a nonzero status when references
cannot be established; the successful new image remains.
A failed build never retires the previous image. An interrupted cleanup can
leave a partly removed obsolete image. Repeat explicit cleanup with the recorded
`--keep-image` to resume the exact saved plan. Changed references or checksums
stop deletion and preserve the remaining files.

The JSON result reports `candidate-built` or `candidate-reused`, the build ID,
Alpine branch, profile, architecture, package manifest, dom0 artifact directory,
test results, and cleanup status.
Local controller evidence is in `discovery/builds/BUILD_ID/`, including
`selection.json`, `inputs.json`, `build-result.json`, and cleanup records.
After dom0 cleanup applies its plan, the controller removes each build
directory with incomplete evidence, for example from a failed or interrupted
build. It keeps the directory of each image that dom0 still holds or that a VM
references, the newest 10 build directories for diagnosis, reuse records, and
the builds of other boxes and profiles. The cleanup field `removed_builds` names
the removed directories. Image reuse reports the remaining incomplete
directories as one count.
For reuse, the build ID, artifact directory, input checksum, and package
manifest identify the original image. `result_directory` contains the current
request's upstream inputs and `cleanup-verify.json`; `image_result_directory`
identifies the original build evidence. Original test results remain historical.
Reuse does not run image retirement. `previous_cleanup` reports the original
build's cleanup status; the current `cleanup.status` is `not-run`.
The command removes the completed request's input cache after reuse.
Completed new-build input caches are removed after successful retirement.
The controller input caches of diagnostic and failed builds remain for inspection.
On dom0, the builder deletes its staged inputs (the capsule and the bootstrap
files) when it has released its build resources, also after a failure. The
compact evidence and the logs stay in `klokast-vm-templates/staging/BUILD_ID`.
A build that could not release its resources keeps its inputs. Each dom0 image
cleanup also deletes the staged inputs of the earlier builds of the box that
left no image and released their resources, for example after an interrupted
input transfer. The cleanup field `failed_builds` names them;
`unknown_unchanged` names each build that keeps its inputs, with the reason.

`--inputs-only` stops before the Xen build. This diagnostic mode does not
select or retire the normal golden image. No build command replaces a running
VM. The [nightly controller coordinator](platform-deploy.md#routine-controller-replacement)
requests preparation and replacement of the router and the ops VM of each
guarded box in its guardian run. `ops-controller-nightly --services` extends the
owner run to the VPN gateway and the runner. Install this cron option only
after live qualification. The coordinator waits for each replacement and reboot
check to finish. It checks image
cleanup before preparing a profile with an installed image, preserving unused
qualified images for selection. It also cleans each selected profile after its
guests pass, including when the image was reused. Private logs and
results remain in `/var/lib/klokast/ops-nightly`.

Preparation uses a matching-box inventory and the development controller
tools. It does not use the Instance-backed `platform-source` or
`platform-inventory` interfaces. Other inspection commands still require those interfaces.
Controller migration follows
[controller operations](platform-syscalls.md).

New controller and runner VMs use their role-specific qualified images. The
guardian creates a controller with [`platform-update create`](#vm-creation).
The [creation](#vm-creation) of a runner builds the current runner profile first.
Finalization runs inside a networkless Xen guest and grows the cloned root to
its declared size. It sets public account and network configuration;
enrollment follows through the [common enrollment transport](architecture.md#guest-image-and-enrollment). Repeated provisioning
preserves an assigned disk. An unknown existing disk is a reconciliation error.
Neither command replaces a running legacy controller.

All infrastructure profiles and the appliances use the same isolated image
builder; templates contain no deployment identity, secrets, or application
data. The Podman template clone (`lv_podman_template`, playbook 40) is
retired, and the resource compiler refuses an Alpine app VM without the image
of a connector. The owner of a box removes the template and an old VM with
[legacy VM deletion](../ansible/overview-playbooks/playbooks-7x-platform-map.md#legacy-vm-deletion).

The first router installer and the standalone router state-copy,
compatibility, candidate-preparation, and cold test workflows are retired. The
common recovery removes their data; see
[provisioning and boot recovery](#provisioning-and-boot-recovery).

### Router lifecycle integration

The [router state and recovery contract](architecture.md#router-state-and-recovery)
owns the retention and recovery rules. Native common transaction, finalization,
and root-retirement primitives implement that contract. The common image
profile `router-alpine-v3` selects this layout.

`platform-update prepare --box BOX --profile router-alpine-v3` uses the common
builder and the upstream Tailscale resolver. Its disposable Xen tests migrate
native synthetic state, boot two successive roots with the same data disk,
reboot each root, and verify startup refusal with missing or substituted data.
Release evidence requires every native test. `platform-update update --box BOX
--role router` uses the same frozen-input workflow as the VPN gateway. The
[guardian of the box](architecture.md#authority) runs it.
A replacement requires the accepted common assignment of the router and
reattaches its recorded data disk; it never seeds the data from an old root.
The migration from a legacy router is retired. `--resume`, `--rebuild`, and
`--retire-older` use the common transaction and retirement paths.

There is no in-place state migration command. The qualified image must
contain the common service finalizer, `vm_router_state.py`, and the existing
`router_personalize.py` configuration renderer. It must have no host identity
and must retain the source numeric service accounts or refuse finalization.
The finalizer accepts frozen router configuration and the storage contract;
it does not restore old account tables or configuration trees.

The [controller network](architecture.md#controller-network) rule sets the
router NICs. The finalizer writes its result only after the mount configuration
passes. Dom0 binds that result to the common request before it permits
candidate start. An interrupted finalizer must release its disk attachments
before recovery can start either router root. Never bypass the
exclusive-attachment check to restore service. `vm-update-transaction
router-owner` reads the current recovery state.

The activation gate requires a disposable native Xen test on the target box,
run from its controller. Test a root replacement, then reboot through the
actual OpenRC mount and recovery chain. Interrupt shutdown and the candidate
start response. Verify stable Tailscale and SSH identity, latest DHCP state, no
duplicate data attachment, refusal with missing or wrong data, and retention of
only the current common root. Mocked tests do not qualify Alpine services, Xen
attachment behaviour, or router traffic. Live acceptance also requires
forwarding, isolation, DHCP/DNS, WAN, management, and reboot checks. A router
image cannot be selected without its native qualification. The coordinator
checks the router after other selected services and uses the same upstream
image comparison and persistent volume.

The guest payload `ansible/roles/vm-template-builder/files/vm_router_state_fixture.py`
provides the disposable ext4 and bind-mount part of this qualification. Run it
only inside a networkless test guest with a new zeroed 1 GiB disk at `xvde`.
It uses synthetic identity bytes and two temporary root trees. It is not a
controller command or a test of live Tailscale identity and traffic.

## Provisioning and boot recovery

The repository has no first router installer. The common router update
replaces only a router that has an accepted common assignment. The first router
of a new box is a separate task. The guardian creates the first controller with
[`platform-update create`](#vm-creation) after the router is accepted.

Dom0 record readers and boot recovery preserve accepted assignments and pending
operations. Keep required records, previous disks, backups, and recovery hooks.
Remove a recovery hook only after its dependent boot assignments have been
reconciled through a separate operation.

Boot recovery runs before the Xen autostart (`xendomains`) and writes the boot
definition of each assigned VM again. It commits the `lbu` overlay only when the
overlay does not hold that definition, for example after an interrupted
publication. An `lbu` commit saves all changes since the last commit, also the
files that the boot wrote. Thus a normal boot commits nothing, and `lbu status`
in the dom0 update verification and the dom0 health check shows each change
that the boot made.

The common VM recovery (`klokast-vm-update-recovery`) is the only boot owner of
the router. The legacy router recovery chain is retired. Each installation of
the common recovery (playbook 28 by the guardian, or a service update that
changes the recovery files) removes the legacy boot hook
`klokast-router-update-recovery`, its dispatcher and engines, and their `lbu`
entries. It refuses while a legacy router operation is recorded or while a
legacy router has no common assignment. After the persisted boot archive shows
the common chain without the legacy chain, it removes the legacy stores
`klokast-router-templates`, `-copy-tests`, `-compatibility`,
`-candidate-tests`, `-native-tests` and `-updates` under `/mnt/dom0_data`. It
refuses while a dom0 update is pending, and while a boot file, a Xen guest, a
loop device or a mount uses a store.

`74-platform-update-discovery.yml` prepares the private build directories.
The `ops-controller` role runs the same setup tasks. Controller installation
checks pending operations and preserves accepted records and boot hooks; see
[controller operations](platform-syscalls.md).

## Explicit image cleanup

Run on the target box's own controller as smith:

```sh
ansible/bin/platform-update cleanup --box BOX --profile ops-alpine-v1 --keep-image BUILD_ID --dry-run-plan
ansible/bin/platform-update cleanup --box BOX --profile ops-alpine-v1 --keep-image BUILD_ID
```

This command validates the selected qualified image and removes eligible older
images and associated input caches. It does not download inputs or build an
image. It accepts each supported image profile. It retains images needed by allocated controller disks and
incomplete operations. Repeat cleanup to resume a recorded partial deletion.
An archived erased legacy VPN gateway keeps its source-image reference and audit
record. Its completed retirement does not block cleanup of other images.
Unknown resources remain reported and untouched. Controller disk retention is
owned by [the controller model](architecture.md#controller); retire disks before
cleaning their images.

An update job, manual or nightly, needs no separate cleanup: the image build
and the retirement after the replacement remove the unused images.

## Image packages and enrollment transport

The [image and enrollment contract](architecture.md#guest-image-and-enrollment)
owns the package and enrollment rules. The builder removes APK payloads after
installation and initramfs generation. Package metadata remains inventory
evidence; it does not mean APK can run in the guest. Python, doas and Tailscale
SSH remain. The controller uses its APK only in a separate resolver root.
The `ops-controller` role refuses a package change on an image root; the
[replacement checks](#common-vm-replacement) compare the installed packages
with the qualified image. Native APK audits are unavailable without APK and
must not report success. Package inventory and normal replacement checks read
the retained database.

A profile in `ansible/update-profiles/` lists only the packages that the image
uses directly. Do not list a package that another listed package already pulls
in, and remove a package when no code on the image uses it. APK adds the
dependencies. Preparation checks the builder tools and the role packages in
the resolved package closure, not in the list.

Application installers that use host APK need migration before use on these
images. That migration is separate work. Runtime configuration still uses the
existing writable OS root.

The enrollment key is absent from public configuration, images, persistent
assignments and logs. A one-shot guest task runs only with an explicit
enrollment boot parameter. Its input disk and a separate result disk bind the
attempt to the assigned Xen UUID and public configuration checksum. The
permanent boot recipe contains neither temporary disk. Dom0 remains an existing
Integrity-TCB boundary; it receives only the key for the assigned guest. No
enrollment daemon, credential service or network listener is added.

Resume interrupted creation through the creation command of the same box and
role. Resume a recorded attempt without another key; after loss of volatile
state, probe the same root without a key before requesting one. Normal boots and
replacements preserve identity and do not enroll again. Legacy unfinished
operations keep their original frozen source.

## Connector VM image lifecycle

The VMs of [connectors](connectors.md#image-recipe) have this lifecycle. They
share one dom0 driver and build workflow. The driver takes the name, disk and
size of each VM from the compiled plan and refuses the name of a Platform
guest.

The owning controller builds the image with verified versioned APK inputs and
the existing networkless Xen build transport. Package installation and
filesystem interpretation happen inside a disposable builder VM. Qualified
images are cloned onto dom0 LVM; dom0 never mounts the guest filesystem. The
new VM boots a read-only OS root. A small writable partition on the same
disposable disk holds only its Tailscale state across reboots. A connector can
also declare one retained [data disk](connectors.md#data-disk).

The controller manages the VM through Xen and external checks, without guest
shell access. Rebuilding discards all runtime state of the disposable disk and
enrolls a fresh identity after it revokes the old offline registration.
Superseded and failed image bytes are removed after their Xen and loop
references are gone; only diagnostic logs, manifests and operation metadata
remain. There is no image rollback. A failed replacement stays unavailable
until a corrected new image is built.

The dom0 keeps `installed.json` and the `build-result.json` of the installed
operation under `/mnt/dom0_data/klokast-app-<name>`. This record survives a
controller replacement. `kk status BOX-exit` reads it through
`machine-status show`, as `neo` with its existing `doas` access, because the VM
has no login. The build result lists the build closure, which the seal step
reduces. Newer builds also record `runtime_packages`: the packages of the
sealed image and the upstream Tailscale version. Status shows that list when it
exists; else it shows the build closure and says so.

## Role health checks

The owner run of a box runs the
[VPN relay check](vpn-egress.md#relay-check) of the declared gateway of that
box after its updates, then the role health checks: each declared running
machine of that box whose role has one, and each connector VM, one machine at
a time. A health check reads state only and reports; it never stops or starts
a VM. The run record keeps, for each machine, the failed checks, the warnings
and the errors. A failure there needs attention but does not change the update
result. In the `kk status` Summary, a failed check is an item that needs
attention. A `kk update` job also
[checks its machine](controller.md#checks-after-an-update).

The health check of a dom0 reads the CPU package temperature from Xen with
`xenpm get-core-temp`. It fails at `CPU_TEMPERATURE_LIMIT` or more
(`ansible/lib/health_checks.py`). The [firmware](../ops/ops.md#hardware-of-boxes)
controls the fan; the Platform does not.

## Replacement contract

The [architecture](architecture.md#routine-service-vm-replacement) owns the
principles of the common VM lifecycle. This section describes how each role
applies them.

The gateway uses `vpn-egress-alpine-v1` and the router uses
`router-alpine-v3`. Controllers use `ops-alpine-v1`; runners use
`air-alpine-v1`.

A service replacement uses the existing protected VM transaction and boot
recovery records. It freezes the public revision, Instance revision, image and
configuration for an unfinished operation. Current controller markers and the
Instance controller list are checked independently before disk transitions.

### Configuration identity

Each accepted root records two identities: its qualified image and its
configuration identity. The configuration identity is a SHA-512 of the public
files that configure the root, which are the playbooks that render its files
before boot or configure it after boot, their roles, the files that these
roles copy and, for a controller, each file and Python module that the
finalizer installs, and of the declared inputs of
that root: its Instance inventory values, its group policy and the role values
that the replacement freezes. It also holds the domain kernel arguments
(`kernel_arguments` in `ansible/lib/vm_lifecycle_roles.py`), which the dom0
engine gives the new root, when they differ from the arguments that each root
had before this field; equal arguments keep the identity of such a root. `RECIPES` in `ansible/lib/vm_configuration_identity.py`
is the exact list; a repository test compares it with the playbooks. An update,
also a nightly one, replaces the root when either identity differs, and uses
the same image when only the configuration changed. Otherwise it runs health
checks only, so a commit that changes neither identity does not allocate a disk
or restart a guest. Inputs that another workflow changes in place are not part
of the identity: the controller checkout (`controller-checkout-update`) and the
Platform resource rules on routers and controllers (`platform-resources`).

### Update history

Each dom0 keeps `/mnt/dom0_data/klokast-update-history/MACHINE.jsonl` for
itself and for each VM of its box that a common replacement updates. Each line
is one accepted update: the UTC time, the operation, the kind (`image`,
`configuration`, `image and configuration`, `rebuild` or `first record`), the
previous and the new image and Platform commit, the added, removed and changed
packages, the names of the changed configuration components, and the trigger:
`nightly`, `plan` or `manual` (`TRIGGERS` in `ansible/lib/update_history.py`).
The entry point of the controller process sets `KLOKAST_UPDATE_TRIGGER`:
`ops-controller-nightly` sets `nightly`, or `plan` in an update plan; without
it, a person started the update. The prepare step stores the trigger in the
operation record, so a resume keeps the trigger of the start. Entries written
before 2026-12-16 have no trigger. The packages
include the Tailscale and harness versions outside APK. A value that
is not known, such as the packages of a root without a retained receipt, is
`null`. A dom0 has no configuration identity, so its `configuration` is `null`.
A `seeded` entry was made from an older operation record.

The step that accepts the update writes the entry, once for each operation.
Reboot tests, failed or abandoned updates, rollbacks and unchanged runs write
no entry. The initial creation of a VM writes no entry. The history is evidence
for people: no update decision reads it, and a failed write is a job warning
that does not stop the update. `machine-status` validates it before display.
The files are readable by every account on dom0, so they hold component names
and never Instance values. No rule deletes them
([log retention](../ansible/ansible.md#log-retention)).
[`kk status BOX-ROLE`](../klokast-dev/README.md#runner-and-maintenance-commands) shows it.

### Boot history

Each dom0 keeps `/mnt/dom0_data/klokast-boot-history/MACHINE.jsonl` for itself
and for each declared VM of its box. Each line is one event with the boot ID of
the kernel and the UTC time.

The `klokast-boot-history` one-shot of dom0 writes a `boot` line at each start,
with the kernel and the dom0 update or reboot operation that was pending, and a
`stop` line when a clean stop begins. No service waits for it, and a failed
write does not stop the start or the stop. A boot without a `stop` line, before
a later boot, means a power loss, a crash or a forced reboot. The `stop` line
does not prove that the stop completed.

BusyBox `ntpd` of dom0 runs the same helper with `-S` at each clock step and
stratum change, and about every 11 minutes, as the user `ntp`. The helper
then replaces `alive/MACHINE.alive` with the boot ID and the time: this boot
still runs. `ntp` can write only the `alive` directory, and no new process or
schedule writes the note. The hook writes nothing before the service has
recorded the current boot, so the note of the previous boot stays until then.
At each start, the service adds once an `unclean-stop` line for the previous
boot when it has no `stop` line. Its time is the last time when that boot was
known to run: the alive note of that boot, or else its start. The service does
not follow a link in the `alive` directory. The power cut began after that
time, and ended before the next boot. A boot that only the check recorded
gets no such line, because its end is not known.

The owner run of each controller reads the current boot of each declared
running machine of its boxes before the updates, and adds a line when its boot ID
is new. The VM history thus has only the last boot before each check, without
its end. The reason is that a VM root is disposable and that a hook in the VM
start path could stop a guest from starting. The check also adds a dom0 boot
that the one-shot missed; the end of such a boot is not known. The clock of a
dom0 can be wrong before NTP runs, so the check corrects a recorded start time
that differs by more than 60 seconds, once, with a new line for the same boot
ID. `kk boots` shows an accepted update of a VM as the cause of a boot when the
update was accepted within one hour after the boot and before the check that
saw it.

The files are append-only evidence for people: no Platform decision reads them.
They are readable by every account on dom0 and hold no Instance values. No rule
deletes them. A failed check does not change the update result;
[`kk status`](../klokast-dev/README.md#runner-and-maintenance-commands) shows
it, and `boot-history check` on the controller repeats it for its boxes. The controller
validates each returned line; a machine can state only its own current boot.
[`kk boots`](../klokast-dev/README.md#runner-and-maintenance-commands) shows the
history and `kk powercuts` the power cuts. Provisioning installs the one-shot;
on an existing dom0 use `ansible/playbooks/74-dom0-boot-history.yml`, and
`ansible/playbooks/74-dom0-time.yml` for the `ntpd` hook.

### Retained controller and runner state

Controller and runner state uses a 50 GiB retained data LV. Keep controller
roots at their existing size and runner roots at 50 GiB. Each live controller
and runner has its retained data LV; the copy of state from an old root into
it was removed on 2026-12-20. Only a [creation](#vm-creation) makes a new
retained volume, with empty state. A replacement attaches the same data LV,
grows its filesystem to the device size, and never restores old root data
over it. A volume without its ownership record is refused.

For `ops`, retain the controller state allowlist: read and recovery
keys, private working files, frozen operation inputs, journals, audit records,
update history and download-source selection. Bind writable directories,
including `/home/smith/private/klokast`, so atomic file replacement works.
Reconstruct the generated controller tools from approved sources. The
finalizer clones the frozen public commit and makes the Instance checkout
again at the frozen Instance commit before the first boot
([controller source](controller.md#controller-source)); do not seed source
checkouts from the old root. The provider credentials
live in `/etc/klokast/secret-authority`, which the boot binds from the data
LV, so an update survives a restart and atomic replacement works; no managed
`/etc` tree is restored. Retain Git
keys with the other SSH keys. Do not retain the pinned GitHub host key: the
finalizer writes it in `/etc/ssh/ssh_known_hosts` of the new root, and
`/etc/ssh/ssh_config.d/10-klokast-github.conf` makes SSH read only that file
for GitHub, never a retained `known_hosts` file of `smith`. Each boot keeps in
the bound `/home/neo/.ssh`, `/home/smith/.ssh`, `/home/smith/private/klokast`
and `/etc/klokast/secret-authority`, and in the retained `/var/lib/klokast` and
`/var/log` trees,
only the entries of this allowlist, the provider files, the frozen operation
inputs and the Instance checkout, before Tailscale or cron starts. It removes
every other entry, for example a `~/.ssh/config` that an earlier root wrote or
the data of an entry that the allowlist no longer names,
and appends the removed paths to `/var/lib/klokast/retained-removed.jsonl` on
the root. The controller probe reports them, and the guardian shows them as a
warning of the replacement. To keep a new private file, add it to the
allowlist (`vm_controller_state.PRESERVE`). The data volume is mounted
`nodev,nosuid`, in the finalizer and at boot, and each bind keeps both flags;
the storage check fails without them. The controller root is disposable
(OPS-1): the domain boots it read-only under a tmpfs overlay (Alpine
`overlaytmpfs`, in its [kernel arguments](#configuration-identity)), so each boot starts from the accepted root, and a change
outside the retained binds lasts only until the next restart; a configuration
change is a replacement. After a restart the public checkout is at the
frozen commit until the next `controller-checkout-update`, nightly run or
`kk update`. The guardian
refuses a replacement controller whose root is not the overlay. The data
volume is not `noexec`: an interpreter
ignores that flag, and the frozen operation inputs run their own programs.
Replacement restores no authority marker:
authority comes from Instance only, under the
[controller model](architecture.md#controller).

For `air`, the [retained home](airunner.md#retained-home) lists the retained
state, and the [activity check](airunner.md#runner-activity) protects running
agents.

Both roles require the exact retained mount and binds before Tailscale, SSH or
cron starts. Common boot assignment records become the sole generation owner
at migration. Old provisioning and replacement commands must refuse that owner;
historical unfinished operations keep their frozen implementation. Generation
retirement excludes retained volumes. Controllers and runners keep only the
current accepted root after reboot verification.

### VPN gateway reconstruction

VPN creation and replacement use the same image personalization code. VPN
reconstruction preserves only Tailscale identity, machine ID, SSH host keys
and required numeric account identities from the old root. Account
definitions, networking, DNS, firewall, OpenRC service and VPN configuration
come from Platform code, Instance and protected controller inputs. The
networkless finalizer writes them before the first boot, with the record on
the retained data LV of the gateway. Packages come from the qualified image.
Mihomo is the pinned, checksum-verified executable of the old root. The caches
stay on the data LV. Required private artifacts and the selected domain list
must be validated and frozen before shutdown. A replacement does not download
them; see [recovery without downloads](vpn-egress.md#recovery-without-downloads)
and [gateway replacement](vpn-egress.md#gateway-replacement).

An explicit VPN rebuild replaces the root even when the image is unchanged.
It can repair package and managed configuration drift. Conflicting ownership,
unexpected persistent storage or unavailable maintenance access stops it.
The operation snapshot binds implementation modules, Instance, rendered
configuration and required artifacts. Resume uses these frozen inputs while
checking current authority independently. Historical operations retain their
verified implementation and recovery rules; missing inputs are never inferred.
The transaction assignment owns VPN boot and runtime intent. The original
infrastructure assignment is deleted after its root is retired
([controller root retirement](controller.md#root-retirement)).

### Root retirement and recovery

Each accepted service replacement deletes the older roots of that role. Only
the current accepted root stays, because recovery after acceptance rebuilds
a root and does not select an older one. Retain the boot evidence of the
current root; persistent data is excluded from generation retirement.
Checked deletion plans bind LV UUIDs, ownership, boot files and live
references before removal. Incomplete operations and unknown resources stay.
Interrupted cleanup resumes its recorded plan. Retired image references are
released, but audit evidence stays; accepted replay cannot restore references.
An incomplete replacement blocks fresh work and reports its resume command.
After the new guest starts, recovery preserves that generation and does not
select an older disk automatically. The VPN gateway is the exception: dom0
returns its unaccepted candidate at the deadline; see
[gateway replacement](vpn-egress.md#gateway-replacement). Automatic recovery
of an unreachable VM is outside this workflow. The [controller root retirement](controller.md#root-retirement)
rules add the controller-specific cases.

## Controller and runner lifecycle

Use the [common state and authority contract](architecture.md#routine-service-vm-replacement).
Run these commands on the owner of the box as `smith`, or on its guardian for
`ops`. Keep credential installation separate.

```sh
ansible/bin/platform-update update --box BOX --role ops --dry-run-plan
ansible/bin/platform-update update --box BOX --role air --image BUILD_ID
ansible/bin/platform-update update --box BOX --role air --resume OPERATION_ID
ansible/bin/platform-update update --box BOX --role ops --retire-older --dry-run-plan
```

An `ops` or `air` that has no accepted generation is not updated: create a
controller with [`platform-update create`](#vm-creation). An existing pending
operation blocks a new one. Do not edit its frozen inputs or choose a new
image on resume. The maintenance decision is frozen with a new runner
operation; it cannot be added to resume.

The image tests use a disposable data disk: they create retained state, grow
a filesystem without changing its content, keep state on a replacement and
refuse a volume without an ownership record or with another filesystem.
After reboot verification, controllers and runners keep only the current
accepted root. An old root is not a data backup.

`--rebuild` forces a root replacement even when the image and the
configuration are unchanged. The
[nightly schedule](platform-deploy.md#nightly-schedule) declares the role list.

## Common VM replacement

From the owner of the box as `smith`, or from its guardian for `ops`:

```sh
ansible/bin/platform-update update --box BOX --role vpn-egress --dry-run-plan
ansible/bin/platform-update update --box BOX --role vpn-egress
ansible/bin/platform-update update --box BOX --role vpn-egress --image BUILD_ID
ansible/bin/platform-update update --box BOX --role vpn-egress --resume OPERATION_ID
```

Requests from the MacBook use `kk update BOX-ROLE`; see
[MacBook commands](../klokast-dev/README.md#runner-and-maintenance-commands).
That command starts `ansible/bin/vm-image-update start --box BOX --role ROLE`
on the executing controller. A nightly run does the same job in its own
process; see [the differences](controller.md#jobs-of-a-nightly-run). The job waits for the shared update lock, then runs
this same update. It holds the lock from its check that no other update work is
ongoing to its end. While it waits, its reason names the process or update job
that holds the lock. With the lock held, a new job fast-forwards the controller
checkout to upstream `main`. If the checkout moved while the job waited, the
worker restarts on the new source and checks again; the job keeps its
operation ID and its twelve-hour bound. `vm-image-update cancel --operation
OPERATION_ID` requests the stop of a job before it changes the VM. A waiting job
stops at once. A running job ends its current stage, for example the image
build and its tests, and stops at its last check before it freezes the
replacement inputs. That check and the cancel use one lock in the job
directory. When the check passes, it writes `target-changing.json` there, and
each later cancel refuses. A cancelled job leaves no VM transaction; a
completed image build stays available for a later request. Read the job with
`vm-image-update status --box BOX --role ROLE`; it shows `cancel_requested`
until the job stops.
`vm-image-update list` shows the latest job of each target: its state, its
start and, when it ended, its end. `vm-image-update history` shows each job and
each machine update of the kept nightly and plan run records in the same form,
with `by` set to `manual`, `nightly` or `plan`; the MacBook
[`kk update --list`](../klokast-dev/README.md#runner-and-maintenance-commands) reads it.
Its private record and log are in
`~/private/klokast/air-maintenance/OPERATION_ID/`. `vm-image-update start`
[selects the job](../klokast-dev/README.md#runner-and-maintenance-commands)
itself, and a restarted job resumes its recorded VM transaction. It does not
accept `--operation`. The job cannot grant `--rebuild` or image selection;
use the command above for those.

The common update command supports `router`, the `ops` of a guarded box,
declared `air` and declared `vpn-egress` guests. It requests a qualified image
from the box's own controller, or checks the selected existing image. When the
installed image and [configuration identity](#configuration-identity) both
match, the update performs health checks only. When only the configuration
changed, it replaces the root with the same image. `--dry-run-plan` reports the
installed and the declared configuration identity. `--rebuild` replaces the
root also when both are unchanged, for repair. Add `--image IMAGE_ID` to use an
already qualified local image without a read of the release metadata; the
image must still pass the receipt and current recipe checks. Nightly execution
cannot force the rebuild of an unchanged root. Like `kk update`, it replaces a
root whose configuration identity changed.

Each replacement keeps the retained data disk of the role and allocates only a
new OS root. An accepted replacement then runs the checked retirement, which
keeps only the current accepted root. The controller that owns the box then
deletes the images of that profile that no root uses and keeps the image of
the accepted root, also when the guardian replaced the VM. Unused images fill
the dom0 image storage, which is an availability risk. An image that a root of
another role uses stays. A failed retirement or image deletion does not fail
the update; the result has `retirement.state: deferred` or
`images.state: deferred`, the native error, and the narrower command to repeat
(`--retire-older` or `platform-update cleanup`).

VPN reconstruction follows the [service replacement contract](architecture.md#routine-service-vm-replacement).
It installs approved current configuration and the checksum-verified Mihomo
artifact, and preserves only the declared identity inputs.

`update --box BOX --role vpn-egress --rebuild` prepares current inputs and
replaces the root even when the image and the configuration are unchanged. It cannot accompany
`--resume`. `--retire-older` selects checked generation cleanup and is mutually
exclusive with rebuild, image selection and resume. Add `--dry-run-plan` to
inspect its deletion plan. Repeat cleanup to resume an interrupted deletion.
Cleanup of each role also removes checked abandoned candidate roots after
source recovery and acceptance of the current generation. It keeps their
audit records and never selects a data volume. A data volume that an
abandoned candidate allocated stays; examine and remove it separately. The
exception is a `vpn-egress` candidate: its new data volume holds only a copy of
the controller record and caches, so cleanup removes it with the candidate
root.

A replacement names each volume that it creates
`vmupd_ROLE_OPERATION_root` or `vmupd_ROLE_OPERATION_data`. A retained data
volume keeps the name from the operation that created it. Volumes from before
this rule have no role in their name (`vmupd_OPERATION_root`) and keep that
name; the checked retirement accepts the two forms.

The existing dom0 transaction records hold disk identities, frozen inputs and
reboot status. Controller snapshots are under
`~/private/klokast/vm-replacement-inputs/`; an accepted replacement deletes
those of its box and role ([frozen inputs](controller.md#frozen-inputs-and-recovery-repair)).
Do not remove an unfinished snapshot or an old disk. Keep historical service disks and their referenced images until
a separate checked retirement operation removes them. Capacity exhaustion stops
an update before shutdown.

An interrupted request reports its exact resume command. A preflight failure
before the protected operation exists reports a retry command instead; a lost
status response keeps the resume command because allocation is uncertain.
Resume the recorded
operation before requesting another replacement. If a pre-boot timeout restored
the old guest, inspect the recovery record before starting again. A
[`kk update` job](../klokast-dev/README.md#runner-and-maintenance-commands)
that restarts on such an operation does this itself: when the boot assignment
names its operation with stage `recovered`, the job abandons it as below, then
starts a new attempt with new idle and source checks. When another generation
replaced its operation and checked cleanup retired the root of that operation,
the job also starts a new attempt. A
[nightly or update plan run](controller.md#nightly-coordinator) abandons its
own failed attempt before the new VM starts. After the new
guest starts, recovery keeps the new disk and boot assignment. For roles other
than `air`, a failed health or reboot check stays incomplete, and the updater
does not automatically roll back.

For `air`, a failure after the candidate booted fences the runner, as the
[lifecycle rules](architecture.md#complete-before-boot-accepted-or-fenced)
require. A resume of a booted runner candidate also fences it, because a
resume never repeats a configuration step. In the same dom0 step, dom0 selects
the last accepted root, stopped, and deletes the failed candidate root. The
controller then deletes the images that no root uses and keeps the image of the
last accepted root (`platform-update cleanup` with that image). The error
message reports the fence and the deleted images. The runner then stays
stopped. The next `kk update` of that runner, or
`platform-update update --box BOX --role air`, creates a new root from current
inputs on the same retained data volume. It does not wait for an idle runner,
because no agent can run on a stopped runner. Its source root is the last
accepted root, which the frozen evidence of the first failed operation
describes. A `kk update` job that restarts on a fenced operation starts this
new attempt itself. To fence a booted candidate, or to finish the deletion
after a failed fence step, use:

```sh
ansible/bin/platform-update update --box BOX --role air --resume ID --fence
```

The fence installs the dom0 recovery code that knows the `failed` stage, also
while that operation is unfinished. It refuses an operation that is not the
current one of the role, or one whose candidate has not booted. On a `failed`
operation, it selects the last accepted root again and deletes the roots and
images of every failed candidate. Older code kept a failed candidate selected;
this request moves such a runner back to its last accepted root. A host update
and a controller migration accept a `failed` operation as finished. The
cleanup after the next accepted root deletes the previous accepted root.

For `router`, `vpn-egress` and `ops`, a candidate that fails a check after boot
keeps running, because it can carry the network that a corrected image needs.
When the candidate cuts that network, return to the previous root:

```sh
ansible/bin/platform-update update --box BOX --role ROLE --resume ID --return-previous
```

Run it on the controller that has the authority for the role; for the router
and the ops VM, this is the guardian. Dom0 stops the candidate and starts the
previous root on the same retained data. The transaction ends in `recovered`,
dom0 closes the operation like an abandoned attempt, and the update stays
failed. If the return stops before dom0 closes the operation, run the same
command again. Fix the cause, then start a new update; it creates a new root
from current inputs. See the
[lifecycle rules](architecture.md#complete-before-boot-accepted-or-fenced).

For a failed attempt that has never started the new VM, inspect its private
result and use `platform-update update --box BOX --role ROLE --resume ID
--abandon-unbooted`. This verifies or recovers the old running generation and
releases the unfinished-operation block. It keeps all candidate disks, images
and audit records. It refuses once normal boot of the new generation was
attempted. A fresh update can then use corrected, qualified inputs.
A defect in a frozen pre-boot reader requires the
bounded repair described in the [controller model](architecture.md#controller);
do not edit its snapshot or request.

<a id="vm-creation"></a>

## VM creation

The creation of the first generation of a role on a box that has none is a
mode of the common VM transaction. `ops` and the runners have this mode
(`CREATION_ROLES` in `vm_update_engine.py`).

The owner of the box creates a runner: `kk air add` and `kk update NAME` start
the update job of a declared runner, and the job creates the VM when dom0 has no
accepted generation of it. A failed creation also takes this path. The job
prepares the current runner image, as for an update. The nightly run creates no
runner: it skips one without an accepted generation.

The guardian of the box creates its controller, as `smith`:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg ansible/bin/platform-update create --box BOX --role ops --image OPERATION_ID
```

`OPERATION_ID` names a qualified `ops-alpine-v1` image on the dom0 of the
box whose receipt is in the catalog of the guardian
(`/var/lib/klokast/updates/discovery/builds`): the guardian imports the
receipt of each ops image that it installs. A box that never had a
controller has no such image yet; INSTALL-2 in the development plan covers
that case. Resume an interrupted creation with
`platform-update update --box BOX --role ops --resume OPERATION_ID`, and
close an unbooted one with `--abandon-unbooted`.

The command reads no old VM. It freezes the declared inputs: the guest
configuration, the controller files, the guardian, the
controller source and the accounts. Before the enrollment boot, it refuses
a Tailnet device that already has the name `BOX-ops`, and it mints the key
with the broker `ts-authkey-ops`. After the boot, it measures the Alpine mirrors of the
new controller once for the country of the Instance. The checks after the
boot compare the VM with the frozen inputs instead of with an earlier
generation. A runner freezes its rendered files, its firewall rules and the
account `agent`, and gets its key from `ts-authkey-airunner`. Between the first
boot and the checks, the controller gives it its
[Git access](airunner.md#git-credentials).

A creation request has no old side: `old_uuid` is null, it has no old disks,
no old boot artifacts and no `old.cfg`. It has retained data and autostart.
Its only NIC is on `br-ops`, or on `br-usr` for a runner, with a MAC address made
from the box and the role. The NIC states its addresses, because the
[zone ports](architecture.md#flow-control-inside-a-zone) of dom0 do not know the
name of the enrollment boot or of an additional runner. The router gets the IPv4
rules of a new runner before its boot. The IPv6 rules and the fixed Tailscale
port come with its next replacement by the guardian; until then, the runner uses
IPv4 and a port that the router selects. The engine arms it only when the box has no boot definition and no
guest of the role, and when the role has no accepted generation; a failed
earlier creation does not stop it. The `stop` step does nothing. A recovery
before the boot records the failure. After a failure, the engine removes the
boot definition and the autostart link of the role and stops its guest, so
no boot starts the failed candidate: a creation publishes nothing until it
is accepted. A booted candidate is kept at a recovery, as for a replacement
of `ops`, and it cannot return, because no earlier generation exists.

The controller asks for a creation with `"creation": true` in the frozen
configuration. `prepare` then refuses a box that has a guest or a boot
definition of the role. It makes the root LV at the declared size
(`ROOT_GIB`) and a new data LV (`DATA_GIB`), and it writes `new.cfg` from the
declaration, not from an old Xen file. An unarmed creation that is abandoned
leaves no boot definition.

The finalizer has no old root disk. It gives the controller the declared
accounts (`CREATION_ACCOUNTS` in `vm_control_personalize.py`) with locked
passwords, an empty retained tree, an empty `download-sources` directory and
the data volume record `platform-ops-data.json` on the new data volume, a new
Instance read key (`/home/smith/.ssh/github-klokast-instance`; register it
with the [controller setup](platform-deploy.md#independent-controller-setup)),
and new SSH host
keys: the RSA identity key and the Ed25519 file that the next replacement
copies. The machine ID stays absent.

Then the `advance` step that starts the candidate first boots the finalized
root once (`vm_service_enrollment.py`), with another Xen name and UUID, a
one-use `tag:ops` auth key and the `guest-enrollment` service. The
controller puts the key in the environment variable `KLOKAST_ENROLLMENT_KEY`
of `74-vm-service-update.yml`, never in argv. The playbook sends it in the
standard input of its staging transfer to the tmpfs stage of the step. Dom0
moves it to `/run/klokast-service-enrollment` and writes zeros over each copy
after use. The guest writes its Tailscale state to the retained disk, and
dom0 shuts it down gracefully. The operation record keeps only the host
name, the tags and the device ID. If the guest gives no result in 300
seconds, dom0 shuts it down and the step fails.

## Runner removal

`kk air remove` calls `ansible/bin/airunner remove --name NAME` on the owner of
the box, after the Instance no longer declares the runner. The command refuses a
declared runner. It holds the installation lock and runs these steps:

1. `ksa-air-git revoke` deletes the `klokast-box` deploy key on GitHub.
2. The dom0 step `remove` (`vm_service_removal.py`) takes the VM and its disks
   from the operation records of the role. It refuses a guest that no record
   names, a disk with another LVM UUID, and a disk that another VM records.
   Then it deletes the boot definition and the boot pointer, stops the VM, and
   deletes the root and data LVs, the records and the retirement state. A VM
   that does not shut down is stopped by force: its data goes in any case.
3. `69-air-remove.yml` waits until the Tailnet shows the device offline and
   deletes it.
4. The router rules are reconciled.

Each step accepts that an earlier run completed it, so the same command
continues an interrupted removal. The images of the runner profile stay for the
next runner; the usual [image cleanup](#explicit-image-cleanup) removes them.

## Repair a read-only router verifier in development

If a booted router has passed its frozen identity, storage, configuration and
reboot checks, but a defect in the frozen read-only network verifier blocks
acceptance, preserve the running generation. Do not roll back or edit its
snapshot. Publish the corrected verifier, then run on the development
controller that owns the box:

```sh
ansible/bin/platform-update repair-router-verification --box BOX --operation ID
```

This command requires the unchanged Instance commit and exactly one pending,
booted router with completed reboot evidence. It verifies the frozen snapshot
and uses its original probe and native helper implementation. Only the
read-only network Ansible verifier comes from the current clean, committed
public checkout. The frozen probe checks identity, image and exact configuration
again after that verifier. Existing frozen native actions then record the
checks and complete acceptance. It cannot allocate disks, start a guest, change
configuration, or change the requested image or policy. The private snapshot's
`verification-repair.log` records the verifier commit and result. A failure after
native checks were recorded can use the original normal resume command.

The command refuses production deployments. Production recovery requires its
admitted implementation. The authority and frozen-input rules are owned by the
[controller model](architecture.md#controller).

AIR replacements with local workspace checkpoints verify tmux restoration before
accepting the new generation. An interrupted restore keeps the VM operation
pending and the [runner closed](airunner.md#runner-closure). Resume that exact
VM operation. If the closure has no checkpoint, the runner cannot recreate it. Completion then
releases the runner and records `workspace: not restored: checkpoint missing`
in the job result, the job reason and the log. Native histories stay on the
retained disk; reopen them with `codex resume` or `claude --resume`. The next
update job of the runner, manual or nightly, resumes the VM operation that an
earlier job started. When another operation closed the runner, the job fails,
names that operation and cannot retire its recovery generation.
The MacBook and runner update clients use the same controller transaction; see
[runner commands](../klokast-ops/runbooks/07-codex-on-ops.md#air-image-updates).
