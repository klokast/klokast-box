"""Connector pins, maintainer signatures and declaration changes, with real Git and SSH signatures."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from platform_resource_test_support import REPO_ROOT
import air_source_change as air_source
import connector_change as change
import connector_source as connector
import klokast_instance as instance
import platform_resource_compiler
import platform_source
sys.path.insert(0, str(REPO_ROOT / 'klokast-dev/lib'))
import connector_client as kk

ENV = {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')}, 'GIT_CONFIG_NOSYSTEM': '1',
       'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_AUTHOR_NAME': 'm', 'GIT_AUTHOR_EMAIL': 'm@example.test',
       'GIT_COMMITTER_NAME': 'm', 'GIT_COMMITTER_EMAIL': 'm@example.test'}
URL = 'https://example.com/maintainer/demo'
FLOW = """    - id: web
      type: wan_egress
      required: false
      from_zone: dmz
      tcp_ports: [443]
      rationale: Updates.
"""
MANIFEST = """schema_version: 1
app: demo
risk_class: demo
default_isolation: demo
placement_mode: single_box
resources:
  network:
""" + FLOW


def git(root, *arguments):
    return subprocess.run(['git', '-C', str(root), *arguments], env=ENV, check=True, capture_output=True, text=True).stdout.strip()


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(); cls.addClassCleanup(temporary.cleanup)
        cls.private, cls.keys = Path(temporary.name), {}
        for name, kind in (('maintainer', ['ecdsa', '-b', '384']), ('other', ['ecdsa', '-b', '384']), ('rsa', ['rsa', '-b', '3072'])):
            path = cls.private / name
            subprocess.run(['ssh-keygen', '-q', '-t', *kind, '-N', '', '-C', '', '-f', str(path)], check=True, stdin=subprocess.DEVNULL)
            cls.keys[name] = ' '.join(path.with_suffix('.pub').read_text().split()[:2])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.upstream = self.root / 'upstream'; self.upstream.mkdir(); git(self.upstream, 'init', '-q', '-b', 'main')
        # Only the transport differs from production: the HTTPS URL reads the local repository.
        real = connector.git
        def local(repository, *arguments, **options):
            return real(repository, *(str(self.upstream) if v == URL else v for v in arguments), **options)
        for target, name, value in ((connector, 'COPIES', self.root / 'copies'), (connector, 'PROTOCOL', 'file'),
                                    (connector, 'git', local)):
            patcher = patch.object(target, name, value); patcher.start(); self.addCleanup(patcher.stop)
        # This test host has no lifecycle record, as a computer that is not a development controller.
        patcher = patch.object(platform_source, 'MODE', self.root / 'deployment.json'); patcher.start(); self.addCleanup(patcher.stop)

    def release(self, signer='maintainer', manifest=MANIFEST):
        (self.upstream / connector.MANIFEST).write_text(manifest)
        git(self.upstream, 'add', '-A')
        sign = ['-c', 'gpg.format=ssh', '-c', 'user.signingkey=' + str(self.private / signer)] if signer else []
        git(self.upstream, *sign, 'commit', '-q', '--allow-empty', *(['-S'] if signer else []), '-m', 'release')
        return git(self.upstream, 'rev-parse', 'HEAD')

    def source(self, commit, key='maintainer'):
        value = {'repository': URL, 'commit': commit}
        return dict(value, **{'maintainer-key': self.keys[key]}) if key else value

    def development(self):
        return patch.object(platform_source, 'require_development')

    def published_instance(self):
        """A live Instance checkout with its origin, as on the platform owner."""
        self.origin = self.root / 'origin.git'; git(self.root, 'init', '-q', '--bare', '-b', 'main', str(self.origin))
        self.live = self.root / 'live'; git(self.root, 'clone', '-q', str(self.origin), str(self.live))
        git(self.live, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        for name in ('README.md', 'AGENTS.md', '.gitignore'):
            (self.live / name).write_bytes((REPO_ROOT / 'templates/instance' / name).read_bytes())
        (self.live / instance.INSTANCE_PATH).write_bytes((REPO_ROOT / 'tests/fixtures/contract/init-single.json').read_bytes())
        git(self.live, 'add', '-A'); git(self.live, 'commit', '-q', '-m', 'start'); git(self.live, 'push', '-q', 'origin', 'main')
        patcher = patch.dict(os.environ, ENV); patcher.start(); self.addCleanup(patcher.stop)

    def document(self):
        return json.loads((self.live / instance.INSTANCE_PATH).read_text())


class SourceTests(Case):
    def test_the_schema_and_the_module_accept_the_same_source(self):
        value = json.loads((REPO_ROOT / 'tests/fixtures/contract/init-single.json').read_text())
        good = {'repository': 'https://github.com/klokast/klokast-exit', 'commit': 'a' * 40, 'maintainer-key': self.keys['maintainer']}
        bad = {'repository': ['http://github.com/a/b', 'https://u:p@github.com/a/b', 'https://github.com/a/b?x=1',
                              'https://github.com/a/b#x', 'https://localhost/a', 'https://github.com/../a',
                              'https://github.com:444/a/b', 'ssh://github.com/a/b', 'https://github.com/a\n'],
               'commit': ['main', 'a' * 39, 'A' * 40, 'a' * 40 + '\n'],
               'maintainer-key': [self.keys['rsa'], self.keys['maintainer'] + ' comment', self.keys['maintainer'] + '\n',
                                  'cert-authority ' + self.keys['maintainer']]}
        def refused(source):
            document = dict(value, apps={'demo': {'desired-state': 'present', 'source': source,
                                                  'placement': {'mode': 'single-box', 'box': 'boxa'}}})
            return any('.source' in location for location in instance.schema_errors(document))
        self.assertFalse(refused(good)); connector.validate(good)
        for field, values in bad.items():
            for text in values:
                with self.subTest(field=field, text=text):
                    self.assertTrue(refused(dict(good, **{field: text})))
                    with self.assertRaises(connector.ConnectorError): connector.validate(dict(good, **{field: text}))

    def test_a_signed_commit_is_copied_and_the_copy_needs_no_git_host(self):
        source = self.source(self.release())
        path = connector.ensure('demo', source)
        self.upstream.rename(self.root / 'gone')
        self.assertEqual(connector.ensure('demo', source), path)
        self.assertEqual(connector.copy_text('demo', source), MANIFEST)
        with self.assertRaisesRegex(connector.ConnectorError, 'no valid signature'):
            connector.copy_text('demo', dict(source, **{'maintainer-key': self.keys['other']}))

    def test_unsigned_and_wrongly_signed_commits_leave_no_copy(self):
        for signer in (None, 'other', 'rsa'):
            source = self.source(self.release(signer))
            with self.subTest(signer=signer), self.assertRaisesRegex(connector.ConnectorError, 'no valid signature'):
                connector.ensure('demo', source)
            self.assertEqual(list((connector.COPIES / 'demo/connector').iterdir()), [])

    def test_a_missing_key_needs_a_development_deployment(self):
        source = self.source(self.release(None), key=None)
        with self.assertRaisesRegex(connector.ConnectorError, 'needs a development deployment'):
            connector.ensure('demo', source)
        with self.development():
            connector.ensure('demo', source)
        with self.assertRaisesRegex(connector.ConnectorError, 'needs a development deployment'):
            connector.copy_text('demo', source)

    def test_only_a_regular_file_of_the_commit_enters_an_image(self):
        (self.upstream / 'vm').mkdir(); (self.upstream / 'vm/start').write_bytes(b'\x00start\n')
        (self.upstream / 'vm/link').symlink_to('/etc/passwd')
        source = self.source(self.release()); path = connector.ensure('demo', source)
        self.assertEqual(connector.file_bytes(path, source, 'vm/start'), b'\x00start\n')
        for name, message in (('vm/link', '120000 blob'), ('vm', '040000 tree'), ('vm/none', 'does not exist')):
            with self.subTest(name=name), self.assertRaisesRegex(connector.ConnectorError, message):
                connector.file_bytes(path, source, name)
        text = MANIFEST + ('  compute:\n    - {id: demo, type: app_vm, zone: dmz, privilege: none, lifecycle: disposable, image: '
                           '{packages: [nftables], service: demo, files: [{source: vm/none, target: /etc/init.d/demo, mode: "0755"}]}}\n')
        value = self.source(self.release(manifest=text))
        with self.assertRaisesRegex(connector.ConnectorError, 'does not exist'):
            change.prepare({'action': 'add', 'name': 'demo', 'boxes': ['boxa'], **value}, self.instance_root())

    def instance_root(self):
        path = self.root / 'instance' / instance.INSTANCE_PATH; path.parent.mkdir(parents=True)
        path.write_text('{"apps": {}}')
        return self.root / 'instance'

    def test_a_revision_that_expands_on_decompression_leaves_no_copy(self):
        # 17 MiB of zeros compress to some KiB: the download limit does not stop it.
        (self.upstream / 'zeros').write_bytes(bytes(connector.MAX_FILE + 1))
        source = self.source(self.release())
        with self.assertRaisesRegex(connector.ConnectorError, 'has a file of 16777217 bytes .*at most 16 MiB after decompression'):
            connector.ensure('demo', source)
        self.assertFalse(connector.copy_path('demo', source).exists())
        (self.upstream / 'zeros').write_bytes(bytes(1000))
        source = self.source(self.release())
        with patch.object(connector, 'MAX_UNPACKED', 1500), \
                self.assertRaisesRegex(connector.ConnectorError, 'is [0-9]+ bytes after decompression: .*at most 0 MiB'):
            connector.ensure('demo', source)
        self.assertFalse(connector.copy_path('demo', source).exists())
        path = connector.ensure('demo', source)
        # A recipe can name one file for many targets.
        self.assertEqual(connector.recipe_files(path, source, ['zeros', 'zeros']), [bytes(1000)] * 2)
        with patch.object(connector, 'MAX_UNPACKED', 1500), \
                self.assertRaisesRegex(connector.ConnectorError, 'image recipe .* more than 0 MiB together'):
            connector.recipe_files(path, source, ['zeros', 'zeros'])

    def test_git_runs_with_bounded_memory(self):
        source = self.source(self.release())
        with patch.object(connector, 'MAX_MEMORY', 1024 * 1024), self.assertRaises(connector.ConnectorError):
            connector.ensure('demo', source)
        self.assertFalse(connector.copy_path('demo', source).exists())
        connector.ensure('demo', source)

    def test_tags_missing_commits_and_a_large_manifest_are_refused(self):
        commit = self.release()
        git(self.upstream, 'tag', '-a', 'v1', '-m', 'v1')
        with self.assertRaisesRegex(connector.ConnectorError, 'is not a commit|fetch connector commit'):
            connector.ensure('demo', self.source(git(self.upstream, 'rev-parse', 'v1')))
        with self.assertRaisesRegex(connector.ConnectorError, 'fetch connector commit b{40}.*(not our ref|remote error)'):
            connector.ensure('demo', self.source('b' * 40))
        connector.ensure('demo', self.source(commit))
        with patch.object(connector, 'MAX_MANIFEST', 10), self.assertRaisesRegex(connector.ConnectorError, 'larger'):
            connector.copy_text('demo', self.source(commit))


class ChangeTests(Case):
    def setUp(self):
        super().setUp()
        self.published_instance()
        self.box = sorted(self.document()['boxes'])[0]
        self.devices = []
        patcher = patch.object(change.health_checks, 'tailnet_devices', lambda: self.devices)
        patcher.start(); self.addCleanup(patcher.stop)

    def request(self, action, commit=None, key='maintainer', **values):
        value = {'action': action, 'name': 'demo', **values}
        if commit: value['commit'] = commit
        if key and action != 'remove': value['maintainer-key'] = self.keys[key]
        if action == 'add': value.update({'repository': URL, 'boxes': values.get('boxes', [self.box])})
        return value

    def run_change(self, request):
        report = change.prepare(request, self.live)[0]
        return report, change.publish(request, self.live, report['approval'], REPO_ROOT)

    def test_add_update_and_remove(self):
        first = self.release()
        report, result = self.run_change(self.request('add', first))
        self.assertTrue(report['confirm'] and report['new_key'])
        self.assertEqual(report['added'], ['Network web: the VM connects to the Internet, TCP 443', 'web is optional; a feature enables it'])
        self.assertEqual(self.document()['apps']['demo'], {'desired-state': 'present', 'source': self.source(first),
                                                           'placement': {'mode': 'single-box', 'box': self.box}})
        self.assertEqual(git(self.origin, 'rev-parse', 'main'), result['commit'])
        # The connector of this test declares no VM, so no box owner builds one.
        self.assertEqual(result['vm_boxes'], [])
        self.assertTrue(instance.check(self.live)['valid'], instance.check(self.live))
        registry = instance.registry(self.live)['projection']['registry']['apps']['demo']
        self.assertEqual(registry['source']['commit'], first)

        same = self.release()
        report, _ = self.run_change(self.request('update', same, key=None))
        self.assertFalse(report['confirm'])
        self.assertEqual(self.document()['apps']['demo']['source'], self.source(same))

        wider = self.release(manifest=MANIFEST + FLOW.replace('id: web', 'id: dns').replace('tcp_ports: [443]', 'udp_ports: [53]'))
        report = change.prepare(self.request('update', wider, key=None), self.live)[0]
        self.assertTrue(report['confirm'])
        self.assertEqual(report['added'], ['Network dns: the VM connects to the Internet, UDP 53', 'dns is optional; a feature enables it'])
        rotated = self.release('other')
        self.assertTrue(change.prepare(self.request('update', rotated, key='other'), self.live)[0]['new_key'])
        with self.assertRaisesRegex(connector.ConnectorError, 'no valid signature'):
            change.prepare(self.request('update', rotated, key=None), self.live)

        self.assertEqual(result['previous_boxes'], [])
        _, removed = self.run_change(self.request('remove'))
        self.assertNotIn('demo', self.document().get('apps', {}))
        # The owners of the previous placement retire the VMs and the router rules.
        self.assertEqual((removed['previous_boxes'], removed['vm_boxes']), ([self.box], []))

    def test_remove_keeps_declared_data_and_add_returns_to_it(self):
        text = MANIFEST + 'datasets:\n  - {id: library, type: durable_user_data, rationale: Files.}\n'
        commit = self.release(manifest=text)
        self.run_change(self.request('add', commit))
        self.run_change(self.request('remove'))
        kept = {'library': {'box': self.box, 'retention': 'preserve'}}
        self.assertEqual(self.document()['apps']['demo'], {'desired-state': 'absent', 'source': self.source(commit), 'data': kept})
        # The same command completes a removal that stopped: the Instance no longer names the placement.
        _, again = self.run_change(self.request('remove'))
        self.assertEqual((again['changed'], again['previous_boxes']), (False, sorted(self.document()['boxes'])))
        self.assertIn(self.box, again['previous_boxes'])
        self.run_change(self.request('add', commit))
        self.assertEqual(self.document()['apps']['demo']['data'], kept)

    def test_an_application_is_not_added_while_an_earlier_vm_exists(self):
        text = MANIFEST + 'datasets:\n  - {id: library, type: durable_user_data, rationale: Files.}\n'
        commit = self.release(manifest=text)
        def machine(name, app): return {'hostname': name, 'tags': ['tag:app-' + app]}
        # Another installation of the same connector has its own tag.
        self.devices = [machine(self.box + '-other', 'demo-other'), {'hostname': 'laptop'}]
        report, _ = self.run_change(self.request('add', commit))
        # An update and a removal run while the VM exists.
        self.devices = [machine(self.box + '-demo', 'demo')]
        self.run_change(self.request('update', commit))
        self.run_change(self.request('remove'))
        before = git(self.origin, 'rev-parse', 'main')
        # The old VM is on a box of the new placement, or on another one.
        for name in (self.box + '-demo', 'boxz-demo'):
            self.devices = [machine(name, 'demo')]
            with self.subTest(name=name), self.assertRaisesRegex(
                    change.ChangeError, 'did not end: the Tailnet still has ' + name + r'\. Complete it first with `kk connector remove demo`'):
                change.prepare(self.request('add', commit), self.live)
        # A VM that comes back after the report stops the publication.
        self.devices = []
        request = self.request('add', commit)
        report = change.prepare(request, self.live)[0]
        self.devices = [machine(self.box + '-demo', 'demo')]
        with self.assertRaisesRegex(change.ChangeError, 'did not end'):
            change.publish(request, self.live, report['approval'], REPO_ROOT)
        self.assertEqual(git(self.origin, 'rev-parse', 'main'), before)
        # Without a declaration, kk connector remove refuses the name: the message gives the job of the box.
        with patch.object(platform_source, 'implementation', return_value={'commit': 'c' * 40}), self.assertRaisesRegex(
                change.ChangeError, 'smith@%s-ops .* --app demo --box %s --commit c{40} --remove`' % (self.box, self.box)):
            change.require_removed('demo', {'boxes': {self.box: {}}, 'apps': {}})
        with patch.object(change.health_checks, 'tailnet_devices', side_effect=OSError('no doas')), \
                self.assertRaisesRegex(change.ChangeError, 'cannot read the Tailnet devices .* no doas'):
            change.prepare(request, self.live)

    def test_parameters_are_set_checked_shown_and_reset(self):
        text = MANIFEST + """features:
  - {id: prune-mib, type: integer, minimum: 550, maximum: 100000, default: 10000}
  - {id: rpcauth, type: text, max_length: 200}
  - {id: lan-rpc, type: boolean, default: false}
