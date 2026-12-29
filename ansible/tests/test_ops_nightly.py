"""Nightly runs: the owner run updates one owned box; the guardian run replaces the router and the ops VM of one guarded box."""
import contextlib
import copy
import io
import json
import re
import secrets
from pathlib import Path
import tempfile
import unittest
from unittest.mock import ANY, call, patch
from test_infrastructure_guest import load, ROOT


def view(local='boxa', controllers=('boxa', 'boxb')):
    """Return an Instance view where each controller owns itself and the next one in order guards it."""
    ring = sorted(controllers)
    boxes = sorted(set(ring) | {'boxa', 'boxb'})
    guardians = {box: (ring[(ring.index(box) + 1) % len(ring)] if len(ring) > 1 else None) if box in ring else ring[0]
                 for box in boxes}
    window = min(6, 24 // len(boxes))
    maintenance = {box: {'owner': i * window, 'guardian': i * window + window // 2 if guardians[box] else None}
                   for i, box in enumerate(boxes)}
    return {'instance': {'controllers': list(ring), 'boxes': {box: {} for box in boxes}, 'airunners': []},
            'controllers': {'local': local, 'platform_owner': ring[0],
                            'owners': {box: box if box in ring else ring[0] for box in boxes},
                            'guardians': guardians, 'maintenance_window_hours': window,
                            'maintenance_hours': maintenance}}


class NightlyFixture(unittest.TestCase):
    def setUp(self):
        self.m = load('ops_nightly_test', ROOT / 'ansible/bin/ops-controller-nightly')
        import vm_image_update
        self.common = True
        self.view = view()
        # A test of the order of the service updates uses the real loop.
        self.service_runs = self.m.service_runs
        for target, name, kwargs in (
            (self.m, 'command', {'return_value': ''}),
            (self.m, 'peer_locks', {'side_effect': lambda box, caller, check=None: contextlib.nullcontext()}),
            (self.m, 'guardian_work', {'return_value': None}),
            (self.m.platform_source, 'snapshot', {'side_effect': lambda: self.view}),
            (self.m.inputs, 'revision', {'return_value': 'e' * 40}),
            (self.m.inputs, 'record_run', {}),
            (self.m.controller_checkout, 'update', {'return_value': {'previous': 'e' * 40, 'commit': 'e' * 40}}),
            (self.m.runtime, 'vm_update_installation_lock', {'side_effect': contextlib.nullcontext}),
            (self.m.replacement, 'authority', {'return_value': 'boxa'}),
            (self.m.replacement, 'common_lifecycle', {'side_effect': lambda box: self.common}),
            # After replacement.authority: self.mock_authority is the nightly Instance view.
            (self.m, 'authority', {'side_effect': lambda: self.view}),
            (vm_image_update, 'launching', {'side_effect': contextlib.nullcontext}),
            (vm_image_update, 'nightly_job', {'side_effect': lambda box, role: (secrets.token_hex(12), None)}),
            (vm_image_update, 'run_job', {'return_value': {'state':'complete','replaced':True}}),
            (self.m, 'service_runs', {'return_value': [{'state': 'complete'}]}),
            (self.m, 'log_retention', {'return_value': {'local': {'state': 'reachable'}}}),
            (self.m, 'boot_check', {'return_value': {'state': 'complete', 'observed': 2}}),
            (self.m, 'health_check', {'return_value': {'state': 'complete', 'machines': []}}),
            (self.m, 'relay_check', {'return_value': {'state': 'complete', 'gateways': []}}),
            (self.m, 'path_check', {'return_value': {'state': 'complete', 'box': 'boxa', 'via_derp': [], 'failed': []}}),
        ):
            mock = patch.object(target, name, **kwargs); value = mock.start(); self.addCleanup(mock.stop)
            setattr(self, 'mock_' + name, value)

    def guardian(self, box, dom0=False, updates=None, **options):
        """Do a guardian run, as main() does it with the machine updates of its record."""
        return self.m.guardian_run(box, dom0, False, updates or self.m.MachineUpdates({}, lambda: None), **options)

    def updated(self):
        """Return the box and the role of each update job."""
        return [c.args[:2] for c in self.mock_run_job.call_args_list]

    def scheduled(self, *argv):
        # boxa-ops owns boxa and guards boxb.
        if '--box' not in argv:
            argv = (*argv, '--box', 'boxb' if '--guardian' in argv else 'boxa')
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        state = Path(directory.name)
        with patch.object(self.m, 'STATE', state), contextlib.redirect_stdout(None), contextlib.redirect_stderr(None):
            code = self.m.main(list(argv))
        return code, state


def router_then_ops(box):
    return [(box, 'router'), (box, 'ops')]


class GuardianTests(NightlyFixture):
    def test_the_guardian_replaces_the_router_and_the_ops_vm_of_the_guarded_box_under_its_locks(self):
        result = self.guardian('boxb', False)
        self.assertEqual(result['state'], 'complete')
        self.assertEqual([(r['box'], r['router']['state'], r['ops_update']) for r in result['guarded']],
                         [('boxb', 'complete', 'replaced')])
        self.assertEqual(self.updated(), router_then_ops('boxb'))
        self.mock_peer_locks.assert_called_once_with('boxb', 'boxa', check=ANY)
        # The run holds the locks of boxb-ops, so its jobs take none (DEC-JOBS-LOCKS).
        self.assertEqual({c.args[3].locks_held for c in self.mock_run_job.call_args_list}, {True})
        self.mock_command.assert_called_once_with(['sh', '-s'], stdin=self.m.CREDENTIALS, timeout=120)

    def test_each_controller_of_a_ring_guards_the_previous_one(self):
        # guardian(box) is the next controller in sorted order, so each controller guards the previous one.
        for local, guarded in (('boxa', 'boxc'), ('boxb', 'boxa'), ('boxc', 'boxb')):
            with self.subTest(local=local):
                self.mock_run_job.reset_mock()
                self.view = view(local, ('boxa', 'boxb', 'boxc'))
                self.guardian(guarded, False)
                self.assertEqual(self.updated(), router_then_ops(guarded))
                # A controller never works on a box that another controller guards.
                other = sorted({'boxa', 'boxb', 'boxc'} - {guarded})[0]
                with self.assertRaisesRegex(RuntimeError, 'guardian run refused: .*belong to its guardian'):
                    self.guardian(other, False)

    def test_unmigrated_controller_never_schedules_root_data_migration(self):
        self.common = False
        self.assertTrue(self.guardian('boxb', False)['guarded'][0]['ops']['migration_required'])
        # The router does not depend on the retained data of the ops VM.
        self.assertEqual(self.updated(), [('boxb', 'router')])

    def test_a_box_without_a_guardian_refuses_the_guardian_run(self):
        self.view = view('boxa', ('boxa',))
        # One controller has no guardian.
        with self.assertRaisesRegex(RuntimeError, 'guardian run refused: box boxa has no guardian'):
            self.guardian('boxa', False)
        self.mock_run_job.assert_not_called(); self.mock_peer_locks.assert_not_called()

    def test_a_credential_failure_blocks_the_replacement(self):
        self.mock_command.side_effect = RuntimeError('nightly command failed: sh')
        with contextlib.redirect_stderr(None):
            result = self.guardian('boxb', False)
        self.assertEqual(result['state'], 'failed')
        self.mock_run_job.assert_not_called()

    def test_a_plan_takes_no_peer_lock(self):
        import vm_service_updates
        with patch.object(vm_service_updates, 'execute', return_value={'state': 'planned'}) as execute:
            result = self.m.guardian_run('boxb', False, True)
        self.assertEqual(execute.call_args_list, [call('boxb', role, dry_run=True, lock_held=True) for role in ('router', 'ops')])
        self.assertEqual(result['state'], 'planned')
        self.mock_run_job.assert_not_called()
        self.mock_peer_locks.assert_not_called()

    def test_the_dom0_update_follows_the_router_and_the_ops_vm_inside_the_peer_locks(self):
        import dom0_updates
        order = []
        @contextlib.contextmanager
        def locks(box, caller, check=None):
            order.append('lock ' + box); yield; order.append('unlock ' + box)
        self.mock_peer_locks.side_effect = locks
        self.mock_run_job.side_effect = lambda *args: order.append(args[1]) or {'state': 'complete', 'replaced': False}
        def execute(box, **kwargs):
            order.append('dom0 status' if kwargs.get('status') else 'dom0')
            return {} if kwargs.get('status') else {'state': 'complete', 'box': box}
        with patch.object(dom0_updates, 'execute', side_effect=execute):
            result = self.guardian('boxb', True)
        self.assertEqual(order, ['lock boxb', 'dom0 status', 'router', 'ops', 'dom0', 'unlock boxb'])
        self.assertEqual((result['guarded'][0]['ops_update'], result['guarded'][0]['dom0']['state']), ('unchanged', 'complete'))

    def test_the_dom0_update_takes_the_locks_of_the_new_ops_vm(self):
        # The locks of the old ops VM end with it; the owner run of the new ops VM must not start during the dom0 update.
        import dom0_updates
        order = []
        @contextlib.contextmanager
        def locks(box, caller, check=None):
            order.append('lock ' + box); yield; order.append('unlock ' + box)
        self.mock_peer_locks.side_effect = locks
        self.mock_run_job.side_effect = lambda *args: order.append(args[1]) or {'state': 'complete', 'replaced': True}
        def execute(box, **kwargs):
            order.append('dom0 status' if kwargs.get('status') else 'dom0')
            return {} if kwargs.get('status') else {'state': 'complete', 'box': box}
        with patch.object(dom0_updates, 'execute', side_effect=execute):
            result = self.guardian('boxb', True)
        self.assertEqual(order, ['lock boxb', 'dom0 status', 'router', 'ops', 'unlock boxb', 'lock boxb', 'dom0', 'unlock boxb'])
        self.assertEqual(result['guarded'][0]['ops_update'], 'replaced')

    def test_the_run_record_holds_the_start_end_and_result_of_each_machine_update(self):
        import dom0_updates
        saves = []
        result = {}
        updates = self.m.MachineUpdates(result, lambda: saves.append(copy.deepcopy(result['machines'])))
        with patch.object(dom0_updates, 'execute', side_effect=lambda box, **kw: {} if kw.get('status') else
                          {'state': 'skipped', 'reason': 'not qualified'}):
            self.guardian('boxb', True, updates)
        self.assertEqual([(m['target'], m['state'], m.get('reason')) for m in result['machines']],
                         [('boxb-router', 'complete', None), ('boxb-ops', 'complete', None),
                          ('boxb-dom0', 'skipped', 'not qualified')])
        self.assertTrue(all(m['started'] <= m['finished'] for m in result['machines']))
        # The run first queues its updates, each with its own job ID; kk update refuses a queued machine.
        jobs = [m['job'] for m in result['machines']]
        self.assertEqual(saves[0], [{'target': target, 'job': job, 'state': 'queued'}
                                    for target, job in zip(('boxb-router', 'boxb-ops'), jobs)])
        self.assertTrue(all(re.fullmatch('[0-9a-f]{24}', job) for job in jobs) and len(set(jobs)) == 3)
        # The record is saved when each update starts, so a running run shows its machine.
        self.assertEqual([m['target'] for m in saves[1]], ['boxb-router', 'boxb-ops', 'boxb-dom0'])
        self.assertEqual(saves[2][0], {'target': 'boxb-router', 'job': jobs[0], 'started': result['machines'][0]['started'],
                                       'state': 'running'})
        self.assertEqual(len(saves), 8)
        # A failed update keeps its error; the run stops before the ops VM and the dom0, which stay queued
        # until the run ends.
        result.clear(); updates = self.m.MachineUpdates(result, lambda: None)
        self.mock_run_job.side_effect = RuntimeError('incomplete VM operation')
        with patch.object(dom0_updates, 'execute', return_value={}), contextlib.redirect_stderr(None):
            self.guardian('boxb', True, updates)
        self.assertEqual([(m['target'], m['state'], m.get('error')) for m in result['machines']],
                         [('boxb-router', 'failed', 'RuntimeError: incomplete VM operation'),
                          ('boxb-ops', 'queued', None), ('boxb-dom0', 'queued', None)])
        updates.close(None)
        self.assertEqual([(m['state'], m.get('reason')) for m in result['machines'][1:]],
                         [('skipped', 'the run ended before this update started')] * 2)

    def test_the_guardian_run_leaves_an_ops_vm_to_its_job_that_runs_now(self):
        import dom0_updates
        busy = 'the update job ' + 'a' * 24 + ' of boxb-ops runs now'
        self.mock_nightly_job.side_effect = lambda box, role: (None, busy) if role == 'ops' else ('d' * 24, None)
        with patch.object(dom0_updates, 'execute', side_effect=lambda box, **kw: {} if kw.get('status') else {'state': 'complete'}):
            result = self.guardian('boxb', True)['guarded'][0]
        self.assertEqual(self.updated(), [('boxb', 'router')])
        self.assertEqual((result['state'], result['ops_update'], result['ops']['reason'], result['dom0']['state']),
                         ('complete', 'skipped', busy, 'complete'))

    def test_a_failed_ops_update_stops_the_dom0_update_of_that_box(self):
        import dom0_updates
        self.mock_run_job.side_effect = RuntimeError('incomplete VM operation; resume with: X')
        with patch.object(dom0_updates, 'execute', return_value={}) as execute, contextlib.redirect_stderr(None):
            result = self.guardian('boxb', True)
        execute.assert_called_once_with('boxb', status=True)
        self.assertEqual(result['state'], 'failed')
        self.assertIn('resume with: X', result['error'])

    def test_the_guardian_run_waits_for_the_local_run_and_keeps_its_own_record(self):
        with patch.object(self.m, 'run_lock', wraps=self.m.run_lock) as lock:
            code, state = self.scheduled('--guardian')
        lock.assert_called_once_with(self.m.LOCAL_LOCK_SECONDS)
        saved = json.loads((state / 'guardian-boxb.json').read_text())
        self.assertEqual((code, saved['kind'], saved['box'], saved['state']), (0, 'guardian', 'boxb', 'complete'))
        self.assertFalse((state / 'owner-boxa.json').exists())
        self.mock_boot_check.assert_not_called(); self.mock_health_check.assert_not_called()
        self.assertTrue(all(p.name.endswith('-guardian-boxb.log') for p in state.glob('20*.log')))
        # The guardian checks its own paths to the box that it replaces and updates.
        self.mock_path_check.assert_called_once_with('boxb')
        self.assertEqual(saved['paths']['state'], 'complete')

    def test_a_failed_path_check_keeps_the_guardian_result(self):
        self.mock_path_check.side_effect = RuntimeError('no Tailscale status')
        code, state = self.scheduled('--guardian')
        saved = json.loads((state / 'guardian-boxb.json').read_text())
        self.assertEqual((code, saved['state'], saved['paths']),
                         (0, 'complete', {'state': 'failed', 'error': 'RuntimeError: no Tailscale status'}))

    def test_the_dom0_and_the_services_belong_to_one_run_kind(self):
        for argv in (['--box', 'boxa', '--dom0'], ['--box', 'boxb', '--guardian', '--services'],
                     ['--box', 'boxb', '--guardian', '--service-role', 'air'], ['--services'], ['--box', 'Boxa']):
            with self.subTest(argv=argv), contextlib.redirect_stderr(None), self.assertRaises(SystemExit):
                self.m.main(argv)


class OwnerTests(NightlyFixture):
    def test_the_owner_run_updates_the_services_of_its_owned_box_only(self):
        self.view = view('boxa', ('boxa', 'boxb', 'boxc'))
        code, state = self.scheduled('--service-role', 'air')
        self.mock_service_runs.assert_called_once_with(self.view, ['boxa'], False, roles=['air'], updates=ANY, until=ANY)
        self.mock_run_job.assert_not_called(); self.mock_peer_locks.assert_not_called()
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['kind'], saved['box'], saved['state'], saved['boxes']), (0, 'owner', 'boxa', 'complete', ['boxa']))
        # boxb belongs to boxb-ops.
        self.mock_service_runs.reset_mock()
        code, state = self.scheduled('--service-role', 'air', '--box', 'boxb')
        saved = json.loads((state / 'owner-boxb.json').read_text())
        self.assertEqual(code, 1)
        self.assertRegex(saved['error'], 'owner run refused: box boxb belongs to boxb-ops')
        self.mock_service_runs.assert_not_called()

    def test_each_run_records_its_source_commits_before_its_updates(self):
        # A push during the run must not stop its later machine updates; see doc/controller.md#nightly-coordinator.
        order = []
        self.mock_record_run.side_effect = lambda *repos: order.append(('record', *repos))
        self.mock_service_runs.side_effect = lambda *a, **k: order.append('services') or [{'state': 'complete'}]
        self.mock_run_job.side_effect = lambda box, role, *a: order.append(role) or {'state': 'complete'}
        for argv, steps in ((('--services',), ['services']), (('--guardian',), ['router', 'ops'])):
            with self.subTest(argv=argv):
                order.clear()
                code, _ = self.scheduled(*argv)
                self.assertEqual((code, order), (0, [('record', self.m.REPO, self.m.inputs.INSTANCE), *steps]))

    def test_a_run_starts_on_upstream_main_and_restarts_once_on_the_new_code(self):
        # As kk update does: a push deploys at the next run; see doc/controller.md#nightly-coordinator.
        import os
        self.addCleanup(os.environ.pop, self.m.SOURCE_STARTED, None)
        self.mock_update.return_value = {'previous': 'e' * 40, 'commit': 'f' * 40}
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        with patch.object(self.m.os, 'execv', side_effect=SystemExit('restarted')) as execv, \
                patch.object(self.m, 'run_lock', return_value=99), patch.object(self.m, 'STATE', Path(directory.name)), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(SystemExit, 'restarted'):
            self.m.main(['--services', '--box', 'boxa'])
        self.assertEqual(execv.call_args.args[1][1:], [str(Path(self.m.__file__).resolve()), '--services', '--box', 'boxa'])
        self.assertEqual(os.environ[self.m.SOURCE_STARTED], 'f' * 40)
        # The restarted run keeps the commit of its start.
        self.mock_update.reset_mock()
        code, _ = self.scheduled('--services')
        self.assertEqual(code, 0)
        self.mock_update.assert_not_called()
        self.assertNotIn(self.m.SOURCE_STARTED, os.environ)
        self.mock_record_run.assert_called_once()

    def test_a_checkout_that_cannot_fast_forward_fails_the_updates_but_not_the_checks(self):
        self.mock_update.side_effect = RuntimeError('checkout has local changes; nothing was changed')
        code, state = self.scheduled('--services')
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['state']), (1, 'failed'))
        self.assertIn('cannot fast-forward the public checkout to upstream main: checkout has local changes', saved['error'])
        self.mock_record_run.assert_not_called(); self.mock_service_runs.assert_not_called()
        for step in ('boot_check', 'relay_check', 'health_check', 'log_retention'):
            getattr(self, 'mock_' + step).assert_called_once()

    def test_the_owner_run_makes_no_change_while_its_guardian_works_on_the_box(self):
        # A guardian that replaced the ops VM holds the locks of the old ops VM only; it can still update the dom0.
        self.mock_guardian_work.return_value = 'boxb-ops runs its nightly guardian run'
        code, state = self.scheduled('--services')
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['state']), (0, 'skipped'))
        self.assertIn('boxb-ops runs its nightly guardian run on boxa, so this owner run made no change', saved['reason'])
        self.mock_guardian_work.assert_called_once_with(self.view, 'boxa')
        for step in ('service_runs', 'boot_check', 'relay_check', 'health_check', 'log_retention'):
            getattr(self, 'mock_' + step).assert_not_called()

    def test_an_unreachable_guardian_gives_a_warning_and_the_owner_run_continues(self):
        self.mock_guardian_work.side_effect = RuntimeError('boxb-ops did not report its guardian work on boxa: timeout')
        code, state = self.scheduled('--services')
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['state']), (0, 'complete'))
        self.assertIn('boxb-ops did not report its guardian work on boxa', saved['warnings'][0])
        self.mock_service_runs.assert_called_once()

    def test_the_platform_owner_guards_the_router_and_the_dom0_of_a_box_without_a_controller(self):
        import dom0_updates
        self.view = view('boxa', ('boxa',))
        with patch.object(dom0_updates, 'execute', return_value={'state': 'complete'}):
            result = self.guardian('boxb', True)
        self.assertEqual([(r['box'], r['state'], 'ops' in r) for r in result['guarded']], [('boxb', 'complete', False)])
        self.assertEqual(self.updated(), [('boxb', 'router')]); self.mock_peer_locks.assert_not_called()

    def test_the_platform_owner_also_owns_the_boxes_without_a_controller(self):
        self.view = view('boxa', ('boxa',))
        for box in ('boxa', 'boxb'):
            args = type('Args', (), {'services': False, 'service_role': None, 'box': box})
            self.assertEqual(self.m.owner_run(args, True)['boxes'], [box])

    def test_dry_run_and_busy_run_never_replace_the_scheduled_record(self):
        code, state = self.scheduled('--dry-run-plan')
        self.assertEqual((code, list(state.iterdir())), (0, []))
        self.mock_update.assert_not_called()
        with patch.object(self.m, 'run_lock', return_value=None):
            code, state = self.scheduled()
        self.assertEqual(code, 75)
        self.assertFalse((state / 'owner-boxa.json').exists())

    def test_every_stop_records_a_failed_run(self):
        import os, signal
        def die(*args): raise SystemExit(1)
        def term(*args): os.kill(os.getpid(), signal.SIGTERM)
        def bug(*args): raise TypeError('unexpected record')
        previous = signal.getsignal(signal.SIGTERM); self.addCleanup(signal.signal, signal.SIGTERM, previous)
        for action, error in ((die, 'stopped: exit status 1; inspect the run log'),
                              (term, 'stopped: terminated by signal SIGTERM; inspect the run log'),
                              (bug, 'TypeError: unexpected record')):
            with self.subTest(error=error):
                self.mock_authority.side_effect = action
                code, state = self.scheduled()
                saved = json.loads((state / 'owner-boxa.json').read_text())
                self.assertEqual((code, saved['state'], saved['error']), (1, 'failed', error))
                self.assertIn('finished', saved)
                self.assertIn('Traceback', Path(saved['log']).read_text())

    def test_status_reports_a_run_that_stopped_without_a_record_as_interrupted(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.m, 'STATE', Path(directory)):
            self.assertEqual(self.m.status('owner', 'boxa'), {'state': 'none'})
            self.m.inputs.save(Path(directory) / 'owner-boxa.json', {'state': 'running', 'pid': 2**22 + 7, 'log': 'x',
                'machines': [{'target': 'boxa-vpn-egress', 'state': 'complete'}, {'target': 'boxa-air', 'state': 'running'}]})
            value = self.m.status('owner', 'boxa')
            self.assertEqual(value['state'], 'interrupted')
            self.assertEqual([m['state'] for m in value['machines']], ['complete', 'interrupted'])
            self.assertEqual(self.m.status('owner', 'boxb'), {'state': 'none'})
            self.assertEqual(self.m.status('guardian', 'boxa'), {'state': 'none'})


