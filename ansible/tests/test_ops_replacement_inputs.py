"""Frozen inputs survive source changes; accepted images do not allocate disks."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import test_ops_replacement as fixtures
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
        for name, value in (('ROOT', self.base / 'snapshots'), ('INSTANCE', self.repos['instance'])):
            p = patch.object(inputs, name, value); p.start(); self.addCleanup(p.stop)
        original = inputs.run
        def run(argv):
            if argv[0] == '/usr/local/bin/klokast':
                return json.dumps({'valid': True, 'projection': {'inventory': {
                    'all': {'children': ['ops']}, 'ops': {'hosts': ['boxa-ops']},
                    '_meta': {'hostvars': {'boxa-ops': {'node_name': 'boxa'}}}}}})
            return original(argv)
        p = patch.object(inputs, 'run', side_effect=run); p.start(); self.addCleanup(p.stop)

    def test_vpn_artifacts_are_frozen_and_later_cache_changes_do_not_affect_resume(self):
        config = {'box':'boxa','engine_commit':inputs.revision(self.repos['public']),
                  'instance_commit':inputs.revision(self.repos['instance'])}
        binary=self.base/'mihomo';binary.write_bytes(b'approved executable');binary.chmod(0o600)
        domains=self.base/'domains';domains.write_text('payload: [example.org]');domains.chmod(0o600)
        seed=self.base/'subscription';seed.write_text('proxies: [fixture]');seed.chmod(0o600)
        variables={'service_configuration':config,'service_image':'a'*24,
                   'vpn_runtime':{'vpn_egress_binary':str(binary),'vpn_egress_domain_list':str(domains),
                                  'vpn_egress_subscription_seed':str(seed), 'vpn_egress_subscription_mtime':'202610140900.00'}}
        work,checksum=inputs.freeze(self.repos['public'],variables,configuration_key='service_configuration')
        record={'requested_configuration':config,'image':'a'*24,'inputs_sha256':checksum}
        binary.write_bytes(b'changed');domains.write_text('changed');seed.unlink()
        _,saved=inputs.recover(record,configuration_key='service_configuration',image_key='service_image')
        self.assertEqual(Path(saved['vpn_runtime']['vpn_egress_binary']).read_bytes(),b'approved executable')
        self.assertEqual(Path(saved['vpn_runtime']['vpn_egress_subscription_seed']).read_text(), 'proxies: [fixture]')
        self.assertEqual(saved['vpn_runtime']['vpn_egress_subscription_mtime'], '202610140900.00')
        (work/'artifacts/vpn_egress_subscription_seed').write_bytes(b'damaged')
        with self.assertRaisesRegex(RuntimeError,'artifact checksum'):
            inputs.recover(record,configuration_key='service_configuration',image_key='service_image')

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
        variables = {'ops_replace_configuration': config, 'ops_replace_image': 'a' * 24}
        work, checksum = inputs.freeze(self.repos['public'], variables)
        record = {'requested_configuration': config, 'image': 'a' * 24, 'inputs_sha256': checksum}
        for repo in self.repos.values():
            (repo / 'input').write_text('second')
            inputs.run(['git', '-C', repo, 'commit', '-qam', 'second'])
        self.assertEqual(inputs.recover(record)[0], work)
        self.assertEqual((work / 'public/input').read_text(), 'first')
        self.assertEqual((work / 'instance/input').read_text(), 'first')
        (work / 'inventory/hosts.json').write_text('{}')
        with self.assertRaisesRegex(RuntimeError, 'inventory snapshot changed'): inputs.recover(record)

    def test_missing_and_changed_snapshot_refuse_unfinished_resume(self):
        with self.assertRaisesRegex(RuntimeError, 'no verified source snapshot'):
            inputs.recover({'requested_configuration': {}})
        config = {'engine_commit': inputs.revision(self.repos['public']),
                  'instance_commit': inputs.revision(self.repos['instance'])}
        work, checksum = inputs.freeze(self.repos['public'], {'ops_replace_configuration': config, 'ops_replace_image': 'a' * 24})
        record = {'requested_configuration': config, 'image': 'a' * 24, 'inputs_sha256': checksum}
        (work / 'public/input').write_text('tampered')
        with self.assertRaisesRegex(RuntimeError, 'uncommitted changes'): inputs.recover(record)

    def test_later_pushes_keep_recorded_commits_but_a_dropped_commit_refuses(self):
        config = {'box': 'boxa', 'engine_commit': inputs.revision(self.repos['public'], True),
                  'instance_commit': inputs.revision(self.repos['instance'], True)}
        for repo in self.repos.values():
            (repo / 'input').write_text('pushed during the build')
            inputs.run(['git', '-C', repo, 'commit', '-qam', 'later'])
        work, _ = inputs.freeze(self.repos['public'], {'ops_replace_configuration': dict(config), 'ops_replace_image': 'a' * 24})
        self.assertEqual((work / 'public/input').read_text(), 'first')
        self.assertEqual((work / 'instance/input').read_text(), 'first')
        dropped = dict(config, engine_commit=inputs.revision(self.repos['public']))
        inputs.run(['git', '-C', self.repos['public'], 'reset', '-q', '--hard', 'HEAD~1'])
        with self.assertRaisesRegex(RuntimeError, 'no longer on upstream main'):
            inputs.freeze(self.repos['public'], {'ops_replace_configuration': dropped, 'ops_replace_image': 'a' * 24})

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
        inputs.run(['git', '-C', public, 'pull', '-q', '--ff-only', 'origin', 'main'])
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


class AcceptedTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ReplacementTests(); self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.f.replace(); self.f.accept()

    def test_configuration_changes_report_convergence_without_disk_or_restart(self):
        before = list(self.f.events)
        config = json.loads(self.f.config.read_text()); config.update(engine_commit='e' * 40, instance_commit='f' * 40)
        self.f.config.write_text(json.dumps(config))
        result = self.f.replace()
        self.assertFalse(result['changed']); self.assertTrue(result['configuration_update_needed'])
        self.assertEqual(self.f.events, before); self.assertEqual(len(self.f.lvs), 2)

    def test_convergence_record_survives_accepted_operation_replay(self):
        value = {'engine_commit': 'e' * 40, 'instance_commit': 'f' * 40}
        self.f.config.write_text(json.dumps(value))
        self.assertTrue(self.f.m.record_convergence('boxa', self.f.config)['changed'])
        self.f.resume()
        self.assertEqual(self.f.m.read(self.f.m.BASE / 'assignment.json')['convergence'], value)
        self.assertFalse(self.f.m.record_convergence('boxa', self.f.config)['changed'])

    def test_snapshot_metadata_does_not_enter_the_guest_configuration(self):
        f = fixtures.ReplacementTests(); f.setUp()
        try:
            value = json.loads(f.config.read_text())
            value.update(kind='klokast.infrastructure-config.v1', bridge='br-ops', address='192.168.125.10/24',
                         gateway='192.168.125.254', bootstrap_source='192.168.125.1', public_key='ssh-ed25519 AAAA test',
                         agent_uid=1004, agent_gid=1004, bootstrap_dns=['223.5.5.5', '119.29.29.29'], input_snapshot='a' * 24,
                         identity_before={'tailscale_id': 'preserved'})
            f.config.write_text(json.dumps(value))
            f.replace()
            finalizer = fixtures.load('snapshot_finalizer_contract', fixtures.ROOT / 'ansible/roles/vm-template-builder/files/vm-infrastructure-finalize')
            finalizer.validate(f.state()['configuration'])
            self.assertEqual(f.state()['configuration']['bootstrap_dns'], ['223.5.5.5', '119.29.29.29'])
            self.assertEqual(f.state()['requested_configuration']['input_snapshot'], 'a' * 24)
            self.assertNotIn('identity_before', f.state()['configuration'])
        finally: f.doCleanups()

    def test_step_mode_stops_before_each_destructive_transition(self):
        f = fixtures.ReplacementTests(); f.setUp()
        try:
            stages = []
            for _ in range(5):
                stages.append(f.m.replace('boxa', 'a' * 24, f.config, f.receipt, one_step=True)['stage'])
            self.assertEqual(stages, ['copied', 'stopped', 'finalized', 'boot-requested', 'booted'])
        finally: f.doCleanups()


if __name__ == '__main__': unittest.main()
