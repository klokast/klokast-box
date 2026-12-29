"""Build, check and remove the VM of a connector on the controller that owns its box.

The compiled plan gives its name, size, network and Tailnet tag. The connector gives APK packages,
files and one OpenRC service (doc/connectors.md#image-recipe). No connector code runs here.
A build records what it installed; a retirement reads only that record, so it also removes a VM
that the Instance no longer declares.
"""
import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

import appliance_build
import connector_operation
import connector_source
from health_checks import check, tailnet_devices, tailnet_identity, xen_checks
import klokast_instance
import machine_status
from platform_resource_model import HEALTH_OPERATION, OPERATION_PORT
import platform_resource_runtime
import platform_source
from platform_updates import UpdateError

REPO = Path(__file__).resolve().parents[2]
FILES = ('klokast-storage.openrc', 'klokast-storage', 'klokast-network.openrc', 'klokast-network',
         'klokast-containers.openrc', 'klokast-containers', 'klokast-podman', 'klokast-operations.openrc', 'klokast-operation',
         'app-selftest')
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
    compiled = json.loads(shown.stdout)
    guest = spec['guest_spec']
    gateway = next(line.split()[1] for line in guest['network_interfaces'].splitlines() if line.strip().startswith('gateway '))
    ipaddress.IPv4Address(gateway)
    vm = {'name': guest['guest_name'], 'lv': guest['installed']['required_lvs'][0].removeprefix('/dev/vg0/'),
          'memory': guest['memory_mb'], 'vcpus': guest['vcpus']}
    # The data disk outlives the VM: dom0 creates it once and keeps it (doc/connectors.md#data-disk).
    if spec.get('data'):
        vm['data'] = {'lv': spec['data']['lv'], 'size': spec['data']['size']}
    # Only a VM with container images has Podman and a root disk of its own size.
    if spec['image'].get('containers'):
        vm['containers_root'] = guest['lv_size']
    config = {'hostname': spec['node_hostname'], 'network_interfaces': guest['network_interfaces'], 'gateway': gateway,
              'tag': spec['tailnet_tag'], 'exit_node': spec['exit_node'], 'service': spec['image']['service'],
              'data_dir': spec['data']['mount'] if spec.get('data') else '',
              'features': spec.get('features', {}),
              'operations': [operation['id'] for operation in spec['image'].get('operations', ())],
              'operation_program': spec['image'].get('operation_program'),
              'accounts': spec['image'].get('accounts', []),
              **guest_values(app, box, spec['node_hostname'], compiled),
              **site(declared.get('placement') or {}, box, compiled['app_vm_specs'], app),
              'packages': spec['image']['packages'], 'containers': spec['image'].get('containers', []),
              'files': [{'name': 'connector-file-%d' % index, 'target': entry['target'], 'mode': entry['mode']}
                        for index, entry in enumerate(spec['image'].get('files', ()))]}
    return spec, declared['source'], vm, config


def site(placement, box, specs, app):
    """The role of the VM on BOX and the machine name of the VM on the other box; empty without an active-passive placement."""
    if placement.get('mode') != 'active-passive':
        return {'role': '', 'peer': ''}
    role = next(role for role in ('active', 'passive') if placement[role] == box)
    other = placement['passive' if role == 'active' else 'active']
    return {'role': role, 'peer': next(s['node_hostname'] for s in specs if (s['app'], s['node']) == (app, other))}


DEVICE_ID = re.compile('[a-z][a-z0-9-]{0,30}')
DNS_SUFFIX = re.compile(r'[a-z0-9-]+(\.[a-z0-9-]+)+')


