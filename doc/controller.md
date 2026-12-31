# Controller

This document describes the mechanisms of the Platform controller on
`<box>-ops`. The [controller authority model](architecture.md#controller) owns
the owner, guardian and platform-owner roles, credential custody and fencing. Procedures are in
[Platform deployment and controller recovery](platform-deploy.md).

## Local image work

Before dispatching local image work, check the owning controller's public
source checkout for the requested revision. If it is behind, try a bounded
fetch and fast-forward update before image preparation or cleanup. Local
changes, divergent history, or a failed fetch stop the request with the
controller name and required commit. Execute image work from a separate clean
checkout at the requested revision. An interrupted operation keeps its frozen
revision; a source update does not change its inputs.

Local image preparation includes public input downloads, template construction,
isolated qualification, same-box reuse, and checked cleanup of unused images.
Cleanup can retire legacy image copies on that box after it verifies their
original build evidence and all local references. A replacement image must
have been built and qualified on the local box. These checks constrain
supported operations; they do not contain a compromised development account
with root access.

Local image preparation keeps its inputs and qualification records on the
local `ops`; images stay on its dom0. Only public build receipts may be copied
between controllers for local history or deployment consumers. No input
archives or image disks are distributed across boxes. If the local `ops` is
absent, preparation stops; first-controller provisioning is a separate workflow.

The guardian run of the [nightly coordinator](#nightly-coordinator) requests
image preparation for the router and the ops VM of the guarded box. Preparation runs on the
controller of that box. See
[image preparation](platform-updates.md#golden-image-builds-and-isolated-tests)
and [routine controller replacement](platform-deploy.md#routine-controller-replacement).

## Credentials

Provision each controller's own provider credentials and development Instance
Git credentials once. Keep them on that controller during replacement.
Install the public Tailnet tools on all controllers.

### Public upstream metadata credentials

Each box controller can use its own dedicated, expiring fine-grained GitHub
token with public repository read access and no additional permissions. Keep
the token in `/etc/klokast/secret-authority/github-metadata.json`, owned by root
with mode `0600`. Never reuse a write-capable App, Git key or interactive login.
The human selects the token permissions in GitHub. A successful API check proves
that the token works; it does not prove the full permission selection.

The installed root-owned `ksa-github-metadata` command owns this capability.
Only controller `smith` can invoke it through the dedicated doas rule. Its
catalog currently contains only `codex-stable`, the public latest-release API
for `openai/codex`. Callers select a catalog name, not a URL, method or header.
The command checks matching local controller authority, bounds the response,
and returns metadata without returning credentials. Each controller can use
this read-only capability for its own image work. It grants no deployment,
controller authority, VPN management or private repository access.

The attacker in scope is a compromised downloader or dependency. It must not
obtain the token or choose arbitrary authenticated requests. The token is used
only for verified HTTPS to the fixed GitHub API endpoint. Redirects are refused.
Public artifact downloads have no Authorization header and retain checksum
verification. The broker ignores proxy settings; the router of the box selects
the path.
Development `smith` remains privileged; this is not a boundary against
controller root or privileged debugger access.

The broker serializes calls and records response ETags, retry times and request
outcomes in controller-local protected state. It returns saved metadata only
after an authenticated unchanged response. Failed freshness checks stop the
update. Rate-limit responses defer requests until the server retry time, with
bounded exponential backoff when no time is supplied. There is no background
worker, exit rotation or cross-box fetch service.

Same-controller replacement preserves this read-only credential. It is not a
provider mutation credential. Never copy
it or its cache between controllers. Revoke the affected token in GitHub after
compromise, then install a new token on that controller. A reconstructed
controller needs its own credential; an absent cache is safe to rebuild.
See [metadata token setup and recovery](../klokast-dev/runbooks/27-github-metadata.md).

## Routine controller replacement

Routine controller replacement preserves the identity of the same controller;
it is separate from credential rotation. The guardian of the box replaces its
ops VM, using an explicitly selected image built and qualified on the target
box. Image preparation and replacement are separate operations. The guardian
holds the locks of the target controller during the replacement; see
[schedule and locks](architecture.md#schedule-and-locks). Protected infrastructure records on the target dom0 bind the
image, configuration, exact disks, and progress. Unknown disks require an
explicit one-time adoption record before replacement.

First migrate allowlisted state to retained storage through the
[common lifecycle](platform-updates.md#retained-controller-and-runner-state).
Routine replacement reuses that volume and copies only the small machine
identity records inside a networkless Xen guest on that box. Dom0 does not
mount guest filesystems. Never boot both copies of an identity. Reconstruct
managed configuration from public code and Git-approved Instance. Never restore
an authority marker: authority comes from Instance only. The guest checks that
the old root has the hostname of the target controller. Preserve only the explicit same-controller credential
allowlist; never copy another controller's credentials. After replacement boot,
rollback must preserve newer private state or refuse automatic recovery. Apply
the [root retirement](#root-retirement) rules after verification. The runner has
a separate disk and lifecycle; controller replacement grants no authority to
stop, copy, or change it.

### Controller source

The new root has both checkouts before its first boot. When a replacement
freezes its inputs, the guardian writes Git bundles of the frozen public commit
and the frozen Instance commit, from the clones of the freeze, into one archive
in the operation directory. The `prepare` step sends this archive once to the
target dom0, which keeps it in the dom0 operation directory. The networkless
finalizer reads it from the read-only disk `xvdf`:

- It clones the public commit into `/home/smith/src/klokast/klokast-box` of the
  new root, with the GitHub origin, on `main`.
- It makes the Instance checkout in `/home/smith/private/klokast/instance`
  again: it deletes the retained checkout without a Git command in it, because
  its Git configuration can start a command
  ([controller compromise](threat-model.md#controller-compromise)). It clones
  the Instance commit on `main` with the declared origin, and sets
  `core.sshCommand` to the retained Instance write key, or to the read key when
  the controller has no write key. Before the guardian allocates disks, the old
  root reports its checkout: local changes stop the replacement. Commits that
  are not on Instance `main` are not kept. The Instance does not move during
  the replacement: `platform-instance sync` and `update-time` and
  `platform-connector` hold the operation lock of their controller, or refuse
  and name the operation that holds it. A move after the freeze would go to the
  old root and be lost.
- It installs the static controller files of the cloned public tree as
  `root`: the files and Python module directories of
  `ansible/roles/ops-controller/files/tree-files.json`. It creates the
  directories of the list with their owner and mode; a directory under a
  retained bind gets them in the retained data, because the boot binds that
  copy over the root. It enables the boot and default services of the list,
  adds `smith` to the `minion` group, and writes the mirror of the image
  repositories to `/etc/klokast-alpine-mirror`. Each source must be a regular file of
  the tree, with no symbolic link in its path, and each destination must be
  under a fixed set of directories. The `ops-controller` role installs the
  same list, so this list is the only declaration of these files; the
  [configuration identity](platform-updates.md#configuration-identity) of
  `ops` includes each listed source.
- It requires the doas pipelining option in the `community.general` collection of
  the Alpine package `ansible`. No collection comes from Ansible Galaxy, so an
  outage of Galaxy stops no replacement.
- It writes the controller files whose content the role declares from
  inventory values, in `ansible/roles/ops-controller/tasks/rendered-files.yml`:
  the SSH host key rules and the pinned GitHub host key, the sudoers and doas rules, the NTP source, the
  subordinate IDs of `smith`, the README of the approved state, the Git
  defaults of `smith`; and the nightly
  schedule and its entry point, in `nightly-schedule.yml`. Before the freeze,
  the guardian renders them with `ansible/playbooks/74-ops-candidate-render.yml`,
  which does not connect to the controller, and sends them in the
  configuration. The finalizer accepts only the declared paths, modes and
  owners, and checks each sudoers, doas and shell file before it replaces the
  file. The role installs the same declaration with the same checks.

Git runs as `smith` with no hooks and no user or system configuration. The
retained state root is readable only by root, so the finalizer binds the
retained `/home/smith/private/klokast` at that path for the Instance step, as
the boot does. Each
bundle must name its frozen commit. Git object names are the integrity check
(see [cryptography](cryptography.md)), so the archive has no digest of its
own. Dom0 deletes the archive when the finalizer succeeded or the attempt is
abandoned. The Instance content is on the target dom0, part of the integrity
TCB, only for this time.

### Controller checks

After each boot of a new ops root, the guardian runs one probe on it
(`ansible/lib/vm_control_probe.py`, one `doas python3` command) and compares
the JSON report with the frozen inputs of the operation:

- The public checkout is clean, on the frozen public commit, with the GitHub
  origin; the Instance checkout is clean, on the frozen Instance commit, with
  the frozen origin. Git runs as `smith` with no hooks and no user or system
  configuration.
- Each file of `tree-files.json` and each module is the same as its source in
  the checkout, owned by root, with the listed mode; no module directory has a
  module without a source; the boot services are enabled.
- Each rendered file has the frozen content, mode and owner.
- The Alpine mirrors were measured for the country that the Instance declares
  for the box.
- The network and retained data helpers verify, the required commands and
  Python modules are present, the SSH client applies the
  [cryptography](cryptography.md) policy, and no Codex or obsolete GitHub
  deploy key is present.
- The deployment record declares the development lifecycle. As `smith`, the
  resource compiler modules of the checkout import, the Instance checkout
  validates offline, and each Tailscale SSH peer has a usable RSA host key
  (`platform-known-hosts --check`).

The probe reports each failed check with its native error text and does not
stop, so a probe of an older root still answers; only the comparison of the
new root fails. An operation that was frozen before the source disk existed
skips these checks. The `ops-controller-verification` role keeps the same
checks for `ansible/playbooks/72-platform-check-ops.yml`.

<a id="running-controller"></a>
An update that finds the same image and the same
[configuration identity](platform-updates.md#configuration-identity) keeps the
root and runs the same probe. Two approved commands moved the checkouts of that
running controller after its boot, so the frozen commits do not apply:

- The Instance checkout must be at the published commit, which is the one of
  the guardian. An older commit means a sync that failed: run
  `platform-instance sync` on that controller.
- The public checkout must be at a commit of `main` from the frozen commit to
  the one of the guardian.

Both must be clean, with their approved origin.

## Frozen inputs and recovery repair

An unfinished replacement freezes its image, public implementation commit,
Instance commit, and rendered configuration. Execute its playbooks from verified
controller-local source snapshots. An operation records both commits from the
current upstream `main` when it starts. Later upstream pushes do not stop it.
Before the snapshot, each recorded commit must still be on upstream `main`; a
history rewrite that drops one refuses the operation. A workflow that runs a
verifier from the live controller checkout also requires that checkout to still
hold the recorded commits. Recheck current controller authority before
destructive actions; a historical snapshot cannot authorize a controller that
is no longer the guardian.

If a frozen reader cannot read its own protected pre-boot record because of a
code defect, the guardian can stage a corrected recovery reader from
approved public code. Use it only to recover and abandon that exact unbooted
attempt. Keep the frozen request and inputs unchanged. Install corrected boot
recovery only after recovery completes, then use a new replacement operation.

In development, an already booted router can use the bounded
[read-only verifier repair](platform-updates.md#repair-a-read-only-router-verifier-in-development)
when a verifier defect blocks acceptance. Its original request, Instance,
image, native probes and all mutating recovery code stay frozen. The owner of
the box can run corrected read-only verification from a clean published
public commit, then recheck the original exact configuration before submitting
checks through the existing frozen native actions. This does not authorize a
policy change or rollback. Record the verifier commit in the existing private
operation log. Production cannot use this development repair.

The snapshot is retained data and can outlive the root that froze it
([controller compromise](threat-model.md#controller-compromise)). A resume
reads from it only the manifest, which the protected dom0 record binds, and the
checksummed artifacts. It deletes the public, Instance and inventory trees and
makes them again from the recorded commits, from the public checkout of the
current root and the Instance checkout. It does not fetch: a gateway
replacement resumes while the box has no Internet. The frozen process that the
resume starts only verifies the trees.

Only a pending operation resumes from its snapshot. When a replacement of
BOX-ROLE is accepted, the controller deletes the snapshots of every operation of
BOX-ROLE, also of failed and abandoned ones, and keeps only their logs for the
[log retention](../ansible/ansible.md#log-retention). The dom0 update history
keeps the record of each operation. A configuration change is a replacement.
A source change alone does not replace a controller disk.

## Root retirement

Retain only the current accepted controller root and its boot files after reboot
verification. Keep the source root until replacement and reboot checks pass.
Incomplete operations retain all required resources. The retained data volume
is excluded from root retirement.

After a current controller or runner generation is accepted, retirement can also
remove an abandoned candidate root whose protected transaction proves recovery
before candidate boot. This also applies when the recovered accepted source is
still current. Keep the candidate's checked staged configuration for recovery
reads, its audit records, and retained data. The unused root and kernel
artifacts can be removed to make space for a new attempt.

Retirement records an exact plan before deletion and verifies disk UUIDs,
ownership, boot files, and absence of guest, mount, and loop references.
An untagged original root stays unchanged. Unknown resources stay in place.
Keep immutable common audit records and checked retirement receipts; accepted
replay must not restore retired references. The dom0 record of the original
generation, from before the first common update
(`/mnt/dom0_data/klokast-infrastructure/ROLE`), is deleted after its root is
retired: no code reads it after that. Failed qualification cleanup has its own
evidence and does not imply success.

## Nightly coordinator

`ansible/bin/ops-controller-nightly --box BOX` has two run kinds. Each run
works on one box, uses existing locks and bounded jobs, waits for their
completion, and keeps a private record. The
[maintenance window](architecture.md#schedule-and-locks) of the box gives the
times.

- The owner run records the boots, updates the selected service VMs of the box
  with the [jobs of the run](#jobs-of-a-nightly-run), checks its VPN egress
  relay and its machine health, and applies the
  [log retention policy](../ansible/ansible.md#log-retention). Its record is
  `/var/lib/klokast/ops-nightly/owner-BOX.json`. It refuses a box that this
  controller does not own.
- The guardian run (`--guardian`, and `--dom0` to also update the dom0) checks
  the local Tailnet credentials and the ops VM records, then replaces the
  router and then the ops VM of the box, each when its build ID or
  [configuration identity](platform-updates.md#configuration-identity) differs.
  Then it updates the dom0. It does this under the
  [peer locks](architecture.md#schedule-and-locks). A failed update stops the
  updates after it. Its record is `guardian-BOX.json`. It refuses a box that this
  controller does not guard.

At its start, after it takes the run lock, a run fast-forwards the public
checkout to upstream `main` with the
[checkout update](../apps/ops/README.md#update-the-public-checkout), as
`kk update` does. When the checkout moves, the run starts again once on the new
code. It then records its start commits and keeps them to its end; see
[frozen inputs](#frozen-inputs-and-recovery-repair). A checkout that cannot
fast-forward fails the updates of the run, and the run records the error. The
other steps of an owner run still run. The Instance checkout must be at its
upstream `main`; the run does not move it.

Each record contains the window of the run and shows if the run started on
schedule and ended in its window. Each run has an ID. At its start, the run
queues the machine updates that it will do, and gives each one a job ID. For
each machine update, the record keeps the job ID, the state (`queued`,
`running`, then the result), the start, the end, and the error of a failed
update. The run saves its record when it queues its updates and when each
machine update starts and ends, so the record of a running or a stopped run
shows the machine that it updates and the machines that it will update. At the
end of the run, a machine update that did not start becomes `skipped`, or
`cancelled` after a cancel of the run. A machine whose `kk update` job runs when
a run queues its updates is `skipped`, with the ID of that job. `--running` prints the records of the
runs of this controller that run now. A run waits up to 2 hours for another run of
this controller.

`vm-image-update cancel --operation ID` requests the stop of a run or of one
of its machine updates by its ID; see
[VM image update requests](#air-image-update-requests). A cancel request is the
file `cancel-ID` in `/var/lib/klokast/ops-nightly`; the run deletes it at its
end. The run checks the requests before each machine update, while it waits for
the peer locks, and once more just before the first
change of each machine. That last check marks the machine update as changing,
under `cancel.lock`: after it, a cancel of that machine update refuses, and the
update runs to its end. A cancelled machine update ends `cancelled`, and the
run continues with the next one. After a cancel of the run, the run starts no
further machine update and ends `cancelled`. An owner run still checks the
relay and the machine health and applies the log retention; a guardian run of
an update plan does not start the next guardian run. A run records the public and Instance commits at its start, as
an operation does ([frozen inputs](#frozen-inputs-and-recovery-repair)), and
each of its machine updates uses them. A later upstream push does not stop the
run. A checkout that moves during the run stops its next machine update,
because the run executes from that checkout. Each run kind and box keeps the last 10 run logs. No run performs in-place convergence, credential
installation, or automatic rollback after boot. An incomplete replacement, an
incomplete reboot verification or an unfinished dom0 update blocks new work on
that box and reports its resume command. An incomplete replacement that a job
started needs no command: the next job of that machine resumes it.

A run or a job does not leave open a VM replacement that it started and that
failed before the new VM started. It abandons that attempt at once, as
`platform-update update --resume ID --abandon-unbooted` does: dom0 keeps or
starts the old generation, and the disks and records of the attempt stay until
the next update of that VM retires them. A runner that the attempt closed opens
again. The run or the job still fails. Its error names the execution log of the
attempt and no resume command, because a resume runs the same frozen code and
inputs again. The next update starts a new attempt from current source and
inputs. An attempt whose new VM started stays open, and so does each operation
that the run or the job did not start.

`--start-plan` on the platform owner starts an
[update plan](architecture.md#update-plans), or returns the plan whose driver
runs. The driver, `--run-plan PLAN`, records its steps in
`/var/lib/klokast/ops-nightly/plan.json`. Owner and guardian runs with
`--plan PLAN` record the plan and no window, and a guardian run with `--chain`
starts the next guardian run of the plan. `--plan-status [PLAN]` prints the
driver record and the run records of a plan on one controller.

<a id="jobs-of-a-nightly-run"></a>

### Jobs of a nightly run

The owner run updates each service VM, and the guardian run updates the router
and the ops VM, with the [job](#air-image-update-requests)
of `kk update`, one after the other, in the process of the run. Thus one code
path updates a VM. The dom0 update does not use this job yet. The job makes the same checks, keeps the same record in
`~/private/klokast/air-maintenance/ID/`, and creates a declared VM that has no
generation. Only these points differ:

- The job uses the public and Instance commits that the run recorded. It does
  not fast-forward the checkout. When a checkout moved during the run, the job
  ends `skipped` and does not change the VM.
- The job waits for a busy runner until the guardian run of the box starts, or
  until the window ends for a box without a guardian. It waits 15 minutes when
  that time is nearer or past, and in an update plan. Then it ends `skipped`
  with the work that it waited for. The guardian run needs the run lock of this
  controller, so a longer wait would stop the updates of the router, the ops VM
  and the dom0. The job waits for the shared update lock for the same time, then
  it fails and names the holder. A job of the guardian run waits 15 minutes for
  that lock.
- The guardian run holds the [peer locks](architecture.md#schedule-and-locks)
  for all its updates, so its jobs do not take them.
- The job record contains the ID of the run. The run record lists the job, so
  `vm-image-update list` and `history` read it there. A cancel of the job goes
  to the run.

The run selects the ID of each job as a `kk update` request does. An
interrupted job, or a failed latest job, of the VM continues with its ID,
whichever path started it, and resumes its recorded VM operation. A resumed
operation already changed the VM, so a cancel refuses. A `kk update` request
continues an interrupted or failed job of a run in the same way.

### Checks after an update

`ansible/lib/update_checks.py` and `machine_status.py` hold the checks that
follow an update. A nightly run checks its box once, after all its updates.
A `kk update`, `kk reboot` or `air-update` job checks only its own machine, at
its end, after it releases the shared update lock:

| Machine | Checks at the end of the job |
| --- | --- |
| `air`, `vpn-egress` | [Role health](platform-updates.md#role-health-checks) |
| `router`, `ops` | [Tailnet paths](architecture.md#via-derp) of the box |
| `dom0` | Role health, Tailnet paths of the box |

The verification of a new gateway already includes the
[relay check](vpn-egress.md#relay-check), which can take minutes, so the job does
not repeat it. A job does the same checks when the image and the configuration did not change.
A problem is a warning of the job and an event. It does not change the result
of the update. Log retention belongs only to the nightly owner run, because it
deletes files on the controller and on each machine of the box.

## Request interfaces

These interfaces let the MacBook and the runner request existing controller
workflows. They use the existing development controller authority. The MacBook
calculates the executing controller from its Instance checkout with the guard
code: the owner of the box, or the guardian for `ops`, `router` and `dom0`. They add no
listener, credential, Tailnet rule or persistent state, and they cannot bypass
the checks of the workflow that they start.

<a id="air-image-update-requests"></a>

### VM image update requests

The MacBook `kk update BOX-ROLE` and runner `air-update` commands request the
existing [replacement workflow](platform-updates.md#common-vm-replacement)
through SSH. They start one bounded `vm-image-update` job on the executing
controller. `air-update` asks the controller of its own box.
`kk update BOX-dom0` starts the same kind of job on the guardian for the
[dom0 activation](dom0-updates.md#activation); the job applies the guardian
check. A `BOX-ops`, `BOX-router` or `BOX-dom0` job first waits for the
[guardian locks](architecture.md#schedule-and-locks) of `BOX-ops`, and holds
them until it ends. `air-update` cannot select dom0. They do not grant runner root access or transfer controller
credentials. A compromised runner or MacBook can misuse its existing
development-controller access.

A request selects one declared guest of a common lifecycle role. The controller
applies the same target check as `platform-update update`: it refuses an
undeclared guest and a box that it does not own or guard. A request cannot select an image, grant first-migration or data-discard
consent, or move controller authority. `air-update` selects only its own runner.

The controller starts no second update of a machine. It refuses a request for
a target whose job waits or runs, and a request for a target that a running
[nightly run](#nightly-coordinator) of this controller updates now or has
queued. The refusal names the job, its state, how to follow it, and how to
cancel it; for a nightly run, it also names the run, its start time, and how to
cancel the whole run. The executing controller of a target is the controller
whose nightly runs update it, so this check sees each run that can conflict.
Before its request, `kk update` asks each controller for its running nightly
runs with `ops-controller-nightly --running`, prints them, and says if each run
includes the target.

`vm-image-update cancel --operation ID` selects the job to stop by its ID, so
a cancel never stops another job of the same machine. The ID is a manual job, a
nightly run or one machine update of a nightly run. A controller that has no
such job answers `absent`; `kk update --cancel ID` asks each controller in
turn. A cancel stops a job only before it changes the VM or the host. The
worker checks the request while it waits and once more just before its first
change, so a cancel cannot interrupt a replacement.

<a id="status-requests"></a>

### Status requests

`kk status` reads, from each declared controller, the guard status, the
nightly records, `vm-image-update list` and the credential checks. It reads the
runner workspace status. It changes no state. From the jobs and the nightly
records it shows the latest update of each machine. It names each failed
owner run or guardian run, with a warning for a run outside its window. For
the machine list it
runs the read-only `ansible/bin/machine-status` command on the platform owner.
That command runs one fixed script on each declared machine, through the
existing Tailscale SSH path and without privilege escalation. The script reads
the package database and the modification time of public files. The controller
validates each returned line; a machine can state only its own values.
`kk status BOX-ROLE` for one connector VM is the exception: it runs on the owner
of the box, which reads the image record on the dom0 and runs the
[health check](platform-updates.md#role-health-checks) of the VM.
