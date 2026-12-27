"""The klokast command: Instance check, projections, doctor, init and command line."""
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
from unittest.mock import patch
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
try:
    import jsonschema  # noqa: F401
except ImportError:
    jsonschema = None
if jsonschema is not None:
    import klokast_instance as instance

SINGLE = REPO / 'tests/fixtures/contract/init-single.json'
TWO = REPO / 'tests/fixtures/contract/valid-two/klokast-instance.json'
NOW = datetime(2026, 8, 10, 12, 10, tzinfo=timezone.utc)
GIT_ENVIRONMENT = {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')},
                   'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'}


APPLICATIONS = (
    {'app': 'music', 'placement_mode': 'multi_box', 'datasets': [{'id': 'library'}],
     'resources': {'compute': [{'id': 'local-audio-endpoint', 'type': 'managed_iot_device'}]}},
    {'app': 'nextcloud-v2',
     'features': [{'id': 'public-ingress', 'type': 'enum', 'values': ['cloudflare-tunnel'],
                   'resource_bindings': {'cloudflare-tunnel': ['cloudflare-tunnel-egress']}}],
     'resources': {'network': [{'id': 'cloudflare-tunnel-egress', 'type': 'wan_egress', 'required': False,
                                'requires_capability': 'edge-ingress'}]}})


def git(root, *arguments):
    subprocess.run(['git', '-C', str(root), *arguments], env=GIT_ENVIRONMENT, check=True, capture_output=True)


def nested(value, *keys):
    for key in keys:
        value = value[key]
    return value


def codes(report):
    return {entry['code'] for entry in report['diagnostics']}


@unittest.skipIf(jsonschema is None, 'py3-jsonschema is not installed on this host')
class Case(unittest.TestCase):
    def setUp(self):
        # The applications without a source; apps/ of the checkout has only a manifest of the Platform.
        found = {value['app']: instance._summary(value) for value in APPLICATIONS}
        self.enterContext(patch.object(instance, 'manifests', return_value=found))

    def directory(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name)

    def prepare(self, fixture='single', change=None, files=None, text=None):
        """A staged Instance repository; change edits the JSON value, text edits its bytes."""
        root = self.directory()
        for name in ('README.md', 'AGENTS.md', '.gitignore'):
            (root / name).write_bytes((REPO / 'templates/instance' / name).read_bytes())
        value = json.loads((SINGLE if fixture == 'single' else TWO).read_text())
        if change:
            change(value)
        content = json.dumps(value, indent=2) + '\n' if change else \
            (SINGLE if fixture == 'single' else TWO).read_text()
        if text:
            old, new = text
            self.assertEqual(content.count(old), 1, old)
            content = content.replace(old, new)
        (root / instance.INSTANCE_PATH).write_text(content)
        for name, data in (files or {}).items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(data if isinstance(data, bytes) else data.encode())
        git(root, 'init', '-q')
        git(root, 'add', '-A')
        return root

    def require(self, root, code):
        report = instance.check(root)
        self.assertIn(code, codes(report), report['diagnostics'])
        return report

    def valid(self, root):
        report = instance.check(root)
        self.assertEqual(report, {'valid': True, 'diagnostics': []})


