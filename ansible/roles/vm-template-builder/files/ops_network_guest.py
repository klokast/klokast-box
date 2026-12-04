#!/usr/bin/python3
"""Converge and verify the controller network inside the ops VM; see ops_network.py."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import ops_network

MARKER = Path('/etc/klokast/ops-network.json')
# Files of the retired independent controller uplink.
RETIRED = ('etc/udhcpc/udhcpc.conf', 'etc/sysctl.d/92-klokast-ops-uplink.conf', 'etc/klokast/ops-uplink.json',
           'etc/klokast/dns-filter.nft')


def run(argv, *, timeout=40, input=None):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=input)
    if result.returncode:
        raise RuntimeError(' '.join(argv[:3]) + ' failed: ' + (result.stderr or result.stdout).strip()[-600:])
    return result.stdout


def write(path, content, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.' + path.name + '.klokast')
    temporary.write_text(content)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def converge(value):
    for name, (content, mode) in ops_network.files(value).items():
        write(Path('/') / name, content, mode)
    for name in RETIRED:
        (Path('/') / name).unlink(missing_ok=True)
    run(['/usr/sbin/nft', '-f', '/etc/nftables.nft'])
    # The retired uplink registered its public resolvers; the router replaces them.
    run(['/usr/sbin/resolvconf', '-f', '-d', 'eth1.klokast'])
    run(['/usr/sbin/resolvconf', '-a', ops_network.RESOLVER], input='nameserver ' + ops_network.ROUTER + '\n')
    return verify(value)


def verify(value):
    ops_network.validate(value)
    for name, (content, mode) in ops_network.files(value).items():
        if (Path('/') / name).read_text() != content:
            raise RuntimeError('controller network file differs from its approved recipe: ' + name)
    links = sorted(p.name for p in Path('/sys/class/net').iterdir() if p.name.startswith('eth'))
    if links != ['eth0']:
        raise RuntimeError('the controller must have only its link to the router; it has ' + ', '.join(links))
    routes = json.loads(run(['/sbin/ip', '-j', '-4', 'route', 'show', 'default']))
    if [(r.get('dev'), r.get('gateway')) for r in routes] != [('eth0', ops_network.ROUTER)]:
        raise RuntimeError('the controller default route must go through the router ' + ops_network.ROUTER +
                           '; found ' + json.dumps(routes))
    for name in ('/proc/sys/net/ipv4/ip_forward', '/proc/sys/net/ipv6/conf/all/forwarding'):
        if Path(name).read_text().strip() != '0': raise RuntimeError('controller forwarding must remain disabled')
    rules = json.loads(run(['/usr/sbin/nft', '-j', 'list', 'table', 'inet', 'klokast_vm_filter']))
    chains = {item['chain']['name']: item['chain'].get('policy') for item in rules['nftables'] if 'chain' in item}
    if chains != {'input': 'drop', 'forward': 'drop', 'output': 'drop'}:
        raise RuntimeError('controller live firewall must deny undeclared input, forwarding, and output')
    entries = set(run(['/usr/sbin/resolvconf', '-i']).split())
    if entries - {'tailscale'} != {ops_network.RESOLVER}:
        raise RuntimeError('controller DNS must come only from the router entry ' + ops_network.RESOLVER +
                           ' and Tailscale; found ' + ', '.join(sorted(entries)))
    servers = [line for line in run(['/usr/sbin/resolvconf', '-l', ops_network.RESOLVER]).splitlines()
               if line.strip() and not line.startswith('#')]
    if servers != ['nameserver ' + ops_network.ROUTER]:
        raise RuntimeError('controller DNS entry ' + ops_network.RESOLVER + ' must name only the router; found ' +
                           json.dumps(servers))
    run(['nslookup', 'controlplane.tailscale.com', ops_network.ROUTER], timeout=20)
    run(['curl', '-sS', '--max-time', '20', '-o', '/dev/null', 'https://controlplane.tailscale.com/'], timeout=30)
    return {'stage': 'verified', 'default_route': ops_network.ROUTER}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('converge', 'verify'))
    args = parser.parse_args()
    if os.geteuid() != 0: raise RuntimeError('controller network changes require root through controller convergence')
    if not MARKER.exists(): raise RuntimeError(str(MARKER) + ' is absent; the controller root was not personalized')
    value = json.loads(MARKER.read_text())
    print(json.dumps(converge(value) if args.action == 'converge' else verify(value), sort_keys=True))


if __name__ == '__main__':
    try: main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('ops-network: ' + str(error), file=sys.stderr); sys.exit(1)
