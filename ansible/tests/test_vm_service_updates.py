"""Service replacement decisions and evidence, without live infrastructure."""
import contextlib
import copy
import io
import json
import subprocess
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from test_infrastructure_guest import load, ROOT
import vm_service_probe as probe
import vm_service_updates as updates
import vm_service_runtime as service
import vm_service_execution as execution
import air_maintenance


class DNSReplacementInputs(unittest.TestCase):
    def test_tailscale_dns_health_is_read_after_a_fresh_lookup(self):
        # Tailscale keeps a failed forward in Health until a later forward
        # succeeds; an idle guest would otherwise report an old outage.
        gateway = (ROOT / 'ansible/playbooks/69-vpn-egress-verify.yml').read_text()
        for text in (probe.ROOT, gateway):
            self.assertLess(text.index("getaddrinfo('controlplane.tailscale.com', 443)"),
                            text.index('Tailscale DNS health failed after a lookup: '))
            self.assertEqual(text.count("get('Health', [])"), 1)


class InfrastructureAuthority(unittest.TestCase):
    def test_failed_deletion_of_older_roots_is_reported_without_failing_the_update(self):
        with patch.object(updates,'step',side_effect=RuntimeError('service step failed: retire')), \
                patch.object(updates,'progress'):
            result=updates.retire_older('boxa','air')
        self.assertEqual(result['state'],'deferred')
        self.assertEqual(result['retry'],'ansible/bin/platform-update update --box boxa --role air --retire-older')

    def test_an_accepted_replacement_deletes_the_images_of_the_older_roots(self):
        deleted={'kept_image':'e'*24,'removed_images':['d'*24],'unknown_unchanged':[],'log':'/l'}
        with patch.object(updates,'delete_unused_images',return_value=deleted) as images:
            self.assertEqual(updates.superseded_images('boxa','router'),dict(deleted,state='complete'))
        images.assert_called_once_with('boxa','router','superseded')
        with patch.object(updates,'delete_unused_images',side_effect=RuntimeError('build lock is held')), \
                patch.object(updates,'step',return_value={'assignment':{'stage':'complete'},'installed':{'image':'e'*24}}), \
                patch('sys.stderr') as stderr:
            result=updates.superseded_images('boxa','router')
        self.assertEqual(result['state'],'deferred'); self.assertEqual(result['error'],'build lock is held')
        self.assertEqual(result['retry'],'ansible/bin/platform-update cleanup --box boxa --profile router-alpine-v3 --keep-image '+'e'*24)
        self.assertIn('build lock is held; delete them on boxa-ops with:',''.join(c.args[0] for c in stderr.write.call_args_list))

    def test_only_a_complete_retirement_deletes_images(self):
        for role, retirement, expected in (('air', 'complete', True), ('air', 'deferred', False), ('ops', 'complete', True),
                                           ('router', 'deferred', False), ('vpn-egress', 'complete', True)):
            with self.subTest(role=role, retirement=retirement), \
                    patch.object(updates,'retire_older',return_value={'state':retirement}), \
                    patch.object(updates,'superseded_images',return_value={'state':'complete'}) as images, \
                    patch.object(updates,'superseded_snapshots',return_value={'state':'complete','removed':[]}) as snapshots:
                result={}
                updates.after_replacement('boxa',role,result)
                self.assertEqual(result['retirement'],{'state':retirement})
                self.assertEqual(images.called,expected); self.assertEqual('images' in result,expected)
                # The frozen inputs are dead once the replacement is accepted, whatever the retirement.
                snapshots.assert_called_once_with('boxa',role); self.assertEqual(result['snapshots']['state'],'complete')

    def test_an_accepted_replacement_deletes_the_frozen_inputs_of_its_box_and_role(self):
        import tempfile
        root=Path(tempfile.mkdtemp()); self.addCleanup(__import__('shutil').rmtree,root)
        def snapshot(token, box, role):
            work=root/token; (work/'public/ansible').mkdir(parents=True); (work/'inventory').mkdir()
            (work/'inventory/group_vars').symlink_to(work/'public/ansible')
            (work/'manifest.json').write_text('{}'); (work/'execution.log').write_text('native output\n')
            (work/'operation.json').write_text(json.dumps({'box':box,'role':role,'operation_id':'f'*24,'inputs_sha512':'0'*128}))
            return work
        old=snapshot('a'*24,'boxa','router'); failed=snapshot('b'*24,'boxa','router')
        other_role=snapshot('c'*24,'boxa','ops'); other_box=snapshot('d'*24,'boxb','router')
        (root/'notes').mkdir(); (root/('e'*24)).symlink_to(other_role)
        result=updates.superseded_snapshots('boxa','router',root)
        self.assertEqual(result,{'state':'complete','removed':['a'*24,'b'*24]})
        for work in (old,failed):
            self.assertEqual(sorted(p.name for p in work.iterdir()),['execution.log'])
        for work in (other_role,other_box):
            self.assertEqual(sorted(p.name for p in work.iterdir()),['execution.log','inventory','manifest.json','operation.json','public'])
        # A second run finds no operation file and removes nothing more.
        self.assertEqual(updates.superseded_snapshots('boxa','router',root),{'state':'complete','removed':[]})
        (other_box/'operation.json').write_text('{not json')
        with patch('sys.stderr') as stderr:
            result=updates.superseded_snapshots('boxb','router',root)
        self.assertEqual(result['state'],'deferred'); self.assertIn('Expecting property name',result['error'])
        self.assertIn('the next accepted replacement of boxb-router deletes them',''.join(c.args[0] for c in stderr.write.call_args_list))

    def test_the_guardian_replaces_ops_and_the_owner_replaces_the_other_vms(self):
        import authority_fixture
        instance=authority_fixture.instance(('boxa','boxb'),airunners=['boxa-air','boxb-air'])
        view=authority_fixture.view('boxa',instance)
        self.assertIsNone(service.target(view,'boxb','ops'))
        self.assertIsNone(service.target(view,'boxa','air'))
        for box,role,message in (('boxa','ops','belong to its guardian boxb-ops'),('boxb','air','belongs to boxb-ops')):
            with self.assertRaisesRegex(RuntimeError,message):service.target(view,box,role)
        view=authority_fixture.view('boxb',instance)
        with self.assertRaisesRegex(RuntimeError,'belong to its guardian boxa-ops'):service.target(view,'boxb','ops')
        # A Platform with one controller cannot replace its ops VM yet.
        view=authority_fixture.view('boxa',authority_fixture.instance(('boxa',),airunners=[]))
        with self.assertRaisesRegex(RuntimeError,'has no guardian'):service.target(view,'boxa','ops')

    def test_infrastructure_source_compares_the_recorded_boot_content(self):
        import tempfile
        from types import SimpleNamespace
        import vm_infrastructure_source as source
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);base=root/'klokast-infrastructure'/'ops';base.mkdir(parents=True)
            xen=root/'xen';xen.mkdir();text="name = 'ops'\n"
            for directory in (base,xen):(directory/'ops.cfg').write_text(text)
            assignment={'box':'boxa','role':'ops','stage':'ready','uuid':'u','lv_uuid':'lv',
                        'artifacts':{'kernel':'k','initramfs':'i'},'boot_config':text}
            (base/'assignment.json').write_text(json.dumps(assignment))
            t=SimpleNamespace(BASE=root/'klokast-vm-updates',XEN=xen,secure=lambda path:path,digest=lambda value:'d',
                              Native=lambda:SimpleNamespace(artifact=lambda path:'k' if path.endswith('kernel') else 'i'),
                              configuration=lambda content,role,identity:({},['/dev/vg0/lv_ops']))
            engine=SimpleNamespace(t=t,read=lambda path:json.loads(path.read_text()),owned=lambda path,*a:{'uuid':'lv'})
            self.assertEqual(source.source(engine,'boxa','ops')['boot_config'],text)
            for directory in (base,xen):(directory/'ops.cfg').write_text(text+'memory = 8192\n')
            with self.assertRaisesRegex(RuntimeError,'boot configuration differs'):
                source.source(engine,'boxa','ops')

    def test_recovered_infrastructure_uses_the_verified_old_generation(self):
        from types import SimpleNamespace
        import vm_infrastructure_source as source
        disks={'/dev/vg0/old-root':{'uuid':'root-id','bytes':8192}}
        tx=SimpleNamespace(journal={'stage':'recovered'},
            request={'old_uuid':'old','old_disks':disks,'new_uuid':'candidate','new_disks':{}},
            assigned=lambda side, content: content==(b'old boot' if side=='old' else b'new boot'))
        tx.published=lambda: (tx,'old') if tx.journal['stage'] in ('recovered','failed') else None
        engine=SimpleNamespace(t=SimpleNamespace(current_assignment=lambda *a,**k: contextlib.nullcontext(tx)))
        boot=b'old boot'
        config={'infrastructure_source':None,'before':{'retained_uuid':None}}
        source.require(engine,'boxa','ops',config,'old',disks,boot)
        for identity, selected, content in (('candidate',disks,boot),('old',{},boot),('old',disks,b'other boot')):
            with self.assertRaisesRegex(RuntimeError,'recovered or failed common assignment'):
                source.require(engine,'boxa','ops',config,identity,selected,content)
        # A failed operation selects the last accepted generation, its old side.
        tx.journal['stage']='failed'
        source.require(engine,'boxa','ops',config,'old',disks,boot)
        tx.journal['stage']='booted'
        with self.assertRaisesRegex(RuntimeError,'recovered or failed common assignment'):
            source.require(engine,'boxa','ops',config,'old',disks,boot)


class StepErrors(unittest.TestCase):
    def run_step(self, error_text):
        def playbook(argv, **kwargs):
            variables = json.loads(Path(argv[argv.index('-e') + 1][1:]).read_text())
            if error_text is not None:
                Path(variables['service_result_path'] + '.error').write_text(error_text)
            return type('Result', (), {'returncode': 2})()
        with patch.object(service, 'authority', return_value=None), \
                patch.object(service.inputs, 'save', side_effect=lambda path, value: Path(path).write_text(json.dumps(value))), \
                patch.object(service.subprocess, 'run', side_effect=playbook):
            with self.assertRaises(RuntimeError) as caught:
                service.step('boxa', 'air', 'advance', operation='a' * 24)
        return str(caught.exception)

    def test_a_failed_step_names_the_native_error(self):
        message = self.run_step('vm-service-update: service finalizer failed: service configuration changed\x1b[0m')
        self.assertIn('service step failed on boxa-dom0: advance: vm-service-update: service finalizer failed: '
                      'service configuration changed?[0m', message)
        self.assertIn('ansible-playbook exit status 2 before the step ran', self.run_step(None))

    def test_the_playbook_publishes_the_native_error(self):
        import yaml
        play = yaml.safe_load((ROOT / 'ansible/playbooks/74-vm-service-update.yml').read_text())[0]
        block = next(t for t in play['tasks'] if 'rescue' in t)
        publish = block['rescue'][0]['ansible.builtin.copy']
        self.assertEqual(publish['dest'], '{{ service_result_path }}.error')
        self.assertIn('ansible_failed_result.stderr', publish['content'])
        self.assertIn('ansible.builtin.fail', block['rescue'][1])


