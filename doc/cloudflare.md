# Cloudflare

These are manual instructions for a person who sets up the Cloudflare zone of
public ingress. Each application connector owns the setup of its own tunnel;
see for example the [static site](https://github.com/klokast/klokast-static#install).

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
2. SSL/TLS: set the mode to Full. In Edge Certificates, set Minimum TLS
   Version to TLS 1.3. The [cryptography policy](cryptography.md#exceptions)
   accepts Cloudflare as a trusted provider for the visitor side; Klokast
   permits no TLS 1.2 there. The connector starts `cloudflared` with
   `--post-quantum`, so the tunnel to the edge uses only post-quantum key
   agreement.
3. DNS of a tunnel: keep exactly one proxied CNAME for the hostname, to
   `<TUNNEL_ID>.cfargotunnel.com`. Use the tunnel UUID, not the tunnel name.
   Delete each A, AAAA or DNS-only record of that hostname.
4. Cache: for an authenticated application, add a cache rule with the hostname
   and the cache eligibility Bypass. Put it above each broader cache rule. A
   `cf-cache-status` value of `DYNAMIC` is normal for a bypass rule.
5. WAF: block only scanner paths, for example `/.env`, `/.git/config`,
   `/wp-login.php` and `/cgi-bin/`. Do not block the protocol paths of the
   application.
6. Access: do not put Cloudflare Access in front of a hostname that browser
   sync, mobile, desktop or WebDAV clients use. These clients need the native
   protocol of the application.
7. Limits: the Free plan limits a request body to 100 MB. Test large uploads.

## Active and passive sites

Only the tunnel of the active site publishes the hostname. On failover, fence
the old active site, promote the passive site, then move the route to the
tunnel of the new active site. Do not enable Cloudflare Load Balancing before
the Platform has fencing and freshness checks: Cloudflare can send users to a
stale passive site.
