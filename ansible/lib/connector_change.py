"""Prepare and publish a change of one connector declaration on the platform owner.

kk connector sends a request twice: inspect returns the report that the family
admin confirms, and publish makes the same change only when its report is the
same. See doc/connector-lifecycle.md#declaration-and-lifecycle.
"""
import base64
import copy
import hashlib
import ipaddress
import json
from pathlib import Path
import subprocess
import tempfile

import command_failure
import connector_source
import health_checks
import klokast_instance
import platform_resource_compiler
import platform_resource_model
import platform_source

REPO = Path(__file__).resolve().parents[2]

ACTIONS = ('add', 'update', 'remove')
FIELDS = {'action', 'name', 'repository', 'commit', 'maintainer-key', 'boxes', 'features'}


class ChangeError(RuntimeError):
    pass


def fingerprint(source):
    key = source.get('maintainer-key')
    if key is None:
        return 'none: development only, the commit has no signature check'
    digest = hashlib.sha512(base64.b64decode(key.split()[1])).digest()
    return 'SHA512:' + base64.b64encode(digest).decode().rstrip('=')


def ports(entry):
    named = [(name, entry.get(field)) for name, field in
             (('TCP', 'tcp_ports'), ('UDP', 'udp_ports'), ('TCP', 'ports')) if entry.get(field)]
    if entry.get('port'):
        named.append(('TCP', [entry['port']]))
    return ', '.join(name + ' ' + ' '.join(str(port) for port in values) for name, values in named) or 'no port'


def capabilities(manifest):
    """Describe each request of a valid manifest in one plain line."""
    lines, resources = [], manifest['resources']
    for entry in resources.get('compute', ()):
        if entry['type'] == 'app_vm':
            lines.append('VM %s in the zone %s: %s MiB memory, %s CPUs, %s disk' % (
                entry['id'], entry['zone'], entry.get('memory_mb', 'default'), entry.get('vcpus', 'default'),
                entry.get('lv_size', platform_resource_model.IMAGE_LV_SIZE)))
            image = entry.get('image')
            if image:
                lines.append('VM %s connects to Tailscale, %s, and over IPv6 only to UDP ports of Tailscale, as each connector VM' % (
                    entry['id'], ports(platform_resource_compiler.TAILSCALE_FLOW)))
                lines.append('VM %s: Alpine packages %s; %d connector files; starts the service %s' % (
                    entry['id'], ' '.join(image['packages']), len(image.get('files', ())), image['service']))
                for container in image.get('containers', ()):
                    lines.append('VM %s: the container image %s, as %s; Klokast does not check its content' % (
                        entry['id'], container['image'], container['name']))
                testing = [name for name in image['packages'] if name.endswith('@testing')]
                if testing:
                    lines.append('VM %s: Alpine packages without security support, from Alpine edge/testing: %s' % (
                        entry['id'], ' '.join(name.removesuffix('@testing') for name in testing)))
                for operation in image.get('operations', ()):
                    lines.append('VM %s: the operation %s (kk app %s %s) sends %s to the VM; the controllers reach it on '
                                 'TCP %d through the Tailnet' % (
                                     entry['id'], operation['id'], manifest['app'], operation['id'],
                                     'no input' if operation['input'] == 'none' else
                                     'a secret of at most %d bytes from the family admin' % operation['max_bytes'],
                                     platform_resource_model.OPERATION_PORT))
        else:
            lines.append('Device %s in the zone iot' % entry['id'])
    for entry in resources.get('network', ()):
        kind = entry['type']
        text = {
            'wan_egress': 'the VM connects to the Internet, %s' % ports(entry),
            'device_wan_egress': 'the device %s connects to the Internet, %s' % (entry.get('device'), ports(entry)),
            'zone_to_device_tcp': 'the VM connects to the device %s, %s' % (entry.get('device'), ports(entry)),
            'rg_lan_ipp': 'printing from the home LAN',
            'rg_lan_tcp': 'the home LAN of the box connects to the VM, TCP %s' % entry.get('port'),
            'tailnet_exit_node': 'an exit node: Tailnet members can send all their Internet traffic through %s'
                                 % entry.get('tailnet'),
        }[kind]
        lines.append('Network ' + entry['id'] + ': ' + text)
    for entry in resources.get('tailnet', ()):
        name = entry['hostname_pattern']
        lines.append('Tailnet machine %s with %s' % (name, entry['tag']))
        for grant in entry.get('grants', ()):
            lines.append('Tailnet machine %s: access from %s to %s, %s' % (
                name, 'the VMs of this application on the other boxes' if grant['src'] == 'self' else grant['src'],
                grant.get('dst', name), ports(grant)))
    for section in ('compute', 'network', 'tailnet'):
        for entry in resources.get(section, ()):
            if entry.get('requires_capability'):
                lines.append('%s needs the box capability %s' % (entry['id'], entry['requires_capability']))
            if entry.get('required') is False and not entry.get('enabled_by_default'):
                lines.append(entry['id'] + ' is optional; a feature enables it')
    for entry in manifest.get('datasets', ()):
        size = entry['size'][:-1] if 'size' in entry else 'the parameter %s in' % entry.get('size_feature')
        disk = ' on a data disk of %s GiB of the VM %s' % (size, entry['vm']) if 'vm' in entry else ''
        lines.append('Stores user data %s%s: %s' % (entry['id'], disk, entry['rationale']))
    for entry in manifest.get('features', ()):
        kind = {'integer': 'an integer from %s to %s' % (entry.get('minimum'), entry.get('maximum')),
                'text': 'a text of at most %s characters' % entry.get('max_length'),
                'enum': ' or '.join(entry.get('values') or ()), 'boolean': 'true or false'}[entry['type']]
        lines.append('Parameter %s: %s%s' % (entry['id'], kind, ', default %s' % json.dumps(entry['default']) if 'default' in entry else ''))
    # The text of a manifest is untrusted: it must not add a line or control the terminal.
    return [command_failure.redact(line) for line in dict.fromkeys(lines)]