PLAN = 'f' * 24


class UpdatePlanTests(NightlyFixture):
    """kk update --all: one update plan runs the owner runs at the same time and the guardian runs in a chain."""

    def owner(self, record):
        """Answer the owner record of boxb from boxb-ops; other commands return nothing."""
        def command(argv, stdin=None, timeout=180):
            if stdin == self.m.OWNER_STATUS:
                self.assertEqual(argv[:3], ['tailscale', 'ssh', 'smith@boxb-ops'])
                return json.dumps(record) + '\n'
            return ''
        self.mock_command.side_effect = command

    def test_the_guardian_waits_for_the_owner_run_of_the_plan(self):
        self.owner({'state': 'complete', 'plan': PLAN})
        result = self.guardian('boxb', False, plan=PLAN)
        self.assertEqual((result['state'], result['guarded'][0]['ops_update']), ('complete', 'replaced'))
        self.assertNotIn('window', result)
        self.assertEqual(self.updated(), router_then_ops('boxb'))

    def test_a_failed_or_absent_owner_run_leaves_the_router_the_ops_vm_and_the_dom0_unchanged(self):
        for record, cause in (({'state': 'failed', 'plan': PLAN, 'error': 'boxb-air failed'}, 'is failed (boxb-air failed)'),
                              ({'state': 'interrupted', 'plan': PLAN}, 'is interrupted'),
                              ({'state': 'skipped', 'plan': PLAN, 'reason': 'boxa-ops runs x'}, 'is skipped (boxa-ops runs x)'),
                              ({'state': 'complete', 'plan': 'e' * 24}, 'did not run in this update plan'),
                              ({'state': 'none'}, 'did not run in this update plan')):
            with self.subTest(cause=cause):
                self.owner(record); self.mock_run_job.reset_mock()
                import dom0_updates
                with contextlib.redirect_stdout(None), patch.object(dom0_updates, 'execute', return_value={}) as dom0:
                    result = self.guardian('boxb', True, plan=PLAN)
                # The dom0 status needs the build lock of the dom0; a skipped box does not read it.
                dom0.assert_not_called()
                self.assertEqual((result['state'], result['guarded'][0]['state']), ('skipped', 'skipped'))
                self.assertIn(cause, result['guarded'][0]['reason'])
                self.assertEqual(result['reason'], result['guarded'][0]['reason'])
                self.mock_run_job.assert_not_called()

    def test_a_nightly_run_does_not_read_the_owner_record(self):
        self.owner({'state': 'failed'})
        self.guardian('boxb', False)
        self.assertNotIn(self.m.OWNER_STATUS, [c.kwargs.get('stdin') for c in self.mock_command.call_args_list])

    def guardian_steps(self, box, result):
        args = self.m.argparse.Namespace(box=box, plan=PLAN, chain=True, guardian=True, dom0=True)
        with patch.object(self.m, 'execute', side_effect=lambda args, dry_run, record, updates: record.update(result)), \
                contextlib.redirect_stdout(None), contextlib.redirect_stderr(None):
            record = {}
            self.m.guardian_steps(args, record, None)
        return record['chain']

    def test_the_updated_controller_runs_the_next_guardian_run(self):
        # boxa-ops, the platform owner, updated boxb; boxb-ops now updates boxa, the box that it guards.
        chain = self.guardian_steps('boxb', {'state': 'complete'})
        self.assertEqual(chain, {'state': 'handed off', 'next': 'boxa', 'controller': 'boxb'})
        argv = self.mock_command.call_args.args[0]
        self.assertEqual(argv, ['tailscale', 'ssh', 'smith@boxb-ops', 'sh', '-s', '--', '--guardian', '--box', 'boxa',
                                '--dom0', '--plan', PLAN, '--chain'])
        self.assertEqual(self.mock_command.call_args.kwargs['stdin'], self.m.HANDOFF)

    def test_the_chain_goes_backward_around_the_ring_and_ends_at_the_platform_owner(self):
        self.view = view('boxa', ('boxa', 'boxb', 'boxc'))
        self.assertEqual(self.guardian_steps('boxc', {'state': 'complete'})['next'], 'boxb')
        self.assertEqual(self.guardian_steps('boxb', {'state': 'complete'})['next'], 'boxa')
        self.mock_command.reset_mock()
        self.assertEqual(self.guardian_steps('boxa', {'state': 'complete'}), {'state': 'complete'})
        self.mock_command.assert_not_called()

    def test_a_skipped_guardian_run_hands_off_the_chain(self):
        # The skip leaves only its own box unchanged; the next box still gets its guardian run.
        chain = self.guardian_steps('boxb', {'state': 'skipped', 'reason': 'the owner run of boxb is failed'})
        self.assertEqual(chain, {'state': 'handed off', 'next': 'boxa', 'controller': 'boxb'})

    def test_a_failed_guardian_run_stops_the_chain(self):
        chain = self.guardian_steps('boxb', {'state': 'failed', 'error': 'boxb-ops did not start'})
        self.assertEqual(chain['state'], 'stopped')
        self.assertIn('Correct the cause, then run `kk update --all` again', chain['reason'])
        self.mock_command.assert_not_called()

    def test_a_handoff_that_does_not_start_is_recorded(self):
        self.mock_command.side_effect = RuntimeError('nightly command failed: tailscale')
        chain = self.guardian_steps('boxb', {'state': 'complete'})
        self.assertEqual(chain['state'], 'failed'); self.assertIn('Run `kk update --all` again', chain['error'])

    def test_the_driver_starts_the_other_owners_then_runs_its_own_work_in_order(self):
        self.view = view('boxa', ('boxa', 'boxb'))
        self.view['instance']['boxes']['boxc'] = {}
        self.view['controllers']['owners']['boxc'] = 'boxa'; self.view['controllers']['guardians']['boxc'] = 'boxa'
        local = []
        with tempfile.TemporaryDirectory() as directory, patch.object(self.m, 'STATE', Path(directory)), \
                patch.object(self.m.platform_source, 'require_platform'), \
                patch.object(self.m.subprocess, 'run', side_effect=lambda argv, **k: local.append(argv[2:]) or
                             self.m.subprocess.CompletedProcess(argv, 0)):
            record = self.m.run_plan(PLAN)
            saved = json.loads((Path(directory) / 'plan.json').read_text())
        self.assertEqual(self.mock_command.call_args.args[0],
                         ['tailscale', 'ssh', 'smith@boxb-ops', 'sh', '-s', '--', '--box', 'boxb', '--services', '--plan', PLAN])
        self.assertEqual(local, [['--box', 'boxa', '--services', '--plan', PLAN], ['--box', 'boxc', '--services', '--plan', PLAN],
                                 ['--guardian', '--box', 'boxc', '--dom0', '--plan', PLAN],
                                 ['--guardian', '--box', 'boxb', '--dom0', '--plan', PLAN, '--chain']])
        self.assertEqual((record['state'], saved['state'], len(saved['steps'])), ('complete', 'complete', 5))

    def test_a_failed_step_fails_the_driver_but_the_next_steps_run(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.m, 'STATE', Path(directory)), \
                patch.object(self.m.platform_source, 'require_platform'), \
                patch.object(self.m.subprocess, 'run', side_effect=lambda argv, **k: self.m.subprocess.CompletedProcess(argv, 1)):
            record = self.m.run_plan(PLAN)
        self.assertEqual([e['state'] for e in record['steps']], ['complete', 'failed', 'failed'])
        self.assertEqual(record['state'], 'failed')

    def test_one_controller_has_no_chain(self):
        self.view = view('boxa', ('boxa',))
        with tempfile.TemporaryDirectory() as directory, patch.object(self.m, 'STATE', Path(directory)), \
                patch.object(self.m.platform_source, 'require_platform'), \
                patch.object(self.m.subprocess, 'run', side_effect=lambda argv, **k: self.m.subprocess.CompletedProcess(argv, 0)):
            record = self.m.run_plan(PLAN)
        self.assertEqual(record['chain']['state'], 'complete')
        self.assertIn('no guardian', record['chain']['reason'])

    def test_a_start_joins_the_running_driver_or_starts_a_new_plan(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.m, 'STATE', Path(directory)), \
                patch.object(self.m.platform_source, 'require_platform'):
            first = self.m.start_plan()
            self.assertEqual((first['request'], first['state']), ('new', 'running'))
            self.assertEqual(self.mock_command.call_args.args[0], ['sh', '-s', '--', '--run-plan', first['plan']])
            # The driver has not written its process ID yet; a second request joins the starting plan.
            self.assertEqual(self.m.start_plan()['plan'], first['plan'])
            self.m.inputs.save(Path(directory) / 'plan.json', dict(first, pid=2**22 + 7))
            self.assertEqual(self.m.plan_record()['state'], 'interrupted')
            second = self.m.start_plan()
            self.assertNotEqual(second['plan'], first['plan'])

    def test_the_status_returns_the_runs_of_the_plan_only(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.m, 'STATE', Path(directory)):
            self.m.inputs.save(Path(directory) / 'plan.json', {'plan': PLAN, 'state': 'complete'})
            self.m.inputs.save(Path(directory) / 'owner-boxa.json', {'kind': 'owner', 'box': 'boxa', 'plan': PLAN, 'state': 'complete'})
            self.m.inputs.save(Path(directory) / 'guardian-boxb.json', {'kind': 'guardian', 'box': 'boxb', 'state': 'complete'})
            value = self.m.plan_status()
            other = self.m.plan_status('e' * 24)
        self.assertEqual((value['plan'], value['driver']['state'], [r['box'] for r in value['runs']]), (PLAN, 'complete', ['boxa']))
        self.assertEqual((other['driver'], other['runs']), (None, []))

    def test_a_plan_run_records_its_plan_and_no_window(self):
        code, state = self.scheduled('--guardian', '--plan', PLAN)
        saved = json.loads((state / 'guardian-boxb.json').read_text())
        self.assertEqual((saved['plan'], 'window' in saved), (PLAN, False))

    def test_the_plan_options_are_checked(self):
        for argv in (['--box', 'boxb', '--guardian', '--chain'], ['--box', 'boxa', '--chain', '--plan', PLAN],
                     ['--start-plan', '--box', 'boxa'], ['--plan-status', 'XYZ'], ['--box', 'boxa', '--plan', 'f'],
                     ['--box', 'boxa', '--status', '--plan', PLAN], ['--run-plan', PLAN, '--plan', PLAN]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(None), self.assertRaises(SystemExit):
                self.m.main(argv)


class LocalImageTests(unittest.TestCase):
    def test_profiles_use_the_same_frozen_local_checkout(self):
        import infrastructure_images as images
        from types import SimpleNamespace
        for profile in images.PROFILES:
            with self.subTest(profile=profile), patch.object(images.subprocess, 'run',
                    return_value=SimpleNamespace(returncode=0, stdout='{"state":"candidate-reused"}', stderr='')) as run:
                harness = 'claude' if profile == 'air-alpine-v1' else None
                images.local_action('boxa', profile, 'a' * 40, 'prepare', harness=harness)
                self.assertEqual(run.call_args.args[0][2], 'smith@boxa-ops')
                self.assertEqual(run.call_args.args[0][-2:], [profile, harness or '-'])
                self.assertIn('checkout --quiet --detach "$revision"', run.call_args.kwargs['input'])
                self.assertIn('--profile "$profile"', run.call_args.kwargs['input'])

    def test_source_preflight_updates_or_stops_before_image_work(self):
        import infrastructure_images as images
        import subprocess
        from types import SimpleNamespace
        with patch.object(images.subprocess, 'run', return_value=SimpleNamespace(
                returncode=0, stdout='{}', stderr='')) as remote:
            images.local_action('boxa', 'ops-alpine-v1', 'a'*40, 'prepare')
            script=remote.call_args.kwargs['input'].split('mkdir -p -m 0700 /var/lib/klokast/updates/discovery/cache',1)[0]
        for condition in ('behind','dirty','diverged','unreachable'):
            with self.subTest(condition=condition), tempfile.TemporaryDirectory() as d:
                root=Path(d); origin=root/'origin'; source=root/'source'
                def git(*args, cwd=origin):
                    return subprocess.check_output(['git',*args],cwd=cwd,text=True,stderr=subprocess.DEVNULL).strip()
                origin.mkdir();git('init','-q','-b','main')
                git('config','user.email','test@example.invalid');git('config','user.name','Test')
                (origin/'file').write_text('base');git('add','.');git('commit','-qm','base')
                git('clone','-q',str(origin),str(source))
                (origin/'file').write_text('next');git('commit','-qam','next');revision=git('rev-parse','HEAD')
                # Upstream main is already after the frozen revision.
                (origin/'file').write_text('later');git('commit','-qam','later')
                if condition=='dirty':(source/'file').write_text('local')
                if condition=='diverged':
                    git('config','user.email','test@example.invalid',cwd=source)
                    git('config','user.name','Test',cwd=source)
                    (source/'other').write_text('local');git('add','.',cwd=source);git('commit','-qm','local',cwd=source)
                if condition=='unreachable':git('remote','set-url','origin',str(root/'absent'),cwd=source)
                prefix=script.replace('/home/smith/src/klokast/klokast-box',str(source)).replace(
                    '/usr/local/sbin/klokast-controller-guard --require-local-image-box "$box" >/dev/null','true')
                result=subprocess.run(['sh','-s','--','boxa',revision,'prepare','-','ops-alpine-v1','-'],
                                      input=prefix,capture_output=True,text=True)
                if condition=='behind':
                    self.assertEqual(result.returncode,0,result.stderr)
                    self.assertEqual(git('rev-parse','HEAD',cwd=source),revision)
                    # The tracking ref is current: no published commit shows as unpublished.
                    self.assertEqual(git('status','--short','--branch',cwd=source),'## main...origin/main [behind 1]')
                else:
                    self.assertNotEqual(result.returncode,0)
                    self.assertIn('Controller boxa-ops',result.stderr)

    def test_prepare_publishes_each_build_stage_while_it_runs(self):
        import infrastructure_images as images
        import os
        script = '''
echo 'platform-update: check local image prerequisites on boxa; operation abc' >&2
read -r line </dev/stdin || :
echo 'platform-update: build the candidate in a networkless Xen guest on boxa' >&2
echo '{"state":"candidate-built"}'
'''
        seen = []
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, KLOKAST_PROGRESS=str(Path(d)/'progress.json')), \
                patch.object(images, 'progress', side_effect=seen.append):
            result = images.streamed(['sh', '-c', script], 'input\n', 30)
        self.assertEqual((result.returncode, json.loads(result.stdout)), (0, {'state': 'candidate-built'}))
        self.assertEqual(seen, ['image build: check local image prerequisites on boxa',
                                'image build: build the candidate in a networkless Xen guest on boxa'])
        self.assertIn('networkless Xen guest', result.stderr)

    def test_progress_is_silent_without_a_job_file(self):
        import os
        import platform_maintenance
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, KLOKAST_PROGRESS=str(Path(d)/'progress.json')):
            platform_maintenance.progress('checking the image receipt and checksums')
            self.assertEqual(json.loads((Path(d)/'progress.json').read_text())['progress'], 'checking the image receipt and checksums')
        with patch.dict(os.environ), patch.object(platform_maintenance, 'write') as write:
            os.environ.pop('KLOKAST_PROGRESS', None)
            platform_maintenance.progress('unused')
        write.assert_not_called()
        with patch.dict(os.environ, KLOKAST_PROGRESS='/fixture/absent/progress.json'), \
                patch.object(platform_maintenance, 'write', side_effect=PermissionError('denied')):
            platform_maintenance.progress('a display failure does not stop the update')

    def test_invalid_selectors_stop_before_remote_execution(self):
        import infrastructure_images as images
        with patch.object(images.subprocess, 'run') as run:
            for args in (('boxa', 'unknown', 'a' * 40, 'prepare'),
                         ('boxa', 'ops-alpine-v1', 'main', 'prepare'),
                         ('boxa', 'ops-alpine-v1', 'a' * 40, 'cleanup')):
                with self.assertRaisesRegex(RuntimeError, 'invalid local image'):
                    images.local_action(*args)
            for args, harness in ((('boxa', 'air-alpine-v1', 'a' * 40, 'prepare'), None),
                                  (('boxa', 'ops-alpine-v1', 'a' * 40, 'prepare'), 'claude'),
                                  (('boxa', 'air-alpine-v1', 'a' * 40, 'cleanup', 'b' * 24), 'claude')):
                with self.assertRaisesRegex(RuntimeError, 'requires its harness'):
                    images.local_action(*args, harness=harness)
            with self.assertRaisesRegex(ValueError, 'unknown harness'):
                images.local_action('boxa', 'air-alpine-v1', 'a' * 40, 'prepare', harness='x; reboot')
            run.assert_not_called()


