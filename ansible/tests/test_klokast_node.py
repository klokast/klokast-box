"""The Nextcloud v2 node runner: desired bundle checks, pod rendering, handlers and status."""
import contextlib
import copy
import hashlib
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / 'apps/nextcloud-v2/node/klokast-node'
BUNDLE = {
    'schema_version': 1, 'app': 'nextcloud-v2', 'operation': 'install', 'target_box': 'boxa',
    'target_role': 'backend', 'site_role': 'active',
    'placement': {'active_master': 'boxa', 'passive_backup': 'boxb'}, 'resource_grant_sha512': 'abc',
    'runtime': {'pod_name': 'nextcloud-v2', 'podman_user': 'neo', 'backend_http_bind': '192.168.100.10',
                'backend_http_port': 8080},
    'images': {
        'upstream_images': {'postgres': {'canonical': 'docker.io/library/postgres', 'digest': 'sha256:111'},
                            'redis': {'canonical': 'docker.io/library/redis', 'digest': 'sha256:222'}},
        'built_images': {'nextcloud-v2-app': {'image': 'localhost/app', 'digest': 'sha256:333'},
                         'nextcloud-v2-web': {'image': 'localhost/web', 'digest': 'sha256:444'},
                         'nextcloud-v2-dmz-proxy': {'image': 'localhost/proxy', 'digest': 'sha256:555'}}}}
# The SHA-512 of each pod that the earlier Go runner rendered from BUNDLE.
RENDERED = {'backend': '52e1a33a63a74d3558a66ad43e308e1a38300046017d970b2c1d9dafda58ee33'
                        '9ff5543bf3f2140031cc781836776d7bee71feb0834d2d1836b8eada5bcc9abb',
            'dmz': '12cf297c497bdcb4bc3fcbf0c4581cf404bfc01b66e1491b75b7b930d982a39e'
                    'c0c2d6fb3824295591edb4e2f391e1cac047bc831981bb4f87b12c2a026f07c5'}


def load():
    loader = SourceFileLoader('klokast_node', str(SOURCE))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader('klokast_node', loader))
    loader.exec_module(module)
    return module


def bundle(**changes):
    value = copy.deepcopy(BUNDLE)
    value.update(changes)
    return json.dumps(value).encode()