class CheckTests(Case):
    def test_fixtures_and_a_dirty_worktree_are_valid(self):
        for fixture in ('single', 'two'):
            self.valid(self.prepare(fixture))
        root = self.prepare()
        (root / 'README.md').write_text('dirty but permitted\n')
        self.valid(root)

    def test_kk_command_names_are_valid_application_names(self):
        value = json.loads(SINGLE.read_text())
        for name in ('platform', 'doctor', 'air', 'update', 'promote', 'status', 'setup', 'app'):
            value['inactive-apps'] = {name: {}}
            self.assertEqual(instance.schema_errors(value), [], name)

    def test_strict_json_and_authoritative_tracking(self):
        self.require(self.prepare(text=('"schema-version": 1', '"schema-version": 1, "schema-version": 1')),
                     'json.duplicate')
        report = self.require(self.prepare(text=('"apps": {}', '"apps": {"a": {}, "a": {}}')), 'json.duplicate')
        self.assertIn('klokast-instance.json$.apps.a', [d['path'] for d in report['diagnostics']])
        self.require(self.prepare(text=('"apps": {}', '"apps": {}, "datasets": {}')), 'schema.invalid')
        self.require(self.prepare(change=lambda v: v.update(instance={'id': 'redundant'})), 'schema.invalid')
        self.require(self.prepare(change=lambda v: v.update(tailnet=v.pop('tailscale'))), 'schema.invalid')

        def old_connectivity(value):
            box = value['boxes']['boxa']
            box['connectivity-profiles'] = box.pop('connectivity')
        self.require(self.prepare(change=old_connectivity), 'schema.invalid')
        self.require(self.prepare(text=('"apps": {}', '"apps": NaN')), 'json.syntax')
        root = self.prepare()
        git(root, 'rm', '-q', '--cached', instance.INSTANCE_PATH)
        self.require(root, 'git.untracked')
        self.require(self.prepare(files={'klokast.yml': 'contract: 1\n'}), 'tracked.obsolete')

    def test_schema_patterns_end_at_the_end_of_the_text(self):
        def patterns(node):
            if isinstance(node, dict):
                yield from ([node['pattern']] if isinstance(node.get('pattern'), str) else [])
                for item in node.values():
                    yield from patterns(item)
            elif isinstance(node, list):
                for item in node:
                    yield from patterns(item)
        found = list(patterns(json.loads((REPO / instance.SCHEMA).read_text())))
        self.assertTrue(found)
        for pattern in found:
            self.assertEqual(pattern.count('$'), 1 if pattern.endswith('$') else 0, pattern)
        for value, valid in (('00:00', True), ('23:59', True), ('24:00', False), ('3:00', False),
                             ('03:00\n', False), (None, False), (3, False)):
            report = instance.check(self.prepare(change=lambda v: v.update({'nightly-update-time': value})))
            self.assertEqual(report['valid'], valid, (value, report))

    def test_identity_references_and_airunners(self):
        self.require(self.prepare('two', text=('"boxa",\n    "boxb"\n  ]', '"boxa",\n    "missing"\n  ]')),
                     'reference.box')
        self.require(self.prepare('two', text=('"boxa",\n    "boxb"\n  ]', '"boxa",\n    "boxa"\n  ]')),
                     'schema.invalid')
        self.require(self.prepare(change=lambda v: v.update(sites={'site-b': {'country': 'XB'}})), 'schema.invalid')
        self.require(self.prepare(change=lambda v: v['boxes']['boxa'].pop('country')), 'schema.invalid')
        self.require(self.prepare('two', text=('"site": "site-b"', '"site": "site-a"')), 'site.inconsistent')

        def box(value, name):
            value['boxes'][name] = {'site': 'site-b', 'country': 'XB', 'description': '',
                                    'connectivity': ['overlay'],
                                    'routing-profile': value['boxes']['boxa']['routing-profile']}
        cases = (
            ({'preferred': 'boxa-air'}, None, 'schema.invalid'),
            ([], None, 'schema.invalid'),
            (['digitalocean-ops'], None, 'reference.cloud-provider'),
            (['unknown-air'], None, 'reference.box'),
            (['boxa-air', 'boxa-air'], None, 'schema.invalid'),
            (['vultr-runner'], None, 'identity.airunner'),
            (['boxa-airunner'], None, 'identity.airunner'),
            (['boxa-ops-airunner'], None, 'identity.airunner'),
            (['vultr-ops'], 'vultr', 'identity.cloud-collision'))
        for runners, extra, code in cases:
            with self.subTest(runners=runners):
                def change(value):
                    if extra:
                        box(value, extra)
                    value['airunners'] = runners
                self.require(self.prepare('two', change), code)

    def test_the_runner_map(self):
        claude = {'harness': 'claude', 'privilege': 'klokast'}
        users = {'claude': 'claude', 'codex': 'codex'}
        def prepare(runners, **fields):
            return self.prepare('two', lambda v: (v.pop('airunner-llms', None), v.update(
                {'airunners': runners, 'airunner-git-users': users}, **fields)))
        self.valid(prepare({'boxa-air': claude, 'boxa-air-codex': {'harness': 'codex', 'privilege': 'klokast', 'number': 2},
                            'boxb-air-x': dict(claude, number=2)}))
        for runners, code in (
                ({}, 'schema.invalid'),
                ({'boxa-air': {'harness': 'claude'}}, 'schema.invalid'),
                ({'boxa-air': dict(claude, harness='vibe')}, 'schema.invalid'),
                ({'boxa-air': dict(claude, privilege='project')}, 'schema.invalid'),
                ({'boxa-air-x': dict(claude, number=10)}, 'schema.invalid'),
                ({'vultr-ops': claude}, 'identity.airunner'),
                ({'boxa-air-dom0': dict(claude, number=2)}, 'identity.airunner'),
                ({'boxa-air-thirteenchars': dict(claude, number=2)}, 'identity.airunner'),
                ({'missing-air': claude}, 'reference.box'),
                ({'boxa-air': dict(claude, number=2)}, 'airunner.number'),
                ({'boxa-air-x': claude}, 'airunner.number'),
                ({'boxa-air-x': dict(claude, number=2), 'boxa-air-y': dict(claude, number=2)}, 'airunner.number')):
            with self.subTest(runners=runners):
                self.require(prepare(runners), code)
        self.require(prepare({'boxa-air': claude}, **{'airunner-llms': ['claude']}), 'airunner.obsolete')
        self.require(prepare({'boxa-air': claude}, **{'airunner-git-users': {'codex': 'codex'}}), 'airunner.git-user')
        self.require(prepare({'boxa-air': claude}, **{'airunner-git-users': {'claude': 'x', 'codex': 'x'}}), 'airunner.git-user')

    def test_the_schema_names_each_harness_of_the_catalog(self):
        import harness_catalog
        schema = json.loads((REPO / 'schemas/klokast-instance-v1.schema.json').read_text())
        self.assertEqual(sorted(schema['$defs']['harness']['enum']), sorted(harness_catalog.NAMES))

    def test_platform_owner_and_runner_clients(self):
        self.valid(self.prepare('two', lambda v: v.update({'platform-owner': 'boxb', 'airunner-llms': ['claude', 'codex']})))
        for change, code in ((lambda v: v.update({'controllers': ['boxa'], 'platform-owner': 'boxb'}), 'reference.controller'),
                             (lambda v: v.update({'platform-owner': 'Box-A'}), 'schema.invalid'),
                             (lambda v: v.pop('platform-owner'), 'schema.invalid'),
                             (lambda v: v.update({'airunner-llms': ['gemini']}), 'schema.invalid'),
                             (lambda v: v.update({'airunner-llms': ['codex', 'codex']}), 'schema.invalid'),
                             (lambda v: v.update({'airunner-llms': []}), 'schema.invalid')):
            self.require(self.prepare('two', change), code)

    def test_cloud_provider_catalog(self):
        providers = instance.cloud_providers()
        self.assertEqual({name: entry['domain'] for name, entry in providers.items()},
                         {'hetzner': 'hetzner.com', 'vultr': 'vultr.com'})
        for content in ('{"schema-version":1}', '{"Hetzner":{"name":"Hetzner","domain":"hetzner.com","comment":""}}',
                        '{"hetzner":{"name":"other","domain":"hetzner.com","comment":""}}',
                        '{"hetzner":{"name":"hetzner","domain":"Hetzner.com","comment":""}}',
                        '{"hetzner":{"name":"hetzner","domain":"hetzner.com","comment":"","region":"hel1"}}',
                        '{"a":{"name":"a","domain":"a.com","comment":""},"a":{}}'):
            with self.assertRaises(instance.InstanceError, msg=content):
                instance.validate_cloud_providers(content.encode())

    def test_connectivity_capabilities(self):
        self.valid(self.prepare('two', lambda v: v['boxes']['boxa'].update(connectivity=[
            'overlay', 'local-ap-uplink', 'direct-wan-egress', 'edge-tunnel-ingress', 'direct-wan-ingress'])))
        self.require(self.prepare('two', lambda v: v['boxes']['boxa'].update(
            connectivity=['local-ap-uplink', 'direct-wan-egress'])), 'connectivity.overlay')
        self.require(self.prepare(change=lambda v: v['boxes']['boxa'].update(connectivity=['tailscale'])),
                     'schema.invalid')

    def test_application_lifecycle_data_and_features(self):
        self.require(self.prepare('two', lambda v: v['apps']['music'].pop('data')), 'schema.invalid')
        self.require(self.prepare('two', text=('"library": {', '"unknown": {')), 'data.unknown')
        self.require(self.prepare('two', text=('"box": "boxb",', '"box": "missing",')), 'reference.box')

        def nextcloud(value, provider='cloudflare-tunnel', capability=True):
            value['apps']['nextcloud-v2'] = {'desired-state': 'present',
                                          'placement': {'mode': 'active-passive', 'active': 'boxa', 'passive': 'boxb'},
                                          'features': {'public-ingress': provider}}
            for box in value['boxes'].values():
                if capability:
                    box['connectivity'].append('edge-tunnel-ingress')
        self.valid(self.prepare('two', nextcloud))
        self.require(self.prepare('two', lambda v: nextcloud(v, capability=False)), 'resource.capability')
        self.require(self.prepare('two', lambda v: nextcloud(v, 'unknown')), 'feature.value')

    def test_secrets_and_generated_state_are_reported_without_values(self):
        secret = 'super-secret-token-value'
        root = self.prepare(files={'notes.json': '{"token":"' + secret + '"}\n'})
        (root / '.klokast').mkdir()
        (root / '.klokast/plan.json').write_text('{}\n')
        git(root, 'add', '-f', '.klokast/plan.json')
        report = instance.check(root)
        self.assertTrue({'secret.raw', 'tracked.forbidden'} <= codes(report))
        self.assertIn('notes.json:1', [d['path'] for d in report['diagnostics']])
        self.assertNotIn(secret, json.dumps(report))
        self.require(self.prepare(files={'binary.dat': b'a\0b'}), 'tracked.binary')
        self.require(self.prepare(files={'large.txt': 'a' * (instance.MAX_FILE + 1)}), 'tracked.size')

    def test_safe_paths_and_standalone_repository(self):
        root = self.prepare()
        outside = self.directory() / 'instance.json'
        outside.write_text('{}\n')
        (root / instance.INSTANCE_PATH).unlink()
        (root / instance.INSTANCE_PATH).symlink_to(outside)
        git(root, 'add', instance.INSTANCE_PATH)
        self.require(root, 'path.symlink')
        outer = self.directory()
        git(outer, 'init', '-q')
        (outer / 'instance').mkdir()
        self.require(outer / 'instance', 'git.repository')
        with self.assertRaisesRegex(instance.InstanceError, 'resolve instance path: .*No such file'):
            instance.check(self.directory() / 'missing')

    def test_vpn_egress_declaration_and_subscription_reference(self):
        def gateway(settings, capability=True):
            def change(value):
                box = value['boxes']['boxa']
                box['vpn-egress'] = settings
                if capability:
                    box['connectivity'].append('vpn-wan-egress')
            return change
        self.valid(self.prepare(change=gateway({})))
        self.require(self.prepare(change=gateway({'clients': ['boxa-ops']})), 'schema.invalid')
        self.require(self.prepare(change=gateway({}, capability=False)), 'vpn.configuration')
        for reference in ('family-vpn', '../private', 'https://provider/token'):
            report = instance.check(self.prepare(change=gateway({'subscription-ref': reference})))
            self.assertEqual(report['valid'], reference == 'family-vpn', report)

    def test_retired_vm_update_policy_is_rejected(self):
        self.require(self.prepare('two', lambda v: v.update({'vm-updates': {'enabled': True}})), 'schema.invalid')

    def test_routing_profile_addresses(self):
        for address in ('223.5.5.5', '119.29.29.29', '1.1.1.1', '8.8.8.8'):
            self.assertTrue(instance.public_ipv4(address), address)
        for address in ('100.64.0.1', '127.0.0.1', '192.168.1.1', '192.0.2.1', '::1', 'invalid', '999.1.1.1',
                        '01.1.1.1'):
            self.assertFalse(instance.public_ipv4(address), address)
        for url in ('https://1.1.1.1/dns-query', 'https://dns.example.org/custom-path',
                    'https://raw.githubusercontent.com/owner/repo/main/list.yaml', 'https://example.org:443/x'):
            self.assertTrue(instance.public_https(url), url)
        for url in ('http://8.8.8.8/dns-query', 'https://127.0.0.1/dns-query', 'https://user:password@example.org/list',
                    'https://example.org/list#DIRECT', 'https://box.ts.net/list', 'https://999.1.1.1/list',
                    'https://example.org:7890/list', 'https://example.org:0443/list', 'https://[::1]/list',
                    'https://1.2.3/list', 'https://-a.example.org/list'):
            self.assertFalse(instance.public_https(url), url)

    def test_rg_lan_requires_a_canonical_private_subnet_and_its_capability(self):
        for subnet, capability, code in (('192.168.1.0/24', True, None), ('192.168.1.0/24', False, 'rg-lan.configuration'),
                                         ('8.8.8.0/24', True, 'rg-lan.subnet'), ('192.168.1.1/24', True, 'rg-lan.subnet'),
                                         ('10.0.0.0/8', True, 'rg-lan.subnet')):
            def change(value):
                value['boxes']['boxa']['rg-lan'] = {'ipv4-cidr': subnet}
                if capability:
                    value['boxes']['boxa']['connectivity'] = ['overlay', 'rg-lan']
            root = self.prepare('two', change)
            self.valid(root) if code is None else self.require(root, code)