class ServiceDecisions(unittest.TestCase):
    def setUp(self):
        self.before = {'identity':{'tailscale':'retained'},'accounts':{'neo':[1000,1000],'vpn-egress':[102,103]},'service_group':103,
                       'workloads':{'containers':['kept']},'kernel':'6.test','packages_sha512':'f'*128,
                       'retained_uuid':'11111111-2222-3333-4444-555555555555','kernel_modules':True,'online':True,'firewall':True,'service':'vpn-egress'}
        self.record = {'box':'boxa','role':'vpn-egress','image':'a'*24,'operation_id':'b'*24,'new_uuid':'new',
                       'requested_configuration':{'engine_commit':'old','instance_commit':'old','configuration_sha512':'d'*128,'before':self.before,'source_files':{},'image_evidence':{'kernel_release':'6.test','packages_sha512':'f'*128}}}
        self.after = dict(self.before,xen_uuid='new',copy={'kind':'klokast.vm-service-state.v1','box':'boxa','role':'vpn-egress','copy_verified':True,'source_files':{}})
        for target,name,value in ((updates,'authority','running'),(updates.inputs,'revision','c'*40),
                (updates,'step',{'pending':[],'installed':self.record}),(probe,'probe',self.after)):
            p=patch.object(target,name,return_value=value);m=p.start();self.addCleanup(p.stop);setattr(self,name,m)
            if name in ('authority','step'):
                p=patch.object(service,name,m);p.start();self.addCleanup(p.stop)
        p=patch.object(updates.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext);p.start();self.addCleanup(p.stop)
        p=patch.object(updates,'finish_frozen',side_effect=updates.finish);p.start();self.addCleanup(p.stop)
        p=patch.object(updates.configuration_identity,'describe',return_value=('d'*128,{'role vm-dns':'e'*128}));self.identity=p.start();self.addCleanup(p.stop)

    def test_runner_busy_skips_before_any_image_or_disk_work(self):
        with patch.object(air_maintenance,'remote',return_value={'idle':False,'busy_pids':[123,456],'hold_seconds':1800}), \
                patch.object(updates.images,'local_action') as image:
            result=updates.execute('boxa','air')
        self.assertEqual(result['state'],'skipped');self.assertEqual(result['busy_processes'],2)
        # Only the read-only dom0 status, which tells if the runner is fenced, precedes the idle check.
        self.assertEqual([call.args[2] for call in self.step.call_args_list],['status'])
        image.assert_not_called();self.revision.assert_not_called()

    def test_idle_runner_preparation_only_probes_the_target(self):
        with patch.object(air_maintenance,'remote',return_value={'idle':True,'maintenance':False}) as remote:
            result=updates.execute('boxa','air',dry_run=True)
        self.assertEqual(result['state'],'planned')
        remote.assert_called_once_with('boxa','image-idle')
        self.assertEqual([call.args[:3] for call in self.step.call_args_list],[('boxa','air','status')])

    def test_runner_becoming_busy_never_stops_even_with_maintenance(self):
        for maintenance in (False, True):
            self.step.reset_mock()
            self.step.return_value={'journal':{'stage':'armed'}}
            with patch.object(air_maintenance,'before_stop',side_effect=RuntimeError('runner busy')):
                with self.assertRaisesRegex(RuntimeError,'runner busy.*resume with'):
                    execution.finish('boxa','air',Path('/frozen'),
                        {'service_configuration':{'maintenance':maintenance},'service_receipt':{}},{},'a'*24,'b'*24,'c'*128)
            # The status read finds no booted candidate, so nothing is fenced.
            self.assertEqual([call.args[2] for call in self.step.call_args_list],['prepare','status'])

    def test_missing_workspace_is_reported_without_failing_the_release(self):
        import io
        for released,expected in (({'cleared':True,'workspace':'not restored: checkpoint missing'},
                                    {'workspace':'not restored: checkpoint missing'}),
                                   ({'cleared':True,'workspace':'restored'},{}),({'cleared':True},{})):
            with self.subTest(expected=expected),patch.object(air_maintenance,'release',return_value=released), \
                    patch('sys.stderr',new_callable=io.StringIO) as err:
                self.assertEqual(execution.release_runner('boxa','a'*24),expected)
            self.assertEqual('codex resume' in err.getvalue(),bool(expected))

    def test_closure_of_an_ended_replacement_opens_the_runner_before_the_new_one(self):
        closed={'idle':False,'busy_pids':[123],'hold_seconds':0,'reservation':{'operation':'a'*24,'owner':'air'}}
        with patch.object(air_maintenance,'remote',return_value=closed), \
                patch.object(air_maintenance,'reopen',return_value=None) as reopen:
            result=updates.execute('boxa','air')
        # The VM journal has no pending replacement, so the closure has ended.
        reopen.assert_called_once_with('boxa','air',closed['reservation'])
        self.assertEqual(result['reason'],updates.RUNNER_BUSY)

    def test_closure_of_a_pending_replacement_names_its_resume(self):
        self.step.return_value={'pending':[{'operation_id':'a'*24,'box':'boxa','role':'air'}],'installed':self.record}
        closed={'idle':True,'reservation':{'operation':'a'*24,'owner':'air'}}
        with patch.object(air_maintenance,'remote',return_value=closed),patch.object(air_maintenance,'reopen') as reopen:
            with self.assertRaisesRegex(RuntimeError,'incomplete service update; resume with'):
                updates.execute('boxa','air')
        reopen.assert_not_called()

    def test_closure_of_a_dom0_update_skips_the_replacement(self):
        closed={'idle':True,'reservation':{'operation':'c'*24,'owner':'dom0'}}
        with patch.object(air_maintenance,'remote',return_value=closed),patch.object(air_maintenance,'release') as release:
            result=updates.execute('boxa','air')
        self.assertEqual((result['state'],result['reason']),
                         ('skipped','runner is closed for dom0 update operation '+'c'*24+'; resume that operation first'))
        release.assert_not_called()
        self.assertEqual([call.args[2] for call in self.step.call_args_list],['status'])

    def test_fenced_runner_is_replaced_from_recorded_evidence_without_runner_access(self):
        failed={'operation_id':'f'*24,'box':'boxa','role':'air','requested_configuration':{'before':self.before}}
        self.step.return_value={'pending':[],'installed':None,'failed':failed,
                                'assignment':{'operation_id':'f'*24,'stage':'failed','selection':'fenced'}}
        with patch.object(air_maintenance,'remote') as remote,patch.object(updates.vm_service_probe,'probe') as live, \
                patch.object(updates.images,'local_action',side_effect=RuntimeError('image build reached')):
            with self.assertRaisesRegex(RuntimeError,'image build reached'):
                updates.execute('boxa','air')
        remote.assert_not_called();live.assert_not_called()
        for options in ({'resume':'f'*24},{'migrate_root_data':True}):
            with self.subTest(options=options),self.assertRaisesRegex(RuntimeError,'is fenced after operation'):
                updates.execute('boxa','air',**options)

    def test_fence_selects_only_a_booted_current_candidate(self):
        operation={'operation_id':'a'*24,'box':'boxa','role':'air'}
        def observed(stage,current='a'*24):
            return {'pending':[operation],'operation':operation,'assignment':{'operation_id':current,'stage':stage}}
        deleted={'kept_image':'e'*24,'removed_images':['d'*24]}
        # A failed operation is fenced again: dom0 selects the last accepted root and deletes what remains.
        for stage in ('booted','starting','tested','failed'):
            self.step.reset_mock();self.step.side_effect=[observed(stage),{'retirement':{'removed_disks':['/dev/vg0/failed']}}]
            with patch.object(updates,'delete_unused_images',return_value=deleted) as images:
                result=updates.execute('boxa','air',resume='a'*24,fence=True)
            self.assertEqual((result['state'],result['removed_disks'],result['images']),('failed',['/dev/vg0/failed'],deleted))
            self.assertEqual([call.args[2] for call in self.step.call_args_list],['status','fence'])
            images.assert_called_once_with('boxa','air','failed')
        for value,message in ((observed('stopped'),'only a booted candidate'),(observed('booted','b'*24),'current operation')):
            self.step.side_effect=[value]
            with self.subTest(message=message),self.assertRaisesRegex(RuntimeError,message):
                updates.execute('boxa','air',resume='a'*24,fence=True)
        self.step.side_effect=None
        with self.assertRaisesRegex(RuntimeError,'runner candidate'):updates.execute('boxa','vpn-egress',resume='a'*24,fence=True)
        with self.assertRaisesRegex(RuntimeError,'requires --resume'):updates.execute('boxa','air',fence=True)

    def test_unused_images_are_deleted_on_the_owner_and_the_image_of_the_accepted_root_is_kept(self):
        done={'status':'complete','retired_candidates':['d'*24],'unknown_unchanged':[],'log':'/cleanup.log'}
        # A failed runner selects its accepted root again; a complete assignment runs it.
        for role, status in (('air', {'assignment':{'stage':'failed'},'accepted':{'image':'e'*24},'installed':{'image':'f'*24}}),
                             ('router', {'assignment':{'stage':'complete'},'installed':{'image':'e'*24}}),
                             ('vpn-egress', {'assignment':{'stage':'complete'},'installed':{'image':'e'*24}})):
            self.step.return_value=status
            with self.subTest(role=role), patch.object(updates.inputs,'revision',return_value='c'*40), \
                    patch.object(updates.images,'local_action',return_value=done) as cleanup:
                self.assertEqual(updates.delete_unused_images('boxa',role,'superseded')['removed_images'],['d'*24])
                cleanup.assert_called_once_with('boxa',updates.profile(role),'c'*40,'cleanup','e'*24)
        refused={'status':'deferred','complete':False,'log':'/cleanup.log','error':'dom0 refused the plan'}
        with patch.object(updates.inputs,'revision',return_value='c'*40), patch.object(updates.images,'local_action',return_value=refused):
            with self.assertRaisesRegex(RuntimeError,'images failed: dom0 refused the plan; log: /cleanup.log'):
                updates.delete_unused_images('boxa','air','failed')
        for status in ({'assignment':{'stage':'failed'},'accepted':None}, {'assignment':{'stage':'booted'},'installed':{'image':'e'*24}}, {}):
            self.step.return_value=status
            with self.assertRaisesRegex(RuntimeError,'no image was deleted'):updates.delete_unused_images('boxa','air','failed')

    def test_a_deferred_remote_cleanup_keeps_its_reported_error(self):
        failed=subprocess.CompletedProcess([], 1, '{"error":"dom0 refused the plan","status":"deferred"}', 'progress line\n')
        with patch.object(updates.images.subprocess,'run',return_value=failed), \
                patch.object(updates.images.socket,'gethostname',return_value='boxb-ops'), patch('sys.stderr'):
            with self.assertRaisesRegex(RuntimeError,'local image cleanup failed: dom0 refused the plan; progress line'):
                updates.images.local_action('boxa','air-alpine-v1','c'*40,'cleanup','e'*24)

    def test_a_fenced_attempt_deletes_its_image_and_keeps_the_native_error(self):
        self.step.return_value={'assignment':{'operation_id':'a'*24,'stage':'failed'}}
        with patch.object(updates,'delete_unused_images',return_value={'kept_image':'e'*24,'removed_images':['d'*24]}):
            self.assertEqual(updates.failed_images('boxa','air','a'*24),'; deleted images: '+'d'*24+'; kept image '+'e'*24)
        with patch.object(updates,'delete_unused_images',side_effect=RuntimeError('build lock is held')):
            self.assertIn('also failed: build lock is held; delete it with:',updates.failed_images('boxa','air','a'*24))
        # Another operation, an unfenced attempt or another role deletes nothing.
        with patch.object(updates,'delete_unused_images') as images:
            self.assertEqual(updates.failed_images('boxa','air','b'*24),'')
            self.step.return_value={'assignment':{'operation_id':'a'*24,'stage':'recovered'}}
            self.assertEqual(updates.failed_images('boxa','air','a'*24),'')
            self.assertEqual(updates.failed_images('boxa','ops','a'*24),'')
        images.assert_not_called()

    def test_a_gateway_update_sends_no_step_while_the_old_gateway_is_stopped(self):
        config={'vpn_service':{},'before':{}}
        variables={'service_configuration':config,'service_receipt':{},'vpn_network':{'view':True}}
        journal={'stage':'armed','deadline':0,'recovery_seconds':0}
        for window_end,closing in (('recovered','abandon'),('booted','return')):
            actions=[];statuses=iter([RuntimeError('UNREACHABLE: no Tailnet path'),
                                      {'assignment':{'operation_id':'a'*24,'stage':'stopped'}},
                                      {'assignment':{'operation_id':'a'*24,'stage':window_end},
                                       'operation':{'window_error':'the offline window failed at stage stopped: native text'}},
                                      {'assignment':{'operation_id':'a'*24,'stage':window_end}}])
            def step(box,role,action,**kwargs):
                actions.append(action)
                if action=='status':
                    value=next(statuses)
                    if isinstance(value,Exception):raise value
                    return value
                if action=='prepare':return {}
                if action=='advance' and actions.count('advance')==1:return {'journal':journal}
                if action=='advance':return {'journal':{'stage':'booted'},'reboot_verification':{'status':'complete'}}
                return {'journal':journal}
            self.step.side_effect=step
            with self.subTest(window_end=window_end), \
                 patch.object(execution,'reconcile_vpn_network') as network, \
                 patch.object(execution.vpn_egress_provisioning,'require_network_authority'), \
                 patch.object(execution.service,'wait_probe',side_effect=RuntimeError('probe failed')), \
                 patch.object(execution.time,'sleep'), patch.object(execution,'progress'):
                with self.assertRaisesRegex(RuntimeError,'runs its previous root again, and the operation is closed') as caught:
                    execution.finish('boxa','vpn-egress',Path('/frozen'),variables,{},'a'*24,'b'*24,'c'*128)
            network.assert_called_once()
            # The network converges before the stop; nothing configures the guest after boot.
            expected=['prepare','advance','window','status','status','status']
            if window_end=='booted':expected+=['advance','status']
            else:expected+=['status']
            self.assertEqual(actions,expected+[closing])
            self.assertIn('native text' if window_end=='recovered' else 'probe failed',str(caught.exception))

    def test_return_selects_only_a_booted_current_candidate_of_a_network_role(self):
        operation={'operation_id':'a'*24,'box':'boxa','role':'vpn-egress'}
        def observed(stage,current='a'*24,pending=True):
            return {'pending':[operation] if pending else [],'operation':operation,'assignment':{'operation_id':current,'stage':stage}}
        for stage in ('booted','starting','tested','recovered'):
            self.step.reset_mock();self.step.side_effect=[observed(stage),{}]
            result=updates.execute('boxa','vpn-egress',resume='a'*24,return_previous=True)
            self.assertEqual(result['state'],'recovered')
            self.assertIn('Fix the cause',result['reason'])
            self.assertEqual([call.args[2] for call in self.step.call_args_list],['status','return'])
        # A closed return needs no step.
        self.step.reset_mock();self.step.side_effect=[observed('recovered',pending=False)]
        self.assertEqual(updates.execute('boxa','vpn-egress',resume='a'*24,return_previous=True)['state'],'recovered')
        self.assertEqual([call.args[2] for call in self.step.call_args_list],['status'])
        for value,message in ((observed('accepted'),'only a booted candidate'),(observed('booted','b'*24),'current operation')):
            self.step.side_effect=[value]
            with self.subTest(message=message),self.assertRaisesRegex(RuntimeError,message):
                updates.execute('boxa','vpn-egress',resume='a'*24,return_previous=True)
        self.step.side_effect=None
        with self.assertRaisesRegex(RuntimeError,'router, VPN gateway or controller'):
            updates.execute('boxa','air',resume='a'*24,return_previous=True)
        with self.assertRaisesRegex(RuntimeError,'requires --resume'):updates.execute('boxa','vpn-egress',return_previous=True)

    def test_failed_check_after_boot_fences_the_runner_candidate(self):
        booted={'journal':{'stage':'booted'}}
        status={'assignment':{'operation_id':'a'*24,'stage':'booted'}}
        self.step.side_effect=lambda box,role,action,**k:{'prepare':booted,'advance':booted,'status':status,'fence':{}}[action]
        import vm_control_updates
        with patch.object(vm_control_updates,'configure',side_effect=RuntimeError('verification failed')), \
                patch.object(execution,'reconcile_vpn_network'):
            with self.assertRaisesRegex(RuntimeError,'verification failed; the candidate is fenced') as caught:
                execution.finish('boxa','air',Path('/frozen'),{'service_configuration':{},'service_receipt':{}},{},'a'*24,'b'*24,'c'*128)
        self.assertNotIn('--resume',str(caught.exception))
        self.assertIn('fence',[call.args[2] for call in self.step.call_args_list])

    def test_resume_after_boot_fences_instead_of_configuring_again(self):
        booted={'journal':{'stage':'booted'}}
        status={'assignment':{'operation_id':'a'*24,'stage':'booted'}}
        self.step.side_effect=lambda box,role,action,**k:{'prepare':booted,'status':status,'fence':{}}[action]
        import vm_control_updates
        with patch.object(vm_control_updates,'configure') as configure:
            with self.assertRaisesRegex(RuntimeError,'booted before this resume; the candidate is fenced'):
                execution.finish('boxa','air',Path('/frozen'),{'service_configuration':{},'service_receipt':{}},{},'a'*24,'b'*24,'c'*128,resume='a'*24)
        configure.assert_not_called()
        self.assertEqual([call.args[2] for call in self.step.call_args_list],['prepare','status','fence'])

    def test_replacement_of_a_fenced_runner_releases_the_closing_operation(self):
        complete={'journal':{'stage':'complete'}}
        self.step.side_effect=lambda box,role,action,**k:complete
        with patch.object(air_maintenance,'before_stop') as before_stop, \
                patch.object(execution,'release_runner',return_value={}) as release:
            execution.finish('boxa','air',Path('/frozen'),{'service_configuration':{'fenced_operation':'f'*24},'service_receipt':{}},
                             {},'a'*24,'b'*24,'c'*128)
        before_stop.assert_not_called();release.assert_called_once_with('boxa','f'*24)

    def test_unmigrated_controller_requires_explicit_consent_before_preparation(self):
        self.step.return_value={'pending':[],'installed':None}
        with patch.object(updates.images,'local_action') as image:
            with self.assertRaisesRegex(RuntimeError,'migrate-root-data'):
                updates.execute('boxa','ops')
        image.assert_not_called()

    def test_unchanged_image_and_configuration_only_check_health(self):
        # New commits alone do not replace a root; only the two identities decide.
        result=updates.execute('boxa','vpn-egress',image='a'*24)
        self.assertEqual(result,{'state':'complete','box':'boxa','role':'vpn-egress','image':'a'*24,'replaced':False})
        self.assertEqual([c.args[2] for c in self.step.call_args_list],['status'])
        self.identity.assert_called_once_with('boxa','vpn-egress')

    def test_changed_configuration_replaces_the_root_with_the_same_image(self):
        for installed in ('e'*128, None):
            with self.subTest(installed=installed):
                self.record['requested_configuration']['configuration_sha512']=installed
                with patch.object(updates.images,'local_action',side_effect=RuntimeError('receipt reached')) as image, \
                        patch.object(updates,'progress') as progress:
                    with self.assertRaisesRegex(RuntimeError,'receipt reached'):
                        updates.execute('boxa','vpn-egress',image='a'*24)
                image.assert_called_once_with('boxa','vpn-egress-alpine-v1','c'*40,'image-receipt','a'*24)
                self.assertIn('configuration changed',progress.call_args_list[0].args[0])

    def test_dry_plan_reports_a_configuration_change(self):
        self.identity.return_value=('e'*128,{})
        result=updates.execute('boxa','vpn-egress',dry_run=True)
        self.assertEqual(result['configuration'],{'installed_sha512':'d'*128,'declared_sha512':'e'*128,'changed':True})

    def test_accepted_replay_needs_no_old_source_snapshot(self):
        with patch.object(updates.inputs,'recover',side_effect=AssertionError('historical input should not execute')):
            self.assertFalse(updates.execute('boxa','vpn-egress',resume='b'*24)['replaced'])

    def test_retired_accepted_replay_does_not_restore_disk_boot_or_image_references(self):
        self.step.return_value={'pending':[],'installed':self.record,'operation':self.record,'operation_retired':True}
        with patch.object(updates.inputs,'recover',side_effect=AssertionError('retired input should not execute')):
            result=updates.execute('boxa','vpn-egress',resume=self.record['operation_id'])
        self.assertEqual(result['state'],'retired');self.assertFalse(result['replaced'])
        self.assertEqual([c.args[2] for c in self.step.call_args_list],['status'])
        self.probe.assert_not_called()

    def test_accepted_vpn_convergence_keeps_uid_and_requires_named_primary_group(self):
        self.record['role'] = 'vpn-egress'
        self.after['copy']['role'] = 'vpn-egress'
        self.before['accounts'] = {'neo':[1000,1000], 'vpn-egress':[102,65533]}
        self.after['accounts'] = {'neo':[1000,1000], 'vpn-egress':[102,103]}
        self.after['service_group'] = 103
        probe.verify(self.before,self.after,self.record,unfinished=False)
        with self.assertRaises(RuntimeError): probe.verify(self.before,self.after,self.record)
        for changes in ({'service_group':104}, {'accounts':{'neo':[1000,1000], 'vpn-egress':[103,103]}}):
            with self.assertRaises(RuntimeError):
                probe.verify(self.before,dict(self.after,**changes),self.record,unfinished=False)

    def test_unchanged_image_still_refuses_boot_assignment_drift(self):
        self.step.return_value={'pending':[],'installed':self.record,'assignment':{'stage':'complete','configuration_drift':True,'runtime':'running'}}
        with self.assertRaisesRegex(RuntimeError,'boot assignment'):updates.execute('boxa','vpn-egress',image='a'*24)
        self.probe.assert_not_called()

    def test_resume_of_an_abandoned_attempt_never_reports_completion(self):
        record=dict(self.record,stage='abandoned')
        self.step.side_effect=[{'pending':[],'operation':record,'installed':None}]
        with self.assertRaisesRegex(RuntimeError,'abandoned and installed nothing'):
            updates.execute('boxa','vpn-egress',resume=record['operation_id'])
        self.probe.assert_not_called()

    def test_explicit_unbooted_abandon_uses_frozen_inputs_without_building(self):
        record=dict(self.record,inputs_sha512='e'*128)
        self.step.side_effect=[{'pending':[record],'installed':None},{'stage':'abandoned'}]
        with patch.object(updates.inputs,'recover',return_value=(Path('/frozen'),{'service_configuration':{}})):
            result=updates.execute('boxa','vpn-egress',resume=record['operation_id'],abandon=True)
        self.assertEqual(result['state'],'abandoned')
        self.assertEqual([call.args[2] for call in self.step.call_args_list],['status','abandon'])
        self.probe.assert_not_called()

    def test_pending_other_role_blocks_allocation(self):
        self.step.return_value={'pending':[dict(self.record,role='air')],'installed':self.record}
        with self.assertRaisesRegex(RuntimeError,'--role air --resume'):updates.execute('boxa','vpn-egress',image='a'*24)
        self.probe.assert_not_called()

    def test_unrecoverable_pending_inputs_stop_resume(self):
        self.step.return_value={'pending':[self.record],'installed':None}
        with patch.object(updates.inputs,'recover',side_effect=RuntimeError('snapshot missing')):
            with self.assertRaisesRegex(RuntimeError,'snapshot missing'):updates.execute('boxa','vpn-egress',resume='b'*24)
        self.probe.assert_not_called()

    def test_prepare_failure_distinguishes_preflight_from_lost_allocation_response(self):
        self.step.return_value={'operation':None}
        self.assertIn('retry with: ansible/bin/platform-update update --box boxa --role vpn-egress --image '+ 'a'*24,
                      service.prepare_failure_hint('boxa','vpn-egress','b'*24,'a'*24))
        self.step.return_value={'operation':self.record}
        self.assertIn('--resume '+'b'*24,service.prepare_failure_hint('boxa','vpn-egress','b'*24,'a'*24))
        self.step.return_value={}
        self.assertIn('--resume '+'b'*24,service.prepare_failure_hint('boxa','vpn-egress','b'*24,'a'*24))
        self.step.side_effect=RuntimeError('connection lost')
        self.assertIn('--resume '+'b'*24,service.prepare_failure_hint('boxa','vpn-egress','b'*24,'a'*24))

    def test_changed_runtime_intent_blocks_pending_reboot(self):
        record=dict(self.record,inputs_sha512='e'*128)
        after=dict(self.after,boot_id='original-boot')
        state=dict(record,journal={'stage':'booted'},reboot_verification={
            'status':'pending','before':{'boot_id':'original-boot'}})
        self.step.side_effect=[{'pending':[record],'installed':None},state,state]
        self.authority.side_effect=[None,RuntimeError('VPN gateway is not declared')]
        with patch.object(updates.inputs,'recover',return_value=(Path('/frozen'),{'service_configuration':record['requested_configuration'],'service_receipt':{}})), \
             patch.object(service,'wait_probe',return_value=after), \
             patch.object(updates.subprocess,'run') as reboot:
            with self.assertRaisesRegex(RuntimeError,'VPN gateway is not declared before reboot; preserve the pending verification'):
                updates.execute('boxa','vpn-egress',resume=record['operation_id'])
            reboot.assert_not_called()

    def test_failed_reboot_command_stops_without_acceptance(self):
        from types import SimpleNamespace
        record = dict(self.record, inputs_sha512='e' * 128)
        after = dict(self.after, boot_id='original-boot')
        state = dict(record, journal={'stage': 'booted'}, reboot_verification={
            'status': 'pending', 'before': {'boot_id': 'original-boot'}})
        self.step.side_effect = [{'pending': [record], 'installed': None}, state, state]
        with patch.object(updates.inputs, 'recover', return_value=(Path('/frozen'), {'service_configuration': record['requested_configuration'], 'service_receipt': {}})), \
             patch.object(service, 'wait_probe', return_value=after) as health, \
             patch.object(updates.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stderr='doas: permission denied')) as reboot:
            with self.assertRaisesRegex(RuntimeError, 'exit status 1: doas: permission denied; keep the pending reboot verification.*--resume'):
                updates.execute('boxa', 'vpn-egress', resume=record['operation_id'])
            self.assertEqual(health.call_count, 1)
            self.assertEqual(reboot.call_args.args[0][-1], '/sbin/reboot')
            # ssh must not share the controller stdio: a dropped session leaves it non-blocking.
            self.assertIs(reboot.call_args.kwargs['stdin'], updates.subprocess.DEVNULL)
            self.assertTrue(reboot.call_args.kwargs['capture_output'])
        self.assertEqual([call.args[2] for call in self.step.call_args_list], ['status', 'prepare', 'advance'])

    def test_retained_removals_of_the_first_boot_are_a_warning_in_the_run_log(self):
        import contextlib, io
        from types import SimpleNamespace
        record = dict(self.record, inputs_sha512='e' * 128)
        after = dict(self.after, boot_id='original-boot',
                     retained_removed=['home/smith/.ssh/config', 'home/smith/.ssh/known_hosts'])
        state = dict(record, journal={'stage': 'booted'}, reboot_verification={
            'status': 'pending', 'before': {'boot_id': 'original-boot'}})
        self.step.side_effect = [{'pending': [record], 'installed': None}, state, state]
        stderr = io.StringIO()
        with patch.object(updates.inputs, 'recover', return_value=(Path('/frozen'), {'service_configuration': record['requested_configuration'], 'service_receipt': {}})), \
             patch.object(service, 'wait_probe', return_value=after), \
             patch.object(updates.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stderr='stop here')), \
             contextlib.redirect_stderr(stderr):
            with self.assertRaisesRegex(RuntimeError, 'stop here'):
                updates.execute('boxa', 'vpn-egress', resume=record['operation_id'])
        self.assertIn('warning: the boot of boxa-vpn-egress removed retained entries that no list names: '
                      'home/smith/.ssh/config, home/smith/.ssh/known_hosts\n', stderr.getvalue())

    def test_ssh_disconnect_is_not_reboot_completion(self):
        from types import SimpleNamespace
        record = dict(self.record, inputs_sha512='e' * 128)
        after = dict(self.after, boot_id='original-boot')
        state = dict(record, journal={'stage': 'booted'}, reboot_verification={
            'status': 'pending', 'before': {'boot_id': 'original-boot'}})
        self.step.side_effect = [{'pending': [record], 'installed': None}, state, state]
        with patch.object(updates.inputs, 'recover', return_value=(Path('/frozen'), {'service_configuration': record['requested_configuration'], 'service_receipt': {}})), \
             patch.object(service, 'wait_probe', return_value=after), \
             patch.object(updates.subprocess, 'run', return_value=SimpleNamespace(returncode=255)), \
             patch.object(execution.time, 'monotonic', side_effect=[0, 301]):
            with self.assertRaisesRegex(RuntimeError, 'boot ID did not change.*--resume'):
                updates.execute('boxa', 'vpn-egress', resume=record['operation_id'])
        self.assertEqual([call.args[2] for call in self.step.call_args_list], ['status', 'prepare', 'advance'])

    def test_dry_plan_does_not_build_or_probe_workloads(self):
        with patch.object(updates.images,'local_action') as prepare:
            self.assertEqual(updates.execute('boxa','vpn-egress',dry_run=True)['state'],'planned')
            prepare.assert_not_called();self.probe.assert_not_called()

    def test_data_and_identity_changes_refuse_acceptance(self):
        for key,value in [('identity',{}),('workloads',{}),('retained_uuid','other'),('accounts',{}),('xen_uuid','old'),('copy',{}),('firewall',False),('kernel','wrong'),('packages_sha512','wrong')]:
            with self.subTest(key=key),self.assertRaises(RuntimeError):
                probe.verify(self.before,dict(self.after,**{key:value}),self.record)

    def test_retained_uuid_matches_busybox_and_util_linux_output(self):
        uuid=self.before['retained_uuid']
        legacy=dict(self.before,retained_uuid='/dev/xvdb: UUID="'+uuid+'" TYPE="ext4"')
        probe.verify(legacy,self.after,self.record)
        for value in ('unknown',legacy['retained_uuid']+'\n'+legacy['retained_uuid'],
                      legacy['retained_uuid']+' UUID="'+uuid+'"'):
            with self.subTest(value=value),self.assertRaisesRegex(RuntimeError,'unique UUID'):
                probe.filesystem_uuid(value)

    def test_current_instance_controls_vpn_selection(self):
        import authority_fixture
        instance=authority_fixture.instance(('boxa',),boxes=('boxa',))
        view=authority_fixture.view('boxa',instance)
        with self.assertRaisesRegex(RuntimeError,'not declared'):updates.target(view,'boxa','vpn-egress')
        for role in ('bak','dmz','iot','usr'):
            with self.assertRaisesRegex(RuntimeError,'not declared'):updates.target(view,'boxa',role)
        instance['boxes']['boxa']={'vpn-egress':{'clients':[]}}
        self.assertIsNone(updates.target(view,'boxa','vpn-egress'))