"""
        commit = self.release(manifest=text)
        report, _ = self.run_change(self.request('add', commit, features={'prune-mib': '20000', 'rpcauth': 'sparrow:a1$b2'}))
        self.assertIn('Parameter prune-mib: an integer from 550 to 100000, default 10000', report['capabilities'])
        self.assertIn('Parameter lan-rpc: true or false, default false', report['capabilities'])
        sized = {'resources': {}, 'datasets': [{'id': 'chain', 'vm': 'node', 'size_feature': 'disk-gib', 'rationale': 'C.'}]}
        self.assertEqual(change.capabilities(sized), ['Stores user data chain on a data disk of the parameter disk-gib in GiB of the VM node: C.'])
        self.assertEqual(report['parameters'], ['prune-mib = 20000', 'rpcauth = "sparrow:a1$b2"'])
        self.assertEqual(self.document()['apps']['demo']['features'], {'prune-mib': 20000, 'rpcauth': 'sparrow:a1$b2'})
        registry = instance.registry(self.live)['projection']['registry']['apps']['demo']
        self.assertEqual(registry['features'], {'prune-mib': 20000, 'rpcauth': 'sparrow:a1$b2'})
        # A changed parameter needs a confirmation, also with the same commit.
        report, _ = self.run_change(self.request('update', commit, key='maintainer', features={'lan-rpc': 'true', 'prune-mib': ''}))
        self.assertTrue(report['confirm'])
        self.assertEqual(self.document()['apps']['demo']['features'], {'lan-rpc': True, 'rpcauth': 'sparrow:a1$b2'})
        for values, message in (({'other': '1'}, 'no parameter other; it has: lan-rpc, prune-mib, rpcauth'),
                                ({'lan-rpc': 'yes'}, 'true or false'), ({'prune-mib': '-5'}, 'is an integer')):
            with self.subTest(values=values), self.assertRaisesRegex(change.ChangeError, message):
                change.prepare(self.request('update', commit, features=values), self.live)
        for values, message in (({'prune-mib': '100'}, 'integer from 550 to 100000'), ({'rpcauth': 'a b'}, 'at most 200 characters')):
            request = self.request('update', commit, features=values)
            report = change.prepare(request, self.live)[0]
            with self.subTest(values=values), self.assertRaisesRegex(change.ChangeError, message):
                change.publish(request, self.live, report['approval'], REPO_ROOT)

    def test_a_stale_approval_and_a_refused_candidate_publish_nothing(self):
        before = git(self.origin, 'rev-parse', 'main')
        request = self.request('add', self.release())
        with self.assertRaisesRegex(change.ChangeError, 'changed after the confirmation'):
            change.publish(request, self.live, 'f' * 128, REPO_ROOT)
        granted = MANIFEST + ("  tailnet:\n    - {id: node, required: true, hostname_pattern: '{box}-demo', "
                              "grants: [{src: 'tag:ops', tcp_ports: [443]}]}\n")
        request = self.request('add', self.release(manifest=granted))
        report = change.prepare(request, self.live)[0]
        # A connector cannot grant a machine tag access to its VM, so the compiler refuses the candidate.
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            change.publish(request, self.live, report['approval'], REPO_ROOT)
        self.assertEqual(git(self.origin, 'rev-parse', 'main'), before)
        self.assertEqual(git(self.live, 'status', '--porcelain'), '')
        self.assertEqual(git(self.live, 'rev-parse', 'HEAD'), before)

    def test_an_added_vm_gets_a_free_address_of_its_zone(self):
        vm = MANIFEST + ('  compute:\n    - {id: demo, type: app_vm, zone: dmz, privilege: none, lifecycle: disposable, '
                         'image: {packages: [nftables], files: [], service: demo}}\n')
        request = self.request('add', self.release(manifest=vm))
        report, result = self.run_change(request)
        # 192.168.200.1 is the router of the zone dmz; the new declaration compiles and is published.
        self.assertEqual(self.document()['apps']['demo']['app-vms'], {'demo': {self.box: {'vm-ipv4-address': '192.168.200.2'}}})
        self.assertEqual(report['vm_addresses'], ['demo on %s: 192.168.200.2' % self.box])
        self.assertEqual((result['changed'], result['vm_boxes']), (True, [self.box]))

    def test_the_address_skips_the_zone_and_other_bindings_and_keeps_its_own(self):
        manifest = {'resources': {'compute': [{'id': 'web', 'type': 'app_vm', 'zone': 'dmz'},
                                              {'id': 'db', 'type': 'app_vm', 'zone': 'dmz'}]}}
        instance = {'apps': {'other': {'app-vms': {'x': {'boxa': {'vm-ipv4-address': '192.168.200.2'}}},
                                       'devices': {'d': {'boxa': {'ipv4-address': '192.168.200.3'}}}}},
                    'inactive-apps': {'old': {'app-vms': {'y': {'boxb': {'vm-ipv4-address': '192.168.200.2'}}}}}}
        after = {'placement': {'mode': 'multi-box', 'boxes': ['boxa', 'boxb']},
                 'app-vms': {'db': {'boxa': {'vm-ipv4-address': '192.168.200.50'}}, 'gone': {'boxa': {'vm-ipv4-address': '192.168.200.9'}}}}
        change.bind_vm_addresses('demo', after, manifest, instance)
        self.assertEqual(after['app-vms'], {
            'web': {'boxa': {'vm-ipv4-address': '192.168.200.4'}, 'boxb': {'vm-ipv4-address': '192.168.200.3'}},
            'db': {'boxa': {'vm-ipv4-address': '192.168.200.50'}, 'boxb': {'vm-ipv4-address': '192.168.200.4'}}})
        after = {'placement': {'mode': 'single-box', 'box': 'boxa'}, 'app-vms': {'gone': {}}}
        change.bind_vm_addresses('demo', after, {'resources': {}}, instance)
        self.assertNotIn('app-vms', after)

    def test_a_vm_and_its_exit_node_compile_with_the_derived_identity(self):
        text = MANIFEST + ('    - {id: approval, type: tailnet_exit_node, required: true, tailnet: node}\n'
                           '  compute:\n    - {id: demo, type: app_vm, zone: dmz, privilege: none, lifecycle: disposable, '
                           'memory_mb: 512, image: {packages: [nftables], service: demo}}\n'
                           "  tailnet:\n    - {id: node, required: true, hostname_pattern: '{box}-demo'}\n")
        entry = {'enabled': True, 'source': self.source('a' * 40), 'placement': {'active_master': self.box}, 'resources': {},
                 'app_vms': {'demo': {self.box: {'vm_ipv4_address': '192.168.200.60'}}}}
        def compiled(manifest=text):
            registry = {'registry': {'schema_version': 1, 'apps': {'demo': entry}}, 'registry_path': 'x', 'registry_sha512': '0' * 128}
            with patch.object(connector, 'copy_text', return_value=manifest):
                return platform_resource_compiler.compile_registry(Path('x'), [], repo_root=REPO_ROOT, registry_input=registry)
        spec = compiled()['app_vm_specs'][0]
        self.assertEqual((spec['tailnet_tag'], spec['advertised_tags'], spec['exit_node'], spec['image']['service']),
                         ('tag:app-demo', ['tag:app-demo'], True, 'demo'))
        self.assertEqual((spec['guest_spec']['lv_size'], spec['guest_spec']['memory_mb'], spec['user']['system_user']), ('4G', 512, ''))
        for bad, message in ((text.replace('tailnet: node', 'tailnet: other'), 'unknown Tailnet resource'),
                             (text.replace("'{box}-demo'}", "'{box}-demo', grants: [{src: 'tag:ops', tcp_ports: [443]}]}"),
                              'a connector grant comes only from group:family or group:operators'),
                             (text.replace("'{box}-demo'}", "'{box}-demo', grants: [{src: 'group:family', udp_ports: [443]}]}"),
                              'a connector grant reaches only its own VM, on TCP ports')):
            stderr = io.StringIO()
            with self.subTest(message=message), redirect_stderr(stderr), self.assertRaises(SystemExit):
                compiled(bad)
            self.assertIn(message, stderr.getvalue())

    def test_a_connector_flow_needs_the_capability_of_each_box(self):
        # A Cloudflare Tunnel connector: the flow to the edge needs edge-tunnel-ingress on the box.
        text = MANIFEST + ('    - {id: tunnel, type: wan_egress, required: true, from_zone: dmz, requires_capability: edge-ingress, '
                           'tcp_ports: [7844], udp_ports: [7844], rationale: Tunnel.}\n'
                           '  compute:\n    - {id: demo, type: app_vm, zone: dmz, privilege: none, lifecycle: disposable, '
                           'memory_mb: 512, image: {packages: [darkhttpd, cloudflared@testing], service: demo}}\n'
                           "  tailnet:\n    - {id: node, required: true, hostname_pattern: '{box}-demo'}\n")
        entry = {'enabled': True, 'source': self.source('a' * 40), 'placement': {'active_master': self.box}, 'resources': {},
                 'app_vms': {'demo': {self.box: {'vm_ipv4_address': '192.168.200.60'}}}}
        # The confirmation names the package without security support.
        self.assertIn('VM demo: Alpine packages without security support, from Alpine edge/testing: cloudflared',
                      change.capabilities(instance.connector_manifest('demo', text, 'a' * 40)))
        for bad in ('cloudflared@edge', 'cloudflared@testing@testing'):
            with self.subTest(package=bad), self.assertRaises(Exception):
                instance.connector_manifest('demo', text.replace('cloudflared@testing', bad), 'a' * 40)
        def compiled(capabilities):
            registry = {'registry': {'schema_version': 1, 'apps': {'demo': entry},
                                     'boxes': {self.box: {'access': {'available_capabilities': capabilities,
                                                                     'enabled_capabilities': capabilities}}}},
                        'registry_path': 'x', 'registry_sha512': '0' * 128}
            with patch.object(connector, 'copy_text', return_value=text):
                return platform_resource_compiler.compile_registry(Path('x'), [], repo_root=REPO_ROOT, registry_input=registry)
        self.assertEqual(compiled(['overlay', 'edge-ingress'])['app_vm_specs'][0]['image']['packages'], ['darkhttpd', 'cloudflared@testing'])
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            compiled(['overlay'])
        self.assertIn('resource tunnel requires enabled capability edge-ingress on placement box ' + self.box, stderr.getvalue())

    def test_an_operation_is_compiled_for_its_vm_and_opens_only_the_controller_port(self):
        image = ('image: {packages: [darkhttpd], service: demo, operations: '
                 '[{id: tunnel-token, input: secret, max_bytes: 4096, rationale: Set the token.}, '
                 '{id: republish, input: none, rationale: Publish again.}]}')
        text = MANIFEST + ('  compute:\n    - {id: demo, type: app_vm, zone: dmz, privilege: none, lifecycle: disposable, '
                           'memory_mb: 512, ' + image + '}\n'
                           "  tailnet:\n    - {id: node, required: true, hostname_pattern: '{box}-demo'}\n")
        lines = change.capabilities(instance.connector_manifest('demo', text, 'a' * 40))
        self.assertIn('VM demo: the operation tunnel-token (kk app demo tunnel-token) sends a secret of at most 4096 '
                      'bytes from the family admin to the VM; the controllers reach it on TCP 7700 through the Tailnet', lines)
        self.assertIn('VM demo: the operation republish (kk app demo republish) sends no input to the VM; '
                      'the controllers reach it on TCP 7700 through the Tailnet', lines)
        # A secret needs its size; an operation without input has none.
        for bad in ('{id: x, input: secret, rationale: R.}', '{id: x, input: none, max_bytes: 1, rationale: R.}',
                    '{id: x, input: file, rationale: R.}', '{id: x, input: secret, max_bytes: 65537, rationale: R.}'):
            with self.subTest(operation=bad), self.assertRaisesRegex(instance.InstanceError, 'refuses'):
                instance.connector_manifest('demo', text.replace('{id: republish, input: none, rationale: Publish again.}', bad),
                                            'a' * 40)
        entry = {'enabled': True, 'source': self.source('a' * 40), 'placement': {'active_master': self.box}, 'resources': {},
                 'app_vms': {'demo': {self.box: {'vm_ipv4_address': '192.168.200.60'}}}}
        def compiled(manifest):
            registry = {'registry': {'schema_version': 1, 'apps': {'demo': entry}, 'boxes': {}},
                        'registry_path': 'x', 'registry_sha512': '0' * 128}
            with patch.object(connector, 'copy_text', return_value=manifest):
                return platform_resource_compiler.compile_registry(Path('x'), [], repo_root=REPO_ROOT, registry_input=registry)
        spec = compiled(text)['app_vm_specs'][0]
        self.assertEqual([operation['id'] for operation in spec['image']['operations']], ['tunnel-token', 'republish'])
        # The health check of the VM has no input to give.
        health = text.replace('{id: republish, input: none', '{id: health, input: none')
        self.assertEqual([operation['id'] for operation in compiled(health)['app_vm_specs'][0]['image']['operations']], ['tunnel-token', 'health'])
        own = text.replace("hostname_pattern: '{box}-demo'}", "hostname_pattern: '{box}-demo', grants: [{src: self, tcp_ports: [8730]}]}")
        self.assertEqual(compiled(own)['tailnet_resources'][0]['grants'], [{'src': 'self', 'tcp_ports': [8730]}])
        self.assertIn('Tailnet machine {box}-demo: access from the VMs of this application on the other boxes to {box}-demo, TCP 8730',
                      change.capabilities(instance.connector_manifest('demo', own, 'a' * 40)))
        refused = {'a health check with an input': (text.replace('id: tunnel-token', 'id: health'), 'runs the operation health without an input'),
                   'the operation port between the VMs': (own.replace('[8730]', '[7700]'), 'only the controllers reach it'),
                   'another application': (own.replace('src: self', 'src: tag:app-other'), 'a connector grant comes only from'),
                   'the same id twice': (text.replace('id: republish', 'id: tunnel-token'), 'each operation needs its own id'),
                   'a group grant on the port': (text.replace("hostname_pattern: '{box}-demo'}",
                                                              "hostname_pattern: '{box}-demo', grants: [{src: group:family, "
                                                              "tcp_ports: [7700]}]}"), 'only the controllers reach it')}
        for case, (manifest, message) in refused.items():
            stderr = io.StringIO()
            with self.subTest(case=case), redirect_stderr(stderr), self.assertRaises(SystemExit):
                compiled(manifest)
            self.assertIn(message, stderr.getvalue())

    def test_a_connector_never_falls_back_to_the_in_tree_manifest(self):
        value = {'apps': {'exit-node': {'source': self.source('a' * 40)}}}
        known, faults = instance.catalog(value)
        self.assertNotIn('exit-node', known)
        self.assertIn('platform-instance sync', faults['exit-node'])

    def test_a_foreign_app_name_and_an_unknown_field_are_refused(self):
        for text, message in ((MANIFEST.replace('app: demo', 'app: other'), 'is for the application'),
                              (MANIFEST + 'owner: smith\n', 'refuses')):
            with self.subTest(message=message), self.assertRaisesRegex(instance.InstanceError, message):
                change.prepare(self.request('add', self.release(manifest=text)), self.live)

    def test_the_platform_derives_the_tag_and_a_connector_cannot_name_one(self):
        def manifest(tag=''):
            return (MANIFEST + "  compute:\n    - {id: vm, type: app_vm, hostname_suffix: demo, zone: dmz}\n"
                    "  tailnet:\n    - {id: node, hostname_pattern: '{box}-demo'" + tag + '}\n')
        value = instance.connector_manifest('demo', manifest(), 'a' * 40)['resources']
        self.assertEqual((value['compute'][0]['tailnet_tag_default'], value['tailnet'][0]['tag']), ('tag:app-demo',) * 2)
        self.assertIn('Tailnet machine {box}-demo with tag:app-demo', '\n'.join(change.capabilities({'resources': value})))
        for tag in ('tag:app-demo', 'tag:nextcloud'):
            with self.subTest(tag=tag), self.assertRaisesRegex(instance.InstanceError, 'derives tag:app-demo'):
                instance.connector_manifest('demo', manifest(", tag: '" + tag + "'"), 'a' * 40)

    SHORT = """schema_version: 1
