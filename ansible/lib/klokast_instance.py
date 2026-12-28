"""Check a private Instance repository and render its projections.

This is the library of the `klokast` command; see doc/cli-tools.md. It reads
the Instance, the Instance Specification v1 schema, the cloud-provider
catalog, and the public application manifests. Only `init` writes: it creates
one new repository.

An operational error raises InstanceError. An Instance that does not satisfy
the specification gives diagnostics, not an exception.
"""
from datetime import datetime, timedelta, timezone
import functools
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import subprocess
import urllib.parse

import yaml

import command_failure
import vm_lifecycle_roles as vm_roles

SOURCE = Path(__file__).resolve().parents[2]
# The installed copy in /usr/local/lib/klokast reads the public data of the controller checkout.
REPO = SOURCE if (SOURCE / 'schemas').is_dir() else Path('/home/smith/src/klokast/klokast-box')
INSTANCE_PATH = 'klokast-instance.json'
SCHEMA = 'schemas/klokast-instance-v1.schema.json'
MANIFEST_SCHEMA = 'schemas/klokast-connector-manifest-v1.schema.json'
MAX_FILE = 1024 * 1024
MAX_VALUES = 64 * 1024
# Direct development builds have no release identity.
ENGINE = {'repository': 'unverified', 'ref': 'unverified', 'commit': '0' * 40}
VERSION = '0.1.0-dev'

IDENTIFIER = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
JSON_NAME = re.compile(r'[A-Za-z_$][A-Za-z0-9_$-]*')
PROVIDER_ID = re.compile(r'[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?')
DNS_DOMAIN = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+')
TAG = re.compile(r'tag:[a-z0-9][a-z0-9-]{0,62}')
DIGEST = re.compile(r'[0-9a-f]{128}')
UTC_TIME = re.compile(r'([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z')
SECRET_ASSIGNMENT = re.compile(
    r'''(?i)['"]?(?:password|passwd|secret|token|api[_-]?key|auth[_-]?key|private[_-]?key)['"]?'''
    r'''[ \t]*[:=][ \t]*['"]?([^#'" \t\r\n]{8,})''')
