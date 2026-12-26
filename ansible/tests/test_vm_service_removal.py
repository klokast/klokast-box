"""The removal of a runner VM deletes only the disks and records of that runner."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for directory in ('ansible/lib', 'ansible/roles/vm-update-recovery/files', 'ansible/roles/vm-service-update/files'):
    sys.path.insert(0, str(ROOT / directory))
import vm_service_removal as removal  # noqa: E402

OP, OTHER = 'a' * 24, 'b' * 24
ROOT_LV, DATA_LV, FOREIGN = '/dev/vg0/vmupd_air-x_root', '/dev/vg0/vmupd_air-x_data', '/dev/vg0/vmupd_air_root'


class Removal(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.base, self.xen = Path(temporary.name) / 'updates', Path(temporary.name) / 'xen'
        for path in (self.base / 'operations', self.base / 'active', self.xen / 'auto', self.base / 'retirement-air-x'):
            path.mkdir(parents=True)
        for path in (self.xen / 'air-x.cfg', self.xen / 'auto/air-x.cfg', self.base / 'active/air-x.json',
                     self.xen / 'air.cfg', self.base / 'active/air.json'):
            path.write_text('x')
        self.record(OP, 'air-x', 'new', {ROOT_LV: {'uuid': 'r'}, DATA_LV: {'uuid': 'd'}})
        self.record(OTHER, 'air', 'other', {FOREIGN: {'uuid': 'f'}})
        self.volumes = {ROOT_LV: 'r', DATA_LV: 'd', FOREIGN: 'f'}
        self.guests, self.events = [self.guest('air-x', 'new'), self.guest('air', 'other')], []
        self.stuck = False
        case = self

        class Native:
            def inventory(self): return list(case.guests)
            def persist(self): case.events.append('persist')
            def lv(self, path): return {'uuid': case.volumes[path]}
            def stop(self, guest, clean):
                if clean and case.stuck: raise removal.t.Refused('the guest did not shut down')
                case.events.append(('stop', guest['config']['c_info']['name'], clean)); case.guests.remove(guest)

        def run(argv):
            if argv[0] == 'lvremove':
                self.assertEqual([g['config']['c_info']['name'] for g in self.guests], ['air'])
                self.events.append(('lvremove', argv[-1])); self.volumes.pop(argv[-1])
            return SimpleNamespace(stdout='\n'.join(self.volumes))
        self.engine = SimpleNamespace(read=lambda path: json.loads(path.read_text()), run=run,
                                      release_slots=lambda work: self.events.append('slots'))
        for target, name, value in ((removal.t, 'BASE', self.base), (removal.t, 'XEN', self.xen), (removal.t, 'Native', Native),
                                    (removal.vm_service_retirement, 'adapter', lambda engine: engine),
                                    (removal.ops_retirement, 'no_references', lambda adapter, item: None)):
            p = patch.object(target, name, value); p.start(); self.addCleanup(p.stop)

    def guest(self, name, uuid):
        return {'config': {'c_info': {'name': name, 'uuid': uuid}}}

    def record(self, operation, role, uuid, disks):
        work = self.base / 'operations' / operation; work.mkdir()
        (work / 'service.json').write_text(json.dumps({'box': 'boxa', 'role': role, 'operation_id': operation, 'old_uuid': None,
                                                       'new_uuid': uuid, 'new_disks': disks, 'old_disks': {}}))

    def test_it_deletes_the_guest_the_disks_and_the_records_and_keeps_the_other_runner(self):
        result = removal.remove(self.engine, 'boxa', 'air-x')
        self.assertEqual((result['state'], result['removed_disks'], result['forced_stop']), ('removed', [DATA_LV, ROOT_LV], []))
        self.assertLess(self.events.index('persist'), self.events.index(('stop', 'air-x', True)))
        self.assertEqual(self.volumes, {FOREIGN: 'f'})
        self.assertEqual([p.name for p in (self.base / 'operations').iterdir()], [OTHER])
        self.assertEqual(sorted(p.name for p in self.xen.rglob('*.cfg')), ['air.cfg'])
        self.assertEqual(sorted(p.name for p in (self.base / 'active').iterdir()), ['air.json'])
        self.assertFalse((self.base / 'retirement-air-x').exists())
        # A second run finds nothing.
        self.assertEqual(removal.remove(self.engine, 'boxa', 'air-x')['state'], 'absent')

    def test_an_interrupted_removal_continues(self):
        run = self.engine.run
        def interrupted(argv):
            if argv[0] == 'lvremove' and argv[-1] == ROOT_LV: raise RuntimeError('lvremove: native text')
            return run(argv)
        self.engine.run = interrupted
        with self.assertRaisesRegex(RuntimeError, 'native text'): removal.remove(self.engine, 'boxa', 'air-x')
        self.engine.run = run
        self.assertEqual(removal.remove(self.engine, 'boxa', 'air-x')['removed_disks'], [ROOT_LV])

    def test_a_guest_that_does_not_shut_down_is_stopped_by_force(self):
        self.stuck = True
        self.assertEqual(removal.remove(self.engine, 'boxa', 'air-x')['forced_stop'], ['air-x'])

    def test_an_unknown_guest_a_shared_disk_or_a_replaced_disk_is_refused(self):
        self.guests[0] = self.guest('air-x', 'foreign')
        with self.assertRaisesRegex(RuntimeError, 'nothing was removed'): removal.remove(self.engine, 'boxa', 'air-x')
        self.assertTrue((self.xen / 'air-x.cfg').exists())
        self.guests[0] = self.guest('air-x', 'new'); self.volumes[DATA_LV] = 'another'
        with self.assertRaisesRegex(RuntimeError, 'was replaced after its record'): removal.remove(self.engine, 'boxa', 'air-x')
        self.record('c' * 24, 'router', 'z', {DATA_LV: {'uuid': 'd'}})
        with self.assertRaisesRegex(RuntimeError, 'another VM records a disk of air-x'): removal.remove(self.engine, 'boxa', 'air-x')
        with self.assertRaisesRegex(RuntimeError, 'only a runner'): removal.remove(self.engine, 'boxa', 'router')


if __name__ == '__main__':
    unittest.main()
