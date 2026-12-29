"""Synthetic router personalization for the isolated image qualification."""
from pathlib import Path


def personalization_fixture(repo, manifest, *, runner=True):
    """Render a synthetic topology from the same templates as router convergence.

    RUNNER: the box declares a runner (doc/architecture.md#runner-ipv6). Qualification
    renders this case; the tests also render a box without a runner."""
    from jinja2 import Environment, StrictUndefined
    import router_personalize
    env = Environment(undefined=StrictUndefined, autoescape=False, keep_trailing_newline=True,
                      trim_blocks=True)
    env.filters['bool'] = bool
    variables = {'router_wan_interface': 'eth0', 'router_local_lan_enabled': False,
                 'router_ap_uplink_enabled': False,
                 'router_internal_interfaces': ['eth' + str(i) for i in range(1, 6)],
                 'router_dns_upstreams': ['192.0.2.53'], 'router_dhcp_hosts': [],
                 'router_dhcp_ranges': [{'name': 'iot', 'interface': 'eth3',
                    'start': '198.18.3.50', 'end': '198.18.3.150', 'router': '198.18.3.1'}]}
    for i, zone in enumerate(('dmz', 'backend', 'iot', 'usr', 'ops'), 1):
        variables.update({f'router_{zone}_interface': 'eth' + str(i),
                          f'router_{zone}_ipv4_address': f'198.18.{i}.1',
                          f'router_{zone}_ipv4_netmask': '255.255.255.0',
                          f'router_{zone}_ipv6': f'fd00:0:0:{i}::254/64'})
    variables['router_zone_ipv6_cidrs'] = [f'fd00:0:0:{i}::/64' for i in range(1, 5)]
    variables.update({'router_ops_ipv6_address': 'fd00:0:0:5::1', 'router_ops_ipv6_prefix_length': 64,
                      'router_ops_vm_ipv4_address': '198.18.5.10', 'router_ops_vm_ipv6_address': 'fd00:0:0:5::10',
                      'router_ops_tailscale_nat_port': 41642})
    if runner:
        variables['router_air_ipv6'] = {'runners': [
            {'ipv4': '198.18.4.11', 'ipv6': 'fd00:0:0:4::11', 'nat_port': 41643},
            {'ipv4': '198.18.4.12', 'ipv6': 'fd00:0:0:4::12', 'nat_port': 41644}]}
    files = {'etc/hostname': 'boxa-router\n',
             'etc/hosts': '127.0.0.1 localhost\n::1 localhost\n',
             'etc/resolv.conf': 'nameserver 192.0.2.53\n',
             'etc/sysctl.conf': ('net.ipv4.ip_forward=1\nnet.ipv6.conf.all.forwarding=1\n'
                                 'net.ipv6.conf.eth0.forwarding=0\n'),
             'etc/klokast/app-resources/router-forward.d/000-empty.nft': '# Empty placeholder so nft include globs always match.\n'}
    # Exercise the actual optional publisher in the isolated qualification guest.
    from platform_lan_print import router_files
    files.update(router_files({'lan_print_services': [dict(node='boxa', hostname='boxa-bak-printer',
        queue='epson', name='Epson XP-55', model='Epson XP-55 Series', formats=['application/pdf', 'image/urf'],
        urf='V1.4,CP1,W8,PQ3-4-5,SRGB24,RS360,DM1,FN3', interface='eth0', subnet='198.19.0.0/24',
        backend='198.18.2.2', port=18631)]}, 'boxa'))
    for target, source in (('etc/network/interfaces', 'interfaces.j2'), ('etc/dhcpcd.conf', 'dhcpcd.conf.j2'),
                           ('etc/dnsmasq.conf', 'dnsmasq.conf.j2'), ('etc/nftables.nft', 'nftables.nft.j2')):
        files[target] = env.from_string((Path(repo) / 'ansible/roles/router/templates' / source).read_text()).render(variables)
    value = {'kind': 'klokast.router-personalization.v1', 'box': 'boxa', 'role': 'router',
             'inputs_sha512': manifest['inputs_sha512'], 'files': files,
             'packages': {p['name']: p['version'] for p in manifest['packages']}}
    router_personalize.validate(value)
    return value
