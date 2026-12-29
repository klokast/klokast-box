# Application connectors

Klokast is the base Platform: the boxes, dom0, the router, the controllers, the
Tailnet and their automation. Applications are outside the scope of the
Klokast project. A family admin who wants an application selects a
**connector** from a maintainer that they trust, and declares it in the
Instance. The Klokast project does not vet connectors. The base contains each
connector to the capabilities that the family admin approved; see
[application connectors](threat-model.md#application-connectors).

The Klokast developer maintains some connectors as a maintainer like any
other, with no privilege in the base; see [applications](../apps/README.md).

## Connector

A connector is a public Git repository that integrates one application with
the Platform. Its maintainer owns it: for example the upstream project of the
application, the Klokast developer, or another person. A connector contains:

- the [**manifest**](#manifest): the resources, flows and capabilities that the
  application requests.
- the **entry point**: one fixed program that the Platform starts in each VM
  of the application. It configures, starts, verifies, backs up and stops the
  application inside that VM. It is the
  [target-local application runner](architecture.md#target-local-application-runner).
- the [**image recipe**](#image-recipe): the inputs of the image of the VM.
- the **operations**: named commands, for example `upload` or `promote`. The
  image recipe of a VM declares each operation and its input. The family admin
  runs one with `kk app NAME OPERATION`, and one program of the connector
  performs it inside the VM; see [operations](#operations).

A connector contains no code for dom0, the router, a controller or the family
admin's computer.

This document is the interface between a connector and the Platform. For what
the controllers do with a connector, see the
[connector lifecycle](connector-lifecycle.md).

| Subject | The connector gives | The Platform gives |
| --- | --- | --- |
| [Request](#manifest) | `platform-resources.yml` | The check, the compiled plan and the approval of the family admin |
| [Image](#image-recipe) | Packages, files, container images by digest | The build without a network, the sealed root, the qualification |
| [Start](#start-of-the-vm) | One OpenRC service | The boot, `/etc/klokast-app.conf`, the volatile `/var` |
| [Network](#flows) | The flows of the application, by name | Addresses, router rules, the Tailnet identity and policy, the [filter](#filter) |
| [Data](#data-disk) | The dataset and the [account numbers](#accounts) | A data disk that outlives the VM |
| [Settings](#parameters) | The type and the limits of each parameter | The checked value from the Instance |
| [Operations](#operations) | One program, and the ID of each operation | The listener, the transport and the result |

### Manifest

The manifest is the file `platform-resources.yml` at the root of the
repository, at most 256 KiB. It is data: it requests resources and grants
nothing; see [app manifests](architecture.md#app-manifests). The
[manifest schema](../schemas/klokast-connector-manifest-v1.schema.json) gives
each field and its values. A complete manifest can be this short:

```yaml
schema_version: 1
app: notes
placement_mode: single_box
resources:
  compute:
    - id: server
      type: app_vm
      zone: dmz
      hostname_suffix: notes
      memory_mb: 512
      vcpus: 1
      rationale: The notes server. No login or package manager.
      image:
        packages: [darkhttpd]
        files:
          - {source: vm/notes.openrc, target: /etc/init.d/notes, mode: "0755"}
        service: notes
  tailnet:
    - id: web
      grants:
        - {src: group:family, tcp_ports: [80]}
        - {src: group:operators, tcp_ports: [80]}
```

- `app` is the application name in the Instance, or the first part of it for
  [one more installation](#more-than-one-installation).
- A connector has one `app_vm`. Its name is `BOX-` and the `hostname_suffix`,
  or its `id` without one. Each flow and each Tailnet resource belongs to this
  VM.
- A resource is active. When a feature names it in `resource_bindings`, it is
  optional, and the value of the feature enables it.
- The Platform gives the VM its Tailnet identity, and the flow of Tailscale
  itself: TCP 443, UDP 3478 and 41641 to public addresses, and over IPv6 only
  UDP to the [ports of Tailscale](architecture.md#connector-ipv6). The manifest
  names only the flows of the application, which use IPv4.
- `rationale` tells the family admin why. The approval report shows what the
  Platform enforces, not what the maintainer says about the code in the VM.
- No text has a control or format character, because the family admin reads it
  on a terminal: write a long text with `>-`.

These fields have no effect, or repeat what the Platform derives. A later
release refuses them, so leave them out: `risk_class`, `default_isolation`,
`privilege`, `lifecycle`, `isolation`, `guest_os`, `container_runtime`,
`required`, `enabled_by_default`, `from_zone` and `hostname_pattern`. Today, the
Platform refuses a value that contradicts the VM.

### Check a connector

On a runner or another Linux computer with this repository, a maintainer checks
a commit before the release, for example
`klokast-dev/bin/connector-check ~/src/klokast/klokast-notes`. The command uses the code of
the controllers (`ansible/lib/connector_check.py`): the schema, the resource
compiler with each value of each feature, and the files of the image recipe. It
prints the report that the family admin approves, and the fields to leave out.
It ends with what it cannot check.

### More than one installation

The family admin can install one connector several times, for example one
website for each domain. The application name of another installation is
`APP-LABEL`: the `app` of the manifest, a dash, and a label of 1-16 letters
and digits. `static-site-shop` is thus one more `static-site`.

Each installation is a separate application, with its own declaration,
parameters, VMs, data disk and Tailnet tag `tag:app-APP-LABEL`. The label also
goes at the end of each machine name: `BOX-site` becomes `BOX-siteshop`. The
installations share nothing but the source of the connector.

## Trust

The family admin decides which maintainers to trust, as for other open-source
software. The Instance records this decision for each application:

- the **maintainer key**: the public key that signs the connector releases;
- the **commit**: the exact connector revision to use.

The maintainer signs each release commit with an SSH signature (Git
`gpg.format=ssh`) and a P-384 key, `ecdsa-sha2-nistp384`. This is the interim
value of [cryptography rule 4](cryptography.md#rules), listed in the
[exceptions](cryptography.md#exceptions) until OpenSSH has an ML-DSA key type.
The Platform accepts no other signature algorithm for connectors.

The pin stops later changes: a new push to the repository does not change what
the Platform runs. The signature proves that the maintainer made the commit.
Without it, the family admin would trust each account that can push to the
repository, and the Git host.

In production, the Platform uses a connector only after it verifies the
signature of the pinned commit with the declared key. A development deployment
can omit the key; it then uses the pinned commit without a signature check.

A new maintainer key is a trust change that the family admin makes explicitly.
The Platform cannot detect a leaked maintainer key: the family admin replaces
or removes the key.

## What runs where

| Connector part | Where it runs | Account |
| --- | --- | --- |
| Manifest | Read as data by the [resource compiler](architecture.md#resource-compiler) on the controller | None: it is not executed |
| Entry point and operations | Only in the VMs of the application | The account that the connector selects, also `root` of the VM |
| Image recipes | An isolated build VM | The build VM account |

The boundary of a connector is its VM, dom0 and the router, not an account in
the VM. OpenRC starts the service of the connector as `root`, and the Platform
does not check the accounts that the service then uses. A connector uses an
unprivileged account where it can.

No connector code runs on dom0, the router, a controller or the family admin's
computer. Thus a compromised connector reaches only its own VMs, its own data
and its approved flows.

Each connector has its own VMs. Two connectors never share a VM, because the
family admin trusts their maintainers separately. See
[workload placement](architecture.md#workload-placement) and
[flow control inside a zone](architecture.md#flow-control-inside-a-zone).

The base contains no application name. The Platform derives the Tailnet tag
`tag:app-<name>` of each application from its Instance name. It refuses a
connector manifest that names a tag, because the connector could then take the
identity of another application. The grants come from the Instance and the
compiled manifest (planned). See
[overlay management plane](architecture.md#overlay-management-plane).

## Image recipe

A VM of a connector has a sealed image: a read-only root, no login, no SSH
server and no package manager. The recipe `image` of an `app_vm` gives only:

- `packages`: Alpine packages of the newest stable branch, `main` and
  `community`; each build reads the branch from `latest-stable` of the box
  mirror. A name with the tag `@testing`, for example `cloudflared@testing`,
  comes from Alpine `edge/testing`: Alpine gives no security support for it.
  APK takes a package of that repository only for a tagged name, and
  `kk connector add` and `update` show each one for the confirmation. A build
  with a tagged package fetches all its packages from the mirror. APK
  verifies the packages with the Alpine keys, and the build VM has no
  network.
  The build removes `apk` and `su`, and refuses an image that has
  `/usr/bin/python3`, `sshd`, `podman` or `doas`, also from a dependency. Thus
  write the programs of a connector for BusyBox `sh`. Only an image with
  `containers` has `podman`.
- `containers`: [container images](#container-images) of the upstream project,
  each by its digest.
- `files`: files of the connector commit, with their target below `/etc` or
  `/usr/local`. A target has no empty part (`//` or a final `/`). A file that
  belongs to the Platform is refused. Each file is
  at most 16 MiB, and the files of one recipe are at most 64 MiB together;
  see the [size limits](#size-limits).
- `service`: the one OpenRC service that the VM starts.
- `accounts`: the [fixed numbers](#accounts) of the accounts that own files on
  the data disk.
- `operations` and `operation_program`: the [operations](#operations) of the
  application, and the program that performs them.

### Start of the VM

The Platform owns the boot, the network and the Tailnet identity of the VM. The
boot runlevel brings up the loopback interface `lo`. The Platform service
`klokast-storage` mounts a volatile `/var`; `klokast-network` loads the
[filter](#filter), then starts the network and Tailscale. The connector service
declares `need klokast-storage`, and `before klokast-network` or `need net`. A
service that starts a daemon in the background uses `start-stop-daemon --wait`, so that a daemon that stops at
once makes the start, and thus the image qualification, fail.
`/etc/klokast-app.conf` gives it these shell variables, from the compiled plan:

- `KLOKAST_HOSTNAME`, `KLOKAST_DNS_NAME` (the MagicDNS name of the VM) and
  `KLOKAST_TAG`.
- `KLOKAST_GATEWAY`: the router of the zone, also its DNS resolver.
- `KLOKAST_TAILSCALE_PORT`: the UDP port from which the Tailscale of the VM sends.
- `KLOKAST_DEVICE_NAME`: the address of each managed device of the
  application on that box. `NAME` is the device id in capitals, with `_`
  for `-`.
- `KLOKAST_LAN_SUBNET`: the home LAN that reaches the VM through an
  `rg_lan_ipp` or [`rg_lan_tcp`](#home-lan-port) resource; empty without one.
- `KLOKAST_DATA_DIR`: the mount point of the [data disk](#data-disk); empty
  without one.
- `KLOKAST_ROLE`: `active` or `passive` in an active-passive application, else
  empty. `KLOKAST_PEER` is then the machine name of the VM on the other box.
- `KLOKAST_FEATURE_ID`: the value of each [parameter](#parameters), in
  single quotes. `ID` is the feature id in capitals, with `_` for `-`.

The qualification of an image starts the connector service in a VM without a
network. A service that cannot start there is refused.

In this release, an application has one VM on each box, with a disk of 4 GiB
(4 to 64 GiB with [container images](#container-images)) and at most one
[data disk](#data-disk). A rebuild makes a new Tailnet
identity.

### Flows

A VM reaches nothing, and nothing reaches it, except through a resource of the
manifest and the flow of Tailscale itself.

A Tailnet grant lets `group:family` or `group:operators` reach TCP ports of the
VM, and nothing else: the compiler refuses another source, a `dst`, UDP ports
and TCP 7700, the [operation port](#operations). The renderer adds the policy
tests: the operator test login reaches the port, and the machine tags do not.

The source `self` lets the VMs of the same application on the other boxes
reach the port, for example to copy its data. No manifest can name another
application, and the policy tests refuse the port to every person, machine tag
and other application. The Tailnet does not satisfy
[rule 7 of the cryptography policy](cryptography.md#rules): the connector
encrypts this flow with the values for Platform hosts.

The resource type `wan_egress` lets the VM connect to public
addresses on its `tcp_ports` and `udp_ports`. A list has ports and ranges, for
example `[443, "1024-65535"]`. No other resource type takes a range. Request a
wide range only when the protocol gives no fixed port, as BitTorrent does.

The resource type `tailnet_exit_node` makes the VM a Tailscale exit node: the
Tailnet policy then approves its route and lets operators and family members
use it.

<a id="home-lan-port"></a>
The resource type `rg_lan_tcp` with one `port` makes the box router forward
that TCP port of its own home LAN address to the VM, only for clients in the
`rg-lan` subnet of the box. It needs `requires_capability: rg-lan`, and the VM
can be in any workload zone. The router keeps the address of the client, so the VM
sees the home LAN subnet. Each port of a box
belongs to one application, and TCP 631 is the port of LAN printing. The
clients use the address of `<box>-router` on the home LAN; the ISP router
shows it in its list of DHCP clients.

No resource type gives a flow from a managed device, or from another zone, to
the VM.

The resource type `rg_lan_ipp` makes the box router announce one IPP queue of
the VM to the home LAN and forward TCP 631 to it. The VM must be in the zone
`bak`. The manifest gives the announcement: `queue`, `service_name` (shown as
`NAME (BOX)`), `model`, `formats` and `urf`. They enter the Avahi file of the
router, so the compiler accepts only the patterns of the
[manifest schema](../schemas/klokast-connector-manifest-v1.schema.json).

## Container images

When Alpine has no package of an application, and its upstream publishes
container images, the recipe can name them:

```yaml
lv_size: 12G
image:
  packages: [nginx]
  containers:
    - {name: server, image: "ghcr.io/team/app-server@sha256:DIGEST"}
  service: app
```

The digest names an image, or an index that has exactly one image for
`linux/amd64`. The registries are `ghcr.io` and `docker.io`. A VM has at most
8 images, at most 2 GiB together in compressed form. `lv_size` is the root
disk, from `4G` to `64G`: it must hold the images, and during the build also
the compressed layers and one decompressed layer. Leave out
`container_runtime`.

The maintainer chooses each digest, and the signature of the connector covers
it. Klokast does not check the content of an image: `kk connector add` and
`update` show each one for the confirmation. An image gets no security update
without a new connector revision.

- The controller downloads the manifests and the layers by digest
  (`ansible/lib/container_images.py`), before the previous VM stops. It reads
  only the JSON manifests and never decompresses a layer. It keeps the layers
  of the last build of each VM. `ghcr.io` has one request limit for all its
  users and refuses some requests of a large image (status 429): the log shows
  each refusal, and the request waits, for at most 60 seconds. A request
  without a connection waits in the same way, so that the VPN gateway can
  [change its relay](vpn-egress.md#gateway-local-feedback). A download that
  loses its connection continues at the next byte.
- The isolated build VM has no network. It checks the digest of each manifest,
  and Podman checks each layer. It imports the images into a read-only store of
  the sealed root. No image content runs, and there is no `podman build`.
- The VM has rootless Podman. The containers run as the account `containers`,
  number 1000; container user 0 is that account, and container user `N` is
  the number `99999 + N`. These numbers never change, because they own the
  files of the data disk.
- The service declares `need klokast-containers` and starts an image with
  `klokast-podman run --pull=never ... localhost/NAME:sealed`.
  `klokast-podman` is Podman as the account `containers`. The VM refuses each
  pull.
- The writable state of a container is on the volatile `/var` (64 MiB). Use
  `--read-only`, `--cap-drop=all` and `--security-opt=no-new-privileges`, and
  give each container only its own directory of the data disk. A container that
  needs no network gets `--network=none`; it can speak to another container
  through a Unix socket in a shared directory below `/run`.
- The containers of a VM share its kernel. They separate the parts of one
  application; the VM separates the application from the Platform.
- The image qualification starts the service with its containers, without a
  network, in a VM with the declared memory.

## Data disk

A VM loses its disk at each rebuild. For data that must stay, a dataset of the
manifest names the VM and a size from `1G` to `9999G`, or an integer
[parameter](#parameters) whose value is the size in GiB (`size_feature`):

```yaml
datasets:
  - {id: chain, type: durable_user_data, vm: node, size: 40G, rationale: The pruned block chain.}
```

A VM can have one data disk. It is the LV `lv_data.APP.DATASET` on the
dom0 of each box of the VM. Its name does not contain the VM name, so a
renamed VM keeps its data.

- A build creates the LV and its ext4 file system only when the LV is absent,
  then records its LV UUID in `/mnt/dom0_data/klokast-app-data/LV.json` on
  dom0. dom0 never formats an LV that exists and never mounts it.
- A build refuses an LV without a record or with another UUID, a record
  without its LV, and a size that is smaller than the recorded size.
- A larger size grows the disk at the next build and keeps the data. dom0
  extends only the LV. The VM grows its file system at its start, so dom0
  never reads data that a guest wrote.
- The VM gets the disk as `xvdb`. `klokast-storage` mounts it with
  `nosuid,nodev,noexec` at `/var/lib/data/DATASET` (`KLOKAST_DATA_DIR`). The
  disk holds data, never programs: the programs are in the sealed image.
- The image qualification has no data disk: `KLOKAST_DATA_DIR` is then a
  directory on its volatile `/var`.
- A rebuild, `retire` and `kk connector remove` keep the disk. The Instance
  keeps the dataset of an absent application; see
  [application presence and retained data](architecture.md#application-presence-and-retained-data).
  A data destruction operation is not implemented.

<a id="accounts"></a>
The files on the data disk keep the numbers of their owners, but each build
makes the accounts again. An Alpine package takes the next free number, so one
more package can change it: a daemon then cannot read its data, or it can read
the data of another account. Thus the recipe gives a number from 2000 to 2999 to
each account that owns files on the data disk:

```yaml
image:
  accounts:
    - {name: bitcoin, number: 2001}
    - {name: tor, number: 2002}
```

The build gives the account and the group of its name this number, also on the
files of the image. Never change a number after its first release. The first
release with `accounts` changes the owner of the files that the data disk
already has, before a daemon starts: the disk has the old numbers. An older
release can then no longer read them.

## Filter

Before the network starts, the Platform loads the nftables table
`inet klokast` (`/etc/klokast.nft`) from the compiled plan. It drops each
incoming connection except:

- on `tailscale0`, the TCP ports of the Tailnet grants, and the
  [operation port](#operations) when the recipe has operations;
- on `eth0`, the [home LAN port](#home-lan-port) from the home LAN, and the peer
  transport of Tailscale.

It forwards nothing. An exit node filters its forwarded traffic itself. The
router, not this table, limits what the VM reaches.

A connector needs a filter of its own only to separate its accounts, for
example so that only one account connects to the Internet. It uses a table with
its own name, and not `flush ruleset`: that also deletes the table of the
Platform. The filter is a second barrier: a program with `root` in the VM can
change it, so the [boundary](#what-runs-where) stays outside the VM.

<a id="filter-ipv6"></a>
A filter that drops outgoing traffic must permit the
[private IPv6 of Tailscale](architecture.md#connector-ipv6), or its peers can
stay via-DERP. Connection tracking does not cover neighbor discovery, so `ct
state established` does not permit it. Reject all other IPv6, so that a program
uses IPv4 at once. `tailscale_port` is `KLOKAST_TAILSCALE_PORT`:

```
oifname "eth0" icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept
oifname "eth0" ip6 daddr 2000::/3 udp sport $tailscale_port udp dport { 3478, 41641-41651, 42000-43023 } meta skuid "root" accept
oifname "eth0" meta nfproto ipv6 reject with icmpx admin-prohibited
```

## Parameters

A manifest feature is a choice of the family admin. Its `type` is one of:

- `boolean`: `true` or `false`. It can enable optional resources
  (`resource_bindings`).
- `enum`: one of its `values`. It can enable optional resources.
- `integer`: from `minimum` to `maximum`, with a required `default`.
- `text`: at most `max_length` characters (at most 256) of
  `A-Z a-z 0-9 . _ : $ / + = @ -`.

Each feature can have a `default`. The Instance gives the value in
`apps.NAME.features.ID`; the Instance check refuses a value outside its
feature. The compiler gives each VM of the connector the value of each feature,
else its default; a boolean without either is `false`. The service reads it as
`KLOKAST_FEATURE_ID` in `/etc/klokast-app.conf`. A text parameter is not a
secret store: the Instance, the compiled plan and the VM image hold it.

`kk connector add` and `update` set a value with `--set ID=VALUE`, which the
report shows; an empty `VALUE` returns the feature to its default.
`--new-rpcauth ID=USER` sets a text parameter to the `rpcauth` line of a new
Bitcoin Core RPC password. `kk` makes the password on the Mac. After the trust
confirmation, it puts the password on the clipboard (through stdin) and waits
until the family admin saves it in Apple Passwords, which has no command line.
It clears the clipboard, and the family admin pastes the saved copy back; a
copy that differs stops the command before the publication. The password is
in no argument list, file or request; the Instance gets only its `rpcauth`
line. A changed
value needs a confirmation and applies at the next build of the VM, which the
same command starts.

## Operations

An operation is a named action that the family admin runs in a VM of the
application with `kk app NAME OPERATION`; `kk app NAME` lists them. The image
recipe declares the operations, and the program that performs them:

```yaml
image:
  packages: [darkhttpd]
  service: static-site
  operations:
    - {id: tunnel-token, input: secret, max_bytes: 4096, rationale: Set the token of the Cloudflare Tunnel.}
  operation_program: {path: /usr/local/libexec/static-site/operation, user: cloudflared}
```

- `input: none`: the operation takes no input.
- `input: secret`: the family admin gives one value of at most `max_bytes`
  bytes (at most 65536). `kk` reads it without echo, or from stdin without
  one final line end. The value is in no argument list, file, record or log
  on the MacBook or a controller.
- `operation_program`: the Platform listens for the operations and runs `path`,
  the target of one of the `files`, as the unprivileged account `user`, which a
  package makes. The only argument is the ID of a declared operation; the input
  is on stdin. The exit status 0 is a success. The caller sees the text of
  stdout and stderr. Two connections can run the program at the same time. The
  listener starts after the connector service, and also when that service
  fails.

A connector without `operation_program` has its own listener, as the first
connectors do. A later release refuses it.

The path of a request:

1. `kk` sends the request to `ansible/bin/platform-connector operation` on
   the platform owner, with the input on stdin.
2. The platform owner reads the compiled plan: the operation must be in the
   recipe of the VM at the pinned commit. It checks the input against the
   declaration. When more than one box has the VM, `--box BOX` selects one.
3. It finds the VM in `tailscale status`: the one online machine with the
   name of the VM and only the tag of the application. Else it sends nothing.
4. It connects to TCP 7700 of the Tailnet IPv4 address of the VM. It sends
   the operation ID, one line feed and the input, then it closes its sending
   direction. TCP keepalive holds the connection open in the filters while a
   long operation runs.
5. The listener in the VM (`klokast-operation`) answers with the text of the
   program and closes the connection. The last line is `ok` when the operation
   succeeded; else the answer gives the cause. The platform owner waits at most
   5 minutes and reads at most 64 KiB. It replaces each copy of the input and
   each control character in the answer, and `kk` shows the answer.

The event log of the platform owner records the start and the result of each
operation with the name of the VM, without the input and without the answer
(`kk log BOX-NAME`).

The Tailnet policy lets `tag:ops` reach TCP 7700 of each VM that declares
operations, and no other source: a connector grant cannot name that port, and
the policy tests deny it to the other sources. A VM without operations has no
listener.

A secret that must stay after a rebuild goes on the [data disk](#data-disk). A
text parameter is not a secret store.

<a id="health"></a>
The operation ID `health` is reserved for the health check of the application,
with `input: none`. `platform-connector-vm health`, and thus `kk status
BOX-NAME`, sends it to the VM and shows the answer as the check `Application`:
`ok` when the last line is `ok`, else `failed`. Use it for a fault that nobody
sees from outside, for example a copy that stopped. It must only read state.
The event log does not record it.

### Public ingress

`kk connector public NAME HOSTNAME` publishes an application through a
[Cloudflare Tunnel](cloudflare.md#publish-an-application). It works with each
connector that follows this convention:

- The VM runs `cloudflared` with a token on its data disk, and the manifest
  requests the flow to the Cloudflare edge with
  `requires_capability: edge-ingress`.
- The recipe declares the operation `tunnel-token` with `input: secret`. The
  operation keeps the token, and it succeeds only when the tunnel is
  connected to Cloudflare.
- The web server of the VM listens on `http://127.0.0.1:8080`. For another
  port, the family admin gives `--service http://127.0.0.1:PORT`.

## Interface version

This release accepts the interface version 1 (`schema_version: 1`). The version
covers the [manifest schema](../schemas/klokast-connector-manifest-v1.schema.json),
the order of the start, the variables of `/etc/klokast-app.conf`, the operation
program and the mount of the data disk. A change follows these rules:

- An addition keeps the version: a new optional field, resource type or
  variable. A connector that does not use it continues to work without a new
  release.
- A field or a variable never gets another meaning.
- To remove a field, the schema first makes it optional and `deprecated`, and
  [`connector-check`](#check-a-connector) names it. The Platform refuses the
  field only when no installed connector has it: one refused manifest makes the
  whole Instance invalid.
- A change that cannot be an addition needs a new version. The Platform then
  accepts both versions until each installed connector uses the new one.

## Size limits

A maintainer can make a revision that is small when compressed and very
large after decompression (a decompression bomb). Git compresses each object,
so a limit of the download alone does not stop it. The controller refuses a
revision, and keeps no copy of it, above these limits
(`ansible/lib/connector_source.py`):

| What | Limit |
| --- | --- |
| The download of one revision (the compressed Git pack) | 64 MiB |
| The memory of each Git process: Git decompresses each object of a fetch to check its hash | 512 MiB |
| All objects of one revision after decompression, together | 64 MiB |
| One file after decompression | 16 MiB |
| The manifest | 256 KiB |
| The files of one image recipe, together: a recipe can name one file for several targets | 64 MiB |

Git reads the size of each object from its header, so the check of the
revision decompresses no content. Each use of a copy checks the limits again.

## Base functions

The base contains no application and no manifest. An entry that the base itself
uses, or that needs a resource that only the base can grant, is a base function
and stays in this repository, for example `ops`. A tool that only a developer
of the Platform runs is neither: it has its own repository, for example the
builder of the [bootstrap ISO](platform-deploy.md#bootstrap-iso).
