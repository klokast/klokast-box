# Applications

The base contains no application. Each application is a
[connector](../doc/connectors.md) in its own public repository, with its own
README. Install one with
[`kk connector add`](../doc/connectors.md#declaration-and-lifecycle).

This directory keeps two entries of the Platform itself:
[`bootstrap-iso-debian`](bootstrap-iso-debian/build-bootstrap-iso.md) builds
the bootstrap ISO, and [`ops`](ops/README.md) describes the controller VM.

## Connectors of the Klokast developer

| Application | Repository | What it is |
| --- | --- | --- |
| `bitcoin` | `github.com/klokast/klokast-bitcoin` | A Bitcoin node. |
| `exit-node` | `github.com/klokast/klokast-exit` | A Tailscale web exit through the public address of the box; see [exit node](../doc/architecture.md#exit-node). |
| `immich` | `github.com/klokast/klokast-immich` | The photo and video server of the family. |
| `print-server` | `github.com/klokast/klokast-print` | Printing from the home LAN and the Tailnet to an Ethernet printer. |
| `static-site` | `github.com/klokast/klokast-static` | A public website from a Git repository, through a Cloudflare Tunnel. |
| `torrent` | `github.com/klokast/klokast-torrent` | A BitTorrent client with a web page on the Tailnet. |

## Applications without a connector

Their old code was in this directory until commit `eb1bba9e`; it ran in shared
VMs that do not exist now. Read it in the Git history, for example with
`git show eb1bba9e:apps/music/README.md`. Do not restore it: write a connector.

| Application | What it was | What a connector needs first |
| --- | --- | --- |
| `nextcloud-v2` | Files, calendars and contacts of the family. | Nothing in the base: Alpine has packages of Nextcloud. |
| `music` | A music server, and a Raspberry Pi that plays on the home audio system. | A flow from a device to the VM of its application. The compiler refuses `device_to_zone_tcp`. |
| `household-vpn` | A VPN gateway for the home Wi-Fi clients. | A decision: the gateway of the box ([VPN egress](../doc/vpn-egress.md)) can do this work. |
| `local-ingress` | One HTTPS address in the home for several applications. | A decision: each application now has its own VM and Tailnet name. |