class FinalizerInputs(unittest.TestCase):
    def setUp(self):
        self.m=load('service_finalize_test',ROOT/'ansible/roles/vm-template-builder/files/vm-service-finalize')
        self.value={'kind':'klokast.vm-service-finalize.v1','box':'boxa','role':'vpn-egress','root_partition':'3',
                    'accounts':{'neo':[1000,1000],'vpn-egress':[101,101]},'vpn_creation':{},'vpn_machine_id_sha512':None,
                    'source_files':{'etc/passwd':'a'*128,'etc/group':'a'*128}}

    def test_only_a_clean_vpn_reconstruction_is_accepted(self):
        self.assertEqual(self.m.validate(self.value),self.value)
        # A gateway root is always reconstructed clean; no finalizer copies the old gateway files.
        value=dict(self.value);del value['vpn_creation']
        with self.assertRaisesRegex(RuntimeError,'requires clean reconstruction'):self.m.validate(value)
        for role in ('bak','dmz','iot','usr'):
            with self.subTest(role=role),self.assertRaisesRegex(RuntimeError,'unsupported'):
                self.m.validate(dict(self.value,role=role))

    def test_missing_identity_or_unknown_mount_layout_refuses(self):
        for key,value in [('source_files',{}),('accounts',{'neo':[1000,1000]}),('root_partition','../../sda'),('role','ops')]:
            with self.subTest(key=key),self.assertRaises(RuntimeError):self.m.validate(dict(self.value,**{key:value}))

    def test_guest_image_tests_use_only_existing_finalizer_names(self):
        # The image tests run only in a Xen guest; a removed name fails there late.
        import re
        files=ROOT/'ansible/roles/vm-template-builder/files'
        for name in ('vm_service_test.py','vm_router_image_test.py'):
            for used in set(re.findall(r'\bfinalizer\.([A-Za-z_]\w*)',(files/name).read_text())):
                with self.subTest(file=name,name=used):self.assertTrue(hasattr(self.m,used))


