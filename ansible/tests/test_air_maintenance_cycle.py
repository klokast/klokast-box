import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'lib'))
import air_maintenance_cycle as cycle


class MaintenanceCycle(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.path=Path(temporary.name)/'record.json'
        self.record={'phase':'started'}
        lock=patch.object(cycle.runtime,'vm_update_installation_lock',contextlib.nullcontext)
        lock.start();self.addCleanup(lock.stop)

    def test_lost_replacement_reply_retains_exact_resume_id(self):
        before={'pending':[],'installed':{'operation_id':'old'}}
        def interrupted(box,role,**kwargs):
            if kwargs.get('retire'):return {'state':'complete'}
            kwargs['operation_started']('a'*24,Path('/private/frozen'),before)
            raise RuntimeError('connection ended after allocation')
        with patch.object(cycle.service,'step',return_value=before),patch.object(cycle.updates,'execute',side_effect=interrupted), \
                patch.object(cycle.updates,'close_unbooted',side_effect=RuntimeError('boxa-dom0 did not answer')), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError,'connection ended after allocation; closing the unbooted attempt also failed: '
                                        'RuntimeError: boxa-dom0 did not answer'):
                cycle.update('boxa','air','b'*24,self.path,self.record)
        record=json.loads(self.path.read_text())
        self.assertEqual(record['vm_operation'],'a'*24)
        pending={'pending':[{'operation_id':'a'*24}],'operation':{'operation_id':'a'*24},'installed':None}
        result={'state':'complete','image':'image','operation_id':'a'*24}
        with patch.object(cycle.service,'step',return_value=pending),patch.object(cycle.updates,'execute',return_value=result) as execute:
            cycle.update('boxa','air','b'*24,self.path,record)
            self.assertEqual(execute.call_args.kwargs['resume'],'a'*24)
            self.assertNotIn('migrate_root_data',execute.call_args.kwargs)
        self.assertEqual(json.loads(self.path.read_text())['phase'],'complete')

    def test_a_failed_attempt_whose_new_vm_never_started_is_closed(self):
        # An open attempt blocks the other updates of the box; a resume runs the same frozen code again.
        before={'pending':[],'installed':{'operation_id':'old'}}
        resume='; resume with: ansible/bin/platform-update update --box boxa --role air --resume '+'a'*24
        order=[]
        def failing(box,role,**kwargs):
            order.append('retire' if kwargs.get('retire') else 'attempt')
            if kwargs.get('retire'):return {'state':'complete'}
            kwargs['operation_started']('a'*24,Path('/private/frozen'),before)
            raise RuntimeError('frozen service execution failed; inspect /private/frozen/execution.log'+resume)
        for closed in (True,False):
            with self.subTest(closed=closed),patch.object(cycle.service,'step',return_value=before), \
                    patch.object(cycle.updates,'execute',side_effect=failing), \
                    patch.object(cycle.updates,'close_unbooted',return_value=closed) as close:
                with self.assertRaisesRegex(RuntimeError,'inspect /private/frozen/execution.log') as failed:
                    cycle.update('boxa','air','b'*24,self.path,{'phase':'started'})
                close.assert_called_once_with('boxa','air','a'*24)
            saved=json.loads(self.path.read_text())
            self.assertEqual((saved.get('vm_operation'),saved.get('abandoned')),(None,['a'*24]) if closed else ('a'*24,None))
            self.assertEqual(resume in str(failed.exception),not closed)
            self.assertEqual('the update abandoned the attempt '+'a'*24 in str(failed.exception),closed)
        # The disks that an earlier abandoned attempt left go before a new attempt allocates its own.
        self.assertEqual(order,['retire','attempt']*2)

    def test_an_error_before_the_attempt_started_closes_nothing(self):
        import nightly_runs
        for error in (RuntimeError('image preparation is incomplete'),nightly_runs.Cancelled('job was cancelled')):
            with patch.object(cycle.service,'step',return_value={'pending':[],'installed':None,'assignment':{'stage':'failed'}}), \
                    patch.object(cycle.updates,'execute',side_effect=error),patch.object(cycle.updates,'close_unbooted') as close:
                with self.assertRaises(type(error)) as raised:cycle.update('boxa','vpn-egress','b'*24,self.path,{'phase':'started'})
            self.assertIs(raised.exception,error);close.assert_not_called()

    def test_service_roles_update_without_a_runner_or_implicit_migration(self):
        view={'instance':{'boxes':{'boxa':{'vpn-egress':{'clients':[]}},'boxb':{}},'airunners':['boxb-air']}}
        absent={'pending':[],'installed':None}
        with tempfile.TemporaryDirectory() as d,patch.object(cycle,'ROOT',Path(d)), \
                patch.object(cycle.source,'require_controller'),patch.object(cycle.source,'snapshot',return_value=view), \
                patch.object(cycle.service,'step',return_value=absent), \
                patch.object(cycle.updates,'execute',return_value={'state':'complete','image':'image'}) as execute:
            cycle.step('update','boxa','b'*24,'vpn-egress')
            self.assertEqual(execute.call_args.args,('boxa','vpn-egress'))
            self.assertNotIn('migrate_root_data',execute.call_args.kwargs)
            self.assertNotIn('maintenance',execute.call_args.kwargs)
            with self.assertRaisesRegex(RuntimeError,'does not declare the runner boxa-air'):cycle.step('update','boxa','c'*24,'air')
            # The workspace move used the activity step; only the image update remains.
            with self.assertRaisesRegex(RuntimeError,'only the update of a VM role'):cycle.step('activity','boxa','c'*24)
            with self.assertRaisesRegex(RuntimeError,'not declared'):cycle.step('update','boxa','d'*24,'print')

    def test_unrelated_pending_operation_is_not_adopted(self):
        with patch.object(cycle.service,'step',return_value={'pending':[{'operation_id':'foreign','role':'air'}]}), \
                patch.object(cycle.updates,'execute') as execute:
            with self.assertRaisesRegex(RuntimeError,'another VM transaction is pending; resume with: ansible/bin/platform-update '
                                        'update --box boxa --role air --resume foreign'):
                cycle.update('boxa','air','b'*24,self.path,self.record)
            execute.assert_not_called()

    def test_unallocated_retry_requires_the_same_previous_generation(self):
        self.record.update(vm_operation='a'*24,previous_generation='old')
        observed={'pending':[],'operation':None,'installed':{'operation_id':'new'}}
        with patch.object(cycle.service,'step',return_value=observed),patch.object(cycle.updates,'execute') as execute:
            with self.assertRaisesRegex(RuntimeError,'generation changed'):
                cycle.update('boxa','air','b'*24,self.path,self.record)
            execute.assert_not_called()

    def test_fenced_attempt_ends_without_runner_access_and_needs_a_new_attempt(self):
        self.record.update(vm_operation='a'*24,previous_generation='old',inputs='/private/frozen')
        observed={'pending':[],'operation':{'operation_id':'a'*24},'installed':None,'failed':{'operation_id':'a'*24},
                  'assignment':{'operation_id':'a'*24,'stage':'failed'}}
        with patch.object(cycle.service,'step',return_value=observed), \
                patch.object(cycle.air_maintenance,'remote') as remote,patch.object(cycle.updates,'execute') as execute:
            result=cycle.update('boxa','air','b'*24,self.path,self.record)
        self.assertEqual(result['state'],'abandoned');self.assertIn('dom0 fenced it',result['reason'])
        remote.assert_not_called();execute.assert_not_called()
        saved=json.loads(self.path.read_text())
        self.assertNotIn('vm_operation',saved);self.assertEqual(saved['failed'],['a'*24])

    def test_replacement_of_a_fenced_runner_does_not_request_a_migration(self):
        fenced={'pending':[],'installed':None,'failed':{'operation_id':'f'*24,'requested_configuration':{}},
                'assignment':{'operation_id':'f'*24,'stage':'failed'}}
        with patch.object(cycle.service,'step',return_value=fenced), \
                patch.object(cycle.updates,'execute',return_value={'state':'complete','image':'image'}) as execute:
            cycle.update('boxa','air','b'*24,self.path,self.record)
        self.assertNotIn('migrate_root_data',execute.call_args.kwargs)
        self.assertIsNone(execute.call_args.kwargs['resume'])

    def test_a_declared_runner_without_a_generation_is_created(self):
        absent={'pending':[],'installed':None,'assignment':None}
        failed={'pending':[],'installed':None,'failed':{'operation_id':'f'*24,'requested_configuration':{'creation':True}},
                'assignment':{'operation_id':'f'*24,'stage':'failed'}}
        for observed in (absent,failed):
            with self.subTest(observed=observed),patch.object(cycle.service,'step',return_value=observed), \
                    patch.object(cycle.updates,'execute') as execute, \
                    patch.object(cycle.updates,'create',return_value={'state':'complete','image':'image'}) as create:
                cycle.update('boxa','air-x','b'*24,self.path,{'phase':'started'})
            execute.assert_not_called();self.assertEqual(create.call_args.args,('boxa','air-x'))

    def test_recovered_pre_boot_attempt_is_abandoned_and_needs_a_new_attempt(self):
        # The pre-boot deadline passed; dom0 recovery restored the old generation.
        self.record.update(vm_operation='a'*24,previous_generation='old',inputs='/private/frozen')
        observed={'pending':[{'operation_id':'a'*24,'stage':'prepared'}],'operation':None,
                  'assignment':{'operation_id':'a'*24,'stage':'recovered'},'installed':{'operation_id':'old'}}
        closed={'reservation':{'operation':'a'*24,'owner':'air'}}
        with patch.object(cycle.service,'step',return_value=observed), \
                patch.object(cycle.air_maintenance,'remote',return_value=closed), \
                patch.object(cycle.air_maintenance,'release',return_value={'cleared':True,'workspace':'restored'}) as release, \
                patch.object(cycle.updates,'step',return_value={'operation':{'requested_configuration':{}}}), \
                patch.object(cycle.updates,'execute',return_value={'state':'abandoned'}) as execute:
            result=cycle.update('boxa','air','b'*24,self.path,self.record)
        execute.assert_called_once_with('boxa','air',resume='a'*24,lock_held=True,abandon=True)
        # The attempt closed the runner before it ended; the runner opens again at once.
        release.assert_called_once_with('boxa-air','a'*24)
        self.assertEqual((result['state'],result['operation_id']),('abandoned','a'*24))
        record=json.loads(self.path.read_text())
        self.assertNotIn('vm_operation',record);self.assertEqual(record['abandoned'],['a'*24])
        # The next attempt starts a new VM operation.
        after={'pending':[],'operation':None,'installed':{'operation_id':'old'}}
        with patch.object(cycle.service,'step',return_value=after), \
                patch.object(cycle.updates,'execute',return_value={'state':'complete','image':'new'}) as execute:
            cycle.update('boxa','air','b'*24,self.path,record)
        self.assertIsNone(execute.call_args.kwargs['resume'])

    def test_abandon_keeps_a_runner_closure_of_a_dom0_update(self):
        self.record.update(vm_operation='a'*24,previous_generation='old')
        observed={'pending':[],'operation':{'operation_id':'a'*24,'stage':'abandoned'},'installed':{'operation_id':'old'}}
        with patch.object(cycle.service,'step',return_value=observed), \
                patch.object(cycle.air_maintenance,'remote',return_value={'reservation':{'operation':'c'*24,'owner':'dom0'}}), \
                patch.object(cycle.air_maintenance,'release') as release:
            self.assertEqual(cycle.update('boxa','air','b'*24,self.path,self.record)['state'],'abandoned')
        release.assert_not_called()

    def test_attempt_abandoned_by_an_operator_needs_a_new_attempt(self):
        self.record.update(vm_operation='a'*24,previous_generation='old')
        observed={'pending':[],'operation':{'operation_id':'a'*24,'stage':'abandoned'},
                  'assignment':{'operation_id':'a'*24,'stage':'recovered'},'installed':{'operation_id':'old'}}
        with patch.object(cycle.service,'step',return_value=observed),patch.object(cycle.updates,'execute') as execute, \
                patch.object(cycle.air_maintenance,'remote',return_value={'reservation':None}):
            self.assertEqual(cycle.update('boxa','air','b'*24,self.path,self.record)['state'],'abandoned')
        execute.assert_not_called();self.assertNotIn('vm_operation',json.loads(self.path.read_text()))

    def test_retired_attempt_replaced_by_another_generation_needs_a_new_attempt(self):
        self.record.update(vm_operation='a'*24,previous_generation=None,inputs='/private/frozen')
        observed={'pending':[],'operation':{'operation_id':'a'*24,'stage':'finalized'},'operation_retired':True,
                  'assignment':{'operation_id':'c'*24,'stage':'complete'},'installed':{'operation_id':'c'*24}}
        with patch.object(cycle.service,'step',return_value=observed),patch.object(cycle.updates,'execute') as execute:
            result=cycle.update('boxa','router','b'*24,self.path,self.record)
        execute.assert_not_called()
        self.assertEqual((result['state'],result['operation_id']),('abandoned','a'*24))
        self.assertIn('generation '+'c'*24+' replaced it',result['reason'])
        record=json.loads(self.path.read_text())
        self.assertNotIn('vm_operation',record);self.assertEqual(record['retired'],['a'*24])
        # The next attempt starts a new VM operation.
        with patch.object(cycle.service,'step',return_value={'pending':[],'operation':None,'installed':{'operation_id':'c'*24}}), \
                patch.object(cycle.updates,'execute',return_value={'state':'complete','image':'new'}) as execute:
            cycle.update('boxa','router','b'*24,self.path,record)
        self.assertIsNone(execute.call_args.kwargs['resume'])

    def test_recovered_assignment_of_another_operation_is_not_abandoned(self):
        self.record.update(vm_operation='a'*24,previous_generation='old')
        observed={'pending':[{'operation_id':'a'*24}],'operation':{'operation_id':'a'*24},
                  'assignment':{'operation_id':'c'*24,'stage':'recovered'},'installed':None}
        with patch.object(cycle.service,'step',return_value=observed), \
                patch.object(cycle.updates,'execute',return_value={'state':'complete','image':'x'}) as execute:
            cycle.update('boxa','air','b'*24,self.path,self.record)
        self.assertEqual(execute.call_args.kwargs['resume'],'a'*24);self.assertNotIn('abandon',execute.call_args.kwargs)

    def test_complete_receipt_rechecks_health_without_new_replacement(self):
        result={'state':'complete','image':'same'}
        self.record.update(phase='complete',result=result,vm_operation='a'*24)
        installed={'operation_id':'a'*24,'image':'same','requested_configuration':{'before':{'identity':'kept'}}}
        with patch.object(cycle.service,'step',return_value={'pending':[],'installed':installed}), \
                patch.object(cycle.updates,'execute') as execute, \
                patch.object(cycle.vm_service_probe,'probe',return_value={'identity':'kept'}), \
                patch.object(cycle.vm_service_probe,'verify') as verify:
            self.assertEqual(cycle.update('boxa','air','b'*24,self.path,self.record),result)
            execute.assert_not_called();verify.assert_called_once()


if __name__=='__main__':unittest.main()