def parameters(manifest, current, requested):
    """The feature values after kk connector --set ID=VALUE; an empty VALUE removes the value of the Instance.

    The client sends text; the type of the feature in the manifest gives the value. The check of the
    changed Instance refuses a value outside the feature before the publication.
    """
    if not isinstance(requested, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in requested.items()):
        raise ChangeError('invalid parameters')
    kinds = {entry['id']: entry['type'] for entry in manifest.get('features', ())}
    values = dict(current)
    for name, text in requested.items():
        if name not in kinds:
            raise ChangeError('the connector has no parameter ' + command_failure.redact(name[:64]) +
                              '; it has: ' + (', '.join(sorted(kinds)) or 'none'))
        if text == '':
            values.pop(name, None)
        elif kinds[name] == 'boolean':
            if text not in ('true', 'false'):
                raise ChangeError('the parameter %s is true or false' % name)
            values[name] = text == 'true'
        elif kinds[name] == 'integer':
            if not text.isascii() or not text.isdigit() or len(text) > 10:
                raise ChangeError('the parameter %s is an integer' % name)
            values[name] = int(text)
        else:
            values[name] = text
    return values


def placement(mode, boxes):
    count = {'single-box': (1, 1), 'active-passive': (2, 2), 'multi-box': (1, None)}[mode]
    if len(set(boxes)) != len(boxes) or len(boxes) < count[0] or (count[1] and len(boxes) > count[1]):
        raise ChangeError('the placement ' + mode + ' of this connector needs ' + {
            'single-box': 'one --box BOX', 'active-passive': 'two: --box ACTIVE --box PASSIVE',
            'multi-box': 'one or more different --box BOX'}[mode])
    if mode == 'single-box':
        return {'mode': mode, 'box': boxes[0]}
    if mode == 'active-passive':
        return {'mode': mode, 'active': boxes[0], 'passive': boxes[1]}
    return {'mode': mode, 'boxes': boxes}


def manifest_mode(manifest):
    return manifest.get('placement_mode', 'active_passive').replace('_', '-')