class NightlyBootCheckTests(NightlyFixture):
    def test_the_check_runs_before_the_updates(self):
        order = []
        self.mock_boot_check.side_effect = lambda: order.append('boots') or {'state': 'complete'}
        self.mock_authority.side_effect = lambda: order.append('update') or self.view
        code, state = self.scheduled()
        self.assertEqual((code, order[:2]), (0, ['boots', 'update']))

    def test_a_failed_check_keeps_the_update_result(self):
        self.mock_boot_check.side_effect = RuntimeError('no answer')
        code, state = self.scheduled()
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['boots']), (0, {'state': 'failed', 'error': 'RuntimeError: no answer'}))
        self.assertNotIn('error', saved)

    def test_a_plan_records_no_boot(self):
        with contextlib.redirect_stdout(None): self.m.main(['--dry-run-plan', '--box', 'boxa'])
        self.mock_boot_check.assert_not_called()


class NightlyHealthTests(NightlyFixture):
    def test_the_checks_run_after_the_updates_and_before_retention(self):
        order = []
        self.mock_authority.side_effect = lambda: order.append('update') or self.view
        self.mock_relay_check.side_effect = lambda box: order.append('relays ' + box) or {'state': 'complete', 'gateways': []}
        self.mock_health_check.side_effect = lambda box: order.append('health ' + box) or {'state': 'complete', 'machines': []}
        self.mock_path_check.side_effect = lambda box: order.append('paths ' + box) or {'state': 'complete', 'box': box}
        self.mock_log_retention.side_effect = lambda: order.append('logs') or {}
        code, state = self.scheduled()
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, order, saved['health']),
                         (0, ['update', 'relays boxa', 'health boxa', 'paths boxa', 'logs'], {'state': 'complete', 'machines': []}))
        self.assertEqual(saved['paths'], {'state': 'complete', 'box': 'boxa'})

    def test_a_failed_check_keeps_the_update_result_and_also_runs_after_a_failed_update(self):
        self.mock_health_check.side_effect = RuntimeError('no answer')
        code, state = self.scheduled()
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['health']), (0, {'state': 'failed', 'error': 'RuntimeError: no answer'}))
        self.mock_health_check.side_effect = None
        self.mock_authority.side_effect = RuntimeError('update failed')
        code, state = self.scheduled()
        self.assertEqual((code, json.loads((state / 'owner-boxa.json').read_text())['health']['state']), (1, 'complete'))

    def test_a_plan_runs_no_check(self):
        with contextlib.redirect_stdout(None): self.m.main(['--dry-run-plan', '--box', 'boxa'])
        self.mock_health_check.assert_not_called(); self.mock_relay_check.assert_not_called()


