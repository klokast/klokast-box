"""Platform-owned shared VM web egress. No credentials or execution authority."""
import copy
import hashlib
import json
from urllib.parse import urlsplit
import ipaddress
import re
from platform_resource_model import bootstrap_dns
import routing_profile

# These are provider transport ports, not client destination ports.
RELAY_PORTS = [443, 16616, 16617, 16618, 16622, 16626, 16632, 16641, 16644, 16645, 16648]
RELAY_UDP_PORTS = [1443]
SUBSCRIPTION_PORTS = [443, 5000]
# The public TCP ports that the router always permits to the gateway.
GATEWAY_PORTS = {80, *RELAY_PORTS, *SUBSCRIPTION_PORTS}
# The Mihomo redirect listener for the public TCP that the router sends.
REDIRECT_PORT = 7892
RELAY_TEST_URL = 'https://www.gstatic.com/generate_204'
PRIVATE4 = ['0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8',
            '169.254.0.0/16', '172.16.0.0/12', '192.168.0.0/16',
            '198.18.0.0/15', '224.0.0.0/4', '240.0.0.0/4']
PRIVATE6 = ['::/128', '::1/128', '::ffff:0:0/96', 'fc00::/7', 'fe80::/10', 'ff00::/8']
# The retained data LV of the gateway holds this record; see
# doc/vpn-egress.md#clean-reconstruction-and-retention.
RECORD_KIND = 'klokast.vpn-egress-record.v1'
# The gateway executable. The public tree pins it: a retained private file
# must not select code (doc/threat-model.md#controller-compromise).
MIHOMO = {'version': 'v1.19.25',
          'download_url': 'https://github.com/MetaCubeX/mihomo/releases/download/v1.19.25/mihomo-linux-amd64-v1-v1.19.25.gz',
          'sha512': 'e0fc0c1056b496b55d674ab348e9351b0236d57a791551c24bd22903841f02e1'
                    '3e8ce96f6cf7fa54fe82d135a8a5bd75c6354fb8f23efce9a0b8fd29f660154a'}


def valid_subscription_ref(value):
    return isinstance(value, str) and re.fullmatch('[a-z][a-z0-9-]{0,62}', value) is not None


def declared(config):
    """Validate the gateway declaration of a box; return True when it declares one.

    The router sends the traffic of every VM of the box to the gateway, so the
    declaration names no clients; see doc/vpn-egress.md#router-redirection.
    """
    value = config.get('vpn_egress')
    enabled = 'vpn-egress' in config.get('access', {}).get('enabled_capabilities', [])
    if value is not None and not enabled:
        raise ValueError('vpn-egress capability and declaration must be declared together')
    if value is None:
        return False
    if not isinstance(value, dict) or set(value) - {'subscription_ref'}:
        raise ValueError('vpn-egress accepts only subscription_ref')
    if not valid_subscription_ref(value.get('subscription_ref', 'openclaw-vpn')):
        raise ValueError('invalid VPN subscription secret reference')
    return True


def redirected_boxes(configs, installed_profiles):
    """Boxes whose router sends the public TCP and DNS of its VMs to the gateway.

    A box qualifies when it declares the gateway and its dom0 records an
    installed gateway. Before the first deployment, the router routes as on a
    box without a gateway. See doc/vpn-egress.md#router-redirection.
    """
    return sorted(box for box, config in configs.items()
                  if 'vpn_egress' in config and box in (installed_profiles or {}))


def router_redirect(topology):
    """Router policy routing input: every VM zone, the controller link included.

    The gateway's own traffic and private destinations use the main table, so
    they stay direct. Each permitted public TCP connection of a VM uses the gateway.
    """
    allocation = topology['vpn_egress']
    zones = list(topology['zones'].values()) + [topology['control_zones']['ops']]
    return {'gateway': allocation['ipv4_address'],
            'sources': [zone['cidr'] for zone in zones],
            'interfaces': [zone['router_interface'] for zone in zones],
            'bypass': list(PRIVATE4), **gateway_ipv6(topology)}


def gateway_ipv6(topology):
    """The private IPv6 link of the gateway: it carries only Tailscale TCP 443.

    The router translates the gateway address to its own WAN address; see
    doc/architecture.md#gateway-ipv6.
    """
    allocation = topology['vpn_egress']
    zone = topology['zones'][allocation['zone']]
    router = ipaddress.IPv6Interface(zone['router_ipv6_address'] + '/' + str(zone['ipv6_prefix_length']))
    gateway = ipaddress.IPv6Address(allocation['ipv6_address'])
    if gateway not in router.network or gateway == router.ip or not router.network.subnet_of(ipaddress.ip_network('fc00::/7')):
        raise ValueError('VPN egress IPv6 must be a unique local address in the router subnet of its zone')
    return {'gateway6': str(gateway), 'router6': str(router)}


