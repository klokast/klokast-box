# Ops Controller

`<box>-ops` is the optional in-Platform infrastructure controller VM. It moves
trusted infrastructure automation and private state into the Platform TCB. No
runner runs on it: the runners are `<box>-air` VMs.

## Create

The guardian of the box creates the controller VM in the common VM
transaction:

```sh
ansible/bin/platform-update create --box boxa --role ops --image OPERATION_ID
```

See [VM creation](../../doc/platform-updates.md#vm-creation) for the image,
the enrollment and the checks. Prerequisites:

- the selected box already has dom0 and its accepted router;
- the guardian has root-only OAuth material in
  `/etc/klokast/secret-authority/tailscale-policy.env` for the key broker
  `ts-authkey-ops`;
- Tailnet policy allows `tag:ops` to reach `tag:ops` as `smith`.

The finalizer clones the frozen public `klokast/klokast-box` commit into
`/home/smith/src/klokast/klokast-box`; the controller fetches it over HTTPS.
It does not hold a GitHub credential for it and never authors source
commits. Write-enabled repository identities belong only to approved
airunners.

The finalizer of a created controller makes its own Instance read key and the
Instance checkout at the frozen commit. The operator registers that key and
installs separate OAuth credentials on each controller. See
[controller setup](../../doc/platform-deploy.md#independent-controller-setup).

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
installation lock, because that operation runs code from the checkout. A
checkout that is already at `main` does not change, so then the command does
not need the lock. Each nightly run also does this update at its start, and
each `kk update` fast-forwards the checkout in the same way.

A controller checkout older than this command does not contain it. Update
such a checkout once with `git pull --ff-only`.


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

The runners are native VMs `<box>-air` and `<box>-air-<slug>`; see [the AI runner](../../doc/airunner.md).