def requested(request, instance, load):
    """Return (application after, old manifest, new manifest); None removes the declaration.

    LOAD(name, source, is_new) returns the manifest of a source after its check.
    """
    if not isinstance(request, dict) or not {'action', 'name'} <= set(request) <= FIELDS or request['action'] not in ACTIONS:
        raise ChangeError('invalid connector request')
    action, name = request['action'], request['name']
    if not isinstance(name, str) or not klokast_instance.IDENTIFIER.fullmatch(name):
        raise ChangeError('invalid application name')
    boxes = request.get('boxes') or []
    if not isinstance(boxes, list) or any(not isinstance(box, str) for box in boxes):
        raise ChangeError('invalid boxes')
    before = instance.get('apps', {}).get(name)
    old = before.get('source') if before else None
    after = copy.deepcopy(before) if before else {}
    if action == 'add':
        if old and before['desired-state'] == 'present':
            raise ChangeError(name + ' already has a connector; use kk connector update')
        source = {key: request[key] for key in ('repository', 'commit', 'maintainer-key') if key in request}
    else:
        if not old:
            raise ChangeError(name + ' has no connector in the Instance')
        if action == 'update' and before['desired-state'] != 'present':
            raise ChangeError(name + ' is absent; use kk connector add')
        source = dict(old)
        if action == 'update':
            source.update({key: request[key] for key in ('commit', 'maintainer-key') if key in request})
    connector_source.validate(source)
    previous = load(name, old, False) if old else None
    if action == 'remove':
        data = after.get('data') or {}
        datasets = [entry['id'] for entry in previous.get('datasets', ())]
        where = klokast_instance.placement_boxes(before.get('placement') or {}) if before.get('placement') else []
        for dataset in datasets:
            if dataset not in data:
                if not where or (before['placement']['mode'] == 'multi-box' and len(where) != 1):
                    raise ChangeError('declare the box that keeps the data %s of %s in the Instance first' % (dataset, name))
                box = before['placement'].get('active') or where[0]
                data[dataset] = {'box': box, 'retention': 'preserve'}
        # The Instance has an absent state only for an application that keeps data.
        return ({'desired-state': 'absent', 'source': old, 'data': data} if data else None), previous, None
    manifest = load(name, source, True)
    after.update({'desired-state': 'present', 'source': source})
    if request.get('features'):
        after['features'] = parameters(manifest, after.get('features') or {}, request['features'])
        if not after['features']:
            del after['features']
    if boxes:
        if action == 'update':
            raise ChangeError('update does not change the placement')
        after['placement'] = placement(manifest_mode(manifest), boxes)
    elif 'placement' not in after:
        raise ChangeError(name + ' needs a placement: add --box BOX')
    bind_vm_addresses(name, after, manifest, instance)
    return after, previous, manifest


def bind_vm_addresses(name, after, manifest, instance):
    """Bind each VM of the manifest on each placement box to an IPv4 address of its zone.

    The Platform chooses the address: it keeps an existing binding, else it takes the lowest host
    address that is not the router, dom0 or a reserved address of the zone, and that no other
    application binds on that box (doc/klokast-instance-specification.md). A binding of a VM that
    the manifest no longer has goes.
    """
    topology = platform_resource_model.load_topology(repo_root=REPO)
    used = {}
    for section in ('apps', 'inactive-apps'):
        for other, entry in (instance.get(section) or {}).items():
            if other == name:
                continue
            for field, key in (('app-vms', 'vm-ipv4-address'), ('devices', 'ipv4-address')):
                for by_box in (entry.get(field) or {}).values():
                    for box, value in by_box.items():
                        used.setdefault(box, set()).add(value.get(key))
    old, bindings = after.get('app-vms') or {}, {}
    for resource in platform_resource_model.app_vm_resources(manifest):
        zone_name, zone = platform_resource_model.resolve_zone(resource.get('zone'), name + '.' + resource['id'] + '.zone', topology)
        zone_addresses = {zone['router_ipv4_address'], zone.get('dom0_ipv4_address'), *zone.get('reserved_ipv4_addresses', [])}
        for box in klokast_instance.placement_boxes(after['placement']):
            value = (old.get(resource['id']) or {}).get(box)
            if value is None:
                taken = used.get(box, set()) | zone_addresses
                free = next((str(a) for a in ipaddress.ip_network(zone['cidr']).hosts() if str(a) not in taken), None)
                if free is None:
                    raise ChangeError('the zone %s on %s has no free address for the VM %s of %s' % (zone_name, box, resource['id'], name))
                value = {'vm-ipv4-address': free}
            bindings.setdefault(resource['id'], {})[box] = value
            used.setdefault(box, set()).add(value['vm-ipv4-address'])
    if bindings:
        after['app-vms'] = bindings
    else:
        after.pop('app-vms', None)


