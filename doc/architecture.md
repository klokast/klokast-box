# Architecture

Each box of the Platform is one mini-PC that implements the same four-layer architecture:

1. baremetal Host & Xen hypervisor
2. Virtual Machines
3. Services
4. SDN (Software Defined Network)

Ansible playbooks, Platform tooling, and wrappers automate the lifecycle of the Platform, including bootstrap, reconciliation, maintenance, and updates.

The Platform uses three kinds of Git repositories:

1. the public upstream repository `klokast/klokast-box`, which contains the reusable Platform implementation;
2. one private Instance repository (`<family-name>/klokast-instance`) for each Platform deployment, which contains deployment-specific desired state such as boxes, placement, enabled applications, and capabilities;
3. one public [connector](connectors.md) repository for each application, owned by its maintainer outside the Klokast project.

The Platform lifecycle determines which implementation is allowed to perform privileged operations:

- in **development**, Platform code can be changed and deployed freely;
- in **production**, privileged operations execute only code from the admitted Platform release.

See [Platform lifecycle](platform-lifecycle.md) and [Threat model](threat-model.md).

## Layer 1: baremetal Host & Xen hypervisor

- Tailnet hostname: `<box>-dom0`
- Tailscale tag: `tag:dom0`

Host Operating System:

- baremetal diskless Alpine Linux Xen dom0;
- pure PVH hypervisor;
- QEMU is not installed;
- persistence over reboot uses `lbu commit`.

Storage:

- the SSD EFI partition carries GRUB, kernel, initramfs, modloop, APK boot repository, runtime APK cache, and apkovl persistence;
- LVM holds guest logical volumes.

Diskless persistence:

- `.apkovl` holds small dom0 runtime state such as `/etc`, selected administration state, and Tailscale state, plus the signed upstream Tailscale binaries needed for remote access at boot;
- large persistent assets and guest storage remain outside `lbu`;
- `/mnt/dom0_data` is LVM-backed persistent storage used for Xen images and related artifacts.

Networking and administration:

- dom0 hosts the Xen bridges;
- `neo` is the local human administration and recovery account;
- Tailscale is the normal remote management path;
- NanoKVM and local console access provide an independent recovery path;
- the root password is locked.

<a id="wan-uplink-change"></a>
WAN uplink change:

Dom0 and the router each get a WAN address from the upstream DHCP server.
Neither DHCP client sees a cable change: `br-wan` stays up through the router
port, and the router port is a Xen network device that keeps its carrier when
dom0 sets it down. Without help, both keep the lease of the previous LAN until
it expires. The `dom0-wan-uplink` role closes this gap without a timer:

- the `klokast-wan-uplink` service follows the carrier of the physical port of
  `br-wan`. When the carrier comes back, it makes `udhcpc` release its lease
  and discover the servers of the current network;
- the `udhcpc` hook `/etc/udhcpc/post-bound/klokast-wan-network` compares
  each new lease with the previous lease of this boot: gateway, DHCP server
  and subnet mask. When they differ, it restarts the router with
  `xl reboot router`, and the router gets a lease at boot. The restart needs
  the accepted, complete and running router assignment without drift that
  `vm-update-transaction assignment-status --role router` reports. Otherwise
  the hook only logs the reason. The same network gives no restart;
- both log with the syslog tag `klokast-wan-uplink`. The service does not
  restart after a failure; the dom0 health check reports a stopped service.

A new LAN that has the same gateway address, DHCP server address and subnet
mask as the previous LAN is not detected; the router then keeps its old lease.

Package policy:

- `/etc/apk/world` defines the steady-state dom0 package set;
- temporary maintenance dependencies may be installed in RAM by approved Platform automation;
- maintenance automation restores the steady-state package set before persistent state is committed.

Diskless host replacement uses a complete public boot bundle. The active
controller on another box selects it and coordinates shutdown and reboot.
The target box's own controller prepares the bundle under its existing local
image authority. The update preserves the same dom0 Tailscale and SSH identity,
console accounts, guest assignments, and guest disks. It adds no credential
or enrollment authority. Development `smith` and dom0 root remain privileged.
The signed upstream packages remain trusted supplier inputs; isolated builds
keep package scripts away from the controller and the running dom0.

