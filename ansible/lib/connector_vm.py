"""Build, check and remove the VM of a connector on the controller that owns its box.

The compiled plan gives its name, size, network and Tailnet tag. The connector gives APK packages,
files and one OpenRC service (doc/connectors.md#image-recipe). No connector code runs here.
"""
import argparse
import ipaddress
import json
from pathlib import Path
import subprocess
import time

import appliance_build
import connector_source
from health_checks import check, tailnet_devices, tailnet_identity, xen_checks
import machine_status
import platform_source

REPO = Path(__file__).resolve().parents[2]
FILES = ('klokast-storage.openrc', 'klokast-storage', 'klokast-network.openrc', 'klokast-network', 'app-selftest')


def context(app, box):
    """Return (compiled VM, connector source, driver parameters, guest configuration)."""
    view = platform_source.snapshot()
    declared = view['instance'].get('apps', {}).get(app, {})
    if 'source' not in declared:
        raise RuntimeError(app + ' has no connector in the Instance')
    shown = subprocess.run([str(REPO / 'ansible/bin/platform-resources'), '--app', app, 'show'], capture_output=True, text=True)
    if shown.returncode:
        raise RuntimeError('platform-resources cannot compile ' + app + ': ' + shown.stderr.strip()[-2000:])
    specs = [spec for spec in json.loads(shown.stdout)['app_vm_specs'] if spec['app'] == app and spec['node'] == box and 'image' in spec]
    if len(specs) != 1:
        raise RuntimeError('the Instance must declare exactly one VM of ' + app + ' on ' + box + ', not ' + str(len(specs)))
    spec = specs[0]
    guest = spec['guest_spec']
    gateway = next(line.split()[1] for line in guest['network_interfaces'].splitlines() if line.strip().startswith('gateway '))
    ipaddress.IPv4Address(gateway)
    vm = {'name': guest['guest_name'], 'lv': guest['installed']['required_lvs'][0].removeprefix('/dev/vg0/'),
          'memory': guest['memory_mb'], 'vcpus': guest['vcpus']}
    config = {'hostname': spec['node_hostname'], 'network_interfaces': guest['network_interfaces'], 'gateway': gateway,
              'tag': spec['tailnet_tag'], 'exit_node': spec['exit_node'], 'service': spec['image']['service'],
              'packages': spec['image']['packages'],
              'files': [{'name': 'connector-file-%d' % index, 'target': entry['target'], 'mode': entry['mode']}
                        for index, entry in enumerate(spec['image'].get('files', ()))]}
    return spec, declared['source'], vm, config


def build(app, box):
    spec, source, vm, config = context(app, box)
    files = {name: appliance_build.FILES / name for name in FILES}
    copy = connector_source.copy_path(app, source)
    for entry, own in zip(spec['image'].get('files', ()), config['files']):
        files[own['name']] = connector_source.file_bytes(copy, source, entry['source'])
    appliance_build.build('app', box, config, spec, config['tag'], files, vm, config['packages'])


def health(app, box):
    """Read-only checks without a login: the dom0 guest list and the Tailscale API."""
    spec, source, vm, config = context(app, box)
    found = [check('Declaration', 'ok', '%s in the zone %s at %s, connector commit %s' % (
        config['hostname'], spec['zone'], spec['vm_ipv4_address'], source['commit'][:12]))]
    try: found += xen_checks(vm['name'], machine_status.run_probe(box + '-dom0', machine_status.DOM0_PROBE))
    except (RuntimeError, OSError) as error: found.append(check('Xen guest', 'failed', 'cannot read ' + box + '-dom0: ' + str(error)[-200:]))
    try: found += tailnet_identity(config['hostname'], [config['tag']], tailnet_devices(), time.time())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        found.append(check('Tailnet identity', 'failed', 'cannot read the Tailnet devices: ' + str(error)[-200:]))
    return {'checks': found}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('build', 'health', 'retire'))
    parser.add_argument('--app', required=True)
    parser.add_argument('--box', required=True)
    args = parser.parse_args()
    if args.command == 'build':
        build(args.app, args.box)
    elif args.command == 'health':
        print(json.dumps(health(args.app, args.box)))
    else:
        _, _, vm, config = context(args.app, args.box)
        appliance_build.retire('app', args.box, config['hostname'], config['tag'], vm)