SECRET_TOKENS = (re.compile(r'tskey-[A-Za-z0-9_-]{8,}'), re.compile(r'gh[pousr]_[A-Za-z0-9_]{8,}'),
                 re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'))
RESERVED_SUFFIXES = ('bootstrap', 'dom0', 'router', 'bak', 'dmz', 'iot', 'usr', 'ops', 'air', 'airunner',
                     'builder', 'vpn-egress')
RUNTIME_SUFFIXES = ('dom0', 'router', 'ops', 'air')
OBSOLETE = {'klokast.yml', 'klokast.lock.yml', 'ops/deployment.yml', 'ops/platform-resources.yml'}
FORBIDDEN_PARTS = {'.klokast', '.generated', 'generated', 'state', 'runtime', 'secrets'}
FORBIDDEN_SUFFIXES = ('.tfstate', '.tfstate.backup', '.key', '.pem', '.p12')
# Manifest capability names and their Instance Specification v1 names.
CAPABILITIES = {'overlay': 'overlay', 'rg-lan': 'rg-lan', 'ap-uplink': 'local-ap-uplink',
                'direct-egress': 'direct-wan-egress', 'edge-ingress': 'edge-tunnel-ingress',
                'direct-ingress': 'direct-wan-ingress', 'vpn-egress': 'vpn-wan-egress'}
LEGACY_CAPABILITIES = ('ap-uplink', 'direct-egress', 'direct-ingress', 'edge-ingress', 'local-lan', 'overlay',
                       'rg-lan', 'vpn-egress')
PRIVATE_IPV4 = tuple(ipaddress.IPv4Network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
RESERVED_IPV4 = tuple(ipaddress.IPv4Network(n) for n in (
    '0.0.0.0/8', '100.64.0.0/10', '192.0.0.0/24', '192.0.2.0/24', '198.18.0.0/15', '198.51.100.0/24',
    '203.0.113.0/24', '240.0.0.0/4'))
LOCAL_SUFFIXES = ('local', 'lan', 'localhost', 'ts.net', 'tailscale.com', 'internal', 'home.arpa')
INVENTORY_GROUPS = ('bootstrap', 'dom0', 'vm_dom0', 'router', 'ops', 'air', 'vpn_egress', 'control_vms')
INVENTORY_ROLES = (('bootstrap', 'bootstrap'), ('dom0', 'dom0'), ('router', 'router'), ('ops', 'ops'),
                   ('air', 'air'), ('vpn_egress', 'vpn-egress'))
MAX_OBSERVATION_AGE = timedelta(hours=1)
MAX_CLOCK_SKEW = timedelta(minutes=5)


class InstanceError(RuntimeError):
    """An operational failure: the result does not describe the Instance."""


class Incomplete(ValueError):
    """The checked Instance has a value that a projection cannot render."""


class InitRefused(ValueError):
    """`init` refused its values or its destination."""

    def __init__(self, diagnostics):
        super().__init__('instance values or destination failed validation')
        self.diagnostics = diagnostics


def diagnostic(path, code, message):
    return {'path': path or '.', 'code': code, 'message': message}


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(value):
    return hashlib.sha512(canonical(value).encode()).hexdigest()


def git(root, *arguments):
    """Run git without the configuration or the GIT_* variables of the caller."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')
    try:
        return subprocess.run(['git', '-C', str(root), *arguments], env=environment, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise InstanceError('git ' + arguments[0] + ' in ' + str(root) + ': ' + command_failure.detail(error)) from error


# JSON and YAML input

class _Repeated(list):
    """The members of a JSON object that repeats a key, in document order."""


def _members(pairs):
    keys = [key for key, _ in pairs]
    return _Repeated(pairs) if len(set(keys)) != len(keys) else dict(pairs)


def _no_constant(name):
    raise ValueError('JSON has no value ' + name)


def _first_repeated(value, path):
    if isinstance(value, _Repeated):
        seen = set()
        for key, item in value:
            if key in seen:
                return path + '.' + key
            seen.add(key)
            found = _first_repeated(item, path + '.' + key)
            if found:
                return found
    elif isinstance(value, dict):
        for key, item in value.items():
            found = _first_repeated(item, path + '.' + key)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _first_repeated(item, path)
            if found:
                return found
    return None


def decode_json(content):
    """Return (value, None), or (None, '$.path') of the first repeated key.

    Raise ValueError when the content is not one UTF-8 JSON document.
    """
    try:
        value = json.loads(content.decode('utf-8'), object_pairs_hook=_members, parse_constant=_no_constant)
    except RecursionError as error:
        raise ValueError('JSON nesting is too deep') from error
    repeated = _first_repeated(value, '$')
    if repeated:
        return None, repeated
    canonical(value).encode()  # A lone surrogate escape raises UnicodeEncodeError, a ValueError.
    return value, None


class _ManifestLoader(yaml.SafeLoader):
    """Safe YAML without anchors, aliases, merge keys, repeated keys, or keys that are not strings."""

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, 'anchor', None):
            raise yaml.composer.ComposerError(None, None, 'YAML anchors and aliases are forbidden', event.start_mark)
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _ in node.value:
            if key.tag != 'tag:yaml.org,2002:str' or key.value in keys:
                raise yaml.constructor.ConstructorError(None, None, 'YAML mapping keys must be unique strings',
                                                        key.start_mark)
            keys.add(key.value)
        return super().construct_mapping(node, deep=deep)


def _strings(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _unprintable(value):
    """Return the strings and keys of VALUE that hold a control or format character."""
    if isinstance(value, str):
        return [] if value.isprintable() else [value]
    if isinstance(value, dict):
        value = [item for pair in value.items() for item in pair]
    return [text for item in value for text in _unprintable(item)] if isinstance(value, list) else []


def read_manifest(text, where):
    """Parse the text of one application manifest from WHERE."""
    try:
        value = yaml.load(text, Loader=_ManifestLoader)
        json.dumps(value)
    except (ValueError, TypeError, RecursionError, yaml.YAMLError) as error:
        raise InstanceError('application manifest ' + where + ' is not safe JSON-compatible YAML: ' +
                            command_failure.detail(error)) from error
    # A maintainer writes this text and the family admin reads it on a terminal (doc/connectors.md#trust).
    unprintable = _unprintable(value)
    if unprintable:
        raise InstanceError('application manifest ' + where + ' has a control or format character in ' +
                            ', '.join(ascii(item)[:80] for item in unprintable))
    if not isinstance(value, dict) or not isinstance(value.get('app'), str) or not value['app']:
        raise InstanceError('application manifest ' + where + ' has no app ID')
    return value


def connector_manifest(app_id, text, commit):
    """Parse the manifest of a connector commit; it must satisfy the manifest interface of this release."""
    where = app_id + '@' + commit
    value = read_manifest(text, where)
    labelled = re.fullmatch(re.escape(value['app']) + '-([a-z0-9]{1,16})', app_id)
    if app_id != value['app'] and not labelled:
        raise InstanceError('connector manifest ' + where + ' is for the application ' + repr(value['app']) +
                            ', or ' + repr(value['app'] + '-LABEL') + ' with a LABEL of 1-16 letters and digits')
    faults = manifest_faults(value)
    if faults:
        raise InstanceError('connector manifest ' + where + ': ' + MANIFEST_SCHEMA + ' refuses ' + '; '.join(faults))
    if labelled:
        _label_names(app_id, labelled[1], value)
    _derive_tags(app_id, value, where)
    _complete(value, 'connector manifest ' + where)
    return value


def _complete(value, where):
    """Write what the Platform derives from the one VM of a connector, and refuse a manifest that says otherwise.

    So the report, the router rules and the Tailnet policy read one name, one zone and one state of
    each resource (doc/connectors.md#manifest).
    """
    resources = value['resources']
    vms = [entry for entry in resources.get('compute') or () if entry['type'] == 'app_vm']
    if len(vms) > 1:
        raise InstanceError(where + ' has the VMs ' + ', '.join(entry['id'] for entry in vms) + '; a connector has one app_vm')
    derived = {}
    if vms:
        derived = {'from_zone': vms[0]['zone'], 'hostname_pattern': '{box}-' + vms[0].get('hostname_suffix', vms[0]['id'])}
    optional = {name for feature in value.get('features') or () for names in (feature.get('resource_bindings') or {}).values()
                for name in names}
    for section, field in (('network', 'from_zone'), ('tailnet', 'hostname_pattern')):
        for entry in resources.get(section) or ():
            # A feature enables an optional resource; each other resource is active.
            if entry.setdefault('required', entry['id'] not in optional) and entry['id'] in optional:
                raise InstanceError(where + ': a feature binds ' + entry['id'] + ', so it cannot be required')
            if section == 'network' and entry['type'] not in ('wan_egress', 'zone_to_device_tcp'):
                continue
            if not vms:
                if field not in entry:
                    raise InstanceError(where + ': ' + entry['id'] + ' needs an app_vm')
            elif entry.setdefault(field, derived[field]) != derived[field]:
                raise InstanceError(where + ': ' + entry['id'] + ' has the ' + field + ' ' + entry[field] + ', and the VM ' +
                                    vms[0]['id'] + ' has ' + derived[field] + '; leave out ' + field)


def _label_names(app_id, label, value):
    """Give one more installation of a connector its own machine names (doc/connectors.md#more-than-one-installation).

    The Platform derives each other name (tag, disk, router rule, controller record) from the application name.
    """
    value['app'] = app_id
    resources = value.get('resources') or {}
    for entry in resources.get('compute') or ():
        # No dash: BOX-NAME of a VM has one meaning.
        entry['hostname_suffix'] = entry.get('hostname_suffix', entry['id']) + label
    for section in ('compute', 'tailnet'):
        for entry in resources.get(section) or ():
            for field in ('hostname_default', 'hostname', 'hostname_pattern'):
                if field in entry:
                    entry[field] += label


TAG_FIELDS = ('tailnet_tag_default', 'management_tag_default', 'tag', 'tag_default', 'tag_pattern')


def _derive_tags(app_id, value, where):
    """Give the application its Tailnet tag; a connector that names a tag could take another identity."""
    resources = value.get('resources') or {}
    for section in ('compute', 'tailnet'):
        for entry in resources.get(section) or ():
            named = [field for field in TAG_FIELDS if field in entry]
            if named:
                raise InstanceError('connector manifest ' + where + ': ' + section + ' ' + entry['id'] + ' names a Tailnet tag in ' +
                                    ', '.join(named) + '; the Platform derives tag:app-' + app_id)
            if section == 'tailnet':
                entry['tag'] = 'tag:app-' + app_id
            elif entry['type'] == 'app_vm':
                entry['tailnet_tag_default'] = 'tag:app-' + app_id


def catalog(instance):
    """Return the manifest of each application and the fault of each unusable connector.

    An application with a source uses only its connector copy, never apps/.
    """
    import connector_source
    result, faults = dict(manifests()), {}
    for app_id, app in sorted((instance.get('apps') or {}).items()):
        if 'source' in app:
            result.pop(app_id, None)
            try:
                text = connector_source.copy_text(app_id, app['source'])
                result[app_id] = _summary(connector_manifest(app_id, text, app['source']['commit']))
            except (InstanceError, connector_source.ConnectorError) as error:
                faults[app_id] = str(error)
    return result, faults


@functools.cache
def manifests():
    """Read every manifest of apps/ once; a fault is an operational error."""
    result = {}
    for path in sorted(REPO.glob('apps/*/platform-resources.yml')):
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, ValueError) as error:
            raise InstanceError('read application manifest ' + str(path) + ': ' + command_failure.detail(error)) from error
        value = read_manifest(text, str(path))
        if value['app'] in result:
            raise InstanceError('duplicate application manifest ' + value['app'])
        result[value['app']] = _summary(value)
    return result


# The characters of a text parameter; the manifest schema $defs.text-value has the same pattern.
TEXT_VALUE = re.compile(r'[A-Za-z0-9._:$/+=@-]{1,256}')

def _summary(value):
    """The parts of a manifest that the Instance rules use."""
    placement = value.get('placement_mode')
    manifest = {'placement_mode': placement.replace('_', '-') if isinstance(placement, str) else '',
                'features': {}, 'data': set(), 'resources': {}}
    for entry in value.get('features') if isinstance(value.get('features'), list) else ():
        if isinstance(entry, dict) and isinstance(entry.get('id'), str) and entry['id']:
            bindings = entry.get('resource_bindings')
            manifest['features'][entry['id']] = {
                'kind': entry.get('type') if isinstance(entry.get('type'), str) else '',
                'values': set(_strings(entry.get('values'))),
                'minimum': entry.get('minimum'), 'maximum': entry.get('maximum'), 'max_length': entry.get('max_length'),
                'resources': {key: _strings(item) for key, item in bindings.items()}
                if isinstance(bindings, dict) else {}}
    for entry in value.get('datasets') if isinstance(value.get('datasets'), list) else ():
        if isinstance(entry, dict) and isinstance(entry.get('id'), str) and entry['id']:
            manifest['data'].add(entry['id'])
    resources = value.get('resources') if isinstance(value.get('resources'), dict) else {}
    for section in ('compute', 'network', 'tailnet'):
        for entry in resources.get(section) if isinstance(resources.get(section), list) else ():
            if not isinstance(entry, dict) or not isinstance(entry.get('id'), str) or not entry['id']:
                continue
            capability = entry.get('requires_capability')
            if not isinstance(capability, str) or not capability:
                access = entry.get('access')
                capability = access.get('capability') if isinstance(access, dict) else ''
            kind = entry.get('type')
            manifest['resources'][entry['id']] = {
                'required': (entry.get('required') is True or entry.get('enabled_by_default') is True or
                             section == 'compute'),
                'capability': capability if isinstance(capability, str) else '',
                'managed_device': section == 'compute' and kind == 'managed_iot_device',
                'app_vm': section == 'compute' and kind == 'app_vm'}
    return manifest


@functools.cache
def cloud_providers():
    return validate_cloud_providers((REPO / 'cloud-providers.json').read_bytes())


def validate_cloud_providers(content):
    try:
        value, repeated = decode_json(content)
    except ValueError as error:
        raise InstanceError('decode cloud-provider catalog: ' + str(error)) from error
    if repeated:
        raise InstanceError('duplicate cloud-provider catalog key at ' + repeated)
    if not isinstance(value, dict) or not value:
        raise InstanceError('cloud-provider catalog must be a non-empty object')
    for name, entry in value.items():
        if not PROVIDER_ID.fullmatch(name):
            raise InstanceError('cloud-provider ID ' + json.dumps(name) + ' is not normalized')
        if not isinstance(entry, dict) or set(entry) != {'name', 'domain', 'comment'}:
            raise InstanceError('cloud-provider ' + json.dumps(name) + ' must contain only name, domain, and comment')
        if not all(isinstance(entry[field], str) for field in entry):
            raise InstanceError('cloud-provider ' + json.dumps(name) + ' fields must be strings')
        if entry['name'] != name:
            raise InstanceError('cloud-provider ' + json.dumps(name) + ' name must equal its ID')
        if len(entry['domain']) > 253 or not DNS_DOMAIN.fullmatch(entry['domain']):
            raise InstanceError('cloud-provider ' + json.dumps(name) + ' domain must be a lowercase DNS name')
        if len(entry['comment']) > 500:
            raise InstanceError('cloud-provider ' + json.dumps(name) + ' comment exceeds 500 characters')
    return value


# Schema validation. JSON Schema patterns are ECMA-262 regular expressions: '$' matches only at the end.

@functools.cache
def _ecma_pattern(pattern):
    return re.compile(pattern[:-1] + r'\Z' if pattern.endswith('$') and not pattern.endswith('\\$') else pattern)


def _pattern(validator, pattern, instance, schema):
    import jsonschema
    if validator.is_type(instance, 'string') and not _ecma_pattern(pattern).search(instance):
        yield jsonschema.ValidationError(repr(instance) + ' does not match ' + repr(pattern))


def _uri(value):
    if not isinstance(value, str):
        return True
    parts = urllib.parse.urlsplit(value)
    return (bool(re.fullmatch(r'[A-Za-z][A-Za-z0-9+.-]*', parts.scheme)) and
            all(character.isprintable() and not character.isspace() for character in value))


@functools.cache
def _validator(schema_path=SCHEMA):
    # Only the schema check needs the library; the other rules import without it.
    try:
        import jsonschema
    except ImportError as error:
        raise InstanceError('the check with ' + schema_path + ' needs the Alpine package py3-jsonschema: ' +
                            str(error)) from error
    formats = jsonschema.FormatChecker(formats=())
    formats.checks('uri', raises=ValueError)(_uri)
    schema = json.loads((REPO / schema_path).read_text(encoding='utf-8'))
    validator = jsonschema.validators.extend(jsonschema.Draft202012Validator, {'pattern': _pattern})
    validator.check_schema(schema)
    return validator(schema, format_checker=formats)


def schema_errors(value, schema_path=SCHEMA):
    """Return the sorted JSON locations of the innermost errors of SCHEMA_PATH (the Instance schema by default)."""
    def leaves(error):
        if not error.context:
            return [error.absolute_path]
        return [path for cause in error.context for path in leaves(cause)]

    return sorted({_location(path) for error in _validator(schema_path).iter_errors(value) for path in leaves(error)})


def _location(path):
    location = '$'
    for token in map(str, path):
        location += ('.' + token if IDENTIFIER.fullmatch(token) or JSON_NAME.fullmatch(token)
                     else '[' + json.dumps(token, ensure_ascii=False) + ']')
    return location


def manifest_faults(value):
    """Why the manifest schema refuses a public manifest: each location with the reason of the validator.

    Of the types that an entry can have, the one with the fewest errors gives the reason.
    """
    def leaves(error):
        if not error.context:
            return [_location(error.absolute_path) + ': ' + error.message[:300]]
        types = {}
        for cause in error.context:
            types.setdefault(cause.schema_path[0], []).extend(leaves(cause))
        return min(types.values(), key=len)

    return sorted({text for error in _validator(MANIFEST_SCHEMA).iter_errors(value) for text in leaves(error)})


# Address and endpoint rules

def ipv4(text):
    try:
        return ipaddress.IPv4Address(text)
    except (ipaddress.AddressValueError, TypeError):
        return None


def global_unicast(address):
    return not (address in (ipaddress.IPv4Address('0.0.0.0'), ipaddress.IPv4Address('255.255.255.255')) or
                address.is_loopback or address.is_multicast or address.is_link_local)


def public_ipv4(text):
    address = ipv4(text)
    return (address is not None and global_unicast(address) and
            not any(address in network for network in PRIVATE_IPV4 + RESERVED_IPV4))


def public_https(value):
    """An HTTPS URL of a public name or address, without credentials, port, or fragment."""
    if not isinstance(value, str) or any(character in value for character in '#\r\n\t '):
        return False
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return False
    after = parts.netloc.rsplit(']', 1)[-1]
    port = after.rsplit(':', 1)[1] if ':' in after else ''
    if parts.scheme != 'https' or '@' in parts.netloc or parts.fragment or port not in ('', '443'):
        return False
    host = (parts.hostname or '').lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return address.version == 4 and public_ipv4(host)
    if '.' not in host or host.endswith('.'):
        return False
    if any(host == suffix or host.endswith('.' + suffix) for suffix in LOCAL_SUFFIXES):
        return False
    for label in host.split('.'):
        if (not 0 < len(label) <= 63 or label[0] == '-' or label[-1] == '-' or
                not re.fullmatch(r'[a-z0-9-]+', label)):
            return False
    # Malformed numeric IPv4 names are not DNS names.
    return len(host) <= 253 and host.strip('0123456789.') != ''


def valid_routing_profile(profile):
    if not isinstance(profile, dict):
        return False
    bootstrap, resolvers = profile.get('bootstrap-dns') or [], profile.get('vpn-dns') or []
    if len(bootstrap) != 2 or bootstrap[0] == bootstrap[1] or len(resolvers) != 2 or resolvers[0] == resolvers[1]:
        return False
    url = profile.get('domain-list-url')
    return (all(public_ipv4(address) for address in bootstrap) and all(public_https(url) for url in resolvers) and
            (url is None or public_https(url)))


def private_subnet(text):
    try:
        network = ipaddress.IPv4Network(text)
    except (ValueError, TypeError):
        return False
    return (str(network) == text and 16 <= network.prefixlen <= 30 and
            any(network.network_address in block for block in PRIVATE_IPV4))


def utc_time(text):
    match = UTC_TIME.fullmatch(text) if isinstance(text, str) else None
    try:
        return datetime(*map(int, match.groups()), tzinfo=timezone.utc) if match else None
    except ValueError:
        return None


# Check

def placement_boxes(placement):
    mode = placement.get('mode')
    if mode == 'single-box':
        return [placement.get('box', '')]
    if mode == 'active-passive':
        return [placement.get('active', ''), placement.get('passive', '')]
    if mode == 'multi-box':
        return list(placement.get('boxes') or [])
    return []


def _read_regular(root, relative):
    """Read a tracked file below root; no component can be a symbolic link."""
    clean = posixpath.normpath(relative)
    if (not relative or '\\' in relative or relative.startswith('/') or clean != relative or
            clean in ('.', '..') or clean.startswith('../')):
        raise ValueError('unsafe relative path')
    current = root
    for part in clean.split('/'):
        current = current / part
        if stat.S_ISLNK(current.lstat().st_mode):
            raise ValueError('symbolic link is not permitted')
    info = current.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('path is not a regular file')
    if info.st_size > MAX_FILE:
        raise ValueError('file exceeds the one-MiB limit')
    content = current.read_bytes()
    if b'\0' in content:
        raise ValueError('file has a NUL byte')
    return content


def secret_lines(content):
    """Return the numbers of the lines that look like a raw secret; never the values."""
    return [number for number, line in enumerate(content.decode('utf-8', 'replace').split('\n'), 1)
            if SECRET_ASSIGNMENT.search(line) or any(token.search(line) for token in SECRET_TOKENS)]


def _forbidden(path):
    parts = path.split('/')
    return (bool(FORBIDDEN_PARTS & set(parts)) or parts[-1] == '.env' or
            any(parts[-1].endswith(suffix) for suffix in FORBIDDEN_SUFFIXES))


class _Checker:
    def __init__(self, root):
        self.root, self.diagnostics, self.tracked = root, [], set()

    def add(self, path, code, message):
        self.diagnostics.append(diagnostic(path, code, message))

    def report(self):
        unique = sorted({(d['path'], d['code'], d['message']) for d in self.diagnostics})
        diagnostics = [diagnostic(*item) for item in unique]
        return {'valid': not diagnostics, 'diagnostics': diagnostics}

    def repository(self):
        top = git(self.root, 'rev-parse', '--show-toplevel')
        if top.returncode:
            self.add('.', 'git.repository', 'instance must be a standalone Git repository')
            return False
        if Path(os.path.realpath(os.fsdecode(top.stdout.strip()))) != self.root:
            self.add('.', 'git.repository', 'instance must be the root of a standalone Git repository')
            return False
        superproject = git(self.root, 'rev-parse', '--show-superproject-working-tree')
        if superproject.returncode == 0 and superproject.stdout.strip():
            self.add('.', 'git.repository', 'instance must not be embedded as a Git submodule')
        tracked = git(self.root, 'ls-files', '-z')
        if tracked.returncode:
            self.add('.', 'git.tracked', 'cannot enumerate tracked instance inputs')
            return False
        self.tracked = {os.fsdecode(name) for name in tracked.stdout.split(b'\0') if name}
        return True

    def tracked_files(self):
        for path in sorted(self.tracked):
            if path in OBSOLETE:
                self.add(path, 'tracked.obsolete',
                         'the unreleased YAML Contract input is not permitted by the Instance Specification')
            if _forbidden(path):
                self.add(path, 'tracked.forbidden',
                         'generated state, secret paths, and key material must not be tracked')
            full = self.root / path
            try:
                info = full.lstat()
            except OSError:
                self.add(path, 'tracked.missing', 'tracked path is not readable from the worktree')
                continue
            if stat.S_ISLNK(info.st_mode):
                self.add(path, 'path.symlink', 'tracked symbolic links are not permitted')
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_size > MAX_FILE:
                self.add(path, 'tracked.size', 'tracked file exceeds the one-MiB validation limit')
                continue
            try:
                content = full.read_bytes()
            except OSError:
                self.add(path, 'tracked.read', 'tracked file cannot be read')
                continue
            if b'\0' in content:
                self.add(path, 'tracked.binary', 'binary content is not permitted in the instance repository')
                continue
            for number in secret_lines(content):
                self.add(path + ':' + str(number), 'secret.raw', 'possible raw secret value is tracked')

    def instance(self):
        if INSTANCE_PATH not in self.tracked:
            self.add(INSTANCE_PATH, 'git.untracked', 'authoritative input must be tracked by Git')
            return None
        try:
            content = _read_regular(self.root, INSTANCE_PATH)
        except FileNotFoundError:
            self.add(INSTANCE_PATH, 'path.missing', 'authoritative input does not exist')
            return None
        except (OSError, ValueError):
            self.add(INSTANCE_PATH, 'path.read', 'authoritative input cannot be read')
            return None
        try:
            value, repeated = decode_json(content)
        except ValueError:
            self.add(INSTANCE_PATH, 'json.syntax', 'authoritative input must be one valid JSON document')
            return None
        if repeated:
            self.add(INSTANCE_PATH + repeated, 'json.duplicate', 'duplicate JSON object key is forbidden')
            return None
        locations = schema_errors(value)
        for location in locations:
            self.add(INSTANCE_PATH + location, 'schema.invalid',
                     'document does not satisfy the Instance Specification v1 schema')
        return None if locations else value

    def semantics(self, instance, providers, catalog):
        at = INSTANCE_PATH + '$.'
        members = instance['tailscale']['members'].values()
        roles = [set(member.get('roles') or ()) for member in members]
        if not any({'operator', 'family'} <= member for member in roles):
            self.add(at + 'tailscale.members', 'tailscale.operator-family',
                     'one member must have both operator and family roles')
        boxes = instance['boxes']
        controllers = instance.get('controllers') or []
        generated, sites = {}, {}
        for box in sorted(boxes):
            value, path = boxes[box], at + 'boxes.' + box
            connectivity = value.get('connectivity') or []
            if not valid_routing_profile(value.get('routing-profile')):
                self.add(path + '.routing-profile', 'routing.profile',
                         'routing profile requires distinct public IPv4 bootstrap resolvers and public HTTPS URLs '
                         'without credentials or fragments')
            site = (value.get('country', ''), value.get('description', ''))
            if sites.setdefault(value.get('site', ''), site) != site:
                self.add(path + '.site', 'site.inconsistent',
                         'boxes with the same site label must use the same country and description')
            if 'overlay' not in connectivity:
                self.add(path + '.connectivity', 'connectivity.overlay',
                         'an Instance Specification v1 box must enable the overlay capability')
            lan = value.get('rg-lan')
            if ('rg-lan' in connectivity) != (lan is not None):
                self.add(path + '.rg-lan', 'rg-lan.configuration',
                         'rg-lan connectivity and its IPv4 subnet must be declared together')
            if lan is not None and not private_subnet(lan.get('ipv4-cidr')):
                self.add(path + '.rg-lan', 'rg-lan.subnet',
                         'RG LAN requires a canonical private IPv4 subnet with prefix length 16 through 30')
            if ('vpn-wan-egress' in connectivity) != (value.get('vpn-egress') is not None):
                self.add(path + '.vpn-egress', 'vpn.configuration',
                         'vpn-wan-egress and vpn-egress must be declared together')
            if any(box == suffix or box.endswith('-' + suffix) for suffix in RESERVED_SUFFIXES):
                self.add(path, 'identity.box', 'box ID ends in a reserved runtime role')
            if box in providers:
                self.add(path, 'identity.cloud-collision', 'box ID collides with a cloud-provider runtime prefix')
            for suffix in RUNTIME_SUFFIXES:
                name = box + '-' + suffix
                if len(name) > 63 or not IDENTIFIER.fullmatch(name):
                    self.add(path, 'identity.runtime', 'box ID cannot produce safe runtime names')
                if name in generated:
                    self.add(path, 'identity.runtime', 'generated runtime name collides with ' + generated[name])
                generated[name] = box
        # Controller authority is a function of these declarations; see doc/architecture.md#controller.
        for index, box in enumerate(controllers):
            if box not in boxes:
                self.add(at + 'controllers[' + str(index) + ']', 'reference.box', 'controller references an unknown box')
        owner = instance.get('platform-owner', '')
        if owner and owner not in controllers:
            self.add(at + 'platform-owner', 'reference.controller', 'platform-owner must be a box in controllers')
        self.runners(at, instance, boxes)
        for app_id, app in (instance.get('apps') or {}).items():
            self.application(at + 'apps.' + app_id, app, catalog.get(app_id), boxes)

    def runners(self, at, instance, boxes):
        users, numbers = instance.get('airunner-git-users') or {}, {}
        if len(set(users.values())) != len(users):
            self.add(at + 'airunner-git-users', 'airunner.git-user', 'each harness must have its own Git user name')
        for name, value in sorted(instance['airunners'].items()):
            path = at + 'airunners.' + name
            box, role = vm_roles.runner(name) or (None, None)
            if box is None or role.removeprefix('air-') in RESERVED_SUFFIXES and role != 'air':
                self.add(path, 'identity.airunner', 'the name of a runner is <box>-air or <box>-air-<slug>; the slug has '
                         '1 to 12 lowercase letters and digits and is not the name of a Platform role')
                continue
            if box not in boxes:
                self.add(path, 'reference.box', 'the runner references an unknown box')
            if value['harness'] not in users:
                self.add(path + '.harness', 'airunner.git-user', 'airunner-git-users has no name for this harness')
            if (role == 'air') == ('number' in value):
                self.add(path + '.number', 'airunner.number', '<box>-air has no number, and each additional runner of a box has one')
            elif numbers.setdefault((box, value.get('number')), name) != name:
                self.add(path + '.number', 'airunner.number', 'the number is in use by ' + numbers[(box, value['number'])])

    def application(self, path, app, manifest, boxes):
        if manifest is None:
            self.add(path, 'app.unsupported', 'application has no source and no manifest in apps/')
            return
        placement = app.get('placement')
        if placement is not None:
            if any(box not in boxes for box in placement_boxes(placement)):
                self.add(path + '.placement', 'reference.box', 'application placement references an unknown box')
            if placement.get('mode') == 'active-passive' and placement.get('active', '') == placement.get('passive', ''):
                self.add(path + '.placement', 'placement.cardinality',
                         'active and passive placements must use different boxes')
            if manifest['placement_mode'] and manifest['placement_mode'] != placement.get('mode'):
                self.add(path + '.placement.mode', 'placement.mode',
                         'placement mode does not match the embedded public manifest')
        features = app.get('features') or {}
        for feature, value in features.items():
            definition = manifest['features'].get(feature)
            if definition is None:
                self.add(path + '.features.' + feature, 'feature.unknown',
                         'feature is not declared by the embedded public manifest')
            elif definition['kind'] == 'boolean':
                if not isinstance(value, bool):
                    self.add(path + '.features.' + feature, 'feature.type', 'feature must be Boolean')
            elif definition['kind'] == 'integer':
                low, high = definition['minimum'], definition['maximum']
                if type(value) is not int or not isinstance(low, int) or not isinstance(high, int) or not low <= value <= high:
                    self.add(path + '.features.' + feature, 'feature.value',
                             'feature must be an integer from %s to %s' % (low, high))
            elif definition['kind'] == 'text':
                if (not isinstance(value, str) or not TEXT_VALUE.fullmatch(value) or
                        not isinstance(definition['max_length'], int) or len(value) > definition['max_length']):
                    self.add(path + '.features.' + feature, 'feature.value',
                             'feature must be at most %s characters of A-Z a-z 0-9 . _ : $ / + = @ -' % definition['max_length'])
            elif not isinstance(value, str) or value not in definition['values']:
                self.add(path + '.features.' + feature, 'feature.value', 'feature must use one declared value')
        if app.get('desired-state') == 'present' and placement is not None:
            selected = {name for name, resource in manifest['resources'].items() if resource['required']}
            for feature, value in features.items():
                if feature in manifest['features']:
                    choice = 'true' if value is True else value if isinstance(value, str) else ''
                    selected.update(manifest['features'][feature]['resources'].get(choice, ()))
            for name in sorted(selected):
                wanted = manifest['resources'].get(name, {}).get('capability', '')
                if not wanted:
                    continue
                if wanted not in CAPABILITIES:
                    self.add(path + '.placement', 'resource.capability',
                             'resource ' + name + ' requires capability ' + wanted +
                             ', which Instance Specification v1 cannot enable')
                    continue
                for box in placement_boxes(placement):
                    if box in boxes and CAPABILITIES[wanted] not in (boxes[box].get('connectivity') or []):
                        self.add(path + '.placement', 'resource.capability',
                                 'resource ' + name + ' requires ' + CAPABILITIES[wanted] + ' on placement box ' + box)
        for data_id, data in (app.get('data') or {}).items():
            if data_id not in manifest['data']:
                self.add(path + '.data.' + data_id, 'data.unknown',
                         'data ID is not declared by the embedded public manifest')
            if data.get('box', '') not in boxes:
                self.add(path + '.data.' + data_id + '.box', 'reference.box', 'data references an unknown box')

    def registry_settings(self, instance, catalog):
        # Collisions are local to a box. Two sites can use the same private address.
        boxes, seen = instance['boxes'], {}
        apps, inactive = instance.get('apps') or {}, instance.get('inactive-apps') or {}

        def unique(box, kind, value, path):
            key = kind + ':' + value
            if key in seen.setdefault(box, set()):
                self.add(path, 'binding.duplicate', 'binding duplicates another ' + kind + ' on the same box')
            seen[box].add(key)

        def reference(box, path):
            if box not in boxes:
                self.add(path, 'reference.box', 'registry setting references an unknown box')

        def address(value, path):
            parsed = ipv4(value)
            if parsed is None or not global_unicast(parsed):
                self.add(path, 'binding.ipv4', 'binding must use one unicast IPv4 address')

        def device(box, value, path):
            address(value.get('ipv4-address', ''), path + '.ipv4-address')
            unique(box, 'IPv4 address', value.get('ipv4-address', ''), path + '.ipv4-address')
            unique(box, 'hostname', value.get('hostname', ''), path + '.hostname')
            unique(box, 'MAC address', value.get('mac', '').lower(), path + '.mac')

        def vm(box, value, path):
            address(value.get('vm-ipv4-address', ''), path + '.vm-ipv4-address')
            unique(box, 'IPv4 address', value.get('vm-ipv4-address', ''), path + '.vm-ipv4-address')

        for box in sorted(boxes):
            substrate = boxes[box].get('substrate')
            if substrate is None:
                continue
            path, ports = INSTANCE_PATH + '$.boxes.' + box + '.substrate', {}
            bridges = substrate.get('bridge-ports') or {}
            for bridge in sorted(bridges):
                for port in bridges[bridge]:
                    if port in ports:
                        self.add(path + '.bridge-ports.' + bridge, 'bridge.port-duplicate',
                                 'physical interface is already assigned to ' + ports[port])
                    ports[port] = bridge
            for index, reservation in enumerate(substrate.get('dhcp-reservations') or []):
                device(box, reservation, path + '.dhcp-reservations[' + str(index) + ']')
        for app_id in sorted(apps):
            app, resources = apps[app_id], (catalog.get(app_id) or {}).get('resources', {})
            selected = set(placement_boxes(app['placement'])) if app.get('placement') is not None else set()
            for field, flag, kind, check in (('devices', 'managed_device', 'device', device),
                                             ('app-vms', 'app_vm', 'VM', vm)):
                bindings = app.get(field) or {}
                for resource in sorted(bindings):
                    path = INSTANCE_PATH + '$.apps.' + app_id + '.' + field + '.' + resource
                    if not resources.get(resource, {}).get(flag):
                        self.add(path, 'binding.resource',
                                 'device must reference a managed IoT device in the application manifest'
                                 if field == 'devices' else
                                 'VM binding must reference an application VM in the manifest')
                    for box in sorted(bindings[resource]):
                        reference(box, path + '.' + box)
                        if box not in selected:
                            self.add(path + '.' + box, 'binding.placement',
                                     kind + ' box is not selected by application placement')
                        check(box, bindings[resource][box], path + '.' + box)
        for app_id in sorted(inactive):
            app, path = inactive[app_id], INSTANCE_PATH + '$.inactive-apps.' + app_id
            if (apps.get(app_id) or {}).get('desired-state') == 'present':
                self.add(path, 'app.inactive-conflict', 'a present app cannot also have inactive configuration')
            placement, selected = app.get('placement'), []
            if placement is not None:
                primary, secondary = placement.get('primary', ''), placement.get('secondary', '')
                builder, listed = placement.get('builder', ''), placement.get('boxes') or []
                selected = listed + [box for box in (primary, secondary, builder) if box]
                modes = sum((bool(primary or secondary), bool(builder), bool(listed)))
                if modes > 1 or (secondary and not primary) or (primary and primary == secondary):
                    self.add(path + '.placement', 'placement.conflict',
                             'inactive placement must use distinct primary/secondary, builder, or multi-box targets')
                for box in selected:
                    reference(box, path + '.placement')
            for field, check in (('devices', device), ('app-vms', vm)):
                bindings = app.get(field) or {}
                for resource in sorted(bindings):
                    for box in sorted(bindings[resource]):
                        where = path + '.' + field + '.' + resource + '.' + box
                        reference(box, where)
                        if box not in selected:
                            self.add(where, 'binding.placement', 'binding box is not selected by inactive placement')
                        check(box, bindings[resource][box], where)
            # Saved inactive evidence is not permission for a future launch; past times stay unchanged.
            expires = (app.get('ephemeral') or {}).get('expires-at')
            if expires and utc_time(expires) is None:
                self.add(path + '.ephemeral.expires-at', 'ephemeral.time', 'saved expiry must be a valid UTC timestamp')


def _root(path):
    try:
        root = Path(path).absolute().resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise InstanceError('resolve instance path: ' + command_failure.detail(error)) from error
    if not root.is_dir():
        raise InstanceError('instance path is not a directory: ' + str(root))
    return root


def check(path):
    """Validate a standalone Instance repository offline; return the report."""
    root = _root(path)
    if shutil.which('git') is None:
        raise InstanceError('git is required: no git command in PATH')
    checker = _Checker(root)
    if not checker.repository():
        return checker.report()
    checker.tracked_files()
    instance = checker.instance()
    if instance is not None:
        known, faults = catalog(instance)
        for app_id, fault in faults.items():
            checker.add(INSTANCE_PATH + '$.apps.' + app_id + '.source', 'app.source', fault)
        if not faults:
            checker.semantics(instance, cloud_providers(), known)
            checker.registry_settings(instance, known)
    return checker.report()


def load(path):
    """Check, then read the checked Instance; return (snapshot or None, report)."""
    report = check(path)
    if not report['valid']:
        return None, report
    root = _root(path)
    try:
        content = _read_regular(root, INSTANCE_PATH)
        instance, repeated = decode_json(content)
    except (OSError, ValueError) as error:
        raise InstanceError('read checked authoritative input ' + INSTANCE_PATH + ': ' +
                            command_failure.detail(error)) from error
    if repeated:
        raise InstanceError('checked ' + INSTANCE_PATH + ' changed: it repeats the key ' + repeated)
    inputs = [{'path': INSTANCE_PATH, 'sha512': hashlib.sha512(content).hexdigest()}]
    return {'root': root, 'instance': instance, 'inputs': inputs}, report


# Projections

def repository_state(root):
    state = {'clean': False, 'reasons': []}
    branch = git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if branch.returncode == 0 and branch.stdout.strip():
        state['branch'] = os.fsdecode(branch.stdout.strip())
    head = git(root, 'rev-parse', '--verify', 'HEAD^{commit}')
    if head.returncode == 0:
        state['head_commit'] = os.fsdecode(head.stdout.strip())
    else:
        state['reasons'].append('repository.unborn')
    status = git(root, 'status', '--porcelain=v1', '--untracked-files=all')
    if status.returncode:
        raise InstanceError('inspect instance worktree ' + str(root) + ': ' + command_failure.detail(status))
    state['clean'] = not status.stdout
    if status.stdout:
        state['reasons'].append('repository.dirty')
    return state


def _empty_repository():
    return {'clean': False, 'reasons': None}


def access(capabilities):
    enabled = {legacy for legacy, name in CAPABILITIES.items() if name in capabilities}
    return {'declared_capabilities': sorted(capabilities), 'legacy_available_capabilities': sorted(enabled),
            'enabled_capabilities': sorted(enabled),
            'prohibited_capabilities': [name for name in LEGACY_CAPABILITIES if name not in enabled]}


def resolve_placement(placement):
    if placement is None:
        return {'mode': ''}
    mode, result = placement.get('mode', ''), {'mode': placement.get('mode', '')}
    if mode == 'single-box':
        fields = {'box_id': placement.get('box', ''), 'runtime_box': placement.get('box', '')}
    elif mode == 'active-passive':
        fields = {'active_box_id': placement.get('active', ''), 'active_runtime_box': placement.get('active', ''),
                  'passive_box_id': placement.get('passive', ''), 'passive_runtime_box': placement.get('passive', '')}
    elif mode == 'multi-box':
        boxes = sorted(placement.get('boxes') or [])
        fields = {'box_ids': boxes, 'runtime_boxes': list(boxes)}
    else:
        fields = {}
    result.update({key: value for key, value in fields.items() if value})
    return result


def bootstrap_dns(box):
    profile = box.get('routing-profile')
    return profile.get('bootstrap-dns') if isinstance(profile, dict) else None


def resolve(snapshot):
    """The deterministic Instance Specification v1 projection; plan and doctor use it."""
    instance = snapshot['instance']
    groups = {'family': [], 'operators': []}
    for login, member in instance['tailscale']['members'].items():
        for role in member.get('roles') or ():
            if role in ('operator', 'family'):
                groups['operators' if role == 'operator' else 'family'].append(login)
    boxes, sites = instance['boxes'], {}
    for box in boxes.values():
        site = {'id': box.get('site', ''), 'country': box.get('country', ''), 'timezone': 'Etc/UTC'}
        if box.get('description'):
            site['physical_location'] = box['description']
        sites[site['id']] = site
    projection = {
        'schema_version': 1, 'engine': ENGINE,
        'tailnet': {'magicdns_suffix': instance['tailscale'].get('tailnet-dns-name', ''),
                    'groups': [{'name': name, 'members': sorted(groups[name])} for name in ('family', 'operators')]},
        'sites': [sites[name] for name in sorted(sites)],
        'boxes': [{'id': box, 'hostname_prefix': box, 'site_id': boxes[box].get('site', ''),
                   'connectivity': sorted(boxes[box].get('connectivity') or []),
                   'runtime': {'dom0': box + '-dom0', 'router': box + '-router', 'ops': box + '-ops'},
                   'access': access(boxes[box].get('connectivity') or [])} for box in sorted(boxes)],
        # Instance alone selects controller authority; see doc/architecture.md#authority.
        'control_plane': {'controllers': [{'box_id': box, 'hostname': box + '-ops'}
                                          for box in sorted(instance.get('controllers') or [])],
                          'platform_owner': instance.get('platform-owner', ''),
                          'airunners': sorted(instance['airunners'])},
        'apps': []}
    for app_id, app in sorted((instance.get('apps') or {}).items()):
        data = app.get('data') or {}
        projection['apps'].append({
            'id': app_id, 'desired_state': app.get('desired-state', ''),
            'enabled': app.get('desired-state') == 'present', 'placement': resolve_placement(app.get('placement')),
            'features': [{'id': key, 'value': value} for key, value in sorted((app.get('features') or {}).items())],
            'data': [{'id': key, 'box_id': data[key].get('box', ''), 'runtime_box': data[key].get('box', ''),
                      'retention': data[key].get('retention', '')} for key in sorted(data)]})
    try:
        projection['registry'] = resolve_registry(snapshot)
    except Incomplete:
        pass
    return projection


def _rename(value, names):
    return {names.get(key, key): item for key, item in value.items()} if isinstance(value, dict) else {}


def _rename_list(value, names):
    return [_rename(item, names) for item in value] if isinstance(value, list) else []


def _rename_bindings(value, depth, names):
    if depth == 0:
        return _rename(value, names)
    return {key: _rename_bindings(item, depth - 1, names) for key, item in value.items()} \
        if isinstance(value, dict) else {}


def _legacy_placement(placement):
    mode = placement['mode']
    if mode == 'single-box':
        return {'active_master': placement.get('runtime_box', '')}
    if mode == 'active-passive':
        return {'active_master': placement.get('active_runtime_box', ''),
                'passive_backup': placement.get('passive_runtime_box', '')}
    if mode == 'multi-box':
        return {'boxes': placement.get('runtime_boxes')}
    return {}


INACTIVE_FIELDS = {
    'placement': ('placement', lambda v: _rename(v, {'primary': 'active_master', 'secondary': 'passive_backup',
                                                       'builder': 'builder_box'})),
    'runtime-state': ('runtime_state', None), 'ingress-mode': ('ingress_mode', None),
    'app-vms': ('app_vms', lambda v: _rename_bindings(v, 2, {'vm-ipv4-address': 'vm_ipv4_address'})),
    'devices': ('devices', lambda v: _rename_bindings(v, 2, {'ipv4-address': 'ipv4_address'})),
    'ephemeral': ('ephemeral', lambda v: _rename(v, {'privileged-approval': 'privileged_approval',
                                                     'cleanup-required': 'cleanup_required',
                                                     'expires-at': 'expires_at'})),
    'resources': ('resources', None), 'isolation': ('isolation', None)}


def resolve_registry(snapshot):
    """The resource registry of the checked Instance, with its SHA-512 and scopes.

    It reads the raw checked document: explicit empty strings, empty
    collections and false selections stay as they are. Only schema field
    names change; box and resource IDs are data.
    """
    instance, scopes = snapshot['instance'], []
    known, faults = catalog(instance)
    if faults:
        raise InstanceError('; '.join(faults[app_id] for app_id in sorted(faults)))
    boxes, apps = {}, {}
    for box_id, box in sorted(instance['boxes'].items()):
        capabilities = access(box.get('connectivity') or [])
        value = {'bootstrap_dns': bootstrap_dns(box), 'access': {
            'available_capabilities': capabilities['legacy_available_capabilities'],
            'enabled_capabilities': capabilities['enabled_capabilities'],
            'prohibited_capabilities': capabilities['prohibited_capabilities']}}
        if box.get('rg-lan') is not None:
            value['rg_lan'] = {'ipv4_cidr': box['rg-lan'].get('ipv4-cidr', '')}
        if box.get('routing-profile') is not None:
            profile = box['routing-profile']
            value['routing_profile'] = {key: profile.get(key) for key in ('domain-list-url', 'bootstrap-dns', 'vpn-dns')}
        substrate = box.get('substrate') or {}
        for field, legacy in (('bridge-ports', 'dom0_bridge_ports'), ('dhcp-reservations', 'dhcp_reservations')):
            scopes.append('boxes.' + box_id + '.' + legacy)
            if field in substrate:
                saved = substrate[field]
                if field == 'dhcp-reservations':
                    saved = _rename_list(saved, {'ipv4-address': 'ipv4_address'})
                value[legacy] = saved
        if box.get('vpn-egress') is not None:
            reference = box['vpn-egress'].get('subscription-ref')
            value['vpn_egress'] = {'subscription_ref': reference} if reference else {}
        boxes[box_id] = value
    for app_id, saved in sorted((instance.get('inactive-apps') or {}).items()):
        value = {'enabled': False}
        for key, item in saved.items():
            if key not in INACTIVE_FIELDS:
                raise Incomplete('registry renderer has no mapping for inactive field ' + key)
            legacy, convert = INACTIVE_FIELDS[key]
            value[legacy] = convert(item) if convert else item
        scopes.extend('apps.' + app_id + '.' + key for key in value)
        apps[app_id] = value
    for app_id, app in sorted((instance.get('apps') or {}).items()):
        if app.get('desired-state') == 'present':
            features = (known.get(app_id) or {}).get('features', {})
            resources = {}
            for feature, choice in sorted((app.get('features') or {}).items()):
                if feature in features and choice is not False:
                    key = 'true' if choice is True else choice if isinstance(choice, str) else None
                    resources.update((name, True) for name in features[feature]['resources'].get(key, ()))
            entry = {'enabled': True, 'placement': _legacy_placement(resolve_placement(app.get('placement'))),
                     'resources': resources}
            if 'source' in app:
                # The compiler reads the manifest of this commit from the controller copy.
                entry['source'] = app['source']
                scopes.append('apps.' + app_id + '.source')
            if 'app-vms' in app:
                entry['app_vms'] = _rename_bindings(app['app-vms'], 2, {'vm-ipv4-address': 'vm_ipv4_address'})
                scopes.append('apps.' + app_id + '.app-vms')
            if 'devices' in app:
                entry['devices'] = _rename_bindings(app['devices'], 2, {'ipv4-address': 'ipv4_address'})
                scopes.append('apps.' + app_id + '.devices')
            if 'source' in app and app.get('features'):
                # The values of the parameters of a connector reach its VMs (doc/connectors.md#parameters).
                entry['features'] = dict(app['features'])
                scopes.append('apps.' + app_id + '.features')
            if 'public-ingress' in (app.get('features') or {}):
                entry['ingress_mode'] = app['features']['public-ingress']
            apps[app_id] = entry
        elif app_id not in apps:
            apps[app_id] = {'enabled': False}
        scopes.extend('apps.' + app_id + '.data.' + data for data in sorted(app.get('data') or {}))
    registry = {'schema_version': 1, 'boxes': boxes, 'apps': apps,
                'airunners': sorted(instance['airunners'])}
    numbers = runner_numbers(instance)
    if numbers:
        registry['airunner_numbers'] = numbers
    return {'registry': registry, 'registry_sha512': digest(registry), 'scopes': sorted(scopes)}


def runner_numbers(instance):
    """The number of each additional runner; the runner of a box without a slug has none."""
    return {name: value['number'] for name, value in sorted(instance['airunners'].items()) if 'number' in value}


def resolve_inventory(snapshot):
    """The Ansible host graph before group policy; no host variables of the caller."""
    instance = snapshot['instance']
    boxes, runners = sorted(instance['boxes']), sorted(instance['airunners'])
    try:
        resolve_registry(snapshot)
    except Incomplete as error:
        raise Incomplete('inventory source requires complete registry inputs: ' + str(error)) from error
    children = {name: [] for name in INVENTORY_GROUPS}
    children['all'] = list(INVENTORY_GROUPS)
    children['control_vms'].append('ops')
    claimed = {'all', 'ungrouped', '_meta', *INVENTORY_GROUPS}
    hosts, hostvars = {}, {}
    suffix = instance['tailscale'].get('tailnet-dns-name', '')
    for box in boxes:
        declaration, prefix = instance['boxes'][box], box.replace('-', '_')
        for name in [prefix] + [prefix + '_' + group for group, _ in INVENTORY_ROLES]:
            if name in claimed:
                raise Incomplete('box identity collides with inventory group ' + name)
            claimed.add(name)
        # The existing non-secret MAC octet derivation, not a security hash.
        mac = hashlib.sha1(box.encode()).hexdigest()[:2]
        children['all'].append(prefix)
        children[prefix] = []
        air = vm_roles.runner_roles(runners, box)
        for group, role in [row for row in INVENTORY_ROLES if row[0] != 'air'] + [('air', role) for role in air]:
            if group == 'vpn_egress' and declaration.get('vpn-egress') is None:
                continue
            name, host = prefix + '_' + group, box + '-' + role
            for parent in ('all', prefix, group) + (('vm_dom0',) if group == 'dom0' else ()):
                if name not in children[parent]:
                    children[parent].append(name)
            hosts.setdefault(name, []).append(host)
            variables = {'node_name': box, 'platform_download_sources': {'country': declaration.get('country', '')},
                         'platform_bootstrap_dns': bootstrap_dns(declaration)}
            if group == 'bootstrap':
                variables.update({
                    'node_domain_role': 'dom0', 'node_hostname': box + '-dom0',
                    'ansible_host': '{{ bootstrap_tailscale_hostname }}.' + suffix,
                    'ansible_ssh_common_args': '-o StrictHostKeyChecking=accept-new '
                                               '-o UserKnownHostsFile={{ bootstrap_known_hosts_file }}',
                    'ansible_python_interpreter': '/usr/bin/python3', 'target_disk_device': '/dev/nvme0n1'})
            elif group == 'dom0':
                variables.update({'node_domain_role': 'dom0', 'node_xen_mac_octet': mac,
                                  'platform_air_declared': bool(air)})
                bridges = (declaration.get('substrate') or {}).get('bridge-ports')
                if bridges:
                    variables['dom0_bridge_physical_ports'] = bridges
            elif group == 'ops':
                variables.update({'ops_controller_nightly_time': instance.get('nightly-update-time') or '03:00'})
            hostvars[host] = variables
    inventory = {name: {'children': sorted(values)} for name, values in children.items()}
    inventory.update({name: {'hosts': values} for name, values in hosts.items()})
    inventory['all']['vars'] = {'platform_magicdns_suffix': suffix}
    inventory['_meta'] = {'hostvars': hostvars}
    return {'inventory': inventory, 'inventory_sha512': digest(inventory), 'boxes': boxes, 'airunners': runners,
            'scopes': sorted(['execution_inventory'] + ['deployment.control_plane.airunners.' + r for r in runners])}


def _reload(path, snapshot, what):
    """Check the Instance again: the rendered projection must come from unchanged inputs."""
    try:
        second, report = load(path)
    except InstanceError as error:
        raise InstanceError(what + ' inputs changed during rendering: ' + str(error)) from error
    if second is None or second['inputs'] != snapshot['inputs']:
        raise InstanceError(what + ' inputs changed during rendering')


def plan(path):
    result = {'schema_version': 1, 'valid': False, 'compatible': False, 'deployable': False,
              'authority_ready': False, 'engine': ENGINE, 'repository': _empty_repository(), 'inputs': None,
              'diagnostics': []}
    snapshot, report = load(path)
    if snapshot is None:
        result['diagnostics'] = report['diagnostics']
        return result
    projection = resolve(snapshot)
    try:
        projection['registry'] = resolve_registry(snapshot)
    except Incomplete as error:
        raise InstanceError(str(error)) from error
    repository = repository_state(snapshot['root'])
    _reload(path, snapshot, 'instance')
    result.update({'valid': True, 'compatible': True, 'deployable': True, 'repository': repository,
                   'inputs': snapshot['inputs'], 'projection': projection, 'projection_sha512': digest(projection)})
    return result


def _rendered(path, kind, render):
    """Render one projection from an Instance and a repository that do not change meanwhile."""
    result = {'schema_version': 1, 'kind': 'klokast.' + kind + '.v1', 'valid': False, 'engine': ENGINE,
              'repository': _empty_repository(), 'inputs': [], 'diagnostics': []}
    snapshot, report = load(path)
    if snapshot is None:
        result['diagnostics'] = report['diagnostics']
        return result
    try:
        projection = render(snapshot)
    except Incomplete as error:
        result['diagnostics'] = [diagnostic(INSTANCE_PATH, kind + '.incomplete', str(error))]
        return result
    repository = repository_state(snapshot['root'])
    _reload(path, snapshot, kind)
    if repository_state(snapshot['root']) != repository:
        raise InstanceError(kind + ' repository changed during rendering')
    result.update({'valid': True, 'repository': repository, 'inputs': snapshot['inputs'], 'projection': projection})
    return result


def registry(path):
    return _rendered(path, 'registry', resolve_registry)


def inventory(path):
    return _rendered(path, 'inventory', resolve_inventory)


# Doctor

OBSERVATION_FIELDS = {'schema_version': int, 'observed_at': str, 'source_controller': str,
                      'source_map_sha512': str, 'tailnet_machines': list, 'boxes': list, 'generation_sha512': str}
MACHINE_FIELDS = {'hostname': str, 'online': bool, 'tags': list}
BOX_FIELDS = {'hostname_prefix': str, 'dom0_reachable': bool, 'xen_available': bool, 'running_guests': list,
              'configured_guests': list, 'autostart_guests': list}
ZERO = {int: 0, str: '', bool: False, list: None}


def _closed(value, fields):
    """A closed object: a missing or null field has its zero value."""
    if not isinstance(value, dict) or set(value) - set(fields):
        raise ValueError('not a closed object')
    result = {}
    for name, kind in fields.items():
        item = value.get(name)
        if item is None:
            result[name] = ZERO[kind]
        elif type(item) is not kind:
            raise ValueError(name + ' has the wrong type')
        else:
            result[name] = item
    return result


def _observation_document(content):
    value, repeated = decode_json(content)
    if repeated:
        raise ValueError('repeated key ' + repeated)
    observation = _closed(value, OBSERVATION_FIELDS)
    for field, entry_fields, lists in (('tailnet_machines', MACHINE_FIELDS, ('tags',)),
                                       ('boxes', BOX_FIELDS, ('running_guests', 'configured_guests',
                                                              'autostart_guests'))):
        if observation[field] is not None:
            observation[field] = [_closed(entry, entry_fields) for entry in observation[field]]
            for entry in observation[field]:
                if any(not isinstance(item, str) for name in lists for item in entry[name] or ()):
                    raise ValueError(field + ' has a value that is not a string')
    return value, observation


def _sorted_names(values, path, pattern):
    if values is None:
        return diagnostic('observation.' + path, 'schema.required', 'collection must be present')
    if any(not pattern.fullmatch(value) or (index and value <= values[index - 1]) for index, value in enumerate(values)):
        return diagnostic('observation.' + path, 'identity.duplicate', 'identities must be valid, unique, and sorted')
    return None


def _collections(observation):
    for field in ('tailnet_machines', 'boxes'):
        if observation[field] is None:
            return diagnostic('observation.' + field, 'schema.required', 'collection must be present')
    last = ''
    for index, machine in enumerate(observation['tailnet_machines']):
        path = 'tailnet_machines[' + str(index) + ']'
        if not IDENTIFIER.fullmatch(machine['hostname']):
            return diagnostic('observation.' + path + '.hostname', 'identity.hostname',
                              'Tailnet hostname is not one normalized DNS label')
        if machine['hostname'] <= last:
            return diagnostic('observation.tailnet_machines', 'identity.duplicate',
                              'Tailnet machine identities must be unique and sorted')
        last = machine['hostname']
        found = _sorted_names(machine['tags'], path + '.tags', TAG)
        if found:
            return found
    last = ''
    for index, box in enumerate(observation['boxes']):
        if not IDENTIFIER.fullmatch(box['hostname_prefix']) or box['hostname_prefix'] <= last:
            return diagnostic('observation.boxes', 'identity.duplicate', 'box prefixes must be valid, unique, and sorted')
        last = box['hostname_prefix']
        for name in ('running_guests', 'configured_guests', 'autostart_guests'):
            found = _sorted_names(box[name], 'boxes[' + str(index) + '].' + name, IDENTIFIER)
            if found:
                return found
    return None


def load_observation(path, now):
    """Return (observation, []) or (None, [diagnostic]); an unreadable file raises InstanceError."""
    def refuse(code, message):
        return None, [diagnostic('observation', code, message)]

    if not path:
        return refuse('path.required', 'observation file path is required')
    path = Path(path).absolute()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return refuse('path.missing', 'observation file does not exist')
    except OSError as error:
        raise InstanceError('inspect observation file: ' + command_failure.detail(error)) from error
    if stat.S_ISLNK(info.st_mode):
        return refuse('path.symlink', 'observation must not be a symbolic link')
    if not stat.S_ISREG(info.st_mode):
        return refuse('path.type', 'observation must be a regular file')
    if not 0 < info.st_size <= MAX_FILE:
        return refuse('path.size', 'observation must be non-empty and no larger than one MiB')
    try:
        content = path.read_bytes()
    except OSError as error:
        raise InstanceError('read observation file: ' + command_failure.detail(error)) from error
    try:
        value, observation = _observation_document(content)
    except ValueError:
        return refuse('json.invalid', 'observation is not a strict Observation v2 document')
    if observation['schema_version'] != 2:
        return refuse('schema.version', 'observation schema_version must be 2')
    if not DIGEST.fullmatch(observation['source_map_sha512']) or not DIGEST.fullmatch(observation['generation_sha512']):
        return refuse('hash.format', 'observation hashes must be lowercase SHA-512 values')
    # The canonical form of ansible/bin/platform-map, which writes the observation.
    payload = {key: item for key, item in value.items() if key != 'generation_sha512'}
    actual = hashlib.sha512(json.dumps(payload, sort_keys=True, separators=(',', ':'),
                                       ensure_ascii=True).encode('ascii')).hexdigest()
    if actual != observation['generation_sha512']:
        return refuse('hash.mismatch', 'observation generation hash does not match its content')
    observed = utc_time(observation['observed_at'])
    if observed is None:
        return refuse('time.utc', 'observed_at must be a whole-second UTC timestamp')
    if observed + MAX_OBSERVATION_AGE <= now:
        return refuse('time.stale', 'observation is at least one hour old')
    if observed > now + MAX_CLOCK_SKEW:
        return refuse('time.future', 'observation is more than five minutes in the future')
    if not IDENTIFIER.fullmatch(observation['source_controller']):
        return refuse('identity.controller', 'source_controller is not a normalized hostname')
    found = _collections(observation)
    return (None, [found]) if found else (observation, [])


def _findings(projection, observation):
    machines = {machine['hostname']: machine for machine in observation['tailnet_machines']}
    boxes = {box['hostname_prefix']: box for box in observation['boxes']}
    findings, checks = [], 0

    def expect(ok, path, code, message):
        nonlocal checks
        checks += 1
        if not ok:
            findings.append({'path': path, 'code': code, 'message': message})

    def identity(hostname, tag):
        machine = machines.get(hostname)
        expect(machine is not None, 'tailnet.' + hostname, 'tailnet.missing', 'required Tailnet identity is absent')
        if machine is not None:
            expect(tag in machine['tags'], 'tailnet.' + hostname, 'tailnet.tag',
                   'required Tailnet identity does not have its role tag')
        return machine

    def online(hostname, tag):
        machine = identity(hostname, tag)
        if machine is not None:
            expect(machine['online'], 'tailnet.' + hostname, 'tailnet.offline', 'required Tailnet identity is offline')

    def configured(prefix, guest):
        if prefix in boxes:
            expect(guest in boxes[prefix]['configured_guests'], 'boxes.' + prefix + '.guests.' + guest,
                   'xen.not-configured', 'required Xen guest configuration is absent')

    def running(prefix, guest):
        configured(prefix, guest)
        if prefix in boxes:
            path = 'boxes.' + prefix + '.guests.' + guest
            expect(guest in boxes[prefix]['running_guests'], path, 'xen.not-running', 'required Xen guest is not running')
            expect(guest in boxes[prefix]['autostart_guests'], path, 'xen.no-autostart',
                   'required Xen guest has no autostart entry')

    controllers = projection['control_plane']['controllers']
    expect(observation['source_controller'] in [c['hostname'] for c in controllers], 'source_controller',
           'controller.undeclared', 'observation did not come from a declared controller')
    for box in projection['boxes']:
        prefix, runtime = box['hostname_prefix'], box['runtime']
        expect(prefix in boxes, 'boxes.' + prefix, 'box.missing', 'Instance Specification box is absent from the observation')
        online(runtime['dom0'], 'tag:dom0')
        online(runtime['router'], 'tag:vm')
        running(prefix, 'router')
        if prefix in boxes:
            expect(boxes[prefix]['dom0_reachable'], 'boxes.' + prefix + '.dom0', 'dom0.unreachable',
                   'dom0 was not reachable during observation')
            expect(boxes[prefix]['xen_available'], 'boxes.' + prefix + '.xen', 'xen.unavailable',
                   'Xen facts were not available during observation')
    prefixes = {box['id']: box['hostname_prefix'] for box in projection['boxes']}
    for controller in controllers:
        online(controller['hostname'], 'tag:ops')
        running(prefixes.get(controller['box_id'], ''), 'ops')
    for runner in projection['control_plane']['airunners']:
        online(runner, 'tag:airunner')
        running(*vm_roles.runner(runner))
    findings.sort(key=lambda finding: (finding['path'], finding['code']))
    return findings, checks


def doctor(instance_path, observation_path, now=None):
    """Compare the Instance projection with one redacted, recent observation; discover nothing."""
    result = {'schema_version': 1, 'valid': False, 'healthy': False, 'health_scope': 'standard_substrate_v1',
              'engine': ENGINE, 'inputs': [], 'summary': {'checks': 0, 'passed': 0, 'drift': 0},
              'findings': [], 'diagnostics': []}
    snapshot, report = load(instance_path)
    if snapshot is None:
        result['diagnostics'] = report['diagnostics']
        return result
    projection = resolve(snapshot)
    result.update({'inputs': snapshot['inputs'], 'projection_sha512': digest(projection)})
    observation, diagnostics = load_observation(observation_path, now or datetime.now(timezone.utc))
    if diagnostics:
        result['diagnostics'] = diagnostics
        return result
    findings, checks = _findings(projection, observation)
    result.update({'valid': True, 'healthy': not findings, 'findings': findings,
                   'observation_source': observation['source_controller'],
                   'observed_at': observation['observed_at'],
                   'observation_generation_sha512': observation['generation_sha512'],
                   'summary': {'checks': checks, 'passed': checks - len(findings), 'drift': len(findings)}})
    return result


# Init

def _refuse(path, code, message):
    return InitRefused([diagnostic(path, code, message)])


def _destination(path):
    if not path:
        raise _refuse('instance', 'path.required', 'instance path is required')
    absolute = Path(os.path.abspath(path))
    if absolute.name in ('', '.', '..'):
        raise _refuse('instance', 'path.unsafe', 'instance path must name a new directory')
    try:
        parent = absolute.parent.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise InstanceError('resolve instance parent: ' + command_failure.detail(error)) from error
    if not parent.is_dir():
        raise _refuse('instance', 'path.parent', 'instance parent must be an existing directory')
    destination = parent / absolute.name
    if os.path.lexists(destination):
        raise _refuse('instance', 'path.exists', 'instance destination already exists')
    return destination


def _values(path):
    if not path:
        raise _refuse('values', 'path.required', 'values path is required')
    path = Path(os.path.abspath(path))
    try:
        info = path.lstat()
    except OSError as error:
        raise InstanceError('inspect values file: ' + command_failure.detail(error)) from error
    if stat.S_ISLNK(info.st_mode):
        raise _refuse('values', 'path.symlink', 'values file must not be a symbolic link')
    if not stat.S_ISREG(info.st_mode):
        raise _refuse('values', 'path.type', 'values file must be a regular file')
    if not 0 < info.st_size <= MAX_VALUES:
        raise _refuse('values', 'file.size', 'values file must be non-empty and no larger than 64 KiB')
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            content = stream.read(MAX_VALUES + 1)
    except OSError as error:
        raise InstanceError('read values file: ' + command_failure.detail(error)) from error
    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino) or not stat.S_ISREG(opened.st_mode):
        raise _refuse('values', 'path.changed', 'values file changed during inspection')
    if len(content) > MAX_VALUES:
        raise _refuse('values', 'file.size', 'values file exceeds the 64-KiB limit')
    lines = secret_lines(content)
    if lines:
        raise _refuse('values:' + str(lines[0]), 'secret.raw', 'possible raw secret value is present')
    try:
        value, repeated = decode_json(content)
    except ValueError:
        raise _refuse('values', 'json.syntax', 'values file is not one valid JSON document') from None
    if repeated:
        raise _refuse('values' + repeated, 'json.duplicate', 'duplicate JSON object key is forbidden')
    return value


def _outside_worktree(parent):
    for current in (parent, *parent.parents):
        try:
            (current / '.git').lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise InstanceError('inspect ancestor Git marker: ' + command_failure.detail(error)) from error
        raise _refuse('instance', 'git.nested', 'instance destination must not be inside an existing Git worktree')
    inside = git(parent, 'rev-parse', '--is-inside-work-tree')
    if inside.returncode == 0 and inside.stdout.strip() == b'true':
        raise _refuse('instance', 'git.nested', 'instance destination must not be inside an existing Git worktree')
    if inside.returncode not in (0, 128):
        raise InstanceError('inspect instance parent Git state: ' + command_failure.detail(inside))


def _copy_template(destination):
    template = REPO / 'templates/instance'
    for source in sorted(template.rglob('*')):
        target = destination / source.relative_to(template)
        if source.is_symlink():
            raise InstanceError('instance template contains a symbolic link: ' + str(source))
        if source.is_dir():
            target.mkdir(mode=0o750)
        elif source.is_file():
            target.write_bytes(source.read_bytes())
            target.chmod(0o640)
        else:
            raise InstanceError('instance template contains a non-regular file: ' + str(source))


def init(instance_path, values_path):
    """Create and stage a new standalone Instance repository from one complete values file.

    It creates no commit and no remote. A failed init removes the directory it created.
    """
    if shutil.which('git') is None:
        raise InstanceError('git is required: no git command in PATH')
    destination = _destination(instance_path)
    values = _values(values_path)
    _outside_worktree(destination.parent)
    try:
        destination.mkdir(mode=0o700)
    except FileExistsError:
        raise _refuse('instance', 'path.exists', 'instance destination already exists') from None
    except OSError as error:
        raise InstanceError('create instance directory: ' + command_failure.detail(error)) from error
    try:
        destination.chmod(0o700)
        _copy_template(destination)
        target = destination / INSTANCE_PATH
        target.write_text(json.dumps(values, indent=2, sort_keys=True, ensure_ascii=False) + '\n', encoding='utf-8')
        target.chmod(0o640)
        for arguments, step in ((('init', '-q', '--initial-branch=main'), 'initialize instance Git repository'),
                                (('add', '-A'), 'stage authoritative instance inputs')):
            result = git(destination, *arguments)
            if result.returncode:
                raise InstanceError(step + ': ' + command_failure.detail(result))
        report = check(destination)
        if not report['valid']:
            raise InitRefused(report['diagnostics'])
    except BaseException as failure:
        try:
            shutil.rmtree(destination)
        except OSError as error:
            raise InstanceError(str(failure) + '; the failed instance directory remains at ' + str(destination) +
                                ': ' + command_failure.detail(error)) from failure
        if isinstance(failure, OSError):
            raise InstanceError('write instance ' + str(destination) + ': ' + command_failure.detail(failure)) \
                from failure
        raise
    return {'created': True, 'instance_path': str(destination), 'engine': ENGINE}