def guest_values(app, box, hostname, compiled):
    """The compiled facts that the connector service reads in /etc/klokast-app.conf (doc/connectors.md#start-of-the-vm)."""
    shown = subprocess.run([str(REPO / 'ansible/bin/magicdns-suffix')], capture_output=True, text=True)
    suffix = shown.stdout.strip()
    if shown.returncode or not DNS_SUFFIX.fullmatch(suffix):
        raise RuntimeError('ansible/bin/magicdns-suffix gave no Tailnet DNS name: ' + (shown.stderr.strip() or suffix)[-300:])
    devices = {}
    for device in compiled['managed_iot_devices']:
        if (device['app'], device['node']) == (app, box):
            if not DEVICE_ID.fullmatch(device['resource']):
                raise RuntimeError('invalid device name of ' + app + ': ' + repr(device['resource'])[:80])
            devices[device['resource']] = str(ipaddress.IPv4Address(device['ipv4_address']))
    lan = sorted({str(ipaddress.IPv4Network(s['subnet'])) for s in [*compiled['lan_print_services'], *compiled.get('lan_tcp_services', ())]
                  if (s['app'], s['node']) == (app, box)})
    return {'dns_name': hostname + '.' + suffix, 'devices': devices, 'lan_subnet': lan[0] if lan else '',
            **incoming(app, box, compiled)}


def incoming(app, box, compiled):
    """The TCP ports of the VM that the Tailnet policy and the router open; its own filter opens no others."""
    tailnet = {port for resource in compiled['tailnet_resources'] if resource['app'] == app and resource['node'] in (box, '')
               for grant in resource['grants'] for port in (*grant.get('ports', ()), *grant.get('tcp_ports', ()))}
    lan = {service['port'] for service in [*compiled['lan_print_services'], *compiled.get('lan_tcp_services', ())]
           if (service['app'], service['node']) == (app, box)}
    return {'tailnet_ports': sorted(tailnet), 'lan_ports': sorted(lan)}


# Retained across controller restarts and replacements: vm_controller_state.PRESERVE.
RECORDS = Path('/home/smith/private/klokast/connector-vms')
RECORD_FIELDS = {'app', 'box', 'vm', 'hostname', 'tag'}


def record_path(name):
    return RECORDS / (name + '.json')


def records(app, box):
    """Return the VMs of APP on BOX that builds on this controller installed."""
    found = []
    for path in sorted(RECORDS.glob('*.json')):
        value = json.loads(path.read_text())
        if (not isinstance(value, dict) or set(value) != RECORD_FIELDS or not isinstance(value['vm'], dict) or
                record_path(str(value['vm'].get('name'))) != path):
            raise RuntimeError('invalid connector VM record: ' + str(path))
        if (value['app'], value['box']) == (app, box):
            found.append(value)
    return found


def require_no_vm(app, box):
    """Refuse to call an application without a record removed while a VM of it has a Tailnet identity."""
    try:
        devices = tailnet_devices()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise RuntimeError('cannot read the Tailnet devices to check that no VM of ' + app + ' is left: ' + str(error)) from error
    left = sorted(name for name in (str(d.get('hostname', '')).split('.')[0] for d in devices if 'tag:app-' + app in (d.get('tags') or []))
                  if name.startswith(box + '-'))
    if left:
        raise RuntimeError('no VM of %s on %s is recorded in %s, but the Tailnet has %s; nothing was retired' % (app, box, RECORDS, ', '.join(left)))


def retire(record):
    appliance_build.retire('app', record['box'], record['hostname'], record['tag'], record['vm'])
    record_path(record['vm']['name']).unlink()


def build(app, box):
    spec, source, vm, config = context(app, box)
    files = {name: appliance_build.FILES / name for name in FILES}
    copy = connector_source.copy_path(app, source)
    entries = spec['image'].get('files', ())
    contents = connector_source.recipe_files(copy, source, [entry['source'] for entry in entries])
    for content, own in zip(contents, config['files']):
        files[own['name']] = content
    # An update can rename the VM: the VM of the previous name goes first.
    for old in records(app, box):
        if old['vm']['name'] != vm['name']:
            retire(old)
    appliance_build.build('app', box, config, spec, config['tag'], files, vm, config['packages'])
    path = record_path(vm['name'])
    RECORDS.mkdir(mode=0o700, exist_ok=True)
    temporary = path.with_name('.' + path.name + '.tmp')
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


