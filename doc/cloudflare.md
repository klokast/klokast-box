# Cloudflare

This document is for the person who sets up public ingress. The
[zone setup](#zone-setup) is manual, one time for each domain. Then
[`kk connector public`](#publish-an-application) publishes each application.

## Agent reminder

When a task requires the human to operate a provider web UI, explain the
current dashboard actions and the shell commands needed to pass task-specific
secrets. Keep durable docs focused on stable intent and do not commit secret
values or long-lived click-path details that belong in a live answer.

## Policy

- Cloudflare is public ingress only. Administration and recovery stay on
  Tailscale. Family members on the tailnet use the private MagicDNS name of
  the application, not its Cloudflare hostname.
- Each public application has its own hostname, for example
  `next.example.tld`, and its own remote-managed Cloudflare Tunnel. Do not
  point a tunnel to the apex domain.
- Do not add an A or AAAA record to the WAN address. Do not add a router DNAT
  rule for public ports `80` or `443`.
- Use MFA or security keys. Do not share an administrator account.
- Keep tunnel tokens and API tokens outside git. Use scoped API tokens only,
  never the global API key.
- Cloudflare terminates the public TLS at its edge, so Cloudflare can read the
  HTTP traffic of the application. This hides the residential origin and
  removes inbound exposure.

## Zone setup

1. Put the domain on Cloudflare: register it through Cloudflare Registrar or
   add an existing domain, review the DNS records, and update the registrar
   name servers. Keep the mail records DNS-only. See
   `https://developers.cloudflare.com/fundamentals/manage-domains/add-site/`.
2. SSL/TLS: set the mode to Full. `kk connector public` sets Always Use HTTPS
   and Minimum TLS Version 1.3 for the zone. The [cryptography policy](cryptography.md#exceptions)
   accepts Cloudflare as a trusted provider for the visitor side; Klokast
   permits no TLS 1.2 there. The connector starts `cloudflared` with
   `--post-quantum`, so the tunnel to the edge uses only post-quantum key
   agreement.
3. Cache: for an authenticated application, add a cache rule with the hostname
   and the cache eligibility Bypass. Put it above each broader cache rule. A
   `cf-cache-status` value of `DYNAMIC` is normal for a bypass rule.
4. WAF: block only scanner paths, for example `/.env`, `/.git/config`,
   `/wp-login.php` and `/cgi-bin/`. Do not block the protocol paths of the
   application.
5. Access: do not put Cloudflare Access in front of a hostname that browser
   sync, mobile, desktop or WebDAV clients use. These clients need the native
   protocol of the application.
6. Limits: the Free plan limits a request body to 100 MB. Test large uploads.

## Publish an application

Run this command on the MacBook. The connector must follow the
[public ingress convention](connectors.md#public-ingress).

```sh
kk connector public NAME www.example.com --redirect-apex
```

`--redirect-apex` also redirects `example.com` to `www.example.com`.

The command asks for a Cloudflare API token:

- It opens the dashboard page and names the permissions. Limit the token to
  the one account and the one domain, with an expiration of 7 days. `kk`
  refuses a token that reads more than one domain, or that does not expire in
  8 days.
- `kk` keeps the token in memory only. It is in no file, argument list or log
  of the MacBook, and no controller, VM or runner gets it. Delete it in the
  dashboard after the command. Do not store it for the next time: it can
  change all the DNS records of the domain, also those of the mail, and all
  the tunnels of the account.

The command reads the state, shows what is correct and what it will change,
and asks one time. Then it makes, in this order, only what is missing:

1. One remote-managed tunnel, `klokast-NAME-BOX`, with one route: the hostname
   to the web server in the VM.
2. The connection: the token of the tunnel goes from Cloudflare through `kk`
   to the VM, with the operation `tunnel-token`. Nobody sees it.
3. One proxied CNAME of the hostname, to the tunnel. It replaces the old
   address records (A, AAAA, CNAME) of the hostname, for example those of a
   parking page. The question names each record that it deletes.
4. With `--redirect-apex`: a proxied record of the domain, if it has none, and
   one redirect rule.
5. Always Use HTTPS and Minimum TLS Version 1.3. These two apply to all the
   names of the domain.

A second run changes nothing when all is correct. A setup that a person made
in the dashboard with the same values is also correct.

The command never changes or deletes a tunnel, a redirect rule or another DNS
record, for example one of the mail. When one is in the way, the command names
it and stops before the first change. So these steps stay manual in the
dashboard:

- another hostname for an application: delete the old record and the old
  tunnel first. The VM keeps one tunnel token, thus one tunnel;
- the end of a public application, after `kk connector remove`: delete its
  record, its redirect rule and its tunnel.

## Active and passive sites

Only the tunnel of the active site publishes the hostname. On failover, fence
the old active site, promote the passive site, then move the route to the
tunnel of the new active site. Do not enable Cloudflare Load Balancing before
the Platform has fencing and freshness checks: Cloudflare can send users to a
stale passive site.