def saved_configuration(value):
    value['boxes']['boxa']['substrate'] = {
        'bridge-ports': {'lan': ['eth1'], 'iot': ['eth2', 'eth3']},
        'dhcp-reservations': [{'hostname': 'sensor', 'ipv4-address': '192.0.2.20', 'mac': '02:00:00:00:00:20'}]}
    value['inactive-apps'] = {
        'music': {'placement': {'boxes': ['boxa']}, 'resources': {}, 'runtime-state': 'stopped',
                  'devices': {'local-audio-endpoint': {'boxa': {'hostname': 'streamer', 'ipv4-address': '192.0.2.21',
                                                                'mac': '02:00:00:00:00:AB'}}}},
        'retired-example': {'placement': {'primary': 'boxa', 'secondary': 'boxb'},
                            'resources': {'private-ingress': False}, 'ingress-mode': 'overlay',
                            'isolation': 'dedicated_vm'},
        'torrent': {'placement': {'primary': 'boxb'}, 'app-vms': {'torrent': {'boxb': {'vm-ipv4-address': '192.0.2.23'}}}},
        'bootstrap-iso-debian': {'placement': {'builder': 'boxa'},
                                 'ephemeral': {'privileged-approval': False, 'cleanup-required': True,
                                               'expires-at': '2000-01-01T00:00:00Z'}}}


def printer(value):
    from connector_fixture import source
    value['apps']['print-server'] = {
        'desired-state': 'present', 'source': source('print-server'), 'placement': {'mode': 'multi-box', 'boxes': ['boxa']},
        'devices': {'printer': {'boxa': {'hostname': 'boxa-printer', 'ipv4-address': '192.168.150.78',
                                         'mac': '02:00:00:00:00:78'}}}}


def connector_manifests(case):
    """Give the Instance checks of CASE the fixture manifest of each connector."""
    import connector_fixture
    import connector_source
    case.enterContext(patch.object(connector_source, 'copy_text', side_effect=connector_fixture.copy_text))


