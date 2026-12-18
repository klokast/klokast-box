"""Generation retention, interrupted deletion and image reference release."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from test_infrastructure_guest import ROOT
import vm_service_retirement as retirement
from platform_updates import digest


class Retirement(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.base=Path(temporary.name)/'updates';(self.base/'operations').mkdir(parents=True)
        self.volumes={};self.calls=[];self.foreign=set();self.live=set()
        def read(path):return json.loads(path.read_text())
        def store(path,value):path.write_text(json.dumps(value,sort_keys=True))
        def sha(path):return hashlib.sha512(path.read_bytes()).hexdigest()
        def owned(path,expected=None,tag=None):
            row=self.volumes[path]
            if path in self.foreign or (expected and row['identity']!=expected) or (tag and row['tag']!=tag):
                raise RuntimeError('LV UUID or ownership differs')
            return row['identity']
        def run(argv):
            self.calls.append(argv)
            if argv[:4]==['lvs','--noheadings','-o','lv_tags']:
                return SimpleNamespace(stdout=self.volumes[argv[-1]]['tag'])
            if argv[0]=='lvs':return SimpleNamespace(stdout=json.dumps({'report':[{'lv':[{'lv_path':path,'lv_uuid':row['identity']['uuid']} for path,row in self.volumes.items()]}]}))
            if argv[0]=='lvremove':self.volumes.pop(argv[-1]);return SimpleNamespace(stdout='')
            return SimpleNamespace(stdout='')
        self.t=SimpleNamespace(BASE=self.base,XEN=self.base/'xen',digest=digest,
            HEX=__import__('re').compile('[0-9a-f]{128}'),secure=lambda path,*args,**kw:path,store=store,syncdir=lambda p:None)
        self.m=SimpleNamespace(t=self.t,read=read,owned=owned,checksum=sha,run=run,MIB=1024**2)
        previous={'uuid':'initial','disks':{'/dev/vg0/lv_vpn-egress':{'uuid':'initial-lv','bytes':4096}}}
        self.records=[]
        for char in 'abc':
            operation=char*24;work=self.base/'operations'/operation;work.mkdir()
            root='/dev/vg0/vmupd_'+operation+'_root';identity={'uuid':char+'-lv','bytes':4096}
            self.volumes[root]={'identity':identity,'tag':'klokast.vm-update.'+operation+'.root'}
            record={'kind':'klokast.vm-service-update.v1','box':'boxa','role':'vpn-egress','operation_id':operation,'image':char*24,
                    'old_uuid':previous['uuid'],'old_disks':previous['disks'],'new_uuid':char+'-uuid','new_disks':{root:identity},
                    'reboot_verification':{'status':'complete'}}
            for name in ('kernel','initramfs','new.cfg'):(work/name).write_text(char+name)
            request=dict(record,new_config_sha512=sha(work/'new.cfg'),new_artifacts={str(work/name):{'sha512':sha(work/name)} for name in ('kernel','initramfs')})
            store(work/'service.json',record);store(work/'request.json',request);store(work/'journal.json',{'stage':'complete'})
            self.records.append((work,record));previous={'uuid':record['new_uuid'],'disks':record['new_disks']}
        self.assignment={'stage':'complete','operation_id':'c'*24,'configuration_drift':False,'autostart_drift':False,'runtime':'running'}
        self.m.status=lambda box,role,**kwargs:{'assignment':dict(self.assignment),'pending':[],'installed':self.records[-1][1]}
        def references(m,item):
            if item['root_lv'] in self.live:raise RuntimeError('live reference')
        p=patch.object(retirement.ops_retirement,'no_references',side_effect=references);p.start();self.addCleanup(p.stop)
        actual_path=Path
        fixture=self
        class LV:
            def __init__(self,name):self.name=name
            def exists(self):return self.name in fixture.volumes
            def is_symlink(self):return False
            def __str__(self):return self.name
        def paths(value):return LV(value) if isinstance(value,str) and value.startswith('/dev/vg0/') else actual_path(value)
        p=patch.object(retirement,'Path',side_effect=paths);p.start();self.addCleanup(p.stop)
        p=patch.object(retirement.ops_retirement,'persist');p.start();self.addCleanup(p.stop)

    def test_three_generations_keep_only_the_current_and_release_old_references(self):
        proposed=retirement.retire(self.m,'boxa',True)
        self.assertEqual([v['root_lv'] for v in proposed['items']],[next(iter(self.records[i][1]['new_disks'])) for i in (1,0)])
        self.assertEqual(len(self.volumes),3)
        result=retirement.retire(self.m,'boxa')
        self.assertTrue(result['complete']);self.assertEqual(list(self.volumes),list(self.records[2][1]['new_disks']))
        self.assertTrue(retirement.released(self.m,*self.records[1]))
        work,record=self.records[0]
        self.assertTrue(retirement.released(self.m,work,record))
        self.assertTrue((work/'service.json').exists());self.assertTrue((work/'request.json').exists())
        self.assertFalse(retirement.retire(self.m,'boxa')['removed_disks'])

    def test_failed_operation_keeps_the_last_accepted_root_and_deletes_its_candidate(self):
        work,record=self.records[2]
        self.t.store(work/'journal.json',{'stage':'failed','fenced_side':'new'})
        accepted=self.records[1][1]
        # Dom0 selects the last accepted generation, stopped; the candidate is not selected.
        self.assignment.update(stage='failed',runtime='stopped',vm_uuid=accepted['new_uuid'])
        self.m.status=lambda box,role,**kwargs:{'assignment':dict(self.assignment),'pending':[],'installed':None}
        result=retirement.retire(self.m,'boxa')
        self.assertEqual(result['removed_disks'],[next(iter(self.records[0][1]['new_disks'])),next(iter(record['new_disks']))])
        self.assertEqual(list(self.volumes),list(accepted['new_disks']))
        # The engine still reads the staged configuration of the failed operation.
        self.assertTrue((work/'new.cfg').exists())
        self.assertFalse((work/'kernel').exists() or (work/'initramfs').exists())
        self.assertTrue(retirement.released(self.m,work,record))
        self.assertFalse(retirement.retire(self.m,'boxa')['removed_disks'])

    def test_a_failed_root_needs_its_failed_journal_and_a_stopped_runner(self):
        work,record=self.records[2]
        accepted=self.records[1][1]
        self.assignment.update(stage='failed',runtime='running',vm_uuid=accepted['new_uuid'])
        self.m.status=lambda box,role,**kwargs:{'assignment':dict(self.assignment),'pending':[],'installed':None}
        with self.assertRaisesRegex(RuntimeError,'assignment differs'):retirement.plan(self.m,'boxa')
        # Without the failed journal, the candidate is outside the accepted history and stays.
        self.assignment['runtime']='stopped'
        proposed=retirement.plan(self.m,'boxa')
        self.assertNotIn(next(iter(record['new_disks'])),[v['root_lv'] for v in proposed['items']])
        self.assertIn(next(iter(record['new_disks'])),[v['resource'] for v in proposed['unknown_unchanged']])

    def test_retirement_selects_roots_with_and_without_the_role_in_their_name(self):
        data = '/dev/vg0/vmupd_'+'a'*24+'_data'
        identity = {'uuid':'router-data','bytes':1024**3}
        self.volumes[data] = {'identity':identity,'tag':'klokast.vm-update.'+'a'*24+'.data'}
        renamed = {'/dev/vg0/vmupd_'+c*24+'_root':'/dev/vg0/vmupd_router_'+c*24+'_root' for c in 'bc'}
        for plain,named in renamed.items():self.volumes[named]=self.volumes.pop(plain)
        for index,(work,record) in enumerate(self.records):
            record['role']='router'
            for side in ('old_disks','new_disks'):record[side]={renamed.get(path,path):row for path,row in record[side].items()}
            record['new_disks'][data]=identity
            if index:record['old_disks'][data]=identity
            request=self.m.read(work/'request.json')
            request.update(role='router',old_disks=record['old_disks'],new_disks=record['new_disks'],retained_disks={data:identity})
            self.t.store(work/'service.json',record);self.t.store(work/'request.json',request)
        result=retirement.retire(self.m,'boxa',role='router')
        self.assertEqual(result['removed_disks'],['/dev/vg0/vmupd_router_'+'b'*24+'_root','/dev/vg0/vmupd_'+'a'*24+'_root'])
        self.assertEqual(set(self.volumes),{data,'/dev/vg0/vmupd_router_'+'c'*24+'_root'})
        self.assertTrue(all(retirement.released(self.m,*item) for item in self.records[:2]))

    def test_router_retirement_keeps_shared_data_history_and_the_current_root(self):
        data = '/dev/vg0/vmupd_'+'a'*24+'_data'
        identity = {'uuid':'router-data','bytes':1024**3}
        self.volumes[data] = {'identity':identity,'tag':'klokast.vm-update.'+'a'*24+'.data'}
        for index,(work,record) in enumerate(self.records):
            record['role']='router';record['new_disks'][data]=identity
            if index:record['old_disks'][data]=identity
            request=self.m.read(work/'request.json')
            request.update(role='router',old_disks=record['old_disks'],new_disks=record['new_disks'],retained_disks={data:identity})
            self.t.store(work/'service.json',record);self.t.store(work/'request.json',request)
        result=retirement.retire(self.m,'boxa',role='router')
        self.assertEqual(result['removed_disks'],['/dev/vg0/vmupd_'+c*24+'_root' for c in 'ba'])
        self.assertEqual(set(self.volumes),{data,'/dev/vg0/vmupd_'+'c'*24+'_root'})
        self.assertTrue(retirement.released(self.m,*self.records[0]))
        self.assertTrue(all((work/'service.json').exists() for work,_ in self.records))

    def test_infrastructure_retirement_preserves_the_exact_data_volume(self):
        for role in ('ops','air'):
            with self.subTest(role=role):
                f=Retirement();f.setUp()
                try:
                    data='/dev/vg0/lv_'+role+'_data';identity={'uuid':'retained','bytes':50*1024**3}
                    f.volumes[data]={'identity':identity,'tag':'retained'}
                    for index,(work,record) in enumerate(f.records):
                        record['role']=role;record['new_disks'][data]=identity
                        if index:record['old_disks'][data]=identity
                        request=f.m.read(work/'request.json')
                        request.update(role=role,old_disks=record['old_disks'],new_disks=record['new_disks'],retained_disks={data:identity})
                        f.t.store(work/'service.json',record);f.t.store(work/'request.json',request)
                    result=retirement.retire(f.m,'boxa',role=role)
                    retired = 'ba'
                    self.assertEqual(result['removed_disks'],['/dev/vg0/vmupd_'+c*24+'_root' for c in retired])
                    self.assertEqual(f.volumes[data]['identity'],identity)
                    self.assertEqual(len(f.volumes), 2)
                    self.assertTrue(retirement.released(f.m,*f.records[0]))
                finally:f.doCleanups()

    def test_disk_deletion_and_marker_publication_resume_from_the_same_plan(self):
        original=self.m.run
        def interrupt(argv):
            result=original(argv)
            if argv[0]=='lvremove':raise RuntimeError('lost delete reply')
            return result
        proposed=retirement.retire(self.m,'boxa',True)
        with patch.object(self.m,'run',side_effect=interrupt),self.assertRaisesRegex(RuntimeError,'lost delete'):
            retirement.retire(self.m,'boxa')
        self.assertEqual(len(self.volumes),2)
        original_store=self.t.store
        def publish(path,value):
            original_store(path,value)
            if path.name=='retired.json':raise RuntimeError('lost publication reply')
        with patch.object(self.t,'store',side_effect=publish),self.assertRaisesRegex(RuntimeError,'publication'):
            retirement.retire(self.m,'boxa')
        # The resumed run completes the same saved plan in its directory.
        self.assertTrue(retirement.retire(self.m,'boxa')['complete'])
        plans=list((self.base/'retirement').glob('*/plan.json'))
        self.assertEqual(len(plans),1)
        self.assertEqual(self.m.read(plans[0])['items'],proposed['items'])
        self.assertNotIn('plan_sha512',self.m.read(plans[0]))

    def original_infrastructure(self, role='ops', *, untagged=False):
        work,record=self.records[0]
        root='/dev/vg0/lv_'+role;data=root+'_data'
        identity={'uuid':'data','bytes':50*1024**3}
        self.volumes[root]={'identity':{'uuid':'initial-lv','bytes':(100 if role=='ops' else 50)*1024**3},'tag':'original-'+role}
        self.volumes[data]={'identity':identity,'tag':'retained'}
        original=self.base.parent/'klokast-infrastructure'/role;original.mkdir(parents=True)
        for name in ('kernel','initramfs',role+'.cfg'):(original/name).write_text(name)
        assignment={'stage':'ready','role':role,'uuid':'initial',
            'lv_uuid':'initial-lv','root_lv':root,'lv_tag':'original-'+role,
            'artifacts':{name:{'sha512':self.m.checksum(original/name)} for name in ('kernel','initramfs')}}
        if untagged:
            # The record of an adopted legacy controller root has no ownership tag.
            self.volumes[root]['tag']=''
            assignment.pop('lv_tag')
            assignment.update(origin='legacy-adoption')
        self.t.store(original/'assignment.json',assignment)
        record.update(role=role,old_disks={root:self.volumes[root]['identity'],data:identity})
        record['new_disks'][data]=identity
        request=self.m.read(work/'request.json')
        request.update(role=role,old_disks=record['old_disks'],new_disks=record['new_disks'],
            retained_disks={data:identity})
        (work/'old.cfg').write_text((original/(role+'.cfg')).read_text())
        self.t.store(work/'service.json',record);self.t.store(work/'request.json',request)
        self.m.status=lambda *args,**kwargs:{'assignment':dict(self.assignment),'pending':[],'installed':record}
        return root,data,identity,record,original

    def test_first_controller_acceptance_retires_its_original_root_only(self):
        root,data,identity,record,_=self.original_infrastructure()
        result=retirement.retire(self.m,'boxa',role='ops')
        self.assertEqual(result['removed_disks'],[root])
        self.assertEqual(self.volumes[data]['identity'],identity)
        self.assertIn(next(p for p in record['new_disks'] if p!=data),self.volumes)

    def test_first_runner_acceptance_retires_its_original_root_only(self):
        root,data,identity,record,_=self.original_infrastructure('air')
        result=retirement.retire(self.m,'boxa',role='air')
        self.assertEqual(result['removed_disks'],[root])
        self.assertEqual(self.volumes[data]['identity'],identity)
        self.assertIn(next(p for p in record['new_disks'] if p!=data),self.volumes)

    def test_recovered_controller_source_uses_its_original_boot_file_evidence(self):
        root,data,identity,_,original=self.original_infrastructure()
        record=self.m.read(original/'assignment.json')
        record['boot_config']=(original/'ops.cfg').read_text()
        self.t.store(original/'assignment.json',record)
        work,_=self.records[0]
        (work/'old.cfg').write_text('the same source rendered with other bytes')
        result=retirement.retire(self.m,'boxa',role='ops')
        self.assertEqual(result['removed_disks'],[root])
        self.assertEqual(self.volumes[data]['identity'],identity)

    def test_controller_saved_boot_file_must_match_its_own_record(self):
        root,_,_,_,original=self.original_infrastructure()
        record=self.m.read(original/'assignment.json');record['boot_config']='other content'
        self.t.store(original/'assignment.json',record)
        result=retirement.retire(self.m,'boxa',role='ops')
        self.assertEqual(result['removed_disks'],[])
        self.assertTrue(result['unknown_unchanged'])
        self.assertIn(root,self.volumes)

    def test_current_infrastructure_requires_reboot_verification_before_retirement(self):
        for role in ('ops','air'):
            with self.subTest(role=role):
                root,_,_,record,_=self.original_infrastructure(role)
                record['reboot_verification']['status']='required'
                with self.assertRaisesRegex(RuntimeError,'current '+role+' reboot verification'):
                    retirement.retire(self.m,'boxa',role=role)
                self.assertIn(root,self.volumes)

    def abandoned_infrastructure(self, role='ops'):
        root,data,identity,_,_=self.original_infrastructure(role)
        work,record=self.records[1]
        record.update(role=role,stage='abandoned',reboot_verification={'status':'required'})
        record['new_disks'][data]=identity
        record['old_disks'][data]=identity
        request=self.m.read(work/'request.json')
        request.update(role=role,new_disks=record['new_disks'],old_disks=record['old_disks'],retained_disks={data:identity})
        self.t.store(work/'service.json',record);self.t.store(work/'request.json',request)
        self.t.store(work/'journal.json',{'stage':'recovered'})
        return work,record,root,data,identity

    def test_controller_cleanup_releases_recovered_unbooted_root_and_keeps_data(self):
        work,record,root,data,identity=self.abandoned_infrastructure()
        result=retirement.retire(self.m,'boxa',role='ops')
        self.assertEqual(set(result['removed_disks']),{root,next(p for p in record['new_disks'] if p!=data)})
        self.assertEqual(self.volumes[data]['identity'],identity)
        self.assertTrue(retirement.released(self.m,work,record))
        self.assertTrue((work/'service.json').exists())

    def test_abandoned_infrastructure_needs_protected_recovery(self):
        work,record,_,data,_=self.abandoned_infrastructure()
        root=next(p for p in record['new_disks'] if p!=data)
        for stage in ('armed','stopped','booted','complete'):
            with self.subTest(stage=stage):
                self.t.store(work/'journal.json',{'stage':stage})
                proposal=retirement.retire(self.m,'boxa',True,role='ops')
                self.assertNotIn(root,[v['root_lv'] for v in proposal['items']])
                self.assertTrue(proposal['unknown_unchanged'])

    def test_active_recovery_releases_candidate_root_and_keeps_its_checked_configuration(self):
        work,record,root,data,identity=self.abandoned_infrastructure()
        self.assignment.update(operation_id=record['operation_id'],stage='recovered')
        result=retirement.retire(self.m,'boxa',role='ops')
        candidate=next(p for p in record['new_disks'] if p!=data)
        self.assertEqual(set(result['removed_disks']),{root,candidate})
        self.assertNotIn(candidate,self.volumes)
        self.assertTrue((work/'new.cfg').exists())
        self.assertEqual(self.volumes[data]['identity'],identity)
        self.assertTrue(retirement.released(self.m,work,record))

    def test_runner_cancelled_before_shutdown_releases_its_unused_root(self):
        work,record,root,data,identity=self.abandoned_infrastructure('air')
        self.assignment.update(operation_id=record['operation_id'],stage='recovered')
        result=retirement.retire(self.m,'boxa',role='air')
        candidate=next(p for p in record['new_disks'] if p!=data)
        self.assertEqual(set(result['removed_disks']),{root,candidate})
        self.assertNotIn(candidate,self.volumes)
        self.assertTrue((work/'new.cfg').exists())
        self.assertEqual(self.volumes[data]['identity'],identity)
        self.assertTrue(retirement.released(self.m,work,record))

    def test_abandoned_candidate_root_of_a_service_role_is_released_after_recovery(self):
        work,record=self.records[2]
        record.update(stage='abandoned',reboot_verification={'status':'required'})
        self.t.store(work/'service.json',record)
        self.m.status=lambda box,role,**kwargs:{'assignment':dict(self.assignment),'pending':[],'installed':self.records[1][1]}
        candidate=next(iter(record['new_disks']))
        for stage in ('armed','stopped','booted','complete'):
            with self.subTest(stage=stage):
                self.t.store(work/'journal.json',{'stage':stage})
                proposal=retirement.retire(self.m,'boxa',True)
                self.assertNotIn(candidate,[v['root_lv'] for v in proposal['items']])
                self.assertTrue(proposal['unknown_unchanged'])
        self.t.store(work/'journal.json',{'stage':'recovered'})
        result=retirement.retire(self.m,'boxa')
        self.assertEqual(set(result['removed_disks']),{candidate,next(iter(self.records[0][1]['new_disks']))})
        self.assertEqual(list(self.volumes),list(self.records[1][1]['new_disks']))
        self.assertTrue((work/'new.cfg').exists())
        self.assertTrue(retirement.released(self.m,work,record))

    def returned_first_migration(self):
        # A gateway candidate with a new data LV that the controller returned.
        operation='d'*24;work=self.base/'operations'/operation;work.mkdir()
        root='/dev/vg0/vmupd_vpn-egress_'+operation+'_root';data='/dev/vg0/vmupd_vpn-egress_'+operation+'_data'
        identity={'uuid':'d-lv','bytes':4096};stored={'uuid':'d-data','bytes':64*1024**2}
        self.volumes[root]={'identity':identity,'tag':'klokast.vm-update.'+operation+'.root'}
        self.volumes[data]={'identity':stored,'tag':'klokast.vm-update.'+operation+'.data'}
        current=self.records[2][1]
        record={'kind':'klokast.vm-service-update.v1','box':'boxa','role':'vpn-egress','operation_id':operation,'image':operation,
                'old_uuid':current['new_uuid'],'old_disks':current['new_disks'],'new_uuid':'d-uuid','new_disks':{root:identity,data:stored},
                'stage':'abandoned','reboot_verification':{'status':'required'}}
        for name in ('kernel','initramfs','new.cfg'):(work/name).write_text('d'+name)
        sha=self.m.checksum
        request=dict(record,retained_disks={data:stored},new_config_sha512=sha(work/'new.cfg'),
                     new_artifacts={str(work/name):{'sha512':sha(work/name)} for name in ('kernel','initramfs')})
        self.t.store(work/'service.json',record);self.t.store(work/'request.json',request)
        self.t.store(work/'journal.json',{'stage':'recovered','returned_from':'tested'})
        return work,record,root,data,stored

    def test_a_returned_first_migration_releases_its_new_data_lv(self):
        work,record,root,data,_=self.returned_first_migration()
        result=retirement.retire(self.m,'boxa')
        self.assertIn(root,result['removed_disks']);self.assertIn(data,result['removed_disks'])
        self.assertEqual(list(self.volumes),list(self.records[2][1]['new_disks']))
        self.assertFalse(result['unknown_unchanged'])
        self.assertTrue(retirement.released(self.m,work,record))
        self.assertFalse(retirement.retire(self.m,'boxa')['removed_disks'])

    def test_a_data_lv_kept_by_an_earlier_retirement_is_released(self):
        work,record,root,data,stored=self.returned_first_migration()
        retirement.retire(self.m,'boxa')
        # The proof of the retirement before this rule: the root only.
        proof=self.m.read(work/'retired.json')
        for key in ('data_lv','data_identity','data_tag'):proof.pop(key)
        self.t.store(work/'retired.json',proof)
        self.volumes[data]={'identity':stored,'tag':'klokast.vm-update.'+record['operation_id']+'.data'}
        self.assertTrue(retirement.released(self.m,work,record))
        result=retirement.retire(self.m,'boxa')
        self.assertEqual(result['removed_disks'],[root,data])
        self.assertNotIn(data,self.volumes)
        self.assertEqual(self.m.read(work/'retired.json')['data_lv'],data)
        self.assertTrue(retirement.released(self.m,work,record))
        self.assertTrue((work/'new.cfg').exists())

    def test_a_returned_candidate_keeps_the_data_lv_that_it_shares(self):
        work,record,root,data,stored=self.returned_first_migration()
        request=self.m.read(work/'request.json')
        request['old_disks']=dict(request['old_disks'],**{data:stored})
        self.t.store(work/'request.json',request)
        result=retirement.retire(self.m,'boxa')
        self.assertIn(root,result['removed_disks']);self.assertNotIn(data,result['removed_disks'])
        self.assertIn(data,self.volumes)

    def test_only_a_gateway_candidate_releases_its_new_data_lv(self):
        work,record,root,data,_=self.returned_first_migration()
        request=self.m.read(work/'request.json')
        self.assertEqual(retirement.candidate_data(self.m,record,request,set())['data_lv'],data)
        for role in ('bak','dmz','iot','router','ops','air'):
            with self.subTest(role=role):
                self.assertEqual(retirement.candidate_data(self.m,dict(record,role=role),dict(request,role=role),set()),{})

    def test_another_tag_keeps_the_candidate_data_lv(self):
        work,record,root,data,_=self.returned_first_migration()
        self.volumes[data]['tag']='retained'
        proposal=retirement.retire(self.m,'boxa',True)
        self.assertNotIn(root,[v['root_lv'] for v in proposal['items']])
        self.assertIn(str(work),[v['resource'] for v in proposal['unknown_unchanged']])

    def test_changed_retained_candidate_configuration_blocks_release(self):
        work,record,_,_,_=self.abandoned_infrastructure()
        retirement.retire(self.m,'boxa',role='ops')
        (work/'new.cfg').write_text('changed after root deletion')
        with self.assertRaisesRegex(RuntimeError,'audit configuration changed'):
            retirement.released(self.m,work,record)

    def test_proof_from_before_the_stored_content_keeps_its_digest_check(self):
        work,record,_,_,_=self.abandoned_infrastructure()
        retirement.retire(self.m,'boxa',role='ops')
        proof=self.m.read(work/'retired.json');config=work/'new.cfg'
        self.assertEqual(proof['audit_files']['new.cfg']['content'],config.read_text())
        proof['audit_files']['new.cfg']={'sha512':self.m.checksum(config),'bytes':config.stat().st_size}
        self.t.store(work/'retired.json',proof)
        self.assertTrue(retirement.released(self.m,work,record))
        config.write_text('changed after root deletion')
        with self.assertRaisesRegex(RuntimeError,'audit configuration changed'):
            retirement.released(self.m,work,record)

    def test_plan_holds_the_configuration_content_and_apply_refuses_a_change(self):
        proposal=retirement.retire(self.m,'boxa',True)
        item=proposal['items'][0];work=Path(item['work'])
        self.assertEqual(item['files']['new.cfg'],{'content':(work/'new.cfg').read_text(),'bytes':(work/'new.cfg').stat().st_size})
        self.assertIn('sha512',item['files']['kernel'])
        (work/'new.cfg').write_text('changed after the plan')
        with self.assertRaisesRegex(RuntimeError,'boot file changed during deletion'):
            retirement.apply(self.m,proposal)

    def test_recovery_record_change_stops_saved_controller_cleanup(self):
        work,record,_,data,_=self.abandoned_infrastructure()
        proposal=retirement.retire(self.m,'boxa',True,role='ops')
        saved=self.base/'retirement-ops'/('a'*24);saved.mkdir()
        self.t.store(saved/'plan.json',{k:v for k,v in proposal.items() if k!='state'})
        self.t.store(work/'journal.json',{'stage':'booted'})
        with self.assertRaisesRegex(RuntimeError,'audit record changed'):
            retirement.retire(self.m,'boxa',role='ops')
        self.assertIn(next(p for p in record['new_disks'] if p!=data),self.volumes)

    def test_retired_original_records_are_deleted_after_the_common_update_owns_the_vm(self):
        root,_,_,_,original=self.original_infrastructure()
        (self.base/'active').mkdir(exist_ok=True);self.t.store(self.base/'active'/'ops.json',{'operation_id':'0'*24})
        result=retirement.retire(self.m,'boxa',role='ops')
        self.assertEqual(result['removed_disks'],[root])
        self.assertEqual(result['removed_records'],[str(original)])
        self.assertFalse(original.exists())
        # A later run finds no original records and changes nothing more.
        self.assertNotIn('removed_records',retirement.retire(self.m,'boxa',role='ops'))

    def test_original_records_stay_until_their_root_is_retired(self):
        root,_,_,_,original=self.original_infrastructure(untagged=True)
        (self.base/'active').mkdir(exist_ok=True);self.t.store(self.base/'active'/'ops.json',{'operation_id':'0'*24})
        self.assertNotIn('removed_records',retirement.retire(self.m,'boxa',role='ops'))
        self.assertIn(root,self.volumes)
        self.assertTrue((original/'assignment.json').exists())
        # A proof of another root never deletes the records.
        self.t.store(original/'retired.json',{'root_lv':'/dev/vg0/lv_other'})
        with self.assertRaisesRegex(RuntimeError,'names another root'):
            retirement.remove_retired_original(self.m,'ops')

    def test_an_untagged_original_root_is_left_unchanged(self):
        root,_,_,_,_=self.original_infrastructure(untagged=True)
        proposal=retirement.retire(self.m,'boxa',True,role='ops')
        self.assertEqual(proposal['items'],[])
        self.assertIn('lacks protected ownership evidence',str(proposal['unknown_unchanged']))
        retirement.retire(self.m,'boxa',role='ops')
        self.assertIn(root,self.volumes)

    def test_reused_lv_name_stops_interrupted_deletion(self):
        original=self.m.run
        def interrupt(argv):
            result=original(argv)
            if argv[0]=='lvremove':raise RuntimeError('lost reply')
            return result
        with patch.object(self.m,'run',side_effect=interrupt),self.assertRaises(RuntimeError):retirement.retire(self.m,'boxa')
        root=next(iter(self.records[0][1]['new_disks']));self.volumes[root]={'identity':{'uuid':'foreign','bytes':4096},'tag':'foreign'}
        with self.assertRaisesRegex(RuntimeError,'UUID or ownership'):retirement.retire(self.m,'boxa')
        self.assertFalse((self.records[0][0]/'retired.json').exists())

    def test_live_reference_and_ownership_conflict_preserve_generation(self):
        root=next(iter(self.records[0][1]['new_disks']))
        for kind in ('live','foreign'):
            with self.subTest(kind=kind):
                (self.live if kind=='live' else self.foreign).add(root)
                proposal=retirement.retire(self.m,'boxa',True)
                self.assertNotIn(root,[v['root_lv'] for v in proposal['items']]);self.assertTrue(proposal['unknown_unchanged'])
                self.live.clear();self.foreign.clear()
        self.assertEqual(len(self.volumes),3)

    def test_changed_boot_file_and_incomplete_operations_are_preserved(self):
        (self.records[0][0]/'kernel').write_text('changed')
        self.assertNotIn(next(iter(self.records[0][1]['new_disks'])),[v['root_lv'] for v in retirement.retire(self.m,'boxa',True)['items']])
        with patch.object(self.m,'status',return_value={'pending':[{}]}),self.assertRaisesRegex(RuntimeError,'incomplete'):
            retirement.retire(self.m,'boxa',True)

    def test_current_assignment_change_stops_saved_plan_replay(self):
        proposal=retirement.retire(self.m,'boxa',True)
        work=self.base/'retirement'/('a'*24);work.mkdir();self.t.store(work/'plan.json',{k:v for k,v in proposal.items() if k!='state'})
        self.assignment['operation_id']='different'
        with self.assertRaisesRegex(RuntimeError,'assignment changed'):retirement.retire(self.m,'boxa')

    def test_unknown_resource_is_reported_and_not_deleted(self):
        root='/dev/vg0/vmupd_'+'d'*24+'_root';self.volumes[root]={'identity':{'uuid':'unknown','bytes':4096},'tag':'foreign'}
        result=retirement.retire(self.m,'boxa')
        self.assertIn(root,self.volumes);self.assertTrue(any(v['resource']==root for v in result['unknown_unchanged']))
