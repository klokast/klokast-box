"""Fixed controller network recipe: the controller sits behind the router of its box.

Platform root executes these files. Inputs are approved controller configuration;
no application can select an interface, firewall exception, or forwarding role.
The router decides which public traffic leaves the box and through which path;
see doc/architecture.md#controller-network. IPv6 carries only Tailscale UDP;
see doc/architecture.md#controller-ipv6.
"""
import re

ADDRESS = '192.168.125.10/24'
ROUTER = '192.168.125.254'
DOM0 = '192.168.125.1'
# Private (ULA) addresses; the router translates them to its WAN address. Keep equal
# to platform_control_zones.ops in group_vars/all.yml.
ADDRESS6 = 'fd09:bc4e:6b1a:125::10/64'
ROUTER6 = 'fd09:bc4e:6b1a:125::254'
SYSCTL = 'etc/sysctl.d/92-klokast-ops-network.conf'
# The openresolv entry of the controller link. Tailscale adds its own entry and
# forwards other names to this resolver; neither writes /etc/resolv.conf directly.
RESOLVER = 'eth0.klokast'


def validate(value):
    if value.get('role') != 'ops' or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,30}', str(value.get('box'))):
        raise ValueError('controller network requires an ops role and a valid box name')
    if (value.get('bridge') != 'br-ops' or value.get('address') != ADDRESS or
            value.get('gateway') != ROUTER or value.get('bootstrap_source') != DOM0):
        raise ValueError('controller link differs from the Platform allocation')
    return value


def network_value(value):
    return {key: value[key] for key in ('box', 'role', 'bridge', 'address', 'gateway', 'bootstrap_source')}


def interfaces(value):
    validate(value)
    return '''auto lo
iface lo inet loopback

auto eth0
iface eth0 inet static
    address ''' + ADDRESS + '''
    gateway ''' + ROUTER + '''
    pre-up /usr/sbin/nft -f /etc/nftables.nft
    pre-up /sbin/sysctl -q -p /''' + SYSCTL + '''
iface eth0 inet6 static
    address ''' + ADDRESS6 + '''
    gateway ''' + ROUTER6 + '''
'''


def firewall(value):
    validate(value)
    return '''#!/usr/sbin/nft -f
# Own only this table; keep the Tailscale rules intact.
destroy table inet klokast_vm_filter
table inet klokast_vm_filter {
 chain input {
  type filter hook input priority 100; policy drop;
  ct state invalid drop
  ct state { established, related } accept
  iifname "lo" accept
  iifname "tailscale0" accept comment "tailscale-management-input"
  ip protocol icmp accept
  meta l4proto ipv6-icmp accept
  iifname "eth0" udp dport 41641 accept comment "tailscale-peer-transport"
 }
 chain forward { type filter hook forward priority 100; policy drop; }
 chain output {
  type filter hook output priority 100; policy drop;
  ct state invalid drop
  ct state { established, related } accept
  oifname "lo" accept
  oifname "tailscale0" accept
  ip protocol icmp accept
  meta l4proto ipv6-icmp accept
  oifname "eth0" meta nfproto ipv6 udp sport 41641 accept comment "tailscale-peer-transport-ipv6"
  oifname "eth0" meta nfproto ipv6 udp dport 3478 accept comment "tailscale-stun-ipv6"
  oifname "eth0" meta nfproto ipv6 reject with icmpx admin-prohibited comment "ipv6-carries-only-tailscale"
  oifname "eth0" ip daddr ''' + DOM0 + ''' tcp dport 22 accept comment "dom0-management"
  oifname "eth0" ip daddr ''' + ROUTER + ''' meta l4proto { tcp, udp } th dport 53 accept comment "router-dns"
  oifname "eth0" tcp dport { 80, 443, 5000 } accept comment "controller-public-inputs-and-provider-api"
  oifname "eth0" udp dport { 123, 3478 } accept
  oifname "eth0" udp sport 41641 accept comment "tailscale-peer-transport"
 }
}
'''


def files(value):
    validate(value)
    return {
        'etc/network/interfaces': (interfaces(value), 0o644),
        'etc/nftables.nft': (firewall(value), 0o644),
        # No router advertisement configures eth0: set this before IPv6 starts.
        SYSCTL: ('net.ipv4.ip_forward=0\nnet.ipv6.conf.all.forwarding=0\nnet.ipv6.conf.eth0.accept_ra=0\n'
                 'net.ipv6.conf.eth0.autoconf=0\nnet.ipv6.conf.eth0.disable_ipv6=0\n', 0o644),
        # Replaces the generic guest DNS hook, which registers public resolvers. Networking
        # starts before Tailscale: `-u` makes openresolv own resolv.conf first, so Tailscale
        # adds its entry through openresolv and forwards to the router.
        'etc/network/if-up.d/10-klokast-dns': (
            '#!/bin/sh\n# The router of the box answers controller DNS; see ops_network.py.\nset -eu\n'
            '[ "${IFACE:-}" = eth0 ] || exit 0\n'
            '/usr/sbin/resolvconf -u\n'
            '/usr/sbin/resolvconf -a ' + RESOLVER + " <<'DNS'\nnameserver " + ROUTER + '\nDNS\n', 0o755),
    }
