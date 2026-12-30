# Git rules

## Required invariant

- For any task that changes files, the task is not complete until every
  agent-authored change is committed and pushed to the upstream remote.
  Ignored files are exempt from this requirement and must remain untracked.
- "Committed" is not enough. The final state must not leave the current branch
  ahead of its upstream.
- Push immediately after each commit, then verify the branch is synchronized
  before sending the final answer.
- The final answer for a file-changing task must mention the pushed commit hash
  and any remaining uncommitted files that were not authored by the agent.

## Branch

- The project uses only the `main` branch. Work on the local branch `main`,
  which tracks `origin/main`. Do not create other branches or worktree
  branches. If a checkout is on another branch, move its commits to `main`
  by fast-forward before you push.

## Required command sequence

- Before you read the code for a design, a review or an answer, run
  `git pull --ff-only`. Other sessions push often.
- Before committing, run `git pull --ff-only` and `git status --short --branch`.
- Commit frequently.
- Stage only files authored or intentionally modified by the agent.
- Several sessions can share one checkout. Commit with
  `git commit -- PATH...`, so that you do not commit the staged files of
  another session. Do not unstage or reset their files.
- Run the full test suite on the commit in a clean clone, not only in the
  checkout: some tests read the tracked files, so a new file that is not
  added yet hides a failure. Run it before the push.
- After each commit, run `git push`.
- After pushing, run `git status --short --branch`; the branch must not show
  `[ahead N]`.
- Before ending the answer, all agent-authored changes must be committed and
  pushed.

## Controller checkouts

- A push changes the public checkout on a `<box>-ops` controller at its next
  nightly run or `kk update`: each one fast-forwards the checkout to upstream
  `main` at its start. Other controller commands, and the other `kk` commands
  that the MacBook sends to a controller, run the code in the checkout as it
  is. Thus do not push a change that refuses a record that a machine still
  has: the next run on that machine fails.
- If the task changes code or configuration that a controller runs, the task
  is not complete until the agent updates the checkout on each controller
  with `ansible/bin/controller-checkout-update`. See the
  [controller checkout update](../apps/ops/README.md#update-the-public-checkout).
  Do not give this step to the user.
- After the update, verify that the command reports the pushed commit for
  each controller.
- If a checkout has local changes or cannot fast-forward, stop. Do not reset
  or discard its content. Report the controller and the Git output.
- Do not update the checkout of a controller whose ops VM replacement is
  incomplete. Its resume sets that checkout. Update it after the replacement
  is accepted. Do not update a checkout while an operation runs from it; the
  command refuses while the installation lock is held.
- The final answer must name each controller checkout that is at the pushed
  commit and each one that is not, with the cause.

## Safety rules

- Force-adding files excluded by `.gitignore` is forbidden. Do not use
  `git add -f`, `git add --force`, or any other method to bypass ignore rules.
  Keep ignored files, including `.run/`, untracked.
- Delete unused or obsolete files when your changes make them irrelevant, for example after refactors or feature removals.
- Moving, renaming and restoring files is allowed.
- Revert files only when the change is yours or explicitly requested.
- Do not remove in-progress edits (changes not yet committed to git) that you didn't author. Commit only the files you touched.
- Ask user if you need additional tools or packages.
- Every change must be reflected in the Ansible playbooks.
- Quote any git paths containing brackets or parentheses (e.g., `src/app/[candidate]/**`) when staging or committing.
- Follow best practices, especially cybersecurity.
- Keep things simple: avoid high level code abstractions, prefer simple CLI tools, reduce the attack surface.
- Do not write custom implementations of authentication, cryptography, or other security-sensitive mechanisms.
- Do not use destructive git operations, e.g. `git reset --hard`, `rm`, `git checkout`/`git restore` to an older commit.
- Do not amend past commits.
- Do not edit `.env` environment variables