def application_health(spec):
    """The answer of the VM to its operation `health` (doc/connectors.md#health); an application without it has no check."""
    if not any(operation['id'] == HEALTH_OPERATION for operation in spec['image'].get('operations') or ()):
        return []
    try:
        address = connector_operation.peer_address(spec['node_hostname'], spec['tailnet_tag'], connector_operation.tailnet_status())
        good, text = connector_operation.answer_text(
            connector_operation.exchange(address, OPERATION_PORT, HEALTH_OPERATION.encode() + b'\n'), b'')
    except (connector_operation.OperationError, ValueError, OSError, subprocess.SubprocessError) as error:
        return [check('Application', 'failed', 'no answer to the operation health: ' + str(error)[-300:])]
    return [check('Application', 'ok' if good else 'failed', ' '.join(text.split())[:500] or 'the VM gave no text')]


def health(app, box):
    """Checks without a login: the dom0 guest list, the Tailscale API and the operation `health` of the application."""
    spec, source, vm, config = context(app, box)
    found = [check('Declaration', 'ok', '%s in the zone %s at %s, connector commit %s' % (
        config['hostname'], spec['zone'], spec['vm_ipv4_address'], source['commit'][:12]))]
    try: found += xen_checks(vm['name'], machine_status.run_probe(box + '-dom0', machine_status.DOM0_PROBE))
    except (RuntimeError, OSError) as error: found.append(check('Xen guest', 'failed', 'cannot read ' + box + '-dom0: ' + str(error)[-200:]))
    try: found += tailnet_identity(config['hostname'], [config['tag']], tailnet_devices(), time.time())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        found.append(check('Tailnet identity', 'failed', 'cannot read the Tailnet devices: ' + str(error)[-200:]))
    found += application_health(spec)
    return {'checks': found}


# An apply job: the router rules of the application, then its VM; a removal job: its VMs, then its
# router rules. kk connector starts it after a publication and follows it, so a closed MacBook
# connection does not stop the build.
JOBS = Path('/var/lib/klokast/connector-jobs')
STEPS = {'apply': ('router rules', 'VM build'), 'remove': ('VM retirement', 'router rules')}
# A started worker takes its lock within this time; after it, a job without its worker was interrupted.
START_GRACE = 60


def job_directory(operation):
    if len(operation) != 24 or any(c not in '0123456789abcdef' for c in operation):
        raise RuntimeError('invalid apply operation: ' + operation)
    return JOBS / operation


def save(directory, record):
    temporary = directory / '.job.json.tmp'
    temporary.write_text(json.dumps(record, sort_keys=True) + '\n')
    temporary.chmod(0o600)
    temporary.replace(directory / 'job.json')


