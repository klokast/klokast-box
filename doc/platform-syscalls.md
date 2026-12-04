# Development controller operations

Run each command as `smith` on the `<box>-ops` controller that has its
authority: the owner of the box, the guardian of the box for `ops`, `router` and `dom0`,
or the platform owner for Platform-scope state. See
[controller authority](architecture.md#authority).
The development tools require the root-owned deployment property
`/etc/klokast/deployment.json` to contain `schema_version: 1` and
`lifecycle: development`. They reject a production or unknown property.
Production release admission is a separate workflow.

- `platform-plan [--observation FILE] --json` previews the current Instance.
- `platform-apply network` applies the declared Tailnet policy on the platform
  owner. `platform-apply network --box BOX` applies the box access on the owner
  of the box; on the platform owner it applies the Tailnet policy first.
  Tailnet changes use conditional writes and retain a private preimage for
  recovery.
- `platform-apply nightly` installs the nightly schedules of all controllers,
  on the platform owner.
- `platform-apply guests --box BOX [--role bak|dmz|iot]` reconciles shared guests.

Apply accepts `--dry-run --json` to show its commands without mutation. It
validates selectors and rechecks desired state before each command. Partial
failure remains visible. Retry reconciles the current desired state; it does
not redefine that state.

`platform-source` supplies validated inventory, registry, controller, and
retention views from Instance. Registry path selectors refer to this validated
view. Application maintenance belongs to the tools under `apps/<app>/`; see
the [application catalog](../apps/README.md). Change desired state in Instance,
then reconcile it.

Automatic application installation from Instance and production application
delivery are not implemented by these development tools. See
[application installation](platform-lifecycle.md#application-installation)
and [application dependencies](klokast-instance-specification.md#application-dependencies)
for the required behavior. Resource compilation and app-scoped grant export
remain Platform functions; application runtime actions do not.

`platform-update prepare --box BOX` runs on `BOX-ops`. It prepares images only
for that box. `image-receipt` exchanges bounded public qualification records
with the matching local controller and the owner or guardian of the box.
Inspection and deployment require the owner or the guardian of the box. The
controller guard exposes `--require-local-image-box BOX` for this limited
operation; see [controller authority](architecture.md#controller).

`platform-update` provides explicit shared-VM inspection and isolated tests.
`provision-router` provides first router installation through `provision-box`.
See
[VM images and replacement](platform-updates.md). `platform-maintenance` provides
network reconciliation and the bounded IPv6 source reader.

Credential brokers keep provider credentials private and expose bounded
operations. `ksa-instance-key register-read-key` accepts one public key on
stdin and registers it with read-only access to the private Instance origin.
The static-site broker checks Instance placement before using its credentials.

Controller records are under `/var/lib/klokast`. Reusable artifacts are under
`/var/cache/klokast`. Temporary files use private directories and are removed
by their owner. The repository and `.run/` are not operational state stores.

To converge an existing development controller, use
[`converge-ops-controller`](../ansible/bin/converge-ops-controller). The
[controller setup playbook](../ansible/playbooks/68-ops-development-model.yml)
checks pending operations, preserves recovery records, and installs the
supported development tools. Resolve pending dom0 operations before setup.
Production release admission follows the Platform lifecycle contract.

For local tool installation, run
`ansible/bin/converge-ops-controller --box BOX --tools-only -- -e ops_controller_deployment_lifecycle=development`
as `smith` on a controller. The target must be a declared controller. Both
public checkouts must be clean and at the same commit.
The Go installer verifies the public archive on the execution controller and
copies it to the target. It reuses the controller package and tool installers.
Verifier dependencies are downloaded on the target from its compiled
[country-selected source](architecture.md#public-download-sources). The build
record stores that selection, and controller verification detects source drift.
It rejects package drift
and does not allow package pruning.

Tools-only setup does not configure credentials or run network or service
convergence. It removes the retired controller HA files. Use `klokast check`,
`inventory`, and `registry` with an explicit public test fixture for offline
checks. Installed Platform source readers require a declared controller. Local
image preparation uses the matching-box guard and does not read Instance.

## Development Instance Git access

The development agent may publish Instance edits under the developer's
authority. Each controller keeps its own checkout and SSH private key.
Use ordinary Git through `smith`. Repository access is granted by GitHub;
this setup adds no Platform authorization service.

Run `ansible/playbooks/68-ops-instance-git.yml` as `smith` on each
development controller. Pass
`instance_git_repository=OWNER/klokast-instance`.
The `prepare` tag creates an independent SSH key at
`/home/smith/.ssh/github-klokast-instance-write` and shows its public key.
Register that public key with the development agent's GitHub account. A
repository administrator must give that account Write access to the Instance
repository. The `configure` tag verifies Git access and a dry-run push before
it selects the key and push URL in the existing checkout. It does not commit
or push desired-state changes. Controller convergence preserves this Git
transport when the installed development controller identity checks succeed.
Supported Instance publishing requires the platform owner.

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg ansible-playbook -vv -i localhost, \
  ansible/playbooks/68-ops-instance-git.yml --tags prepare \
  -e instance_git_repository=OWNER/klokast-instance
# Register the displayed public key and grant repository access, then run:
ANSIBLE_CONFIG=ansible/ansible.cfg ansible-playbook -vv -i localhost, \
  ansible/playbooks/68-ops-instance-git.yml --tags configure \
  -e instance_git_repository=OWNER/klokast-instance
```

An account SSH key uses that account's repository permissions. Revoke the key
in the account's GitHub SSH settings, or remove its repository access, to stop
future pushes. Same-controller replacement preserves its key. A different
controller creates its own key; do not copy private keys between controllers
or to runners. Existing read-only deploy keys remain
available for reconstruction. Production uses its separate admission and
Instance authorization rules.

`platform-apply nightly` reconciles the saved daily update time on all declared
controllers. `platform-instance update-time [HH:MM]` reads the time, or saves,
commits, pushes and applies it through the existing development authority.