class NativePreparation(unittest.TestCase):
    def setUp(self):
        import shutil, tempfile
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)
        for name in ('vm_service_engine.py','vm_service_finalization.py','vm_service_enrollment.py'):
            shutil.copyfile(ROOT/'ansible/roles/vm-service-update/files'/name,self.root/name)
        for name in ('vm_update_engine.py','vm_update_native.py'):
            shutil.copyfile(ROOT/'ansible/roles/vm-update-recovery/files'/name,self.root/name)
        for name in ('vm_service_retirement.py','ops_retirement.py','update_history.py'):
            shutil.copyfile(ROOT/'ansible/lib'/name,self.root/name)
        sys.path.insert(0,str(self.root))
        self.addCleanup(lambda: sys.path.remove(str(self.root)))
        self.m=load('native_service_test',self.root/'vm_service_engine.py')

    def test_resumed_prepare_reports_the_armed_journal(self):
        import io, shutil
        shutil.copyfile(ROOT/'ansible/roles/vm-service-update/files/vm-service-update',self.root/'vm_service_dispatch.py')
        d=load('native_service_dispatch',self.root/'vm_service_dispatch.py')
        work=self.root/'base/operations'/('b'*24);work.mkdir(parents=True)
        (work/'journal.json').write_text('{"stage":"armed"}')
        argv=['vm-service-update','--box','boxa','--role','air','--action','prepare','--operation','b'*24,
              '--inputs-sha512','c'*128,'--config','/c','--receipt','/r']
        with patch.object(d.t,'BASE',self.root/'base'),patch.object(d.engine,'IMAGES',self.root/'images/candidates'), \
             patch.object(d.t,'require_dom0'),patch.object(d.socket,'gethostname',return_value='boxa-dom0'), \
             patch.object(d.t,'budget',side_effect=lambda s:contextlib.nullcontext()), \
             patch.object(d.t,'operation_lock',side_effect=lambda w:contextlib.nullcontext()), \
             patch.object(d.t,'read',side_effect=lambda p:json.loads(p.read_text())), \
             patch.object(d.engine,'prepare',return_value={'stage':'prepared'}),patch.object(sys,'argv',argv), \
             patch('sys.stdout',new_callable=io.StringIO) as out:
            (self.root/'images').mkdir();d.main()
        self.assertEqual(json.loads(out.getvalue())['journal'],{'stage':'armed'})

    def test_return_closes_the_record_also_when_a_return_ended_before_closing_it(self):
        import io, shutil
        shutil.copyfile(ROOT/'ansible/roles/vm-service-update/files/vm-service-update',self.root/'vm_service_dispatch.py')
        d=load('native_service_return',self.root/'vm_service_dispatch.py')
        work=self.root/'base/operations'/('b'*24);work.mkdir(parents=True)
        (work/'service.json').write_text(json.dumps({'box':'boxa','role':'router','operation_id':'b'*24,'stage':'finalized'}))
        argv=['vm-service-update','--box','boxa','--role','router','--action','return','--operation','b'*24]
        for journal,invoked in (({'stage':'booted'},[('b'*24,'return')]),
                                ({'stage':'recovered','returned_from':'booted'},[])):
            (work/'journal.json').write_text(json.dumps(journal))
            with self.subTest(journal=journal), patch.object(d.t,'BASE',self.root/'base'), \
                 patch.object(d.engine,'IMAGES',self.root/'images/candidates'), \
                 patch.object(d.t,'require_dom0'),patch.object(d.socket,'gethostname',return_value='boxa-dom0'), \
                 patch.object(d.t,'invoke') as invoke, \
                 patch.object(d.engine,'read',side_effect=lambda p:json.loads(p.read_text())), \
                 patch.object(d.engine,'abandon',return_value={'stage':'abandoned'}) as abandon, \
                 patch.object(sys,'argv',argv),patch('sys.stdout',new_callable=io.StringIO) as out:
                (self.root/'images').mkdir(exist_ok=True);d.main()
                self.assertEqual([c.args for c in invoke.call_args_list],invoked)
                abandon.assert_called_once()
                self.assertEqual(json.loads(out.getvalue()),{'stage':'abandoned'})
        (work/'journal.json').write_text(json.dumps({'stage':'recovered'}))
        with patch.object(d.t,'BASE',self.root/'base'),patch.object(d.engine,'IMAGES',self.root/'images/candidates'), \
             patch.object(d.t,'require_dom0'),patch.object(d.socket,'gethostname',return_value='boxa-dom0'), \
             patch.object(d.engine,'read',side_effect=lambda p:json.loads(p.read_text())), \
             patch.object(d.t,'invoke') as invoke,patch.object(sys,'argv',argv):
            with self.assertRaisesRegex(RuntimeError,'recovered before boot; close it with --abandon-unbooted'):d.main()
            invoke.assert_not_called()

    def test_the_gateway_window_stops_finalizes_and_starts_in_one_call(self):
        import io, shutil
        shutil.copyfile(ROOT/'ansible/roles/vm-service-update/files/vm-service-update',self.root/'vm_service_dispatch.py')
        d=load('native_service_window',self.root/'vm_service_dispatch.py')
        work=self.root/'base/operations'/('b'*24);work.mkdir(parents=True)
        argv=['vm-service-update','--box','boxa','--role','vpn-egress','--action','window','--operation','b'*24]
        for failure in (None, RuntimeError('finalizer failed: native text')):
            (work/'service.json').write_text(json.dumps({'box':'boxa','role':'vpn-egress','operation_id':'b'*24,'stage':'prepared',
                                                         'old_uuid':'22222222-2222-4222-8222-222222222222'}))
            (work/'journal.json').write_text(json.dumps({'stage':'armed','deadline':9e9}))
            calls=[]
            def invoke(operation,action):
                calls.append(action)
                (work/'journal.json').write_text(json.dumps({'stage':{'stop':'stopped','start':'booted','recover':'recovered'}[action],'deadline':9e9}))
            def finalize(work_,state):
                calls.append('finalize')
                if failure: raise failure
            with self.subTest(failure=failure), patch.object(d.t,'BASE',self.root/'base'), \
                 patch.object(d.engine,'IMAGES',self.root/'images/candidates'), \
                 patch.object(d.t,'require_dom0'),patch.object(d.socket,'gethostname',return_value='boxa-dom0'), \
                 patch.object(d.t,'budget',side_effect=lambda s:contextlib.nullcontext()), \
                 patch.object(d.t,'operation_lock',side_effect=lambda w:contextlib.nullcontext()), \
                 patch.object(d.t,'invoke',side_effect=invoke),patch.object(d.engine,'finalize',side_effect=finalize), \
                 patch.object(d.t,'read',side_effect=lambda p:json.loads(p.read_text())), \
                 patch.object(d.engine,'release_slots',side_effect=lambda w:calls.append('release')), \
                 patch.object(d.engine,'read',side_effect=lambda p:json.loads(p.read_text())), \
                 patch.object(d.engine,'write',side_effect=lambda p,v:p.write_text(json.dumps(v))), \
                 patch.object(sys,'argv',argv),patch('sys.stdout',new_callable=io.StringIO):
                (self.root/'images').mkdir(exist_ok=True)
                if failure is None:
                    d.main()
                    self.assertEqual(calls,['stop','finalize','release','start'])
                else:
                    with self.assertRaisesRegex(RuntimeError,'failed at stage stopped: finalizer failed: native text'):d.main()
                    # The old gateway starts again at once; the controller reads the error later.
                    self.assertEqual(calls,['stop','finalize','recover'])
                    self.assertIn('native text',json.loads((work/'service.json').read_text())['window_error'])
        (work/'journal.json').write_text(json.dumps({'stage':'stopped','deadline':9e9}))
        with patch.object(d.t,'BASE',self.root/'base'),patch.object(d.engine,'IMAGES',self.root/'images/candidates'), \
             patch.object(d.t,'require_dom0'),patch.object(d.socket,'gethostname',return_value='boxa-dom0'), \
             patch.object(d.engine,'read',side_effect=lambda p:json.loads(p.read_text())), \
             patch.object(d.t,'invoke') as invoke,patch.object(sys,'argv',argv):
            with self.assertRaisesRegex(RuntimeError,'requires an armed VPN gateway operation'):d.main()
            invoke.assert_not_called()

    def test_a_creation_prepares_the_first_ops_generation_from_the_declaration(self):
        from types import SimpleNamespace
        m, base, xen = self.m, self.root/'base', self.root/'xen'
        (base/'operations').mkdir(parents=True); (base/'active').mkdir(); (xen/'auto').mkdir(parents=True)
        image = self.root/'images/candidates'/('c'*24); image.mkdir(parents=True)
        for name in ('root', 'kernel', 'initramfs'): (image/name).write_bytes(b'x')
        receipt = {'files': {'inputs.json': {'profile': 'ops-alpine-v1'},
                             'candidate.json': {'artifacts': {'root': {'bytes': 4096, 'sha512': 'd'*128}}}}}
        config = {'box': 'boxa', 'role': 'ops', 'image': 'c'*24, 'creation': True, 'engine_commit': 'e'*40}
        (self.root/'config.json').write_text(json.dumps(config)); (self.root/'receipt.json').write_text('{}')
        commands, allocated = [], {}
        def run(command, **_):
            commands.append(command)
            if command[0] == 'vgs': return SimpleNamespace(stdout=str(200 * 1024**3))
            if command[0] == 'lvs': return SimpleNamespace(stdout=json.dumps({'report': [{'lv': []}]}))
            return SimpleNamespace(stdout='')
        def allocate(path, size, tag, recorded):
            allocated[path] = size; return {'uuid': Path(path).name + '-id', 'bytes': size}
        native = SimpleNamespace(artifact=lambda path: {'sha512': 'd'*128, 'bytes': 1}, persist=lambda: None)
        with patch.object(m.t, 'BASE', base), patch.object(m.t, 'XEN', xen), patch.object(m, 'IMAGES', image.parent), \
             patch.object(m, 'image', return_value=receipt), patch.object(m, 'domain', return_value=None), \
             patch.object(m, 'pending', return_value=False), patch.object(m, 'run', side_effect=run), \
             patch.object(m, 'require_memory'), patch.object(m, 'allocate', side_effect=allocate), \
             patch.object(m, 'checksum', return_value='d'*128), patch.object(m.finalization, 'store_source'), \
             patch.object(m.t, 'Native', return_value=native), \
             patch.object(m, 'read', side_effect=lambda p: json.loads(p.read_text())), \
             patch.object(m.t, 'secure', side_effect=lambda p, *a: p), \
             patch.object(m.t, 'read', side_effect=lambda p: json.loads(p.read_text())), \
             patch.object(m, 'write', side_effect=lambda p, v: p.write_text(json.dumps(v))), \
             patch.object(m.t, 'atomic', side_effect=lambda p, v: p.write_bytes(v)), \
             patch.object(m, 'fenced_generation', side_effect=AssertionError('a creation has no generation')):
            state = m.prepare('boxa', 'ops', 'b'*24, self.root/'config.json', self.root/'receipt.json', 'f'*128)
            work = base/'operations'/('b'*24)
            request = json.loads((work/'request.json').read_text())
            self.assertEqual(state['stage'], 'prepared'); self.assertIsNone(request['old_uuid'])
            self.assertEqual((request['old_disks'], request['old_artifacts']), ({}, {}))
            self.assertFalse((work/'old.cfg').exists())
            self.assertEqual(sorted(allocated.values()), [50 * 1024**3, 100 * 1024**3])
            self.assertTrue(state['initialize_data'])
            new = (work/'new.cfg').read_text()
            self.assertIn("vif = [" + repr(m.t.creation_link('boxa', 'ops')) + "]", new)
            self.assertIn("name = 'ops'", new); self.assertIn('memory = 4096', new)
            self.assertEqual((request['kind'], request['autostart']), (m.t.RETAINED_KIND, True))
            self.assertEqual(request['retained_disks'], {state['data_lv']: state['new_disks'][state['data_lv']]})
            (xen/'ops.cfg').write_text('name = "ops"\n')
            with self.assertRaisesRegex(RuntimeError, 'without a ops guest or boot definition'):
                m.prepare('boxa', 'ops', 'a'*24, self.root/'config.json', self.root/'receipt.json', 'f'*128)
        for role in ('air', 'router'):
            (self.root/'config.json').write_text(json.dumps(dict(config, role=role)))
            with self.subTest(role=role), patch.object(m, 'image', return_value=dict(receipt, files=dict(
                    receipt['files'], **{'inputs.json': {'profile': m.roles.profile(role)}}))), \
                    patch.object(m, 'domain', return_value=None), patch.object(m, 'pending', return_value=False), \
                    patch.object(m, 'read', side_effect=lambda p: json.loads(p.read_text())), \
                    patch.object(m.t, 'BASE', base), patch.object(m.t, 'XEN', xen):
                with self.assertRaisesRegex(RuntimeError, 'a creation is supported only for ops'):
                    m.prepare('boxa', role, 'a'*24, self.root/'config.json', self.root/'receipt.json', 'f'*128)

    def enrollment(self, result):
        """Run the enrollment boot of a creation with a guest that writes RESULT, or nothing."""
        from types import SimpleNamespace
        import shutil
        shutil.copyfile(ROOT/'ansible/roles/vm-service-update/files/vm_service_enrollment.py',self.root/'vm_service_enrollment.py')
        f = self.enrollment_module = load('native_enrollment', self.root/'vm_service_enrollment.py')
        work = self.root/'base/operations'/('b'*24)
        work.mkdir(parents=True, exist_ok=True)
        public = {'role': 'ops', 'box': 'boxa'}
        state = {'operation_id': 'b'*24, 'box': 'boxa', 'role': 'ops', 'old_uuid': None, 'stage': 'finalized',
                 'new_uuid': '11111111-1111-4111-8111-111111111111',
                 'requested_configuration': {'infrastructure_creation': public}}
        (work/'service.json').write_text(json.dumps(state)); (work/'new.cfg').write_text('name = "ops"\n')
        calls, running = [], {'value': None}
        def run(argv, **_):
            calls.append(argv[:2])
            if argv[1] == 'create':
                running['value'] = {'domid': 9}
                request = json.loads((f.ENROLLMENT/('b'*24)/'input.slot').read_bytes().split(b'\0')[0])
                calls.append(('key', request['auth_key']))
                if result is not None:
                    value = dict(request, **result); value.pop('auth_key')
                    (f.ENROLLMENT/('b'*24)/'result.slot').write_bytes(json.dumps(value).encode() + b'\0')
            if argv[1] == 'shutdown': running['value'] = None
            return SimpleNamespace(stdout='')
        tx = SimpleNamespace(journal={'stage': 'stopped'}, _role_guest=lambda: None)
        parsed = {'name': 'ops', 'extra': 'console=hvc0', 'disk': ['phy:/dev/vg0/r,xvda,w', 'phy:/dev/vg0/d,xvdb,w']}
        times = iter(range(0, 10000, 100))
        with patch.object(f, 'ENROLLMENT', self.root/'run'), patch.object(f, 'run', side_effect=run), \
             patch.object(f, 'domain', side_effect=lambda name: running['value']), \
             patch.object(f, 'attach_loop', side_effect=lambda path, readonly: '/dev/loop' + path.stem), \
             patch.object(f, 'detach_loop', side_effect=lambda path, device: calls.append(('detach', device))), \
             patch.object(f.t, 'Transaction', return_value=tx), patch.object(f.t, 'configuration', return_value=(parsed, [])), \
             patch.object(f.t, 'atomic', side_effect=lambda p, v: p.write_bytes(v)), \
             patch.object(f, 'write', side_effect=lambda p, v: p.write_text(json.dumps(v))):
            try:
                return f.enroll(work, state, 'tskey-auth-' + 'k'*20, clock=lambda: next(times), pause=lambda s: None), calls, state
            finally:
                self.assertFalse((self.root/'run'/('b'*24)).exists())

    def test_a_creation_enrolls_once_with_the_key_only_in_tmpfs(self):
        enrolled = {'status': 'enrolled', 'hostname': 'boxa-ops', 'tags': ['tag:ops'], 'device_id': 'n123'}
        value, calls, state = self.enrollment(enrolled)
        self.assertEqual(value, {'hostname': 'boxa-ops', 'tags': ['tag:ops'], 'device_id': 'n123'})
        self.assertEqual([c for c in calls if c[0] == 'xl'], [['xl', 'create'], ['xl', 'shutdown']])
        self.assertIn(('key', 'tskey-auth-' + 'k'*20), calls)
        record = (self.root/'base/operations'/('b'*24)/'service.json').read_text()
        self.assertNotIn('tskey', record); self.assertEqual(json.loads(record)['enrollment'], value)
        self.assertEqual(self.enrollment_module.enroll(None, state, None), value)

    def test_a_failed_or_silent_enrollment_names_the_cause(self):
        with self.assertRaisesRegex(RuntimeError, 'failed: Enrollment failed. Check guest network'):
            self.enrollment({'status': 'failed', 'error': 'Enrollment failed. Check guest network'})
        with self.assertRaisesRegex(RuntimeError, 'gave no result in 300 seconds; dom0 shut it down'):
            self.enrollment(None)

    def test_the_dispatcher_passes_the_staged_key_once_and_removes_it(self):
        import shutil
        for name in ('vm-service-update', 'vm_service_enrollment.py'):
            shutil.copyfile(ROOT/'ansible/roles/vm-service-update/files'/name,
                            self.root/('vm_service_dispatch.py' if name == 'vm-service-update' else name))
        d = load('native_creation_dispatch', self.root/'vm_service_dispatch.py')
        key = self.root/'enrollment.key'; key.write_text('tskey-auth-' + 'k'*20 + '\n')
        state = {'operation_id': 'b'*24, 'old_uuid': None, 'stage': 'finalized'}
        calls = []
        with patch.object(d.engine, 'release_slots'), patch.object(d.engine, 'read', return_value=state), \
             patch.object(d.t, 'budget', side_effect=lambda s: contextlib.nullcontext()), \
             patch.object(d.t, 'operation_lock', side_effect=lambda w: contextlib.nullcontext()), \
             patch.object(d.vm_service_enrollment, 'enroll', side_effect=lambda w, s, k: calls.append(k)), \
             patch.object(d.t, 'invoke', side_effect=lambda o, a: calls.append(a)):
            d.boot(self.root, state, {'deadline': 9e9}, key)
        self.assertEqual(calls, ['tskey-auth-' + 'k'*20, 'start'])
        self.assertFalse(key.exists())

    def test_a_creation_refuses_an_invalid_key_and_a_replacement(self):
        import shutil
        shutil.copyfile(ROOT/'ansible/roles/vm-service-update/files/vm_service_enrollment.py',self.root/'vm_service_enrollment.py')
        f = load('native_enrollment_refusal', self.root/'vm_service_enrollment.py')
        state = {'old_uuid': None, 'role': 'ops', 'stage': 'finalized'}
        with self.assertRaisesRegex(RuntimeError, 'one-use Tailscale auth key on standard input'): f.enroll(None, state, '')
        with self.assertRaisesRegex(RuntimeError, 'only a finalized creation'):
            f.enroll(None, dict(state, old_uuid='x'), 'tskey-auth-' + 'k'*20)

    def test_status_of_a_box_without_ops_names_no_source(self):
        m = self.m
        with patch.object(m.t, 'BASE', self.root/'state/klokast-vm-updates'), patch.object(m, 'domain', return_value=None), \
             patch.object(m, 'pending', return_value=[]), \
             patch.object(m.vm_infrastructure_source, 'source', side_effect=AssertionError('no old record')):
            value = m.status('boxa', 'ops')
        self.assertEqual((value['assignment'], value['installed'], value['infrastructure_source']), (None, None, None))

    def test_xen_capacity_uses_padded_native_field_names(self):
        from types import SimpleNamespace
        with patch.object(self.m,'run',return_value=SimpleNamespace(stdout='total_memory           : 32768\nfree_memory            : 19000\n')):
            self.m.require_memory()
        for output in ('free_memory            : 4096\n','total_memory : 32768\n'):
            with self.subTest(output=output),patch.object(self.m,'run',return_value=SimpleNamespace(stdout=output)):
                with self.assertRaisesRegex(RuntimeError,'insufficient free Xen memory'):
                    self.m.require_memory()

    def test_history_entry_compares_the_receipts_of_the_replaced_and_the_new_generation(self):
        def generation(operation,uuid,image,version,components,sha):
            work=self.root/'base/operations'/operation;work.mkdir(parents=True)
            state={'operation_id':operation,'box':'boxa','role':'vpn-egress','image':image,'new_uuid':uuid,'old_uuid':'old',
                   'requested_configuration':{'engine_commit':operation[0]*40,'configuration_sha512':sha,
                                              'configuration_components':components}}
            (work/'service.json').write_text(json.dumps(state))
            (work/'receipt.json').write_text(json.dumps({'files':{'inputs.json':{'tailscale':{'version':version}},
                'release-evidence.json':{'packages':{'openssl':version}}}}))
            return work,state
        generation('a'*24,'u1','a'*24,'1',{'role vm-dns':'1'},'x')
        work,state=generation('b'*24,'u2','b'*24,'2',{'role vm-dns':'2'},'y');state['old_uuid']='u1'
        with patch.object(self.m.t,'BASE',self.root/'base'),patch.object(self.m,'read',side_effect=lambda p:json.loads(p.read_text())):
            entry=self.m.history_entry(work,state)
            self.assertEqual((entry['kind'],entry['image'],entry['configuration']),
                ('image and configuration',{'from':'a'*24,'to':'b'*24},['role vm-dns']))
            self.assertEqual(entry['packages']['changed'],{'openssl':['1','2'],'tailscale':['1','2']})
            state['old_uuid']='unknown'
            self.assertEqual(self.m.history_entry(work,state)['kind'],'first record')

    def test_an_accepted_generation_completes_when_its_history_cannot_be_written(self):
        with patch.object(self.m,'history_entry',side_effect=KeyError('image')), \
             patch.object(self.m.update_history,'ROOT',self.root/'history'):
            self.assertIn('was not written',self.m.record_history(self.root,{'box':'boxa','role':'vpn-egress','operation_id':'b'*24}))

    def test_failed_operation_is_finished_and_not_pending(self):
        base=self.root/'base'
        for operation,stage in (('a'*24,'failed'),('b'*24,'booted')):
            work=base/'operations'/operation;work.mkdir(parents=True)
            (work/'service.json').write_text(json.dumps({'box':'boxa','role':'air','operation_id':operation}))
            (work/'journal.json').write_text(json.dumps({'stage':stage}))
        with patch.object(self.m.t,'BASE',base),patch.object(self.m,'read',side_effect=lambda p:json.loads(p.read_text())):
            self.assertEqual([r['operation_id'] for r in self.m.pending('boxa')],['b'*24])

    def test_unarmed_attempt_over_a_fenced_generation_is_abandoned_only_while_it_stays_stopped(self):
        state={'stage':'prepared','role':'air','old_uuid':'fenced','fenced_source':True,'old_disks':{},'new_disks':{}}
        with patch.object(self.m,'domain',return_value={'config':{}}),patch.object(self.m,'fenced_generation',return_value='fenced'), \
                patch.object(self.m.t,'Native'):
            with self.assertRaisesRegex(RuntimeError,'original fenced generation'):
                self.m.abandon(self.root,dict(state))

    def test_abandon_never_rolls_back_a_boot_attempt(self):
        for stage in ('starting','booted','tested','accepted','complete'):
            with self.subTest(stage=stage),patch.object(self.m.Path,'exists',return_value=True), \
                 patch.object(self.m,'read',return_value={'stage':stage}),patch.object(self.m.t,'invoke') as invoke:
                with self.assertRaisesRegex(RuntimeError,'after boot was attempted'):
                    self.m.abandon(self.root,{'stage':'finalized'})
                invoke.assert_not_called()

    def test_abandon_replay_is_safe_and_preserves_all_disks(self):
        with patch.object(self.m.Path,'exists',return_value=True), \
             patch.object(self.m,'read',return_value={'stage':'recovered'}),patch.object(self.m.t,'invoke') as invoke:
            self.assertEqual(self.m.abandon(self.root,{'stage':'abandoned'}),{'stage':'abandoned'})
            invoke.assert_not_called()

    def test_an_armed_attempt_over_a_fenced_generation_is_abandoned_with_the_old_side_fenced(self):
        from types import SimpleNamespace
        state={'stage':'prepared','role':'air','operation_id':'a'*24,'fenced_source':True}
        def transaction(fenced,running):
            return SimpleNamespace(journal={'stage':'failed' if fenced else 'recovered'},fenced=lambda:fenced,
                                   guest=lambda sides:{'domid':3} if running else None)
        with patch.object(self.m.Path,'exists',return_value=True), \
             patch.object(self.m,'read',return_value={'stage':'armed'}),patch.object(self.m,'write'), \
             patch.object(self.m.t,'invoke'):
            with patch.object(self.m.t,'Transaction',return_value=transaction('old',False)):
                self.assertEqual(self.m.abandon(self.root,dict(state))['stage'],'abandoned')
            for value in (transaction('old',True),transaction(None,True),transaction('new',False)):
                with patch.object(self.m.t,'Transaction',return_value=value), \
                        self.assertRaisesRegex(RuntimeError,'did not stay fenced and stopped'):
                    self.m.abandon(self.root,dict(state))
        with patch.object(self.m.Path,'exists',return_value=True), \
             patch.object(self.m,'read',return_value={'stage':'failed'}),patch.object(self.m.t,'invoke') as invoke:
            self.assertEqual(self.m.abandon(self.root,dict(state,stage='abandoned'))['stage'],'abandoned')
            invoke.assert_not_called()

    def test_lv_name_reuse_cannot_override_recorded_uuid(self):
        from types import SimpleNamespace
        with patch.object(self.m.t.Native,'lv',return_value={'uuid':'foreign','bytes':8192}):
            with self.assertRaisesRegex(RuntimeError,'replaced or resized'):
                self.m.owned('/dev/vg0/a',{'uuid':'original','bytes':8192})
        with patch.object(self.m.t.Native,'lv',return_value={'uuid':'original','bytes':8192}),patch.object(self.m,'run',return_value=SimpleNamespace(stdout='foreign-tag')):
            with self.assertRaisesRegex(RuntimeError,'ownership tag'):
                self.m.owned('/dev/vg0/a',{'uuid':'original','bytes':8192},'expected-tag')

    def test_recorded_missing_disk_is_not_recreated(self):
        from types import SimpleNamespace
        with patch.object(self.m,'run',return_value=SimpleNamespace(stdout='{"report":[{"lv":[]}]}')) as run:
            with self.assertRaisesRegex(RuntimeError,'disappeared'):
                self.m.allocate('/dev/vg0/a',8192,'tag',{'uuid':'old','bytes':8192})
            self.assertEqual(run.call_count,1)

    def test_json_sort_order_cannot_swap_root_and_data_disks(self):
        operation='a'*24
        work=self.root/'operations'/operation;work.mkdir(parents=True)
        config={'name':'air','uuid':'11111111-1111-1111-1111-111111111111','type':'pvh','kernel':'/mnt/dom0_data/kernel','ramdisk':'/mnt/dom0_data/initramfs',
                'disk':['phy:/dev/vg0/zzroot,xvda,w','phy:/dev/vg0/aadata,xvdb,w']}
        (work/'old.cfg').write_text('\n'.join(k+' = '+repr(v) for k,v in config.items()))
        state={'operation_id':operation,'role':'air','old_uuid':config['uuid'],
               'root_lv':'/dev/vg0/vmupd_'+operation+'_root','data_lv':'/dev/vg0/vmupd_'+operation+'_data',
               'old_disks':{'/dev/vg0/aadata':{},'/dev/vg0/zzroot':{}},
               'new_disks':{'/dev/vg0/vmupd_'+operation+'_data':{},'/dev/vg0/vmupd_'+operation+'_root':{}}}
        with patch.object(self.m.t,'BASE',self.root):
            old,new=self.m.disk_order(state)
        self.assertTrue(old[0].endswith('zzroot'));self.assertTrue(new[0].endswith('_root'))


