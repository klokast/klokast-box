# AI runner

This document describes the mechanisms of the Platform AI runners, `<box>-air` and
`<box>-air-<slug>`.
The [architecture](architecture.md#box-air) owns its role, authority and trust
boundary. Operator commands are in the
[runner runbook](../klokast-ops/runbooks/07-codex-on-ops.md).

## Development only

The runner exists only in a development deployment; see
[Platform lifecycle](platform-lifecycle.md#development). Each step that creates
the runner or gives it access refuses outside development:

- the runner image: the `air-candidate` role reads the controllers with
  `platform-source controllers`;
- the Tailnet identity: `ts-authkey-mint` asks
  `klokast-controller-guard --require-development` before it mints a
  `tag:airunner` key;
- the network rules: the apply commands of `platform-resources`;
- the Tailnet policy: `platform-apply network`;
- the Git key: `ksa-air-git`.

## Runner names

A box can have several runners, for example for another project or another
harness. The first one is `<box>-air`. Each additional one is
`<box>-air-<slug>`: the slug is a label of the operator, 1 to 12 lowercase
letters and digits, and it selects nothing. The machine name is the name of
the Tailnet device, of the `kk` commands and of the Instance declaration. The
VM role and the Xen guest name are the part after the box: `air` or
`air-<slug>`. The code reads both parts with `runner()` of
`ansible/lib/vm_lifecycle_roles.py`; the image, storage and policy rules of
the role `air` apply to each runner.

Each additional runner has a declared `number` from 2 to 9; `<box>-air` has
the implicit number 1. The number N gives the fixed addresses and the router
port: `192.168.175.(10+N)`, `fd09:bc4e:6b1a:175::1N` and the Tailscale port
`41642+N`. `kk air add` selects the lowest free number of the box.

## Runner commands

```text
kk air add NAME --harness HARNESS [--repo OWNER/NAME]... [--detach]
kk air remove NAME [--discard]
kk air list
kk air [NAME]
```

`kk air NAME` opens the [workspace](#workspace) of the runner. Without NAME it
opens the only declared runner; with several runners it lists the names and
stops. `kk air list` shows each runner, its closure and its running work.

`kk air add` gives the runner this access, and shows it before one
confirmation:

| Access | How the runner gets it |
| --- | --- |
| Tailnet with `tag:airunner`, thus a `smith` terminal on each controller | The owner of the box mints a one-use key for the first boot |
| Push to `klokast/klokast-box` | [`ksa-air-git`](#git-credentials) registers the public key of the runner |
| Push to each `--repo` | `kk connector repo grant` code, with the GitHub login of the operator |
| The provider of the harness | The operator logs in on the runner, one time |

Before any change it checks the name, the harness, the GitHub rights, the App
credential of the owner, and the RAM and disk space of the dom0
(`airunner check`). Then the platform owner publishes the declaration
(`platform-connector airunner-publish`), and the owner of the box starts the
[creation](platform-updates.md#vm-creation) as the update job of the runner.
If the job fails, `kk update NAME` starts it again. The confirmation of the
operator on the MacBook is the authorization. No runner holds an Instance
credential, so an agent cannot add a runner.

`kk air remove` reads the repositories with a key of the runner, and each
clone with a commit, a change or a stash that is not pushed. It stops when such
work exists or when the runner does not answer, unless `--discard`. The
operator types the runner name. Then it publishes the Instance without the
runner, deletes the deploy keys, and the owner of the box
[deletes the VM and its data](platform-updates.md#runner-removal). When the runner
did not answer, its list of repositories is missing: the command names the key
title to delete on GitHub. Run the same command again to finish an interrupted
removal. The Instance needs at least one runner, so the last one cannot go.

The MacBook records the SSH host key of a new runner from the Tailscale network
map with [`platform-known-hosts`](cryptography.md#ssh-host-keys), so the first
connection asks nothing. `add` and `remove` delete an older key of the name.

## Virtual machine

- Xen guest name `air` or `air-<slug>`; Alpine Linux; 2 vCPUs, 4096 MiB RAM, a
  50 GiB root LV and a separate 50 GiB data LV.
- Runs its [harness](#harness-catalog) directly as unprivileged `agent`. Preserve its
  numeric UID and GID and `/home/agent` during migration. `neo` provides
  maintenance and recovery; root password login is locked.
- Uses the `usr` bridge and the addresses of its [number](#runner-names). The
  resource compiler rejects workload allocations at these addresses. Its private
  IPv6 address carries only Tailscale UDP ([runner IPv6](architecture.md#runner-ipv6)).
- Uses exactly `tag:airunner` and a fresh single-use enrollment credential from
  the existing controller broker. Never transfer another runner's Tailscale state.

## Image

The runner uses the existing isolated Alpine builder with profile
`air-alpine-v1` and the harness that the Instance declares for the runner.
Image reuse binds the version and the artifact checksum of this harness. Images
contain no credentials or machine identity.

The runner is the test locus for unreviewed source. The image contains the
Alpine `ansible` and Python packages that the controller profile also
declares, from the same Alpine repositories. Run syntax checks and repository
tests here as `agent`. The image has no Node.js, npm, pip, C compiler, zsh, GNU
wget or container runtime: no runner workflow uses them. The profile check
refuses a runner profile that requests Podman. These tests use no inventory
secrets, controller state or network path to Platform hosts. A runner check
does not qualify a change: the controller can select a newer
`community.general` than the Alpine package.

The image contains `poppler-utils` to read PDF documents: Claude Code reads
PDF pages with `pdftoppm`, and Codex converts a PDF to text with `pdftotext`.
These tools parse untrusted documents as `agent`.

Claude Code comes from Anthropic's stable APK repository. The controller trusts
only the signing key pinned in `ansible/lib/claude_artifact.py` for that index;
native APK checks the package against it. The builder extracts only the binary
to `/opt/claude`, outside the Alpine package database.

The latest stable release of the harness is selected for every new image. A
release of another harness starts no build. CLI and native app-server packages follow the qualified image; retained
user installers cannot silently keep an older runtime selected. Build version
records are evidence, not desired-state pins. A candidate older than the
installed runtime or than a newly published stable release of its harness is
refused before shutdown. Retain all discussion, authentication and configuration state.
Local reconstruction uses native resume and retained files, independent of
cross-machine storage adapters.

### Harness catalog

A harness is the coding agent program of a runner. `ansible/lib/harness_catalog.py`
is the only list of the supported harnesses: `claude` (Claude Code) and `codex`
(Codex). For each one it names the controller module that gets and verifies
the release, the program and how it prints its version, the state in the
[retained home](#retained-home), the prompt history, and the setting that turns
the self-update off.

The image of a runner contains one harness: the one that the
[Instance](klokast-instance-specification.md) declares for it. The builder, the
image test, the runner checks and the boot read it from the release record
`/etc/klokast-NAME.json` in the image. Runners of one box with different
harnesses use different images.

A runner never changes its harness (`DEC-AIR-HARNESS-FIXED`), because each boot
deletes the state of a harness that the image does not contain. An update
refuses a declaration with another harness than the machine has. For another
harness, add another runner with `kk air add`.

Code that runs alone on dom0, in the image builder or in the guest repeats
these names; `ansible/tests/test_harness_catalog.py` compares them. To add a
harness: add its catalog entry and its release module, then follow the
failures of that test. The state folders come first: each boot deletes a home
entry that `AIR_HOME` and `AIR_HARNESS_HOME` do not name.

### Runner configuration

The runner is the pilot of the rule that a root is
[complete before its first boot](architecture.md#complete-before-boot-accepted-or-fenced).
The image contains the shell behavior (`/etc/bash/klokast-air.sh`), the tmux
settings, the MOTD, the Codex update setting, the workspace helper and its
modules, `air-update` and the controller resolver. The base gives the SSH
client policy and `air-update` (`AIR_BASE_FILES` in
`ansible/lib/vm_template_inputs.py`); the pinned [runner source](#runner-source)
gives the other files. The freeze writes them all into the image inputs, and a
new pin or a change to a base source builds a new image. Thus the shell hook and the
[closure](#runner-closure) gate exist from the first boot, also when a later
step fails. No command changes these files on a running root: change the source
and replace the root.

### Runner source

The runner setup has its own repository, `github.com/klokast/klokast-air`. The
Instance field `airunner-source` pins it as it pins a
[connector source](connector-lifecycle.md#reconstruction): an HTTPS repository, a full
commit ID, and an optional maintainer key. Without a key, only a development
deployment accepts the commit, and a runner exists only in development.

`kk air source --commit ID [--repository URL] [--key KEY]` changes the pin. The
platform owner fetches and verifies the commit (`platform-connector
runner-inspect`) and shows the repository, the commit and the key. Each pin
needs the confirmation of the operator. Then `platform-connector
runner-publish` publishes the Instance, and each controller makes its copy,
the bare Git repository `~/private/klokast/air/COMMIT.git`, before its Instance
checkout moves. A controller replacement retains it. The first pin needs
`--repository`; a later pin keeps the repository and the key unless the
command gives new ones.

The runner agent can push to the repository, but only the confirmed pin
selects a commit. The build reads the commit from the copy and never downloads;
without the copy it fails and names `platform-instance sync`.

`air.json` at the top of the commit lists the files of the image:
`{"schema_version": 1, "files": {TARGET: {"source": PATH, "mode": MODE}}}`.
The build refuses the whole file if one entry breaks these rules:

- `TARGET` starts with `etc/motd`, `etc/bash/`, `etc/tmux.conf`, `etc/codex/`,
  `usr/local/bin/klokast-air-` or `usr/local/lib/klokast-air/`
  (`AIR_RUNNER_TARGETS`), and is not a base file.
- `MODE` is `0644` or `0755`. Root owns each file.
- Each source is a regular UTF-8 file of the commit.

The runner setup thus cannot change the privileges, the network, the
controller access or the update path of the runner; the base owns them.

The base calls the runner setup through one interface, the command
`/usr/local/bin/klokast-air-workspace ACTION`, which writes JSON:

- The controller runs it as root, through `neo` and `doas`
  (`ansible/lib/air_maintenance.py`): `status`, `read-air`, `image-idle`,
  `image-begin`, `image-restore`, `complete` and `adopt`.
- `vm_control_probe.py` runs `status`; `kk air` runs `status` and `open`.
- The Claude Code hook that `air-candidate` renders runs `record --claude-hook`.

A runner commit must keep these actions and their JSON. Each pin thus selects
code that runs as root in the runner VM. The VM boundary limits it: its
output decides only the closure and restore of the runner itself.

The image also contains the runner firewall. The files that depend on Instance
values are the Git author, the DNS setting and, for Claude Code, its managed
settings with the controller permissions. The Git author is the
[Git user name](klokast-instance-specification.md) of the harness, with the
address `NAME@RUNNER`. It is a label: each process of `agent` can change it, so
it is no proof of the author. Before the freeze, the controller renders them with
`74-air-candidate-render.yml` (role `air-candidate`), which uses the templates
of the `vm-dns` role. The finalizer writes them before the first boot;
`RUNNER_FILES` in `vm_infrastructure_personalize.py` is the exact list. After
boot, only checks run: they compare these files and the DNS source with the
frozen inputs. A change of these values changes the [configuration identity](platform-updates.md#configuration-identity),
so the next update replaces the root. `platform-vpn-egress configure` does not
change a runner.

## Network and enrollment

The Platform compiler derives network rules from Instance runner placement.
Existing managed firewall includes have reserved Platform ownership. Permit
DNS, web and Tailscale transport, operator SSH/Mosh, and controller maintenance.
New runner images contain the SSH client for Git access, but no OpenSSH server.
New guests enroll directly in Tailscale on their first networked boot. Image
construction and filesystem personalization stay networkless. First creation uses the
[common enrollment transport](architecture.md#guest-image-and-enrollment)
with the `ts-authkey-airunner` broker.

Normal boots and replacement images preserve this runner's Tailscale state and
do not enroll again. An uncertain enrollment result requires recovery of the
exact recorded attempt, not a new credential or OpenSSH fallback. See
[VM creation](platform-updates.md#vm-creation).

## Controller access in development

In development, the image-managed Claude Code settings allow
`tailscale ssh smith@<box>-ops` for each controller of the verified Instance
without a prompt. Codex has no equivalent rule. The `air-candidate` role reads
the controllers with `platform-source controllers`, which refuses outside
development. A production deployment has no runner.

Controller credentials and private state stay on `ops`. Instance Git
credentials stay on their owning controller. Runner-visible archives use a
local read-only copy. No AI service daemon is required.

<a id="runner-git-credentials"></a>

## Git credentials

Each runner generates and retains its own Ed25519 deploy key
`/home/agent/.ssh/github-klokast-codex`, owned by `agent`, with private-key mode
`0600`. The key has access to the public implementation repository only. The
runner home retains one other SSH key, the plan key of the
[copy of the journal](operations-journal.md#copy-of-the-journal), and no SSH
client settings. Images contain
no Git credentials. Same-runner replacement retains the key with the home
volume; a new runner generates a new key. No command copies keys between
runners.

A runner that develops a connector also has one `ecdsa-sha2-nistp384` key
for each connector repository, in
`/home/agent/.ssh/klokast-connectors/OWNER/NAME`; see the
[exceptions](cryptography.md#exceptions). The
family admin creates the repository and grants the key with
`kk connector repo create` or `grant` on the MacBook, with their own GitHub
login: the runner gives only the public key, and GitHub has it as a
write-enabled deploy key titled `klokast runner NAME`, on that repository
only. A runner that misuses the key can change that connector repository, but
cannot deploy it: a deploy still needs `kk connector add` or `update` with the
exact commit and the family admin's
[trust confirmation](connectors.md#trust). `kk connector repo revoke` deletes
the deploy key, then the runner key; run it after each release. For a
compromised runner, delete each deploy key with that title on GitHub: the
runner's own list is not evidence. The agent sets the push URL and the SSH
command of its clone with
`klokast-dev/bin/runner-connector-key configure OWNER/NAME CLONE`; the command
offers only that key and that key type.

The active development controller registers the public key as a write-enabled
deploy key on `klokast/klokast-box` through the root-owned `ksa-air-git` command.
It checks validated Instance runner placement before registration. The command
has a fixed repository and never returns credentials. Its dedicated GitHub App
has only repository Administration write and Metadata read, installed only on
that public repository. The App credential is kept in the root-owned mode
`0600` file `/etc/klokast/secret-authority/air-git.json`, outside Git. The broker
uses PyGithub to mint short-lived installation tokens, limits mutation tokens
to the fixed repository, and revokes those tokens after use. Only public keys,
key IDs, fingerprints and results enter provisioning output and audit records.

The attacker in scope is a compromised runner or dependency. It can misuse
that runner's public-source write access, but must not receive the App key,
repository administration token, another runner's key, or Instance credentials.
Public source writes do not admit a production Platform release. The controller
is the credential trust boundary; development `smith` remains privileged.

`kk air add` checks the App capability before any change. After the first boot,
the creation deletes an older key of the runner name, bootstraps Git, registers
the new key, and checks a dry-run push as `agent`. A failure stops the creation.
Repeated registration preserves the same key.

[Removal](platform-updates.md#runner-removal) revokes the managed deploy key
first. The broker can revoke by runner name while that VM is offline or absent
from Instance. For compromise, revoke first, fence the runner through the existing
VM lifecycle, and rebuild with a new key. Removing the App installation does
not revoke its deploy keys; revoke those explicitly at GitHub if the controller
is unavailable. Same-controller replacement preserves the App credential.
A new controller requires the installation of its own App credential;
do not copy credentials between controllers. Nobody keeps a copy of a private
key: the controller file is the only one. To recover a lost controller, delete
its key in the App settings, generate a new key and install it; the old key is
unknown after a loss, so it must not stay valid. Setup and recovery commands are in the
[runner Git runbook](../klokast-dev/runbooks/26-air-github-app.md).

## Workspace

Each runner has its own `agent` tmux workspace and its own
discussions on its retained home. No command moves a discussion or a workspace
to another runner, and no runner trusts data from another runner. `kk air`
refuses a [closed](#runner-closure) runner and names the operation that closed
it. An image replacement saves the workspace of its runner and restores it on the
same runner. After an [unplanned stop](#unplanned-stop), the first login
restores it.

### Health report

`airunner health --name NAME` prints the checks of `kk status NAME`. It is
read-only and takes no lock. It reads the workspace status through the runner
maintenance command (readiness, closure, tmux sessions, agent work) and the
Tailnet identity from the Tailscale API. As `neo` on the runner, it reads the
use of `/` and `/srv/retained` (a warning at 85%) and sends one request at a
time to the GitHub API `/rate_limit` endpoint and Google `generate_204`. These
requests take the path of the agent tools: the
[router redirection](vpn-egress.md#router-redirection) through the same-box
gateway when the box has an installed gateway, else the direct router path.

### Runner closure

Only an operation that stops the runner closes it: a runner replacement or a
dom0 update. The controller with that authority runs it under the existing VM
operation lock: the owner of the box for a runner replacement, the guardian for
a dom0 update. Its final activity check, under the runner's workspace lock, writes the
closure: the operation ID and its owner, `air` or `dom0`. The closure refuses
new connections. It survives root replacement on retained storage and does not
expire. The operation removes it when it ends, and restores the saved
workspace. The dom0 journals decide when a closure has ended: before a new
runner replacement or dom0 update starts, the controller removes a closure of
the same owner when that journal has no pending operation on the box. A
closure of the other owner stays until its own operation resumes. Nothing
reserves a runner before that final check. When a candidate is
[fenced](platform-updates.md#common-vm-replacement), its closure stays on
retained storage. The next accepted root restores the workspace that the
closing operation saved and removes the closure.

<a id="runner-activity"></a>

### Activity check

Manual and nightly replacement use the same job and the same live activity
check. A `kk update` job waits 15 minutes for a busy runner. A nightly job waits
until the [guardian run](controller.md#jobs-of-the-owner-run) of the box starts.
The check waits
only for running agents, because replacement ends every other process. These
block replacement: a Codex turn or background terminal, a Claude Code client
that is not idle, and agent work outside a turn. An attached tmux client does
not block. The final check writes the [closure](#runner-closure), which refuses
a new connection, and then detaches each client with a message that names
`kk status`. Agent work outside a turn is a process that a Claude Code client
started and that still runs, for example a background Bash command, or a Codex
process without an open native thread, for example `codex exec`. Native
idle-thread and background-terminal checks distinguish idle Codex clients from
running work. Shells, editors, other programs, Claude Code's own supervisor,
PTY and spare hosts, idle tmux servers and the probe itself do not block. Each
Claude Code client's own PID record, bound to the process start time, reports
its session, its status and the background job of a parked conversation; a
missing or reused record blocks. Claude Code writes the status after the first
turn, so a client without a status blocks only when it has a conversation: a
transcript with a user message. A client with status `waiting` blocks only
when its transcript has a user or assistant message from its start time or
later. A turn writes its user message first. Without such a message, the client
waits on a dialog before its first turn, for example "Resume this
conversation?" for a long conversation after a [workspace
restore](#workspace-checkpoint). That dialog sends no request. The checkpoint
closes the client, and the restore opens the dialog again.

Replacement can proceed as soon as the live checks report idle. Recent use does
not impose a delay. Before a stop, recheck activity on the target runner under
its workspace lock and save its workspace on retained storage. Updating an idle
runner can briefly make that runner unavailable. A healthy spare runner is not
required; another box, router or VPN cannot block this replacement. The target
still requires its own verified image, identity, retained storage, network and
recovery checks. This protects operator work from accidental concurrent
maintenance; it is not a boundary against controller root or a malicious
runner account.

Nightly execution skips an air guest that the activity check reports busy.
Check before preparation and again before shutdown. Never interrupt a turn to
permit replacement. Manual requests use the same checks through the active
controller.

### Workspace checkpoint

Same-machine replacement saves the tmux workspace, closes the idle Claude Code
panes and restarts each one with native `claude --resume`. A pane that shows
the agent view after its conversation moved to the background resumes that
parked conversation. A client without a conversation, for example on the
session picker, closes, and its pane restores as a shell. A pane with another
program also restores as a shell; a shell pane outside the retained home
restores in the home. The checkpoint closes the tmux panes first, then stops the
idle background sessions with `claude daemon stop --any` and records their IDs,
then ends idle Claude Code clients outside tmux. Replacement does not restart
these clients; their transcripts stay on the retained disk, `claude agents`
lists the stopped background sessions and `claude --resume` opens them.

The local tmux workspace is saved on retained storage and restored after
replacement and reboot verification. AIR replacements with local workspace
checkpoints verify tmux restoration before accepting the new generation. The
check compares the windows and, for each pane, its position, size, directory
and discussion. It does not compare the layout text: tmux 3.8 reports a layout
that tmux 3.7 saved in a different format. The restore receipt records the
boot that wrote it; a new root, for example after a fence, ignores the receipt
of another boot and starts the restore again. An
interrupted restore keeps the VM operation pending and the
[runner closed](#runner-closure). Resume that exact VM operation. If the closure
has no checkpoint, the runner cannot recreate it. Completion then releases the
runner and records `workspace: not restored: checkpoint missing` in the job
result, the job reason and the log. Native histories stay on the retained disk;
reopen them with `codex resume` or `claude --resume`. Scheduled AIR work skips
a closed runner and cannot retire its recovery generation. The MacBook and
runner update clients use the same controller transaction; see
[runner commands](../klokast-ops/runbooks/07-codex-on-ops.md#air-image-updates).

### Unplanned stop

A power cut, a crash or a stop outside a controller operation makes no
checkpoint. For this case, each boot keeps a live record of its workspace in
`~/.local/state/klokast/handoffs/live/BOOT_ID.json`. The record has the
checkpoint format. Events write it as `agent`; no process runs between them:

- The tmux hooks of `/etc/tmux.conf` write it when a session, window or pane
  starts, ends, moves, or changes its name or layout.
- The `SessionStart` and `SessionEnd` hooks of the Claude Code managed settings
  write it when a conversation starts, resumes, clears or ends. A start gives
  the session of its pane before the client writes its PID record. An end by
  the user removes the session; an end by a signal (`other`) changes nothing.
- A Codex discussion is recorded only at a tmux event, because Codex has no
  session hook.

A hook writes nothing when it succeeds, because tmux shows the output of a
hook in the pane and Claude Code adds it to the conversation. A failed tmux
hook shows its error text in the pane.

One writer at a time holds `live/.lock`. A workspace restore makes many tmux
events at once, so a tmux hook stops when another tmux hook waits for the lock
(`live/.waiting`): that writer takes its inventory after the event. A Claude
Code hook always waits, because only its input names its session.

The record does not change while the closure of a planned checkpoint holds the
workspace in the same boot, or while OpenRC runs the `shutdown` or `reboot`
runlevel. A planned checkpoint deletes the record of its boot.

At the first workspace open after the boot, `klokast-air-workspace open` turns
the record of each earlier boot into a save in
`workspaces/OPERATION/image.json` with `stop: unplanned`, then starts that
workspace with the [checkpoint](#workspace-checkpoint) restore. OPERATION is the
first 24 hexadecimal digits of the stopped boot ID. A Claude Code session
without a conversation, and a discussion that already runs, restore as a shell.
A failed start records `phase: failed`, prints the error with the session IDs
to open with `claude --resume` or `codex resume`, and leaves a plain shell. The
next login does not repeat it. A planned checkpoint also turns a record of an
earlier boot into such a save, so the next login restores it.

## Retained home

Replacement retains `/home/agent`, same-machine Tailscale state, and the runner
archive copy. Keep the archive bind read-only. The runner home keeps only
declared state: the work in `src`, the discussions and logins of its
[harness](#harness-catalog), the workspace saves, the runner Git key, the plan key, the connector repository keys and known hosts, the GitHub CLI
login, the controller contacts, the shell history and the terminal
descriptions. `AIR_HOME` and `AIR_HARNESS_HOME` in
`vm_infrastructure_storage.py` are the exact list. At
each boot, before any login, the storage service removes every other home entry
and follows no link. Thus a change to `~/.bashrc` or another home file does not
survive a reboot or a replacement. The shell, tmux and Git settings are
root-owned files in `/etc`; see [runner configuration](#runner-configuration)
to make a setting persistent. Preserve numeric account identities and leave `agent`
outside privileged groups. Reconstruct native tools and managed configuration
from the qualified image and frozen inputs.

The [common lifecycle](platform-updates.md#retained-controller-and-runner-state)
owns the retained data LV, its migration and root retirement.

## Migration from runner containers

Migration preserves runner-owned repositories, uncommitted work, sessions,
configuration, skills and the same operator's runner credentials. Stop source
writers before the final copy and validate SQLite databases and ownership before
destination use. Before destination writes, a failed cutover leaves or restores
the source. After destination writes, keep both copies and reconcile before
rollback. Retired container data and its service definition remain offline
rollback material. Controller placement and naming do not change with runner
migration.
