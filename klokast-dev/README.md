# MacBook tools

This directory contains MacBook tools and [setup instructions](runbooks/10-macbook-preparation.md).

## Application commands with `kk`

Run `kk` from the public source checkout on the operator MacBook:

```text
kk [--instance PATH] COMMAND [ARGUMENTS...]
kk app APPLICATION COMMAND [ARGUMENTS...]
kk status [SECTION | TARGET]
kk boots [MACHINE...]
kk powercuts [BOX...]
kk update BOX-ROLE [--detach]
kk update --cancel ID
kk update --all
kk update --list [-n N]
kk reboot BOX-dom0 [--detach]
kk vpn list [--box BOX]
kk connector add NAME --repository URL --commit ID [--key KEY] [--box BOX]... [--set ID=VALUE]... [--new-rpcauth ID=USER]
kk connector update NAME --commit ID [--key KEY] [--set ID=VALUE]... [--new-rpcauth ID=USER]
kk connector remove NAME
kk connector public NAME HOSTNAME [--redirect-apex] [--box BOX] [--service URL]
kk connector repo create OWNER/NAME [--runner NAME] [--private] [--description TEXT]
kk connector repo grant OWNER/NAME --runner NAME
kk connector repo revoke OWNER/NAME --runner NAME
kk connector repo list
kk log [TARGET] [-f | --all [--to DIRECTORY]] [-n LINES]
kk log [files [MACHINE [--expired]] | clean [--apply] | view MACHINE PATH | get MACHINE PATH [--to DIRECTORY]]
kk air [NAME]
kk air list
kk air add NAME --harness HARNESS [--repo OWNER/NAME]... [--detach]
kk air remove NAME [--discard]
kk air source --commit ID [--repository URL] [--key KEY]
kk vps create NAME --provider hetzner|vultr [--size SIZE] [--location LOCATION]
kk vps list
kk vps ssh NAME [COMMAND...]
kk vps delete NAME
kk doctor [--install]
kk setup [--instance REPOSITORY_URL]
kk setup --controller BOX-ops [--check]
kk --help
```

`PATH` is the local private Instance worktree. Set `KLOKAST_INSTANCE` to use
that worktree by default. An explicit `--instance PATH` takes precedence.
Application, runner and maintenance commands require this selection. Help, `vps`, `doctor`, and `setup` do not.
`kk COMMAND --help`, for example `kk update --help`, shows the options and the
output columns of one command. This file is the full reference.

Each command that reads the Instance first fetches its GitHub `main`, so that
it never answers from a stale worktree. A clean worktree that is behind is
fast-forwarded, and the command says so. These conditions stop the command:
uncommitted changes, commits that are not on GitHub `main`, a branch other
than `main`, and a GitHub that the MacBook cannot reach. The fetch uses the
GitHub SSH access of the clone and never prompts.