def report(request, instance, instance_sha512, after, previous, manifest):
    """The facts that the family admin confirms, with their digest."""
    before = instance.get('apps', {}).get(request['name']) or {}
    old, new = capabilities(previous) if previous else [], capabilities(manifest) if manifest else []
    source = (after or before).get('source')
    # An absent application runs nothing, so each of its capabilities is new again.
    running = before.get('desired-state') == 'present' and 'source' in before
    value = {'request': request, 'instance_sha512': instance_sha512, 'desired_state': after['desired-state'] if after else 'undeclared',
             'source': source, 'key_fingerprint': fingerprint(source),
             'new_key': not running or before['source'].get('maintainer-key') != source.get('maintainer-key'),
             'placement': (after or {}).get('placement'),
             'vm_addresses': sorted('%s on %s: %s' % (vm, box, value['vm-ipv4-address'])
                                    for vm, by_box in ((after or {}).get('app-vms') or {}).items() for box, value in by_box.items()),
             'data': sorted((after or {}).get('data') or {}),
             'parameters': ['%s = %s' % (key, json.dumps(value)) for key, value in sorted(((after or {}).get('features') or {}).items())],
             'capabilities': new, 'added': [line for line in new if not running or line not in old],
             'removed': [line for line in old if line not in new] if running else []}
    value['confirm'] = (request['action'] != 'update' or value['new_key'] or bool(value['added']) or
                        (before.get('features') or {}) != ((after or {}).get('features') or {}))
    value['approval'] = klokast_instance.digest(value)
    return value


def git(root, *arguments):
    return platform_source.command(['git', '-C', root, *arguments]).strip()