def private(destination):
    network = ipaddress.ip_network(destination, strict=False)
    return any(network.subnet_of(ipaddress.ip_network(value)) for value in PRIVATE4)


def through_gateway(rule, topology):
    """Make a public TCP grant of a redirected box allow only the gateway path.

    The router routes this traffic to the gateway. A direct WAN grant would be
    unused, and it would open a direct path if the route were missing.
    Return the grant that the gateway itself needs to continue the connection
    on a port that it has no grant for, or None. The application owns it, so it
    ends with the application.
    """
    allocation = topology['vpn_egress']
    if (rule['out_interface'] != topology['realms']['wan']['router_interface'] or
            (rule.get('protocol') or 'tcp') != 'tcp' or rule['source'] == allocation['ipv4_address'] or
            (rule.get('destination') and private(rule['destination']))):
        return None
    rule['out_interface'] = topology['zones'][allocation['zone']]['router_interface']
    if not rule.get('destination'):
        rule['destination_exclusions'] = list(PRIVATE4)
    ports = [port for port in rule['ports'] if port not in GATEWAY_PORTS]
    if not ports:
        return None
    return dict(rule, in_interface=rule['out_interface'], out_interface=topology['realms']['wan']['router_interface'],
                source=allocation['ipv4_address'], ports=ports, comment=rule['comment'] + '-gateway')


def compile_network(registry, configs, topology, *, installed_profiles=None):
    allocation = topology['vpn_egress']
    zone = topology['zones'][allocation['zone']]
    address = allocation['ipv4_address']
    if address not in zone.get('reserved_ipv4_addresses', []):
        raise ValueError('VPN egress address must be reserved')
    guests, rules = [], []
    for box, config in sorted(configs.items()):
        if not declared(config):
            continue
        guests.append({'node': box, 'app': 'platform', 'resource': 'vpn-egress',
                       'hostname': box + '-vpn-egress', 'tailnet_hostname': box + '-vpn-egress',
                       'inventory_hostname': box + '-vpn-egress', 'guest_name': 'vpn-egress',
                       'user_slug': '', 'tailscale_login': 'neo', 'site_role': 'active', 'runtime_state': 'running',
                       'zone': allocation['zone'], 'vm_ipv4_address': address,
                       'memory_mb': allocation['memory_mb'], 'vcpus': allocation['vcpus'], 'autostart': True,
                       'expected_tags': ['tag:vm', 'tag:vpn-egress'], 'tailnet_tag': 'tag:vpn-egress'})
        def add(resource, incoming, outgoing, source, destination, protocol, ports, **extra):
            rules.append({'node': box, 'app': 'platform', 'resource': 'vpn-egress-' + resource,
                          'in_interface': incoming, 'out_interface': outgoing, 'source': source,
                          'destination': destination, 'protocol': protocol, 'ports': ports,
                          'exclusive': True, 'comment': 'platform-vpn-egress-' + resource, **extra})
        wan = topology['realms']['wan']['router_interface']
        add('relay', zone['router_interface'], wan, address, '', 'tcp', RELAY_PORTS)
        add('subscription', zone['router_interface'], wan, address, '', 'tcp',
            [port for port in SUBSCRIPTION_PORTS if port not in RELAY_PORTS])
        add('http', zone['router_interface'], wan, address, '', 'tcp', [80])
        add('relay-quic', zone['router_interface'], wan, address, '', 'udp', RELAY_UDP_PORTS)
        for protocol in ('tcp', 'udp'):
            for resolver in (routing_profile.validate(installed_profiles[box])['bootstrap-dns']
                             if installed_profiles and box in installed_profiles else bootstrap_dns(config)):
                add('dns', zone['router_interface'], wan, address, resolver, protocol, [53])
        add('tailscale', zone['router_interface'], wan, address, '', 'udp', [3478, 41641])
    return guests, rules