Use [`kk setup`](runbooks/10-macbook-preparation.md#install-macbook-cli-dependencies)
to update the public checkout, install supported prerequisites, clone the private
Instance, and configure the shell. For setup only, `--instance` takes a GitHub
repository URL. For other commands, the global option takes a local worktree path.

For example, with the connector `static-site` declared present in Instance:

```sh
export KLOKAST_INSTANCE="$HOME/src/private-klokast/klokast-instance"
kk app static-site
kk --instance "$KLOKAST_INSTANCE" app static-site tunnel-token
kk status
```

The application name is the exact key under `apps` in `klokast-instance.json`.
Its `desired-state` must be `present`. `kk status` shows each declared
application, its declared state, and its command. Instance is desired state; it does not
prove that a service is running. See [Instance desired state](../doc/klokast-instance-specification.md).

Keep the private worktree synchronized with ordinary Git:

```sh
git -C "$KLOKAST_INSTANCE" pull --ff-only
```

`kk` reads the selected local file on each invocation. It does not fetch Git
changes or contact the controller to select an application. It checks the
fields needed for dispatch. Use `klokast check --instance PATH` to validate
the full Instance before committing desired-state changes.

## Application operations

An application supplies no MacBook client. `kk app NAME` lists the
[operations](../doc/connectors.md#operations) that its image recipe declares,
and `kk app NAME OPERATION` sends one to the entry point in its VM.

`kk` has no application list and no application-specific command. Only `kk app`
takes an application name, so no name is reserved: a new `kk` command cannot
collide with an application. An application that the Instance does not declare,
or declares absent or without a connector, gives an error with exit status `2`.

## Connector commands

`kk connector add`, `kk connector update` and `kk connector remove` change the
connector of an application in the Instance; see
[declaration and lifecycle](../doc/connector-lifecycle.md#declaration-and-lifecycle).

`kk connector public NAME HOSTNAME` publishes a connector on the internet
through a Cloudflare Tunnel; see
[publish an application](../doc/cloudflare.md#publish-an-application).

`kk connector repo` manages the GitHub repository of a connector that a runner
develops. It uses the GitHub CLI login of the MacBook (`brew install gh`, then
`gh auth login`), with the right to create repositories in `OWNER`.

- `create OWNER/NAME --runner NAME` asks for a confirmation, creates the
  repository (public, or private with `--private`), then grants. Without
  `--runner`, no runner gets access: use this for the content of a connector,
  for example a website that only you change. `NAME` must start with
  `klokast-`, so that the name shows that the repository belongs to Klokast;
  `kk` refuses another name and creates nothing.
- `grant OWNER/NAME --runner NAME` gives the runner push access with a
  deploy key titled `klokast runner NAME`. The runner makes the key; its
  private key stays there. `kk` reads the keys on GitHub and on the runner
  before it asks for a confirmation. If the grant exists, it says so. If the
  title belongs to another key, or the key is read-only or of an old type, it
  names the commands that replace it. In these cases it asks and changes
  nothing.
- `revoke OWNER/NAME --runner NAME` deletes that deploy key on GitHub, then
  the key on the runner. Run it after a release.
- `list` shows each repository of the family organization (the owner of the
  Instance repository) and of `klokast`, also those without a grant. It has
  one column per declared runner: `push` or `read` with the date of the last
  use of the key, `-` for no grant, `broken` when GitHub has the deploy key
  but the runner does not have its private key, and `?` when your GitHub
  login is not an administrator of the repository. USED BY names the
  application that uses the repository as its connector or as its content.
  OTHER KEYS shows the deploy keys of other machines, by title. The command
  changes nothing. Its exit status is `1` when an item needs attention.

The rules of these keys are in [runner Git credentials](../doc/airunner.md#git-credentials).

## Runner and maintenance commands

Use `kk update BOX-dom0` for a manual host update. The guardian of the box
runs it, so no controller reboots its own box. It reboots the entire box when
the image changed. The update runs as a controller job: Ctrl-C or a closed terminal stops only the
display. The job, like a `kk update BOX-ops` job, first waits until the
nightly run and the update jobs of `BOX-ops` end; the stage names this wait.
It refuses while `BOX-ops` updates the box of the guardian. Follow the job
with `kk log -f BOX-dom0`. Run `kk update BOX-dom0` again to restart it
after a failure. See the
[dom0 update procedure](../doc/dom0-updates.md#activation)
for session checks and recovery.

Use `kk reboot BOX-dom0` to reboot a box on its accepted boot generation, for
example to test that it starts again by itself. It uses the same checks,
guardian and controller job as `kk update BOX-dom0`. Then it verifies
the identity and Tailscale, starts the declared VMs that do not run, waits
until each declared VM is online, and checks the host health. It installs
nothing.
Follow the job with `kk log -f BOX-dom0`. Run `kk reboot BOX-dom0` again to
restart it after a failure.

Use `kk update BOX-ROLE` to request a safe image update of one VM, for example
`kk update k001-vpn-egress`. The owner of the box runs the job; for `ops` and `dom0`,
the guardian of the box runs it. `kk` calculates both from your Instance
checkout; see [controller authority](../doc/architecture.md#authority). `ROLE` is `air`,
`router`, `vpn-egress` or `ops`. All roles use the same
controller job and the same [replacement workflow](../doc/platform-updates.md#common-vm-replacement)
as the nightly schedule. The job replaces the VM root when its image or its
[configuration](../doc/platform-updates.md#configuration-identity) changed;
otherwise it runs health checks only.
A controller cannot replace its own ops VM. The command shows the stages and prints one line when the
stage changes, until the job ends. While a stage runs a playbook, the
`klokast_progress` Ansible callback publishes the current task, and the
command prints it at most once a minute, for example
`Configuring the replacement k002-ops: ops-controller : Install the Apply toolchain`.
When the line does not change, it repeats every two minutes and tells how
long the stage and the task run, for example
`Configuring the replacement k002-ops (14 min in this stage): ops-controller : Install the Apply toolchain (this task for 2 min)`.
A changed line does not show these times. Press Ctrl-C to stop following, or use
`--detach` to return after the request. Use `kk status BOX-ROLE` to inspect
progress. The controller job survives MacBook disconnection.
The controller starts no second update of a machine. It refuses the request
when a job of the target waits or runs, or when a nightly run updates the target
now or has it in its queue. Before the request, `kk update` prints the nightly
runs that run now on the controllers, with the state of each of their machine
updates, and says if each run includes the target. A refusal gives the commands
to cancel the job and the run, for example:

```text
2026-12-06T01:31:02Z macbook kk: k002-ops runs the nightly owner run 5f0c2a81d94be7130c6a77e2 of k002, which started at 2026-12-06T01:00:04Z: k002-vpn-egress running, k002-air queued
2026-12-06T01:31:02Z macbook kk: not started: this run will update k002-air. Cancel this update with `kk update --cancel 9a3e17c4b05d28f6e1a4c903`. Cancel the whole nightly run with `kk update --cancel 5f0c2a81d94be7130c6a77e2`
```

Otherwise the controller selects the job of the request. If its worker stopped, or if the latest job of
the target failed, the controller restarts that job with the same job ID, so
the job continues its recorded VM transaction. If the deadline of that
transaction passed before the new VM started, dom0 kept the old generation;
the restarted job then abandons the transaction, keeps its disks, and makes a
new attempt. Otherwise the controller starts a new job.
Each output line has the [event log form](#events-and-log-files-with-kk-log),
and its time comes from the controller clock.
The first line names the controller and the target, and gives the
commands to follow and to stop the job, for example:

```text
2026-11-30T12:00:43Z k002-ops k001-air: failed update restarted. Ctrl-C or closing the terminal does not stop the job. Follow progress with `kk log -f k001-air`. Stop job before it changes k001-air with `kk update --cancel 041ccd154114f0e0c2e150bb`
```

The completion line of a job gives its duration, for example `took 12min`:
the time from the start, or the last restart, of the job to its end, with its
waits.

At its end, the job checks the updated machine with the
[checks of the nightly run](../doc/controller.md#checks-after-an-update). Each
problem is a `Warning:` line after the completion line. It does not change the
result of the update.

`kk update BOX-ROLE` retries a job after a failure without a second job. After
an uncertain SSH delivery, a new request names the job that runs.
To follow a job again after Ctrl-C, use `kk log -f BOX-ROLE`: it never
requests an update, also when the job ended. Use `kk update --cancel ID`, with
the job ID that the first line gives, to stop a job that you
requested by mistake, for example for the wrong machine. The ID selects the
job, so the command never stops another job. The stop is safe but
not instant: the job ends its current stage, for example the image build and
its tests, then stops before it changes the VM or the host. The command follows
the job until it stops. A job that already changes the VM, or resumes a recorded
VM operation, cannot stop; the command refuses and the job continues. A cancelled job leaves no unfinished operation.
The same command with the ID of a nightly run, or of one machine update of a
nightly run, stops that run or that update before it changes its machine.
`kk update` and `kk log` show these IDs. A cancelled run starts no further
machine update; a machine update that already changes its machine runs to its
end. See the [nightly coordinator](../doc/controller.md#nightly-coordinator). A `kk update` job of a runner that waits 15 minutes for a busy runner is cancelled the same way; see [runner checks](../klokast-ops/runbooks/07-codex-on-ops.md). For a runner, the update detaches each tmux client
after its final check, then saves, replaces and restores the idle workspace. The public checkout of each
controller must contain the `vm-image-update` command before the first request.
See [request authority](../doc/controller.md#vm-image-update-requests).

Use `kk update --list` to see the update and reboot jobs of the last 4 days,
newest first. The list includes the machine updates of the nightly runs and of
the update plans. Use `-n N` to see the `N` newest jobs, of any age. Each
controller keeps its manual jobs and the records of the last 10 runs of each
nightly run kind and box. Times are in UTC. `BY` is `manual`, `nightly` or
`plan` (`kk update --all`). A queued machine update has no start time yet.
Use the ID with `kk update --cancel ID`. Use `kk status TARGET` or
`kk log TARGET` to read the full error text of a job.

```text
ID                        MACHINE    START       TIME   BY       DURATION  STATUS
63176545f09350219288be8b  k002-air   2026-12-09  01:00  nightly  -         On-going: preparing and verifying the replacement image
9a3e17c4b05d28f6e1a4c903  k002-ops   2026-12-09  00:31  nightly  29min     Success
041ccd154114f0e0c2e150bb  k001-air   2026-12-08  12:00  manual   24min     Failed: image build failed: ...
5f0c2a81d94be7130c6a77e2  k001-ops   2026-12-07  16:08  plan     5min      Cancelled: cancelled on request before k001-ops changed
c19e5d2a7b4f08e63a91d0b5  k001-air   -           -      plan     -         Skipped: the run ended before this update started
```

When a controller does not answer, the command shows the jobs of the other
controllers, names the controller and its error, and exits with status 1.

Use `kk update --all` to update every declared machine. The command starts
an [update plan](../doc/architecture.md#update-plans) on the platform owner,
then prints the events of all controllers until no part of the plan runs, for
example:

```text
2026-11-30T16:08:01Z k002-ops platform: started update plan a64bd806e947a604e7bd47c0. Ctrl-C or closing the terminal does not stop the task. Follow progress with `kk log -f`
2026-11-30T16:08:22Z k001-ops k001: started the owner run of update plan a64bd806e947a604e7bd47c0, which updates the VMs; run log /var/lib/klokast/ops-nightly/20261130T160822.104512Z-owner-k001.log
2026-11-30T16:08:22Z k001-ops k001-vpn-egress: update started
```

The controllers run the plan: Ctrl-C or a closed terminal stops only the display.

- The owner of each box updates its VMs at the same time as the other owners,
  in the order of the nightly run (`vpn-egress`, `air`).
  The services of all boxes can stop at the same time.
- Then, one box at a time, the guardian of each box replaces its router and
  its ops VM and updates its dom0. The guardian waits until the owner run of
  the box ended. If that owner run failed, the router, the ops VM and the dom0
  of that box stay unchanged.

Each update replaces a machine only when its image or its configuration
changed, and a dom0 update with a new image reboots its box. A busy runner and
the dom0 of its box are skipped. Follow a plan that runs, or read the events of a plan that ended,
with `kk log -f` or `kk log`. While a plan runs, `kk update --all` joins it;
after the plan ended, it starts a new plan. The command first prints the
nightly runs that run now; each run of the plan waits until the nightly run of
its controller ended. When an update fails before its
new VM starts, the run abandons the attempt and the old VM continues; the next
plan starts a new attempt. See the
[nightly coordinator](../doc/controller.md#nightly-coordinator). Another failed
update reports its resume command in the events and in `kk status`.

Use `kk status` to list the machines. The controller target check remains
the authority for each request: it refuses a machine that the Instance does not
declare and a box that the controller does not own or guard.

Each runner keeps its own workspace. An application with a primary box must supply its own client command,
for example `kk app APPLICATION promote BOX`. See
[request authority](../doc/controller.md#request-interfaces).

Use `kk status` for a read-only summary. The report starts with Machines,
then Credentials, Applications, Controllers and Runners.
Use `kk status SECTION` to show only one of these sections, for example
`kk status machines`. SECTION is `machines`, `credentials`, `applications`,
`controllers` or `runners`. The command reads only the state that the section
shows, and its Help and Summary contain only the items of that section. A
section that reads the controllers also names the cause of each unreachable
controller. An Instance application cannot have the name of a section: the
command refuses it.
Applications shows one column per declared box, from Instance placement.
`present` identifies an active placement; `passive` identifies a standby in an
active-passive placement. Other boxes show `absent`. These are declarations,
not live health checks. Each application shows its Instance name, which
`kk status NAME` and `kk app` take. Machines names each VM that runs
on a dom0 but that the Platform does not declare. An application that the
Instance does not declare shows only in this list. COMMAND names the MacBook command,
`kk app NAME`, of a present application that supplies a client; otherwise it is `-`.
Credentials shows each reachable controller's checks, as in
`kk setup --controller BOX-ops --check`: `present`, `missing` for a required
credential, or `absent` for an optional one. Every controller shows every row;
the detail tells when an optional credential is not needed on that box.
Controllers shows, for each declared controller, its guard state and the boxes
that it guards (GUARDS). Each controller owns its own box. The platform owner
shows `platform owner`. A controller whose guard calculates another authority
than your Instance checkout needs attention: fast-forward its Instance
checkout.
Runners shows each runner, if its `main` workspace is present, its attached
clients, its running work and the operation that closed it. A failed or
interrupted update job, a failed nightly run and a failed nightly
[role health check](../doc/platform-updates.md#role-health-checks) need attention. A
nightly run that started outside its
[maintenance window](../doc/architecture.md#schedule-and-locks), or that ended
after it, gives a warning. Help contains
resume commands and failed run log paths. Summary lists each item that needs
attention, just before the report time footer. All times are UTC.

The machines are each dom0 and each declared VM of the `kk update` roles.
Machines with a common image profile form one group, with a blank line before
each group. Groups sort by their lowest reported package count, in ascending
order. Groups with no reported count come last. Within a group, machines sort
by role and then by target name. For each machine the platform owner reads
the Alpine release and the explicit package count.
This count includes installed packages named in `/etc/apk/world`, plus
Tailscale and the harness of a runner when installed outside APK. Dependencies are
excluded unless they are also explicit packages. Upstream tool versions come
from their version commands. The summary and target details use the same list.
UPDATED shows the time of the last accepted update of the machine, whatever
started it, from the [update history](../doc/platform-updates.md#update-history)
that its dom0 keeps. BY shows what started it: `nightly` (the nightly job,
also when a person starts that job), `plan` (`kk update --all`) or `manual`
(`kk update` or a Platform command such as `platform-update`). It shows `-`
for an update recorded before 2026-12-16. A VM without a history entry shows
the time at which its root was written.
LAST RUN shows the start of the latest update run of the machine, which can
have failed or changed nothing: the newest `kk update` or `kk reboot` job, or
the newest update of the machine in a
[nightly run](../doc/controller.md#nightly-coordinator), whichever started
last. The controller that runs the work keeps the record: the guardian for the
ops VM, the router and the dom0, the owner for the other machines. STATUS shows the result
of that run: `update complete`, `update running`, `update waiting`,
`update cancelled`, `update skipped:`, `update interrupted` or
`update failed:` with the message, or `no update run recorded`. It shows
`update record not read` when the controller with the record did not answer.
A machine that is not reachable shows its state first, for example
`unreachable; update complete`. The command does not contact an appliance that
is declared stopped.

Use `kk status TARGET` for the details of one machine or one application. For
a machine it shows the time of the last update, the time at which the image
was built, the time of the last boot, its 10 newest recorded updates with the
changed packages and configuration, the latest update job with the recorded
time of each check and stage, and each explicit package with its version and
the time at which the distribution built that version. An upstream tool has
an unknown build time when its version command does not supply one. The Platform records
no update time and no package list for an application; the command shows its
declared state and if it supplies a client. For each stopped operation it prints the command that resumes
it. Some roles also have a Health section with checks that apply only to that
role, for example the [VPN gateway health](../doc/vpn-egress.md#health-report)
of `BOX-vpn-egress`, the [runner health](../doc/airunner.md#health-report) of
each runner, the [CPU temperature](../doc/platform-updates.md#role-health-checks)
of each dom0 and the [connector VM health](../doc/connector-lifecycle.md#vm-build-and-retirement) of
a connector VM such as `BOX-exit` or `BOX-print`. A connector VM has no login: its
status shows the declared state, the Health section and the packages of the
[image build record](../doc/platform-updates.md#connector-vm-image-lifecycle).
A health check only reports; it never stops a VM. Each check is `OK`, `WARNING`, `FAILED` or `SKIPPED`; a
failed check needs attention. The exit status is `0` when no item needs attention and `1` when an item
needs attention or a source cannot be read. The update jobs come from
`vm-image-update list` on each controller: the latest job of each target.

Use `kk boots` to show when the machines started, or `kk boots MACHINE...` for
selected machines, for example `kk boots k001-dom0 k002-router`. Without a
machine it shows the newest 3 boots of each machine. With machines it shows all
recorded boots that the dom0 returns. STARTED is the time of the boot. ENDED is
`running`, the time of a clean stop, `NO STOP RECORD` for a dom0 that stopped
without one, or `-` when it is not known, which is always so for a VM. DETAIL
names the update or reboot operation that explains the boot, when one does.
`not recorded yet` marks a current boot that the next nightly check records.
The [boot history](../doc/platform-updates.md#boot-history) tells what each
record proves. The exit status is `1` when a source cannot be read.

Use `kk powercuts` to list the power cuts of each box, oldest first, or
`kk powercuts BOX...` for selected boxes. A power cut is a dom0 boot without a
clean stop; a crash or a forced reset gives the same record. The list omits
a boot whose next boot records the same update operation: that is the
[watchdog return](../doc/dom0-updates.md#trial-guard) of a dom0 update candidate. The times are in
the local time of the box: the first zone that `/usr/share/zoneinfo/zone.tab`
lists for the declared `country` of the box. DAY is the day of the start.
START is the last time when the box was known to run, from the `ntpd` alive
note of about every 11 minutes, so the cut began up to about 11 minutes later.
END is the start of the next boot. DURATION is END minus START, the longest
possible duration. START and DURATION are `-` for a cut before the alive notes.
The exit status is `1` when a source cannot be read.

Use `kk vpn list` when the connection through the VPN gateway is broken. It
tests all servers of the gateway at the same time, shows the latencies and asks
for the number of the server to use. Enter only cancels. The automatic
selection continues: when the selected server fails, the gateway uses the next
server that works. Name the box with `--box BOX` when more than one box has a
gateway. See the [manual relay selection](../doc/vpn-egress.md#manual-relay-selection).
The exit status is `1` when the selected server fails its test or the gateway
has no server list.

`kk air NAME` opens the workspace of a runner through Mosh and tmux. `kk air add`
and `kk air remove` create and delete a runner with its access; see the
[runner commands](../doc/airunner.md#runner-commands). Each runner keeps its own discussions.
See [native runner operations](../klokast-ops/runbooks/07-codex-on-ops.md)
for commands, prerequisites and recovery limits.
These maintenance commands use the existing [development controller authority](../doc/platform-syscalls.md).
They do not implement production release admission. Help needs no Instance.

## Events and log files with `kk log`

Each controller records one line in its event log for each event of the work
that it runs: the start of an update plan, the start and the end of each owner
run and guardian run, the start, each stage and the result of each machine
update and of each `kk update` or `kk reboot` job, and the start of each step
that an owner run does after its updates: the removal of the unused images,
each relay check and health check, and the log retention. A controller serves only
its own event log. `kk log` reads the event logs of all controllers and merges
them on the MacBook in time order.

Each line has the syslog form `TIME HOST SUBJECT: MESSAGE`. `TIME` is an
RFC 3339 UTC time. `HOST` is the machine that recorded the line: the controller
that ran the work, or the MacBook for the lines of `kk` itself (subject `kk`).
`SUBJECT` is `platform`, a box or a machine. The guardian runs and the
`BOX-ops`, `BOX-router` and `BOX-dom0` jobs run on the guardian of the box, so
the guardian records their events.

```sh
kk log                      # the last 50 events of all boxes
kk log k002                 # the last events of k002 and of its machines
kk log k002-dom0 -n 200     # the last 200 events of one machine
kk log -f                   # the last 10 events, then each new event until Ctrl-C
kk log -f k001-air          # follow one machine
kk log --all                # save all events in one file on the MacBook
```

Like `tail -f` and `journalctl -f`, `kk log -f` prints the new lines until you
press Ctrl-C. It reads the controllers every 15 seconds and never starts or
changes work. When a controller does not answer, for example during the dom0
update of its box, `kk log -f` says so and retries. While a `kk update` job runs
a playbook, `kk log -f` prints its stage and current task when they change, at
most once a minute, for example
`k002-ops: Configuring the replacement k002-ops: ops-controller : Clone missing public infra repositories`.
When they do not change for 5 minutes, it prints them again with the time in
the stage and in the task, like `kk update`. When no job runs a playbook and no
new event comes for 5 minutes, it prints a line that names the controllers that
answer, for example
`2026-12-02T15:34:45Z macbook kk: no new event for 5 min; k001-ops, k002-ops answer. Waiting.`
An error ends `kk log -f` with a `kk log:` message, so a quiet terminal without
such a message is still reading. `kk log --all` writes
`klokast-events-<UTC-time>.log` in `~/Downloads/klokast-logs` by default, or in
`--to DIRECTORY`, and does not replace an existing file. Because the events are
private Platform state, `--all` runs only on the operator MacBook. Each
controller keeps its event log in `/var/lib/klokast/ops-nightly/events.log`;
an ops VM replacement keeps it. When the file reaches 4 MiB, the controller
renames it to `events.log.1` and starts a new file.

### Log files

`kk log files` shows the log files of all machines: for each machine the number of
files, the size, the expired files, the unregistered files and the large files.
Then it shows the largest groups and the operations journal of each
controller. The controllers apply the
[log retention policy](../ansible/ansible.md#log-retention); `kk` holds no rule.
Each controller reports its own files. The owner of each box reports its dom0
and its other VMs. The exit status is `1` when an item needs attention.

```sh
kk log files                             # report
kk log files k002-ops --expired          # files of one machine
kk log clean                             # plan: the files that expire
kk log clean --apply                     # delete them now
kk log view k001-dom0 /var/log/messages  # read one file in vi -R
kk log get k002-ops /var/lib/klokast/ops-nightly/20261116T190000.000000Z-owner-k002.log
```

`MACHINE` is a name from the report, for example `k001-ops` or `k002-router`.
`PATH` is an exact path from `kk log files MACHINE`; the controller refuses any other
file. `get` writes to `~/Downloads/klokast-logs/MACHINE/` by default and does
not replace an existing file; use `--to DIRECTORY` to select another directory.
`view` deletes its temporary copy when `vi` stops. Because file contents are
private Platform state, `view` and `get` run only on the operator MacBook.
The nightly run applies the same deletions; `clean --apply` does not have to
wait for it.

## Disposable machines

`kk vps` makes one amd64 Debian 13 machine at a cloud provider, for work that
must not run on a box or on the MacBook, and deletes it after the work. Its first
use is the build of the [bootstrap ISO](../doc/platform-deploy.md#bootstrap-iso).
It needs no Instance. It needs Terraform:

```sh
brew install hashicorp/tap/terraform
kk vps create build --provider hetzner
kk vps ssh build
kk vps delete build
```

- `create` shows the machine, asks for a confirmation and for the API token of the
  provider or your [fingerprint](#touch-id), makes the machine, waits until it accepts SSH, then installs the
  packages of the ISO build. The default is the cheapest amd64 machine: `cx23` in
  Helsinki (`hel1`) at Hetzner, `vc2-1c-1gb` in Seoul (`icn`) at Vultr.
  `--location CODE` selects another location, and `--size CODE` another size, for
  example when the provider has no free machine of that size. `kk vps --help`
  lists the providers and their location codes. A size must be amd64.
- `delete` removes the machine, its firewall and its SSH key at the provider, then
  the local files. **The provider charges for a machine until you delete it**, also
  after a failed `create`: the error names the command that deletes it.
- `list` shows the machines that this MacBook made. The console of the provider
  shows all of them; their names start with `klokast-`.
- After `create`, `kk` shows the `scp` command that copies a file from the machine.

The rules of these machines:

- Put no credential and no Platform data on a machine: its provider can read all
  of it. It is not in the Tailnet.
- `kk` gives the API token to Terraform in the environment, and stores it only
  when you run [`kk vps token`](#touch-id). At Hetzner, use a separate project, so
  that the token controls only disposable machines. A Vultr key controls the
  full account: permit only the public IP address of the MacBook, and delete the
  key at Vultr when you do not need it.
- The only open port is SSH, from any address, because the public address of the
  MacBook can change during the work. The machine accepts only the new key of this
  MacBook, no password, and only the values of the
  [cryptographic policy](../doc/cryptography.md).
- `kk` makes the SSH host key of the machine on the MacBook, and gives it to the
  machine at its first boot. Thus the first connection cannot reach another
  machine without an error.
- `~/.local/state/klokast/vps/NAME`, for the owner only, holds the keys and the
  Terraform state. Without the state, delete the machine in the console of the
  provider.

The Terraform configuration is in [`terraform/`](terraform/), one directory for
each provider. `.terraform.lock.hcl` pins the provider program with its checksums,
and `kk` refuses another one. To change a version, edit `main.tf` and
delete the lock file, then run
`terraform providers lock -platform=darwin_arm64 -platform=darwin_amd64 -platform=linux_amd64`
in that directory.

### Touch ID

`kk` asks for the API token at each `create` and `delete`. To use your fingerprint
instead, paste the token one time:

```sh
kk vps token hetzner
kk vps token vultr
```

- The command asks for your fingerprint once, to prove that the protection works,
  then saves the encrypted token in `~/.local/state/klokast/vps-tokens`. It does
  not ask the provider whether the token is valid: `create` shows that.
- Only the Secure Enclave of this MacBook can decrypt the file, and only after a
  fingerprint. There is no password as a second way. A copy of the file is of no
  use on another computer.
- When you add or remove a fingerprint in macOS, the saved token becomes useless.
  Thus a person who knows only your macOS password cannot add a fingerprint and
  use the token. Run the command again to save the token again, also when the
  provider gives you a new token.
- `kk vps token hetzner --delete` deletes the saved token; `kk` then asks for it at
  each use, for example while the MacBook is closed and has no fingerprint reader.
- This does not stop a program that already runs as you on the MacBook: it can
  read the token while Terraform uses it, or change `kk`.

[`touch_id_secret.swift`](lib/touch_id_secret.swift) does this with the Apple
libraries only. `kk` builds it at each use. It needs macOS 26 and the Apple Command
Line Tools (`xcode-select --install`). The Passwords application cannot do this: it
gives no password to a command-line program.

## Other MacBook tools

- `bin/kk doctor [--install]` checks prerequisites and can install supported
  missing Python dependencies. Mac scripts use the Bash supplied by macOS.
- `bin/prepare-private-instance-worktree` clones the private Instance with
  ordinary Git. `bin/publish-private-instance` validates and optionally publishes edits.
- `bin/install-tailscale-oauth` installs independent root-only Tailscale OAuth files on their owning controller.
- From Mac/client machines, use OpenSSH (`ssh`, `rsync -e ssh`) for Tailnet SSH
  paths. Do not use `tailscale ssh` as an rsync remote shell; rsync passes OpenSSH
  flags such as `-l`. Wrappers can use `tailscale status` to discover the active Tailnet IP.

## Controller credentials

Each controller holds its own provider and Git credentials. The guardian run
stops when the Tailnet credentials of its controller fail their check. Use
`kk setup --controller BOX-ops --check` to show the report of one controller.
The read-only `controller-credentials status` command on that controller
makes the report; it shows no secret.

Use `kk setup --controller BOX-ops` to install the missing items. For each
item, the command shows the provider page and the exact settings, and then
reads the values at hidden prompts. For each Tailscale client, paste only the
client secret; the command reads the client ID from it. You do not need to
save the client secrets.

| Item | Procedure | What the command does |
| --- | --- | --- |
| Tailscale policy and devices clients | [Tailscale credentials](../klokast-ops/runbooks/40-tailscale-wrapper-setup-policy.md) | Writes two temporary `0600` files and runs `install-tailscale-oauth`. |
| GitHub public metadata token | [GitHub metadata](runbooks/27-github-metadata.md) | Runs `install-github-metadata-token`. |
| Instance read and write keys | [Instance Git access](../doc/platform-syscalls.md#development-instance-git-access) | Shows the public key. With your consent, it adds the key with the GitHub CLI; otherwise it opens the GitHub page. It runs the controller Instance Git steps. |

Create new provider clients and tokens for each controller. Do not reuse
the credentials of another controller. The command runs only on the operator
MacBook, because the secrets pass through it.

## Nightly time

Use `kk setup --update-time 04:30` to save the daily UTC time. The next run of
each guardian replaces its controller with the new schedule.
Use `kk status --update-time` to show the saved time. Both require an existing
Instance selection. See [the Instance contract](../doc/klokast-instance-specification.md#nightly-update-time).
This setup option does not install MacBook software or accept a repository URL.