class NodeTests(unittest.TestCase):
    def setUp(self):
        self.node = load()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.node.ROOT = self.root
        self.paths = self.node.paths()

    def handler(self, command, body):
        self.node.atomic_write(self.paths['handlers'] / command, ('#!/bin/sh\n' + body + '\n').encode(), 0o750)

    def run_node(self, *arguments):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            return self.node.main(list(arguments)), stderr.getvalue()

    def status(self):
        return json.loads(self.paths['status'].read_text())

    def test_desired_bundle_validation(self):
        self.assertEqual(self.node.parse(bundle())['site_role'], 'active')
        for field, invalid in {'app': 'other', 'schema_version': 2, 'operation': '', 'runtime_state': 'unknown',
                               'target_role': 'ops', 'site_role': 'unknown',
                               'placement': {'active_master': 'boxa'}, 'resource_grant_sha512': '',
                               'timeout_seconds': 1.5, 'wipe_data': 'true', 'runtime': [],
                               'placement_extra': None}.items():
            with self.subTest(field):
                if field == 'placement_extra':
                    raw = bundle(placement={'active_master': 'boxa', 'passive_backup': 3})
                else:
                    raw = bundle(**{field: invalid})
                with self.assertRaises(self.node.NodeError):
                    self.node.parse(raw)
        for raw in (b'[]', b'{"schema_version": NaN}', b'{'):
            with self.assertRaises(self.node.NodeError):
                self.node.parse(raw)
        # A remove needs no placement or grant, and null fields keep their empty value.
        self.node.parse(bundle(operation='remove', placement=None, resource_grant_sha512=None))

    def test_redactions_name_secret_keys_only(self):
        raw = b'{"password":"x","nested":{"token":"y","list":[{"Auth_Key":"z"}]},"ok":"z"}'
        self.assertEqual(self.node.redactions(raw), ['nested.list.Auth_Key', 'nested.token', 'password'])
        self.assertEqual(self.node.redactions(b'{'), [])

    def test_rendering_matches_the_earlier_runner(self):
        for role, expected in RENDERED.items():
            with self.subTest(role):
                pod = self.node.render(self.node.parse(bundle(target_role=role)))
                self.assertEqual(hashlib.sha512(pod).hexdigest(), expected)
        backend = self.node.render(self.node.parse(bundle())).decode()
        for needle in ('claimName: klokast-nextcloud-v2-postgres', 'claimName: klokast-nextcloud-v2-data',
                       'mountPath: /var/www/html/data', 'image: docker.io/library/postgres@sha256:111'):
            self.assertIn(needle, backend)
        dmz = self.node.render(self.node.parse(bundle(target_role='dmz', site_role='passive'))).decode()
        for needle in ('name: tailscale', 'NEXTCLOUD_SITE_ROLE', 'value: passive',
                       'claimName: klokast-nextcloud-v2-ingress-ts-state',
                       'path: /etc/klokast/apps/nextcloud-v2/secrets/tailscale-authkey'):
            self.assertIn(needle, dmz)

    def test_a_missing_upstream_image_is_a_render_error(self):
        value = copy.deepcopy(BUNDLE)
        del value['images']['upstream_images']['redis']['digest']
        self.paths['desired'].parent.mkdir(parents=True)
        self.paths['desired'].write_text(json.dumps(value))
        self.handler('apply', 'exit 0')
        status, stderr = self.run_node('apply', 'nextcloud-v2')
        self.assertEqual(status, 1)
        self.assertIn('images.upstream_images.redis needs canonical and digest strings', stderr)
        self.assertEqual(self.status()['state'], 'render-error')
        self.assertFalse(self.paths['pod'].exists())

    def test_only_nextcloud_v2_can_run(self):
        for app in ('openclaw', 'music', '../nextcloud-v2'):
            status, stderr = self.run_node('apply', app)
            self.assertEqual(status, 1)
            self.assertIn('unsupported app', stderr)
        self.assertIn('unsupported command', self.run_node('start', 'nextcloud-v2')[1])
        self.assertIn('usage:', self.run_node('apply')[1])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_paths_status_and_pod_change_signal(self):
        self.node.atomic_write(self.paths['desired'], bundle(), 0o640)
        for command in self.node.COMMANDS:
            self.handler(command, 'printf %s "$KLOKAST_POD_SPEC_CHANGED" > "$KLOKAST_RENDERED_KUBE_PATH.changed"')
        # An apply that renders the pod of the last status reports no change; remove records no pod.
        for command, changed in (('apply', 'true'), ('apply', 'false'), ('verify', 'true'), ('remove', 'false'),
                                 ('apply', 'true')):
            self.assertEqual(self.run_node(command, 'nextcloud-v2'), (0, ''))
            status = self.status()
            self.assertEqual(list(status), ['schema_version', 'app', 'command', 'operation', 'ok', 'state',
                                            'started_at', 'finished_at', 'desired_sha512'] +
                             (['pod_spec_sha512'] if command != 'remove' else []) + ['handler'])
            self.assertEqual((status['app'], status['command'], status['ok'], status['state'], status['operation']),
                             ('nextcloud-v2', command, True, 'ok', 'install'))
            self.assertEqual(status['desired_sha512'], hashlib.sha512(bundle()).hexdigest())
            self.assertEqual(status['handler'], {'path': str(self.paths['handlers'] / command), 'exit_code': 0,
                                                 'meaning': 'ok'})
            self.assertRegex(status['finished_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
            self.assertEqual(Path(str(self.paths['pod']) + '.changed').read_text(), changed, command)
        self.assertEqual(hashlib.sha512(self.paths['pod'].read_bytes()).hexdigest(), RENDERED['backend'])
        self.assertEqual(self.paths['status'].stat().st_mode & 0o777, 0o640)
        self.assertTrue(self.paths['lock'].is_file())

    def test_a_stopped_bundle_renders_nothing(self):
        self.node.atomic_write(self.paths['desired'], bundle(runtime_state='stopped'), 0o640)
        self.handler('apply', 'exit 0')
        self.assertEqual(self.run_node('apply', 'nextcloud-v2'), (0, ''))
        self.assertNotIn('pod_spec_sha512', self.status())
        self.assertFalse(self.paths['pod'].exists())

    def test_invalid_desired_state_is_recorded_before_any_handler(self):
        marker = self.root / 'handler-called'
        self.node.atomic_write(self.paths['desired'],
                               b'{"schema_version":1,"app":"music","operation":"install","password":"x"}', 0o640)
        self.handler('apply', 'printf called > ' + str(marker))
        status, stderr = self.run_node('apply', 'nextcloud-v2')
        self.assertEqual((status, stderr), (1, 'klokast-node: desired app must be nextcloud-v2\n'))
        self.assertFalse(marker.exists())
        recorded = self.status()
        self.assertEqual((recorded['ok'], recorded['state'], recorded['handler'], recorded['redactions']),
                         (False, 'invalid-desired', {'path': '', 'exit_code': 0,
                                                     'meaning': 'desired app must be nextcloud-v2'}, ['password']))
        self.paths['desired'].unlink()
        status, stderr = self.run_node('apply', 'nextcloud-v2')
        self.assertEqual(status, 1)
        self.assertRegex(stderr, r'read desired bundle: .*No such file or directory')

    def test_handler_failures_keep_the_native_output(self):
        self.node.atomic_write(self.paths['desired'], bundle(), 0o640)
        self.handler('verify', 'echo "pod nextcloud-v2 is not running" >&2; exit 20')
        status, stderr = self.run_node('verify', 'nextcloud-v2')
        self.assertEqual(status, 1)
        self.assertIn('failed: drift (exit status 20): pod nextcloud-v2 is not running', stderr)
        self.assertEqual((self.status()['state'], self.status()['handler']['stderr']),
                         ('drift', 'pod nextcloud-v2 is not running'))
        status, stderr = self.run_node('remove', 'nextcloud-v2')
        self.assertEqual((status, self.status()['state'], self.status()['handler']['exit_code']),
                         (1, 'handler-missing', 127))
        self.assertIn('No such file or directory', self.status()['handler']['stderr'])
        self.node.atomic_write(self.paths['desired'], bundle(timeout_seconds=1), 0o640)
        self.handler('apply', 'echo started; sleep 5')
        status, stderr = self.run_node('apply', 'nextcloud-v2')
        self.assertEqual((status, self.status()['state'], self.status()['ok']), (1, 'timeout', False))
        self.assertIn('failed: timeout', stderr)

    def test_a_second_run_is_refused(self):
        self.addCleanup(os.close, self.node.lock(self.paths['lock']))
        other = load()
        other.ROOT = self.root
        with self.assertRaisesRegex(other.NodeError, 'another klokast-node run is active'):
            other.lock(self.paths['lock'])


if __name__ == '__main__':
    unittest.main()
