#!/usr/bin/env python3
"""Execute the recovery state machine against a strict simulated Xen backend."""
import copy
from contextlib import nullcontext
import hashlib
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import signal
import tempfile
import time
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/roles/vm-update-recovery/files'))
from vm_update_native import SERVICE_KIND
loader = SourceFileLoader('vm_update_transaction', str(REPO / 'ansible/roles/vm-update-recovery/files/vm_update_engine.py'))
spec = importlib.util.spec_from_loader(loader.name, loader)
t = importlib.util.module_from_spec(spec)
loader.exec_module(t)
cli_loader = SourceFileLoader('transaction_cli_test', str(REPO / 'ansible/roles/vm-update-recovery/files/vm-update-transaction'))
cli_spec = importlib.util.spec_from_loader(cli_loader.name, cli_loader)
cli = importlib.util.module_from_spec(cli_spec); cli_loader.exec_module(cli); cli.engine = t


class Xen:
    def __init__(self, request):
        self.request = request
        self.running = 'old'
        self.calls = []
        self.crash = None
        self.bad_uuid = False
        self.alive = True
        self.overlay = self.snapshot()

    @staticmethod
    def snapshot():
        """Return the Xen files as an lbu commit saves them."""
        return {path: os.readlink(path) if path.is_symlink() else path.read_bytes()
                for path in t.XEN.rglob('*') if path.is_symlink() or path.is_file()}

    def inventory(self):
        records = [{'domid': 0, 'config': {'c_info': {'name': 'Domain-0'}}}]
        if self.running:
            records.append({'domid': 7, 'config': {'c_info': {'name': self.request['role'],
                'uuid': 'unexpected' if self.bad_uuid else self.request[self.running + '_uuid']},
                'disks': [{'pdev_path': p, 'vdev': 'xvd' + letter, 'readwrite': 1}
                          for p, letter in zip(self.request[self.running + '_disks'], 'ab')]}})
        return records

    def device(self, path):
        return {'/dev/vg0/old-os': 1, '/dev/vg0/old-data': 2,
                '/dev/vg0/new-os': 3, '/dev/vg0/new-data': 4,
                '/dev/vg0/next-os': 5, '/dev/vg0/next-data': 6}[path]

    def lv(self, path):
        side = 'old' if path in self.request['old_disks'] else 'new'
        return {**self.request[side + '_disks'][path], 'device': self.device(path)}

    def check_unmounted(self, disks):
        pass

    def artifact(self, path):
        return {'sha512': 'd' * 128, 'bytes': 4096}

    def stop(self, record, graceful):
        self.calls.append(('stop', self.running, graceful))
        self.running = None
        if self.crash == 'stop':
            raise InterruptedError('crash after Xen shutdown')

    def start(self, path):
        new_uuid = self.request.get('new_uuid')
        self.running = 'new' if new_uuid and new_uuid in path.read_text() else 'old'
        self.calls.append(('start', self.running))
        if self.crash == 'start':
            raise InterruptedError('crash after Xen create')

    def committed(self, entries):
        return all(self.overlay.get(path) == value for path, value in entries.items())

    def persist(self):
        self.calls.append(('persist',))
        if self.crash == 'persist':
            raise InterruptedError('crash before lbu completion')
        self.overlay = self.snapshot()

    def watch(self, operation, work):
        self.calls.append(('watch', operation))
        return {'pid': 1234, 'start_ticks': '9', 'boot_id': 'test-boot'}

    def watcher_alive(self, identity, operation):
        return identity['pid'] == 1234 and operation == self.request['operation_id'] and self.alive