class NightlyPathCheckTests(unittest.TestCase):
    def setUp(self):
        self.m = load('ops_nightly_path_test', ROOT / 'ansible/bin/ops-controller-nightly')

    def run_check(self, returncode, stdout='', stderr=''):
        done = self.m.subprocess.CompletedProcess([], returncode, stdout, stderr)
        with patch.object(self.m.subprocess, 'run', return_value=done) as run:
            return self.m.path_check('boxb'), run.call_args.args[0]

    def test_via_derp_and_failed_paths_are_kept_apart(self):
        paths = [{'host': 'boxb-dom0', 'from': 'boxa-ops', 'path': 'not-via-DERP', 'detail': '[2001:db8::1]:41641 250ms'},
                 {'host': 'boxb-router', 'from': 'boxa-ops', 'path': 'via-DERP', 'detail': 'DERP(fra) 300ms'},
                 {'host': 'boxb-ops', 'from': 'boxa-ops', 'path': 'failed', 'detail': 'timed out'},
                 {'host': 'boxb-air', 'from': 'boxb-ops', 'path': 'offline', 'detail': 'skipped'}]
        result, argv = self.run_check(1, json.dumps({'box': 'boxb', 'paths': paths, 'problems': 2}))
        self.assertEqual(argv[1:], ['--box', 'boxb', '--json'])
        self.assertEqual(result, {'state': 'complete', 'box': 'boxb', 'via_derp': ['boxa-ops -> boxb-router: DERP(fra) 300ms'],
                                  'failed': ['boxa-ops -> boxb-ops: timed out']})

    def test_a_check_that_cannot_run_keeps_its_native_error(self):
        with self.assertRaisesRegex(RuntimeError, 'exit status 2: platform-tailnet-paths: no Tailnet machine of box boxb'):
            self.run_check(2, stderr='platform-tailnet-paths: no Tailnet machine of box boxb is in the network map\n')


