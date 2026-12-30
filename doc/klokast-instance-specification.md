# Instance desired state

`klokast-instance.json` is the desired state of one deployment. Keep it in a
private, standalone Git repository. It contains boxes, the controller boxes,
Tailnet members, connectivity capabilities, application placement and features,
and retained data. It must not contain secrets, runtime
observations, generated configuration, or executable code.

The installed CLI selects validation from `schema-version`. The `$schema` URL
is information for editors. It does not select privileged code. There is no
engine lock. The deployment property described in
[Platform lifecycle](platform-lifecycle.md) determines which implementation may
run.

The public [Instance schema](../schemas/klokast-instance-v1.schema.json) defines
the accepted fields. The manifest of each application defines its features
and placement modes. A deployment can have one box and one controller.

`controllers` lists one to five distinct box IDs, for example
`["boxa", "boxb"]`. Each of these boxes has a controller that owns its box. In
sorted order, each controller guards the next box. The required
`platform-owner` names the controller box that runs the Platform-scope
operations and owns the boxes without a controller. It must be in
`controllers`. See the [controller authority model](architecture.md#controller).
Applications can be present. Application-owned deployment code consumes the
resources and app-scoped inputs supplied by the Platform. A missing supported
implementation is an error; it does not permit arbitrary privileged code.
The foundation does not need an application-specific adapter.

Use `klokast init --instance PATH --values FILE` to create an Instance. Use
`klokast check --instance PATH` before committing a change. `klokast plan`
shows a preview. An optional Observation supplies facts for comparison only.
Neither command writes runtime state or creates execution authority.

The controller checkout is `~/private/klokast/instance`. Use ordinary Git to
edit, commit, push, and synchronize it. Observations cannot replace the
Instance as desired state. Retained data declarations remain
binding when an application is absent. Omission does not permit data deletion.

`apps.<app>.features` gives the value of each feature that the manifest
declares: a Boolean, one declared value, an integer in its range, or a short
text. For a connector, the values are its
[parameters](connectors.md#parameters).

Active application entries accept only the fields in the Instance schema.
They can bind manifest-declared managed IoT devices with
`apps.<app>.devices.<resource>.<box>`. Each binding contains `hostname`,
`ipv4-address`, and `mac`. The box must be in the application placement.
Bindings must not duplicate another device address, hostname, or MAC on that
box. The Platform compiler validates the address against its zone and owns
DHCP and network grants. A device binding does not grant arbitrary ports or
control-plane tags.

Active applications can bind manifest-declared `app_vm` resources with
`apps.<app>.app-vms.<resource>.<box>.vm-ipv4-address`. The box must be selected
by placement, and addresses must not collide with other bindings on that box.
The Platform compiler validates zone membership. For an application with a
[connector](connector-lifecycle.md#declaration-and-lifecycle), `kk connector add` and
`update` write these bindings: they keep an existing binding, else take the
lowest host address of the zone that is not its router, dom0 or reserved
address and that no other application binds on that box. They remove the
binding of a VM that the manifest no longer has. A binding selects placement;
it cannot select arbitrary images, commands, maintenance accounts or grants.
Active entries cannot specify builder expiry fields. Application workflows must stop when the validated
resource view lacks a required input. Do not add unsupported fields or use an
inactive application declaration to enable an application.

## Box country and routing profile

`boxes.<box>.country` supplies location metadata and selects the
[public download sources](architecture.md#public-download-sources).
Update it when a box moves to another country; the download source rules
then select its Alpine mirrors again. It does not override an explicit
routing profile.

Each box declares `routing-profile` with `domain-list-url` (a public HTTPS URL
for a Mihomo domain-only YAML list, or null), `bootstrap-dns` (two distinct
public IPv4 resolvers), and `vpn-dns` (two distinct public HTTPS DNS endpoints).
URLs must not contain credentials or fragments. Endpoint paths are part of
HTTPS DNS addresses; ordinary bootstrap DNS addresses are IPv4 literals.
No secret, arbitrary Mihomo option, or custom domain rule belongs here.

The selected values apply at VM creation or replacement. A change in Git does
not update running guests. An unfinished replacement resumes its recorded
profile. Ordinary reboots, subscription refresh, and explicit configuration
maintenance preserve the installed profile. The selected domain list's contents
can still refresh daily. With a list, `vpn-dns` resolves the listed names and
other names use `bootstrap-dns`; see [VPN egress](vpn-egress.md). Null means no
list-based VPN web routing; normal gateway DNS still uses VPN transport. Declaring a profile does
not enable a gateway. See [VPN egress architecture](architecture.md#box-vpn-egress).

## AI runner placement

Runners exist only in a development deployment; see
[Platform lifecycle](platform-lifecycle.md#development). The schema requires
at least one runner because the current Platform tools support development
only. A production Instance must declare no runner.

`airunners` is a nonempty map from the [runner name](airunner.md#runner-names)
to its declaration. It is the only runner placement registry; the box can be
one without a controller. All declared runners are required for checks.
[`kk air add` and `kk air remove`](airunner.md#runner-commands) change it:

```json
"airunner-git-users": {"claude": "claude", "codex": "codex"},
"airunners": {
  "k002-air": {"harness": "claude", "privilege": "klokast"},
  "k002-air-codex": {"harness": "codex", "privilege": "klokast", "number": 2}
}
```

- `harness`: one name of the [harness catalog](airunner.md#harness-catalog). The
  image of the runner contains only this harness. It stays the same for the life
  of the runner.
- `privilege`: `klokast`, development access to the Platform.
- `number`: only for an additional runner of a box, unique in the box.

`airunner-git-users` gives each harness a Git user name of its own. The check
requires a name for each declared harness. The runner makes each commit as
`NAME <NAME@RUNNER>`, for example `claude <claude@k002-air>`.

`airunner-retention-days` is the age limit of the discussions and the prompt
history on each runner, a whole number of days from 1 to 365. Without this
field it is 14. A change replaces each runner at its next update. See
[log retention](../ansible/ansible.md#log-retention).

`airunner-source` pins the repository of the runner setup: `repository`,
`commit` and an optional `maintainer-key`, with the patterns of a connector
source. `kk air source` changes it; see
[runner source](airunner.md#runner-source).

The Platform owns guest allocation, the reserved `usr` addresses, enrollment,
network policy, image construction and lifecycle; see
[the runner architecture](architecture.md#box-air). Applications cannot request
this address or acquire the runner identity. Removing a declaration by hand
does not delete a disk; the next `kk air remove NAME` does. A migration must preserve application and retained-data
declarations and must not change the controller list.

## Application dependencies

An application manifest must declare the applications that it requires. The
Instance must explicitly declare each required application as present and
authorize the connections between them. Declaring an application does not
grant access to another application.

Validation must reject a missing or absent required application, an unsupported
dependency, and a dependency cycle before installation. It must not add or
install dependencies implicitly. The operator declares both applications and
their required connections in the Instance.

These requirements apply in development and production. Dependency fields and
dependency validation are not implemented in the current manifest and Instance
schemas. Do not add undeclared fields to an Instance file. See
[application installation](platform-lifecycle.md#application-installation).

## Application source

An application declares its [connector](connectors.md), which has the manifest
of the application. This repository contains no manifest.

```json
"source": {
  "repository": "https://github.com/OWNER/REPOSITORY",
  "commit": "<40 hexadecimal characters>",
  "maintainer-key": "ecdsa-sha2-nistp384 AAAA..."
}
```

- `repository` is an HTTPS URL without credentials, port, query or fragment.
- `commit` is a full commit ID. A branch or tag name is refused, because it
  can move.
- `maintainer-key` is the public key of the maintainer, `ecdsa-sha2-nistp384`
  only, without a comment. A development deployment can omit it.

The Instance stores the selection and the trust decision. It stores no
signature, no secret and no executable code. Change these fields with
`kk connector add`, `kk connector update` and `kk connector remove`; see
[declaration and lifecycle](connector-lifecycle.md#declaration-and-lifecycle).

## Shared VM VPN egress

Declare `vpn-wan-egress` in a box's `connectivity`, with a `"vpn-egress"`
object on that box. Both are required together. The object accepts only the
optional `subscription-ref`. Once the gateway is installed, the
[router redirection](vpn-egress.md#router-redirection) sends the public TCP and
the DNS of all VMs of the box to it; no VM is selected one by one.

The Platform maps this capability to its existing `vpn-egress` network
capability. It owns the VM address, image, proxy port and relay transport
ports. See [the gateway architecture](architecture.md#box-vpn-egress) and
[the gateway workflow](vpn-egress.md). Removing a declaration does not authorize
disk deletion.

`vpn-egress.subscription-ref` selects a protected controller subscription
record by name, for example `openclaw-vpn`. The name contains only lowercase
letters, digits and hyphens. It resolves to
`~/private/klokast/<name>.yml` on the owner of the box. Instance stores the
reference; the record stores the credential-bearing subscription URL and API
secret. The existing `openclaw-vpn` reference is the compatibility default when
the field is absent. Declare the reference explicitly for new deployments.
The Platform delivers the URL to Mihomo for native subscription updates and keeps
the controller record for reconstruction.
Subscription content cannot change Platform listeners, routing, client grants,
or relay health policy.

## Residential gateway LAN printing

Declare `rg-lan` in a box's `connectivity` together with
`"rg-lan": {"ipv4-cidr": "192.168.1.0/24"}`. Use the actual residential LAN
subnet: a canonical private IPv4 network with prefix length 16 through 30,
without overlap with workload zones. The Platform selects the gateway-facing
interface. This does not change the residential gateway's configuration.

Set `apps.print-server.features.lan-printing` to `true` to request discovery
and print submission from that subnet. The feature is disabled by default.
Access authority is defined in [RG LAN printing](architecture.md#rg-lan-printing).

## Nightly update time

`nightly-update-time` is an optional daily UTC time in `HH:MM` format, from
`00:00` through `23:59`. Omission selects `03:00`. The maintenance window of
the first box in sorted order starts at this time. The windows of the other
boxes follow; see [schedule and locks](architecture.md#schedule-and-locks).

Use `kk setup --update-time 04:30` to save, commit and push the time.
Use `kk status --update-time` to read the saved time. These commands select
the local Instance with `KLOKAST_INSTANCE` or global `--instance PATH` and
contact the platform owner. The setter does not run MacBook installation.
Do not combine it with setup's repository URL option. Status accepts no target
with `--update-time`. Synchronize the MacBook checkout with ordinary Git.