class RegistrySettingsTests(Case):
    connector_manifests = connector_manifests

    def test_saved_inactive_configuration_is_accepted(self):
        snapshot, report = instance.load(self.prepare('two', saved_configuration))
        self.assertTrue(report['valid'], report)
        self.assertFalse(snapshot['instance']['inactive-apps']['bootstrap-iso-debian']['ephemeral']['privileged-approval'])

    def test_closed_schema_and_references(self):
        device = ('inactive-apps', 'music', 'devices', 'local-audio-endpoint')
        cases = {
            'root-null': (lambda v: v.update({'inactive-apps': None}), 'schema.invalid'),
            'substrate-null': (lambda v: v['boxes']['boxa'].update(substrate=None), 'schema.invalid'),
            'substrate-command': (lambda v: nested(v, 'boxes', 'boxa', 'substrate').update(command='true'), 'schema.invalid'),
            'unknown-bridge': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update(unknown=['eth4']), 'schema.invalid'),
            'unsafe-interface': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update(lan=['eth1;true']), 'schema.invalid'),
            'duplicate-interface': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update(lan=['eth2']), 'bridge.port-duplicate'),
            'bridge-backend-alias': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update(backend=['eth4']), 'schema.invalid'),
            'bridge-wan': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update(wan=['eth4']), 'schema.invalid'),
            'bridge-ops': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update(ops=['eth4']), 'schema.invalid'),
            'bridge-household-realm': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update(household=['eth4']), 'schema.invalid'),
            'bridge-admin-realm': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update(admin=['eth4']), 'schema.invalid'),
            'bridge-ap-uplink-realm': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'bridge-ports').update({'ap-uplink': ['eth4']}), 'schema.invalid'),
            'shared-guests': (lambda v: nested(v, 'boxes', 'boxa', 'substrate').update({'shared-guests': {'iot': {'runtime-state': 'stopped'}}}), 'schema.invalid'),
            'inactive-enable': (lambda v: nested(v, 'inactive-apps', 'music').update(enabled=True), 'schema.invalid'),
            'inactive-data': (lambda v: nested(v, 'inactive-apps', 'music').update(data={}), 'schema.invalid'),
            'resource-string': (lambda v: nested(v, 'inactive-apps', 'music', 'resources').update(feature='true'), 'schema.invalid'),
            'binding-unknown': (lambda v: nested(v, *device, 'boxa').update(command='true'), 'schema.invalid'),
            'binding-unknown-box': (lambda v: nested(v, *device).update(missing=nested(v, *device).pop('boxa')), 'reference.box'),
            'binding-unplaced': (lambda v: nested(v, *device).update(boxb=nested(v, *device).pop('boxa')), 'binding.placement'),
            'invalid-ip': (lambda v: nested(v, *device, 'boxa').update({'ipv4-address': '192.0.2.999'}), 'binding.ipv4'),
            'ipv6': (lambda v: nested(v, *device, 'boxa').update({'ipv4-address': '::1'}), 'schema.invalid'),
            'loopback': (lambda v: nested(v, *device, 'boxa').update({'ipv4-address': '127.0.0.1'}), 'binding.ipv4'),
            'multicast': (lambda v: nested(v, *device, 'boxa').update({'ipv4-address': '224.0.0.1'}), 'binding.ipv4'),
            'invalid-mac': (lambda v: nested(v, *device, 'boxa').update(mac='not-a-mac'), 'schema.invalid'),
            'duplicate-ip': (lambda v: nested(v, *device, 'boxa').update({'ipv4-address': '192.0.2.20'}), 'binding.duplicate'),
            'duplicate-host': (lambda v: nested(v, *device, 'boxa').update(hostname='sensor'), 'binding.duplicate'),
            'duplicate-mac-case': (lambda v: nested(v, 'boxes', 'boxa', 'substrate', 'dhcp-reservations', 0).update(mac='02:00:00:00:00:ab'), 'binding.duplicate'),
            'placement-mix': (lambda v: nested(v, 'inactive-apps', 'music', 'placement').update(builder='boxa'), 'placement.conflict'),
            'placement-unknown-box': (lambda v: nested(v, 'inactive-apps', 'torrent', 'placement').update(primary='missing'), 'reference.box'),
            'placement-same-pair': (lambda v: nested(v, 'inactive-apps', 'retired-example', 'placement').update(secondary='boxa'), 'placement.conflict'),
            'placement-duplicate': (lambda v: nested(v, 'inactive-apps', 'music', 'placement').update(boxes=['boxa', 'boxa']), 'schema.invalid'),
            'vm-extra': (lambda v: nested(v, 'inactive-apps', 'torrent', 'app-vms', 'torrent', 'boxb').update(image='arbitrary'), 'schema.invalid'),
            'vm-address': (lambda v: nested(v, 'inactive-apps', 'torrent', 'app-vms', 'torrent', 'boxb').update({'vm-ipv4-address': '0.0.0.0'}), 'binding.ipv4'),
            'ephemeral-command': (lambda v: nested(v, 'inactive-apps', 'bootstrap-iso-debian', 'ephemeral').update(command='true'), 'schema.invalid'),
            'ephemeral-bool': (lambda v: nested(v, 'inactive-apps', 'bootstrap-iso-debian', 'ephemeral').update({'privileged-approval': 'true'}), 'schema.invalid'),
            'ephemeral-date': (lambda v: nested(v, 'inactive-apps', 'bootstrap-iso-debian', 'ephemeral').update({'expires-at': '2000-02-31T00:00:00Z'}), 'ephemeral.time'),
            'present-conflict': (lambda v: v['apps'].update(music={'desired-state': 'present', 'placement': {'mode': 'multi-box', 'boxes': ['boxa']}}), 'app.inactive-conflict'),
            # Per-user app VMs are retired; saved user identities are not accepted.
            'retired-users': (lambda v: nested(v, 'inactive-apps', 'retired-example').update(users=[{'slug': 'example', 'tailscale-login': 'example@example.invalid', 'vm-ipv4-address': '192.0.2.22'}]), 'schema.invalid'),
        }
        for name, (change, code) in cases.items():
            with self.subTest(name):
                self.require(self.prepare('two', lambda v: (saved_configuration(v), change(v))), code)

    def test_active_device_and_vm_bindings(self):
        self.connector_manifests()
        snapshot, report = instance.load(self.prepare('two', printer))
        self.assertTrue(report['valid'], report)
        devices = ('apps', 'print-server', 'devices')
        cases = {
            'unknown-resource': (lambda v: nested(v, *devices).update(unknown=nested(v, *devices).pop('printer')), 'binding.resource'),
            'non-device-resource': (lambda v: nested(v, *devices).update(cups=nested(v, *devices).pop('printer')), 'binding.resource'),
            'unselected-box': (lambda v: nested(v, *devices, 'printer').update(boxb=nested(v, *devices, 'printer').pop('boxa')), 'binding.placement'),
            'unknown-box': (lambda v: nested(v, *devices, 'printer').update(missing=nested(v, *devices, 'printer').pop('boxa')), 'reference.box'),
            'bad-ip': (lambda v: nested(v, *devices, 'printer', 'boxa').update({'ipv4-address': '127.0.0.1'}), 'binding.ipv4'),
            'bad-mac': (lambda v: nested(v, *devices, 'printer', 'boxa').update(mac='invalid'), 'schema.invalid'),
            'extra-authority': (lambda v: nested(v, *devices, 'printer', 'boxa').update({'tailnet-tag': 'tag:ops'}), 'schema.invalid'),
            'duplicate-substrate': (lambda v: v['boxes']['boxa'].update(substrate={'dhcp-reservations': [nested(v, *devices, 'printer', 'boxa')]}), 'binding.duplicate'),
        }
        vms = ('apps', 'print-server', 'app-vms')

        def cups(v):
            printer(v)
            v['apps']['print-server']['app-vms'] = {'cups': {'boxa': {'vm-ipv4-address': '192.168.100.30'}}}
        vm_cases = {
            'vm-unknown-resource': (lambda v: nested(v, *vms).update(printer=nested(v, *vms).pop('cups')), 'binding.resource'),
            'vm-unselected-box': (lambda v: nested(v, *vms, 'cups').update(boxb=nested(v, *vms, 'cups').pop('boxa')), 'binding.placement'),
            'vm-duplicate-address': (lambda v: nested(v, *vms, 'cups', 'boxa').update({'vm-ipv4-address': '192.168.150.78'}), 'binding.duplicate'),
        }
        for name, (change, code) in (cases | vm_cases).items():
            with self.subTest(name):
                base = cups if name.startswith('vm-') else printer
                self.require(self.prepare('two', lambda v: (base(v), change(v))), code)
        self.valid(self.prepare('two', cups))


