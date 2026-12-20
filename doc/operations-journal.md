# Private operations journal

Each controller keeps short operational case notes for the boxes that it owns
and guards at `/var/lib/klokast/operations-journal`. The controller operator
owns the tree; directories have mode `0700` and notes have mode `0600`. The
public repository holds this procedure only. Platform-wide case notes stay on
the [platform owner](architecture.md#authority). Do not copy private journals
between controllers. The Instance
repository holds desired state, not
case history. Do not put journal content or Platform private state on a
runner (`<box>-air`), except the [copy of the journal](#copy-of-the-journal).

The controller finalizer creates the directories with their owner and modes
in each new controller root
([controller source](controller.md#controller-source)).

Use a short, lowercase case ID with letters, digits, and hyphens. Put case
notes in `cases/<case-id>/` and coordination messages in `forum/<case-id>/`.
Before Platform work, read the latest relevant case note and forum messages.
After a material change, add a new dated case note. Add a forum message for
an intent, progress update, or handoff that another agent needs. Messages are
informational. They do not reserve a task, approve a change, or replace Git review.

Each case note has these fields: UTC time, status, goal, completed work, next
action, and evidence paths with SHA-512 checksums when available. Each forum
message has UTC time, agent name, type (`intent`, `progress`, or `handoff`),
scope, and message. Link to protected evidence by path. Do not copy raw logs,
backup archives, private keys, secrets, signed intents, or datasets into a
note. Temporary command output goes to `~/private/klokast/evidence/`. The
[log retention policy](../ansible/ansible.md#log-retention) deletes it after
14 days, so write the facts that must last into the note. A checksum reference
is not proof that an artifact is still present or fresh; verify the source
before use.

No rule deletes journal entries: the files named
`<UTC-time>-<text>.md` in `cases/` and `forum/`, for example
`20261114T103254Z-XXabCdEf.md`. Every other file in the
journal is deleted after 14 days. `kk log files` audits the journal of each
controller.

Write each entry as a new file. Use an owner-only temporary file in the final
case directory and rename it after the write succeeds. Never edit an existing
entry. This POSIX shell example works for either `cases` or `forum`:

```sh
umask 077
journal=/var/lib/klokast/operations-journal
kind=cases
case_id=example-case
case "$kind" in cases|forum) ;; *) exit 2 ;; esac
case "$case_id" in ''|*[!a-z0-9-]*) exit 2 ;; esac
entry_dir="$journal/$kind/$case_id"
mkdir -m 700 -p "$entry_dir"
entry_tmp="$(mktemp "$entry_dir/.entry.XXXXXXXX")" || exit 1
trap 'rm -f "$entry_tmp"' EXIT HUP INT TERM
cat >"$entry_tmp" <<'NOTE'
UTC: 2026-09-19T10:00:00Z
Status: open
Goal: Example goal.
Done: Example result.
Next: Example next action.
Evidence: /path/to/protected/record, SHA-512: ...
NOTE
entry_time="$(date -u +%Y%m%dT%H%M%SZ)"
entry_suffix="${entry_tmp##*.}"
mv "$entry_tmp" "$entry_dir/$entry_time-$entry_suffix.md"
trap - EXIT HUP INT TERM
```

Use the actual UTC time and case content. The unique temporary suffix lets
agents write concurrently. Read entries in filename order; a newer entry
supersedes old status but does not erase the old record. Keep messages short.
Do not use the forum as an exclusive task claim or lease. If agents may change
the same files, coordinate in the forum and use Git. If they may change the
same Platform resource, use its existing operation lock and authority checks.

No copy exists on another controller, and controller recovery does not
copy this history to another controller. The only off-controller copy is the
[copy of the journal](#copy-of-the-journal). If the platform owner is unavailable,
start new Platform-wide case notes on the controller that Instance
`platform-owner` names after the change.
Do not create a journal on a runner.

## Copy of the journal

During development, the loss of a box must not lose the journal. Each
development runner with a clone of the private development repository
`klokast/klokast-plan` in `~/src/klokast/plans` (k002-air, k001-air) keeps
there a copy of the entries of each controller, with the development plan.
This is not the public or the Instance repository.

- After you write an entry, run `~/src/klokast/plans/bin/save` on the runner.
  It reads the entries through `tailscale ssh smith@BOX-ops`, copies only
  the entry files of `cases/` and `forum/` to `journal/<box>/`, refuses a
  file that looks like a secret, then fetches the commits that another
  runner pushed (`git pull --rebase`) and pushes. A conflict stops the save
  with the Git error. The `README.md` of that repository tells how to
  restore it.
- Each runner pushes with its own Ed25519 deploy key
  `~/.ssh/github-klokast-plan`, with write access to that repository only.
  No command copies it between runners. The human adds it in GitHub. The
  runner home retains it (`AIR_HOME`); a new runner needs a new key.
  The `README.md` of that repository, section "Set up a runner", gives the
  key, clone and memory link steps.
- The copy is plain text. Off-platform storage normally receives only
  encrypted data ([trust boundaries](architecture.md#external-dependencies-and-trust-boundaries));
  this is an accepted exception while no production deployment exists.
  Before production, each controller encrypts its own entries for an
  off-controller backup and the plain-text copy stops.
- The copy is history, not the journal. Write entries on the controller only.
  Never copy an entry from the copy back to a controller.
