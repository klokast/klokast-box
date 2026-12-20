"""State adoption must preserve ownership and never reseed an accepted volume."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'ansible/roles/vm-template-builder/files'))
import vm_infrastructure_storage as storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name);self.data=self.root/'data';self.data.mkdir()
        self.old=self.root/'old';self.old.mkdir()
        self.value={'box':'boxa','role':'air','accounts':{'neo':[1000,1000],'agent':[1004,1004]},
                    'filesystem_uuid':'11111111-2222-3333-4444-555555555555',
                    'operation':'a'*24,'machine_id':'b'*128,'migrate':True}
        for name,value in (('DATA',self.data),):
            p=patch.object(storage,name,value);p.start();self.addCleanup(p.stop)
        p=patch.object(storage.os,'chown');p.start();self.addCleanup(p.stop)
        p=patch.object(storage.os,'sync');p.start();self.addCleanup(p.stop)
        def transfer(source,target,kind):
            target.parent.mkdir(parents=True,exist_ok=True)
            if kind=='directory':shutil.copytree(source,target,dirs_exist_ok=True,symlinks=True)
            else:shutil.copy2(source,target)
        p=patch.object(storage,'copy_state',side_effect=transfer);self.transfer=p.start();self.addCleanup(p.stop)
        home=self.old/'home/agent';home.mkdir(parents=True);(home/'history.db').write_bytes(b'original')

    def test_first_seed_preserves_state_and_replacement_never_restores_old_content(self):
        storage.seed(self.old,self.value)
        target=self.data/'state/home/agent/history.db'
        self.assertEqual(target.read_bytes(),b'original')
        target.write_bytes(b'new state after boot')
        storage.seed(self.old,dict(self.value,migrate=False,operation='c'*24))
        self.assertEqual(target.read_bytes(),b'new state after boot')
        self.assertEqual(self.transfer.call_count,1)

    def test_unfinished_copy_is_bound_to_exact_source_and_operation(self):
        original=self.transfer.side_effect
        self.transfer.side_effect=RuntimeError('copy interrupted')
        with self.assertRaisesRegex(RuntimeError,'interrupted'):storage.seed(self.old,self.value)
        self.transfer.side_effect=original
        with self.assertRaisesRegex(RuntimeError,'another unfinished'):
            storage.seed(self.old,dict(self.value,operation='c'*24,machine_id='d'*128))
        storage.seed(self.old,self.value)
        self.assertFalse((self.data/'.infrastructure-migration.json').exists())

    def test_abandoned_partial_copy_of_the_same_source_is_discarded_and_copied_again(self):
        original=self.transfer.side_effect
        self.transfer.side_effect=RuntimeError('copy interrupted')
        with self.assertRaisesRegex(RuntimeError,'interrupted'):storage.seed(self.old,self.value)
        stale=self.data/'state/home/agent/stale';stale.parent.mkdir(parents=True);stale.write_text('partial')
        self.transfer.side_effect=original
        storage.seed(self.old,dict(self.value,operation='c'*24))
        self.assertFalse(stale.exists())
        self.assertEqual((self.data/'state/home/agent/history.db').read_bytes(),b'original')
        receipt=json.loads((self.data/'platform-infrastructure-migration.json').read_text())
        self.assertEqual(receipt['operation'],'c'*24)

    def test_completed_seed_cannot_be_reused_by_another_first_migration(self):
        storage.seed(self.old,self.value)
        with self.assertRaisesRegex(RuntimeError,'another migration'):
            storage.seed(self.old,dict(self.value,operation='c'*24))

    def test_unassigned_content_and_missing_consent_are_refused(self):
        with self.assertRaisesRegex(RuntimeError,'explicit first'):
            storage.seed(self.old,dict(self.value,migrate=False))
        (self.data/'unowned').write_text('keep')
        with self.assertRaisesRegex(RuntimeError,'contains files'):storage.seed(self.old,self.value)
        self.transfer.assert_not_called()

    def test_a_creation_seeds_empty_controller_state_and_refuses_a_used_volume(self):
        value=dict(self.value,role='ops',accounts={'neo':[1000,1000],'smith':[1002,1002],'minion':[1003,1003]},
                   machine_id=None,migrate=False,initialize=True,creation=True)
        (self.data/'lost+found').mkdir()
        storage.seed(None,value)
        self.transfer.assert_not_called()
        for relative in ('var/lib/tailscale','home/smith/.ssh','home/smith/private/klokast'):
            self.assertTrue((self.data/'state'/relative).is_dir(),relative)
        receipt=json.loads((self.data/'platform-infrastructure-migration.json').read_text())
        self.assertIsNone(receipt['source_machine'])
        self.assertTrue((self.data/'download-sources').is_dir())
        with self.assertRaisesRegex(RuntimeError,'already holds retained state'):storage.seed(None,value)

    def test_a_creation_finalizes_without_a_source_root_and_makes_a_new_identity(self):
        value=dict(self.value,role='ops',accounts={'neo':[1000,1000],'smith':[1002,1002],'minion':[1003,1003]},
                   machine_id=None,migrate=False,initialize=True,creation=True,guardian='boxb')
        for change in ({'machine_id':'b'*128},{'migrate':True},{'initialize':False},
                       {'role':'air','accounts':{'neo':[1000,1000],'agent':[1004,1004]}}):
            with self.subTest(change=change),self.assertRaisesRegex(RuntimeError,'a creation has no source root'):
                storage.finalize(dict(value,**change),None)
        calls=[]
        with patch.object(storage,'mount'),patch.object(storage,'seed',side_effect=lambda s,v:calls.append(('seed',s))), \
             patch.object(storage,'create_identity',side_effect=lambda t:calls.append('create')), \
             patch.object(storage,'preserve_identity',side_effect=AssertionError('no old identity')), \
             patch.object(storage,'configure'),patch.object(storage,'safe_path',return_value=self.root/'credentials'), \
             patch.object(storage.base,'run'):
            storage.finalize(value,None)
        self.assertEqual(calls,[('seed',None),'create'])

    def test_symlink_parent_cannot_redirect_migration(self):
        (self.old/'home/agent').rename(self.old/'outside')
        (self.old/'home/agent').symlink_to(self.old/'outside')
        with self.assertRaisesRegex(RuntimeError,'symbolic-link parent'):storage.seed(self.old,self.value)
        self.transfer.assert_not_called()

    def test_reused_storage_identity_and_account_conflicts_are_refused(self):
        storage.seed(self.old,self.value)
        for key,value in (('box','boxb'),('filesystem_uuid','22222222-2222-3333-4444-555555555555'),
                          ('accounts',{'neo':[1000,1000],'agent':[1005,1005]})):
            with self.subTest(key=key),self.assertRaisesRegex(RuntimeError,'ownership differs'):
                storage.seed(self.old,dict(self.value,**{key:value}))
        for ids in ([1000,1004],[True,1004],[-1,1004],[1004,1000]):
            value=copy.deepcopy(self.value);value['accounts']['agent']=ids
            with self.assertRaisesRegex(RuntimeError,'numeric account'):storage.contract(value)

    def test_controller_only_seeds_allowlisted_files_but_binds_atomic_write_directories(self):
        mappings=storage.mappings('ops')
        self.assertIn('home/smith/private/klokast/dom0-console.yml',mappings)
        self.assertIn('home/smith/private/klokast/vm-replacement-inputs',mappings)
        self.assertEqual(mappings['home/smith/private/klokast/nanokvm'],'directory')
        self.assertNotIn('home/smith/private/klokast/instance',mappings)
        self.assertNotIn('home/smith/src',mappings)
        self.assertNotIn('etc/klokast/controller-ha.json',mappings)
        self.assertIn('etc/klokast/secret-authority/tailscale-policy.env',mappings)
        self.assertIn("home/smith/.ssh/github-klokast-instance-write", mappings)
        bindings=storage.bind_mappings('ops')
        self.assertIn('home/smith/private/klokast',bindings)
        self.assertTrue(all(kind=='directory' for kind in bindings.values()))

    def test_controller_maintenance_record_survives_migration_without_later_reseed(self):
        value=dict(self.value,role='ops',accounts={'neo':[1000,1000],'smith':[2001,2002],'minion':[2003,2004]})
        (self.data/'platform-ops-data.json').write_text(json.dumps(
            {'box':value['box'],'filesystem_uuid':value['filesystem_uuid']}))
        relative='home/smith/private/klokast/air-maintenance/'+value['operation']+'/progress.json'
        source=self.old/relative;source.parent.mkdir(parents=True)
        source.write_text('{"phase":"complete"}\n')
        storage.seed(self.old,value)
        copied=self.data/'state'/relative
        self.assertEqual(copied.read_bytes(),source.read_bytes())
        copied.write_text('{"phase":"complete","maintenance":"complete"}\n')
        storage.seed(self.old,dict(value,migrate=False,operation='c'*24))
        self.assertEqual(json.loads(copied.read_text())['maintenance'],'complete')

    def test_metadata_token_is_preserved_on_its_controller_without_mutation_authority(self):
        import vm_controller_state as state
        relative = 'etc/klokast/secret-authority/github-metadata.json'
        self.assertIn(relative, state.PRESERVE)
        self.assertNotIn(relative, state.PROVIDER_FILES)
        self.assertIn('etc/klokast/secret-authority', storage.bind_mappings('ops'))

    def test_boot_reset_keeps_only_retained_runner_state_and_never_follows_links(self):
        home=self.root/'home';outside=self.root/'outside';outside.mkdir();(outside/'keep').write_text('root data')
        for relative in ('src/repo/file','.codex/auth.json','.claude/x','.claude.json','.local/state/klokast/handoffs/a',
                         '.ssh/github-klokast-codex','.ssh/github-klokast-codex.pub','.ssh/github-klokast-plan',
                         '.ssh/github-klokast-plan.pub','.ssh/known_hosts','.config/gh/hosts.yml',
                         '.config/klokast/controller-ha.yml','.bash_history','.terminfo/x/xterm-ghostty',
                         '.bashrc','.profile','.tmux.conf','.gitconfig','.ssh/config','.ssh/other_key',
                         '.config/gh/config.yml','.config/git/ignore','.local/bin/codex','.local/share/x','go/pkg/m',
                         '.cache/pip/y','work-in-progress/patch'):
            path=home/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('x')
        (home/'.codex-archives').mkdir()
        (home/'.config/gh/link').symlink_to(outside)  # a link inside a retained parent
        (home/'.local/state/klokast/handoffs/inside').symlink_to(outside)  # kept as part of a retained tree
        removed=storage.reset_home(home)
        # The retired controller-ha.yml is not retained, so its directory goes.
        self.assertEqual(removed,['.bashrc','.cache','.config/gh/config.yml','.config/gh/link','.config/git','.config/klokast',
                                  '.gitconfig','.local/bin','.local/share','.profile','.ssh/config','.ssh/other_key',
                                  '.tmux.conf','go','work-in-progress'])
        self.assertFalse((home/'.config/klokast').exists())
        for relative in storage.AIR_HOME:self.assertTrue((home/relative).exists(),relative)
        self.assertEqual((outside/'keep').read_text(),'root data')
        self.assertEqual(storage.reset_home(home),[])
        # A link where a retained path needs a directory is removed, never followed.
        shutil.rmtree(home/'.ssh');(home/'.ssh').symlink_to(outside)
        self.assertEqual(storage.reset_home(home),['.ssh'])
        self.assertEqual(sorted(p.name for p in outside.iterdir()),['keep'])

    def test_controller_boot_keeps_only_listed_entries_in_the_bound_directories(self):
        state=self.root/'state';record=self.root/'retained-removed.jsonl'
        listed=('home/neo/.ssh/authorized_keys','home/smith/.ssh/authorized_keys','home/smith/.ssh/github-klokast-instance',
                'home/smith/.ssh/github-klokast-instance-write','home/smith/private/klokast/openclaw-vpn.yml',
                'home/smith/private/klokast/evidence/run.log','home/smith/private/klokast/instance/.git/config',
                'home/smith/private/klokast/vm-replacement-inputs/a/manifest.json',
                'etc/klokast/secret-authority/tailscale-policy.env','etc/klokast/secret-authority/github-metadata.json',
                'etc/klokast/secret-authority/apps/static-site/cloudflared-token',
                'var/lib/klokast/updates/discovery/run.log','var/lib/klokast/ops-nightly/events.log',
                'var/log/klokast/air-git.log','home/smith/private/klokast/logs/provision-box/run/a.log')
        planted=('etc/klokast/secret-authority/human-approval-mode','etc/klokast/secret-authority/apps/other-token','home/smith/.ssh/config','home/smith/.ssh/known_hosts','home/smith/.ssh/github-klokast-codex',
                 'home/smith/.ssh/github-klokast-instance-write.pub','home/neo/.ssh/rc',
                 'home/smith/private/klokast/tailscale-policy.hujson','home/smith/private/klokast/hooks/post-merge',
                 'var/lib/klokast/freebox-ipv6/state.json','var/log/messages',
                 'home/smith/private/klokast/logs/converge-ops-controller/run/a.log',
                 'home/smith/private/klokast/logs/country-go-tools.XXab')
        for relative in (*listed,*planted):
            path=state/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('x')
        removed=storage.reset_ops(state,record)
        self.assertEqual(removed,['home/neo/.ssh/rc','home/smith/.ssh/config','home/smith/.ssh/github-klokast-codex',
                                  'home/smith/.ssh/github-klokast-instance-write.pub','home/smith/.ssh/known_hosts',
                                  'home/smith/private/klokast/hooks',
                                  'home/smith/private/klokast/logs/converge-ops-controller',
                                  'home/smith/private/klokast/logs/country-go-tools.XXab',
                                  'home/smith/private/klokast/tailscale-policy.hujson',
                                  'etc/klokast/secret-authority/apps/other-token','etc/klokast/secret-authority/human-approval-mode',
                                  'var/lib/klokast/freebox-ipv6','var/log/messages'])
        for relative in listed:self.assertTrue((state/relative).exists(),relative)
        self.assertEqual([json.loads(v)['removed'] for v in record.read_text().splitlines()],[removed])
        self.assertEqual(record.stat().st_mode&0o777,0o600)
        # A boot that removes nothing writes no line.
        self.assertEqual(storage.reset_ops(state,record),[])
        self.assertEqual(len(record.read_text().splitlines()),1)

    def test_retained_mounts_must_carry_nodev_and_nosuid(self):
        good=('/dev/xvdb /srv/retained ext4 rw,nosuid,nodev,relatime 0 0\n'
              '/dev/xvdb /home/smith/.ssh ext4 rw,nosuid,nodev,relatime 0 0\n')
        storage.require_flags(good,('/srv/retained','/home/smith/.ssh'))
        with self.assertRaisesRegex(RuntimeError,'mount /home/smith/.ssh lacks nodev,nosuid: its options are rw,relatime'):
            storage.require_flags(good+'/dev/xvdb /home/smith/.ssh ext4 rw,relatime 0 0\n',('/srv/retained','/home/smith/.ssh'))
        with self.assertRaisesRegex(RuntimeError,'mount /var/log/klokast lacks nodev,nosuid: its options are absent'):
            storage.require_flags(good,('/var/log/klokast',))
        self.assertIn(' /srv/retained ext4 defaults,nodev,nosuid 0 2',
                      'UUID=x /srv/retained ext4 '+storage.RETAINED_OPTIONS+' 0 2')

    def test_boot_creates_the_workspace_lock_once_and_never_replaces_it(self):
        state=self.root/'air';state.mkdir()
        with patch.object(storage.os,'fchown') as owner:
            self.assertTrue(storage.workspace_lock(state))
            owner.assert_called_once()
            inode=(state/'workspace.lock').stat().st_ino
            # Open clients lock this inode, so a later boot keeps it.
            self.assertFalse(storage.workspace_lock(state))
        self.assertEqual((state/'workspace.lock').stat().st_ino,inode)
        self.assertEqual((state/'workspace.lock').stat().st_mode&0o777,0o644)
        (state/'workspace.lock').unlink();(state/'workspace.lock').symlink_to(self.root/'elsewhere')
        with patch.object(storage.os,'fchown'),self.assertRaisesRegex(RuntimeError,'not a regular file'):
            storage.workspace_lock(state)
        self.assertFalse((self.root/'elsewhere').exists())

    def test_boot_reset_names_the_home_when_a_removal_fails(self):
        home=self.root/'home';(home/'.bashrc').parent.mkdir(parents=True);(home/'.bashrc').write_text('x')
        with patch.object(storage.os,'unlink',side_effect=PermissionError('denied')):
            with self.assertRaisesRegex(RuntimeError,'cannot remove non-retained entries; inspect '):
                storage.reset_home(home)

    def test_filesystem_check_stops_before_growth_or_mount_on_unresolved_errors(self):
        identity=subprocess.CompletedProcess([],0,'UUID="'+self.value['filesystem_uuid']+'" TYPE="ext4"','')
        for code in (2,3,4,8,16,32,128):
            with self.subTest(code=code), patch.object(storage.subprocess,'run',side_effect=[
                    identity,subprocess.CompletedProcess([],code,'','unresolved filesystem error')]), \
                    patch.object(storage.base,'run') as run:
                with self.assertRaisesRegex(RuntimeError,'check requires intervention'):
                    storage.mount(self.value)
                run.assert_not_called()

    def test_checked_and_corrected_filesystems_are_grown_before_mount(self):
        identity=subprocess.CompletedProcess([],0,'UUID="'+self.value['filesystem_uuid']+'" TYPE="ext4"','')
        for code in (0,1):
            calls=[]
            with self.subTest(code=code), patch.object(storage.subprocess,'run',side_effect=[
                    identity,subprocess.CompletedProcess([],code,'','')]) as check, \
                    patch.object(storage.base,'run',side_effect=lambda argv:calls.append(argv)), \
                    patch.object(storage,'verify_capacity',side_effect=lambda device:calls.append(['capacity',device])):
                storage.mount(self.value)
                self.assertEqual(check.call_args.args[0],['e2fsck','-f','-p',storage.DEVICE])
                self.assertEqual(calls,[['resize2fs',storage.DEVICE],['capacity',storage.DEVICE],
                    ['mount','-t','ext4','-o','nodev,nosuid',storage.DEVICE,str(self.data)]])

    def test_capacity_refuses_partial_growth_and_ambiguous_headers(self):
        with patch.object(storage.Path,'read_text',return_value='524288\n'):
            for header in ('Block count: 32768\nBlock size: 4096',
                           'Block count: 65536\nBlock count: 65536\nBlock size: 4096',
                           'Block count: 65536\nBlock size: 8192',
                           'Block size: 4096'):
                with self.subTest(header=header),patch.object(storage.base,'run',return_value=header):
                    with self.assertRaises(RuntimeError):storage.verify_capacity('/dev/xvde')
            with patch.object(storage.base,'run',return_value='Block count: 65536\nBlock size: 4096'):
                storage.verify_capacity('/dev/xvde')


if __name__=='__main__':unittest.main()


class CreatedIdentity(unittest.TestCase):
    """A new controller gets the RSA host identity and the Ed25519 file that its next replacement needs."""
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)

    def keygen(self, argv, **_):
        key=Path(argv[argv.index('-f')+1]);key.write_text(argv[3]);Path(str(key)+'.pub').write_text(argv[3]+' public')
        return subprocess.CompletedProcess(argv,0,'','')

    def test_a_creation_makes_the_rsa_and_ed25519_host_keys(self):
        import vm_guest_identity as identity
        with patch.object(identity.subprocess,'run',side_effect=self.keygen) as run:
            made=identity.create_identity(self.root)
        self.assertEqual(sorted(made),['etc/ssh/ssh_host_ed25519_key','etc/ssh/ssh_host_ed25519_key.pub',
                                       'etc/ssh/ssh_host_rsa_key','etc/ssh/ssh_host_rsa_key.pub'])
        self.assertIn(['-b','3072'],[c.args[0][4:6] for c in run.call_args_list])
        self.assertTrue(identity.REQUIRED-{'var/lib/tailscale/tailscaled.state'}<=set(made))

    def test_a_creation_refuses_an_image_with_an_identity_and_keeps_the_keygen_error(self):
        import vm_guest_identity as identity
        (self.root/'etc').mkdir();(self.root/'etc/machine-id').write_text('x')
        with self.assertRaisesRegex(RuntimeError,'unrecorded VM identity: etc/machine-id'):identity.create_identity(self.root)
        (self.root/'etc/machine-id').unlink()
        failed=subprocess.CompletedProcess([],1,'','ssh-keygen: native failure text')
        with patch.object(identity.subprocess,'run',return_value=failed):
            with self.assertRaisesRegex(RuntimeError,'rsa host key failed: ssh-keygen: native failure text'):
                identity.create_identity(self.root)