class ScheduledServices(unittest.TestCase):
    def setUp(self):
        self.nightly=load('nightly_services_test',ROOT/'ansible/bin/ops-controller-nightly')
        import authority_fixture
        instance=authority_fixture.instance(('boxa',),boxes=('boxa',),airunners=[])
        instance['boxes']['boxa']={'vpn-egress':{'clients':[]}}
        self.view=authority_fixture.view('boxa',instance)

    def test_one_image_per_profile(self):
        with patch.object(self.nightly.platform_source,'snapshot',return_value=self.view), \
             patch.object(updates,'authority',return_value=None), \
             patch.object(updates,'step',return_value={'pending':[]}), \
             patch.object(updates,'execute',return_value={'state':'complete'}) as execute, \
             patch.object(self.nightly.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext), \
             patch.object(self.nightly.inputs,'revision',return_value='a'*40), \
             patch.object(self.nightly.infrastructure_images,'local_action',return_value={'state':'candidate-reused','operation_id':'b'*24}) as prepare:
            result=self.nightly.service_runs(self.view,['boxa'])
        self.assertEqual([c.args[3] for c in prepare.call_args_list],['prepare','cleanup'])
        # The guardian replaces the router; see test_ops_nightly.
        self.assertEqual([c.args[1] for c in execute.call_args_list],['vpn-egress']*3)
        self.assertEqual([r['state'] for r in result],['complete'])

    def failed_run(self, close, *, started=True):
        """Run a router update that fails after its operation started; return the error, close_unbooted and execute."""
        resume = '; resume with: ansible/bin/platform-update update --box boxa --role router --resume ' + 'a'*24
        def execute(box, role, **options):
            if options.get('retire'): return {'state': 'complete'}
            if started: options['operation_started']('a'*24, Path('/frozen'), {})
            raise RuntimeError('frozen service execution failed; inspect /frozen/execution.log' + (resume if started else ''))
        with patch.object(updates, 'authority', return_value=None), \
             patch.object(updates, 'step', return_value={'pending': [], 'installed': {'image': 'c'*24}}), \
             patch.object(updates, 'execute', side_effect=execute) as executed, \
             patch.object(updates, 'close_unbooted', **close) as closing, \
             contextlib.redirect_stderr(io.StringIO()), self.assertRaises(RuntimeError) as failed:
            self.nightly.service_run('boxa', 'router', False, {updates.profile('router'): 'b'*24})
        return failed.exception, closing, executed

    def test_a_run_abandons_its_own_attempt_whose_new_vm_never_started(self):
        error, closing, executed = self.failed_run({'return_value': True})
        closing.assert_called_once_with('boxa', 'router', 'a'*24)
        # The resume command no longer applies; the next update starts a new attempt.
        self.assertNotIn('resume with', str(error))
        self.assertIn('inspect /frozen/execution.log', str(error))
        self.assertIn('the run abandoned the attempt ' + 'a'*24 + ' and the old generation runs', str(error))
        self.assertEqual(executed.call_count, 2)  # retirement before the update, none after the failure

    def test_a_booted_attempt_or_a_failed_closure_keeps_the_resume_command(self):
        for close, note in (({'return_value': False}, None),
                            ({'side_effect': RuntimeError('dom0 unreachable')}, 'closing the unbooted attempt also failed')):
            with self.subTest(note=note):
                error, closing, _ = self.failed_run(close)
                closing.assert_called_once_with('boxa', 'router', 'a'*24)
                self.assertIn('resume with: ansible/bin/platform-update update --box boxa --role router --resume ' + 'a'*24, str(error))
                if note: self.assertIn(note + ': RuntimeError: dom0 unreachable', str(error))
                else: self.assertNotIn('abandoned', str(error))

    def test_a_failure_before_the_operation_started_closes_nothing(self):
        error, closing, _ = self.failed_run({'return_value': True}, started=False)
        closing.assert_not_called()
        self.assertEqual(str(error), 'frozen service execution failed; inspect /frozen/execution.log')

    def test_installed_profile_cleans_before_build_and_after_unchanged_health(self):
        with patch.object(self.nightly.platform_source,'snapshot',return_value=self.view), \
             patch.object(updates,'authority',return_value=None), \
             patch.object(updates,'step',return_value={'pending':[],'installed':{'image':'c'*24}}), \
             patch.object(updates,'execute',return_value={'state':'complete','replaced':False}), \
             patch.object(self.nightly.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext), \
             patch.object(self.nightly.inputs,'revision',return_value='a'*40), \
             patch.object(self.nightly.infrastructure_images,'local_action',return_value={'state':'candidate-reused','operation_id':'c'*24}) as image:
            self.nightly.service_runs(self.view,['boxa'])
        self.assertEqual([c.args[3] for c in image.call_args_list],
                         ['cleanup-before','prepare','cleanup'])
        self.assertTrue(all(c.args[4]=='c'*24 for c in image.call_args_list if c.args[3]!='prepare'))

    def test_service_failure_marks_the_whole_nightly_run_failed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary, patch.object(self.nightly,'STATE',Path(temporary)), \
             patch.object(self.nightly,'authority',return_value=self.view), \
             patch.object(self.nightly,'boot_check',return_value={}),patch.object(self.nightly,'log_retention',return_value={}), \
             patch.object(self.nightly,'relay_check',return_value={}),patch.object(self.nightly,'health_check',return_value={}), \
             patch.object(self.nightly,'service_runs',side_effect=RuntimeError('service reboot incomplete')):
            self.assertEqual(self.nightly.main(['--box','boxa','--services']),1)
            self.assertEqual(json.loads((Path(temporary)/'owner-boxa.json').read_text())['state'],'failed')

    def test_pending_operation_stops_before_upstream_work(self):
        with patch.object(self.nightly.platform_source,'snapshot',return_value=self.view), \
             patch.object(updates,'authority',return_value=None), \
             patch.object(updates,'step',return_value={'pending':[{'role':'air','operation_id':'b'*24}]}), \
             patch.object(self.nightly.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext), \
             patch.object(self.nightly.infrastructure_images,'local_action') as prepare:
            with self.assertRaisesRegex(RuntimeError,'--resume'):self.nightly.service_runs(self.view,['boxa'])
            prepare.assert_not_called()

    def test_selected_vpn_retires_after_acceptance_before_image_cleanup(self):
        events=[]
        def execute(*args,**kwargs):
            events.append('retire' if kwargs.get('retire') else 'accepted')
            return {'state':'complete','replaced':True}
        def image(*args):
            events.append(args[3])
            return {'state':'candidate-reused','operation_id':'b'*24}
        with patch.object(self.nightly.platform_source,'snapshot',return_value=self.view), \
             patch.object(updates,'authority',return_value=None), \
             patch.object(updates,'step',return_value={'pending':[]}), \
             patch.object(updates,'execute',side_effect=execute) as update, \
             patch.object(self.nightly.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext), \
             patch.object(self.nightly.inputs,'revision',return_value='a'*40), \
             patch.object(self.nightly.infrastructure_images,'local_action',side_effect=image):
            self.nightly.service_runs(self.view,['boxa'],roles=['vpn-egress'])
        self.assertEqual(events,['retire','prepare','accepted','retire','cleanup'])
        self.assertTrue(all(c.args[1]=='vpn-egress' for c in update.call_args_list))

    def test_failed_vpn_verification_stops_before_final_retirement_and_cleanup(self):
        with patch.object(self.nightly.platform_source,'snapshot',return_value=self.view), \
             patch.object(updates,'authority',return_value=None), \
             patch.object(updates,'step',return_value={'pending':[]}), \
             patch.object(updates,'execute',side_effect=[{'state':'complete'},RuntimeError('VPN verification incomplete')]) as update, \
             patch.object(self.nightly.runtime,'vm_update_installation_lock',side_effect=contextlib.nullcontext), \
             patch.object(self.nightly.inputs,'revision',return_value='a'*40), \
             patch.object(self.nightly.infrastructure_images,'local_action',return_value={'state':'candidate-reused','operation_id':'b'*24}) as image:
            with self.assertRaisesRegex(RuntimeError,'VPN verification incomplete'):
                self.nightly.service_runs(self.view,['boxa'],roles=['vpn-egress'])
        self.assertEqual(update.call_count,2)
        self.assertEqual([c.args[3] for c in image.call_args_list],['prepare'])