def worker_alive(directory):
    with (directory / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def status(operation):
    directory = job_directory(operation)
    if not (directory / 'job.json').is_file():
        raise RuntimeError('no apply job ' + operation + ' on this controller')
    record = json.loads((directory / 'job.json').read_text())
    if record['state'] in ('starting', 'running') and not worker_alive(directory) and (
            record['state'] == 'running' or time.time() - record['created_at'] > START_GRACE):
        record.update(state='interrupted', error='the worker stopped before the end of the step ' + str(record['step']))
    return record


def start(app, box, commit, action='apply'):
    """Check the request, then start the detached worker. The commit is the implementation that checked the change."""
    if not klokast_instance.IDENTIFIER.fullmatch(app):
        raise RuntimeError('invalid application name: ' + app)
    platform_resource_runtime.require_box_owner(box)
    implementation = platform_source.implementation()
    if implementation['dirty'] or implementation['commit'] != commit:
        raise RuntimeError('%s-ops runs the implementation %s%s, and the change was checked with %s; update its checkout '
                           'with `ansible/bin/controller-checkout-update`' % (
                               box, implementation['commit'][:12], ' with local edits' if implementation['dirty'] else '', commit[:12]))
    if action == 'apply':
        context(app, box)
    elif platform_source.snapshot()['instance'].get('apps', {}).get(app, {}).get('desired-state') == 'present':
        # A removal follows the publication; it never removes the VM of a present application.
        raise RuntimeError(app + ' is present in the Instance; publish its removal first with `kk connector remove ' + app + '`')
    with (JOBS / 'launch.lock').open('a') as launch:
        fcntl.flock(launch, fcntl.LOCK_EX)
        for path in JOBS.glob('*/job.json'):
            other = status(path.parent.name)
            if (other['app'], other['box']) == (app, box) and other['state'] in ('starting', 'running'):
                raise RuntimeError('the apply job %s of %s on %s runs; follow it with `platform-connector-vm status --operation %s`'
                                   % (other['operation'], app, box, other['operation']))
        operation = secrets.token_hex(12)
        directory = job_directory(operation)
        directory.mkdir(mode=0o700)
        record = dict(operation=operation, app=app, box=box, commit=commit, action=action, state='starting',
                      step=STEPS[action][0], created_at=time.time(), log=str(directory / 'job.log'))
        save(directory, record)
        with (directory / 'job.log').open('ab') as log:
            subprocess.Popen([sys.executable, str(REPO / 'ansible/bin/platform-connector-vm'), 'worker', '--operation', operation],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True)
    return record


def worker(operation):
    directory = job_directory(operation)
    with (directory / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = json.loads((directory / 'job.json').read_text())
        app, box, steps = record['app'], record['box'], STEPS[record['action']]
        try:
            for step in steps:
                record.update(state='running', step=step, step_at=time.time()); save(directory, record)
                if step == 'router rules':
                    router_rules(app, box, record['commit'])
                elif step == 'VM build':
                    build(app, box)
                else:
                    found = records(app, box)
                    if not found:
                        require_no_vm(app, box)
                    for old in found:
                        retire(old)
                    print('%d recorded VM of %s on %s retired' % (len(found), app, box), flush=True)
        except (UpdateError, RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError, SystemExit) as error:
            # A tool that exits with its reason on stderr wrote it to the log; the record keeps its last lines.
            sys.stdout.flush(); sys.stderr.flush()
            tail = (directory / 'job.log').read_bytes()[-3000:].decode(errors='replace').splitlines()[-25:]
            reason = str(error) if not isinstance(error, SystemExit) else 'the step stopped with exit status ' + str(error.code)
            record.update(state='failed', error=reason[-2000:], log_tail=tail, ended_at=time.time())
            save(directory, record)
            raise
        record.update(state='complete', ended_at=time.time())
        save(directory, record)


def router_rules(app, box, commit):
    """Apply the router rules of APP on BOX; for an application that is not present in the Instance, remove them."""
    entry = platform_source.snapshot()['instance'].get('apps', {}).get(app, {})
    command = ['--box', box, 'apply' if entry.get('desired-state') == 'present' else 'apply-removal']
    # The approved commit makes platform-resources refuse a checkout that moved after the start.
    applied = subprocess.run([str(REPO / 'ansible/bin/platform-resources'), '--app', app, '--approved-commit', commit, *command],
                             stdin=subprocess.DEVNULL)
    if applied.returncode:
        raise RuntimeError('platform-resources --app %s %s failed with exit status %d' % (app, command[-1], applied.returncode))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('build', 'health', 'retire', 'apply', 'status', 'worker'))
    parser.add_argument('--app')
    parser.add_argument('--box')
    parser.add_argument('--commit', help='apply: the implementation commit that checked the change')
    parser.add_argument('--operation', help='status: the apply job')
    parser.add_argument('--remove', action='store_true', help='apply: retire the VMs and remove the router rules')
    args = parser.parse_args()
    needs = {'apply': ('app', 'box', 'commit'), 'status': ('operation',), 'worker': ('operation',)}.get(args.command, ('app', 'box'))
    missing = [name for name in needs if not getattr(args, name)]
    if missing:
        parser.error(args.command + ' needs ' + ', '.join('--' + name for name in missing))
    if args.command == 'apply':
        print(json.dumps(start(args.app, args.box, args.commit, 'remove' if args.remove else 'apply')))
    elif args.command == 'status':
        print(json.dumps(status(args.operation)))
    elif args.command == 'worker':
        worker(args.operation)
    elif args.command == 'build':
        build(args.app, args.box)
    elif args.command == 'health':
        print(json.dumps(health(args.app, args.box)))
    else:
        found = records(args.app, args.box)
        if not found:
            raise SystemExit('platform-connector-vm: no VM of ' + args.app + ' on ' + args.box + ' is recorded in ' +
                             str(RECORDS) + '; nothing was retired')
        for record in found:
            retire(record)