Host activation records progress on retained dom0 storage and preserves the
previous boot selection and configuration overlay for console recovery.
Pending host work prevents supported VM mutations and image builds. Boot
assignment recovery remains permitted so accepted guests can start after
reboot. A trial boot of a candidate writes no record that the accepted
generation cannot read. If the candidate is not accepted, its
[trial guard](dom0-updates.md#trial-guard) starts the accepted generation, and
the job restores the saved overlay. Other automatic restoration of an old
overlay after a new boot starts is forbidden. See
[diskless dom0 activation](dom0-updates.md#activation).

## Layer 2: Virtual Machines

- Tailscale tag: `tag:vm`
- Xen runs several VMs on each box.
- The zones `bak`, `dmz`, `iot` and `usr` have no shared VM; see [workload placement](#workload-placement).

### Workload placement

- Give independent applications and privileged infrastructure roles separate Xen VMs. Share a VM only when joint compromise is acceptable.
- Choose the zone by permitted network flows.
- Inside a VM, use native services unless rootless containers simplify packaging or add useful process restrictions; containers share its kernel.
- Keep application workloads off dom0 and privileged control-plane VMs.
- Give each [connector](connectors.md) its own VMs. Two connectors never share
  a VM, because the family admin trusts their maintainers separately. A zone
  has no shared VM; dom0 lets each VM reach only the router; see
  [flow control inside a zone](#flow-control-inside-a-zone).

### `<box>-router`

Site router and firewall VM.

Responsibilities:

- routing between Platform networks;
- inter-zone firewall enforcement;
- WAN egress policy;
- DHCP and DNS where applicable;
- enforcement of network resources compiled by the Platform.

It runs Alpine Linux with `nftables`, native routing, `dnsmasq`, and `dhcpcd`.
Its WAN `dhcpcd` sends the name `<box>-router` to the upstream DHCP server.

It is the normal choke point between workload zones, local networks, and WAN.

Public application ingress normally enters through an approved edge connector such as Cloudflare Tunnel in the DMZ rather than direct router DNAT to service VMs.

#### Router state and recovery

The common VM lifecycle treats the router OS root as replaceable. One 1 GiB
ext4 data LV on the same box SSD holds its retained state at `/srv/retained`.
The protected assignment binds the data LV path, LVM UUID, size, filesystem
UUID, box, and numeric service accounts. The filesystem UUID alone does not
authorize attachment. Exactly one router or isolated finalization guest can
attach this disk at a time. This separation supports OS replacement; it is
not a backup against SSD failure.

New router images assign the unused D-Bus package account `messagebus` UID
and GID 81, and the DHCP client account `dhcpcd` UID and GID 900. This prevents
package installation order from taking retained DNS or Tailscale service IDs.
The image builder updates package file ownership with the account tables.
D-Bus remains disabled. Replacement preserves retained service owners.

The router keeps one logical Tailscale and SSH identity across OS roots.
Retained files are the native `tailscaled.state`, existing Tailscale fallback
SSH and `/etc/ssh` host keys, `/etc/machine-id` when present, dhcpcd DUID and
privacy secret, and dnsmasq leases. Replacement does not enroll another
Tailscale device or delete the existing registration. WAN lease caches are
disposable. Packages, service definitions, account configuration, network
configuration, and firewall rules come from the qualified image and frozen
Platform and Instance inputs. They do not come from the old root.

Each OS replacement attaches the same data LV and never seeds it from an
older root. Dom0 does not mount guest filesystems. Unknown disks, missing
state, changed identities, and unsupported identity storage stop the
operation. The guest verifies the expected filesystem and bind mounts before
networking, DHCP, DNS or Tailscale can start. A missing mount must not create
replacement identity files on the OS root.

The routers of all boxes have completed the one-time migration from their
legacy root. That migration and the baseline reconciliation of an unassigned
legacy router are removed: a router without an accepted common assignment
cannot be replaced.

Recovery has one durable boundary: the common transaction records `starting`
and selects the candidate boot definition **before** it asks Xen to start the
candidate. Before this boundary, recovery can restart the recorded old root.
After this boundary, including a lost Xen response or failed health check,
recovery preserves the candidate and the latest retained state. Resume or
repair that selection. Do not automatically restore an old root or copy old
state over the data disk.

The [guardian of the box](#authority) owns router replacement through Platform authority.
The common transaction pointer is the router boot owner, and the common VM
recovery is its only boot recovery. A conflicting or damaged pointer fences
router autostart. A box without a router assignment has no router autostart to
fence.

Keep the current and previous common OS roots. Root retirement never selects
the retained data LV or deletes the logical Tailscale device. These are separate recovery resources. The threat
boundary remains the isolated filesystem guest: a compromised old router can
supply hostile filesystem data, but it cannot make dom0 execute guest code or
copy arbitrary old files into the new OS. No new enrollment authority or
long-running service is introduced.

See [router lifecycle integration](platform-updates.md#router-lifecycle-integration)
for the current tooling gate and required native qualification.

### `<box>-ops`

Infrastructure and control-plane VM.

Role:

- hosts the Platform controller of its box; see [controller](#controller);
- stores controller-private state;
- hosts privileged Platform automation;
- holds infrastructure credentials through restricted controller-side mechanisms;
- runs the resource compiler, mapper, brokers, and other Platform tooling;
- does not install or run Codex; the runner VM owns that runtime;
- is not an application host or public ingress point.

The privileged portions of `<box>-ops` are part of the Integrity TCB.

<a id="controller-network"></a>
The controller sits behind the router of its box, as the other VMs do. Ops
has one NIC, `eth0` on private `br-ops`, with ops at `192.168.125.10`, the
router at `192.168.125.254` and dom0 at `192.168.125.1`. The router is the
default route and the DNS server of ops. The router decides which public
traffic leaves the box and through which path; see
[VPN egress](vpn-egress.md). Ops reaches dom0 on this link without the router,
so the owner can still manage its dom0 when the router fails. Dom0 does not
route or NAT ops traffic.

The ops host firewall denies unsolicited input and all forwarding. It permits
ICMP, Tailscale, DNS to the router, SSH to dom0, and declared controller egress.
It accepts no SSH connection; the controller has no OpenSSH server. The named
attacker is a compromised workload that tries to reach controller services.
The router forwards only the declared controller egress and the Tailscale
transport of ops; the host firewall and Tailnet policy enforce the rest.
Router and dom0 compromise remain accepted Integrity-TCB risks.

<a id="controller-ipv6"></a>
Ops has a private IPv6 address for Tailscale UDP only, because its IPv4 path
goes through two NATs and often goes [via-DERP](#via-derp). Ops has
`fd09:bc4e:6b1a:125::10/64` on `eth0`, and the router has
`fd09:bc4e:6b1a:125::254` on its `br-ops` NIC. These are unique local
addresses (ULA) from one random prefix, outside the Tailscale range
`fd7a:115c:a1e0::/48`. The router sends no router advertisement. The router
translates the ops address to its own WAN IPv6 address (NAT66). Thus the ISP
gateway needs no prefix delegation and no setting, and no Internet host can
address ops. A host can send to ops only on a flow that ops started.

The router forwards IPv6 from ops only from source port 41641 (Tailscale) or
to destination port 3478 (STUN), and rejects all other IPv6 from ops. The ops
firewall has the same rule, so other programs fail at once and use IPv4. The
router translates the ops port 41641 to the router port 41642, over IPv4 and
IPv6, for all peers. Tailscale needs this same mapping for each peer to find a
not-via-DERP path. The Tailscale of the router itself uses port 41641.

Linux IPv6 forwarding is global. The router sets
`net.ipv6.conf.all.forwarding=1`, and `0` for its WAN interface. Thus the WAN
interface stays an IPv6 host: dhcpcd keeps its address and default route, and
the router does not announce itself as a router to the ISP gateway.

<a id="controller-ipv6-choice"></a>
Why this design (decided 2026-12-14). Problem: paths from a controller to the
dom0, router and ops of the other box went via-DERP.

Constraints and principles:

- No setting on the ISP gateway: no pinhole, no port forward, no prefix
  delegation. Klokast must work behind any ISP gateway, as Tailscale does.
- No Internet host can address or scan a machine behind the router.
- No new daemon, and no new open port on the router.
- The router can later move to its own hardware, with dom0 behind it. The
  design must thus work for a machine behind the router.
- A path may go through Klokast machines. IPv6 is needed only where it
  prevents a via-DERP path. IPv4 to or from China often goes via-DERP.

Options considered:

1. IPv4 only, as before.
2. An IPv6 pinhole on the ISP gateway (used on k001, then removed; see
   [ISP firewall traversal](#isp-firewall-traversal)).
3. A fixed Tailscale port for each box, with a port forward on the ISP gateway.
4. A public IPv6 address for ops: DHCPv6 prefix delegation to the router with
   router advertisements on `br-ops` (removed on 2026-12-15), or
   a NIC of ops on the upstream LAN.
5. A Tailscale peer relay on each router.
6. A Tailscale subnet router.
7. A ULA on `br-ops` and NAT66 on the router (chosen).

Option 1 is the problem. Options 2, 3 and 5 need an inbound opening on the
ISP gateway; a peer relay listens on a fixed port that clients must reach.
Option 4 needs prefix delegation, which not all ISP gateways give, or makes
ops addressable from the Internet. Option 6 routes subnets and does not change
the path of a Tailscale peer. Option 7 meets all constraints: it needs only the
WAN IPv6 address that the router already has, opens no port, keeps ops
unaddressable, and uses only kernel forwarding and nftables. The fixed NAT port
also gives ops a stable IPv4 mapping. Limit: a box whose ISP gives no IPv6
keeps the IPv4 path.

The dom0 transaction applies this topology at each router or ops replacement:
the router keeps its other NICs and their MAC addresses and has its `br-ops`
NIC last, and the ops VM keeps only its `br-ops` NIC. The guardian replaces the
router before the ops VM, so one guardian run moves a box to this topology.
A failed router replacement cuts the network of the controller of the box;
the [guardian](#authority) has another network and does the replacement.

<a id="runner-ipv6"></a>
The [AI runner](airunner.md) has a private IPv6 address for Tailscale UDP
only, as ops has. Problem (2026-12-25): the runner had only IPv4, and IPv4 UDP
between the boxes in France and China gave no not-via-DERP path, although both
NATs keep one mapping for each destination. Thus k002-air reached k001-ops
only via DERP, and each loss on that relay stopped its remote terminal. The
first runner has `fd09:bc4e:6b1a:175::11/64` on `eth0`, and an additional runner
has the address and router port of its [number](airunner.md#runner-names). The
router has these rules only on a box that declares a runner.
It translates the runner address to its own WAN IPv6 address (NAT66), forwards
IPv6 from the runner only from source port 41641 (Tailscale) or to destination
port 3478 (STUN), and rejects all other IPv6 from `br-usr`. The runner firewall
has the same rule, so other programs fail at once and use IPv4. The router
translates the runner port 41641 to the router port 41643, over IPv4 and IPv6,
for all peers, as it does with port 41642 for ops. Dom0 lets the runner port
use this address ([flow control inside a zone](#flow-control-inside-a-zone)).

<a id="gateway-ipv6"></a>
The VPN egress gateway has a private IPv6 address for Tailscale TCP only.
Problem (2026-12-17): the VMs behind the router reached the Tailscale DERP and
control servers only over IPv4. An IPv4 fault toward Europe cut all k001 VMs
from the Tailnet for 8 minutes, while k001-dom0 kept its IPv6 path (see
[network censorship](threat-model.md#network-censorship)). The gateway has
`fd09:bc4e:6b1a:200::41/64` on `eth0`. The router translates the gateway address to its own WAN IPv6 address (NAT66),
forwards IPv6 from the gateway only to TCP port 443, and rejects all other IPv6
from `br-dmz`. The gateway firewall lets the proxy account use IPv6 only for
TCP 443 to public addresses.

Each VM reaches the Tailscale servers through the gateway
([router redirection](vpn-egress.md#router-redirection)), which dials a
`tailscale.com` name over IPv6 first ([Tailscale over IPv6](vpn-egress.md#tailscale-ipv6)).
Thus each VM has the coordination path of dom0, the gateway stays the one
egress decision point. The Tailscale of the
gateway itself also uses IPv6 for TCP. IPv6 UDP in a VM does not replace this
path: on 2026-12-17, ops had IPv6 UDP, but its DERP and
control connections used IPv4 through the gateway. Limit: a box whose ISP
gives no IPv6 keeps the IPv4 path.

<a id="connector-ipv6"></a>
Each connector VM has a private IPv6 address for Tailscale UDP only. Problem
(2026-12-29): a laptop in France reached Nextcloud and Immich only
[via-DERP](#via-derp). The VM may send UDP only to the Tailscale ports, but the
IPv4 NAT of a peer gives that peer any port. IPv6 needs no NAT at the peer, so
the peer keeps its Tailscale port and the router can name each destination port.

The router has a private address in each VM zone, on each box. The last number
of the IPv4 address of a VM gives the other two values, for example for
`192.168.200.60`: the address `fd09:bc4e:6b1a:200::60`, and the Tailscale port
`tailscale_port_base` of the zone plus 60 = 42060. The router translates each
zone address to its own WAN address, and this translation keeps the port of the
VM, because no other machine of the box sends from it. Tailscale needs this same
mapping for each peer. With one port for all VMs, the second VM that reaches a
peer would get a random port.

The router forwards IPv6 from a connector VM only as UDP from the Tailscale port
of that VM, to public addresses, to these ports: 3478 (STUN), 41641 (the default
of Tailscale), 41642 to 41651 (the router ports of ops and the runners), and the
port of the same application on another box. It rejects all other IPv6 from the
VM zones. No Internet host can start a flow to the VM.

Options not chosen: an IPv4 rule from the Tailscale port of the VM to each port
of public addresses. A compromised VM could then send UDP to each service of the
Internet, and on 2026-12-29 a VM with almost this rule was still via-DERP from
the other box. A Tailscale peer relay needs an opening on the ISP gateway
([controller IPv6](#controller-ipv6-choice)). Limits: a peer without IPv6, a
peer with another Tailscale port, or a box whose ISP gives no IPv6 can stay
via-DERP. The router cannot see if a packet to a permitted port belongs to
Tailscale.

New controller and runner images select the latest stable Alpine release and
current packages at build time. The Ansible collections of a controller come
from the Alpine package `ansible`. A runner build selects the current stable
release of the harness of its runner.
Do not put fixed OS or package versions in their desired configuration. Record
resolved versions and verified artifact checksums as build evidence; image
reuse requires those inputs to match.

### `<box>-air`

Optional Platform-owned AI runner VMs, in a development deployment only; see
[Platform lifecycle](platform-lifecycle.md#development). The Instance
`airunners` map selects their placement and their harness. They are independent of
application manifests. A box can have several: `<box>-air` and `<box>-air-<slug>`
([runner names](airunner.md#runner-names)). [AI runner](airunner.md) describes the image, enrollment, Git credentials,
workspace and retained home.

- Xen guest `air` or `air-<slug>` on the `usr` bridge, at the reserved address of
  its number and the private IPv6 address of [runner IPv6](#runner-ipv6).
- Runs its harness as unprivileged `agent`. `neo` provides
  maintenance and recovery; root password login is locked.
- Uses exactly `tag:airunner`. The owner of its box enrolls it with a fresh
  single-use key from the existing broker.
- The Platform compiler derives its network rules from Instance runner placement.
- Holds no controller credentials, Instance credentials or controller private
  state. Its own Git key can write only to the public implementation repository.

The VM boundary contains a compromised runner process or development dependency.
It does not change lifecycle authority: the runner reaches the controllers with
development authority, and production has no runner.
The attackers in scope are:

- Test code or a playbook plugin written under a prompt injection. The runner is
  the test locus for unreviewed source; this code must not execute as `smith`.
- A compromised runner or development dependency. It must not receive the
  controller OAuth credential, enroll other roles, choose enrollment grants, or
  receive another runner's key or Instance credentials. It can misuse its
  runner's public-source write access; public source writes do not admit a
  production Platform release.
- A compromised download path or mirror for the runner tools. It cannot pass
  the signed index and checksum checks. A compromised Anthropic signing key is
  not in scope.

Dom0 remains an existing Integrity-TCB boundary; it receives only the limited
enrollment credential for the assigned guest. No new enrollment daemon,
credential service, or network listener is introduced.

### `<box>-vpn-egress`

Optional Platform-owned shared VPN egress for the VMs of the same box.
Instance `vpn-wan-egress` owns its placement. When the box dom0 records an
installed gateway, the router sends each public TCP connection that it
permits from a VM zone or the controller link to the gateway, and forwards all
VM DNS to it. No VM has a proxy setting, and the gateway accepts only the
router address. The gateway occupies reserved DMZ address
`192.168.200.41`, with 1 GiB RAM, two vCPUs and an 8 GiB root disk. Its identity
has exactly `tag:vm` and `tag:vpn-egress`. It has no controller credentials or
authority. [VPN egress](vpn-egress.md) describes its design and operations.

- Mihomo runs as an unprivileged account in this Xen VM. It receives the DNS
  queries and the redirected connections of the router. Mihomo, not the
  configuration of each program, selects the VPN or the direct path for each
  connection.
- Redirection uses source policy routing on the router and an nftables
  `redirect` on the gateway, which gives the connection to Mihomo with its
  original destination. Mihomo needs no TUN device or process capability. The
  gateway does not forward packets and has no subnet advertisement or
  exit-node role. The router selects each zone network and public
  destinations; private, Tailnet and local destinations keep their routes.
  UDP and ICMP grants keep the direct path. On that box, each public TCP grant
  of a VM allows only the gateway path, so a missing route fails closed. The
  router sends this traffic from its own DMZ address, and the gateway accepts
  redirected traffic and forwarded DNS only from that address. See
  [router redirection](vpn-egress.md#router-redirection).
- The router, dom0 and the gateway are never redirected. The guardian builds
  a redirecting router only when dom0 shows an accepted gateway that serves
  the live router.
- The controller of the box routes through the router like the other VMs, so
  its [public downloads](vpn-egress.md#controller-public-downloads) and its
  Tailscale control and DERP connections go to the gateway. Mihomo sends the
  Tailscale connections out without the VPN. While no gateway
  serves, the controller has no Tailnet path. A gateway update thus needs no
  controller step from the stop of the old gateway until the new one serves,
  and dom0 returns a candidate that does not serve; see
  [gateway replacement](vpn-egress.md#gateway-replacement). The download
  transport grants no deployment or controller authority.
- Instance `boxes.<box>.routing-profile` selects the public domain list and DNS
  endpoints. Platform rules reject private, loopback, link-local and Tailnet
  destinations before they check the list.
- The owner of the box installs the proxy through existing Ansible authority
  and the shared installation lock. It keeps the protected subscription source
  for reconstruction. Enrollment uses a fresh single-use key.

The named attackers are a compromised VM of the box, a compromised VPN
process or provider, and a compromised public list maintainer:

- The guest input rules accept only the router address. Guest
  output rules prevent the proxy account from opening private-network
  connections. Xen contains guest compromise; router rules limit its cross-zone
  access. The router forward rule for redirected traffic accepts only public
  destinations, so a client cannot use it to reach DMZ services.
- A gateway outage stops the public TCP and the DNS of the VMs of the box; it
  has no direct fallback. The router and dom0 do not depend on the gateway; see
  [WAN uplinks](#wan-uplinks). Redirected Tailscale control and DERP
  connections leave through the gateway without the VPN, so an outage can
  also stop them for a VM. Its not-via-DERP peer UDP path stays available.
- dom0 makes the underlay source address of each VM authentic; see
  [flow control inside a zone](#flow-control-inside-a-zone).
- A compromised gateway or upstream path can observe proxy destinations and
  delay or refuse downloads. HTTPS certificate checks and artifact signatures and
  checksums reject changed content.
- A compromised VPN process can read the subscription URL, as it can read relay
  credentials. The provider and the list maintainer cannot change Platform
  listeners, routes, DNS policy, client grants, firewalls or private-network
  rejection. A compromised list can only misclassify public destinations.

### Routine service VM replacement

The owner of the box coordinates image preparation, replacement and checks for
declared `air` and declared `vpn-egress` guests. The guardian of the box does
this for `router` and `ops`. Preparation runs on each target
box's own controller. These roles share replacement, recovery, retirement, image
dispatch and scheduling. See [controller authority](#authority).

The common lifecycle has these rules:

- The OS root is disposable. Packages come from the qualified image. Managed
  configuration comes from frozen Platform and Instance inputs, not from the
  previous root.
- Durable state is on a separate retained data LV. Replacement reattaches the
  exact recorded LV and filesystem UUID; it does not copy or snapshot data. Only
  recorded persistent data can occur in two generations; OS roots stay distinct.
- Stop the old VM and prove exclusive disk use before the candidate attaches
  retained data.
- An unfinished operation freezes the public revision, Instance revision, image
  and configuration. Current controller authority is checked independently
  before disk transitions.
- Dom0 treats guest filesystems as opaque. Filesystem work runs in a
  networkless Xen guest.
- After the new guest starts, recovery preserves that generation and does not
  select an older disk automatically. There is no automatic rollback after boot.
- Retirement removes only what a checked plan proves unused. It never selects a
  retained data volume. Incomplete operations and unknown resources stay.
- The absence of a workload from application declarations is not permission to
  delete its data or to start it.

The [replacement contract](platform-updates.md#replacement-contract) describes
the configuration identity, the retained state of each role, and root
retirement.

#### Complete before boot, accepted or fenced

A VM works as declared, or it does not run. A root that runs with only part of
its configuration is not a permitted state. These rules are the target of the
common lifecycle:

1. **A root is complete before its first boot.** The qualified image contains
   the software and the static files. The networkless finalizer writes the
   values of one guest from the frozen inputs. Identity and secrets come from
   the retained data LV or from the single-use enrollment disk, so Tailscale
   identity does not need a step after boot. After boot, only read-only checks
   run: a step after boot never changes the root.
2. **A booted candidate is accepted or fenced.** When a check after boot fails,
   the runner stops and cannot start again, also after a dom0 reboot. The
   operation then ends in the state `failed`. Dom0 selects the last accepted
   root again, stopped and without autostart, and deletes the failed candidate
   root at once. The controller then deletes the images that only failed
   candidates used. The last accepted root and its image are the only rollback
   material: a failed candidate has no value. No check or timer starts the last
   accepted root again, because the candidate has used the retained data and
   its software can have changed the data format. The next update starts a new
   operation from current inputs, from the last accepted root, and attaches the
   same retained data LV.
3. **A freeze ends at a terminal state.** The terminal states are `complete`,
   `abandoned` (failed before boot; the old generation runs) and `failed`
   (failed after boot; the runner is fenced). A resume only brings the dom0
   disk and boot transaction to a terminal state. It never repeats a
   configuration step, and no timer ends a freeze.

Fencing must not remove the network path that the next update needs. The
router carries the path of its box, the VPN gateway carries the public traffic
of the box, and the controller builds the next images of the box. A corrected
image of these roles needs that path. Thus rule 2 does not apply to the router,
the VPN gateway and the ops VM: a candidate that fails a check after boot keeps
running, and its operation stays pending for inspection and resume. The
explicit return (`platform-update update --resume ID --return-previous`)
stops such a candidate before acceptance and starts the previous root again on
the same retained data. Dom0 then closes the operation, the update stays
failed, and the next update creates a new root from current inputs. The
return accepts the risk of rule 2 for these roles: the previous root reads data
that the candidate has used. Dom0 records the return before the guest changes,
so a dom0 reboot finishes it. No timer and no check starts a return of the
router or the ops VM. The owner controller reaches dom0 through the VPN
gateway, so it cannot send the return when the gateway candidate does not
serve: dom0 returns an unaccepted gateway candidate at the transaction
deadline and at a dom0 boot. See [gateway replacement](vpn-egress.md#gateway-replacement).
Rule 1 applies to these roles.

Migration status: only the runner follows the three rules. Its image owns the
static runner files, and the controller renders the runner files that depend on
Instance values for the finalizer; see [runner configuration](airunner.md#runner-configuration).
The VPN gateway follows rule 1; see [gateway replacement](vpn-egress.md#gateway-replacement).
The ops VM follows rule 1: the finalizer writes the complete controller root
before the first boot ([controller source](controller.md#controller-source)),
no play changes it after boot, and the guardian checks it with one probe
([controller checks](controller.md#controller-checks)). Only the runner has the `failed`
state (rules 2 and 3).
For the other roles, the [common VM replacement](platform-updates.md#common-vm-replacement)
describes the current behavior.

The dom0 transaction implements the `failed` state. The record of `failed`
is durable before the candidate stops. The boot definition of the role then
selects the last accepted root without an autostart link, and boot recovery
stops any guest of the role that runs. Runtime reconciliation refuses to start
it. A failed operation that started over a stopped runner selects what the
failure before it selected, so a chain of failures always ends on the last
accepted root. The next replacement arms with that root stopped as its old
generation, and its own pre-boot recovery also ends in `failed`: it never
starts an old root. The probe of a stopped runner is not possible, so the next
replacement checks its source root against the evidence that the first failed
operation froze from the last accepted root. The closure of the runner belongs
to the operation that closed it, and the next accepted root releases that
closure.


### `<box>-usr-<slug>`

Dedicated per-user application VM.

The `usr` zone contains dedicated per-user VMs. Applications must request a
user-specific hostname.
Addresses `192.168.175.11` to `.19` are reserved for the runners of the box; it is not an
application endpoint.

Role:

- belongs to the `usr` zone;
- hosts private workloads for one internal user;
- has no public exposure by default;
- has no backend, LAN, or IoT access unless explicitly authorized;
- may run an approved guest OS such as Debian or Ubuntu.

Hostname:

```text
<box>-usr-<slug>
```

## Layer 3: Services

### App manifests

An application manifest is part of the application's [connector](connectors.md). It is public intent, owned by the connector maintainer, that describes what the application requires without deployment-private bindings. It declares the manifest interface version that it uses; a Platform release accepts one version.

This release accepts version 1:
[`schemas/klokast-connector-manifest-v1.schema.json`](../schemas/klokast-connector-manifest-v1.schema.json).
The schema refuses unknown fields, the zone `ops`, raw network values and the
compute types of the removed shared zone VMs. The resource compiler refuses an
enabled application whose manifest the schema refuses; the compiler then checks
the zones, realms and capabilities against the topology and the Instance.

An `app_vm` may declare its `image`: Alpine packages, connector files and one
OpenRC service. The base isolated Xen builder installs the packages from the
verified APK index and copies the files; the base keeps the identity, network,
mount and boot files of the VM. The network type `tailnet_exit_node` requests
the exit-node approval of the Tailnet identity of the application; the base
grants it only when the Instance enables the resource. For the fields that a
maintainer writes, see [the manifest](connectors.md#manifest).

An application may declare requirements such as:

- compute type;
- workload zone;
- network flows;
- Tailnet grants;
- storage.

Application manifests must not contain deployment-specific authority such as:

- concrete box placement;
- private IP assignments;
- router interface names;
- real MAC addresses;
- private user identities unless intentionally public;
- secrets or provider credentials;
- arbitrary firewall programs;
- arbitrary privileged commands.

The application manifest requests resources. It does not grant them.

### Resources

Choose VM or container placement using the [workload placement rule](#workload-placement).

The main application resource types are:

- network flows of the zones `bak`, `dmz`, `iot` and `usr`;
- `app_vm`;
- `managed_iot_device`.

`app_vm` is the compute resource of each connector. The compute types
`podman_workload`, `host_service` and `ephemeral_privileged_builder` ran in the
removed shared zone VMs; the resource compiler refuses them.

Application VMs in the zones are not credential-bearing infrastructure-control
environments.

Application manifests cannot place workloads in `ops`.

The private Instance selects deployment-specific placement and authorized capabilities.

The Platform Resource Control Plane translates app requirements and Instance policy into concrete infrastructure resources.

### Linux accounts

#### `neo`

Human administration and recovery account.

On infrastructure machines it may have privilege escalation appropriate to the machine role.

`neo` is primarily a human recovery path and is not the normal autonomous control interface.

#### `agent`

Runs the [development agent](threat-model.md#development-agent) on
`<box>-air` or `<box>-air-<slug>`. A production deployment has no
`agent` account.

It owns the AI runtime, its sessions, tools, public source checkout, and credentials needed for those purposes.

The development agent:

- may modify Platform source;
- may add or change privileged automation;
- may deploy from the mutable development tree;
- may obtain direct administrative access needed for Platform development.

A development deployment has no production Integrity-TCB guarantee.

#### `smith`

Privileged infrastructure execution account on a controller.

`smith` may:

- execute infrastructure automation;
- manage Platform topology;
- apply firewall and network state;
- manage Xen resources;
- invoke credential brokers and builders;
- perform other privileged operations implemented by the Platform.

In production, `smith` is an implementation identity behind the named Platform operations. It has no interactive login, and no operator command opens a general `smith` shell.

In development, direct use of `smith` may be permitted because development intentionally does not enforce the production code-integrity boundary.

Running as the non-root UID of `smith` does not remove its administrative
authority. Development controllers permit root escalation. Image input
preparation runs with this UID; downloaded package installation scripts run
only inside the isolated build VM.

#### `minion`

Restricted application-automation account.

It may perform app-local lifecycle actions using sanitized, app-scoped Platform grants.

It must not independently change infrastructure policy, Xen state, router policy, or Platform credentials.

#### `oracle`

Read-only inspection and verification account.

It receives only the access required to collect or consume sanitized Platform observations.

It has no general privilege escalation or infrastructure mutation authority.

### Infrastructure Services

Infrastructure Services operate the Platform.

During bootstrap, the controller may initially run on `<cloud>-ops`. In
development, the development agent runtime may run there too.

After the first box is ready:

- the controller normally moves to `<box>-ops`;
- in development, the development agent normally runs in `<box>-air`;
- in development, an approved cloud development agent runtime may remain online without controller-private credentials.

Production has no AI agent runtime.

Each box in Instance `controllers` has its own controller. The
[controller authority](#authority) divides the work between them.

### `airunner`

`airunner` is the runtime environment of the development agent. It exists only
in a development deployment.

It contains:

- the AI coding client;
- the model/API credentials required by that client;
- public Platform source;
- agent sessions and tools;
- runner-specific Git credentials where required.

It does not need controller-private Instance data or infrastructure provider credentials.

Its authority is development authority:

```text
development agent
    -> mutable Platform source
    -> development administrative interfaces
    -> infrastructure
```

A production deployment has no airunner. See
[No AI agent in production](threat-model.md#no-ai-agent-in-production).

Several airunners may exist, also in one box, although the active set should remain small.

Runner migration from containers is described in [AI runner](airunner.md#migration-from-runner-containers).

### `klokast`

`klokast` is the Platform's versioned tooling. It is Python code that uses
only Alpine packages of the controller.

Its responsibilities include Platform and Instance contracts, validation, derived views, diagnostics, and other deterministic control-plane functions.

The private Instance owns deployment-specific desired state. `klokast` does not acquire authority merely by interpreting a Git repository.

Observation is runtime evidence and never becomes desired-state authority.

Production authority comes from:

- the admitted Platform release;
- authorized Instance policy;
- the privileged interfaces exposed by that release.

`klokast` may contain schemas and canonical templates required for deterministic Platform behavior. In the target design, it contains no application manifest: each [connector](connectors.md) supplies its own.

The exact CLI commands are implementation details and may evolve without changing the architecture.

### Platform syscalls

Platform "syscalls" are the API that exposes safe and bounded operation for the autonomous administration of the Platform and its boxes and applications, for tasks such as install, update, inspect, reconciliate, backup, restore.

### Resource compiler

The resource compiler renders authorized application and Instance intent into concrete infrastructure configuration.

It may produce:

- router firewall policy;
- application DHCP reservations in the router's existing dnsmasq include;
- VM firewall policy;
- application VM metadata;
- network identities and grants;
- app-scoped grants used by application automation.

The compiler does not decide which new authority should exist.

Application manifests describe requirements. Instance state provides deployment-specific authorization and placement. Platform topology provides concrete infrastructure bindings.

The compiler converts these inputs into enforceable state.

The compiler contains no application name: the identity and the grants of each
application come from its Instance name and its compiled manifest.

### Mapper and verifier

The mapper observes Platform state.

The current discovery tooling collects facts from sources such as:

- Tailscale;
- cloud providers;
- Xen;
- storage;
- Platform services.

The resulting observations are used for:

- diagnostics;
- dynamic inventory;
- verification;
- reconciliation.

A missing or unreachable target must not be replaced silently with stale facts.

Observation remains evidence only.

It cannot independently:

- change desired state;
- select new placement;
- grant capabilities;
- create Platform authority.

See [Platform Map](platform-map.md).

### Controller

The controller runs on `<box>-ops`. It is the execution locus for privileged
infrastructure automation, Platform syscalls, infrastructure reconciliation,
credential brokers and app-scoped workflows. Each controller is the custodian
of its own credentials.

#### Authority

Authority is a function of Instance only. Instance `controllers` lists the one
to five boxes that have a controller. Instance `platform-owner` names one of
them. The guard `/usr/local/sbin/klokast-controller-guard` calculates the
authority from the local Instance checkout each time that it runs. There is no
local authority marker, no switch and no promotion. To move authority, change
Instance and publish it.

The guard gives these roles:

| Role | Who | Authority |
| --- | --- | --- |
| Owner of a box | The controller of that box. The platform owner for a box that has no controller. | The VMs of the box, except its ops VM and its router: service VM updates, applications, local image work, VPN egress, box access, health checks, logs and boot history. |
| Guardian of a box | The next controller in sorted order. The platform owner for a box that has no controller. | The replacement of the ops VM and of the router of the box, the dom0 update of the box, and dom0 recovery and boot checks. |
| Platform owner | The box that Instance `platform-owner` names. | Platform-scope state: the Tailnet policy, Instance edits such as the nightly time, the nightly schedules, and the Platform machine list. |
| Controller | Each box in Instance `controllers`. | Enrollment and stale-device removal for the machines of its boxes, credential brokers, and read-only status. |

A guest cannot replace itself, and it cannot update the dom0 that it runs on.
A controller also does not replace the router of its own box: a failed router
replacement stays unavailable until a corrected image is built, and the
controller of another box keeps a network to build it. Thus the guardian of a
box is always another controller. With one controller,
the box has no guardian; see [one-box Platform](#one-box-platform).
In the target design, the guardian supplies availability, not integrity: see
[controller compromise](threat-model.md#controller-compromise).

For two controllers `k001` and `k002`, `k001-ops` owns `k001`, and `k002-ops`
owns `k002`. `k002-ops` guards `k001`, and `k001-ops` guards `k002`.

An application that has machines on more than one box has one part for each
box. The owner of a box applies only the part of that box. No controller
applies the part of a box that it does not own.

The guard flags are `--require-controller`, `--require-box BOX`,
`--require-guardian BOX`, `--require-platform` and
`--require-local-image-box BOX`. `--require-development` also requires a
development deployment; the [AI runner](airunner.md#development-only) uses it.
`--status --json` prints the calculated authority. A refusal exits with status 78 and names the controller that has the
authority.

#### Schedule and locks

An update stops the services of a box. Thus each box has its own maintenance
window, and the windows of two boxes do not overlap. The window of a box is a
function of Instance only:

- The windows start at the
  [Instance update time](klokast-instance-specification.md#nightly-update-time),
  one after the other, in sorted box order.
- Each window is 6 hours long. With more than 4 boxes, the window length is
  24 hours divided by the number of boxes, rounded down, and 2 hours or more.
  With more than 12 boxes, the windows continue into the next 24 hours, so the
  windows of some boxes overlap.
- The owner run of a box starts at the start of its window. It updates the
  service VMs of that box and then checks them and the
  [Tailnet paths](#via-derp) to the box.
- The guardian run of a box starts at the middle of its window. It checks the
  guardian credentials, replaces the router and then the ops VM of the box
  and, when it is selected, updates the dom0 of the box. Then it checks the
  Tailnet paths from the guardian to the box.

For `k001` and `k002` with the update time `19:00`:

| Time (UTC) | Run |
| --- | --- |
| 19:00 | `k001-ops` updates `k001`. |
| 22:00 | `k002-ops` replaces `k001-router` and `k001-ops`. |
| 01:00 | `k002-ops` updates `k002`. |
| 04:00 | `k001-ops` replaces `k002-router` and `k002-ops`. |

Each controller has one cron job for each box that it owns and one for each box
that it guards. Its root holds them from its replacement; a change to Instance
`boxes`, `controllers` or the update time replaces each controller at the next
run of its guardian ([nightly schedule](platform-deploy.md#nightly-schedule)).
There is no other stored schedule state. Each run records its window. `kk status` gives a warning when a run
starts outside its window, which shows a stale schedule or a manual run, and
when a run ends after its window. A window is not a lock: a run that ends late
can overlap the window of the next box.

The guardian holds the `run.lock` and the `operation.lock` of the guarded
controller during its guardian run, and during each `kk update BOX-ops`,
`kk update BOX-router` and `kk update BOX-dom0` job. It holds them through one Tailscale SSH session to
the guarded controller; the locks open when the session ends. The locks are in
the ops VM: after a guardian run replaces the ops VM, it takes the locks of the
new ops VM again before the dom0 update. The new ops VM starts before the
replacement ends, so the owner work does one more check. After a nightly owner
run takes the `run.lock`, or an owner `kk update BOX-ROLE` job takes the
`operation.lock`, it asks the guardian controller if it does guardian work on
the box. If it does, the owner run is `skipped` and makes no change, and the job
stops with an error. If the guardian controller does not answer, the owner work
continues with a warning: such a guardian cannot hold these locks. Thus the guardian
work waits until the owner run and the update jobs of the guarded box end, and
no owner work of that box can start during a router or ops VM replacement or
a dom0 update. A job holds none of its own locks while it waits, and a cancel request
stops the wait. While it waits, the guardian names the process of the guarded
controller that holds a lock, its start time and its command line. A
`kk update` job puts them in its waiting reason. Image preparation takes only `build.lock`, so these locks cannot
deadlock. Two controllers that guard each other cannot update each other at the
same time: the guarded controller refuses to give its locks while it does
guardian work on the box of the requesting guardian. The dom0 operation lock
gives the last protection against two dom0 operations at the same time.
`ansible/lib/guardian_locks.py` implements these locks.

#### Update plans

`kk update --all` starts one update plan on the platform owner. The plan uses
the owner runs and the guardian runs of the nightly schedule, and runs them
now, outside the maintenance windows. The controllers run the plan: the
MacBook only starts it and shows the events of the controllers, so a closed
MacBook does not stop it. Each run of the plan records the plan ID. Each
controller records the events of the runs that it runs in its own event log;
the MacBook merges the logs. See
[`kk log`](../klokast-dev/README.md#events-and-log-files-with-kk-log).

1. The platform owner starts the owner run of each box on the owner of that
   box, detached. The owner runs of all boxes run at the same time, so the
   services of all boxes can stop at the same time. Each box uses only its own
   controller, its own locks and its own VPN egress.
2. The guardian runs go backward around the controller ring, one at a time.
   The platform owner guards the first box, and each next guardian run runs
   on the controller that the run before it updated. For `k001` and `k002`
   with the platform owner `k001`: `k001-ops` updates `k002`, then the new
   `k002-ops` updates `k001`. A controller is never replaced or rebooted while
   it guards another box, and two controllers never update each other at the
   same time. The platform owner also guards the boxes without a controller,
   before the first box of the ring.
3. A guardian run of a plan first takes the
   [guardian locks](#schedule-and-locks), so it waits until the owner run of
   the box ends. Then it reads the owner record of the box. If the owner run
   of the plan did not complete, the router, the ops VM and the dom0 of the
   box stay unchanged, and the chain continues with the old ops VM.
4. At its end, the guardian run starts the next guardian run on the controller
   that it updated, detached. A failed guardian run stops the chain. The chain
   ends after it updated the platform owner.

The plan adds no authority: each run is an owner run or a guardian run that
the guard permits on that controller. A Platform with one controller has no
guardian run. Follow a plan with `kk log -f`. While a plan runs,
`kk update --all` joins it; after the plan ended, it starts a new plan.

#### Trust and revocation

Controllers are rebuilt from the public implementation repository and the
private Instance repository. Each controller is an independent credential
custodian. Do not copy credentials, archives or controller history between
boxes.

All controllers are in the credential trust boundary. Each controller has the
Tailnet credentials today; box-scoped Tailnet credentials are later work. The
guard prevents accidental concurrent supported operations. It cannot contain a
compromised controller root account with provider credentials. To remove a
controller, remove its box from Instance `controllers` and publish Instance.
For a suspected compromise, follow the
[response to a suspected compromise](threat-model.md#response-to-a-suspected-compromise).

#### Box failure

A box fails when its dom0, its router or its ops VM stops. The other boxes
continue, and their authority does not change, because authority comes from
Instance only. A controller cannot know if a box that it cannot reach has
failed: an ISP outage or a Tailnet fault gives the same result. Thus no
automation changes authority or starts a controller when it cannot reach a box.

For the controllers `k001` and `k002`, when `k001-ops` cannot be reached:

- The services of `k002` continue. The nightly owner run of `k002` asks
  `k001-ops` for its guardian work. When it gets no answer, it records a
  warning and continues.
- The guardian run of `k001` on `k002-ops` stops before it makes a change,
  because it cannot get the [locks](#schedule-and-locks) of `k001-ops`.
- Nobody replaces the router and the ops VM of `k002` or updates its dom0,
  because `k001-ops` is their guardian. These operations wait until
  `k001-ops` operates again.
- An [update plan](#update-plans) runs the owner run of `k002`. Its guardian
  chain stops at the first guardian run that fails.
- If `k001` is the platform owner, the Platform-scope operations stop. To
  continue them, set `platform-owner` to `k002` and publish Instance from the
  MacBook.

Keep the failed box in Instance `controllers` while you repair it or wait for
new hardware. This state is safe: no automation changes the failed box, and
the nightly warnings show the failure. Do not start a cloud controller for a
box failure. A cloud controller is necessary only when no box controller
operates, for example at the
[initial Platform deployment](#initial-platform-deployment).

If the hardware and the SSD of the failed box operate, its guardian repairs
it: it replaces its router or its ops VM, or recovers its dom0 through the
NanoKVM. A box that lost its SSD gets a new installation. The guardian installs
its dom0 with
[`provision-box`](platform-deploy.md#dom0-provisioning-entrypoints). The first
router of a box is separate work; see
[provisioning and boot recovery](platform-updates.md#provisioning-and-boot-recovery).
The guardian then creates the controller of the box with a new identity and an
empty data volume ([VM creation](platform-updates.md#vm-creation)).
Application data that was only on the lost SSD comes back only from a backup.

#### One-box Platform

A Platform with one box has one controller and no guardian. Its ops VM and
router replacements and its dom0 update stop with an error that names the
missing guardian. The planned guardian is a cloud VPS that the operator creates from the
MacBook with Terraform, also during bootstrap. It is a controller of the
Platform, not a box with workloads. This is later work.

[Controller](controller.md) describes local image work, credentials,
replacement, frozen inputs, root retirement, the nightly coordinator and the
request interfaces. Procedures are in
[Platform deployment and controller recovery](platform-deploy.md).

### Credential broker

Credential brokers are deterministic privileged Platform components.

They perform narrow operations using credentials without exposing those credentials to callers.

Callers, including the development agent, request semantic actions rather than receive the underlying provider, enrollment, or infrastructure secrets.

Examples include:

- minting a scoped machine identity;
- applying provider configuration;
- creating short-lived credentials;
- operating an external service through a narrowly scoped API.

Brokered credentials remain outside AI model context whenever practical.

### Builders

Different builders produce different artifact types.

#### Platform builder

Builds Platform binaries or other Platform artifacts.

In production, artifacts that become privileged Platform implementation are usable only through the Platform-release admission process.

Build isolation, reproducibility, and network restrictions are implementation and supply-chain controls; they are not a separate runtime authorization system.

#### Platform image builder

Builds OCI images and related deployment artifacts.

Connector image recipes are untrusted input: they run only in an isolated
build VM, never on a controller. See
[what runs where](connectors.md#what-runs-where).

Inputs should be pinned or authenticated where appropriate and outputs should have stable artifact identities.

#### Bootstrap ISO builder

Builds generic bootstrap media.

The resulting image contains no permanent box identity or reusable enrollment credential.

Builder privilege remains bounded by the Platform mechanism that implements it.

### Artifact store

Artifact storage is a distribution mechanism, not an authority source.

Stored artifacts should be immutable or content-addressed where practical.

Possession of an artifact in the store does not by itself make that artifact trusted.

Production Platform artifacts must still belong to the admitted Platform release or another authorized artifact source.

### Encrypter and uploader

Off-platform backup may use separate encryption and upload roles.

A useful boundary is:

- encryption happens before data leaves the trusted Platform environment;
- upload components receive ciphertext only;
- off-platform storage receives no plaintext recovery material;
- cloud upload credentials should be limited to the required storage operation.

A general implementation is not required by this architecture.

### User Services

User Services are applications that the family admin selects and declares.
They are outside the scope of the Klokast project: each comes from a
[connector](connectors.md) whose maintainer the family admin trusts. The base
contains each connector to its approved capabilities.

The manifest of each connector defines its resource requirements.

The private Instance selects:

- presence;
- placement;
- enabled features;
- capabilities;
- retained datasets.

The Platform supplies authorized resources and app-scoped inputs. Application
code owns configuration, installation, verification, backup, and removal.
Keep that code in the connector. Foundation automation must not dispatch
application-specific lifecycle commands or require an adapter for each app. It
starts each connector through the same fixed entry point; see
[what runs where](connectors.md#what-runs-where).

Installing an application starts with its declaration in the Instance. This
requirement applies in development and production. See
[Platform lifecycle](platform-lifecycle.md#application-installation) for the
production boundary and [Instance desired state](klokast-instance-specification.md#application-dependencies)
for explicit dependencies.

Examples include:

- Nextcloud;
- photo storage;
- print services;
- VPN clients;
- Git hosting;
- media applications;
- public connectors.

### Target-local application runner

A target-local application runner belongs to the application that uses it.
In the connector design, the [entry point](connectors.md#connector) of the
connector is this runner.
The Platform does not require a common application orchestrator or runner.

It is distinct from the privileged Platform controller.

A target-local runner may:

- receive app-scoped desired state;
- validate its grant;
- render local container configuration;
- start or stop approved application runtime;
- report machine-readable status.

It cannot create infrastructure authority or grant itself new Platform resources.

Artifact transfer and delivery of app-scoped desired state use existing
Platform resource mechanisms and application-owned tooling. This delivery
does not require a separate shared application component.

### Application presence and retained data

The Instance declares whether an application is desired.

Removing an application does not implicitly authorize destruction of durable user data.

Durable datasets and reconstructable runtime state are distinct.

Data destruction is an explicit operation.

Application backup, promotion, and runtime repair remain app-specific where necessary.

## Layer 4: SDN (Software Defined Network)

### Zones, realms, and capabilities

Workload zones are:

- `bak`;
- `dmz`;
- `iot`;
- `usr`.

`ops` is control-only.

Application manifests cannot request normal workloads in `ops`.

External network realms include:

- `wan`;
- `household`;
- `admin`;
- `ap-uplink`.

The Instance declares which connectivity capabilities are available and enabled for each box.

Applications request symbolic flows.

The Platform resolves those requests into concrete:

- interfaces;
- IP addresses;
- router policy;
- VM firewall rules;
- Tailnet grants.

Enabling a box capability does not itself open an application port.

A concrete application flow must also be authorized.

Unknown resource fields, unsupported capabilities, and missing required capabilities fail closed.

<a id="wan-uplinks"></a>
### WAN uplinks

Two machines of a box have an address on the upstream LAN: dom0 and the
router. The upstream DHCP server shows them as `<box>-dom0` and
`<box>-router`. All other machines sit behind the router.

- The router is the gateway of all VMs. Its WAN address carries their
  traffic after the router firewall and NAT.
- Dom0 has its own WAN address because it is the management path to the
  router. The router is a guest of dom0, and the guardian replaces it through
  the Tailscale of dom0. A dom0 behind its router would lose its remote path
  when the router fails: a bad image, a crash or a failed update. Only the
  NanoKVM would remain. A dom0 update also reboots dom0 before the router
  starts, and the guardian verifies dom0 in this period. On the WAN, dom0
  listens only on the Tailscale UDP port 41641, which accepts only
  authenticated peers. It does not forward packets and runs no OpenSSH server.
- The ops VM has no WAN address. The router decides its public traffic, as
  for the other VMs; see [controller network](#controller-network). Ops
  reaches its dom0 on `br-ops` without the router. When the router of a box
  fails, its ops also loses the Tailnet, and the guardian on the other box
  repairs the router through dom0.
- `<box>-air`, `<box>-vpn-egress` and the application VMs use the router as
  their gateway.

Both WAN clients must notice a change of the upstream LAN; see
[WAN uplink change](#wan-uplink-change).

### Flow control inside a zone

A zone is a network segment: one bridge, one subnet and one router interface.
It has no shared VM. With one VM for each connector, VMs of different
maintainers share a zone bridge.

The attacker in scope is a compromised connector VM. It must not reach another
VM of its zone, or use the address of another VM. The nftables table
`bridge klokast` of dom0 enforces this for each guest port on each bridge:

- A guest port exchanges frames only with a port of the router. This also
  separates the VMs from the devices on a physical port of the zone.
- Each frame and each ARP message of a guest carries its declared MAC address,
  and its declared IPv4 or IPv6 address. dom0 drops other frames before the
  bridge learns their source. The gateway can also use a public IPv4 source
  address, because it answers a
  [redirected connection](vpn-egress.md#router-redirection) with the address
  of its destination; it cannot use the address of another VM.
- A guest port without a declared address gets no network. The start of that VM
  fails, and the error names the VM.

The Xen script `vif-bridge` runs the hook
`/etc/xen/scripts/vif-post.d/klokast-zone-ports.hook` for each guest port before
the guest starts. The hook runs `/usr/local/sbin/klokast-zone-ports apply`, which
builds all rules again from the running guests in xenstore, under a lock, and
replaces the table in one step. A connector VM declares its address in the
`ip=` of its Xen `vif`, from the compiled plan. The addresses of `ops`, `air`
and the gateway are fixed (`/etc/klokast/zone-ports.json`, from the inventory
policy). `klokast-zone-ports check` compares the live rules with the running
guests; the dom0 health check runs it.

Because dom0 makes the source address authentic for the flows inside the box,
a router rule can name one VM, not only a zone. No resource type declares a
flow between two VMs of one zone, so the router needs no change: such traffic
stops at dom0. A future type for it also needs `proxy_arp_pvlan` on the zone
interface of the router, because the VMs do not hear the ARP requests of each
other.

These rules do not separate a VM from dom0 itself on `br-bak` and `br-ops`,
where dom0 has an address. dom0 listens there only on the Tailscale UDP port.
Flows over the Tailnet
do not pass through the router; the
[Tailnet policy](#overlay-management-plane) controls them.

### Overlay management plane

Tailscale is the current overlay and remote-management network.

Most application containers inherit their VM's network identity.

A container receives a separate Tailnet identity only when an independent identity or ACL boundary is required.

Current Platform identities include roles such as:

- operator;
- controller;
- development agent runtime, in development only;
- dom0;
- VM;
- out-of-band recovery;
- app-specific identities.

Application identities must not use control-plane tags that would give them infrastructure authority.

The Platform derives the tag `tag:app-<name>` of each
[connector](connectors.md) application from its Instance name. Only the purpose
`app` of `ts-authkey-mint` mints it, for one VM and with no other tag. Tailscale
refuses the key unless the Tailnet policy gives `tag:ops` the tag.

The policy declares the tags of the connectors that the Instance declares. It
grants only the access that their compiled manifests request: the TCP ports of
their own VMs, and the web exit through a connector that is an
[exit node](connectors.md#flows).

The policy denies traffic between two application tags: no manifest can name
another application. The VMs of one application on different boxes reach each
other only on the ports of a [grant with the source `self`](connectors.md#flows).

The overlay provides connectivity and identity transport. It does not itself define Platform authorization.

Controllers check the SSH host key of each Tailnet host against the Tailscale
network map, which comes from the authenticated control plane. `tailscale ssh`
uses the same source. Ansible and the controller wrappers use
[`platform-known-hosts`](cli-tools.md#platform-and-controller-wrappers) as the
OpenSSH `KnownHostsCommand`, with strict checking and no `known_hosts` file. A
controller does not trust a key on first use and keeps no copy. The file
`/etc/ssh/ssh_config.d/20-klokast-tailnet-hosts.conf` applies the same rule to
every other `ssh` on the controller: it expands a short name to the MagicDNS
name and then reads the key only from `platform-known-hosts`. For GitHub, a
controller reads only the pinned RSA key in its root file
`/etc/ssh/ssh_known_hosts`. The `known_hosts` file of the runner account
`agent` holds only that key; its convergence removes every other line. A replaced
machine publishes its new key in the map. A host that publishes no key, or a
name that does not select exactly one peer, stops the connection. The Tailscale
control plane remains the source of these keys: Tailnet Lock is not enabled.
Bootstrap and NanoKVM paths keep their own rules.

<a id="via-derp"></a>
A Tailnet path is *via-DERP* when its packets go through a Tailscale DERP
server. Every other path is *not-via-DERP*. Routers and NAT devices on the way
do not change this. A path through other Klokast machines is also
not-via-DERP, for example an SSH hop through an ops VM or a Tailscale peer
relay on a Klokast machine. Do not use the word "direct" for a Tailnet path;
`tailscale ping` uses it with another meaning.

Paths between Platform machines must be not-via-DERP, because each DERP hop
adds much latency. Each controller needs a not-via-DERP path to the dom0,
router and ops of the box that it owns and of the box that it guards. A
machine needs an IPv6 address only where that address prevents a via-DERP
path. Experience shows that an IPv4 path to or from a box in China often goes
via-DERP. `vpn-egress` has only private IPv4 behind two NATs for peer traffic, so
a path from another box usually goes via-DERP. The runners and the connector VMs
also have a private IPv6 ([runner](#runner-ipv6), [connector](#connector-ipv6)). A remote controller's Ansible connection to such a guest goes
through SSH forwarding on the guest's same-box ops, with the same host key
check on both hops. Tailscale SSH on the guest sees the ops identity, which
has the same `tag:ops` policy. Controller code that runs `tailscale ssh` itself
does not use this hop. `platform-check --target paths` reports a via-DERP path from the
controller to the dom0, router or ops of a box, or from the same-box ops to a
guest. The nightly owner run makes this check for its own box, and the nightly
guardian run for the box it guards, after their updates; `kk status` shows
each path that is not not-via-DERP.

<a id="isp-firewall-traversal"></a>
Tailscale does the firewall traversal. An ISP gateway needs no IPv6 firewall
pinhole for it. The two ends exchange their endpoints through DERP, and then
each end sends to the other. The stateful IPv6 firewall of each ISP gateway
then admits the replies. Thus the first packets of a new path go via-DERP for a
short time. Do not add a pinhole: it lets any Internet host send to the
machine, and it stops matching when the ISP changes the prefix. Evidence
(2026-12-14): with no rule on the Huawei gateway of k001, a new path between
`k001-router` and `k002-router` went not-via-DERP over IPv6 UDP 41641 in both
directions.

<a id="path-performance"></a>
`platform-tailnet-perf --to BOX-ROLE` measures the path from the controller to
one dom0, router or ops. The path passes when, after its first not-via-DERP
reply within 30 pings, no reply goes via-DERP, at most 1 % of the pings are
lost, the transport changes at most twice, the p95 latency is at most 50 ms
above the median, and Tailscale SSH carries at least 5 Mbit/s each way, as the
median of three transfers. One transfer on a long path is sometimes ten times
slower than usual. Each limit is an option of the command.

<a id="cross-box-capacity"></a>
Normal capacity between Europe and China. Use these figures to place
applications and to read health reports. Measured 2026-12-14 between k002
(France) and k001 (China), not-via-DERP, one TCP flow through Tailscale SSH,
at 16:20Z and 23:20Z:

| Direction | Throughput | Round trip |
|---|---|---|
| Europe to China | 20-31 Mbit/s (about 3 MB/s) | 215-295 ms |
| China to Europe | 20-31 Mbit/s (about 3 MB/s) | 215-295 ms |

The two directions are about equal. One transfer in about four at 16:20Z
carried only 1-3 Mbit/s; this is normal. A via-DERP path carried 0.5-1.4
Mbit/s in one direction, so a median below 5 Mbit/s or any via-DERP path is a
fault; see [via-DERP](#via-derp). For an application, each request that
crosses between the boxes costs about 250 ms, and 1 GB takes about 5 minutes.
Put an interactive service in the box of its users. To measure again, run
`platform-tailnet-perf` from both controllers and update this table.

## Special nodes

### 1. `og`

`og` is the trusted deployment MacBook used by the human to manage the Platform.

It is the root user-interaction point for high-authority decisions.

The human command interface on `og` is
[`kk`](../klokast-dev/README.md#application-commands-with-kk).
It is intended to provide human-understandable operations such as:

- add a box;
- install an application;
- approve a new application capability;
- admit a new production Platform release;
- perform recovery actions.

High-authority operations should use strong local user authentication, preferably hardware-backed and biometric where available.

The human authorizes semantic intent rather than generated nftables, Ansible, Xen, or shell implementation details.
In production, `kk` calls only named Platform operations; see
[production](platform-lifecycle.md#production).

`og` may also use direct console or operator access for recovery.

No AI agent inherits those human recovery permissions.

### 2. `<cloud>-ops`

`<cloud>-ops` is a temporary or optional cloud-hosted infrastructure machine.

During bootstrap it may temporarily host:

- a controller;
- the development agent runtime, in development only.

When controller authority moves into `<box>-ops`, the cloud machine must lose controller-private state and controller credentials.

If retained as a development agent runtime, it receives only the permissions of that role. A production deployment has no such runtime.

A cloud host must not stay in Instance `controllers` after its controller role ends. A cloud guardian of a one-box Platform is a controller; see [one-box Platform](#one-box-platform).

### 3. Out-of-band access

`oob` is the NanoKVM device used for pre-boot and emergency recovery.

It supports:

- BIOS/UEFI interaction;
- bootloader interaction;
- local console access;
- virtual USB media;
- bootstrap and recovery ISO loading.

It is operational recovery infrastructure rather than a normal application or controller execution environment.

The human may physically move the device between boxes when needed.

# Persistence

Persistent state is divided by purpose and authority.

### Public Platform implementation

`klokast/klokast-box` contains:

- generic Platform implementation;
- schemas;
- Platform tools;
- automation;
- templates.

It contains no application; see [application connectors](connectors.md).

In development, a deployment may execute directly from mutable Platform source.

In production, source existing in this repository has no privileged authority until it belongs to the Platform release admitted for that deployment.

### Private Instance repository

The Instance repository contains deployment-specific durable desired state.

It is not:

- an audit log;
- observed runtime state;
- secret storage;
- arbitrary executable Platform code.

Authority-expanding Instance changes require the applicable human authorization.

Routine reconciliation does not require the human to re-authorize the concrete operations needed to implement already-authorized Instance state.

`klokast-box` defines the public Platform implementation and the capabilities Klokast deployments can provide.

Each deployment has a private **Instance**, stored in `klokast-instance.json`, describing its desired state: boxes, placement, applications, capabilities, and other deployment-specific policy.

The Instance contains intent, not executable Platform code or observed runtime state. The Platform validates and reconciles that intent according to the currently admitted Platform release.

### Public download sources

The Platform derives public download sources from each box's validated
Instance `country`. Source endpoints belong to the public Platform
implementation. Instance contains the country, not mirror URLs. Generated
inventory supplies the selected sources to the target's installation tasks.
Only the selected box's settings and public inputs are needed on the
controller of that box; its private Instance repository is not replicated for downloads.

A controller gets its `community.general` archive as `smith`. When
the inventory of the operation declares it a client of its same-box VPN
gateway, it downloads the archive through that gateway, then once directly if the
gateway attempt fails; see
[controller public downloads](vpn-egress.md#controller-public-downloads).
The download task makes a maximum of four such attempts. `root` installs an
archive only when it agrees with the SHA-512 that the guardian froze.

Alpine mirror selection runs on the box, once during setup, after a location
change, or on explicit refresh. It reads the official list
`https://mirrors.alpinelinux.org/mirrors.json` and keeps the HTTPS mirrors of
the form `https://HOST/alpine`, which the repository rewrites support. One
small request to each mirror orders them by first-byte time. Bounded index
downloads from the eight nearest select a primary and a fallback by transfer
speed; ping alone does not measure transfer performance. If fewer than two of
them pass, the next eight are sampled, and so on through the answering list,
so a box in China can select a mirror outside mainland China or the CDN when
the mainland mirrors are stale (2026-12-15). A missing country does not prevent
selection. Normal downloads reuse the saved choice without periodic probes. A
failed image input download measures again; see
[Alpine mirror selection](platform-updates.md#alpine-mirror-selection).

APK signatures reject changed packages from any mirror. The attacker in scope
for selection is a stale or malicious mirror that serves an old signed index
and so holds back security updates without an error. A sampled mirror is
selected only if the first 4 KiB of both indexes, which hold the Alpine
signature, equal those on `dl-cdn.alpinelinux.org`. Two small range requests
read that reference, so a slow CDN path does not prevent the check. A mirror
can publish a new index before it has copied the packages: a sampled mirror
must also serve the three most recently built packages of each index (small
range requests). On a box
with a maintained domain list, the gateway sends the catalog and reference
requests through the VPN, because the official sites are not reliably
reachable from every country; see `PLATFORM_DOWNLOAD_HOSTS` in
[the gateway document](vpn-egress.md). If fewer
than two current mirrors pass, the previous choice stays, and the error names
the result of each sampled mirror.

The saved choice records the country that it was measured for. When Instance
`country` differs, the choice is stale: run the selector again as `smith`
(`/usr/local/libexec/alpine_mirrors.py --initialize`); controller verification
fails until it does. After a new primary, apply it
to the other hosts of the box with `ansible/playbooks/66-alpine-mirrors.yml`.
A location change does not change the VPN egress gateway or its routing
profile.

The controller keeps this observed choice at
`/var/lib/klokast/download-sources/alpine.json`, backed by its retained data
volume. It does not belong in Instance or in dom0's persistent configuration.
The volume is separate from the controller OS root. Replacement reattaches
the same LV and filesystem UUID; generation retirement must never delete it.
The first consumer is mirror-selection state. Other controller state keeps
its existing preservation contract until explicitly migrated.

Ansible passes the selected mirror to host repository configuration and to
containers that install Alpine packages. Image builds use the mirror of the
box where downloads occur. Container runtime downloads use their host box's
choice. Alpine requests use direct HTTPS, outside the web proxy. Repository
branches, upstream signing keys, APK signature verification, frozen input
checksums, and image qualification remain binding. An image build reads the
newest stable branch from the release record of the same mirror
(`latest-stable/releases/ARCH/latest-releases.yaml`): the official Alpine
sites are not reachable from every country, for example from China. A
transport failure fails the build with its native error; no other mirror
replaces the selected one for that download.
No new daemon or scheduled benchmark is required.

Country selects transport, not package versions or controller authority.
Each box can resolve recent versions independently. Further package and
container registry sources must use explicit Platform mappings and retain
their upstream verification rules. Container mirror mappings are not yet
implemented.

### Controller secrets

Each controller's credentials and secrets remain outside Git, under controller-owned storage such as `/etc/klokast` or another root-protected location.

The development agent should not receive raw credentials when a brokered operation is sufficient.

### Controller operational state

Generated state such as:

- observations;
- dynamic inventory;
- audit records;
- temporary build state;
- recovery information;
- rollback material

belongs in controller operational storage such as `/var/lib/klokast`.

Generated state does not become desired-state authority.

### Application storage

User-service data remains in application-specific persistent storage and follows the retention, backup, and recovery rules of the corresponding application.

### Operations journal

Short operational notes and agent handoffs may use the [operations journal](operations-journal.md) of each controller.

The journal provides context only and grants no authority.

Platform site time is `Etc/UTC`.

# Platform lifecycle

The lifecycle model has two modes: development and production.

## Development

Development is intended for rapid Platform iteration.

The development agent and human developer may modify privileged code and automation directly.

A development deployment may execute from a mutable source tree.

The production Integrity-TCB guarantee does not apply.

Development should therefore use credentials and assets appropriate to that reduced guarantee.

## Production

Production executes only an admitted Platform release.

The admitted release contains the privileged Platform implementation, including relevant:

- executors;
- compilers;
- schemas;
- playbooks;
- automation.

Production has no AI agent. Schedules, Platform checks and human commands invoke the operations of that release.

A new Platform release changes the Integrity TCB and requires human admission.

Development work may produce a release that is later admitted to a production deployment, but a production deployment does not become development by changing a runtime flag.

See [Platform lifecycle](platform-lifecycle.md).

# Desired-state and Apply flow

The Platform separates four concepts:

1. **Platform implementation** — which privileged mechanisms exist;
2. **Instance desired state** — what this deployment is authorized to contain and permit;
3. **Observation** — what currently exists;
4. **Apply** — execution (using Platform syscalls) that reconciles authorized desired state using the allowed Platform implementation.

Conceptually:

```text
                       human
                         |
          +--------------+--------------+
          |                             |
   admits Platform                 authorizes durable
      release                       Instance authority
          |                             |
          v                             v
 approved Platform              authorized Instance
 implementation                    desired state
          |                             |
          +--------------+--------------+
                         |
                         +------ observed runtime state
                         |
                         v
                       apply
                         |
                  validate operation
                         |
                         v
               approved automation
                         |
                         v
                     runtime
                         |
                         v
              observation + audit
```

Apply may be initiated by:

- the development agent, in development only;
- a human command;
- scheduled automation;
- the Klokast application;
- recovery workflows;
- other approved Platform mechanisms.

Apply does not create new authority.

If the requested result needs a capability not authorized by current policy, the operation stops and requests the appropriate human authorization.

Apply also does not decide which Platform code is trusted.

In production, if an operation requires a privileged mechanism not present in the admitted release, the operation stops and reports the gap. The development agent writes the missing code in a development deployment. That code becomes executable in production only through a new human-admitted Platform release.

Routine operations inside existing authority require no additional human authorization.

Examples include:

- recompiling and applying firewall policy;
- replacing or restarting a failed service;
- A/B updating an application container;
- renewing certificates;
- running backups;
- applying routine package updates;
- restoring authorized state after drift.

See:

- [Apply specification](apply-specification.md)
- [Threat model](threat-model.md)

# External dependencies and trust boundaries

| External system | Trust boundary |
| --- | --- |
| GitHub | Hosts public Platform source and private Instance source. A public branch does not become production Platform authority by itself. Production code authority comes from Platform-release admission. Private Instance changes remain subject to Instance authorization policy. |
| Tailscale | Provides overlay connectivity, identities, and remote-management transport. Tailnet membership does not by itself grant arbitrary Platform mutation authority. |
| Cloudflare Tunnel | Provides optional public ingress through approved DMZ connectors. Tunnel credentials do not grant controller authority. |
| Cloud providers | May provide bootstrap compute or optional development agent runtimes. The provider controls its hosted machine; controller authority exists only while the machine has that explicit role. |
| Package and image providers | Supply software executed within defined Platform scopes. Their release/authentication mechanisms are part of the supply-chain trust accepted for that scope. |
| Connector repositories | Supply application code that the family admin selects. The Platform verifies the maintainer signature of the pinned commit and contains the connector to its approved capabilities; see [application connectors](threat-model.md#application-connectors). |
| Off-platform storage | May store encrypted recovery and backup data. It should not receive plaintext or general Platform authority. Development exception: the plain-text [copy of the journal](operations-journal.md#copy-of-the-journal). |

External-service credentials remain outside application workloads and, where practical, outside the development agent.

# Initial Platform deployment

Bootstrap establishes the first controller and permanent box identities.

Typical flow:

1. The trusted Mac starts the Platform bootstrap workflow.
2. A temporary `<cloud>-ops` machine may initially host the controller and, in development, the development agent.
3. The controller loads the generic [bootstrap ISO](platform-deploy.md#bootstrap-iso) on the NanoKVM.
4. The box boots the installer and exposes its local onboarding interface.
5. The human selects or confirms the box identity and authorizes onboarding.
6. The box receives a temporary bootstrap network identity.
7. Platform automation installs the diskless Alpine/Xen host.
8. The bootstrap media is detached.
9. The box boots its permanent dom0 environment and receives its final identity.
10. The controller provisions the router and required service VMs.
11. `<box>-ops` becomes the normal controller location and the temporary controller is fenced.
12. Any retained cloud machine is reduced to its intended non-controller role.

A production bootstrap installs an admitted Platform release.

A development bootstrap may operate directly from development source.

# Cybersecurity

Cybersecurity is a primary design constraint of the Platform.

The normative trust model is defined in [Threat model](threat-model.md).

The central rule is the [design principle](threat-model.md#design-principle) of the threat model.

The **Integrity TCB** contains the minimum components whose compromise can redefine or bypass Platform security policy.

Typical members include:

- dom0 and Xen;
- router enforcement;
- privileged controller components;
- Platform policy, compiler, and executor code;
- approved privileged automation;
- infrastructure credentials and authorization keys;
- the production code-admission mechanism.

User workloads are outside the Integrity TCB.

Production has no AI agent; see [No AI agent in production](threat-model.md#no-ai-agent-in-production).

Applications and user agents may request capabilities but must not directly control:

- dom0 or Xen;
- router or infrastructure firewall policy;
- Platform credentials;
- infrastructure identities;
- privileged Platform code.

The Platform additionally recognizes a separate **Financial TCB** for workloads such as Bitcoin and Lightning where compromise can authorize spending of financial assets.

The Financial TCB is not defined by ordinary Platform isolation alone and must be minimized according to the custody/signing architecture of the financial service.

The Platform favors:

- virtualization and isolation;
- least privilege;
- a small Integrity TCB;
- deterministic privileged mechanisms;
- bounded semantic APIs;
- autonomous operation inside already-authorized boundaries;
- backups and recovery;
- fail-closed handling of unknown authority.

Security mechanisms should be introduced where they preserve a real trust boundary rather than to add ceremony to routine operations.

### RG LAN printing

A box can authorize `rg-lan` with an explicit private IPv4 subnet. When the
`print-server` application's `lan-printing` feature is enabled, membership of
that subnet on the residential gateway interface authorizes print submission.
This grants no CUPS administration. A malicious LAN client can submit unwanted
jobs; this is the accepted scope of LAN printing. Router and backend firewalls
contain that client to the declared CUPS endpoint. The low-trust printer remains
on IoT and cannot change these permissions.

The Platform compiler owns Avahi configuration and narrow IPP forwarding on
`<box>-router`. Avahi runs only when requested, publishes on the residential
gateway interface, and does not reflect multicast between networks. It
publishes only the IPv4 address, because only IPv4 is forwarded. The compiler
targets the print-server connector VM on TCP 631. The LAN files of a router
serve all applications, so a plan for one application also builds them from
the others. CUPS accepts the
declared LAN subnet; administrative endpoints remain local. Existing family
Tailnet grants authorize overlay printing.

Print service identities use `<box>-print` on Tailscale and
`<box>-print.local` for Bonjour. The physical device uses `<box>-iot-printer`.
Router replacement reconstructs discovery, forwarding and DHCP configuration
from frozen Platform and Instance inputs.

### Connector VMs

The VMs of [connectors](connectors.md#image-recipe), for example the
[exit node](#exit-node) and the print server `klokast/klokast-print`, share one
disposable lifecycle: an owning-controller build in a networkless Xen builder,
a read-only OS root, management through Xen and external checks only, a fresh
identity at each rebuild, and no image rollback. Dom0 never mounts the guest
filesystem. The
[connector VM image lifecycle](platform-updates.md#connector-vm-image-lifecycle)
describes it. Their health check reports only; it never stops or starts a VM.

The controller sits behind the router and has no path to the home LAN; see
[controller network](#controller-network).
The print-server connector, `github.com/klokast/klokast-print`, has
`bin/print-lan-check`: it runs the Bonjour and IPP check of
[RG LAN printing](#rg-lan-printing) from a computer in that LAN.

### Exit node

`<box>-exit` is a Tailscale exit node: the VM of the connector `exit-node`
(`github.com/klokast/klokast-exit`), in the DMZ zone. Granted Tailnet members
send web traffic through it, and web sites see the box's public IPv4 address.
The connector supplies the filter of the forwarded traffic and the service that
enables IPv4 forwarding; the Platform builds the VM like any
[connector VM](connectors.md#image-recipe), with no login, SSH, escalation
tool or package manager. It holds no data and no Platform credential.

The named attackers are a compromised or misused exit client, a compromised
VM kernel or connector, and a hostile web destination. The Platform enforces
two filters that the VM cannot change. The Tailnet grant allows only TCP 80,
TCP 443 and UDP 443 to the internet. The router WAN grant allows only the
ports of the manifest to public destinations: it rejects private,
shared-address, Tailscale, loopback, link-local, multicast and reserved
destinations. A client therefore cannot use the exit to reach the household
LAN, the box router, other zones or Tailnet peers. The VM forward chain of the
connector repeats these limits. Tailscale answers the DNS of an exit client
only if the Tailnet grant allows that client TCP 53 to the internet, so the
grant also lists TCP 53; the VM resolves it through its zone router and does
not forward it. There is no IPv6 exit. Web traffic leaves from the box's
residential address; activity of a granted member can be attributed to that
household.

The policy template owns who can use the exit: `group:operators` and
`group:family`, through `via` with the tag of each connector VM that declares
`tailnet_exit_node`. The renderer writes this grant only when such a VM
exists. The policy auto-approves the exit routes of these tags, because each
rebuild enrolls a new identity; only the controller enrolls a connector tag,
with `ts-authkey-app`. The VM cannot change its grant, ports or approval.
Revoke access with `kk connector remove`, or retire the VM; both take effect
without a guest login.

### Operator request interfaces

The MacBook `kk update` and `kk status` commands and the runner
`air-update` command request existing controller workflows through SSH. They
use the existing development controller authority. They add no listener,
credential, Tailnet rule or persistent state, and they cannot bypass the checks
of the workflow that they start. A compromised runner or MacBook can misuse its
existing development-controller access. See
[request interfaces](controller.md#request-interfaces). These are development
interfaces; production rules are in [production](platform-lifecycle.md#production).

### Guest image and enrollment

Each Platform VM image contains SSH client tools but no OpenSSH server. This
rule applies to the runner, the router, the VPN gateway and the controller. Tailscale SSH is the
only remote maintenance path. The dom0 Xen console, reached through NanoKVM, is
the recovery path when a guest cannot connect to the Tailnet.

Each image except the controller image also contains no runtime APK
executable, so nobody can add a package outside the image builds. OS and
package updates replace the image. The controller image keeps APK only to
resolve, download and verify the packages of new images; see
[image packages](platform-updates.md#image-packages-and-enrollment-transport).

First creation of the runner, the VPN gateway and the controller uses one
enrollment transport. The role selects the existing broker
and tags, and no role can select another:

| Role | Broker | Tags |
| --- | --- | --- |
| `vpn-egress` | `ts-authkey-vm` | `tag:vm`, `tag:vpn-egress` |
| `air` | `ts-authkey-airunner` | `tag:airunner` |
| `ops` | `ts-authkey-ops` | `tag:ops` |

The executing controller obtains a single-use key. OAuth credentials stay on the
controller. Dom0 delivers only that key on a temporary read-only RAM-backed
Xen disk. The result binds the attempt, configuration checksum and Xen UUID.
Verify the device ID and UUID through Tailscale SSH before enabling autostart.
No underlay SSH listener, bootstrap public key or router flow for port 22 is
used. A compromised workload must not select another role or obtain controller
credentials; Xen, the fixed role checks in the guest and on dom0, and the
existing broker enforce this boundary. The repository has no first router
installer; see [provisioning and boot recovery](platform-updates.md#provisioning-and-boot-recovery).