# Public download hosts of Platform tools that China blocks or poisons on the
# direct path. Where a domain list selects the VPN, they use the VPN and VPN
# DNS even when the list omits them. Their content is checked by signature or
# by a frozen SHA-512. A new entry needs evidence that the direct path fails.
PLATFORM_DOWNLOAD_HOSTS = (
    'pkgs.tailscale.com',  # signed Tailscale archives for image builds
    # community.general archives: galaxy.ansible.com redirects to this bucket.
    'ansible-galaxy-ng.s3.dualstack.us-east-1.amazonaws.com',
    # Official Alpine metadata that no mirror in China carries: branch support
    # dates, security fixes, the mirror catalog and the freshness reference.
    'alpinelinux.org',
    'secdb.alpinelinux.org',
    'mirrors.alpinelinux.org',
    'dl-cdn.alpinelinux.org',
    # The public Platform source: each controller run checks upstream main.
    'github.com',
)


def vpn_hosts(mirrors=()):
    """PLATFORM_DOWNLOAD_HOSTS, then the official Alpine mirror hosts.

    On a box with a gateway, a domain list sends each official Alpine mirror
    through the VPN, as dl-cdn: the mirror selection measures each mirror on
    the path that the gateway selects (doc/vpn-egress.md#platform-download-hosts).
    """
    return PLATFORM_DOWNLOAD_HOSTS + tuple(host for host in mirrors if host not in PLATFORM_DOWNLOAD_HOSTS)


def routing_rules(profile, mirrors=()):
    rules = ['DOMAIN-SUFFIX,' + domain + ',REJECT' for domain in ('localhost', 'local', 'lan', 'ts.net')]
    # Omit no-resolve: domain destinations must also be checked after resolution.
    rules += ['IP-CIDR,' + network + ',REJECT' for network in PRIVATE4]
    rules += ['IP-CIDR6,' + network + ',REJECT' for network in PRIVATE6]
    listed = routing_profile.validate(profile)['domain-list-url'] is not None
    # Tailscale control and relay traffic never uses the gateway. Where a list
    # selects the VPN, the public download hosts of Platform tools use it too.
    if listed:
        rules += ['DOMAIN,' + host + ',VPN' for host in vpn_hosts(mirrors)]
    # Redirected VMs cannot choose a path: their Tailscale control and relay
    # connections arrive here and keep the direct path. The sniffed name selects
    # it, and the gateway dials that name over IPv6 first (doc/vpn-egress.md#tailscale-ipv6).
    rules += ['AND,((IN-TYPE,REDIR),(DOMAIN-SUFFIX,tailscale.com)),' + TAILSCALE_OUTBOUND]
    rules += ['DOMAIN-SUFFIX,tailscale.com,REJECT']
    if listed:
        rules += ['RULE-SET,selected,VPN']
    return rules + ['MATCH,' + DIRECT_OUTBOUND]


# The two direct outbounds of the gateway. Mihomo has IPv6 on, so each outbound
# states its address family: only the Tailscale connections of the VMs use IPv6.
TAILSCALE_OUTBOUND = 'TAILSCALE'
DIRECT_OUTBOUND = 'DIRECT-IPV4'


def outbounds():
    # ipv6-prefer dials IPv6 first and IPv4 after a short delay; a box whose ISP
    # gives no IPv6 keeps the IPv4 path. Top-level proxies get no health check
    # timer; only a group with a proxies list does (see relay_group).
    return [{'name': TAILSCALE_OUTBOUND, 'type': 'direct', 'ip-version': 'ipv6-prefer'},
            {'name': DIRECT_OUTBOUND, 'type': 'direct', 'ip-version': 'ipv4'}]


def rule_providers(profile):
    return routing_profile.providers(profile)


def relay_health_check():
    # enable controls the scheduler; explicit checks after dial failures still work.
    return {'enable': False, 'interval': 0, 'url': RELAY_TEST_URL,
            'timeout': 5000, 'expected-status': '204'}


def relay_group():
    # Use only provider members. With direct `proxies`, Mihomo replaces interval
    # zero with a 300-second timer. Use fallback, not url-test: v1.19.25 url-test
    # keeps its pre-update relay object after a subscription update, with frozen
    # alive/delay state, so it can stay on a dead relay. Fallback reads current
    # provider state on each dial. Do not restore a manual selection.
    return {'name': 'VPN', 'type': 'fallback', 'use': [ORDERED_PROVIDER],
            'interval': 0, 'url': RELAY_TEST_URL, 'expected-status': '204',
            'max-failed-times': 2, 'timeout': 60000, 'disable-udp': True}