class NightlyRelayCheckTests(unittest.TestCase):
    def setUp(self):
        self.m = load('ops_nightly_relay_test', ROOT / 'ansible/bin/ops-controller-nightly')

    def test_the_gateway_of_the_owned_box_of_the_run_is_checked_and_a_failure_is_recorded(self):
        boxes = {'boxa': {'vpn-egress': {'clients': ['boxa-ops']}}, 'boxb': {'vpn-egress': {'clients': []}},
                 'boxc': {'vpn-egress': {'clients': []}}}
        snapshot = {'instance': {'boxes': boxes},
                    'controllers': {'local': 'boxa', 'owners': {'boxa': 'boxa', 'boxb': 'boxb', 'boxc': 'boxa'}}}
        calls = []
        def command(argv, **kwargs):
            calls.append([str(v) for v in argv])
            if argv[-1] == 'boxc': raise RuntimeError('nightly command failed')
            return ''
        with tempfile.TemporaryDirectory() as directory, patch.object(self.m.events, 'PATH', Path(directory) / 'events.log'), \
                patch.object(self.m.platform_source, 'snapshot', return_value=snapshot), \
                patch.object(self.m, 'command', side_effect=command):
            results = {box: self.m.relay_check(box)['gateways'] for box in ('boxa', 'boxb', 'boxc')}
            events = [line.split(' ', 2)[2] for line in (Path(directory) / 'events.log').read_text().splitlines()]
        self.assertEqual(events, ['boxa-vpn-egress: relay check started', 'boxc-vpn-egress: relay check started'])
        # boxb belongs to boxb-ops, which checks its own gateway.
        self.assertEqual([c[1:] for c in calls], [['check', '--box', 'boxa'], ['check', '--box', 'boxc']])
        self.assertTrue(all(c[0].endswith('ansible/bin/platform-vpn-egress') for c in calls))
        self.assertEqual({box: [(r['box'], r['state']) for r in value] for box, value in results.items()},
                         {'boxa': [('boxa', 'complete')], 'boxb': [], 'boxc': [('boxc', 'failed')]})