class UnbootedAttempts(unittest.TestCase):
    """A failed attempt whose new VM never started is abandoned; a booted one stays."""
    def close(self, assignment, pending=True, role='air', state='abandoned'):
        observed = {'pending': [{'operation_id': 'a'*24, 'role': role}] if pending else [], 'assignment': assignment}
        closed = {'reservation': {'operation': 'a'*24, 'owner': 'air'}}
        with patch.object(updates, 'step', return_value=observed), patch.object(updates, 'progress'), \
                patch.object(updates, 'execute', return_value={'state': state}) as execute, \
                patch.object(air_maintenance, 'progress'), \
                patch.object(air_maintenance, 'remote', return_value=closed), \
                patch.object(air_maintenance, 'release', return_value={'workspace': 'restored'}) as release:
            return updates.close_unbooted('boxa', role, 'a'*24), execute, release

    def test_an_attempt_whose_new_vm_never_started_is_abandoned_and_opens_the_runner(self):
        # Before arm, the boot assignment still names the previous operation.
        for assignment in ({'operation_id': 'b'*24, 'stage': 'complete'},
                           *({'operation_id': 'a'*24, 'stage': stage} for stage in ('armed', 'stopping', 'stopped', 'recovered'))):
            with self.subTest(stage=assignment['stage']):
                closed, execute, release = self.close(assignment)
                self.assertTrue(closed)
                execute.assert_called_once_with('boxa', 'air', resume='a'*24, lock_held=True, abandon=True)
                release.assert_called_once_with('boxa', 'a'*24)

    def test_only_a_runner_closure_is_released(self):
        closed, execute, release = self.close({'operation_id': 'a'*24, 'stage': 'armed'}, role='router')
        self.assertTrue(closed); execute.assert_called_once(); release.assert_not_called()

    def test_a_booted_recovering_or_ended_attempt_stays(self):
        # A fenced runner candidate has ended (stage failed) and is no longer pending.
        for stage, pending in (('starting', True), ('booted', True), ('tested', True), ('recovering', True), ('failed', False)):
            with self.subTest(stage=stage):
                closed, execute, release = self.close({'operation_id': 'a'*24, 'stage': stage}, pending)
                self.assertFalse(closed); execute.assert_not_called(); release.assert_not_called()

    def test_an_abandon_that_does_not_end_abandoned_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, 'could not be abandoned: retired'):
            self.close({'operation_id': 'a'*24, 'stage': 'armed'}, state='retired')