def registry_fixture(change=None):
    def apply(value):
        for box in value['boxes'].values():
            box['substrate'] = {}
        value['inactive-apps'] = {}
        if change:
            change(value)
    return apply


class ProjectionTests(Case):
    def test_capability_mapping(self):
        access = instance.access(['overlay', 'local-ap-uplink', 'direct-wan-egress', 'edge-tunnel-ingress',
                                  'direct-wan-ingress'])
        self.assertEqual(access['enabled_capabilities'],
                         ['ap-uplink', 'direct-egress', 'direct-ingress', 'edge-ingress', 'overlay'])
        self.assertEqual(access['prohibited_capabilities'], ['local-lan', 'rg-lan', 'vpn-egress'])
        vpn = instance.access(['overlay', 'vpn-wan-egress'])
        self.assertIn('vpn-egress', vpn['enabled_capabilities'])
        self.assertNotIn('vpn-egress', vpn['prohibited_capabilities'])

    def test_plan_projection_is_deterministic_and_sorts_declarations(self):
        first, second = instance.plan(self.prepare()), instance.plan(self.prepare())
        self.assertEqual(first['projection_sha512'], second['projection_sha512'])
        # A new repository has no commit, and its staged files are changes.
        self.assertEqual(first['repository'], {'branch': 'master', 'clean': False,
                                               'reasons': ['repository.unborn', 'repository.dirty']})
        result = instance.plan(self.prepare('two'))
        self.assertTrue(result['valid'] and result['compatible'] and result['deployable'])
        projection = result['projection']
        self.assertEqual([c['hostname'] for c in projection['control_plane']['controllers']], ['boxa-ops', 'boxb-ops'])
        self.assertEqual([(s['id'], s['country']) for s in projection['sites']], [('site-a', 'XA'), ('site-b', 'XB')])
        self.assertEqual(projection['control_plane']['airunners'],
                         ['boxa-air', 'boxb-air', 'hetzner-ops', 'vultr-ops'])
        swapped = instance.plan(self.prepare('two', text=('"boxb-air",\n    "boxa-air"',
                                                          '"boxa-air",\n    "boxb-air"')))
        self.assertEqual(swapped['projection_sha512'], result['projection_sha512'])
        self.assertEqual(result['projection_sha512'], instance.digest(projection))
        invalid = instance.plan(self.prepare(text=('"apps": {}', '"apps": []')))
        self.assertEqual((invalid['valid'], invalid['inputs'], 'projection' in invalid), (False, None, False))

    def test_registry_preserves_saved_fields_and_default_ownership(self):
        def change(value):
            value['inactive-apps'] = {
                'unavailable-app': {'placement': {'builder': ''}, 'resources': {'saved-option': False},
                                    'ephemeral': {'expires-at': '', 'privileged-approval': False, 'cleanup-required': True}},
                'music': {'placement': {'boxes': ['boxb']}, 'runtime-state': 'stopped',
                          'devices': {'local-audio-endpoint': {'boxb': {'hostname': 'speaker', 'ipv4-address': '192.0.2.12',
                                                                        'mac': '02:00:00:00:00:12'}}}},
                'openclaw': {'placement': {'primary': 'boxa', 'secondary': ''}, 'app-vms': {}, 'ingress-mode': 'none',
                             'isolation': 'dedicated'}}
            value['apps'] = {'music': {'desired-state': 'absent', 'data': {'library': {'box': 'boxb', 'retention': 'preserve'}}}}
            value['boxes']['boxa']['substrate'] = {'bridge-ports': {'lan': ['eth2']}, 'dhcp-reservations': []}
        root = self.prepare('two', registry_fixture(change))
        result = instance.registry(root)
        self.assertTrue(result['valid'], result)
        projection = result['projection']
        self.assertEqual(projection['registry']['apps'], {
            'unavailable-app': {'enabled': False, 'placement': {'builder_box': ''}, 'resources': {'saved-option': False},
                                'ephemeral': {'expires_at': '', 'privileged_approval': False, 'cleanup_required': True}},
            'music': {'enabled': False, 'placement': {'boxes': ['boxb']}, 'runtime_state': 'stopped',
                      'devices': {'local-audio-endpoint': {'boxb': {'hostname': 'speaker', 'ipv4_address': '192.0.2.12',
                                                                    'mac': '02:00:00:00:00:12'}}}},
            'openclaw': {'enabled': False, 'placement': {'active_master': 'boxa', 'passive_backup': ''},
                         'app_vms': {}, 'ingress_mode': 'none', 'isolation': 'dedicated'}})
        boxes = projection['registry']['boxes']
        self.assertEqual(sorted(boxes['boxb']), ['access', 'bootstrap_dns', 'routing_profile'])
        self.assertEqual(boxes['boxa']['dhcp_reservations'], [])
        self.assertEqual(boxes['boxa']['routing_profile'], {
            'domain-list-url': None, 'bootstrap-dns': ['1.1.1.1', '8.8.8.8'],
            'vpn-dns': ['https://1.1.1.1/dns-query', 'https://8.8.8.8/dns-query']})
        for scope in ('apps.music.data.library', 'apps.unavailable-app.enabled', 'boxes.boxb.dhcp_reservations',
                      'boxes.boxb.dom0_bridge_ports'):
            self.assertIn(scope, projection['scopes'])
        self.assertEqual(projection['registry_sha512'], instance.digest(projection['registry']))
        self.assertEqual(result['inputs'], [{'path': instance.INSTANCE_PATH, 'sha512': hashlib.sha512(
            (root / instance.INSTANCE_PATH).read_bytes()).hexdigest()}])
        self.assertEqual(instance.registry(root), result)

    def test_present_application_projection(self):
        root = self.prepare(change=lambda v: v.update(apps={'music': {
            'desired-state': 'present', 'placement': {'mode': 'multi-box', 'boxes': ['boxa']}}}))
        registry = instance.registry(root)
        self.assertTrue(registry['valid'], registry)
        self.assertEqual(registry['projection']['registry']['apps']['music'],
                         {'enabled': True, 'placement': {'boxes': ['boxa']}, 'resources': {}})
        self.assertEqual(instance.inventory(root)['projection']['boxes'], ['boxa'])
        self.assertTrue(instance.plan(root)['deployable'])

        def cups(value):
            printer(value)
            value['apps']['print-server']['app-vms'] = {'cups': {'boxa': {'vm-ipv4-address': '192.168.100.30'}}}
        connector_manifests(self)
        app = instance.registry(self.prepare('two', registry_fixture(cups)))['projection']['registry']['apps']['print-server']
        from connector_fixture import source
        self.assertEqual(app, {'enabled': True, 'placement': {'boxes': ['boxa']}, 'resources': {},
                               'source': source('print-server'),
                               'app_vms': {'cups': {'boxa': {'vm_ipv4_address': '192.168.100.30'}}},
                               'devices': {'printer': {'boxa': {'hostname': 'boxa-printer',
                                                                'ipv4_address': '192.168.150.78',
                                                                'mac': '02:00:00:00:00:78'}}}})

    def test_unmapped_inactive_field_makes_the_registry_incomplete(self):
        snapshot, _ = instance.load(self.prepare('two', registry_fixture()))
        snapshot = copy.deepcopy(snapshot)
        snapshot['instance']['inactive-apps'] = {'music': {'command': 'true'}}
        with self.assertRaisesRegex(instance.Incomplete, 'no mapping for inactive field command'):
            instance.resolve_registry(snapshot)
        with self.assertRaisesRegex(instance.Incomplete, 'inventory source requires complete registry inputs'):
            instance.resolve_inventory(snapshot)

    def test_inventory_hosts_and_runner_selection(self):
        def change(value):
            value['airunners'] = ['vultr-ops', 'boxb-air']
            value['boxes']['boxa']['substrate'] = {'bridge-ports': {'lan': ['eth2']}}
        result = instance.inventory(self.prepare('two', registry_fixture(change)))
        self.assertTrue(result['valid'], result)
        projection = result['projection']
        inventory, hosts = projection['inventory'], projection['inventory']['_meta']['hostvars']
        self.assertNotIn('usr', inventory)
        for group in ('podman_vms', 'backend', 'dmz', 'iot'): self.assertNotIn(group, inventory)
        self.assertEqual((projection['airunners'], projection['boxes']), (['boxb-air', 'vultr-ops'], ['boxa', 'boxb']))
        self.assertEqual(len(hosts), 9)
        for box in ('boxa', 'boxb'):
            for role in ('bootstrap', 'dom0', 'router', 'ops'):
                self.assertEqual(hosts[box + '-' + role]['node_name'], box)
                self.assertEqual(hosts[box + '-' + role]['platform_download_sources'],
                                 {'country': {'boxa': 'XA', 'boxb': 'XB'}[box]})
                self.assertEqual(hosts[box + '-' + role]['platform_bootstrap_dns'], ['1.1.1.1', '8.8.8.8'])
            self.assertEqual(hosts[box + '-ops']['ops_controller_nightly_time'], '03:00')
        self.assertNotIn('vultr-ops', hosts)
        self.assertEqual(hosts['boxa-bootstrap']['target_disk_device'], '/dev/nvme0n1')
        self.assertEqual(hosts['boxa-dom0']['dom0_bridge_physical_ports'], {'lan': ['eth2']})
        self.assertEqual(hosts['boxa-dom0']['node_xen_mac_octet'], hashlib.sha1(b'boxa').hexdigest()[:2])
        self.assertEqual(inventory['all']['vars'], {'platform_magicdns_suffix': 'example.ts.net'})
        self.assertEqual(inventory['boxa_dom0'], {'hosts': ['boxa-dom0']})
        self.assertIn('boxa_dom0', inventory['vm_dom0']['children'])
        self.assertEqual(projection['scopes'], ['deployment.control_plane.airunners.boxb-air',
                                                'deployment.control_plane.airunners.vultr-ops', 'execution_inventory'])
        self.assertEqual(projection['inventory_sha512'], instance.digest(inventory))
        self.assertEqual(result['kind'], 'klokast.inventory.v1')

    def test_air_vm_and_gateway_hosts_follow_their_declarations(self):
        def change(value):
            value['boxes']['boxc'] = {'site': 'site-c', 'country': 'XC', 'description': '', 'connectivity': ['overlay', 'vpn-wan-egress'],
                                      'routing-profile': value['boxes']['boxa']['routing-profile'], 'vpn-egress': {}}
            value['airunners'] = ['boxc-air', 'boxb-air', 'vultr-ops']
        hosts = instance.inventory(self.prepare('two', registry_fixture(change)))['projection']['inventory']['_meta']['hostvars']
        self.assertNotIn('boxa-air', hosts)
        self.assertEqual((hosts['boxb-air']['node_name'], hosts['boxc-air']['node_name']), ('boxb', 'boxc'))
        self.assertTrue(hosts['boxc-dom0']['platform_air_declared'])
        self.assertIn('boxc-vpn-egress', hosts)
        self.assertNotIn('boxa-vpn-egress', hosts)

    def test_several_runners_of_a_box_are_hosts_of_the_runner_group(self):
        def change(value):
            value.pop('airunner-llms', None)
            value['airunner-git-users'] = {'claude': 'claude'}
            value['airunners'] = {'boxb-air': {'harness': 'claude', 'privilege': 'klokast'},
                                  'boxb-air-x': {'harness': 'claude', 'privilege': 'klokast', 'number': 3}}
        root = self.prepare('two', registry_fixture(change))
        inventory = instance.inventory(root)['projection']['inventory']
        self.assertEqual({inventory['_meta']['hostvars'][name]['node_name'] for name in ('boxb-air', 'boxb-air-x')}, {'boxb'})
        hosts = [name for group in inventory.values() if isinstance(group, dict) for name in group.get('hosts', ())]
        self.assertIn('boxb-air-x', hosts)
        snapshot, _ = instance.load(root)
        registry = instance.resolve_registry(snapshot)['registry']
        self.assertEqual((registry['airunners'], registry['airunner_numbers']), (['boxb-air', 'boxb-air-x'], {'boxb-air-x': 3}))

    def test_inventory_refuses_a_box_that_names_an_inventory_group(self):
        snapshot, _ = instance.load(self.prepare('two', registry_fixture()))
        snapshot['instance']['boxes']['all'] = snapshot['instance']['boxes'].pop('boxa')
        with self.assertRaisesRegex(instance.Incomplete, 'collides with inventory group all'):
            instance.resolve_inventory(snapshot)

    def test_explicit_bootstrap_dns_ignores_country(self):
        for country in ('CN', 'FR'):
            box = {'country': country, 'routing-profile': {'bootstrap-dns': ['9.9.9.9', '149.112.112.112']}}
            self.assertEqual(instance.bootstrap_dns(box), ['9.9.9.9', '149.112.112.112'])


