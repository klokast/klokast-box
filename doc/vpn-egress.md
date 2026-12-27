# Shared VM VPN egress

Run from `~/src/klokast/klokast-box` as `smith` on the owner of the box; see
[controller authority](architecture.md#authority).
[Instance](klokast-instance-specification.md#shared-vm-vpn-egress) declares the
gateway. The [architecture](architecture.md#box-vpn-egress)
owns its authority and trust boundaries. This service is separate from the
household LAN VPN.

Mihomo runs as the unprivileged `vpn-egress` account. Its listeners bind the
DMZ address; its management API binds loopback. The guest firewall accepts
only the router address: it redirects TCP/UDP port 53 of the router to DNS
port 1053, so the service needs no new process capability. Mihomo opens no
proxy port: its only listeners are DNS port 1053 and the redirection port. Through [router redirection](#router-redirection), the public TCP
and the DNS of all VMs of the box go through the gateway, whatever the
settings of the program. Their local and Tailnet paths stay available. The gateway has no TUN device, subnet
advertisement, exit-node role or packet-forwarding role.

Before the first deployment, replace the controller so that it has the current tools, and run
`doas /usr/local/sbin/platform-maintenance network` to install the gateway tag
ownership through the normal Tailnet policy workflow. Gateway deployment
reconciles its compiled rules through the existing resource includes.

<a id="private-record"></a>Instance `vpn-egress.subscription-ref` selects the
private controller record `~/private/klokast/REF.yml`; the default is
`openclaw-vpn`. It holds exactly `schema_version: 2`, `enabled: true`,
`subscription_url` and `controller.secret`, the API secret of Mihomo (24 to 128
letters, digits, `-` or `_`). The URL is printable ASCII without spaces or
braces: both values go to Ansible variables, and Ansible renders a template in
them. The reader refuses any other key or value. No secret belongs
in Instance or public Git. The public tree pins the Mihomo release archive
(`MIHOMO` in `ansible/lib/platform_vpn_egress.py`: version, URL and SHA-512),
because a retained private file must not select code
([controller compromise](threat-model.md#controller-compromise)). The
controller verifies the archive checksum. Preparation downloads use its IPv4 web path, with size limits and a
90-second total timeout; private URLs pass to curl through stdin. It retains the protected source record for reconstruction and installs
the subscription URL in `/etc/vpn-egress/config.yml`, readable by the proxy account.
Subscription credentials and downloads do not pass through a runner.
Public domain-list preparation uses the controller's existing
[public download path](#controller-public-downloads). Each attempt validates
the list before the controller caches it. Errors distinguish a failed download
from an invalid list without printing response content.
The guest cache and logs are private. Errors follow the
[clear error rule](../AGENTS.md#clear-errors): they show the native cause, and
replace the subscription URL, the API secret and relay credentials. A YAML
error in a private file gives its line and column only.

```sh
ansible/bin/platform-vpn-egress deploy --box k001
ansible/bin/platform-vpn-egress configure --box k001
ansible/bin/platform-vpn-egress verify --box k001
ansible/bin/platform-vpn-egress verify --box k001 --exercise
ansible/bin/platform-vpn-egress status --box k001
ansible/bin/platform-vpn-egress health --box k001
ansible/bin/platform-vpn-egress check --box k001
ansible/bin/platform-vpn-egress refresh --box k001
ansible/bin/platform-vpn-egress list --box k001
ansible/bin/platform-vpn-egress select --box k001 --server ID
```

For first creation, `deploy` builds or reuses a qualified `vpn-egress-alpine-v1` image on the target
box, clones it through the infrastructure guest workflow, enrolls the VM
through the [common enrollment transport](architecture.md#guest-image-and-enrollment),
installs the proxy, verifies public HTTPS and private-target rejection, then
converges client settings. The image has no OpenSSH server and the router gets
no bootstrap rule. Run `deploy` again to resume a failed enrollment; it does
not issue a second key for a recorded attempt. Image preparation can reuse same-box package downloads. Native APK checks
those bytes against the newly fetched signed indexes before reuse; it does not
reuse old indexes or transfer package caches between boxes.
The template contains the base Alpine services, nftables, Python and the
qualification tools. It has no container runtime; only the proxy and normal VM
services are enabled.

The service account and its primary group are both named `vpn-egress`.
Its home is `/var/lib/vpn-egress`, its shell is `/sbin/nologin`, and it has no
additional group memberships.
`configure` sets and verifies this layout, including for an existing account;
Alpine's Ansible user module alone does not change an existing primary group.
The account UID and numeric file ownership remain unchanged. Replacement
uses the recorded numeric identities and recreates account definitions from
policy. An explicit rebuild can repair home, shell and managed-service drift.
Conflicting numeric ownership stops reconstruction.

VPN image qualification runs the production finalizer and OpenRC script with
synthetic account and file data in the existing networkless test VM. It seeds
extra packages, changed service files and unrelated state on the old fixture.
It checks that reconstruction removes them, retains allowed identity, refuses
account conflicts, starts the approved service and passes a second boot.
The service process in this fixture only checks file access and identity; it
does not contain subscription credentials or test proxy traffic. The separate
native Mihomo tests and live gateway checks cover proxy behavior.

`verify --exercise` runs on the owner of the box. It briefly stops the proxy
and checks from the controller, which the router sends through the gateway,
that public HTTPS fails and that no resolver, public resolvers included,
resolves a fresh public name. It restores the proxy in an Ansible `always`
block, reboots only the gateway, then repeats the public and
private-destination probes. It holds the installation lock.

`configure` converges an installed gateway, its network rules, and client
settings from the protected source record and qualified artifacts. It uses the same controller
authority and installation lock as deployment. It does not prepare an image
or replace an existing subscription cache. It downloads and validates a new subscription copy and the selected domain
list on the controller; the gateway receives the subscription only when its
cache is missing. Use it after changing Platform implementation.
It preserves the installed routing profile. Profile edits apply only at guest
creation or replacement. Replace the controller before using new Instance
fields, so that its CLI knows them. During migration, configure can record an existing profile only when
the live values equal Instance and the guest UUID matches its protected assignment.

Mihomo's HTTP proxy provider `relays` has no download timer: it downloads the
subscription only when the [relay check](#relay-check) renews the list. The VPN
group does not use it directly: it uses the file provider `ordered`, which
holds the same relays in the [relay order](#relay-order).
Downloads use direct HTTPS. Both
the controller and native provider send `User-Agent: clash.meta` to request the
same Clash YAML subscription format. An exact
DNS policy for the subscription hostname uses the installed bootstrap resolvers,
so the initial download does not require a working relay. Platform policy permits
subscription HTTPS on TCP 443 and 5000; the provider cannot add other ports. The grants of an application add ports:
see [router redirection](#router-redirection).
Controllers also receive TCP 5000 for seed downloads while a gateway is declared.
Deployment and configuration establish this network policy before fetching a seed. Provider redirects
must remain reachable under the existing guest and router firewall rules.
The native provider imports proxy definitions only. Native exclusions retain
SS, Trojan, VMess, VLESS and Hysteria2. The VPN group disables client UDP;
Hysteria2 ignores the per-server UDP override. Provider overrides also clear
subscription-supplied dialer, interface and routing-mark settings. Reserved group
names and direct/DNS/reject proxy types are excluded. Native parsing replaces the
old controller field allowlist. Guest and router firewalls enforce private-network
rejection and permitted transport ports even when subscription fields change.
Review exclusions when qualifying a new Mihomo version.
A fixed fallback payload keeps the VPN group nonempty if its subscription cache
is missing or damaged and downloading fails. It contains one unusable SS entry
on loopback port 1, which the service firewall rejects. Native subscription data
replaces this placeholder when loading succeeds. This prevents Mihomo v1.19.25
from selecting its built-in direct fallback for an empty group.

`check` runs the [relay check](#relay-check). `refresh` renews the list now,
then runs the same check. Neither restarts the service nor
runs deployment probes. The native provider retains its loaded list on download
or parse failure. It has no retry timer: the next check tries again. `status`
reports update time, server count, selected relay and existing test history; it
requests no test. The three commands, and `list` and `select` of the
[manual relay selection](#manual-relay-selection), use
`/usr/local/bin/vpn-egress-relays` on the gateway, which `configure` installs.

The cache is `/var/lib/vpn-egress/proxies/<URL-SHA256>.yaml`. Before creation or
replacement, the controller downloads an initial YAML list and validates it with
the pinned Mihomo parser and the same filters and overrides. It freezes the seed
and its download time with the operation inputs before stopping the old VM.
A fresh root receives that seed. Ordinary convergence preserves an existing
cache and its age. URL changes use a different cache path. Mutable list contents
do not enter the desired configuration signature. Frozen unfinished operations
retain their original seed and implementation. The cache age is the list age
for the relay check, also after a reboot or a replacement.

Routing uses Mihomo's native domain rule provider and the maintained list
selected by the installed Instance routing profile.
No application domain list is hard-coded in the Platform. The provider
downloads its list on first start and updates it every 24 hours through the VPN.
Its reconstructable cache is `/var/lib/vpn-egress/rules/<URL-SHA256>.yaml`.
A different URL has a different cache. A null URL omits the domain provider and selects direct web access.
An update failure retains the last usable list. Verification requires a loaded, nonempty list when a URL is selected. List matches use the VPN; other public destinations use the
gateway's direct Internet connection. This is list-based routing, not a
per-request reachability test. Private destination rejection has priority
over the maintained list. Redirected connections to `tailscale.com` names
use the direct path; the gateway rejects them on any other inbound. With a list, the public download
hosts of Platform tools use the VPN even when the list omits them, because
China blocks or poisons them on the direct path: `pkgs.tailscale.com` (signed
Tailscale archives for image builds) and `ansible-galaxy-ng.s3.dualstack.us-east-1.amazonaws.com`, the storage to
which `galaxy.ansible.com` redirects `community.general` archive downloads.
The official Alpine hosts `alpinelinux.org` (branch support dates),
`secdb.alpinelinux.org` (security fixes), `mirrors.alpinelinux.org` (mirror
catalog) and `dl-cdn.alpinelinux.org` (mirror freshness reference) also use
the VPN: no mirror in China carries this data, and their direct path from
China fails at times (2026-12-05: a k001 image build could not read
`releases.json`). `github.com`, the public Platform source, also uses the
VPN: each controller run checks upstream main there, and the k001 owner runs at
19:00 UTC on 2026-12-14 and 2026-12-15 failed on a direct TLS connection
(`unexpected eof`). Alpine packages and indexes come from the selected mirror of
the box. Each host of the official mirror list
(`https://mirrors.alpinelinux.org/mirrors.json`) also uses the VPN and VPN
DNS, so the mirror selection measures each mirror on that path. The operator
selected this on 2026-12-15 (any current mirror, also via the gateway).
`deploy` and `configure` read the official list again; the other actions and a
replacement use the last validated copy.
`PLATFORM_DOWNLOAD_HOSTS` in `ansible/lib/platform_vpn_egress.py` is the
list. Add a host only with evidence that its direct path fails.

All shared VM VPN gateways exclude Hong Kong servers by subscription name.
The native provider filter matches `Hong Kong`, `Hong-Kong`, `Hong_Kong`,
`HongKong`, `香港`, `🇭🇰`, and `HK` without regard to letter case. `HK` can have
numbers or punctuation next to it, but cannot be part of another alphabetic word.
This rule depends on correct provider labels; it does not verify exit-IP location.
It applies when loading a cache and on each subscription update. An update with
no eligible servers fails and retains the loaded list. Startup without an eligible
list retains the unusable placeholder. VPN traffic has no direct fallback.
Run `configure` to install this policy on an existing gateway. The service restart
clears any previous Hong Kong selection.

The VPN group uses native `fallback` selection through a Platform-owned HTTP
relay provider. The provider has `health-check.enable: false`; both health-check intervals
are zero. This disables startup and scheduled relay tests. Do not put direct
`proxies` members in the group: Mihomo replaces their zero interval with a
300-second timer. Subscription-supplied providers and health-check settings are ignored.

Real connection or supported handshake failures trigger a relay test round:
two failures within 60 seconds, or an immediate connection refusal. Each relay
gets a test request to `https://www.gstatic.com/generate_204`, with a five-second
timeout. The group selects the first available relay in the order of the
[relay order](#relay-order) file. It does not select by latency itself. Mihomo v1.19.25 `url-test` keeps its relay object
from before a subscription update, with frozen test results, so it can stay on
a dead relay until restart. `fallback` reads the current relay state on each dial.
An unavailable relay does not cause direct fallback. Continued real failures
can trigger further rounds; there is no background recovery timer.
This detects connection failures, not slow transfers on an established stream.
A relay that accepts the handshake and then stops sending is not counted. Clients
must retry failed requests; an existing TCP connection cannot move to another
relay. Restart and each subscription update with changed content clear
measurements; the [relay check](#relay-check) after them leaves a dead first
entry before clients need it. A [manual selection](#manual-relay-selection)
is not stored, so a restart removes it and a stored choice cannot override
automatic selection.
An application response such as GitHub's API rate-limit error does not trigger
relay selection. API reachability verification uses GitHub's `/rate_limit`
endpoint, which does not consume the primary API quota.

The daily domain-list download continues; it is separate from relay tests.

### Relay check

The check states three intents: the relays are in a new [relay order](#relay-order),
the relay in use works, and the relay list is current. Mihomo still tests and
selects the relays.

- `vpn-egress-relays check` on the gateway first writes the relay order. Then
  it asks Mihomo to test the relay in
  use with the test of the VPN group. When the test fails, Mihomo marks the
  relay dead and the fallback group uses the next relay, which the check tests
  in turn. The tests run one at a time and stop at the first relay that works.
  The check starts no new test after 40 seconds, and stops when Mihomo has no
  relay left that is not dead. It never requests a test round of all relays:
  testing many relays at once is a pattern that lets the ISP find and block them.
  Only the [manual relay selection](#manual-relay-selection) tests all relays,
  when an operator requests it.
- The check renews the list when no list is loaded or when the list is 6 days
  old. It renews it earlier when too many relays fail: no relay works, or at
  least half of the relays failed their last test. This earlier renewal needs a
  list at least one hour old. After a renewal, the check runs again.
- It runs at each start of the service, in `verify` before its traffic
  probes, in the owner run of the box owner after the updates, and with the
  `check` and `refresh` commands.
  Checks from different triggers wait for each other. One check takes at most
  about 3 minutes (150 seconds of order tests and 40 seconds of tests of the
  relay in use), and a check with a renewal at most about 6 minutes. A failed
  check at a start does not stop the service.
- Two cases stay without a fix until the next trigger: a failure that only
  redirected traffic sees, and a relay that passes the test but stops
  for some destinations.

At a start, the check writes its JSON result to the service log. The exit
status is 0 when a relay works and 1 when no relay works.

### Relay order

Mihomo v1.19.25 has no strategy that picks a relay at random among the
quickest. Its `fallback` group uses the first relay of its provider that is not
dead, so with the subscription order it always used the same relay: the k001
subscription lists its information labels (remaining traffic, expiry) first, as
copies of one Hysteria2 relay. The operator selected on 2026-12-16 that the
gateway changes the relay at each check and picks a random relay among the 5
quickest; the fastest relay is not required.

At each [relay check](#relay-check), `vpn-egress-relays` on the gateway:

1. reads the subscription that the `relays` provider downloaded, and keeps one
   entry for each relay: entries with the same settings and another name are
   copies, and the last copy stays, because the labels come first;
2. writes these relays to `/var/lib/vpn-egress/proxies/ordered.yaml` and tests
   each relay once through the `ordered` provider, one test at a time, with the
   test of the VPN group. It starts no new test after 150 seconds;
3. writes the new order: the 5 quickest working relays in a random order, then
   the other working relays by delay, then the untested relays, then the
   failed relays. Mihomo reads the file again (`PUT providers/proxies/ordered`).
   New content clears the test results, so the group then uses the first relay.

The `ordered` provider has the same type and name exclusions and the same
overrides as `relays`. Before Mihomo starts, `vpn-egress-relays prepare`
writes the file when it is absent: the relays of the subscription in their
order, or the unusable placeholder without a list. When real failures make
Mihomo find the relay in use dead, the group uses the next relay of the file,
which is the next of the quickest. A relay that fails real traffic but passes
its next test stays in use until the next check.

### Manual relay selection

Use `kk vpn list` on the MacBook when the VPN connection is broken or slow and
you want to use another relay (server) now. It does not replace the automatic
selection. When more than one box has a gateway, name the box with `--box BOX`.

1. The owner of the box runs `platform-vpn-egress list --box BOX`. The gateway
   tests all relays at the same time with the native group test of Mihomo
   (`GET /group/VPN/delay`), with the URL, timeout and expected status of the
   VPN group. The list thus takes about 5 seconds on the gateway. Mihomo keeps
   the results as relay state, as for the relay check, so the group leaves a
   relay that failed. The group test also removes a manual choice. When the
   relay of that choice passes, the list sets the choice again; until then,
   for the time of the test, the group uses the list order.
2. The MacBook shows the number, the latency and the name of each relay, and
   the current relay. Type the number of a relay, then Enter, to select it.
   Enter only cancels. Without a terminal, the command shows the list only.
3. The owner then runs `platform-vpn-egress select --box BOX --server ID`. The
   ID is the SHA-256 of the relay name. The subscription provider supplies the
   names, so they do not go into Ansible variables, and the MacBook removes
   control characters before it shows them. The gateway refuses an ID that is
   not in the current list. It tests the relay once and sets the choice of the
   Mihomo fallback group only when the test succeeds.

The group uses the selected relay while it is alive. When a test marks it
dead, after real connection failures or in the relay check, Mihomo removes the
choice and uses the first available relay of the [relay order](#relay-order) again. The choice does
not come back when the relay works again. `store-selected` is off, so a service
restart or a gateway replacement also removes it. A list renewal keeps the
choice while the relay is in the new list. When a renewal removes the relay,
the relay check removes the choice: Mihomo v1.19.25 would otherwise use the
first relay of the list, also when that relay is dead.

The list is the only Platform command that tests all relays, and the only one
that sends a burst of tests. It runs only on request: no timer, check or other
command starts it. Use it rarely, because a burst of tests of many relays from
one address is a pattern that can let the ISP find and block them. Both
commands hold the installation lock, like `check`, and refuse while a VM update
holds it.

### Gateway-local feedback

Mihomo owns relay tests and relay selection. Use these native mechanisms rather
than adding a second relay scheduler, failure counter or exit-selection loop.
Platform code states only intent: Mihomo configuration, client routing, the
[relay check](#relay-check) with its [relay order](#relay-order), and the
[manual relay selection](#manual-relay-selection). The relay order only sets the
order of the provider file; Mihomo still selects from it. Change relay behavior by
configuring, replacing or improving Mihomo, not by logic on top of it. A
Platform check sends one request at a time, never a burst of concurrent probes;
only the manual relay selection requests a burst.
OpenRC captures native warnings and errors in
`/var/log/vpn-egress.log`, owned by `vpn-egress` with mode `0600`.
The existing `platform-vpn-egress status --box BOX` command reports the native
selected relay, provider state and health history without requesting new tests.
This is local feedback; it does not collect logs centrally or trigger an agent.
There is no direct fallback when the gateway is unavailable; Mihomo's
recovery inside the gateway is separate.

The service runs under OpenRC and starts after networking and nftables.
It provides DNS on the gateway address at TCP/UDP port 53 for the router of
the box, which forwards the DNS of the VMs. The guest firewall redirects these requests to unprivileged port 1053.
With a maintained list, names on the list and the Platform download hosts resolve with
HTTPS DNS through the VPN group, because they are blocked or poisoned from
China. All other names use the installed bootstrap resolvers directly: their
traffic goes direct, so their lookups do not depend on a relay. Without a list,
all names use HTTPS DNS through the VPN group. The router intercepts every
VM DNS request, so a VM cannot bypass it. A gateway outage does not add a
direct resolver fallback. Verification first runs the [relay check](#relay-check),
then checks name resolution and public HTTPS from the controller once, then
checks system resolution and Tailscale DNS health.
The network startup hook registers a persistent OpenResolv source on each boot.
Guest creation and replacement record the selected bootstrap policy.
The `vm-dns` role restores the declared client DNS after a gateway
readiness check. A live run briefly releases Tailscale DNS management while updating that
source, then restores the previous DNS preference. It does not restart the VM.
Generated `resolv.conf` and `/run/resolvconf` are not replacement inputs.
Before a normal service replacement, converge DNS so the operation can record
the startup hook and filter checksums. An old unfinished operation continues
to use its frozen inputs; repair its live DNS configuration and resume the
recorded operation. Do not start another replacement to repair DNS. Tailscale retains local Tailnet DNS handling.
[Mihomo's proxy listener](https://wiki.metacubex.one/en/config/general/) and
[rule semantics](https://wiki.metacubex.one/en/config/rules/) define the upstream
configuration format.

Before changing the pinned Mihomo version or relay-group settings, run
`ansible/tests/test_vpn_egress_mihomo.py` on the controller with
`MIHOMO_TEST_BINARY` set to a checksum-verified executable. It uses local test
relays only. It checks failure-triggered selection and keeps successful traffic
active for more than five minutes to detect an unwanted default timer.

Workload client convergence supplies login shell variables, system GitHub HTTPS proxy
settings, explicit Ansible download environments, and a root-owned setting for
non-login `platform-update` downloads. Existing shells need a new login to
load changed variables. Software that ignores proxy settings uses
[router redirection](#router-redirection). Both paths reach the same Mihomo
rules.

### Health report

`health` prints one JSON line of checks for `kk status BOX-vpn-egress`, through
`machine-status show`. It is read-only, takes no lock and requests no relay
test. It reports the declaration and clients, the routing profile against
Instance, the OpenRC service, the subscription age and relay count, the tested
relays that were alive at their last test, and the selected relay. A list older
than the renewal age plus two days (two missed nightly checks), no tested relay
alive, and a selected relay that was dead at its last test are warnings. On the same-box controller it then sends one request at a
time to the GitHub API `/rate_limit` endpoint and to Google `generate_204`.
The router sends these requests through the gateway, as it does for every VM
of the box. Another controller skips this traffic check.

## Router redirection

On a box with an installed gateway, the router sends each public TCP
connection that it permits from a VM to the gateway. Mihomo then selects the
VPN or the direct path by its rules. This applies to each VM zone and to the
controller link. VM programs need no proxy setting, and no VM has one.

- Start. The redirection starts when Instance declares the gateway and the
  box dom0 records an installed gateway. Before the first deployment, the
  router routes as on a box without a gateway.
- Routing. The router renders policy rules in `/etc/network/interfaces` on its
  DMZ interface. Priority 12000 keeps the traffic of the gateway in the main
  table. Priorities from 12001 keep private and Tailnet destinations in the
  main table. Priorities from 12100 send the TCP of each zone network to
  routing table 111, whose default route is the gateway. Tailscale's own rules
  stay first. The router sends no ICMP redirects in the gateway zone, so a VM
  in that zone cannot learn a path that bypasses the router.
- Grants. The router still decides what can leave. A public TCP grant of a VM
  allows its ports only toward the gateway interface and only to public
  destinations, never on the direct WAN path. Thus a missing route fails
  closed. UDP grants (NTP, Tailscale) and ICMP keep the direct path. A grant to
  a private address, for example a LAN device, keeps the direct path.
  The gateway needs its own grant to continue a connection. The router always
  permits its TCP 80, its relay ports and its subscription ports. For each
  other public TCP port that an application requests, the compiler adds the
  same port to the grants of the gateway, only to public destinations. The
  application owns that grant, so it ends with the application.
- DNS. The router answers all VM DNS on port 53, also queries to other
  addresses, and forwards them to the gateway only: its dnsmasq has
  `no-resolv`, because `/etc/resolv.conf` names the Tailscale resolver, which
  answers public names directly. The router's own lookups keep the bootstrap
  resolvers. The gateway's own DNS is not redirected: its forward grants allow
  only its bootstrap resolvers on port 53. A redirect would send those queries
  back to the gateway in a loop, and names outside the maintained list would
  not resolve.
- Gateway. The router sends this traffic with its own DMZ address as the
  source. The gateway firewall redirects TCP from that address to the Mihomo
  redirect listener on TCP 7892, and DNS to the gateway DNS. A VM that sends
  traffic directly to the gateway does not get this service. Mihomo reads the
  original destination of each connection. The listener is TCP only: a UDP
  transparent listener needs a process capability. The gateway does not
  forward packets. Gateway logs show the router address, not the VM address.
- Names. Mihomo's sniffer reads the TLS server name on port 443 and the HTTP
  host on port 80, also for connections to an IP address. Rules use that name.
  For TLS, Mihomo then connects to the name, not to the original address: it
  resolves the name with the gateway DNS, and the private address rules apply
  to the result. Thus a name that resolves to a private address is rejected,
  and a relay gets the name, not an address that DNS in China gave. For plain
  HTTP, Mihomo connects to the original destination address. A connection on
  another port, or without a name, uses the address rules.
- <a id="tailscale-ipv6"></a>Tailscale control and DERP connections do not
  use the VPN. Their outbound `TAILSCALE` dials IPv6 first and IPv4 after a
  short delay, through the private IPv6 link of the gateway
  ([gateway IPv6](architecture.md#gateway-ipv6)). On 2026-12-17, IPv4 to these
  servers failed for 8 minutes while IPv6 worked. All other outbounds use IPv4
  only: `DIRECT-IPV4` (the default rule and the subscription download) and the
  relays. The gateway DNS gives the VMs no IPv6 address.
- There is no direct fallback. While the gateway is unavailable, the public TCP
  and the DNS of the VMs fail.

The rules are part of the router image configuration, so only a router root
replacement installs or removes them. The guardian builds a redirecting router
only when the box dom0 shows an accepted gateway, and the gateway answers a
DNS query and accepts a TCP connection from the DMZ address of the live
router. Otherwise the build stops and names the cause. The order is:

1. On the owner of the box, run `deploy` or `configure`, then `verify`. The
   gateway then accepts the router.
2. On the guardian of the box, run `ansible/bin/vm-image-update start --box BOX
   --role router`, or `kk update BOX-router` from the MacBook.

After a first deployment and until step 2, the application grants of the box
already allow public TCP only toward the gateway, but the router still routes
it directly. That traffic fails until the router replacement. The router
verification checks the table, the rules and the ICMP redirect settings; the
template comparison checks the grants, the DNS interception and the address
translation.

Remove both the capability and gateway object, then run `deploy` to
stop the gateway and disable autostart. Storage is retained. Disk deletion
requires a separate explicit retirement decision. Read the root LV UUID from
`lvs -o lv_name,lv_uuid vg0` on the box dom0, then run on the owner of the box:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg ansible-playbook \
  -i ansible/execution-inventory/hosts ansible/playbooks/69-vpn-egress-retire.yml \
  -e vpn_egress_retire_box=BOX -e vpn_egress_retire_lv_uuid=UUID
```

It refuses a gateway that Instance still declares, a gateway owned by the
common update lifecycle, and an LV with another UUID or owner tag. It erases
only that LV and the boot files of the gateway. It keeps the assignment record
as `retired-vpn-egress-<uuid>` under `/mnt/dom0_data/klokast-infrastructure`,
so a later declaration creates a new gateway. It then removes the offline
Tailnet identity. Repeat the command after an interruption.

Maintenance uses Tailscale SSH. A remote controller reaches the gateway
through its same-box ops VM, as for every guest behind the router; see the
[overlay management plane](architecture.md#overlay-management-plane) for the
path and host key rules.

If the proxy fails, repair it over Tailscale from the owner of the box. Client
requests to the proxy fail; VPN-routed requests have no automatic direct fallback. Do not alter default
routes to recover the proxy. Restore the [private record](#private-record)
and the cached Mihomo archive, then rerun `deploy` to reconstruct the service. Keep operation results and unresolved
problems in the private operations journal. Stopping the gateway does not
affect its maintenance path.

## Controller public downloads

The controller of a box routes through the router of the box like the other
VMs. On a box with an installed gateway, [router
redirection](#router-redirection) therefore sends every public download of the
controller through the gateway: public source Git fetches, Alpine indexes and
packages, official release metadata, the `community.general` archive,
the signed upstream Tailscale archive, and the Codex and Claude Code artifacts.
The download commands set no proxy and ignore ambient proxy variables. On a box
without a gateway, the router routes them direct.

A download makes one attempt. A failure stops the command with the native error
of the failed command, for example the `curl` or `git` error. There is no
second attempt and no direct path. Check the gateway with
`ansible/bin/platform-vpn-egress health --box BOX`.

Gateway repair and replacement do not download; see [recovery without
downloads](#recovery-without-downloads). `deploy` and `configure` download the
Mihomo archive, the subscription and the selected domain list while the
gateway works.

## Routing profile lifecycle

Instance owns the [routing profile fields](klokast-instance-specification.md#box-country-and-routing-profile).
`status` shows desired and installed values. An Instance edit, routine reboot,
`configure`, or subscription `refresh` does not select a new profile. There is
no watcher. A new replacement freezes the selected profile with its existing
operation inputs; resume never substitutes newer values. The selected profile
is part of the gateway [configuration identity](platform-updates.md#configuration-identity),
so the next update after a profile edit replaces the root, also with an
unchanged image.

The protected dom0 assignment records installed routing inputs. Existing
resource execution reads these inputs for gateway DNS flows, while the current
Instance gateway capability remains authoritative. Unknown
or incomplete assignments stop maintenance with recovery instructions.
Network execution uses the installed gateway's DNS endpoints until replacement
selects a new profile. An installed profile cannot grant access or enable an
undeclared gateway; historical assignment data is lifecycle input, not an
authorization source.
Creation and replacement may select new DNS flows. No new daemon or
credential store is introduced. Other guests retain their ordinary bootstrap
DNS until their own replacement; workload VPN client grants still select gateway DNS.

## Clean reconstruction and retention

Run from the owner of the box as `smith`:

```sh
ansible/bin/platform-update update --box k001 --role vpn-egress
ansible/bin/platform-update update --box k001 --role vpn-egress --rebuild
ansible/bin/platform-update update --box k001 --role vpn-egress --retire-older --dry-run-plan
ansible/bin/platform-update update --box k001 --role vpn-egress --retire-older
```

Creation and replacement use the same public image personalizer. Packages
come from the qualified image. The replacement copies only Tailscale state, an
existing machine ID and SSH host keys from the old root. Legacy images can
have no machine ID. The operation records that absence and preserves it; it
does not invent an old identity. It recreates accounts with the required
numeric IDs. It does not copy home directories or other old state. First
creation binds its frozen inputs in its existing dom0 allocation record;
repeat `deploy` to resume from the recorded inputs. Resume checks the
checksums of the frozen inputs and uses the frozen Python modules, inventory
and Ansible roles. Current authority is checked separately.

The gateway has a retained data LV of 64 MiB, `xvdb`, mounted on
`/srv/retained`. It holds:

- The gateway record, `/srv/retained/vpn-egress-record.json` (root, mode
  0600): the subscription URL and the controller secret of Mihomo. These are
  the only private values of the gateway configuration.
- The Mihomo state directory, `/srv/retained/vpn-egress`, bind-mounted on
  `/var/lib/vpn-egress`: the subscription and domain list caches.

The size comes from the bounds of its content: the subscription copy and the
domain list are at most 4 MiB each, and the finalizer accepts at most 16 MiB
of old caches. The rest is room for temporary copies and the ext4 journal. `configure` writes the record when the gateway
has its data LV. The first replacement of a gateway without a data LV creates
it: the finalizer takes the record from the checksum-verified
`/etc/vpn-egress/config.yml` of the old root, and the `proxies` and `rules`
caches from its `/var/lib/vpn-egress`. Later replacements attach the same
LV. Dom0 never reads the record. At each replacement, the finalizer deletes
each file in `proxies` and `rules` that the new configuration does not name,
for example the cache of an old subscription or list URL. Mihomo's own
`cache.db` stays. The logs are on the root, so each replacement starts new
logs; no daemon or scheduled job removes old files.

An update with an unchanged image and configuration identity performs health
checks only. A rebuild prepares the current image, or uses the image that
`--image` selects, then replaces the root even when the image and the
configuration are unchanged. It cannot accompany resume or retirement. It can repair packages and managed
configuration while maintenance access and numeric ownership remain valid.
Unknown persistent storage stops it. A failed replacement returns to the
previous root; see [gateway replacement](#gateway-replacement).

Retention follows the [service replacement contract](platform-updates.md#root-retirement-and-recovery).
Cleanup preserves unproved resources and records the reason. An accepted
operation whose generation was retired returns audit status when replayed;
it does not restore disks, boot files or image references. Historical pending
operations need their verified original implementation and inputs.

The existing coordinator supports `--service-role vpn-egress`. Its
[Ansible-managed default](platform-deploy.md#routine-controller-replacement)
selects this role on each controller after live qualification. Each owner run
updates the gateways of its boxes. It waits for retirement, image preparation,
replacement and reboot verification. It adds no relay test round; the
nightly [relay check](#relay-check) is a separate step of the same run.

### Gateway replacement

The owner controller of the box replaces the gateway. Its own public TCP,
which includes its Tailscale control and DERP connections, goes through the
gateway (see [router redirection](#router-redirection)). Mihomo recognizes
these connections by the sniffed `tailscale.com` names and sends them out
without the VPN. Thus, while no gateway serves, the controller has no
Tailnet path, also not to dom0. The replacement therefore puts no controller
step between the stop of the old gateway and the service of the new one:

1. While the old gateway works, the controller freezes all inputs, prepares
   the disks on dom0, converges the network of the box, and arms the dom0
   transaction.
2. One dom0 job, the window, stops the old gateway, runs the networkless
   finalizer, and starts the new root. The controller starts the job and does
   not wait for it (`74-vm-service-update.yml` with `poll: 0`).
3. The finalizer makes the new root complete before its first boot. It
   writes the configuration from the frozen public configuration and the
   record on the data LV, and it compares the checksum of the result with the
   checksum that the controller froze. It writes the firewall, the OpenRC
   service and the relay check that the controller rendered from the frozen
   checkout. It copies the Mihomo executable from the old root, only when its
   checksum is the pinned one. The frozen inputs and dom0 hold no record value.
4. The new root serves at boot, and the Tailnet path of the controller
   returns. The controller then runs only read-only checks, the reboot
   check and `69-vpn-egress-verify.yml`, and accepts the root.

A failure returns to the previous root:

- A failure before boot: the window starts the old gateway again at once and
  records the error for the controller.
- A failed check after boot: the controller returns the candidate at once.
- A candidate that does not serve: the controller cannot reach dom0. Dom0
  returns the candidate when the transaction deadline, 20 minutes after arm,
  passes. A dom0 boot returns an unaccepted candidate too.

The return restores the Tailnet path. The controller then closes the
operation and reports the error. The next update starts a new operation from
current inputs. The return accepts that the previous root reads a data LV that
the candidate used; the data LV holds only the record and caches.

A record that differs from the controller record, or another Mihomo build on
the old root, stops the update. Converge the running gateway first:
`ansible/bin/platform-vpn-egress configure --box BOX`. The controller compares
the Mihomo checksum before it allocates disks.

### Recovery without downloads

On a box with [router redirection](#router-redirection), the controller
downloads through the gateway. A broken gateway must therefore be repairable
without a download. A gateway replacement never downloads:

- It needs the Mihomo archive in the controller cache, for the pinned
  checksum. The new root gets the executable from the old root.
- It needs the last subscription copy and the last copy of the selected domain
  list that `deploy` or `configure` validated:
  `~/private/klokast/vpn-egress/subscription-validated.yaml` and
  `~/private/klokast/vpn-egress/domain-list-<SHA-256 of the URL>.yaml`, and,
  with a domain list, the official Alpine mirror hosts
  `~/private/klokast/vpn-egress/alpine-mirror-hosts.json`. Only
  `deploy` and `configure` download them. The new root uses the caches on the
  data LV; the gateway refreshes its own subscription and list while it runs.
- If a copy is absent or invalid, the replacement stops before shutdown and
  names the file.

To repair a broken gateway, rebuild it from its installed image, so that no
image is prepared. Read `installed_image` from the plan, then run the rebuild
on the owner of the box:

```sh
ansible/bin/platform-update update --box BOX --role vpn-egress --dry-run-plan
ansible/bin/platform-update update --box BOX --role vpn-egress --rebuild --image IMAGE
```

A failed new root returns to the previous root without a download; see
[gateway replacement](#gateway-replacement). An operation that stays open,
for example after a controller crash, closes with `--resume ID
--return-previous`.