class FrozenNetworkEnvironmentTest(unittest.TestCase):
    def test_native_subscription_seed_preserves_existing_cache_and_age(self):
        import copy, datetime, grp, os, pwd, shutil, subprocess, tempfile, yaml
        if not shutil.which('ansible-playbook'): self.skipTest('controller Ansible is required')
        tasks=yaml.safe_load((ROOT/'ansible/roles/vpn-egress-runtime/tasks/main.yml').read_text())
        selected=[copy.deepcopy(t) for t in tasks if t['name'] in (
            'Inspect the subscription cache without changing its age',
            'Seed a missing subscription cache before startup')]
        self.assertEqual(len(selected),2)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); cache=root/'guest/proxies/test.yaml'; cache.parent.mkdir(parents=True)
            seed=root/'seed.yaml'; seed.write_text('first validated seed'); seed.chmod(0o600)
            text=yaml.safe_dump(selected).replace('/var/lib/vpn-egress/',str(root/'guest')+'/')
            text=text.replace('owner: vpn-egress','owner: '+pwd.getpwuid(os.getuid()).pw_name)
            text=text.replace('group: vpn-egress','group: '+grp.getgrgid(os.getgid()).gr_name)
            variables={'vpn_egress_config':{'proxy-providers':{'relays':{'path':'./proxies/test.yaml'}}},
                       'vpn_egress_subscription_seed':str(seed),'vpn_egress_subscription_mtime':'202610140000.00'}
            def converge():
                play=root/'play.yml'
                play.write_text(yaml.safe_dump([{'hosts':'localhost','connection':'local','gather_facts':False,
                    'vars':variables,'tasks':yaml.safe_load(text)}]))
                result=subprocess.run(['ansible-playbook','-i','localhost,',str(play)],text=True,capture_output=True,
                    timeout=60,env=dict(os.environ,ANSIBLE_NOCOLOR='1',ANSIBLE_STDOUT_CALLBACK='default'))
                self.assertEqual(result.returncode,0,result.stderr+result.stdout)
            converge()
            stamp=cache.stat().st_mtime_ns
            self.assertEqual(cache.read_text(),'first validated seed')
            self.assertEqual(datetime.datetime.fromtimestamp(cache.stat().st_mtime,datetime.timezone.utc).isoformat(),
                             '2026-10-14T00:00:00+00:00')
            seed.write_text('new controller seed'); variables['vpn_egress_subscription_mtime']='202610150000.00'
            cache.write_text('live native subscription'); os.utime(cache,ns=(stamp,stamp))
            converge()
            self.assertEqual(cache.read_text(),'live native subscription')
            self.assertEqual(cache.stat().st_mtime_ns,stamp)
            cache.unlink()  # A new root receives the frozen seed and its recorded age.
            converge()
            self.assertEqual(cache.read_text(),'new controller seed')
            self.assertEqual(datetime.datetime.fromtimestamp(cache.stat().st_mtime,datetime.timezone.utc).isoformat(),
                             '2026-10-15T00:00:00+00:00')

    def test_real_ansible_converges_existing_account_without_changing_uid(self):
        import os, shutil, subprocess, tempfile, yaml
        if not shutil.which('ansible-playbook'): self.skipTest('controller Ansible is required')
        tasks=yaml.safe_load((ROOT/'ansible/roles/vpn-egress-runtime/tasks/main.yml').read_text())
        task=copy.deepcopy(next(t for t in tasks if t['name']=='Set the existing proxy account group home and shell'))
        task.pop('notify')
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); database=root/'passwd'
            database.write_text('root:x:0:0:root:/root:/bin/ash\nvpn-egress:x:102:65533::/var/empty:/sbin/nologin\n')
            task['ansible.builtin.lineinfile']['path']=str(database)
            play=root/'play.yml';play.write_text(yaml.safe_dump([{'hosts':'localhost','connection':'local','gather_facts':False,
                'vars':{'ansible_facts':{'getent_group':{'vpn-egress':['x','103','']}}},'tasks':[task]}]))
            for expected_changed in (1,0):
                result=subprocess.run(['ansible-playbook','-i','localhost,',str(play)],text=True,capture_output=True,
                    timeout=60,env=dict(os.environ,ANSIBLE_NOCOLOR='1',ANSIBLE_STDOUT_CALLBACK='default'))
                self.assertEqual(result.returncode,0,result.stderr+result.stdout)
                self.assertIn('changed='+str(expected_changed),result.stdout)
                self.assertEqual(database.read_text(),'root:x:0:0:root:/root:/bin/ash\nvpn-egress:x:102:103::/var/lib/vpn-egress:/sbin/nologin\n')

    def test_real_ansible_resolves_the_frozen_role_from_an_unrelated_directory(self):
        import os, shutil, tempfile
        if not shutil.which('ansible-playbook'): self.skipTest('controller Ansible is required')
        with tempfile.TemporaryDirectory() as temporary:
            work=Path(temporary)
            ansible=work/'public/ansible'; (ansible/'bin').mkdir(parents=True)
            (ansible/'roles/frozen-fixture/tasks').mkdir(parents=True)
            (ansible/'roles/frozen-fixture/tasks/main.yml').write_text('- ansible.builtin.debug: {msg: frozen}\n')
            (ansible/'ansible.cfg').write_text('[defaults]\nroles_path = ./roles\n')
            play=work/'outside.yml'; play.write_text('- hosts: all\n  gather_facts: false\n  roles: [frozen-fixture]\n')
            (ansible/'playbooks').mkdir()
            (ansible/'playbooks/69-air-network.yml').write_text(play.read_text())
            (ansible/'execution-inventory').mkdir()
            (ansible/'execution-inventory/hosts').write_text('localhost-router ansible_connection=local\nlocalhost-ops ansible_connection=local\n')
            (work/'inventory').mkdir()
            (work/'inventory/hosts.json').write_text(json.dumps({'all':{'hosts':{host:{'ansible_connection':'local'} for host in ('localhost-router','localhost-ops')}}}))
            for existing in (None, '/absent/ansible.cfg'):
                with patch.dict(os.environ):
                    if existing is None: os.environ.pop('ANSIBLE_CONFIG',None)
                    else: os.environ['ANSIBLE_CONFIG']=existing
                    with patch.object(updates.vpn_egress_provisioning.compiler,'compile_registry',return_value={'registry_sha512':'a','compiler_version':'v'}):
                        execution.reconcile_vpn_network('localhost',work,{'registry': {'boxes': {'localhost': {}}}})
                    self.assertEqual(os.environ.get('ANSIBLE_CONFIG'),existing)

    def test_frozen_ansible_configuration_is_selected_and_environment_restored(self):
        import vm_service_updates as updates
        import os
        from pathlib import Path
        from unittest.mock import patch
        for existing in (None, '/other/ansible.cfg'):
            for fail in (False, True):
                environment={} if existing is None else {'ANSIBLE_CONFIG':existing}
                def network(box, view, *, repo, inventory):
                    self.assertEqual(os.environ['ANSIBLE_CONFIG'], '/frozen/public/ansible/ansible.cfg')
                    if fail: raise RuntimeError('fixture network failure')
                with self.subTest(existing=existing,fail=fail), patch.dict(os.environ,environment,clear=True), patch.object(updates.vpn_egress_provisioning,'network',side_effect=network):
                    if fail:
                        with self.assertRaisesRegex(RuntimeError,'fixture network failure'):
                            execution.reconcile_vpn_network('boxa',Path('/frozen'),{})
                    else:
                        execution.reconcile_vpn_network('boxa',Path('/frozen'),{})
                    self.assertEqual(os.environ.get('ANSIBLE_CONFIG'),existing)

