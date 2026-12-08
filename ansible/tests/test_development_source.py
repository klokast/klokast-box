import importlib.util
from importlib.machinery import SourceFileLoader
import io
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import platform_source as source
import platform_maintenance as maintenance
import platform_network as network


def wrapper(name):
    loader = SourceFileLoader('development_' + name.replace('-', '_'), str(ROOT / 'ansible/bin' / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class SourceTests(unittest.TestCase):
    def test_implementation_hashes_regular_files_and_link_text_without_following(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / 'target.py'
            target.write_text('first\n')
            link = root / 'link.py'
            link.symlink_to('target.py')
            dangling = root / 'dangling.py'
            dangling.symlink_to('absent.py')
            names = 'target.py\0link.py\0dangling.py\0'

            def git(argv):
                if 'ls-files' in argv:
                    return names
                if 'rev-parse' in argv:
                    return 'a' * 40 + '\n'
                return ' M target.py\n'

            with patch.object(source, 'REPO', root), patch.object(source, 'as_controller', side_effect=git):
                first = source.implementation()
                expected = hashlib.sha512()
                for name, kind, data in (('dangling.py', b'link\0', b'absent.py'),
                                          ('link.py', b'link\0', b'target.py'),
                                          ('target.py', b'file\0', b'first\n')):
                    expected.update(name.encode() + b'\0' + kind + hashlib.sha512(data).digest())
                self.assertEqual(first, {'commit': 'a' * 40, 'dirty': True,
                                         'source_sha512': expected.hexdigest()})
                target.write_text('second\n')
                changed_file = source.implementation()['source_sha512']
                self.assertNotEqual(first['source_sha512'], changed_file)
                link.unlink()
                link.symlink_to('absent.py')
                self.assertNotEqual(changed_file, source.implementation()['source_sha512'])

    def test_duplicate_desired_fields_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'instance.json'
            path.write_text('{"boxes":{},"boxes":{"other":{}}}')
            with self.assertRaisesRegex(source.SourceError, 'duplicate'): source.read_json(path)

    def test_production_or_unknown_lifecycle_cannot_use_development_tools(self):
        for value in ({'schema_version':1,'lifecycle':'production'}, {},
                      {'schema_version':1,'lifecycle':'development','override':True}):
            with patch.object(source, 'MODE') as mode, patch.object(source, 'read_json', return_value=value):
                mode.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=0o644)
                with self.assertRaisesRegex(source.SourceError, 'development only'): source.require_development()

    def test_unprotected_deployment_property_is_rejected(self):
        with patch.object(source, 'MODE') as mode:
            mode.lstat.return_value = SimpleNamespace(st_uid=1000, st_mode=0o644)
            with self.assertRaisesRegex(source.SourceError, 'root-owned'): source.require_development()


    def test_source_change_during_rendering_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'klokast-instance.json'
            path.write_text('{"boxes":{}}')
            sha = __import__('hashlib').sha512(path.read_bytes()).hexdigest()
            def render(*args):
                path.write_text('{"boxes":{"other":{}}}')
                return json.dumps({'valid':True, 'kind':'klokast.registry.v1',
                                   'inputs':[{'path':'klokast-instance.json','sha512':sha}]})
            with patch.object(source,'INSTANCE',Path(directory)), patch.object(source,'require_controller'), patch.object(source,'as_controller',side_effect=render):
                with self.assertRaisesRegex(source.SourceError,'changed during rendering'):source.snapshot()

    def test_instance_change_after_the_guard_check_is_rejected(self):
        import authority_fixture
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'klokast-instance.json'
            path.write_text(json.dumps(authority_fixture.instance(('boxb', 'boxc'), boxes=('boxa', 'boxb', 'boxc'))))
            sha = __import__('hashlib').sha512(path.read_bytes()).hexdigest()
            rendered = json.dumps({'valid': True, 'kind': 'klokast.registry.v1',
                                   'inputs': [{'path': 'klokast-instance.json', 'sha512': sha}]})
            # The guard read another Instance: boxa and boxb were the controllers.
            status = authority_fixture.status('boxa', authority_fixture.instance(('boxa', 'boxb'), boxes=('boxa', 'boxb', 'boxc')))
            with patch.object(source, 'INSTANCE', Path(directory)), \
                    patch.object(source, 'require_controller', return_value=status), \
                    patch.object(source, 'as_controller', return_value=rendered), \
                    self.assertRaisesRegex(source.SourceError, 'Instance changed during the authority check'):
                source.snapshot()

    def test_removed_app_cli_is_rejected_before_source_or_execution(self):
        apply = wrapper('platform-apply')
        with patch.object(source, 'snapshot') as snapshot, patch.object(apply.subprocess, 'run') as run:
            for args in (['app', '--app', 'nextcloud-v2'],
                         ['network', '--box', 'site-a', '--app', 'nextcloud-v2']):
                with self.subTest(args=args), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit) as error:
                    apply.main(args)
                self.assertEqual(error.exception.code, 2)
            snapshot.assert_not_called()
            run.assert_not_called()

    def test_apply_network_and_guest_commands_follow_the_owner_and_the_platform_owner(self):
        import authority_fixture
        apply = wrapper('platform-apply')
        instance = authority_fixture.instance(('site-a', 'site-b'), tailscale={'tailnet-dns-name': 'actual.ts.net'})
        owner = authority_fixture.view('site-a', instance)
        other = authority_fixture.view('site-b', instance)
        policy = ['/usr/bin/doas', '/usr/local/sbin/platform-maintenance', 'network']
        base = [source.REPO / 'ansible/bin/platform-resources', '--box', 'site-a',
                '--magicdns-suffix', 'actual.ts.net']
        def prepare(view, operation, box=None, role=None):
            return apply.prepare(SimpleNamespace(operation=operation, box=box, role=role), view)
        # site-a-ops is the platform owner: it also applies the Tailnet policy.
        self.assertEqual(prepare(owner, 'network', 'site-a'), [policy, base + ['apply-box-access']])
        self.assertEqual(prepare(owner, 'network'), [policy])
        self.assertEqual(prepare(other, 'network', 'site-b'),
                         [[base[0], '--box', 'site-b', *base[3:], 'apply-box-access']])
        with self.assertRaisesRegex(source.SourceError, 'platform-owner site-a-ops'):prepare(other, 'network')
        with self.assertRaisesRegex(source.SourceError, 'platform-owner site-a-ops'):prepare(other, 'nightly')
        self.assertIn('ansible/playbooks/67-ops-nightly.yml', prepare(owner, 'nightly')[0])
        for role in (None, 'bak', 'dmz', 'iot'):
            expected = base + (['--shared-guest-role', role] if role else []) + ['apply-shared-guests']
            self.assertEqual(prepare(owner, 'guests', 'site-a', role), [expected])
        with self.assertRaisesRegex(source.SourceError, 'belongs to site-a-ops'):prepare(other, 'guests', 'site-a')
        with self.assertRaisesRegex(source.SourceError, 'not declared'):prepare(owner, 'network', 'foreign')
        with self.assertRaisesRegex(source.SourceError, 'guests require one --box'):prepare(owner, 'guests')
        with self.assertRaisesRegex(source.SourceError, 'does not accept --role'):prepare(owner, 'network', 'site-a', 'bak')
        with self.assertRaisesRegex(source.SourceError, 'supported operations'):prepare(owner, 'app')

    def test_controllers_projection_is_the_calculated_authority(self):
        import authority_fixture
        view = authority_fixture.view('site-a', authority_fixture.instance(('site-a',), boxes=('site-a',)),
                                      instance_sha512='a' * 128, implementation={'commit': 'b' * 40})
        result = source.controllers(view)
        self.assertEqual((result['schema_version'], result['source']), (2, 'instance'))
        self.assertEqual(result['controllers']['guardians'], {'site-a': None})

    def test_snapshot_returns_the_authority_that_the_guard_calculated(self):
        import authority_fixture
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'klokast-instance.json'
            instance = authority_fixture.instance(('boxa', 'boxb'), boxes=('boxa', 'boxb', 'boxc'), platform_owner='boxb')
            path.write_text(json.dumps(instance))
            sha = __import__('hashlib').sha512(path.read_bytes()).hexdigest()
            rendered = json.dumps({'valid': True, 'kind': 'klokast.registry.v1',
                                   'inputs': [{'path': 'klokast-instance.json', 'sha512': sha}]})
            for local in ('boxa', 'boxb'):
                with self.subTest(local=local), patch.object(source, 'INSTANCE', Path(directory)), \
                        patch.object(source, 'require_controller', return_value=authority_fixture.status(local, instance)), \
                        patch.object(source, 'as_controller', return_value=rendered), \
                        patch.object(source, 'implementation', return_value={'commit': 'b' * 40}):
                    view = source.snapshot()
                self.assertEqual(view['controllers'], authority_fixture.controllers(local, instance))
                self.assertEqual(source.owned_boxes(view), ['boxa'] if local == 'boxa' else ['boxb', 'boxc'])
                self.assertEqual(source.controllers(view)['source'], 'instance')


class NetworkRecoveryTests(unittest.TestCase):
    def test_recovery_refuses_foreign_policy_and_restores_only_our_candidate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            state=root/'operations'/'a';state.mkdir(parents=True)
            work=root/'work';work.mkdir()
            (state/'preimage.body').write_bytes(b'old')
            (state/'candidate.body').write_bytes(b'candidate')
            for current,expected in ((b'foreign',None),(b'old','previous-policy-present'),(b'candidate','restored')):
                (work/'recovery.body').write_bytes(current)
                (work/'after.body').write_bytes(b'old')
                with patch.object(network,'ROOT',root/'operations'),patch.object(network,'call') as call:
                    if expected is None:
                        with self.assertRaisesRegex(source.SourceError,'changed externally'):network.recovery({'operation':'a'},work)
                        self.assertEqual([c.args[0] for c in call.call_args_list],['get-recovery'])
                    else:
                        self.assertEqual(network.recovery({'operation':'a'},work),expected)
                        self.assertEqual(call.call_count,3 if expected=='restored' else 1)

    def test_record_write_is_atomic_and_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'record.json'
            maintenance.write(path,{'stage':'pending'})
            self.assertEqual(source.read_json(path),{'stage':'pending'})
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.assertEqual([p.name for p in path.parent.iterdir()],['record.json'])


if __name__ == '__main__':unittest.main()
