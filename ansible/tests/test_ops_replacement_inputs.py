"""Frozen inputs survive source changes."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from test_infrastructure_guest import ROOT  # noqa: F401  (adds ansible/lib to the import path)
import ops_replacement_inputs as inputs


class ControllerCheckoutTests(unittest.TestCase):
    def test_current_and_stale_checkouts_and_preserved_local_work(self):
        for condition in ('current', 'behind', 'dirty', 'untracked', 'ahead', 'diverged', 'branch', 'unreachable'):
            with self.subTest(condition=condition), tempfile.TemporaryDirectory() as d:
                origin=Path(d)/'origin'; repo=Path(d)/'controller'
                def git(*args, cwd=origin):
                    return inputs.run(['git','-C',cwd,*args])
                subprocess.run(['git','init','-q','-b','main',str(origin)],check=True)
                for key,value in (('user.email','test@example.invalid'),('user.name','Test')):
                    git('config',key,value)
                (origin/'input').write_text('base');git('add','input');git('commit','-qm','base')
                subprocess.run(['git','clone','-q',str(origin),str(repo)],check=True)
                if condition in ('behind','diverged'):
                    (origin/'input').write_text('upstream');git('commit','-qam','upstream')
                if condition=='dirty':(repo/'input').write_text('local')
                if condition=='untracked':(repo/'local').write_text('local')
                if condition in ('ahead','diverged'):
                    for key,value in (('user.email','test@example.invalid'),('user.name','Test')):
                        git('config',key,value,cwd=repo)
                    (repo/'local').write_text('local');git('add','local',cwd=repo);git('commit','-qm','local',cwd=repo)
                if condition=='branch':git('switch','-q','-c','work',cwd=repo)
                if condition=='unreachable':git('remote','set-url','origin',str(Path(d)/'absent'),cwd=repo)
                before=git('rev-parse','HEAD',cwd=repo)
                files={p.name:p.read_bytes() for p in repo.iterdir() if p.is_file()}
                if condition in ('current','behind'):
                    self.assertEqual(inputs.update_checkout(repo),git('rev-parse','HEAD'))
                    self.assertEqual(git('status','--porcelain',cwd=repo),'')
                    self.assertEqual(git('rev-list','--count','origin/main..HEAD',cwd=repo),'0')
                else:
                    with self.assertRaises(RuntimeError):inputs.update_checkout(repo)
                    self.assertEqual(git('rev-parse','HEAD',cwd=repo),before)
                    self.assertEqual({p.name:p.read_bytes() for p in repo.iterdir() if p.is_file()},files)


class InputsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repos = {}
        for name in ('public', 'instance'):
            repo = self.base / name; repo.mkdir()
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(repo)], check=True)
            for key, value in (('user.email', 'test@example.invalid'), ('user.name', 'Test')):
                inputs.run(['git', '-C', repo, 'config', key, value])
            (repo / 'input').write_text('first')
            inputs.run(['git', '-C', repo, 'add', 'input'])
            inputs.run(['git', '-C', repo, 'commit', '-qm', 'first'])
            inputs.run(['git', '-C', repo, 'remote', 'add', 'origin', repo])
            self.repos[name] = repo
        self.snapshots = self.base / 'snapshots'
        p = patch.object(inputs, 'INSTANCE', self.repos['instance']); p.start(); self.addCleanup(p.stop)
        original = inputs.run
        def run(argv):
            if argv[0] == '/usr/local/bin/klokast':
                return json.dumps({'valid': True, 'projection': {'inventory': {
                    'all': {'children': ['ops']}, 'ops': {'hosts': ['boxa-ops']},
                    '_meta': {'hostvars': {'boxa-ops': {'node_name': 'boxa'}}}}}})
            return original(argv)
        p = patch.object(inputs, 'run', side_effect=run); p.start(); self.addCleanup(p.stop)

    def freeze(self, variables):
        return inputs.freeze(self.repos['public'], variables, configuration_key='service_configuration', root=self.snapshots)

    def recover(self, record):
        return inputs.recover(record, configuration_key='service_configuration', image_key='service_image', root=self.snapshots)

    def test_vpn_artifacts_are_frozen_and_later_cache_changes_do_not_affect_resume(self):
        config = {'box':'boxa','engine_commit':inputs.revision(self.repos['public']),
                  'instance_commit':inputs.revision(self.repos['instance'])}
        binary=self.base/'mihomo';binary.write_bytes(b'approved executable');binary.chmod(0o600)
        domains=self.base/'domains';domains.write_text('payload: [example.org]');domains.chmod(0o600)
        seed=self.base/'subscription';seed.write_text('proxies: [fixture]');seed.chmod(0o600)
        variables={'service_configuration':config,'service_image':'a'*24,
                   'vpn_runtime':{'vpn_egress_binary':str(binary),'vpn_egress_domain_list':str(domains),
                                  'vpn_egress_subscription_seed':str(seed), 'vpn_egress_subscription_mtime':'202610140900.00'}}
        work,checksum=inputs.freeze(self.repos['public'],variables,configuration_key='service_configuration',root=self.snapshots)
        record={'requested_configuration':config,'image':'a'*24,'inputs_sha512':checksum}
        binary.write_bytes(b'changed');domains.write_text('changed');seed.unlink()
        _,saved=inputs.recover(record,configuration_key='service_configuration',image_key='service_image',root=self.snapshots)
        self.assertEqual(Path(saved['vpn_runtime']['vpn_egress_binary']).read_bytes(),b'approved executable')
        self.assertEqual(Path(saved['vpn_runtime']['vpn_egress_subscription_seed']).read_text(), 'proxies: [fixture]')
        self.assertEqual(saved['vpn_runtime']['vpn_egress_subscription_mtime'], '202610140900.00')
        (work/'artifacts/vpn_egress_subscription_seed').write_bytes(b'damaged')
        with self.assertRaisesRegex(RuntimeError,'artifact checksum'):
            inputs.recover(record,configuration_key='service_configuration',image_key='service_image',root=self.snapshots)

    def test_a_resume_makes_the_code_trees_again_and_never_runs_retained_git_configuration(self):
        config = {'box':'boxa','engine_commit':inputs.revision(self.repos['public']),
                  'instance_commit':inputs.revision(self.repos['instance'])}
        variables = {'service_configuration':config,'service_image':'a'*24}
        work, checksum = self.freeze(variables)
        record = {'requested_configuration':config,'image':'a'*24,'inputs_sha512':checksum}
        # The old root writes code into the retained snapshot (CONTAIN-1 findings).
        marker = self.base/'fsmonitor-ran'
        inputs.run(['git','-C',work/'public','config','core.fsmonitor','touch '+str(marker)+'; false #'])
        inputs.run(['git','-C',work/'public','update-index','--skip-worktree','input'])
        (work/'public/input').write_text('changed by the old root')
        (work/'public/planted.py').write_text('raise SystemExit(1)')
        (work/'public/.git/info').mkdir(exist_ok=True); (work/'public/.git/info/exclude').write_text('planted.py\n')
        (work/'execution.log').write_text('native output\n')
        # Verification alone runs the retained Git configuration and misses the edited and the ignored file.
        self.recover(record)
        self.assertTrue(marker.exists()); marker.unlink()
        self.assertEqual((work/'public/input').read_text(), 'changed by the old root')
        self.assertTrue((work/'public/planted.py').exists())
        # The resuming controller passes its own checkout: the trees come again from the recorded commits.
        recovered, saved = inputs.recover(record, configuration_key='service_configuration', image_key='service_image',
                                          root=self.snapshots, source=self.repos['public'])
        self.assertEqual((recovered, saved), (work, variables))
        self.assertFalse(marker.exists())
        self.assertEqual((work/'public/input').read_text(), 'first')
        self.assertFalse((work/'public/planted.py').exists())
        self.assertEqual(subprocess.run(['git','-C',str(work/'public'),'config','--local','core.fsmonitor'],
                                        capture_output=True).returncode, 1)
        self.assertEqual(json.loads((work/'inventory/hosts.json').read_text()), json.loads((work/'manifest.json').read_text())['inventory'])
        self.assertEqual((work/'execution.log').read_text(), 'native output\n')
        # A commit that the local checkout does not hold is named; nothing is fetched.
        other = dict(config, engine_commit='0'*40)
        manifest = json.loads((work/'manifest.json').read_text()); manifest['variables']['service_configuration'] = other
        inputs.save(work/'manifest.json', manifest)
        with self.assertRaisesRegex(RuntimeError, 'the recorded public commit 0{40} is not in '):
            inputs.recover({'requested_configuration':other,'image':'a'*24,'inputs_sha512':inputs.checksum(manifest)},
                           configuration_key='service_configuration', image_key='service_image', root=self.snapshots,
                           source=self.repos['public'])

    def test_first_vpn_creation_reuses_the_bound_snapshot_without_current_private_cache(self):
        import vpn_egress_provisioning as vpn
        import vm_service_updates as updates
        binary=self.base/'mihomo';binary.write_bytes(b'approved executable');binary.chmod(0o600)
        public={'kind':'klokast.infrastructure-config.v1','box':'boxa','role':'vpn-egress'}
        values={'vpn_egress_binary':str(binary),'vpn_egress_config':{'secret':'synthetic fixture'}}
        with patch.object(updates,'ROOT',self.base/'snapshots'):
            work,wire=vpn.freeze_creation('boxa','a'*24,values,{'registry':{}},public,repo=self.repos['public'])
            binary.unlink()
            _,variables=vpn.recover_creation(wire,image='a'*24)
            self.assertEqual(variables['vpn_runtime']['vpn_egress_config']['secret'],'synthetic fixture')
            self.assertEqual(Path(variables['vpn_runtime']['vpn_egress_binary']).read_bytes(),b'approved executable')
            with self.assertRaisesRegex(RuntimeError,'image differs'):vpn.recover_creation(wire,image='b'*24)
            (work/'artifacts/vpn_egress_binary').write_bytes(b'changed')
            with self.assertRaisesRegex(RuntimeError,'artifact checksum'):vpn.recover_creation(wire)

    def test_resume_uses_original_commits_and_inventory_after_both_sources_advance(self):
        config = {'box': 'boxa', 'engine_commit': inputs.revision(self.repos['public']),
                  'instance_commit': inputs.revision(self.repos['instance'])}
        variables = {'service_configuration': config, 'service_image': 'a' * 24}
        work, checksum = self.freeze(variables)
        record = {'requested_configuration': config, 'image': 'a' * 24, 'inputs_sha512': checksum}
        for repo in self.repos.values():
            (repo / 'input').write_text('second')
            inputs.run(['git', '-C', repo, 'commit', '-qam', 'second'])
        self.assertEqual(self.recover(record)[0], work)
        self.assertEqual((work / 'public/input').read_text(), 'first')
        self.assertEqual((work / 'instance/input').read_text(), 'first')
        (work / 'inventory/hosts.json').write_text('{}')
        with self.assertRaisesRegex(RuntimeError, 'inventory snapshot changed'): self.recover(record)

    def test_missing_and_changed_snapshot_refuse_unfinished_resume(self):
        with self.assertRaisesRegex(RuntimeError, 'no verified source snapshot'):
            self.recover({'requested_configuration': {}})
        config = {'engine_commit': inputs.revision(self.repos['public']),
                  'instance_commit': inputs.revision(self.repos['instance'])}
        work, checksum = self.freeze({'service_configuration': config, 'service_image': 'a' * 24})
        record = {'requested_configuration': config, 'image': 'a' * 24, 'inputs_sha512': checksum}
        (work / 'public/input').write_text('tampered')
        with self.assertRaisesRegex(RuntimeError, 'uncommitted changes'): self.recover(record)

    def test_later_pushes_keep_recorded_commits_but_a_dropped_commit_refuses(self):
        config = {'box': 'boxa', 'engine_commit': inputs.revision(self.repos['public'], True),
                  'instance_commit': inputs.revision(self.repos['instance'], True)}
        for repo in self.repos.values():
            (repo / 'input').write_text('pushed during the build')
            inputs.run(['git', '-C', repo, 'commit', '-qam', 'later'])
        work, _ = self.freeze({'service_configuration': dict(config), 'service_image': 'a' * 24})
        self.assertEqual((work / 'public/input').read_text(), 'first')
        self.assertEqual((work / 'instance/input').read_text(), 'first')
        dropped = dict(config, engine_commit=inputs.revision(self.repos['public']))
        inputs.run(['git', '-C', self.repos['public'], 'reset', '-q', '--hard', 'HEAD~1'])
        with self.assertRaisesRegex(RuntimeError, 'no longer on upstream main'):
            self.freeze({'service_configuration': dropped, 'service_image': 'a' * 24})

    def test_a_run_keeps_its_recorded_commit_after_a_later_push_but_not_after_a_checkout_move(self):
        p = patch.dict(inputs.RUN, clear=True); p.start(); self.addCleanup(p.stop)
        public, origin = self.repos['public'], self.base / 'origin'
        subprocess.run(['git', 'clone', '-q', str(public), str(origin)], check=True)
        for key, value in (('user.email', 'test@example.invalid'), ('user.name', 'Test')):
            inputs.run(['git', '-C', origin, 'config', key, value])
        inputs.run(['git', '-C', public, 'remote', 'set-url', 'origin', origin])
        inputs.record_run(public)
        commit = inputs.revision(public)
        (origin / 'input').write_text('pushed during the run')
        inputs.run(['git', '-C', origin, 'commit', '-qam', 'later'])
        self.assertEqual(inputs.revision(public, True), commit)
        # Without the record, the same checkout is not at upstream main.
        with patch.dict(inputs.RUN, clear=True), self.assertRaisesRegex(RuntimeError, 'not at approved upstream main'):
            inputs.revision(public, True)
        self.assertEqual(inputs.moved(), '')
        inputs.run(['git', '-C', public, 'pull', '-q', '--ff-only', 'origin', 'main'])
        self.assertEqual(inputs.moved(), str(public) + ' from ' + commit[:12] + ' to ' + inputs.revision(public)[:12])
        with self.assertRaisesRegex(RuntimeError, 'source changed during this run: .* is at [0-9a-f]{12}, '
                                    'and the run started at ' + commit[:12]):
            inputs.revision(public, True)

    def test_public_and_instance_source_checks_read_upstream_main(self):
        inputs.revision(self.repos['instance'], True)
        commit = inputs.revision(self.repos['public'], True)
        inputs.published(self.repos['public'], commit)

    def test_unreachable_upstream_names_the_command_and_the_native_git_error(self):
        inputs.run(['git', '-C', self.repos['public'], 'remote', 'set-url', 'origin', self.base / 'absent'])
        with patch.dict(inputs.RUN, clear=True), self.assertRaisesRegex(
                RuntimeError, r'git -C .* ls-remote origin refs/heads/main failed: exit status 128: .*fatal: '):
            inputs.revision(self.repos['public'], True)

    def test_unapproved_or_dirty_source_refuses_before_snapshot(self):
        (self.repos['public'] / 'input').write_text('dirty')
        with self.assertRaisesRegex(RuntimeError, 'uncommitted'):
            inputs.revision(self.repos['public'], True)


if __name__ == '__main__': unittest.main()