def observation(two=False):
    guests = ['air', 'ops', 'router']
    machines = [('boxa-air', 'tag:airunner'), ('boxa-dom0', 'tag:dom0'), ('boxa-ops', 'tag:ops'),
                ('boxa-router', 'tag:vm')]
    boxes = ['boxa']
    if two:
        machines += [('boxb-air', 'tag:airunner'), ('vultr-ops', 'tag:airunner'), ('hetzner-ops', 'tag:airunner')]
        machines += [('boxb-' + role, {'dom0': 'tag:dom0', 'ops': 'tag:ops'}.get(role, 'tag:vm'))
                     for role in ('dom0', 'ops', 'router')]
        boxes.append('boxb')
    return {'schema_version': 2, 'observed_at': '2026-08-10T12:00:00Z', 'source_controller': 'boxa-ops',
            'source_map_sha512': 'b' * 128,
            'tailnet_machines': [{'hostname': name, 'online': True, 'tags': [tag]} for name, tag in sorted(machines)],
            'boxes': [{'hostname_prefix': box, 'dom0_reachable': True, 'xen_available': True,
                       'running_guests': list(guests), 'configured_guests': list(guests),
                       'autostart_guests': list(guests)} for box in boxes]}


def machine(value, hostname):
    return next(m for m in value['tailnet_machines'] if m['hostname'] == hostname)