class Transactions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.base, self.xen = root / 'state', root / 'xen'
        self.work = self.base / 'operations' / ('a' * 24)
        self.work.mkdir(parents=True)
        (self.base / 'active').mkdir()
        (self.xen / 'auto').mkdir(parents=True)
        for name, value in [('BASE', self.base), ('XEN', self.xen)]:
            p = patch.object(t, name, value); p.start(); self.addCleanup(p.stop)
        # Tests run as the developer account. Production still requires root
        # ownership through secure() and require_dom0().
        p = patch.object(t, 'secure', side_effect=lambda path, directory=False: path)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(__import__('vm_update_native'), 'secure', side_effect=lambda path, directory=False, **kw: path)
        p.start(); self.addCleanup(p.stop)
        self.request = {'kind': SERVICE_KIND, 'operation_id': self.work.name,
            'box': 'boxa', 'role': 'vpn-egress', 'engine_commit': 'a' * 40,
            'image': 'c' * 24, 'autostart': True, 'image_profile': 'vpn-egress-alpine-v1',
            'replacement_seconds': 1800, 'recovery_seconds': 1800,
            'old_uuid': '11111111-1111-4111-8111-111111111111',
            'new_uuid': '22222222-2222-4222-8222-222222222222'}
        for side in ('old', 'new'):
            paths = ['/dev/vg0/' + side + '-os', '/dev/vg0/' + side + '-data']
            self.request[side + '_disks'] = {p: {'uuid': side + '-' + str(i) + '-identity', 'bytes': 4096} for i, p in enumerate(paths)}
            self.request[side + '_artifacts'] = {'/mnt/dom0_data/' + side + '-' + name:
                {'sha512': 'd' * 128, 'bytes': 4096} for name in ('kernel', 'initramfs')}
            config = ('name = "vpn-egress"\ntype = "pvh"\nuuid = ' + repr(self.request[side + '_uuid']) +
                      '\nkernel = "/mnt/dom0_data/' + side + '-kernel"\nramdisk = "/mnt/dom0_data/' + side + '-initramfs"\n' +
                      'disk = ' + repr(['phy:' + paths[0] + ',xvda,w', 'phy:' + paths[1] + ',xvdb,w']) + '\n')
            (self.work / (side + '.cfg')).write_text(config)
        (self.xen / 'vpn-egress.cfg').write_bytes((self.work / 'old.cfg').read_bytes())
        (self.work / 'request.json').write_text(json.dumps(self.request))
        self.backend = Xen(self.request)
        self.now = 10000

    def test_assignment_read_under_retirement_lock_does_not_reacquire_the_same_file_lock(self):
        from types import SimpleNamespace
        actual=t.os.fstat
        def root_owned(fd):
            info=actual(fd)
            return SimpleNamespace(st_mode=info.st_mode,st_uid=0)
        with patch.object(t.os,'fstat',side_effect=root_owned), t.budget(1):
            with t.operation_lock(self.base):
                with t.current_assignment('vpn-egress',self.backend,lock_held=True) as selected:
                    self.assertIsNone(selected)

    def tx(self):
        return t.Transaction(self.work, self.backend, lambda: self.now)

    def checks(self):
        t.store(self.work / 'checks.json', {
            'checks': dict.fromkeys(t.required_checks(self.request), True)})

    def boot(self):
        tx = self.tx(); tx.arm(); tx.step('stop'); tx.step('start'); return tx

    def service_request(self):
        self.request.update(replacement_seconds=3600, recovery_seconds=300)
        t.store(self.work / 'request.json', self.request)

    def test_acceptance_checks_the_evidence_content_again(self):
        tx = self.boot(); self.checks(); tx.step('tested')
        evidence = t.read(self.work / 'checks.json')
        t.store(self.work / 'checks.json', {'checks': dict(evidence['checks'], quarantine=False)})
        with self.assertRaisesRegex(t.Refused, 'evidence is incomplete'): self.tx().step('accept')
        t.store(self.work / 'checks.json', {'checks': evidence['checks']})
        self.tx().step('accept')
        self.assertEqual(self.tx().journal['stage'], 'accepted')

    def test_service_profile_cannot_select_another_role(self):
        self.service_request(); self.request['image_profile'] = 'ops-alpine-v1'
        t.store(self.work / 'request.json', self.request)
        with self.assertRaisesRegex(t.Refused, 'profile differs'): self.tx()

    def test_recorded_budgets_bound_recovery(self):
        self.request.update(replacement_seconds=600, recovery_seconds=120)
        t.store(self.work / 'request.json', self.request)
        tx = self.tx(); tx.arm()
        self.assertEqual(tx.journal['deadline'], self.now + 600)
        self.assertEqual(self.tx().journal['recovery_seconds'], 120)
        tx = self.tx()
        tx.record('recovering', recovery_started_at=self.now - 120)
        with self.assertRaisesRegex(t.Refused, 'recorded budget'):
            self.tx().recover()
        self.assertEqual(self.tx().journal['stage'], 'recovery-failed')

    def test_budgets_are_closed_positive_whole_minutes(self):
        for seconds in (0, -1, True, 61, 86460):
            self.request.update(replacement_seconds=seconds, recovery_seconds=60)
            t.store(self.work / 'request.json', self.request)
            with self.subTest(seconds=seconds), self.assertRaises(t.Refused):
                self.tx()

    def test_full_switch_acceptance_and_no_data_rollback(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        self.assertEqual(self.tx().journal['stage'], 'complete')
        self.assertEqual(self.tx().recover(), 'preserve-service-generation')
        self.assertEqual(self.backend.running, 'new')
        self.assertNotIn(('start', 'old'), self.backend.calls)
        self.assertIn('new-os', (self.xen / 'vpn-egress.cfg').read_text())
        self.assertIn('name = "vpn-egress"', (self.xen / 'vpn-egress.cfg').read_text())

    def assignment_status(self):
        with patch.object(t.socket, 'gethostname', return_value='boxa-dom0'), \
                patch.object(t, 'operation_lock', return_value=nullcontext()):
            return t.assignment_status('vpn-egress', self.backend)

    def test_current_assignment_distinguishes_unmanaged_pending_and_accepted(self):
        self.assertFalse(self.assignment_status()['managed'])
        tx = self.boot()
        pending = self.assignment_status()
        self.assertEqual(pending['selection'], 'pending')
        self.assertIsNone(pending['image'])
        self.assertNotIn('boot_configuration', pending)
        self.checks(); tx.step('tested'); tx.step('accept')
        before = list(self.backend.calls)
        value = self.assignment_status()
        self.assertEqual(value['selection'], 'accepted')
        self.assertEqual(value['image'], self.request['image'])
        self.assertFalse(value['configuration_drift']); self.assertFalse(value['autostart_drift'])
        self.assertEqual(value['runtime'], 'running')
        self.assertEqual(self.backend.calls, before)
        line = (self.xen / 'vpn-egress.cfg').read_text().splitlines()[0]
        provenance = json.loads(line.removeprefix('# klokast-provenance: '))
        self.assertNotIn('request_sha512', provenance)
        self.assertNotIn('source_config_sha512', provenance)
        self.assertEqual(provenance['image'], value['image'])
        self.assertEqual(provenance['profile'], 'vpn-egress-alpine-v1')
        # An assignment with the digests of an older engine is drift
        # (doc/cryptography.md#digest-removal).
        path = self.xen / 'vpn-egress.cfg'
        rest = path.read_text().split('\n', 1)[1]
        path.write_text('# klokast-provenance: ' + t.canonical(dict(provenance, request_sha512='0' * 128)) + '\n' + rest)
        self.assertTrue(self.assignment_status()['configuration_drift'])
        path.write_bytes(tx.assignment_content('new'))

    def test_assignment_reports_local_edits_without_promoting_or_repairing_them(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept')
        path = self.xen / 'vpn-egress.cfg'
        changed = path.read_text().replace('new-kernel', 'obsolete-kernel')
        path.write_text(changed)
        (self.xen / 'auto/vpn-egress.cfg').unlink()
        value = self.assignment_status()
        self.assertTrue(value['configuration_drift']); self.assertTrue(value['autostart_drift'])
        self.assertEqual(value['boot_configuration']['kernel'], '/mnt/dom0_data/new-kernel')
        self.assertEqual(path.read_text(), changed)
        with patch.object(self.backend, 'artifact', return_value={'sha512': '0' * 128, 'bytes': 4096}):
            with self.assertRaisesRegex(t.Refused, 'boot artifact'): self.assignment_status()

    def test_recovered_assignment_does_not_claim_the_candidate_release(self):
        tx = self.boot(); tx.recover()
        value = self.assignment_status()
        self.assertEqual(value['selection'], 'recorded-previous')
        self.assertIsNone(value['image']); self.assertIsNone(value['profile'])
        self.assertEqual(value['boot_configuration']['kernel'], '/mnt/dom0_data/old-kernel')
        self.assertFalse(value['configuration_drift'])

    def reconcile(self, state):
        with patch.object(t.socket, 'gethostname', return_value='boxa-dom0'), \
                patch.object(t, 'operation_lock', return_value=nullcontext()):
            return t.reconcile_assignment('vpn-egress', state, self.backend)

    def test_runtime_reconcile_preserves_release_and_survives_boot_recovery(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        original = (self.work / 'request.json').read_bytes()
        result = self.reconcile('stopped')
        self.assertTrue(result['changed']); self.assertFalse(result['autostart'])
        self.assertEqual(result['runtime'], 'stopped')
        self.tx().recover()
        self.assertIsNone(self.backend.running)
        self.assertFalse((self.xen / 'auto/vpn-egress.cfg').exists())
        self.assertFalse(self.reconcile('stopped')['changed'])
        result = self.reconcile('running')
        self.assertTrue(result['autostart']); self.assertEqual(self.backend.running, 'new')
        self.assertEqual(result['image'], self.request['image'])
        self.assertEqual((self.work / 'request.json').read_bytes(), original)
        self.assertFalse(self.reconcile('running')['changed'])

    def test_runtime_reconcile_repairs_generated_config_from_protected_input(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        path = self.xen / 'vpn-egress.cfg'
        path.write_text(path.read_text().replace('new-kernel', 'obsolete-kernel'))
        result = self.reconcile('running')
        self.assertTrue(result['changed']); self.assertFalse(result['configuration_drift'])
        self.assertIn('new-kernel', path.read_text()); self.assertNotIn('obsolete-kernel', path.read_text())
        path.unlink()
        self.assertTrue(self.assignment_status()['configuration_drift'])
        self.assertTrue(self.reconcile('running')['changed'])

    def test_runtime_reconcile_refuses_pending_assignment(self):
        tx = self.boot()
        with self.assertRaisesRegex(t.Refused, 'completed operation'): self.reconcile('stopped')
        self.checks(); tx.step('tested'); tx.step('accept')
        with self.assertRaisesRegex(t.Refused, 'completed operation'): self.reconcile('stopped')
        tx.step('complete')
        self.assertEqual(self.reconcile('stopped')['runtime'], 'stopped')
        # doc/cryptography.md#digest-removal: phase 2 writes no operation digest.
        self.assertEqual(t.read(self.work / 'runtime.json'),
                         {'kind': 'klokast.vm-runtime-intent.v1', 'runtime_state': 'stopped'})
        self.assertNotIn('request_sha512', t.read(self.work / 'journal.json'))
        self.assertNotIn('checks_sha512', t.read(self.work / 'journal.json'))
        self.assertEqual(set(t.read(self.base / 'active/vpn-egress.json')), {'operation_id'})

    def test_runtime_intent_rejects_corrupt_or_foreign_state(self):
        tx = self.boot(); tx.recover()
        self.reconcile('stopped')
        path = self.work / 'runtime.json'
        original = t.read(path)
        for fields in ({'kind': 'other'}, {'runtime_state': 'restart'}, {'extra': True}, {'intent_sha512': '0' * 128}):
            t.store(path, dict(original, **fields))
            with self.assertRaisesRegex(t.Refused, 'runtime intent'): self.tx().recover()
        t.store(path, original)
        self.reconcile('running')
        self.assertEqual(self.backend.running, 'old')

    def next_generation(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        work = self.base / 'operations' / ('b' * 24); work.mkdir()
        request = dict(self.request, operation_id=work.name, image='f' * 24,
                       old_uuid=self.request['new_uuid'], new_uuid='33333333-3333-4333-8333-333333333333')
        old = (self.xen / 'vpn-egress.cfg').read_bytes()
        new = old.decode().replace(self.request['new_uuid'], request['new_uuid']).replace('new-', 'next-').encode()
        for side, content in (('old', old), ('new', new)):
            (work / (side + '.cfg')).write_bytes(content)
            request[side + '_disks'] = {(k.replace('new-', 'next-') if side == 'new' else k): v
                                      for k, v in self.request['new_disks'].items()}
            request[side + '_artifacts'] = {(k.replace('new-', 'next-') if side == 'new' else k): v
                                          for k, v in self.request['new_artifacts'].items()}
        t.store(work / 'request.json', request)
        backend = Xen(request)
        return work, request, backend

    def test_next_generation_recovery_retains_previous_release_identity(self):
        work, request, backend = self.next_generation()
        tx = t.Transaction(work, backend, lambda: self.now)
        tx.arm(); tx.step('stop'); tx.step('start'); tx.recover()
        previous = tx.journal['previous_assignment']
        self.assertEqual(previous['operation_id'], self.work.name)
        self.assertEqual(previous['image'], self.request['image'])
        result = t.assignment_report(tx)
        self.assertEqual(result['selection'], 'recorded-previous')
        self.assertEqual(result['image'], self.request['image'])
        self.assertEqual(result['vm_uuid'], request['old_uuid'])
        provenance = json.loads((self.xen / 'vpn-egress.cfg').read_text().splitlines()[0].split(': ', 1)[1])
        self.assertEqual(provenance['image'], self.request['image'])

    def test_release_identity_is_the_image_build_operation(self):
        # doc/cryptography.md#digest-removal: no reader accepts the older release digest.
        work, request, backend = self.next_generation()
        request['image'] = 'e' * 24
        t.store(work / 'request.json', request)
        tx = t.Transaction(work, backend, lambda: self.now)
        self.assertEqual(tx.release_identity('new'), {'image': 'e' * 24, 'profile': 'vpn-egress-alpine-v1'})
        provenance = json.loads(tx.assignment_content('new').decode().splitlines()[0].split(': ', 1)[1])
        self.assertEqual(provenance['image'], 'e' * 24)
        self.assertNotIn('release_sha512', provenance)
        for invalid in ('E' * 24, 'e' * 23, 'e' * 128):
            t.store(work / 'request.json', dict(request, image=invalid))
            with self.subTest(image=invalid), self.assertRaisesRegex(t.Refused, 'release identity'):
                t.Transaction(work, backend, lambda: self.now)
        t.store(work / 'request.json', dict(request, release_sha512='f' * 128))
        with self.assertRaisesRegex(t.Refused, 'invalid or unsupported'):
            t.Transaction(work, backend, lambda: self.now)

    def test_next_generation_refuses_drift_as_previous_accepted_configuration(self):
        work, request, backend = self.next_generation()
        content = (work / 'old.cfg').read_bytes().replace(b'new-kernel', b'obsolete-kernel')
        (work / 'old.cfg').write_bytes(content)
        (self.xen / 'vpn-egress.cfg').write_bytes(content)
        request['old_artifacts'] = {k.replace('new-kernel', 'obsolete-kernel'): v
                                    for k, v in request['old_artifacts'].items()}
        t.store(work / 'request.json', request)
        with self.assertRaisesRegex(t.Refused, 'protected previous assignment'):
            t.Transaction(work, backend, lambda: self.now).arm()
        self.assertEqual(backend.calls, [])
        self.assertEqual(t.read(self.base / 'active/vpn-egress.json')['operation_id'], self.work.name)

    def test_assignment_pointer_conflicts_and_other_box_fail_closed(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept')
        pointer = self.base / 'active/vpn-egress.json'
        original = t.read(pointer)
        self.assertEqual(original, {'operation_id': original['operation_id']})
        for extra in ({'extra': True}, {'request_sha512': '0' * 128}):
            t.store(pointer, {**original, **extra})
            with self.assertRaisesRegex(t.Refused, 'pointer is invalid'): self.assignment_status()
        t.store(pointer, original)
        with patch.object(t.socket, 'gethostname', return_value='other-dom0'), \
                patch.object(t, 'operation_lock', return_value=nullcontext()):
            with self.assertRaisesRegex(t.Refused, 'differs'): t.assignment_status('vpn-egress', self.backend)

    def test_recovery_at_every_preaccept_stage(self):
        for stage in ('armed', 'stopping', 'stopped', 'starting', 'booted', 'tested'):
            with self.subTest(stage=stage):
                (self.work / 'journal.json').unlink(missing_ok=True)
                (self.base / 'active/vpn-egress.json').unlink(missing_ok=True)
                (self.xen / 'vpn-egress.cfg').write_bytes((self.work / 'old.cfg').read_bytes())
                self.backend.running = 'old'
                tx = self.tx(); tx.arm()
                tx.record(stage)
                self.backend.running = ('old' if stage == 'armed' else None if stage in {'stopping', 'stopped'} else 'new')
                self.assertEqual(self.tx().recover(), 'recovered')
                self.assertEqual(self.backend.running, 'old')
                self.assertIn('old-os', (self.xen / 'vpn-egress.cfg').read_text())

    def test_crash_after_shutdown_and_after_create_recovers_from_disk(self):
        for failure in ('stop', 'start'):
            with self.subTest(failure=failure):
                (self.work / 'journal.json').unlink(missing_ok=True)
                (self.base / 'active/vpn-egress.json').unlink(missing_ok=True)
                (self.xen / 'vpn-egress.cfg').write_bytes((self.work / 'old.cfg').read_bytes())
                self.backend.running = 'old'; self.backend.crash = None
                tx = self.tx(); tx.arm()
                if failure == 'start': tx.step('stop')
                self.backend.crash = failure
                with self.assertRaises(InterruptedError): tx.step(failure)
                self.backend.crash = None
                self.assertEqual(self.tx().recover(), 'recovered')
                self.assertEqual(self.backend.running, 'old')

    def reboot(self):
        """Rebuild the Xen files from the last lbu commit, as a diskless dom0 boot does."""
        for path in self.xen.rglob('*'):
            if path.is_symlink() or path.is_file():
                path.unlink()
        for path, value in self.backend.overlay.items():
            path.write_bytes(value) if isinstance(value, bytes) else path.symlink_to(value)
        self.backend.running = None
        self.backend.calls.clear()

    def test_boot_recovery_of_a_committed_assignment_commits_nothing(self):
        # An lbu commit would also save what the boot itself wrote, for example
        # a getty that the initramfs added to /etc/inittab.
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        self.reboot()
        self.assertEqual(self.tx().recover(), 'preserve-service-generation')
        self.assertNotIn(('persist',), self.backend.calls)
        status = self.assignment_status()
        self.assertFalse(status['configuration_drift']); self.assertFalse(status['autostart_drift'])

    def test_a_changed_autostart_intent_is_committed(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        self.backend.calls.clear()
        self.reconcile('stopped')
        self.assertIn(('persist',), self.backend.calls)
        self.reboot()
        self.assertFalse((self.xen / 'auto/vpn-egress.cfg').is_symlink())

    def test_recovery_finishes_pending_old_shutdown_before_restart(self):
        tx = self.tx(); tx.arm()
        with patch.object(self.backend, 'stop', side_effect=InterruptedError('shutdown request sent')):
            with self.assertRaises(InterruptedError): tx.step('stop')
        self.assertEqual(self.backend.running, 'old')
        self.assertEqual(self.tx().recover(), 'recovered')
        self.assertIn(('stop', 'old', True), self.backend.calls)
        self.assertIn(('start', 'old'), self.backend.calls)
        self.assertFalse(self.tx().journal['old_shutdown_pending'])

    def test_pending_old_shutdown_never_forces_or_duplicates_old_guest(self):
        tx = self.tx(); tx.arm()
        with patch.object(self.backend, 'stop') as stop:
            with self.assertRaisesRegex(t.Refused, 'still holds'): tx.step('stop')
            with self.assertRaisesRegex(t.Refused, 'still pending'): self.tx().recover()
            self.assertTrue(all(call.args[1] is True for call in stop.call_args_list))
        self.assertEqual(self.backend.running, 'old')
        self.assertEqual(self.tx().journal['stage'], 'recovery-failed')
        self.assertNotIn(('start', 'old'), self.backend.calls)

    def test_crash_after_recovery_restart_does_not_stop_old_guest_again(self):
        tx = self.tx(); tx.arm(); tx.record('stopping')
        # Reproduce power loss, which cannot be caught as a normal command
        # error, immediately after the recovery start has reached Xen.
        original = self.backend.start
        def crash(path):
            original(path)
            raise SystemExit('power loss')
        with patch.object(self.backend, 'start', side_effect=crash):
            with self.assertRaises(SystemExit): self.tx().recover()
        count = len(self.backend.calls)
        self.assertEqual(self.tx().recover(), 'recovered')
        self.assertNotIn(('stop', 'old', True), self.backend.calls[count:])

    def test_accepted_boot_checks_new_disks_without_requiring_retired_old_disks(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        original = self.backend.lv
        def retired(path):
            if 'old-' in path: raise FileNotFoundError('retired old disk')
            return original(path)
        with patch.object(self.backend, 'lv', side_effect=retired):
            self.assertEqual(self.tx().recover(), 'preserve-service-generation')
        with patch.object(self.backend, 'lv', side_effect=lambda p: {**original(p), 'uuid': 'replacement-id'}):
            with self.assertRaisesRegex(t.Refused, 'replaced or resized'): self.tx().recover()
        self.assertEqual(self.tx().journal['stage'], 'complete')

    def test_later_boot_validates_recovered_assignment_after_original_budget(self):
        tx = self.boot(); tx.recover()
        # A completed recovery's old deadline must not disable this guest on
        # every subsequent boot. Only an unfinished recovery uses that budget.
        with patch.object(t, 'Native', return_value=self.backend), \
                patch.object(t.socket, 'gethostname', return_value='boxa-dom0'), \
                patch.object(t, 'operation_lock', return_value=nullcontext()):
            result = t.invoke(self.work.name, 'boot-recover')
        self.assertEqual(result['stage'], 'recovered')
        self.assertEqual(self.backend.running, 'old')

    def test_native_watchdog_identity_is_bound_to_process_and_operation(self):
        helper = Path(self.temp.name) / 'watch-test.py'
        helper.write_text('import time\ntime.sleep(15)\n')
        backend = t.Native()
        with patch.object(__import__('vm_update_native'), 'HELPER', str(helper)):
            identity = backend.watch(self.work.name, self.work)
            try:
                self.assertTrue(backend.watcher_alive(identity, self.work.name))
                self.assertFalse(backend.watcher_alive(identity, 'f' * 24))
                self.assertFalse(backend.watcher_alive({**identity, 'start_ticks': '0'}, self.work.name))
                self.assertFalse(backend.watcher_alive({**identity, 'boot_id': 'other'}, self.work.name))
            finally:
                os.kill(identity['pid'], 15)
                backend._watch_process.wait(timeout=3)

    def test_watchdog_expiry_recovers_but_accepted_watch_exits(self):
        for stage in ('booted', 'accepted'):
            with patch.object(t, 'require_dom0'), patch.object(t, 'invoke', return_value={
                    'stage': stage, 'deadline': 0}) as invoke:
                cli.main(['watch', '--operation-id', self.work.name])
            self.assertEqual([call.args[1] for call in invoke.call_args_list],
                             ['status', 'recover'] if stage == 'booted' else ['status'])

    def test_deadline_missing_watch_and_unknown_uuid_refuse_mutation(self):
        tx = self.tx(); tx.arm()
        self.backend.alive = False
        with self.assertRaisesRegex(t.Refused, 'not running'): tx.step('stop')
        self.backend.alive = True; self.now += 1800
        with self.assertRaisesRegex(t.Refused, 'recorded budget'): self.tx().step('stop')
        self.backend.bad_uuid = True
        with self.assertRaisesRegex(t.Refused, 'identity changed'): self.tx().recover()
        self.assertEqual(self.backend.running, 'old')
        self.assertEqual(self.tx().journal['stage'], 'recovery-failed')

    def test_wrong_configuration_and_changed_disk_are_rejected(self):
        with (self.work / 'new.cfg').open('a') as stream: stream.write('print("unsafe")\n')
        # The staged file is the configuration; its parser refuses unknown lines.
        with self.assertRaises(t.Refused): self.tx()
        with self.assertRaises(t.Refused): t.configuration('import os\n', 'vpn-egress', self.request['old_uuid'])

    def test_request_with_configuration_digests_is_refused(self):
        # doc/cryptography.md#digest-removal: the staged files are the configuration.
        for key in ('policy_sha512', 'old_config_sha512', 'new_config_sha512'):
            t.store(self.work / 'request.json', dict(self.request, **{key: 'b' * 128}))
            with self.subTest(key=key), self.assertRaisesRegex(t.Refused, 'invalid or unsupported'): self.tx()
        t.store(self.work / 'request.json', self.request)
        self.tx().arm()
        self.assertEqual(self.tx().journal['stage'], 'armed')
        (self.xen / 'vpn-egress.cfg').write_text((self.work / 'old.cfg').read_text() + '# changed\n')
        with self.assertRaisesRegex(t.Refused, 'changed before arm'):
            (self.work / 'journal.json').unlink(); (self.base / 'active/vpn-egress.json').unlink(); self.tx().arm()

    def test_candidate_must_have_explicit_uuid_before_old_guest_stops(self):
        path = self.work / 'new.cfg'
        content = '\n'.join(line for line in path.read_text().splitlines() if not line.startswith('uuid =')) + '\n'
        path.write_text(content)
        t.store(self.work / 'request.json', self.request)
        with self.assertRaisesRegex(t.Refused, 'exact recorded UUID'):
            self.tx().arm()
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.backend.running, 'old')

    def test_changed_boot_artifact_and_lv_uuid_block_start(self):
        tx = self.tx(); tx.arm(); tx.step('stop')
        with patch.object(self.backend, 'artifact', return_value={'sha512': 'e' * 128, 'bytes': 4096}):
            with self.assertRaisesRegex(t.Refused, 'boot artifact'): tx.step('start')
        self.assertIsNone(self.backend.running)
        original = self.backend.lv
        with patch.object(self.backend, 'lv', side_effect=lambda p: {**original(p), 'uuid': 'changed-id'}):
            with self.assertRaisesRegex(t.Refused, 'replaced or resized'): tx.step('start')
        self.assertEqual(self.tx().recover(), 'recovered')

    def test_expired_recovery_fails_without_starting_another_guest(self):
        tx = self.boot(); tx.record('recovering', recovery_started_at=self.now - 1800)
        with self.assertRaisesRegex(t.Refused, 'recorded budget'): self.tx().recover()
        self.assertEqual(self.tx().journal['stage'], 'recovery-failed')
        self.assertNotIn(('start', 'old'), self.backend.calls)

    def test_foreign_guest_holding_new_disk_blocks_arm(self):
        original = self.backend.inventory
        foreign = {'domid': 8, 'config': {'c_info': {'name': 'unknown', 'uuid': self.request['new_uuid']},
                    'disks': [{'pdev_path': '/dev/vg0/new-os'}]}}
        with patch.object(self.backend, 'inventory', side_effect=lambda: original() + [foreign]):
            with self.assertRaisesRegex(t.Refused, 'another Xen guest'): self.tx().arm()
        self.assertEqual(self.backend.calls, [])

    def test_swapped_readonly_and_duplicate_live_disk_mappings_refuse_arm(self):
        for change in ('swapped', 'readonly', 'duplicate', 'missing-mode'):
            rows = self.backend.inventory()
            disks = rows[1]['config']['disks']
            if change == 'swapped':
                disks[0]['vdev'], disks[1]['vdev'] = disks[1]['vdev'], disks[0]['vdev']
            elif change == 'readonly':
                disks[1]['readwrite'] = 0
            elif change == 'duplicate':
                disks.append(copy.deepcopy(disks[0]))
            else:
                del disks[1]['readwrite']
            with self.subTest(change=change), patch.object(self.backend, 'inventory', return_value=rows):
                with self.assertRaisesRegex(t.Refused, 'device names or write modes'):
                    self.tx().arm()
            self.assertEqual(self.backend.calls, [])

    def test_autostart_fencing_preserves_router_and_controller(self):
        for role in ('vpn-egress', 'router', 'ops', 'air'):
            (self.xen / 'auto' / (role + '.cfg')).symlink_to('../' + role + '.cfg')
        t.fence_autostart()
        self.assertEqual({p.name for p in (self.xen / 'auto').iterdir()}, {'router.cfg', 'ops.cfg', 'air.cfg'})

    def test_wrong_role_pointer_blocks_boot(self):
        self.boot()
        (self.base / 'active/vpn-egress.json').rename(self.base / 'active/air.json')
        with patch.object(t, 'require_dom0'), patch.object(t, 'invoke') as invoke:
            with self.assertRaisesRegex(t.Refused, 'different guest'): cli.main(['boot-recover'])
        invoke.assert_not_called()

    def test_replay_and_missing_checks_are_rejected(self):
        tx = self.boot()
        with self.assertRaisesRegex(t.Refused, 'already been armed'): self.tx().arm()
        with self.assertRaisesRegex(t.Refused, 'skip'): tx.step('accept')
        self.checks(); v = t.read(self.work / 'checks.json'); v['checks']['application_images_unchanged'] = False
        t.store(self.work / 'checks.json', v)
        with self.assertRaisesRegex(t.Refused, 'incomplete'): tx.step('tested')

    def test_boot_recovery_reads_only_active_pointers(self):
        tx = self.boot()
        # Historical garbage must not overwrite the active assignment.
        other = self.base / 'operations' / ('f' * 24); other.mkdir()
        (other / 'journal.json').write_text('{"stage":"accepted"}')
        with patch.object(t, 'require_dom0'), patch.object(t, 'invoke', return_value={}) as invoke:
            cli.main(['boot-recover'])
        invoke.assert_called_once_with(self.work.name, 'boot-recover')


class Budgets(unittest.TestCase):
    def tearDown(self):
        signal.setitimer(signal.ITIMER_REAL, 0)

    def test_nested_budget_cannot_extend_outer_lock_wait_deadline(self):
        with self.assertRaisesRegex(t.Refused, 'time budget expired'):
            with t.budget(0.05):
                with t.budget(10):
                    time.sleep(0.2)

    def test_nested_return_restores_remaining_outer_budget(self):
        with self.assertRaisesRegex(t.Refused, 'time budget expired'):
            with t.budget(0.1):
                with t.budget(10):
                    time.sleep(0.02)
                self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[0], 0)
                time.sleep(0.2)


class PersistentStorage(unittest.TestCase):
    def verify(self, mount, state_device=253, lv_device=253):
        def read(path):
            return 'control_d\n' if str(path) == '/proc/xen/capabilities' else mount
        with patch.object(t.os, 'geteuid', return_value=0), patch.object(t, 'secure'), \
                patch.object(t.Path, 'read_text', read), \
                patch.object(t.Path, 'stat', return_value=SimpleNamespace(st_dev=state_device)), \
                patch.object(t.Native, 'lv', return_value={'device': lv_device}):
            t.require_dom0()

    def test_only_persistent_writable_data_lv_accepts_journals(self):
        device = os.makedev(253, 0)
        good = '39 27 253:0 / /mnt/dom0_data rw,relatime - ext4 /dev/vg0/lv_dom0_data rw\n'
        self.verify(good, device, device)
        for bad in ('', good + good, good.replace('ext4', 'tmpfs'),
                    good.replace(' / /mnt', ' /bound /mnt'),
                    good.replace('rw,relatime', 'ro,relatime')):
            with self.subTest(mount=bad), self.assertRaises(t.Refused):
                self.verify(bad, device, device)
        with self.assertRaisesRegex(t.Refused, 'mounted persistent'):
            self.verify(good, device + 1, device)
        with self.assertRaisesRegex(t.Refused, 'mounted persistent'):
            self.verify(good, device, device + 1)


if __name__ == '__main__':
    unittescli.main()


def controller_links(role, side):
    """Return the Xen NIC line of an ops config: the candidate keeps only its link to the router."""
    if role!='ops':return ''
    links=['bridge=br-ops,mac=02:00:00:00:00:10']+(['bridge=br-wan,mac=02:00:00:00:00:11'] if side=='old' else [])
    return 'vif = '+repr(links)+'\n'


class PersistentDataTransactions(unittest.TestCase):
    role = 'air'
    tx = Transactions.tx

    def setUp(self):
        Transactions.setUp(self)
        self.request.update(kind=t.RETAINED_KIND, role=self.role, image_profile=self.role + '-alpine-v1',
                            replacement_seconds=3600, recovery_seconds=300)
        data=self.request['old_disks']['/dev/vg0/old-data']
        self.request['new_disks']={'/dev/vg0/new-os': self.request['new_disks']['/dev/vg0/new-os'],
                                   '/dev/vg0/old-data': data}
        self.request['retained_disks']={'/dev/vg0/old-data': data}
        for side in ('old','new'):
            path=self.work/(side+'.cfg')
            value=path.read_text().replace('"vpn-egress"',json.dumps(self.role)).replace('/dev/vg0/new-data','/dev/vg0/old-data')
            value+=controller_links(self.role,side)
            path.write_text(value)
        (self.xen/'vpn-egress.cfg').unlink()
        (self.xen/(self.role+'.cfg')).write_bytes((self.work/'old.cfg').read_bytes())
        self.backend.overlay = self.backend.snapshot()
        self.save()

    boot = Transactions.boot
    checks = Transactions.checks
    reboot = Transactions.reboot

    def save(self):
        (self.work/'request.json').write_text(json.dumps(self.request))

    def test_replacement_reuses_only_the_recorded_data_disk(self):
        tx=self.tx();tx.arm();tx.step('stop');tx.step('start')
        self.assertEqual(tx.journal['stage'],'booted')
        self.assertEqual(set(tx.disks(('new',))),{'/dev/vg0/new-os','/dev/vg0/old-data'})
        self.assertEqual([c[:2] for c in self.backend.calls if c[0] in ('start','stop')],
                         [('stop','old'),('start','new')])

    def test_data_identity_conflict_is_rejected_before_shutdown(self):
        self.request['new_disks']['/dev/vg0/old-data']=dict(uuid='different-identity',bytes=4096)
        self.save()
        with self.assertRaisesRegex(t.Refused,'persistent data'):self.tx()
        self.assertEqual(self.backend.calls,[])

    def test_persistent_root_and_other_roles_are_rejected(self):
        self.request['retained_disks']={'/dev/vg0/new-os':self.request['new_disks']['/dev/vg0/new-os']}
        self.save()
        with self.assertRaisesRegex(t.Refused,'persistent data'):self.tx()

    def test_controller_and_runner_use_retained_recovery_after_start(self):
        for role in ('ops','air'):
            with self.subTest(role=role):
                f=PersistentDataTransactions();f.setUp()
                try:
                    f.request.update(role=role,image_profile=role+'-alpine-v1')
                    for side in ('old','new'):
                        path=f.work/(side+'.cfg')
                        value=path.read_text().replace(json.dumps(f.role),json.dumps(role))+controller_links(role,side)
                        path.write_text(value)
                    (f.xen/(f.role+'.cfg')).unlink()
                    (f.xen/(role+'.cfg')).write_bytes((f.work/'old.cfg').read_bytes());f.save()
                    tx=f.tx();tx.arm();tx.step('stop');f.backend.crash='start'
                    with self.assertRaises(InterruptedError):tx.step('start')
                    f.backend.crash=None;f.tx().recover()
                    self.assertEqual(f.backend.running,'new')
                    self.assertNotIn(('start','old'),f.backend.calls)
                    self.assertEqual(f.tx().request['retained_disks'],f.request['retained_disks'])
                finally:f.doCleanups()

    def test_another_guest_cannot_share_the_data_disk(self):
        observed=self.backend.inventory()
        observed.append({'domid':8,'config':{'c_info':{'name':'intruder','uuid':'foreign'},
                         'disks':[{'pdev_path':'/dev/vg0/old-data','vdev':'xvdb','readwrite':1}]}})
        with patch.object(self.backend,'inventory',return_value=observed):
            with self.assertRaisesRegex(t.Refused,'another Xen guest'):self.tx().arm()
        self.assertEqual(self.backend.calls,[])

    def test_boot_failure_preserves_new_generation_and_resumes(self):
        tx = self.tx(); tx.arm(); tx.step('stop')
        self.backend.crash = 'start'
        with self.assertRaises(InterruptedError): tx.step('start')
        self.assertEqual(self.tx().journal['stage'], 'starting')
        self.assertIn(self.request['new_uuid'], (self.xen / 'air.cfg').read_text())
        self.backend.crash = None
        self.assertEqual(self.tx().recover(), 'preserve-service-generation')
        self.assertEqual(self.backend.running, 'new')
        self.tx().step('start')
        self.assertEqual(self.tx().journal['stage'], 'booted')

    def test_resume_after_guest_exit_starts_only_the_new_generation(self):
        self.boot()
        self.backend.running = None
        self.now += 7200
        self.tx().step('start')
        self.assertEqual(self.backend.running, 'new')
        self.assertEqual(self.tx().journal['stage'], 'booted')

    def test_acceptance_requires_reboot_and_retained_state_checks(self):
        self.boot()
        t.store(self.work / 'checks.json', {'checks': dict.fromkeys(
            ('boot', 'kernel_modules', 'identity', 'firewall', 'retained_state', 'workloads_unchanged', 'service'), True)})
        with self.assertRaisesRegex(t.Refused, 'evidence is incomplete'): self.tx().step('tested')
        self.checks()
        self.now += 7200
        self.tx().step('tested'); self.tx().step('accept'); self.tx().step('complete')
        self.assertEqual(self.tx().journal['stage'], 'complete')

    def interrupted_start(self):
        tx = self.tx(); tx.arm(); tx.step('stop')
        self.backend.crash = 'persist'
        with self.assertRaises(InterruptedError): tx.step('start')
        self.backend.crash = None
        self.backend.calls.clear()

    def test_recovery_commits_a_publication_that_the_overlay_lacks(self):
        # Same boot: the live file already selects the candidate, the overlay does not.
        self.interrupted_start()
        self.assertIn(self.request['new_uuid'], (self.xen / 'air.cfg').read_text())
        self.assertEqual(self.tx().recover(), 'preserve-service-generation')
        self.assertIn(('persist',), self.backend.calls)
        self.reboot()
        self.assertIn(self.request['new_uuid'], (self.xen / 'air.cfg').read_text())
        self.assertEqual(os.readlink(self.xen / 'auto/air.cfg'), '../air.cfg')

    def test_boot_recovery_commits_an_interrupted_publication_once(self):
        self.interrupted_start()
        self.reboot()
        self.assertIn(self.request['old_uuid'], (self.xen / 'air.cfg').read_text())
        self.assertEqual(self.tx().recover(), 'preserve-service-generation')
        self.assertEqual(self.backend.calls.count(('persist',)), 1)
        self.reboot()
        self.assertIn(self.request['new_uuid'], (self.xen / 'air.cfg').read_text())
        self.tx().recover()
        self.assertNotIn(('persist',), self.backend.calls)

    def test_boot_attempt_never_returns_to_previous_root(self):
        tx=self.tx();tx.arm();tx.step('stop');self.backend.crash='start'
        with self.assertRaises(InterruptedError):tx.step('start')
        self.backend.crash=None
        self.tx().recover()
        self.assertEqual(self.backend.running,'new')
        self.assertNotIn(('start','old'),self.backend.calls)


class ReturnTransactions(unittest.TestCase):
    """A booted candidate that carries the network of the box can return to its previous root."""
    role = 'ops'
    tx = Transactions.tx
    save = PersistentDataTransactions.save

    def setUp(self):
        PersistentDataTransactions.setUp(self)
        self.request['image_profile'] = 'ops-alpine-v1'
        self.save()

    def booted(self):
        tx = self.tx(); tx.arm(); tx.step('stop'); tx.step('start')
        self.assertEqual(self.backend.running, 'new')
        return tx

    def test_a_booted_candidate_returns_to_the_previous_root(self):
        tx = self.booted()
        self.assertEqual(tx.step('return'), 'recovered')
        self.assertEqual((tx.journal['stage'], tx.journal['returned_from']), ('recovered', 'booted'))
        self.assertEqual(self.backend.running, 'old')
        # The operation is finished; the next update starts a new attempt.
        self.assertIn(tx.journal['stage'], t.FINISHED)
        with self.assertRaisesRegex(t.Refused, 'cannot skip, repeat, or reverse'): self.tx().step('return')

    def test_a_dom0_reboot_during_the_return_finishes_it(self):
        tx = self.booted()
        # The return records its stage before the guest changes; a reboot then stops the process.
        tx.record('recovering', recovery_started_at=tx.clock(), old_shutdown_pending=False, returned_from='booted')
        self.assertEqual(self.tx().step('boot-recover'), 'recovered')
        self.assertEqual(self.backend.running, 'old')

    def test_an_accepted_candidate_or_another_role_cannot_return(self):
        tx = self.booted()
        t.store(tx.work / 'checks.json', {'checks': {
            k: True for k in t.required_checks(tx.request)}})
        tx.step('tested'); tx.step('accept')
        with self.assertRaisesRegex(t.Refused, 'cannot skip, repeat, or reverse'): self.tx().step('return')
        self.assertEqual(t.RETURN_ROLES, {'router', 'vpn-egress', 'ops'})


class RunnerReturnTransactions(ReturnTransactions):
    role = 'air'

    def setUp(self):
        PersistentDataTransactions.setUp(self)
        self.request['image_profile'] = 'air-alpine-v1'
        self.save()

    def test_a_booted_candidate_returns_to_the_previous_root(self):
        tx = self.booted()
        with self.assertRaisesRegex(t.Refused, 'cannot skip, repeat, or reverse'): tx.step('return')
        self.assertEqual(self.backend.running, 'new')

    test_a_dom0_reboot_during_the_return_finishes_it = None
    test_an_accepted_candidate_or_another_role_cannot_return = None


class GatewayReturnTransactions(ReturnTransactions):
    """The controller reaches dom0 through the gateway: dom0 returns an unaccepted candidate by itself."""
    role = 'vpn-egress'

    def setUp(self):
        PersistentDataTransactions.setUp(self)
        data = dict(self.request['old_disks']['/dev/vg0/old-data'], bytes=t.VPN_DATA_BYTES)
        for key in ('old_disks', 'new_disks', 'retained_disks'):
            self.request[key]['/dev/vg0/old-data'] = data
        self.request.update(image_profile='vpn-egress-alpine-v1', replacement_seconds=1200)
        self.save()

    def test_the_deadline_returns_a_booted_candidate(self):
        self.booted()
        self.now += 1200
        with self.assertRaisesRegex(t.Refused, 'exceeded its recorded budget'): self.tx().step('tested')
        self.assertEqual(self.tx().recover(), 'recovered')
        journal = self.tx().journal
        self.assertEqual((journal['stage'], journal['returned_from']), ('recovered', 'booted'))
        self.assertEqual(self.backend.running, 'old')

    def test_a_dom0_boot_returns_a_starting_candidate(self):
        tx = self.tx(); tx.arm(); tx.step('stop'); self.backend.crash = 'start'
        with self.assertRaises(InterruptedError): tx.step('start')
        self.backend.crash = None
        self.assertEqual(self.tx().step('boot-recover'), 'recovered')
        self.assertEqual((self.tx().journal['returned_from'], self.backend.running), ('starting', 'old'))

    def test_an_accepted_candidate_stays(self):
        tx = self.booted()
        t.store(tx.work / 'checks.json', {'checks': {
            k: True for k in t.required_checks(tx.request)}})
        tx.step('tested'); tx.step('accept')
        self.now += 7200
        self.assertEqual(self.tx().recover(), 'preserve-service-generation')
        self.assertEqual(self.backend.running, 'new')

    def test_only_a_64_mib_data_lv_is_accepted(self):
        data = dict(self.request['old_disks']['/dev/vg0/old-data'], bytes=t.VPN_DATA_BYTES * 2)
        for key in ('old_disks', 'new_disks', 'retained_disks'):
            self.request[key]['/dev/vg0/old-data'] = data
        self.save()
        with self.assertRaisesRegex(t.Refused, '64 MiB data LV'): self.tx()

    def test_other_service_roles_keep_their_booted_generation(self):
        for role in t.ROLES - t.AUTOMATIC_RETURN:
            self.assertTrue(t.preserves_generation({'kind': t.RETAINED_KIND, 'role': role}, 'booted'))
        self.assertFalse(t.preserves_generation({'kind': t.RETAINED_KIND, 'role': 'vpn-egress'}, 'booted'))


class FencedRunnerTransactions(unittest.TestCase):
    """A booted runner candidate that fails its checks stops; dom0 selects the last accepted root, stopped."""
    role = 'air'
    tx = Transactions.tx
    save = PersistentDataTransactions.save

    def setUp(self):
        PersistentDataTransactions.setUp(self)
        self.request['image_profile'] = 'air-alpine-v1'
        self.save()

    def fenced(self):
        tx = self.tx(); tx.arm(); tx.step('stop'); tx.step('start')
        self.assertTrue((self.xen / 'auto' / 'air.cfg').is_symlink())
        tx.step('fail')
        return tx

    def test_fail_stops_the_candidate_and_removes_autostart(self):
        tx = self.fenced()
        self.assertEqual((tx.journal['stage'], tx.journal['fenced_side']), ('failed', 'new'))
        self.assertIsNone(self.backend.running)
        self.assertFalse((self.xen / 'auto' / 'air.cfg').exists() or (self.xen / 'auto' / 'air.cfg').is_symlink())
        self.assertIn('"selection":"fenced"', (self.xen / 'air.cfg').read_text())
        self.assertEqual(tx.journal['stage'] in t.TERMINAL and tx.journal['stage'] in t.FINISHED, True)

    def test_fail_selects_the_last_accepted_root_so_the_candidate_root_can_be_deleted(self):
        tx = self.fenced()
        self.assertEqual((self.xen / 'air.cfg').read_bytes(), tx.assignment_content('old'))
        self.assertEqual(t.assignment_report(tx)['vm_uuid'], self.request['old_uuid'])
        lv = self.backend.lv
        def deleted(path):
            if path == '/dev/vg0/new-os': raise t.Refused('logical volume is missing')
            return lv(path)
        self.backend.lv = deleted
        self.assertEqual(self.tx().recover(), 'failed')
        report = t.assignment_report(self.tx())
        self.assertEqual((report['vm_uuid'], report['runtime'], report['configuration_drift']),
                         (self.request['old_uuid'], 'stopped', False))

    def test_fence_stops_a_runner_of_any_generation(self):
        self.fenced()
        self.backend.running = 'old'  # Started by hand.
        self.assertEqual(self.tx().recover(), 'failed')
        self.assertIsNone(self.backend.running)
        self.assertEqual([c for c in self.backend.calls if c[0] == 'start'], [('start', 'new')])

    def test_boot_recovery_keeps_a_fenced_candidate_stopped(self):
        self.fenced()
        self.backend.running = 'new'  # Started by hand, or a crash before the stop.
        self.assertEqual(self.tx().recover(), 'failed')
        self.assertIsNone(self.backend.running)
        self.assertNotIn(('start', 'old'), self.backend.calls)
        self.tx().step('fail')  # Repeating the fence is harmless.
        self.assertIsNone(self.backend.running)

    def test_crash_after_recording_failed_still_fences_at_boot(self):
        tx = self.tx(); tx.arm(); tx.step('stop'); tx.step('start')
        self.backend.crash = 'stop'
        with self.assertRaises(InterruptedError): tx.step('fail')
        self.backend.crash = None; self.backend.running = 'new'
        self.assertEqual(self.tx().journal['stage'], 'failed')
        self.assertEqual(self.tx().recover(), 'failed')
        self.assertIsNone(self.backend.running)

    def test_graceful_stop_timeout_forces_the_fence(self):
        tx = self.tx(); tx.arm(); tx.step('stop'); tx.step('start')
        calls = []
        def stop(record, graceful):
            calls.append(graceful)
            if graceful: raise t.Refused('old guest did not stop cleanly; replacement refused')
            self.backend.running = None
        with patch.object(self.backend, 'stop', side_effect=stop): tx.step('fail')
        self.assertEqual(calls, [True, False])

    def test_fail_requires_a_booted_service_candidate(self):
        tx = self.tx(); tx.arm()
        with self.assertRaisesRegex(t.Refused, 'cannot skip'): tx.step('fail')
        tx.step('stop')
        with self.assertRaisesRegex(t.Refused, 'cannot skip'): tx.step('fail')
        self.assertEqual(self.backend.running, None)
        self.assertEqual(self.tx().journal['stage'], 'stopped')

    def test_fenced_assignment_reports_a_stopped_selection_without_drift(self):
        tx = self.fenced()
        report = t.assignment_report(tx)
        self.assertEqual((report['selection'], report['runtime'], report['autostart']), ('fenced', 'stopped', False))
        self.assertFalse(report['configuration_drift'] or report['autostart_drift'])
        with patch.object(t, 'current_assignment') as current:
            current.return_value.__enter__.return_value = tx
            with self.assertRaisesRegex(t.Refused, 'completed operation'):
                t.reconcile_assignment('air', 'running', self.backend)

    def test_corrupt_fence_state_is_refused(self):
        tx = self.fenced()
        journal = dict(tx.journal); journal.pop('fenced_side')
        t.store(self.work / 'journal.json', journal)
        with self.assertRaisesRegex(t.Refused, 'fence state'): self.tx()
        t.store(self.work / 'journal.json', dict(journal, stage='booted', fenced_side='new'))
        with self.assertRaisesRegex(t.Refused, 'fence state'): self.tx()

    def replacement(self, first):
        work = self.base / 'operations' / ('b' * 24); work.mkdir()
        data = self.request['retained_disks']
        old = first.assignment_content('old')
        new = (self.work / 'new.cfg').read_text().replace(self.request['new_uuid'], '33333333-3333-4333-8333-333333333333')
        new = new.replace('/dev/vg0/new-os', '/dev/vg0/next-os').replace('/mnt/dom0_data/new-', '/mnt/dom0_data/next-')
        (work / 'old.cfg').write_bytes(old); (work / 'new.cfg').write_text(new)
        request = dict(self.request, operation_id=work.name,
                       new_uuid='33333333-3333-4333-8333-333333333333',
                       new_disks={'/dev/vg0/next-os': {'uuid': 'next-os-identity', 'bytes': 4096}, **data},
                       new_artifacts={'/mnt/dom0_data/next-' + n: {'sha512': 'd' * 128, 'bytes': 4096} for n in ('kernel', 'initramfs')})
        (work / 'request.json').write_text(json.dumps(request))
        backend = Xen(request); backend.running = None
        return work, request, backend

    def test_replacement_of_a_fenced_generation_boots_only_the_new_root(self):
        first = self.fenced()
        work, request, backend = self.replacement(first)
        backend.running = 'old'
        with self.assertRaisesRegex(t.Refused, 'must stay stopped'):
            t.Transaction(work, backend, lambda: self.now).arm()
        backend.running = None
        tx = t.Transaction(work, backend, lambda: self.now); tx.arm()
        self.assertIs(tx.journal['old_fenced'], True)
        self.assertEqual(tx.journal['previous_assignment']['operation_id'], self.work.name)
        tx.step('stop'); tx.step('start')
        self.assertEqual((tx.journal['stage'], backend.running), ('booted', 'new'))
        self.assertNotIn(('start', 'old'), backend.calls)

    def test_preboot_recovery_over_a_fenced_generation_keeps_it_stopped(self):
        first = self.fenced()
        work, request, backend = self.replacement(first)
        tx = t.Transaction(work, backend, lambda: self.now); tx.arm(); tx.step('stop')
        self.assertEqual(t.Transaction(work, backend, lambda: self.now).recover(), 'failed')
        after = t.Transaction(work, backend, lambda: self.now)
        self.assertEqual((after.journal['stage'], after.journal['fenced_side'], backend.running), ('failed', 'old', None))
        self.assertNotIn(('start', 'old'), backend.calls)
        self.assertFalse((self.xen / 'auto' / 'air.cfg').is_symlink())
        self.assertEqual(t.assignment_report(after)['vm_uuid'], self.request['old_uuid'])

    def test_a_candidate_that_earlier_code_selected_returns_to_the_last_accepted_root(self):
        # Earlier code kept a failed candidate selected, and the next attempt replaced it.
        first = self.fenced()
        legacy = first.assignment_content('new')
        (self.xen / 'air.cfg').write_bytes(legacy)
        work = self.base / 'operations' / ('b' * 24); work.mkdir()
        new = (self.work / 'new.cfg').read_text().replace(self.request['new_uuid'], '33333333-3333-4333-8333-333333333333')
        new = new.replace('/dev/vg0/new-os', '/dev/vg0/next-os').replace('/mnt/dom0_data/new-', '/mnt/dom0_data/next-')
        (work / 'old.cfg').write_bytes(legacy); (work / 'new.cfg').write_text(new)
        request = dict(self.request, operation_id=work.name, old_uuid=self.request['new_uuid'],
                       new_uuid='33333333-3333-4333-8333-333333333333',
                       old_disks=self.request['new_disks'], old_artifacts=self.request['new_artifacts'],
                       new_disks={'/dev/vg0/next-os': {'uuid': 'next-os-identity', 'bytes': 4096}, **self.request['retained_disks']},
                       new_artifacts={'/mnt/dom0_data/next-' + n: {'sha512': 'd' * 128, 'bytes': 4096} for n in ('kernel', 'initramfs')})
        (work / 'request.json').write_text(json.dumps(request))
        backend = Xen(request); backend.running = None
        identities = {**self.request['old_disks'], **self.request['new_disks'], **request['new_disks']}
        backend.lv = lambda path: {**identities[path], 'device': backend.device(path)}
        with patch.object(t.Transaction, 'published', lambda tx: (tx, tx.fenced() or 'new')):
            second = t.Transaction(work, backend, lambda: self.now); second.arm()
        second.step('stop'); second.step('start'); second.step('fail')
        self.assertEqual((second.journal['old_fenced'], backend.running), (True, None))
        # The failed chain selects the old side of its first failure: the last accepted root.
        self.assertEqual((self.xen / 'air.cfg').read_bytes(), first.assignment_content('old'))
        report = t.assignment_report(t.Transaction(work, backend, lambda: self.now))
        self.assertEqual((report['vm_uuid'], report['operation_id'], report['configuration_drift']),
                         (self.request['old_uuid'], work.name, False))

    def test_a_failed_chain_refuses_a_predecessor_that_did_not_fail(self):
        first = self.fenced()
        work, request, backend = self.replacement(first)
        second = t.Transaction(work, backend, lambda: self.now); second.arm(); second.step('stop'); second.step('start')
        second.step('fail')
        journal = t.read(self.work / 'journal.json')
        t.store(self.work / 'journal.json', dict({k: v for k, v in journal.items() if k != 'fenced_side'}, stage='complete'))
        with self.assertRaisesRegex(t.Refused, 'predecessor that did not fail'):
            t.Transaction(work, backend, lambda: self.now).published()


class CreationTransactions(unittest.TestCase):
    """The first generation of ops on a box without one (doc/platform-updates.md#vm-creation)."""
    tx = Transactions.tx

    def setUp(self):
        Transactions.setUp(self)
        (self.xen / 'vpn-egress.cfg').unlink(); (self.work / 'old.cfg').unlink()
        data = {'uuid': 'new-1-identity', 'bytes': 50 * 1024**3}
        self.request.update(kind=t.RETAINED_KIND, role='ops', image_profile='ops-alpine-v1',
                            replacement_seconds=3600, recovery_seconds=300,
                            old_uuid=None, old_disks={}, old_artifacts={},
                            new_disks={'/dev/vg0/new-os': {'uuid': 'new-0-identity', 'bytes': 4096},
                                       '/dev/vg0/new-data': data},
                            retained_disks={'/dev/vg0/new-data': data})
        self.write_config([t.creation_link('boxa', 'ops', ['192.0.2.10'])])
        self.backend.running = None

    def write_config(self, vif):
        (self.work / 'new.cfg').write_text(
            'name = "ops"\ntype = "pvh"\nuuid = ' + repr(self.request['new_uuid']) +
            '\nkernel = "/mnt/dom0_data/new-kernel"\nramdisk = "/mnt/dom0_data/new-initramfs"\n' +
            "disk = ['phy:/dev/vg0/new-os,xvda,w', 'phy:/dev/vg0/new-data,xvdb,w']\nvif = " + repr(vif) + '\n')
        t.store(self.work / 'request.json', self.request)

    def checks(self):
        t.store(self.work / 'checks.json', {'checks': dict.fromkeys(t.required_checks(self.request), True)})

    def boot(self):
        tx = self.tx(); tx.arm(); tx.step('stop'); tx.step('start'); return tx

    def status(self):
        with patch.object(t.socket, 'gethostname', return_value='boxa-dom0'), \
                patch.object(t, 'operation_lock', return_value=nullcontext()):
            return t.assignment_status('ops', self.backend)

    def test_a_creation_boots_and_publishes_the_first_generation(self):
        tx = self.boot()
        self.assertEqual(self.backend.running, 'new')
        self.assertEqual([c for c in self.backend.calls if c[0] == 'stop'], [])
        self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        self.assertIsNone(tx.journal['previous_assignment'])
        self.assertEqual(os.readlink(self.xen / 'auto/ops.cfg'), '../ops.cfg')
        value = self.status()
        self.assertEqual((value['selection'], value['image'], value['runtime']), ('accepted', 'c' * 24, 'running'))
        self.assertFalse(value['configuration_drift']); self.assertFalse(value['autostart_drift'])

    def test_a_creation_refuses_a_box_with_a_role_definition_or_guest(self):
        (self.xen / 'ops.cfg').write_text('name = "ops"\n')
        with self.assertRaisesRegex(t.Refused, 'without a ops boot definition'): self.tx().arm()
        (self.xen / 'ops.cfg').unlink()
        self.backend.running = 'new'
        with self.assertRaisesRegex(t.Refused, 'without a running ops guest'): self.tx().arm()
        self.assertFalse((self.base / 'active/ops.json').exists())

    def test_a_creation_refuses_a_box_with_an_accepted_generation(self):
        tx = self.boot(); self.checks(); tx.step('tested'); tx.step('accept'); tx.step('complete')
        work = self.base / 'operations' / ('b' * 24); work.mkdir()
        (work / 'new.cfg').write_text((self.work / 'new.cfg').read_text().replace(self.request['new_uuid'],
                                      '33333333-3333-4333-8333-333333333333'))
        t.store(work / 'request.json', dict(self.request, operation_id=work.name,
                                            new_uuid='33333333-3333-4333-8333-333333333333'))
        (self.xen / 'auto/ops.cfg').unlink(); (self.xen / 'ops.cfg').unlink(); self.backend.running = None
        with self.assertRaisesRegex(t.Refused, 'without an accepted ops generation'):
            t.Transaction(work, self.backend, lambda: self.now).arm()

    def test_a_failure_before_boot_publishes_nothing_and_allows_a_new_creation(self):
        tx = self.tx(); tx.arm(); tx.step('stop')
        self.assertEqual(self.tx().recover(), 'failed')
        self.assertFalse((self.xen / 'ops.cfg').exists()); self.assertFalse((self.xen / 'auto/ops.cfg').is_symlink())
        self.assertIsNone(self.backend.running)
        self.assertIsNone(self.tx().published())
        self.assertEqual(self.status()['selection'], 'pending')
        work = self.base / 'operations' / ('b' * 24); work.mkdir()
        (work / 'new.cfg').write_text((self.work / 'new.cfg').read_text())
        t.store(work / 'request.json', dict(self.request, operation_id=work.name))
        t.Transaction(work, self.backend, lambda: self.now).arm()
        self.assertEqual(t.read(self.base / 'active/ops.json'), {'operation_id': work.name})

    def test_a_failed_candidate_is_stopped_and_unpublished(self):
        tx = self.boot()
        self.assertTrue((self.xen / 'ops.cfg').exists())
        self.tx().step('fail')
        self.assertIsNone(self.backend.running)
        self.assertFalse((self.xen / 'ops.cfg').exists()); self.assertFalse((self.xen / 'auto/ops.cfg').is_symlink())
        self.assertEqual(self.tx().recover(), 'failed')
        self.assertIn(('persist',), self.backend.calls)

    def test_a_booted_creation_is_kept_and_cannot_return(self):
        self.boot()
        self.assertEqual(self.tx().recover(), 'preserve-service-generation')
        self.assertEqual(self.backend.running, 'new')
        with self.assertRaisesRegex(t.Refused, 'cannot skip, repeat, or reverse'): self.tx().step('return')

    def test_a_creation_requires_ops_retained_data_autostart_and_its_nic(self):
        for change in ({'role': 'air', 'image_profile': 'air-alpine-v1'}, {'autostart': False},
                       {'old_disks': {'/dev/vg0/old-os': {'uuid': 'old-0-identity', 'bytes': 4096}}}):
            t.store(self.work / 'request.json', dict(self.request, **change))
            with self.subTest(change=change), self.assertRaises(t.Refused): self.tx()
        self.write_config(['bridge=br-ops,mac=02:00:00:00:00:10'])
        with self.assertRaisesRegex(t.Refused, 'invalid address'): self.tx().arm()
        self.write_config(['bridge=br-ops,mac=02:00:00:00:00:10,ip=192.0.2.10'])
        with self.assertRaisesRegex(t.Refused, 'NIC'): self.tx().arm()