app: demo
placement_mode: single_box
features:
  - {id: door, type: boolean, resource_bindings: {"true": [web-door]}}
resources:
  compute:
    - {id: vm, type: app_vm, hostname_suffix: web, zone: dmz, memory_mb: 512, image: {packages: [darkhttpd], service: demo}}
  network:
    - {id: source, type: wan_egress, tcp_ports: [8443], rationale: Updates.}
  tailnet:
    - {id: web-door, grants: [{src: group:family, tcp_ports: [80]}]}
"""

    def compile_short(self, text, resources=None):
        entry = {'enabled': True, 'source': self.source('a' * 40), 'placement': {'active_master': self.box}, 'resources': resources or {},
                 'app_vms': {'vm': {self.box: {'vm_ipv4_address': '192.168.200.60'}}}}
        registry = {'registry': {'schema_version': 1, 'apps': {'demo': entry}, 'boxes': {}}, 'registry_path': 'x', 'registry_sha512': '0' * 128}
        with patch.object(connector, 'copy_text', return_value=text):
            return platform_resource_compiler.compile_registry(Path('x'), [], repo_root=REPO_ROOT, registry_input=registry)

    def test_the_platform_completes_a_short_manifest_from_its_vm(self):
        compiled = self.compile_short(self.SHORT)
        rules = sorted((c['resource'], c['normalized']['source'], c['normalized']['protocol'], c['normalized']['ports'])
                       for c in compiled['app_resource_claims'])
        # Without `required`, a resource is active. The Platform adds the flow of Tailscale: no manifest names it.
        self.assertEqual(rules, [('source', '192.168.200.60', 'tcp', [8443]), ('tailscale', '192.168.200.60', 'tcp', [443]),
                                 ('tailscale', '192.168.200.60', 'udp', [3478, 41641]),
                                 ('tailscale', 'fd09:bc4e:6b1a:200::60', 'udp', [3478, '41641-41651'])])
        for claim in compiled['app_resource_claims']:
            if ':' not in claim['normalized']['source']:
                self.assertIn('192.168.0.0/16', claim['normalized']['destination_exclusions'])
        # Over IPv6 the VM reaches only the Tailscale ports of public addresses, from its own port: doc/architecture.md#connector-ipv6.
        ipv6 = next(c['content'] for c in compiled['app_resource_claims'] if ':' in c['normalized']['source'])
        self.assertIn(' ip6 saddr fd09:bc4e:6b1a:200::60 ip6 daddr 2000::/3 udp sport 42060 '
                      'udp dport { 3478, 41641-41651 } accept comment ', ipv6)
        guest = compiled['app_vm_specs'][0]
        self.assertEqual((guest['vm_ipv6_address'], guest['tailscale_port']), ('fd09:bc4e:6b1a:200::60', 42060))
        self.assertTrue(guest['guest_spec']['network_interfaces'].endswith(
            'iface eth0 inet6 static\n    address fd09:bc4e:6b1a:200::60/64\n    gateway fd09:bc4e:6b1a:200::1\n'))
        # A resource that a feature binds is optional.
        self.assertEqual(compiled['tailnet_resources'], [])
        opened = self.compile_short(self.SHORT, {'web-door': True})['tailnet_resources']
        self.assertEqual([(r['hostname'], r['tag']) for r in opened], [(self.box + '-web', 'tag:app-demo')])
        lines = change.capabilities(instance.connector_manifest('demo', self.SHORT, 'a' * 40))
        self.assertEqual(lines[:2], ['VM vm in the zone dmz: 512 MiB memory, default CPUs, 4G disk',
                                     'VM vm connects to Tailscale, TCP 443, UDP 3478 41641, and over IPv6 only to UDP ports of Tailscale, as each connector VM'])
        self.assertIn('Network source: the VM connects to the Internet, TCP 8443', lines)
        self.assertIn('Tailnet machine {box}-web with tag:app-demo', lines)
        self.assertIn('web-door is optional; a feature enables it', lines)

    def test_the_vms_of_one_application_reach_each_other_over_ipv6(self):
        # The copy between two boxes: each VM may also send to the Tailscale port of the other one.
        vms = [{'node': box, 'resource': 'vm', 'zone': 'dmz', 'vm_ipv4_address': '192.168.200.%d' % number, 'tailscale_port': 42000 + number,
                'vm_ipv6_address': 'fd09:bc4e:6b1a:200::%d' % number} for box, number in (('boxa', 2), ('boxb', 6))]
        rules = []
        topology = platform_resource_compiler.model.load_topology(repo_root=REPO_ROOT)
        platform_resource_compiler._compile_tailscale('demo', 'boxa', vms[0], vms, rules, topology)
        ipv6 = [rule for rule in rules if ':' in rule['source']]
        self.assertEqual([(rule['source_port'], rule['ports']) for rule in ipv6], [(42002, [3478, '41641-41651', 42006])])

    def test_a_manifest_cannot_contradict_its_vm(self):
        accepted = self.SHORT.replace('type: wan_egress,', 'type: wan_egress, from_zone: dmz, required: true,').replace(
            '{id: web-door,', "{id: web-door, required: false, hostname_pattern: '{box}-web',")
        self.assertEqual(self.compile_short(accepted)['app_resource_claims'], self.compile_short(self.SHORT)['app_resource_claims'])
        second = '    - {id: other, type: app_vm, zone: dmz}\n  network:'
        for old, new, message in (
                ('type: wan_egress,', 'type: wan_egress, from_zone: bak,', 'source has the from_zone bak, and the VM vm has dmz'),
                ('{id: web-door,', "{id: web-door, hostname_pattern: '{box}-other',", 'web-door has the hostname_pattern {box}-other, and the VM vm has {box}-web'),
                ('{id: web-door,', '{id: web-door, required: true,', 'a feature binds web-door, so it cannot be required'),
                ('  network:', second, 'has the VMs vm, other; a connector has one app_vm')):
            with self.subTest(new=new), self.assertRaises(instance.InstanceError) as caught:
                instance.connector_manifest('demo', self.SHORT.replace(old, new, 1), 'a' * 40)
            self.assertIn(message, str(caught.exception))

    def test_the_report_repeats_no_claim_of_the_maintainer_about_accounts(self):
        # `privilege` is free text without effect: the family admin must not read it as a fact.
        text = self.SHORT.replace('zone: dmz,', 'zone: dmz, privilege: unprivileged_daemons, lifecycle: disposable,')
        self.assertNotIn('unprivileged', '\n'.join(change.capabilities(instance.connector_manifest('demo', text, 'a' * 40))))

    def test_one_free_address_on_two_boxes_is_no_conflict(self):
        text = self.SHORT.replace('single_box', 'multi_box')
        entry = {'enabled': True, 'source': self.source('a' * 40), 'placement': {'boxes': ['boxa', 'boxb']}, 'resources': {},
                 'app_vms': {'vm': {box: {'vm_ipv4_address': '192.168.200.2'} for box in ('boxa', 'boxb')}}}
        registry = {'registry': {'schema_version': 1, 'apps': {'demo': entry}, 'boxes': {}}, 'registry_path': 'x', 'registry_sha512': '0' * 128}
        with patch.object(connector, 'copy_text', return_value=text):
            compiled = platform_resource_compiler.compile_registry(Path('x'), [], repo_root=REPO_ROOT, registry_input=registry)
        self.assertEqual([spec['node'] for spec in compiled['app_vm_specs']], ['boxa', 'boxb'])
        self.assertEqual(len({spec['guest_spec']['vifs'][0]['mac'] for spec in compiled['app_vm_specs']}), 2)

    def test_one_connector_has_several_installations_that_share_no_name(self):
        text = MANIFEST + ('  compute:\n    - {id: demo, type: app_vm, hostname_suffix: web, zone: dmz, privilege: none, '
                           'lifecycle: disposable, memory_mb: 512, image: {packages: [darkhttpd], service: demo}}\n'
                           "  tailnet:\n    - {id: node, required: true, hostname_pattern: '{box}-web'}\n"
                           'datasets:\n  - {id: site, type: durable_user_data, vm: demo, size: 1G, rationale: The site.}\n')
        entry = {'enabled': True, 'source': self.source('a' * 40), 'placement': {'active_master': self.box}, 'resources': {}}
        apps = {name: dict(entry, app_vms={'demo': {self.box: {'vm_ipv4_address': address}}})
                for name, address in (('demo', '192.168.200.60'), ('demo-shop', '192.168.200.61'))}
        registry = {'registry': {'schema_version': 1, 'apps': apps, 'boxes': {}}, 'registry_path': 'x', 'registry_sha512': '0' * 128}
        with patch.object(connector, 'copy_text', return_value=text):
            compiled = platform_resource_compiler.compile_registry(Path('x'), [], repo_root=REPO_ROOT, registry_input=registry)
        first, second = sorted(compiled['app_vm_specs'], key=lambda spec: spec['app'])
        self.assertEqual((second['app'], second['node_hostname'], second['tailnet_tag'], second['guest_spec']['guest_name']),
                         ('demo-shop', self.box + '-webshop', 'tag:app-demo-shop', 'webshop'))
        self.assertEqual(first['node_hostname'], self.box + '-web')
        for value in (lambda spec: spec['data']['lv'], lambda spec: spec['guest_spec']['installed']['required_lvs'][0],
                      lambda spec: spec['guest_spec']['vifs'][0]['mac'], lambda spec: spec['guest_spec']['config_path']):
            self.assertNotEqual(value(first), value(second))
        self.assertEqual({item['hostname'] for item in compiled['tailnet_resources']}, {self.box + '-web', self.box + '-webshop'})
        for name in ('demoshop', 'demo-', 'demo-a-b', 'demo-' + 'x' * 17, 'other-shop', 'shop'):
            with self.subTest(name=name), self.assertRaisesRegex(instance.InstanceError, "or 'demo-LABEL'"):
                instance.connector_manifest(name, text, 'a' * 40)

    def test_sync_gets_the_copies_before_it_moves_the_checkout(self):
        request = self.request('add', self.release())
        self.run_change(request)
        published = git(self.origin, 'rev-parse', 'main')
        git(self.live, 'reset', '-q', '--hard', 'HEAD~1'); previous = git(self.live, 'rev-parse', 'HEAD')
        with patch.object(connector, 'COPIES', self.root / 'second'):
            self.upstream.rename(self.root / 'offline')
            with self.assertRaisesRegex(connector.ConnectorError, 'application demo: fetch'):
                change.require_published(self.live)
            self.assertEqual(git(self.live, 'rev-parse', 'HEAD'), previous)
            (self.root / 'offline').rename(self.upstream)
            change.require_published(self.live)
            self.assertEqual(git(self.live, 'rev-parse', 'HEAD'), published)
            self.assertTrue(instance.check(self.live)['valid'])

    def test_every_instance_move_on_a_controller_gets_the_copies_first(self):
        # A plain pull or merge would move the checkout onto connectors that have no copy.
        tool = (REPO_ROOT / 'ansible/bin/platform-instance').read_text()
        self.assertNotIn("'pull'", tool)
        self.assertEqual(tool.count('connector_change.require_published(source.INSTANCE)'), 1)
        self.assertEqual(tool.count('connector_change.advance(source.INSTANCE'), 1)

    def test_no_command_moves_the_instance_while_an_update_holds_the_lock(self):
        # An update freezes one Instance commit for the new root of a controller; a later move would be lost.
        import importlib.util
        from importlib.machinery import SourceFileLoader
        import platform_maintenance
        def tool(name):
            loader = SourceFileLoader(name.replace('-', '_'), str(REPO_ROOT / 'ansible/bin' / name))
            module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(module)
            return module
        busy = platform_source.SourceError('another operation holds the installation lock: PID 7: vm-image-update worker')
        moves = (('platform-instance', ['sync']), ('platform-instance', ['update-time', '04:30']),
                 ('platform-connector', ['inspect']), ('platform-connector', ['publish', '--approval', 'd' * 128]))
        for name, argv in moves:
            module, err = tool(name), io.StringIO()
            with self.subTest(argv=argv), patch.object(platform_maintenance, 'operation_lock', side_effect=busy), \
                    patch.object(platform_source, 'require_controller', return_value={'box': 'boxb', 'platform_owner': 'boxb'}), \
                    patch.object(platform_source, 'require_platform'), patch.object(module.os, 'geteuid', return_value=1002), \
                    patch.object(platform_source, 'command', side_effect=AssertionError('the checkout was used')), \
                    patch.object(change, 'git', side_effect=AssertionError('the checkout was used')), \
                    patch.object(module.sys, 'stdin', io.StringIO('{}')), redirect_stderr(err):
                self.assertEqual(module.main(argv), 1)
                self.assertIn('PID 7: vm-image-update worker', err.getvalue())

    def test_manifest_text_cannot_add_a_line_or_a_terminal_code(self):
        manifest = {'resources': {}, 'datasets': [{'id': 'x', 'rationale': 'ok\n\x1b[2K- No capability'}]}
        self.assertEqual(change.capabilities(manifest), ['Stores user data x: ok??[2K- No capability'])

    def test_every_schema_network_type_has_a_description(self):
        kinds = [name[8:] for name in json.loads((REPO_ROOT / instance.MANIFEST_SCHEMA).read_text())['$defs'] if name.startswith('network-')]
        self.assertGreater(len(kinds), 5)
        for kind in kinds:
            self.assertTrue(change.capabilities({'resources': {'network': [{'id': 'x', 'type': kind}]}}))


class RunnerSourceTests(Case):
    """kk air source: the Instance pins the runner setup like a connector source (doc/airunner.md#runner-source)."""
    def setUp(self):
        super().setUp()
        self.published_instance()
        patcher = patch.object(connector, 'RUNNER_COPIES', self.root / 'air'); patcher.start(); self.addCleanup(patcher.stop)

    def pin(self, request):
        report = air_source.prepare(request, self.live)[0]
        return report, air_source.publish(request, self.live, report['approval'])

    def test_each_pin_is_confirmed_published_and_copied(self):
        first = self.release()
        report, result = self.pin({'commit': first, 'repository': URL, 'maintainer-key': self.keys['maintainer']})
        self.assertEqual((report['before'], report['confirm'], report['changed'], report['new_key']), (None, True, True, True))
        self.assertEqual(self.document()['airunner-source'], self.source(first))
        self.assertEqual(git(self.origin, 'rev-parse', 'main'), result['commit'])
        self.assertTrue(connector.runner_copy_path(self.source(first)).is_dir())
        self.assertTrue(instance.check(self.live)['valid'], instance.check(self.live))
        # The next pin keeps the repository and the key; the operator confirms it again.
        second = self.release()
        report, _ = self.pin({'commit': second})
        self.assertEqual((report['source'], report['confirm'], report['new_key']), (self.source(second), True, False))
        self.assertEqual(self.document()['airunner-source'], self.source(second))
        # The same pin changes nothing.
        head = git(self.origin, 'rev-parse', 'main')
        report, result = self.pin({'commit': second})
        self.assertEqual((report['changed'], result['commit'], git(self.origin, 'rev-parse', 'main')), (False, head, head))

    def test_a_refused_pin_publishes_nothing(self):
        head = git(self.origin, 'rev-parse', 'main')
        signed = self.release()
        for request, error, message in (
                ({'commit': signed}, air_source.ChangeError, 'the first runner source needs its repository'),
                ({'commit': signed, 'repository': URL, 'boxes': []}, air_source.ChangeError, 'has a commit'),
                ({'commit': 'main', 'repository': URL}, connector.ConnectorError, 'full commit ID'),
                ({'commit': self.release('other'), 'repository': URL, 'maintainer-key': self.keys['maintainer']},
                 connector.ConnectorError, 'no valid signature'),
                # Without a key, only a development deployment accepts the commit.
                ({'commit': signed, 'repository': URL}, connector.ConnectorError, 'needs a development deployment')):
            with self.subTest(request=request), self.assertRaisesRegex(error, message):
                air_source.prepare(request, self.live)
        request = {'commit': signed, 'repository': URL, 'maintainer-key': self.keys['maintainer']}
        with self.assertRaisesRegex(air_source.ChangeError, 'changed after the confirmation'):
            air_source.publish(request, self.live, 'f' * 128)
        self.assertEqual(git(self.origin, 'rev-parse', 'main'), head)
        self.assertNotIn('airunner-source', self.document())
        self.assertFalse((self.root / 'air').exists())

    def test_a_controller_makes_the_runner_copy_before_it_uses_the_instance(self):
        source = self.source(self.release())
        connector.ensure_all({'airunner-source': source})
        self.assertTrue(connector.runner_copy_path(source).is_dir())
        with self.assertRaisesRegex(connector.ConnectorError, '^airunner-source: .*no valid signature'):
            connector.ensure_all({'airunner-source': self.source(self.release('other'))})



    def runner_release(self, files, extra=None):
        """A runner commit with air.json naming FILES {target: (source, mode)}."""
        for target, (path, _mode) in files.items():
            (self.upstream / path).parent.mkdir(parents=True, exist_ok=True)
            (self.upstream / path).write_text('# ' + target + '\n')
        value = extra if extra is not None else {'schema_version': 1, 'files': {
            t: {'source': path, 'mode': mode} for t, (path, mode) in files.items()}}
        (self.upstream / 'air.json').write_text(json.dumps(value))
        commit = self.release()
        connector.ensure_runner(self.source(commit))
        return self.source(commit)

    def test_the_image_takes_the_runner_files_from_the_pinned_copy_and_keeps_the_base_files(self):
        import vm_template_inputs as inputs
        source = self.runner_release({'etc/motd': ('root/motd', '0644'),
                                      'usr/local/bin/klokast-air-workspace': ('lib/air_workspace.py', '0755')})
        files = inputs.air_root_files(REPO_ROOT, source)
        self.assertEqual(files['etc/motd'], {'content': '# etc/motd\n', 'mode': 0o644})
        self.assertEqual(files['usr/local/bin/klokast-air-workspace']['mode'], 0o755)
        # The base keeps the SSH client policy and the update command.
        self.assertEqual(sorted(set(files) - {'etc/motd', 'usr/local/bin/klokast-air-workspace'}), sorted(inputs.AIR_BASE_FILES))
        self.assertEqual(files['usr/local/bin/air-update']['content'], (REPO_ROOT / 'ansible/bin/air-update').read_text())

    def test_the_image_refuses_a_runner_file_outside_its_targets_and_modes(self):
        import vm_template_inputs as inputs
        for files, message in (({'etc/ssh/ssh_config.d/10-klokast-crypto.conf': ('x', '0644')}, 'is not allowed'),
                               ({'usr/local/bin/air-update': ('x', '0755')}, 'is not allowed'),
                               ({'etc/doas.d/agent.conf': ('x', '0644')}, 'is not allowed'),
                               ({'etc/bash/../doas.conf': ('x', '0644')}, 'is not allowed'),
                               ({'etc/motd': ('x', '4755')}, 'mode 0644 or 0755'),
                               ({'etc/motd': ('x', '0600')}, 'mode 0644 or 0755')):
            with self.subTest(files=files), self.assertRaisesRegex(inputs.UpdateError, message):
                inputs.air_root_files(REPO_ROOT, self.runner_release(files))
        source = self.runner_release({'etc/motd': ('root/motd', '0644')}, extra={'schema_version': 2, 'files': {}})
        with self.assertRaisesRegex(inputs.UpdateError, 'schema_version'):
            inputs.air_root_files(REPO_ROOT, source)
        # The build never downloads: without the controller copy it names the sync.
        source = self.runner_release({'etc/motd': ('root/motd', '0644')})
        import shutil
        shutil.rmtree(connector.runner_copy_path(source))
        with self.assertRaisesRegex(inputs.UpdateError, 'no copy of runner commit .* platform-instance sync fetches it'):
            inputs.air_root_files(REPO_ROOT, source)

class ClientTests(unittest.TestCase):
    REPORT = {'request': {'action': 'add', 'name': 'demo'}, 'source': {'repository': URL, 'commit': 'a' * 40},
              'new_key': True, 'key_fingerprint': 'SHA512:x', 'placement': {'mode': 'multi-box', 'boxes': ['boxa', 'boxb']},
              'added': ['Network web'], 'removed': [], 'data': [], 'desired_state': 'present', 'confirm': True, 'approval': 'd' * 128}

    JOB = {'operation': 'e' * 24, 'app': 'demo', 'box': 'boxa', 'state': 'starting', 'step': 'router rules', 'log': '/x/job.log'}

    def run_client(self, answer, terminal=True, ends=None, action='add', busy=()):
        calls = []
        states = list(ends or [dict(self.JOB, state='running', step='VM build'), dict(self.JOB, state='complete', step='VM build')])
        def remote(user, host, argv, **options):
            calls.append((host, argv[0].rsplit('/', 1)[1], *argv[1:]))
            if argv[1] == 'sync' and (host, len(calls)) in busy:
                raise RuntimeError(host + ': another operation holds the installation lock')
            return {'inspect': self.REPORT, 'sync': {}, 'network': {'result': 'success'}, 'apply': self.JOB,
                    'publish': {'changed': True, 'commit': 'c' * 40, 'vm_boxes': [] if action == 'remove' else ['boxa'],
                                'previous_boxes': ['boxa'], 'implementation': 'f' * 40},
                    'status': states.pop(0) if argv[1] == 'status' else None}[argv[1]]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(kk.client, 'authority', return_value={'platform_owner': 'boxb'}), \
                patch.object(kk.client, 'declared_controllers', return_value=['boxa', 'boxb']), \
                patch.object(kk.client, 'remote', side_effect=remote), patch.object(kk.sys.stdin, 'isatty', return_value=terminal), \
                patch.object(kk.time, 'sleep'), \
                patch('builtins.input', return_value=answer), redirect_stdout(out), redirect_stderr(err):
            code = kk.main(['--instance', 'x', 'remove', 'demo'] if action == 'remove' else
                           ['--instance', 'x', 'add', 'demo', '--repository', URL, '--commit', 'a' * 40, '--box', 'boxa'])
        return code, out.getvalue() + err.getvalue(), calls

    def test_only_a_confirmed_report_is_published_and_the_other_controllers_follow(self):
        inspect = ('boxb-ops', 'platform-connector', 'inspect')
        code, text, calls = self.run_client('y')
        # Before the publication, each controller proves that it can take the next Instance.
        # After the publication and the sync: the Tailnet policy, then the job on the owner of the box with the VM.
        self.assertEqual((code, calls), (0, [inspect, ('boxa-ops', 'platform-instance', 'sync'), ('boxb-ops', 'platform-instance', 'sync'),
                                             ('boxb-ops', 'platform-connector', 'publish', '--approval', 'd' * 128),
                                             ('boxa-ops', 'platform-instance', 'sync'), ('boxb-ops', 'platform-apply', 'network', '--json'),
                                             ('boxa-ops', 'platform-connector-vm', 'apply', '--app', 'demo', '--box', 'boxa', '--commit', 'f' * 40),
                                             ('boxa-ops', 'platform-connector-vm', 'status', '--operation', 'e' * 24),
                                             ('boxa-ops', 'platform-connector-vm', 'status', '--operation', 'e' * 24)]))
        self.assertIn('Network web', text)
        self.assertIn('Placement: multi-box on boxa, boxb', text)
        self.assertIn('boxa-ops: VM build', text)
        self.assertIn('its Tailnet identity is connected', text)
        failed = dict(self.JOB, state='failed', step='VM build', error='the step stopped with exit status 1',
                      log_tail=['platform-resources: the native reason'])
        code, text, _ = self.run_client('y', ends=[failed])
        self.assertEqual(code, 2)
        self.assertIn('| platform-resources: the native reason', text)
        self.assertIn('the apply job ' + 'e' * 24 + ' is failed in the step VM build: the step stopped with exit status 1', text)
        self.assertEqual(self.run_client('')[::2], (1, [inspect]))
        code, text, calls = self.run_client('y', terminal=False)
        self.assertEqual((code, calls), (2, [inspect])); self.assertIn('needs a confirmation', text)

    def test_the_question_of_a_new_application_names_whom_to_trust(self):
        with patch.object(kk.sys.stdin, 'isatty', return_value=True), patch('builtins.input', return_value='') as asked:
            self.assertFalse(kk.confirm(*kk.QUESTIONS['add']))
        asked.assert_called_once_with(
            'You are installing a new application into your Klokast deployment.\n'
            'Check above the capabilities requested by this application.\n'
            'Do you want to continue with the installation? [y/N]\n'
            'Only select "yes" if you trust the authors of this Klokast connector, '
            'and of the upstream codebase for the new application.\n')

    def test_a_controller_that_updates_stops_the_change_before_the_publication(self):
        # 2026-12-24: kk synced the old root of k001-ops during its replacement, and the new root had the older Instance.
        for host, call in (('boxa-ops', 2), ('boxb-ops', 3)):
            code, text, calls = self.run_client('y', busy={(host, call)})
            with self.subTest(host=host):
                self.assertEqual(code, 2)
                self.assertNotIn('publish', [c[2] for c in calls])
                self.assertIn(host + ' cannot take a new Instance now: ' + host + ': another operation holds the installation lock. '
                              'Nothing was published', text)
        # An update that starts after the check: the publication is named, and nothing is applied.
        code, text, calls = self.run_client('y', busy={('boxa-ops', 5)})
        self.assertEqual((code, calls[-1][:3]), (2, ('boxa-ops', 'platform-instance', 'sync')))
        self.assertIn('boxa-ops still uses the previous Instance: ', text)
        self.assertNotIn('boxa-ops uses the published Instance', text)
        self.assertIn('Nothing was applied', text)

    def test_a_removal_retires_before_the_policy_changes(self):
        report = dict(self.REPORT, request={'action': 'remove', 'name': 'demo'}, desired_state='undeclared')
        done = dict(self.JOB, action='remove', state='complete', step='router rules')
        with patch.object(self, 'REPORT', report):
            code, text, calls = self.run_client('y', ends=[done], action='remove')
        self.assertEqual(code, 0, text)
        self.assertEqual(calls[5:], [('boxa-ops', 'platform-connector-vm', 'apply', '--app', 'demo', '--box', 'boxa', '--commit', 'f' * 40, '--remove'),
                                     ('boxa-ops', 'platform-connector-vm', 'status', '--operation', 'e' * 24),
                                     ('boxb-ops', 'platform-apply', 'network', '--json')])
        self.assertIn('the VMs and the router rules of demo are removed', text)

    def test_kk_air_source_publishes_only_a_confirmed_pin(self):
        import air
        report = {'source': {'repository': URL, 'commit': 'b' * 40}, 'before': {'repository': URL, 'commit': 'a' * 40},
                  'new_key': False, 'key_fingerprint': 'SHA512:x', 'changed': True, 'confirm': True, 'approval': 'd' * 128}
        def run(answer):
            calls = []
            def remote(user, host, argv, **options):
                calls.append((host, argv[0].rsplit('/', 1)[1], *argv[1:]))
                return {'runner-inspect': report, 'sync': {}, 'runner-publish': {'changed': True, 'commit': 'c' * 40}}[argv[1]]
            out = io.StringIO()
            with patch.object(kk.client, 'authority', return_value={'platform_owner': 'boxb'}), \
                    patch.object(kk.client, 'declared_controllers', return_value=['boxa', 'boxb']), \
                    patch.object(kk.client, 'remote', side_effect=remote), patch.object(kk.sys.stdin, 'isatty', return_value=True), \
                    patch('builtins.input', return_value=answer), redirect_stdout(out), redirect_stderr(out):
                code = air.main(['--instance', 'x', 'source', '--commit', 'b' * 40])
            return code, out.getvalue(), calls
        inspect = ('boxb-ops', 'platform-connector', 'runner-inspect')
        code, text, calls = run('y')
        self.assertEqual((code, calls), (0, [inspect, ('boxa-ops', 'platform-instance', 'sync'), ('boxb-ops', 'platform-instance', 'sync'),
                                             ('boxb-ops', 'platform-connector', 'runner-publish', '--approval', 'd' * 128),
                                             ('boxa-ops', 'platform-instance', 'sync')]), text)
        self.assertIn('Commit: ' + 'b' * 40 + ' (now ' + 'a' * 40 + ')', text)
        self.assertEqual(run('')[::2], (1, [inspect]))
        for argv in (['--instance', 'x', 'source', '--box', 'boxa', '--commit', 'b' * 40], ['--instance', 'x', '--commit', 'b' * 40]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                air.main(argv)

    def test_a_key_file_loses_its_comment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'k.pub'; path.write_text('ecdsa-sha2-nistp384 AAAA me@example.test\n')
            self.assertEqual(kk.key_text(str(path)), 'ecdsa-sha2-nistp384 AAAA')


if __name__ == '__main__':
    unittest.main()