def require_published(root):
    """Fast-forward the live Instance checkout; refuse local work that a publication would carry."""
    if git(root, 'status', '--porcelain'):
        raise ChangeError('Instance has local edits at ' + str(root) + '; commit and push them first')
    git(root, 'fetch', '-q', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    if git(root, 'rev-list', 'refs/remotes/origin/main..HEAD'):
        raise ChangeError('Instance has unpublished commits at ' + str(root) + '; push them first')
    # The new Instance can declare a connector; its copy must exist before the checkout uses it.
    advance(root, 'refs/remotes/origin/main')


def advance(root, revision):
    """Move the live Instance checkout to a published revision after its connector copies exist."""
    document = git(root, 'show', revision + ':' + klokast_instance.INSTANCE_PATH)
    connector_source.ensure_all(json.loads(document, object_pairs_hook=platform_source.unique))
    git(root, 'merge', '-q', '--ff-only', revision)


def require_removed(name, instance):
    """Refuse to add an application while a VM of an earlier installation exists on any box.

    An added application was not present, so each VM with its tag is left from a removal that did not end. Two active
    VMs would each accept data. A box of the new placement counts too: its old VM runs until the apply job of that box.
    """
    try:
        devices = health_checks.tailnet_devices()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ChangeError('cannot read the Tailnet devices to check that no VM of ' + name + ' is left: ' + str(error)) from error
    left = health_checks.tailnet_vms(name, devices)
    if not left:
        return
    if name in (instance.get('apps') or {}):
        advice = '`kk connector remove ' + name + '`'
    else:
        # kk connector remove needs a declaration; the job of the box needs none.
        commit = platform_source.implementation()['commit']
        advice = ' and '.join('`tailscale ssh smith@%s-ops %s/ansible/bin/platform-connector-vm apply --app %s --box %s --commit %s --remove`' % (
            box, REPO, name, box, commit) for box in sorted(instance['boxes']) if any(vm.startswith(box + '-') for vm in left))
    raise ChangeError('an earlier removal of %s did not end: the Tailnet still has %s. Complete it first with %s' % (
        name, ', '.join(left), advice or 'the removal of these machines from the Tailnet'))


def prepare(request, root):
    """Return (report, application after the change) for the published Instance at ROOT."""
    raw = (root / klokast_instance.INSTANCE_PATH).read_bytes()
    instance = json.loads(raw, object_pairs_hook=platform_source.unique)
    with tempfile.TemporaryDirectory(prefix='klokast-connector-') as directory:
        def load(name, source, new):
            if new and not connector_source.copy_path(name, source).is_dir():
                # Unconfirmed: this fetch stays temporary.
                connector_source.fetch(directory, source)
                repository, text = directory, connector_source.manifest_text(directory, source)
            else:
                repository, text = connector_source.copy_path(name, source), connector_source.copy_text(name, source)
            manifest = klokast_instance.connector_manifest(name, text, source['commit'])
            for entry in manifest['resources'].get('compute', ()) if new else ():
                connector_source.recipe_files(repository, source,
                                              [item['source'] for item in entry.get('image', {}).get('files', ())])
            return manifest
        after, previous, manifest = requested(request, instance, load)
    if request['action'] == 'add':
        require_removed(request['name'], instance)
    return report(request, instance, hashlib.sha512(raw).hexdigest(), after, previous, manifest), after


def publish(request, root, approval, repo):
    """Check and compile the approved change in a private clone, push it, then use it."""
    shown, after = prepare(request, root)
    if shown['approval'] != approval:
        raise ChangeError('the Instance or the connector changed after the confirmation; run the command again')
    name = request['name']
    if after:
        connector_source.ensure(name, after['source'])
    with tempfile.TemporaryDirectory(prefix='klokast-connector-') as directory:
        candidate = Path(directory) / 'instance'
        platform_source.command(['git', 'clone', '-q', '--no-hardlinks', root, candidate])
        path = candidate / klokast_instance.INSTANCE_PATH
        instance = json.loads(path.read_bytes(), object_pairs_hook=platform_source.unique)
        before = instance.get('apps', {}).get(name) or {}
        # The owner of each box of the previous placement retires the VMs and the router rules of a removal.
        previous_boxes = klokast_instance.placement_boxes(before['placement']) if before.get('placement') else []
        if request['action'] == 'remove' and not previous_boxes:
            # A removal that stopped already deleted the placement: each box removes what it still has.
            previous_boxes = sorted(instance['boxes'])
        if after:
            instance.setdefault('apps', {})[name] = after
        else:
            del instance['apps'][name]
        path.write_text(json.dumps(instance, indent=2) + '\n')
        changed = bool(git(candidate, 'status', '--porcelain'))
        if changed:
            git(candidate, 'commit', '-q', '-m', 'Connector ' + request['action'] + ' ' + name, '--', klokast_instance.INSTANCE_PATH)
        snapshot, check = klokast_instance.load(candidate)
        if snapshot is None:
            raise ChangeError('the changed Instance is invalid; nothing was published: ' +
                              '; '.join(d['path'] + ' ' + d['message'] for d in check['diagnostics']))
        rendered = klokast_instance.resolve_registry(snapshot)
        # The compiler prints its reason and exits when it refuses the registry.
        compiled = platform_resource_compiler.compile_registry(
            path, [], repo_root=repo, registry_input=dict(rendered, registry_path=str(path)))
        # The boxes whose owner builds a VM of the application in the apply after the publication.
        boxes = sorted({spec['node'] for spec in compiled['app_vm_specs'] if spec['app'] == name and 'image' in spec})
        if not changed:
            return dict(shown, commit=git(root, 'rev-parse', 'HEAD'), changed=False, vm_boxes=boxes, previous_boxes=previous_boxes)
        git(root, 'fetch', '-q', candidate, 'HEAD')
        commit = git(root, 'rev-parse', 'FETCH_HEAD')
    git(root, 'push', '-q', 'origin', commit + ':refs/heads/main')
    git(root, 'merge', '-q', '--ff-only', commit)
    return dict(shown, commit=commit, changed=True, vm_boxes=boxes, previous_boxes=previous_boxes)