# All other protocols accepted by the pinned Mihomo v1.19.25 parser.
# Review this list when qualifying a new binary. Unsupported future types fail parsing.
RELAY_EXCLUDED_TYPES = ('ssr|socks5|http|snell|hysteria|wireguard|tuic|gost-relay|'
                        'direct|dns|reject|ssh|mieru|anytls|sudoku|masque|trusttunnel|openvpn|tailscale')
# Region labels come from the subscription provider, not exit-IP geolocation.
RELAY_EXCLUDED_NAMES = (r'(?i)^(DIRECT|DIRECT-IPV4|TAILSCALE|REJECT|VPN|COMPATIBLE|GLOBAL)$|'
                        r'hong[\s_-]*kong|香港|🇭🇰|(^|[^a-z])hk([^a-z]|$)')
SUBSCRIPTION_SIZE_LIMIT = 4 * 1024 * 1024
SUBSCRIPTION_USER_AGENT = 'clash.meta'


def relay_provider(url):
    try:
        parsed = urlsplit(url)
        valid = (parsed.port in (None, *SUBSCRIPTION_PORTS) and parsed.username is None and
                 parsed.password is None and routing_profile.public_https(parsed._replace(netloc=parsed.hostname or '').geturl()))
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise ValueError('VPN subscription requires a public HTTPS URL on a Platform subscription port')
    # Interval zero: Mihomo starts no download timer and no retry timer. The relay
    # check renews the list; see doc/vpn-egress.md#relay-check.
    return {'type': 'http', 'url': url,
            'path': './proxies/' + hashlib.sha256(url.encode()).hexdigest() + '.yaml',  # SHA-256 label
            'interval': 0, 'proxy': DIRECT_OUTBOUND, 'size-limit': SUBSCRIPTION_SIZE_LIMIT,
            'header': {'User-Agent': [SUBSCRIPTION_USER_AGENT]},
            'exclude-type': RELAY_EXCLUDED_TYPES,
            'exclude-filter': RELAY_EXCLUDED_NAMES,
            # Relays use IPv4 only: the router forwards no other IPv6 of the gateway.
            'override': {'udp': False, 'dialer-proxy': '', 'interface-name': '', 'routing-mark': 0,
                         'ip-version': 'ipv4'},
            # Prevent native COMPATIBLE/DIRECT fallback if startup cannot load a list.
            # The service firewall rejects this loopback target. Native data replaces it.
            'payload': [{'name': 'SUBSCRIPTION-UNAVAILABLE', 'type': 'ss',
                         'server': '127.0.0.1', 'port': 1, 'cipher': 'aes-128-gcm',
                         'password': 'unavailable', 'udp': False}],
            'health-check': relay_health_check()}


# The VPN group uses the relays of the subscription in the order that the relay
# check writes: a random order of the quickest relays first. Mihomo reads the
# order of this file provider; see doc/vpn-egress.md#relay-order.
ORDERED_PROVIDER = 'ordered'
ORDERED_PATH = './proxies/ordered.yaml'
FIXTURE_SUBSCRIPTION = 'https://fixture.invalid/subscription'


def ordered_provider():
    # The same filters as the subscription provider: Mihomo applies them to the file too.
    template = relay_provider(FIXTURE_SUBSCRIPTION)
    # The placeholder keeps the group from the native COMPATIBLE (direct) member when the
    # file has no usable relay, as for the subscription provider.
    return {'type': 'file', 'path': ORDERED_PATH,
            **{key: template[key] for key in ('exclude-type', 'exclude-filter', 'override', 'payload')},
            'health-check': relay_health_check()}


def fixture_config():
    """The gateway configuration of the networkless image test: the relay providers of production, no list.

    The service start prepares the relay order file from it, as on a new gateway.
    """
    return {'fixture': True, 'proxy-providers': {'relays': relay_provider(FIXTURE_SUBSCRIPTION),
                                                 ORDERED_PROVIDER: ordered_provider()}}


def redirect_listener(address):
    # A `listeners` redir entry is TCP only. The top-level redir-port also starts
    # a UDP listener that needs a capability the proxy account does not have.
    return {'name': 'redirect', 'type': 'redir', 'port': REDIRECT_PORT, 'listen': address}


def sniffer():
    # Redirected connections carry only an address. The sniffer reads the TLS
    # server name or HTTP host so that domain rules apply. Mihomo connects to the
    # TLS server name, so that the Tailscale outbound can use IPv6; it still
    # connects to the original address of plain HTTP. See doc/vpn-egress.md#router-redirection.
    return {'enable': True, 'parse-pure-ip': True, 'override-destination': False,
            'sniff': {'TLS': {'ports': [443], 'override-destination': True}, 'HTTP': {'ports': [80]}}}


