# Ops Controller

`<box>-ops` is the optional in-Platform infrastructure controller VM. It moves
trusted infrastructure automation and private state into the Platform TCB. It
supports a Codex/OpenAI runner container. Controller
private state is not mounted into the container, but the runner remains a
persistent Control TCB authority because it can connect as `smith`. The target
architecture supports this `<box>-ops-airunner` container as a steady-state
placement.

## Provision

Prerequisites:

- the selected box already has dom0, router, and the Alpine VM template;
- the current controller has root-only OAuth material in
  `/etc/klokast/tailscale-policy.env` and
  `/etc/klokast/tailscale-devices.env`;
- Tailnet policy allows `tag:ops` to reach `tag:ops` as `smith`.

Run from the current controller:

```sh
ansible/bin/provision-ops-vm --box boxa
```

The controller clones the public `klokast/klokast-box` repository over HTTPS.
It does not hold a GitHub credential and never authors source commits.
Write-enabled repository identities belong only to approved airunners.

The role then clones or fast-forwards the repo on `<box>-ops`:

```text
/home/smith/src/klokast/klokast-box
```

Each controller generates its own Instance read key and clones the private
Instance from GitHub. The operator installs separate OAuth credentials on
each controller. See [controller setup](../../doc/platform-deploy.md#independent-controller-setup).

## Update the public checkout

Run this for each controller. The
[Git rules](../../doc/git.md#controller-checkouts) tell when an agent must
do this update.

```sh
tailscale ssh smith@boxa-ops \
  'cd ~/src/klokast/klokast-box && ansible/bin/controller-checkout-update'
```

The command fetches `main` as a
[public download](../../doc/vpn-egress.md#controller-public-downloads): a declared VPN
client fetches through its same-box gateway only. It then
fast-forwards the checkout and prints the previous commit, the new commit and
the path it used. A checkout with local changes, on another branch, or with a
diverged history stays unchanged and the command fails. It also fails on a
controller that is not configured, for example the new ops VM of a replacement
that has not finished. That replacement sets the checkout to its frozen commit
and can move it only forward, so a newer checkout stops its resume.
It also fails while a VM update or provisioning operation holds the
installation lock, because that operation runs code from the checkout.

A controller checkout older than this command does not contain it. Update
such a checkout once with `git pull --ff-only`. If its direct path to GitHub
times out, use
`ansible/bin/platform-vpn-egress with-proxy --box boxa -- git pull --ff-only`.


## Controller authority

Each box in Instance `controllers` has its own controller `<box>-ops`. Instance
alone selects the owner, the guardian and the platform owner of each box; the
[controller authority model](../../doc/architecture.md#controller) owns these
rules. Controllers keep independent keys, Tailscale identities, and provider
credentials. No secrets or controller history are copied between boxes.

Inspect the authority of a controller with:

```sh
/usr/local/sbin/klokast-controller-guard --status
```

To add, replace or remove a controller, follow
[independent controller setup](../../doc/platform-deploy.md#independent-controller-setup)
and [controller recovery](../../doc/platform-deploy.md#controller-recovery).

Steady-state Ansible access uses Tailscale SSH and Tailnet rules. Bootstrap
SSH private keys are generated locally and are not copied between controllers.

## Boundary

- `smith`: infrastructure authority, private state, SSH keys,
  Tailscale wrappers, Tailnet policy apply, Platform resource apply, builders,
  and dom0/router authority.
- `minion`: app install and verification account; it may read approved
  grants and call explicitly delegated app wrappers, but it must not read infra
  credentials, private registries, or mutate infrastructure.

Approved app grants live under `/var/lib/klokast/approved-state/apps/`.
They are written by `smith` after `platform-resources apply` and read
by `minion` during app installation.

The same-host user split is a convenience boundary. Public app code and app
agents must still run without TCB credentials or inside separate disposable
sandboxes.

## AI Runner

Legacy `<box>-ops-airunner` containers are approved Codex/OpenAI runners
during migration to `<box>-air`. Replace an in-Platform runner blue-green:

```sh
ansible/bin/converge-ops-airunner --box boxb --instance candidate
# Verify Mosh from the Mac to boxb-ops-airunner-candidate.
ansible/bin/converge-ops-airunner \
  --box boxb --instance canonical --require-candidate-ready
# Verify Mosh from the Mac to boxb-ops-airunner.
ansible/bin/retire-ops-airunner-candidate --box boxb
```

The container and Tailnet names follow `<box>-<vm>-<container>`:
`boxb-ops-airunner` and `boxb-ops-airunner-candidate`. Runtime services are
`airunner` and `airunner-candidate`; Platform state and image namespaces remain
under `/var/lib/klokast/` and `localhost/klokast/`.

The Debian image includes Codex, Git, Mosh, tmux, Vim, jq, ShellCheck, ripgrep,
and a basic native build toolchain. Interactive `agent` shells automatically
attach tmux session `main` in `/home/agent/src/klokast/klokast-box`.
The repository, GitHub deploy key, Codex authentication, configuration, and
sessions live in the persistent `/home/agent` host bind mount, not in the
image. Convergence creates the airunner-owned GitHub key and clones the
repository when absent, but never updates, resets, or replaces an existing
checkout. A new key must be registered as a write-enabled
`klokast/klokast-box` deploy key before convergence can continue.

The runner uses the `agent` account and must not mount `/home/smith`,
`/etc/klokast`, `/var/lib/klokast`, controller deploy keys, private registries,
OAuth files, or broker state. Approve it for routine use only after Codex auth,
GitHub access, remote-terminal access to `smith@boxb-ops`, session archiving,
and negative secret-read checks pass. Keep the approved runner set small because
each runner is a persistent Control TCB authority. These checks verify secret
custody and accidental path exposure; they do not make the container
non-authoritative or provide a VM-strength compromise boundary. Candidate and
canonical instances temporarily share `/home/agent`; do not run concurrent
Codex or Git mutations during cutover.
The `neo` account is ephemeral recovery access; only `agent` state is
persistent. Tmux survives network interruption, not container replacement.
