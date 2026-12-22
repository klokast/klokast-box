"""Build, check and remove the VM of a connector on the controller that owns its box.

The compiled plan gives its name, size, network and Tailnet tag. The connector gives APK packages,
files and one OpenRC service (doc/connectors.md#image-recipe). No connector code runs here.
A build records what it installed; a retirement reads only that record, so it also removes a VM
that the Instance no longer declares.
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
# The seconds that a started VM has to enroll and connect to the Tailscale control server.
ENROLL_DEADLINE = 300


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


RECORD_FIELDS = {'app', 'box', 'vm', 'hostname', 'tag'}


def record_path(name):
    return appliance_build.root('app', {'name': name}) / 'installed.json'


def records(app, box):
    """Return the VMs of APP on BOX that builds on this controller installed."""
    found = []
    for path in sorted(record_path('*').parent.parent.glob('*/installed.json')):
        value = json.loads(path.read_text())
        if (not isinstance(value, dict) or set(value) != RECORD_FIELDS or not isinstance(value['vm'], dict) or
                record_path(str(value['vm'].get('name'))) != path):
            raise RuntimeError('invalid connector VM record: ' + str(path))
        if (value['app'], value['box']) == (app, box):
            found.append(value)
    return found


def retire(record):
    appliance_build.retire('app', record['box'], record['hostname'], record['tag'], record['vm'])
    record_path(record['vm']['name']).unlink()


def build(app, box):
    spec, source, vm, config = context(app, box)
    files = {name: appliance_build.FILES / name for name in FILES}
    copy = connector_source.copy_path(app, source)
    for entry, own in zip(spec['image'].get('files', ()), config['files']):
        files[own['name']] = connector_source.file_bytes(copy, source, entry['source'])
    # An update can rename the VM: the VM of the previous name goes first.
    for old in records(app, box):
        if old['vm']['name'] != vm['name']:
            retire(old)
    appliance_build.build('app', box, config, spec, config['tag'], files, vm, config['packages'])
    path = record_path(vm['name'])
    temporary = path.with_name('.installed.json.tmp')
    temporary.write_text(json.dumps(dict(app=app, box=box, vm=vm, hostname=config['hostname'], tag=config['tag']),
                                    sort_keys=True) + '\n')
    temporary.chmod(0o600)
    temporary.replace(path)
    # The record comes first: a VM that does not enroll is installed, and retire must find it.
    wait_enrolled(app, box, config['hostname'], config['tag'])


def wait_enrolled(app, box, hostname, tag):
    """Wait, with a deadline, until the new VM has one Tailnet identity that the control server reports connected."""
    start = time.monotonic()
    while True:
        try:
            devices = tailnet_devices()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise RuntimeError('cannot read the Tailnet devices while ' + hostname + ' enrolls: ' + str(error)) from error
        found = [d for d in devices if str(d.get('hostname', '')).split('.')[0] == hostname]
        waited = round(time.monotonic() - start)
        if len(found) > 1:
            raise RuntimeError('%d Tailnet identities are named %s after its build; delete the unknown ones' % (len(found), hostname))
        if found and sorted(found[0].get('tags') or []) != [tag]:
            raise RuntimeError(hostname + ' enrolled with the tags ' + ', '.join(found[0].get('tags') or ['none']) + ', not ' + tag)
        if found and found[0].get('connectedToControl') is True:
            print(hostname + ': Tailnet identity ' + tag + ' connected after ' + str(waited) + ' seconds', flush=True)
            return
        if waited >= ENROLL_DEADLINE:
            state = 'has no identity' if not found else 'has an identity that is not connected to the control server'
            raise RuntimeError('%s %s %d seconds after the VM started. The VM is installed and recorded. Inspect it with '
                               '`ansible/bin/platform-connector-vm health --app %s --box %s`' % (hostname, state, waited, app, box))
        time.sleep(10)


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
        found = records(args.app, args.box)
        if not found:
            raise SystemExit('platform-connector-vm: no VM of ' + args.app + ' on ' + args.box + ' is recorded in ' +
                             str(record_path('*').parent.parent) + '; nothing was retired')
        for record in found:
            retire(record)