def dns_servers(profile, mirrors=()):
    """Return the gateway name servers that follow the traffic split.

    With a list, listed names and PLATFORM_DOWNLOAD_HOSTS use HTTPS DNS
    through the VPN: their traffic uses the VPN, and China blocks or poisons
    them. Other names go direct, so their lookups use the bootstrap resolvers
    and do not depend on a relay. Without a list, all names use the VPN.
    """
    profile = routing_profile.validate(profile)
    vpn_dns = [v + '#VPN' for v in profile['vpn-dns']]
    providers = routing_profile.providers(profile)
    if not providers:
        return {'nameserver': vpn_dns, 'nameserver-policy': {}}
    return {'nameserver': profile['bootstrap-dns'],
            'nameserver-policy': {**{host: vpn_dns for host in vpn_hosts(mirrors)},
                                  **{'rule-set:' + name: vpn_dns for name in providers}}}


def render_config(subscription_url, address, allowed_addresses, secret, *, profile, mirrors=()):
    """allowed_addresses are the LAN sources Mihomo accepts: the router address of the gateway zone."""
    provider = relay_provider(subscription_url)
    if not isinstance(secret, str) or len(secret) < 24:
        raise ValueError('controller secret is too short')
    profile = routing_profile.validate(profile)
    resolvers = profile['bootstrap-dns']
    servers = dns_servers(profile, mirrors)
    return {'allow-lan': True, 'bind-address': address,
            'lan-allowed-ips': [value + '/32' for value in allowed_addresses] or ['192.0.2.1/32'],
            # IPv6 on: else Mihomo refuses each IPv6 dial. Each outbound states its family.
            'mode': 'rule', 'ipv6': True, 'log-level': 'warning', 'find-process-mode': 'off',
            'external-controller': '127.0.0.1:19090', 'secret': secret,
            'tun': {'enable': False}, 'profile': {'store-selected': False},
            # Relay bootstrap is independent of the tunnel and cannot recurse
            # through the gateway's system DNS. The subscription host matches first.
            'dns': {'enable': True, 'ipv6': False, 'enhanced-mode': 'redir-host',
                    'listen': address + ':1053', 'use-system-hosts': False,
                    'default-nameserver': resolvers,
                    'nameserver': servers['nameserver'],
                    'proxy-server-nameserver': resolvers,
                    'nameserver-policy': {urlsplit(subscription_url).hostname: resolvers,
                                          **servers['nameserver-policy']}},
            **({'listeners': [redirect_listener(address)], 'sniffer': sniffer()} if allowed_addresses else {}),
            'proxies': outbounds(),
            'proxy-providers': {'relays': provider, ORDERED_PROVIDER: ordered_provider()},
            'proxy-groups': [relay_group()],
            'rule-providers': rule_providers(profile), 'rules': routing_rules(profile, mirrors)}


def record_bytes(subscription_url, secret):
    """The private record of a gateway: the only private values of its configuration.

    The gateway keeps it on its retained data LV. A replacement reads it there,
    so the record does not pass through dom0 or the frozen operation inputs.
    """
    relay_provider(subscription_url)
    if not isinstance(secret, str) or len(secret) < 24:
        raise ValueError('controller secret is too short')
    value = {'kind': RECORD_KIND, 'secret': secret, 'subscription_url': subscription_url}
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def config_digest(config):
    """The checksum that the networkless finalizer compares (vm_vpn_reconstruct.config_digest)."""
    return hashlib.sha512(json.dumps(config, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def public_config(config):
    """Replace the record values of a rendered configuration with fixed placeholders.

    The placeholders keep the key order: Mihomo reads nameserver-policy in
    order, and the subscription host must match first. The networkless
    finalizer puts the record values back with the same rules as
    vm_vpn_reconstruct.assemble_config.
    """
    value = copy.deepcopy(config)
    provider = value['proxy-providers']['relays']
    host = urlsplit(provider['url']).hostname
    policy = value['dns']['nameserver-policy']
    if next(iter(policy), None) != host or policy[host] != value['dns']['default-nameserver']:
        raise ValueError('the subscription host must be the first DNS policy entry, with the bootstrap resolvers')
    value['secret'] = None
    provider['url'] = None
    provider['path'] = None
    value['dns']['nameserver-policy'] = {('' if key == host else key): servers for key, servers in policy.items()}
    return value