class NightlyLogRetentionTests(NightlyFixture):
    def test_retention_runs_also_after_a_failed_update(self):
        self.mock_authority.side_effect = RuntimeError('update failed')
        code, state = self.scheduled()
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['state'], saved['logs']), (1, 'failed', {'local': {'state': 'reachable'}}))

    def test_retention_failure_keeps_the_update_result(self):
        self.mock_log_retention.side_effect = RuntimeError('playbook failed')
        code, state = self.scheduled()
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual(saved['logs'], {'state': 'failed', 'error': 'RuntimeError: playbook failed'})
        self.assertNotIn('error', saved)

    def test_an_exit_skips_retention(self):
        def die(*args): raise SystemExit(1)
        self.mock_authority.side_effect = die
        code, state = self.scheduled()
        self.assertEqual(code, 1)
        self.mock_log_retention.assert_not_called()

    def test_only_the_last_runs_of_each_kind_stay(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        state = Path(directory.name)
        for day in range(1, 13):
            for suffix in ('Z-owner-boxa', 'Z-owner-boxc', 'Z-guardian-boxb'):
                (state / ('202611%02dT000000.000000%s.log' % (day, suffix))).write_text('old')
                (state / ('202611%02dT000000.000000%s.json' % (day, suffix))).write_text('{}')
        with patch.object(self.m, 'STATE', state), contextlib.redirect_stdout(None), contextlib.redirect_stderr(None):
            self.m.main(['--box', 'boxa'])
        self.assertEqual(len(list(state.glob('20*Z-owner-boxa.log'))), self.m.log_retention_policy.RUNS)
        # Each run kind and box keeps its own records; the next run of that kind and box trims them.
        self.assertEqual(len(list(state.glob('20*Z-owner-boxc.log'))), 12)
        self.assertEqual(len(list(state.glob('20*Z-guardian-boxb.log'))), 12)


class MaintenanceWindowTests(NightlyFixture):
    def at(self, value):
        import datetime
        return datetime.datetime.strptime(value, '%Y-%m-%dT%H:%MZ').replace(tzinfo=datetime.timezone.utc)

    def test_each_box_has_its_own_window_and_the_guardian_starts_at_its_middle(self):
        # Two boxes and 19:00: boxa 19:00 to 01:00, boxb 01:00 to 07:00.
        self.view['instance']['nightly-update-time'] = '19:00'
        for box, kind, started, scheduled, start, end in (
                ('boxa', 'owner', '2026-11-29T19:00Z', '2026-11-29T19:00:00Z', '2026-11-29T19:00:00Z', '2026-11-30T01:00:00Z'),
                ('boxa', 'guardian', '2026-11-29T22:02Z', '2026-11-29T22:00:00Z', '2026-11-29T19:00:00Z', '2026-11-30T01:00:00Z'),
                ('boxb', 'owner', '2026-11-30T01:00Z', '2026-11-30T01:00:00Z', '2026-11-30T01:00:00Z', '2026-11-30T07:00:00Z'),
                ('boxb', 'guardian', '2026-11-30T04:00Z', '2026-11-30T04:00:00Z', '2026-11-30T01:00:00Z', '2026-11-30T07:00:00Z')):
            with self.subTest(box=box, kind=kind):
                self.assertEqual(self.m.window(self.view, box, kind, self.at(started)),
                                 {'scheduled': scheduled, 'start': start, 'end': end, 'on_schedule': True})

    def test_a_late_start_is_off_schedule_and_the_window_scales_with_more_boxes(self):
        value = self.m.window(self.view, 'boxa', 'owner', self.at('2026-11-29T12:00Z'))
        self.assertEqual((value['scheduled'], value['on_schedule']), ('2026-11-29T03:00:00Z', False))
        boxes = ['box' + chr(97 + i) for i in range(8)]
        self.view = view('boxa', boxes)
        self.assertEqual(self.view['controllers']['maintenance_window_hours'], 3)
        value = self.m.window(self.view, 'boxh', 'guardian', self.at('2026-11-30T01:05Z'))
        self.assertEqual((value['start'], value['end'], value['on_schedule']),
                         ('2026-11-30T00:00:00Z', '2026-11-30T03:00:00Z', True))
        # Above 12 boxes, an offset of 24 hours or more starts at the same time of day as an earlier box.
        self.view['controllers']['maintenance_hours']['boxh'] = {'owner': 24, 'guardian': 25}
        value = self.m.window(self.view, 'boxh', 'guardian', self.at('2026-11-30T04:02Z'))
        self.assertEqual((value['scheduled'], value['start'], value['end'], value['on_schedule']),
                         ('2026-11-30T04:00:00Z', '2026-11-30T03:00:00Z', '2026-11-30T06:00:00Z', True))

    def test_the_record_shows_a_run_that_ends_after_its_window(self):
        for end, overran in (('2000-01-01T00:00:00Z', True), ('2999-01-01T00:00:00Z', False)):
            with self.subTest(overran=overran), patch.object(self.m, 'window', return_value={'end': end, 'on_schedule': True}):
                code, state = self.scheduled()
                saved = json.loads((state / 'owner-boxa.json').read_text())
                self.assertEqual((code, saved['window']['overran']), (0, overran))



class NightlyEventTests(NightlyFixture):
    """Each run records its start, its end and each machine update in the event log of this controller (kk log)."""
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.events = Path(directory.name) / 'events.log'
        mock = patch.object(self.m.events, 'PATH', self.events); mock.start(); self.addCleanup(mock.stop)

    def messages(self):
        return [line.split(' ', 2)[2] for line in self.events.read_text().splitlines()]

    def test_each_machine_update_records_its_start_and_its_result(self):
        import dom0_updates
        import os
        result = {}
        updates = self.m.MachineUpdates(result, lambda: None)
        subjects = []
        def execute(box, **kw):
            if kw.get('status'): return {}
            subjects.append(os.environ.get('KLOKAST_EVENT_SUBJECT'))
            return {'state': 'skipped', 'reason': 'not qualified'}
        with patch.dict(os.environ, {}), patch.object(dom0_updates, 'execute', side_effect=execute):
            os.environ.pop('KLOKAST_EVENT_SUBJECT', None)
            self.guardian('boxb', True, updates)
            self.assertNotIn('KLOKAST_EVENT_SUBJECT', os.environ)
        # The stages that the update publishes are events of the machine that it updates.
        self.assertEqual(subjects, ['boxb-dom0'])
        # Each start names the job ID of the update and the ID of its run.
        jobs = {m['target']: m['job'] for m in result['machines']}
        started = lambda target: target + ': update started: job ' + jobs[target] + ' of the nightly run None'
        self.assertEqual(self.messages(), [started('boxb-router'), 'boxb-router: update complete',
                                           started('boxb-ops'), 'boxb-ops: update complete',
                                           started('boxb-dom0'), 'boxb-dom0: update skipped: not qualified'])

    def test_a_run_records_its_start_with_its_log_and_its_end(self):
        code, state = self.scheduled('--guardian')
        messages = self.messages()
        self.assertEqual(code, 0, messages)
        self.assertRegex(messages[0], r'^boxb: started the guardian run, which updates the ops VM; run log ' +
                         str(state) + r'/[0-9T.]+Z-guardian-boxb\.log\. Cancel it with `kk update --cancel [0-9a-f]{24}`$')
        self.assertEqual(messages[-1], 'boxb: the guardian run ended: complete')

    def test_the_owner_run_records_the_steps_after_the_updates(self):
        # The relay and health checks record the start of each machine check; see their own tests.
        code, state = self.scheduled()
        messages = self.messages()
        self.assertEqual(code, 0, messages)
        self.assertEqual(messages[-2:], ['boxa: log retention started', 'boxa: the owner run ended: complete'])

    def test_a_new_plan_returns_the_line_that_it_recorded(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.m, 'STATE', Path(directory)), \
                patch.object(self.m.platform_source, 'require_platform'):
            first = self.m.start_plan()
            joined = self.m.start_plan()
        self.assertEqual(self.events.read_text(), first['event'] + '\n')
        self.assertTrue(first['event'].endswith(' platform: started update plan ' + first['plan']))
        self.assertNotIn('event', joined)


@contextlib.contextmanager
def nightly_process():
    """Run a process whose arguments name ops-controller-nightly, as a live run record needs."""
    import subprocess, sys, time
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', 'ops-controller-nightly'])
    try:
        # Popen can return before the kernel shows the arguments of the new program.
        arguments, deadline = Path('/proc/' + str(process.pid) + '/cmdline'), time.monotonic() + 10
        while b'ops-controller-nightly' not in arguments.read_bytes():
            if time.monotonic() > deadline: raise RuntimeError(str(arguments) + ' does not name ops-controller-nightly after 10 seconds')
            time.sleep(0.001)
        yield process.pid
    finally:
        process.kill(); process.wait()


class NightlyCancelTests(NightlyFixture):
    """kk update --cancel ID stops a nightly run or one of its machine updates before it changes a machine."""
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        mock = patch.object(self.m, 'STATE', self.state); mock.start(); self.addCleanup(mock.stop)

    def jobs(self, run, selected=lambda box, role: ('e' * 24 if role == 'air' else 'd' * 24, None)):
        """Use the real loop of the service jobs with the job RUN. Return its mock."""
        import vm_image_update
        self.mock_service_runs.side_effect = self.service_runs
        for name, kwargs in (('launching', {'side_effect': contextlib.nullcontext}), ('nightly_job', {'side_effect': selected}),
                             ('run_job', {'side_effect': run})):
            mock = patch.object(vm_image_update, name, **kwargs); value = mock.start(); self.addCleanup(mock.stop)
        return value

    def record(self, pid, machines, run='c' * 24):
        value = {'state': 'running', 'kind': 'owner', 'box': 'boxa', 'id': run, 'pid': pid,
                 'started': '2026-12-06T01:00:00Z', 'machines': machines}
        (self.state / 'owner-boxa.json').write_text(json.dumps(value))
        return value

    def test_a_running_run_names_its_pending_updates_and_accepts_a_cancel_by_id(self):
        import nightly_runs
        machines = [{'target': 'boxa-router', 'job': 'd' * 24, 'state': 'complete'},
                    {'target': 'boxa-vpn-egress', 'job': 'e' * 24, 'state': 'running', 'changing': '2026-12-06T01:20:00Z'},
                    {'target': 'boxa-air', 'job': 'f' * 24, 'state': 'queued'}]
        with nightly_process() as pid:
            self.record(pid, machines)
            self.assertEqual([r['id'] for r in nightly_runs.running(self.state)], ['c' * 24])
            self.assertIsNone(nightly_runs.pending('boxa-router', self.state))
            run, entry = nightly_runs.pending('boxa-air', self.state)
            self.assertEqual(nightly_runs.describe(run, entry),
                             'the nightly owner run of boxa, which started at 2026-12-06T01:00:00Z, will update '
                             'boxa-air. Cancel this update with `kk update --cancel ' + 'f' * 24 +
                             '`. Cancel the whole nightly run with `kk update --cancel ' + 'c' * 24 + '`')
            # An update that changes its machine runs to its end; an ended one has nothing to stop.
            with self.assertRaisesRegex(RuntimeError, 'job ' + 'e' * 24 + ' already changes boxa-vpn-egress and cannot stop safely'):
                nightly_runs.cancel('e' * 24, self.state)
            with self.assertRaisesRegex(RuntimeError, 'is complete; nothing to cancel'):
                nightly_runs.cancel('d' * 24, self.state)
            self.assertIsNone(nightly_runs.cancel('a' * 24, self.state))
            self.assertEqual(sorted(p.name for p in self.state.glob('cancel-*')), [])
            self.assertEqual(nightly_runs.cancel('f' * 24, self.state)[1]['target'], 'boxa-air')
            self.assertIsNone(nightly_runs.cancel('c' * 24, self.state)[1])
            self.assertEqual(nightly_runs.cancelled('c' * 24, 'f' * 24, self.state), 'job ' + 'f' * 24 + ' was cancelled on request')
            self.assertEqual(nightly_runs.cancelled('c' * 24, 'd' * 24, self.state), 'the nightly run ' + 'c' * 24 + ' was cancelled on request')
        # A run without its process is interrupted: it has no pending update and no cancel.
        self.assertEqual([m['state'] for m in nightly_runs.status('owner', 'boxa', self.state)['machines']],
                         ['complete', 'interrupted', 'interrupted'])
        self.assertIsNone(nightly_runs.pending('boxa-air', self.state))
        self.assertIsNone(nightly_runs.cancel('f' * 24, self.state))

    def test_a_cancelled_update_stops_before_its_change_and_the_run_continues(self):
        import dom0_updates
        result = {'id': 'c' * 24}
        updates = self.m.MachineUpdates(result, lambda: None)
        changes = []
        def execute(box, **kw):
            if kw.get('status'): return {}
            kw['before_change'](); changes.append(box)
            return {'state': 'complete'}
        # The router job is cancelled while it is queued; the dom0 update follows and changes its host.
        def run(box, role, operation, cancel):
            if role == 'router':
                (self.state / ('cancel-' + result['machines'][0]['job'])).touch()
                try: cancel.check()
                except self.m.Cancelled as error: return {'state': 'cancelled', 'reason': str(error)}
            return {'state': 'complete', 'replaced': False}
        self.mock_run_job.side_effect = run
        with patch.object(dom0_updates, 'execute', side_effect=execute):
            self.guardian('boxb', True, updates)
        self.assertEqual([(m['target'], m['state']) for m in result['machines']],
                         [('boxb-router', 'cancelled'), ('boxb-ops', 'complete'), ('boxb-dom0', 'complete')])
        self.assertEqual(result['machines'][0]['reason'], 'job ' + result['machines'][0]['job'] + ' was cancelled on request')
        # The last check before the dom0 change records it; then a cancel of that update refuses.
        self.assertEqual(changes, ['boxb']); self.assertIn('changing', result['machines'][2])
        # A cancel of the run that arrives during the dom0 update stops it before its change.
        result = {'id': 'c' * 24}; updates = self.m.MachineUpdates(result, lambda: None); changes.clear()
        def late(box, **kw):
            if not kw.get('status'): (self.state / ('cancel-' + 'c' * 24)).touch()
            return execute(box, **kw)
        with patch.object(dom0_updates, 'execute', side_effect=late):
            self.guardian('boxb', True, updates)
        self.assertEqual((result['machines'][2]['state'], changes), ('cancelled', []))
        self.assertEqual(result['machines'][2]['reason'], 'the nightly run ' + 'c' * 24 + ' was cancelled on request before boxb-dom0 changed')
        # After a cancel of the run, the run starts no machine update.
        result = {'id': 'c' * 24}; updates = self.m.MachineUpdates(result, lambda: None)
        self.mock_run_job.reset_mock()
        with patch.object(dom0_updates, 'execute', return_value={}):
            value = self.guardian('boxb', True, updates)
        self.mock_run_job.assert_not_called()
        self.assertEqual((value['guarded'][0]['state'], [m['state'] for m in result['machines']]), ('cancelled', ['queued'] * 3))
        self.assertNotIn('started', result['machines'][0])

    def test_a_cancel_of_the_run_stops_its_wait_for_the_locks_of_the_guarded_controller(self):
        result = {'id': 'c' * 24}
        updates = self.m.MachineUpdates(result, lambda: None)
        (self.state / ('cancel-' + 'c' * 24)).touch()
        @contextlib.contextmanager
        def locks(box, caller, check=None):
            check(); yield
        self.mock_peer_locks.side_effect = locks
        value = self.guardian('boxb', False, updates)
        self.assertEqual((value['guarded'][0]['state'], value['guarded'][0]['reason']),
                         ('cancelled', 'the nightly run ' + 'c' * 24 + ' was cancelled on request'))
        self.mock_run_job.assert_not_called()
        updates.close('the nightly run ' + 'c' * 24 + ' was cancelled on request')
        self.assertEqual([m['state'] for m in result['machines']], ['cancelled', 'cancelled'])

    def test_a_cancelled_run_ends_cancelled_and_deletes_its_requests(self):
        import dom0_updates
        def run(box, role, operation, cancel):
            # The request arrives during the router update; the run starts no other update.
            if role == 'router':
                (self.m.STATE / ('cancel-' + json.loads((self.m.STATE / 'guardian-boxb.json').read_text())['id'])).touch()
            return {'state': 'complete', 'replaced': False}
        self.mock_run_job.side_effect = run
        with patch.object(dom0_updates, 'execute', side_effect=lambda box, **kw: {}):
            code, state = self.scheduled('--guardian', '--dom0')
        saved = json.loads((state / 'guardian-boxb.json').read_text())
        self.assertEqual((code, saved['state'], saved['reason']), (0, 'cancelled', 'the nightly run ' + saved['id'] + ' was cancelled on request'))
        self.assertEqual([(m['target'], m['state']) for m in saved['machines']],
                         [('boxb-router', 'complete'), ('boxb-ops', 'cancelled'), ('boxb-dom0', 'cancelled')])
        self.assertNotIn('started', saved['machines'][1])
        self.assertEqual(list(state.glob('cancel-*')), [])

    def test_a_cancelled_owner_run_starts_no_further_update_and_still_checks_the_box(self):
        # boxa declares a VPN gateway and a runner; the owner run updates the gateway first.
        self.view['instance']['boxes']['boxa'] = {'vpn-egress': {'clients': []}}
        self.view['instance']['airunners'] = ['boxa-air']
        def run(box, role, operation, updates):
            if role == 'vpn-egress':
                (self.m.STATE / ('cancel-' + updates.run)).touch()
            return {'state': 'complete', 'replaced': False}
        run_job = self.jobs(run)
        code, state = self.scheduled('--services')
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['state']), (0, 'cancelled'))
        self.assertEqual([c.args[1] for c in run_job.call_args_list], ['vpn-egress'])
        self.mock_run_job.assert_not_called()
        self.assertEqual(saved['machines'][0]['state'], 'complete')
        self.assertEqual({m['state'] for m in saved['machines'][1:]}, {'cancelled'})
        self.assertIn('logs', saved)

    def test_the_run_leaves_a_machine_to_its_job_that_runs_now(self):
        self.view['instance']['boxes']['boxa'] = {'vpn-egress': {'clients': []}}
        self.view['instance']['airunners'] = ['boxa-air']
        busy = 'the update job ' + 'a' * 24 + ' of boxa-air runs now'
        run_job = self.jobs(lambda *args: {'state': 'complete'},
                            lambda box, role: (None, busy) if role == 'air' else ('d' * 24, None))
        code, state = self.scheduled('--services')
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['state']), (0, 'complete'))
        self.assertEqual([(m['target'], m.get('job'), m['state'], m.get('reason')) for m in saved['machines']],
                         [('boxa-vpn-egress', 'd' * 24, 'complete', None), ('boxa-air', None, 'skipped', busy)])
        run_job.assert_called_once_with('boxa', 'vpn-egress', 'd' * 24, ANY)
        self.assertEqual([s['state'] for s in saved['services']], ['complete', 'skipped'])

    def test_a_failed_service_job_stops_the_later_jobs_but_not_the_checks(self):
        self.view['instance']['boxes']['boxa'] = {'vpn-egress': {'clients': []}}
        self.view['instance']['airunners'] = ['boxa-air']
        def run(box, role, operation, updates): raise RuntimeError('router unreachable')
        run_job = self.jobs(run)
        code, state = self.scheduled('--services')
        saved = json.loads((state / 'owner-boxa.json').read_text())
        self.assertEqual((code, saved['state'], saved['error']), (1, 'failed', 'RuntimeError: router unreachable'))
        run_job.assert_called_once()
        self.assertEqual([m['state'] for m in saved['machines']], ['failed', 'skipped'])
        self.assertEqual(saved['machines'][1]['reason'], 'the run ended before this update started')
        self.mock_health_check.assert_called_once()

    def test_a_job_waits_for_a_busy_runner_until_the_guardian_run_starts(self):
        # The guardian run needs the run lock of this controller, so the wait ends at the middle of the window.
        import time
        import vm_image_update
        self.view['instance']['airunners'] = ['boxa-air']
        waits = []
        self.jobs(lambda box, role, operation, updates: waits.append(updates.idle_wait) or {'state': 'complete'})
        updates = self.m.MachineUpdates({'id': 'c' * 24}, lambda: None)
        for until in (time.time() + 7200, time.time() - 60, None):
            updates.queue_jobs('boxa', ['air'])
            self.service_runs(self.view, ['boxa'], roles=['air'], updates=updates, until=until)
        self.assertAlmostEqual(waits[0], 7200, delta=5)
        # A manual run after the start of the guardian run, and a plan run, wait as long as a requested job.
        self.assertEqual(waits[1:], [vm_image_update.IDLE_WAIT] * 2)
        start = {'start': '2026-11-30T01:00:00Z'}
        self.assertEqual(self.m.guardian_start(self.view, 'boxb', start), self.m.nightly_runs.seconds('2026-11-30T04:00:00Z'))
        # A box without a guardian has no guardian run: the wait ends with the window.
        self.assertEqual(self.m.guardian_start(view('boxa', ('boxa',)), 'boxa', start), self.m.nightly_runs.seconds('2026-11-30T07:00:00Z'))

    def test_a_change_of_the_machine_ends_the_cancel_checks_until_a_new_attempt(self):
        updates = self.m.MachineUpdates({'id': 'c' * 24}, lambda: None)
        with self.assertRaisesRegex(self.m.Cancelled, 'was cancelled on request'), updates.machine('boxa-air') as entry:
            updates.check(); updates.before_change()
            (self.state / ('cancel-' + 'c' * 24)).touch()
            updates.check()
            updates.unchanged()
            self.assertNotIn('changing', entry)
            updates.check()

    def test_the_running_runs_are_printed_for_kk_update(self):
        import io
        with nightly_process() as pid:
            self.record(pid, [{'target': 'boxa-air', 'job': 'e' * 24, 'state': 'queued'}])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(self.m.main(['--running']), 0)
        self.assertEqual([(r['id'], r['machines'][0]['job']) for r in json.loads(output.getvalue())], [('c' * 24, 'e' * 24)])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.m.main(['--running', '--box', 'boxa'])


if __name__ == '__main__': unittest.main()