class DoctorTests(Case):
    def write(self, value):
        value = {key: item for key, item in value.items() if key != 'generation_sha512'}
        value['generation_sha512'] = hashlib.sha512(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                                               ensure_ascii=True).encode()).hexdigest()
        path = self.directory() / 'observation.json'
        path.write_text(json.dumps(value, separators=(',', ':')))
        return path

    def doctor(self, value, two=False, root=None):
        path = value if isinstance(value, Path) else self.write(value)
        return instance.doctor(root or self.prepare('two' if two else 'single'), path, now=NOW)

    def test_healthy_boxes_and_a_dirty_worktree(self):
        root = self.prepare()
        path = self.write(observation())
        result = self.doctor(path, root=root)
        self.assertTrue(result['valid'] and result['healthy'], result)
        self.assertEqual(result['summary']['drift'], 0)
        self.assertEqual(len(result['observation_generation_sha512']), 128)
        with (root / instance.INSTANCE_PATH).open('a') as stream:
            stream.write('\n')
        self.assertTrue(self.doctor(path, root=root)['healthy'])
        result = self.doctor(observation(two=True), two=True)
        self.assertTrue(result['valid'] and result['healthy'], result)

    def test_drift_is_reported_without_observed_values(self):
        def drop(name):
            return lambda o: o.update(tailnet_machines=[m for m in o['tailnet_machines'] if m['hostname'] != name])

        def guests(field, guest):
            return lambda o: o['boxes'][0][field].remove(guest)
        cases = {
            'missing-machine': (drop('boxa-router'), 'tailnet.missing'),
            'offline': (lambda o: machine(o, 'boxa-router').update(online=False), 'tailnet.offline'),
            'wrong-tag': (lambda o: machine(o, 'boxa-router').update(tags=['tag:redacted-wrong-role']), 'tailnet.tag'),
            'dom0': (lambda o: o['boxes'][0].update(dom0_reachable=False), 'dom0.unreachable'),
            'xen': (lambda o: o['boxes'][0].update(xen_available=False), 'xen.unavailable'),
            'running': (guests('running_guests', 'router'), 'xen.not-running'),
            'configured': (guests('configured_guests', 'router'), 'xen.not-configured'),
            'autostart': (guests('autostart_guests', 'router'), 'xen.no-autostart'),
            'undeclared-source': (lambda o: o.update(source_controller='other-ops'), 'controller.undeclared'),
        }
        for name, (change, code) in cases.items():
            with self.subTest(name):
                value = observation()
                change(value)
                result = self.doctor(value)
                self.assertTrue(result['valid'] and not result['healthy'], result)
                self.assertIn(code, {f['code'] for f in result['findings']})
                self.assertNotIn('redacted-wrong-role', json.dumps(result))
        for name, code in (('hetzner-ops', 'tailnet.missing'), ('vultr-ops', 'tailnet.offline'),
                           ('boxa-air', 'tailnet.tag')):
            value = observation(two=True)
            if code == 'tailnet.missing':
                drop(name)(value)
            elif code == 'tailnet.offline':
                machine(value, name)['online'] = False
            else:
                machine(value, name)['tags'] = ['tag:vm']
            self.assertIn(code, {f['code'] for f in self.doctor(value, two=True)['findings']})

    def test_extra_resources_stay_healthy(self):
        value = observation()
        value['tailnet_machines'] = sorted(value['tailnet_machines'] + [
            {'hostname': 'legacy-extra', 'online': True, 'tags': ['tag:vm']}], key=lambda m: m['hostname'])
        for field in ('running_guests', 'configured_guests', 'autostart_guests'):
            value['boxes'][0][field] = sorted(value['boxes'][0][field] + ['legacy'])
        self.assertTrue(self.doctor(value)['healthy'])

    def test_observation_validation(self):
        cases = {
            'stale': (lambda o: o.update(observed_at='2026-08-10T11:09:59Z'), 'time.stale'),
            'future': (lambda o: o.update(observed_at='2026-08-10T12:15:01Z'), 'time.future'),
            'non-utc': (lambda o: o.update(observed_at='2026-08-10T12:00:00+00:00'), 'time.utc'),
            'short-month': (lambda o: o.update(observed_at='2026-8-10T12:00:00Z'), 'time.utc'),
            'duplicate-machine': (lambda o: o['tailnet_machines'].append(o['tailnet_machines'][0]), 'identity.duplicate'),
            'duplicate-box': (lambda o: o['boxes'].append(o['boxes'][0]), 'identity.duplicate'),
            'missing-boxes': (lambda o: o.pop('boxes'), 'schema.required'),
            'version': (lambda o: o.update(schema_version=1), 'schema.version'),
            'wrong-type': (lambda o: machine(o, 'boxa-ops').update(online='true'), 'json.invalid'),
        }
        for name, (change, code) in cases.items():
            with self.subTest(name):
                value = observation()
                change(value)
                result = self.doctor(value)
                self.assertFalse(result['valid'])
                self.assertIn(code, codes(result))

    def test_observation_expires_at_one_hour(self):
        value = observation()
        value['observed_at'] = NOW.strftime('%Y-%m-%dT%H:%M:%SZ')
        path = self.write(value)
        for age in (timedelta(minutes=45), timedelta(hours=1) - timedelta(seconds=1), timedelta(hours=1),
                    timedelta(hours=1, seconds=1)):
            _, diagnostics = instance.load_observation(path, NOW + age)
            self.assertEqual(any(d['code'] == 'time.stale' for d in diagnostics), age >= timedelta(hours=1), age)

    def test_observation_hash_unknown_fields_symlink_and_size(self):
        root = self.prepare()
        path = self.write(observation())
        path.write_text(path.read_text().replace('"online":true', '"online":false', 1))
        self.assertIn('hash.mismatch', codes(self.doctor(path, root=root)))
        path = self.write(observation())
        path.write_text(path.read_text().replace('"schema_version":2', '"schema_version":2,"private_value":"must-not-leak"'))
        result = self.doctor(path, root=root)
        self.assertIn('json.invalid', codes(result))
        self.assertNotIn('must-not-leak', json.dumps(result))
        link = self.directory() / 'observation.json'
        link.symlink_to(self.write(observation()))
        self.assertIn('path.symlink', codes(self.doctor(link, root=root)))
        large = self.directory() / 'observation.json'
        large.write_bytes(b'\0' * (instance.MAX_FILE + 1))
        self.assertIn('path.size', codes(self.doctor(large, root=root)))
        self.assertIn('path.missing', codes(self.doctor(self.directory() / 'absent.json', root=root)))