if __name__ == '__main__':
    unittest.main()


class ControllerCreation(unittest.TestCase):
    """The guardian creates the first ops VM of a box (doc/platform-updates.md#vm-creation)."""
    def setUp(self):
        for target, name, value in ((updates, 'authority', None), (updates.inputs, 'revision', 'c'*40),
                                    (updates, 'step', {'pending': [], 'installed': None, 'assignment': None})):
            p = patch.object(target, name, return_value=value); setattr(self, name, p.start()); self.addCleanup(p.stop)
        p = patch.object(updates.runtime, 'vm_update_installation_lock', side_effect=contextlib.nullcontext); p.start(); self.addCleanup(p.stop)

    def test_a_creation_freezes_declared_inputs_without_a_probe(self):
        receipt = {'files': {'inputs.json': {'profile': 'ops-alpine-v1', 'profile_sha512': 'p'}, 'candidate.json': {'boot_test': {}},
                             'release-evidence.json': {'kernel_release': '6.test', 'packages': []}}}
        frozen = {}
        def freeze(repo, variables, **_):
            frozen.update(variables); return Path('/nonexistent'), 'f'*128
        with patch.object(updates.vm_local_images, 'export_receipt', return_value=receipt), \
             patch.object(updates.vm_local_images, 'validate'), patch.object(updates, 'digest', return_value='p'), \
             patch.object(updates.images, 'qualify_profile'), patch('platform_updates.no_application_release'), \
             patch.object(updates.configuration_identity, 'describe', return_value=('d'*128, {})), \
             patch('vm_control_updates.creation_configuration', return_value={'guardian': 'boxb', 'toolchains': {'collection': {}}}), \
             patch.object(updates.inputs, 'run', return_value='git@github.com:o/klokast-instance.git'), \
             patch.object(updates.inputs, 'freeze', side_effect=freeze), patch.object(updates.inputs, 'save'), \
             patch('vm_control_updates.source_archive'), \
             patch.object(updates.vm_service_probe, 'probe', side_effect=AssertionError('a creation has no old VM')), \
             patch.object(updates, 'finish_frozen', return_value={'state': 'complete', 'replaced': False}) as finish:
            updates.create('boxa', 'ops', image='a'*24)
        config = frozen['service_configuration']
        self.assertTrue(config['creation']); self.assertNotIn('before', config)
        self.assertEqual((config['accounts'], config['source_files'], config['root_partition']),
                         (updates.CREATION_ACCOUNTS, {}, ''))
        self.assertEqual(config['controller_source']['public_commit'], 'c'*40)
        finish.assert_called_once()

    def test_a_creation_refuses_a_box_with_a_generation_or_another_role(self):
        with self.assertRaisesRegex(RuntimeError, 'supported only for ops'): updates.create('boxa', 'air', image='a'*24)
        with self.assertRaisesRegex(RuntimeError, 'requires --image'): updates.create('boxa', 'ops', image=None)
        for observed in ({'pending': [], 'installed': {'image': 'x'}, 'assignment': None},
                         {'pending': [], 'installed': None, 'assignment': {'stage': 'complete'}},
                         {'pending': [], 'installed': None, 'assignment': {'stage': 'failed'},
                          'failed': {'requested_configuration': {}}}):
            self.step.return_value = observed
            with self.subTest(observed=observed), self.assertRaisesRegex(RuntimeError, 'has an accepted generation; replace it'):
                updates.create('boxa', 'ops', image='a'*24)

    def test_the_key_is_minted_only_without_a_device_of_that_name_and_errors_keep_the_text(self):
        def run(peers, minted):
            def fake(argv, **_):
                if argv[0] == 'tailscale':
                    return subprocess.CompletedProcess(argv, 0, json.dumps({'Peer': {'k': {'HostName': h} for h in peers}}), '')
                return minted
            return patch.object(execution.subprocess, 'run', side_effect=fake)
        good = subprocess.CompletedProcess([], 0, 'tskey-auth-kkkkkkkkkk\n', '')
        with run(['boxb-ops'], good):
            self.assertEqual(execution.enrollment_key('boxa', 'ops'), 'tskey-auth-kkkkkkkkkk')
        with run(['boxa-ops'], good), self.assertRaisesRegex(RuntimeError, 'already has a device named boxa-ops'):
            execution.enrollment_key('boxa', 'ops')
        with run([], subprocess.CompletedProcess([], 1, '', 'oauth: native broker text')), \
                self.assertRaisesRegex(RuntimeError, 'ts-authkey-ops failed on this controller: oauth: native broker text'):
            execution.enrollment_key('boxa', 'ops')

    def test_only_the_advance_of_a_creation_carries_a_key_and_only_in_the_environment(self):
        with self.assertRaisesRegex(RuntimeError, 'only the advance step of a controller creation'):
            service.step('boxa', 'ops', 'prepare', enrollment_key='k')
        calls = []
        def run(argv, **kwargs):
            calls.append((argv, kwargs['env'].get('KLOKAST_ENROLLMENT_KEY')))
            output = Path(json.loads(Path(argv[argv.index('-e') + 1][1:]).read_text())['service_result_path'])
            output.write_text('{}')
            return subprocess.CompletedProcess(argv, 0)
        with patch.object(service, 'authority'), patch.object(service.subprocess, 'run', side_effect=run):
            service.step('boxa', 'ops', 'advance', operation='b'*24, enrollment_key='tskey-auth-kkkkkkkkkk')
        self.assertEqual(calls[0][1], 'tskey-auth-kkkkkkkkkk')
        self.assertNotIn('tskey-auth-kkkkkkkkkk', ' '.join(calls[0][0]))

    def test_a_created_controller_measures_its_mirrors_before_its_checks(self):
        import vm_control_updates
        calls = []
        def run(argv, **kwargs):
            calls.append((argv, kwargs['input'])); return subprocess.CompletedProcess(argv, 1, '', 'mirror: native text')
        variables = {'service_configuration': {'creation': True, 'download_country': 'CN'}}
        with patch('vm_service_runtime.authority'), patch.object(vm_control_updates.subprocess, 'run', side_effect=run):
            with self.assertRaisesRegex(RuntimeError, 'Alpine mirror selection failed on boxa-ops: mirror: native text'):
                vm_control_updates.configure('boxa', 'ops', None, variables)
        self.assertEqual(calls[0][0], ['tailscale', 'ssh', 'smith@boxa-ops', 'sh', '-s', '--', 'boxa', 'CN'])
        self.assertIn('--initialize', calls[0][1])
        with patch('vm_service_runtime.authority'), patch.object(vm_control_updates.subprocess, 'run') as replacement:
            vm_control_updates.configure('boxa', 'ops', None, {'service_configuration': {}})
        replacement.assert_not_called()

    def test_a_created_controller_is_checked_against_its_frozen_accounts(self):
        import vm_control_probe
        accounts = updates.CREATION_ACCOUNTS
        state = {'box': 'boxa', 'role': 'ops', 'data_uuid': 'u', 'new_uuid': 'n',
                 'requested_configuration': {'creation': True, 'accounts': accounts, 'guardian': 'boxb',
                                             'image_evidence': {'kernel_release': '6', 'packages_sha512': 'p'}}}
        after = {'identity': {'ssh': 'x'}, 'accounts': accounts, 'retained_uuid': 'u', 'xen_uuid': 'n',
                 'persistent_storage': {'kind': 'klokast.infrastructure-storage.v1', 'box': 'boxa', 'role': 'ops',
                                        'filesystem_uuid': 'u', 'accounts': accounts},
                 'guard': {'guardians': {'boxa': 'boxb'}}, 'disposable_root': True, 'kernel': '6', 'packages_sha512': 'p',
                 'kernel_modules': True, 'online': True, 'firewall': True, 'service': True}
        self.assertTrue(vm_control_probe.verify(None, after, state)['identity'])
        with self.assertRaisesRegex(RuntimeError, 'identity, accounts or retained data changed'):
            vm_control_probe.verify(None, dict(after, accounts=dict(accounts, smith=[1001, 1001])), state)
        state['requested_configuration'].pop('creation')
        with self.assertRaisesRegex(RuntimeError, 'only a controller creation has no evidence'):
            vm_control_probe.verify(None, after, state)