class InitTests(Case):
    def values(self, change=None):
        value = json.loads(SINGLE.read_text())
        if change:
            change(value)
        path = self.directory() / 'values.json'
        path.write_text(json.dumps(value, indent=2) + '\n')
        return path

    def refused(self, destination, values, code):
        with self.assertRaises(instance.InitRefused) as caught:
            instance.init(destination, values)
        self.assertIn(code, {d['code'] for d in caught.exception.diagnostics})
        self.assertFalse(os.path.lexists(destination))
        return caught.exception

    def test_init_creates_a_checked_staged_repository(self):
        destination = self.directory() / 'private-instance'
        result = instance.init(destination, self.values())
        self.assertEqual(result, {'created': True, 'instance_path': str(destination), 'engine': instance.ENGINE})
        self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
        content = (destination / instance.INSTANCE_PATH).read_text()
        self.assertIn('"tailnet-dns-name": "example.ts.net"', content)
        self.assertLess(content.index('"$schema"'), content.index('"tailscale"'))
        self.assertFalse((destination / 'klokast.lock.json').exists())
        run = lambda *a: subprocess.run(['git', '-C', str(destination), *a], capture_output=True, text=True,
                                        env=GIT_ENVIRONMENT)
        self.assertEqual(run('branch', '--show-current').stdout.strip(), 'main')
        self.assertNotEqual(run('rev-parse', '--verify', 'HEAD').returncode, 0)
        self.assertEqual(run('remote').stdout.strip(), '')
        self.assertEqual(sorted(run('ls-files').stdout.split()), ['.gitignore', 'AGENTS.md', 'README.md',
                                                                  instance.INSTANCE_PATH])
        self.assertTrue(instance.check(destination)['valid'])

    def test_init_refuses_invalid_values_and_destinations(self):
        parent = self.directory()

        def reserved(value):
            value['boxes']['builder'] = value['boxes']['boxa']
            value['controllers'] = ['builder']
            value['platform-owner'] = 'builder'
            value['airunners'] = ['builder-air']
        for change, code in ((lambda v: v.update(timezone='Europe/Paris'), 'schema.invalid'),
                             (lambda v: v['tailscale'].update(members={}), 'schema.invalid'),
                             (reserved, 'identity.box')):
            self.refused(parent / 'instance', self.values(change), code)
        duplicate = self.directory() / 'values.json'
        duplicate.write_text('{"schema-version":1,"schema-version":1}')
        self.assertEqual(self.refused(parent / 'instance', duplicate, 'json.duplicate').diagnostics[0]['path'],
                         'values$.schema-version')
        multiple = self.values()
        with multiple.open('a') as stream:
            stream.write('{}\n')
        self.refused(parent / 'instance', multiple, 'json.syntax')
        large = self.directory() / 'values.json'
        large.write_bytes(b'\0' * (instance.MAX_VALUES + 1))
        self.refused(parent / 'instance', large, 'file.size')
        link = self.directory() / 'link.json'
        link.symlink_to(self.values())
        self.refused(parent / 'instance', link, 'path.symlink')
        secret = 'ghp_1234567890abcdef'
        refusal = self.refused(parent / 'instance', self.values(
            lambda v: v['boxes']['boxa'].update(description=secret)), 'secret.raw')
        self.assertNotIn(secret, json.dumps(refusal.diagnostics) + str(refusal))
        (parent / 'existing').mkdir()
        with self.assertRaises(instance.InitRefused) as caught:
            instance.init(parent / 'existing', self.values())
        self.assertEqual(caught.exception.diagnostics[0]['code'], 'path.exists')
        nested_parent = self.directory()
        git(nested_parent, 'init', '-q')
        self.refused(nested_parent / 'instance', self.values(), 'git.nested')
        self.assertEqual(sorted(p.name for p in parent.iterdir()), ['existing'])


class CommandLineTests(Case):
    def setUp(self):
        loader = SourceFileLoader('klokast_command', str(REPO / 'ansible/bin/klokast'))
        spec = importlib.util.spec_from_loader('klokast_command', loader)
        self.command = importlib.util.module_from_spec(spec)
        loader.exec_module(self.command)

    def run_command(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = self.command.main(list(arguments))
        return status, stdout.getvalue(), stderr.getvalue()

    def test_version_and_usage(self):
        status, stdout, _ = self.run_command('version', '--json')
        self.assertEqual((status, json.loads(stdout)), (0, {
            'name': 'klokast', 'version': '0.1.0-dev', 'engine_repository': 'unverified',
            'engine_ref': 'unverified', 'engine_commit': '0' * 40}))
        for arguments, text in ((['init'], 'init --instance'), (['check'], 'check --instance'),
                                (['plan'], '--instance'), (['doctor'], '--observation'), (['apply'], 'usage: klokast'),
                                (['check', '--instance'], 'check --instance'), (['check', '---instance', 'x'], 'check')):
            status, stdout, stderr = self.run_command(*arguments)
            self.assertEqual((status, stdout), (2, ''), arguments)
            self.assertIn(text, stderr)
        for arguments in (['inventory'], ['inventory', '--instance', '/unused'],
                          ['inventory', '--instance', '/unused', '--json', '--box', 'boxa'],
                          ['inventory', '--instance', '/unused', '--json', '--compatibility-registry', '/unused'],
                          ['inventory', '--instance', '/unused', '--json', 'apply']):
            status, stdout, stderr = self.run_command(*arguments)
            self.assertEqual((status, stdout), (2, ''), arguments)
            self.assertIn('klokast inventory --instance PATH --json', stderr)

    def test_check_results_and_exit_status(self):
        root = self.prepare()
        self.assertEqual(self.run_command('check', '--instance', str(root)), (0, 'klokast check: valid\n', ''))
        status, stdout, _ = self.run_command('check', '-instance=' + str(root), '-json')
        self.assertEqual((status, json.loads(stdout)), (0, {'valid': True, 'diagnostics': []}))
        bad = self.prepare(text=('"apps": {}', '"apps": []'))
        status, stdout, stderr = self.run_command('check', '--instance', str(bad))
        self.assertEqual((status, stdout), (2, ''))
        self.assertRegex(stderr, r'klokast-instance\.json\$\.apps: schema\.invalid: ')
        status, stdout, _ = self.run_command('check', '--instance', str(self.directory() / 'missing'), '--json')
        self.assertEqual(status, 1)
        self.assertRegex(json.loads(stdout)['operational_error'], 'resolve instance path')
        status, stdout, _ = self.run_command('registry', '--instance', str(root), '--json')
        self.assertEqual((status, json.loads(stdout)['kind']), (0, 'klokast.registry.v1'))
        status, stdout, _ = self.run_command('plan', '--instance', str(root))
        self.assertEqual((status, stdout), (0, 'klokast plan: valid=true ready=true (advisory preview)\n'))

    def test_init_json_and_existing_destination(self):
        destination = self.directory() / 'instance'
        values = self.directory() / 'values.json'
        values.write_text(SINGLE.read_text())
        arguments = ('init', '--instance', str(destination), '--values', str(values), '--json')
        status, stdout, _ = self.run_command(*arguments)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(stdout)['instance_path'], str(destination))
        status, stdout, _ = self.run_command(*arguments)
        self.assertEqual(status, 2)
        self.assertIn('"code":"path.exists"', stdout)
        self.assertNotIn('admin@example.com', stdout)


if __name__ == '__main__':
    unittest.main()
