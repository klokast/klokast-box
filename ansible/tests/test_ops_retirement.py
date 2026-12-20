"""Persistence and reference checks that a VM root retirement uses on dom0."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import tempfile
import ops_retirement as retirement


class CommitTests(unittest.TestCase):
    def test_metadata_commit_opens_and_closes_a_write_window_on_read_only_boot_media(self):
        device, target = '/dev/nvme0n1p1', '/media/nvme0n1p1'
        for options, fails in (('ro,relatime', False), ('rw,relatime', False), ('ro,relatime', True)):
            calls = []
            def run(argv):
                calls.append(argv)
                if fails and argv[0] == 'lbu': raise RuntimeError('commit failed')
            files = {'/etc/lbu/lbu.conf': 'LBU_MEDIA=nvme\nLBU_BACKUPDIR=' + target + '\n',
                     '/proc/mounts': 'tmpfs / tmpfs rw 0 0\n' + device + ' ' + target + ' vfat ' + options + ' 0 0\n'}
            with self.subTest(options=options, fails=fails), \
                    patch.object(Path, 'read_text', lambda path, *a, **k: files[str(path)]):
                if fails:
                    with self.assertRaisesRegex(RuntimeError, 'commit failed'): retirement.commit(SimpleNamespace(run=run))
                else:
                    retirement.commit(SimpleNamespace(run=run))
                window = options.startswith('ro')
                self.assertEqual(calls, ([['mount', '-o', 'remount,rw', device, target]] if window else []) +
                                 [['lbu', 'commit', '-d']] +
                                 ([['mount', '-o', 'remount,ro', device, target]] if window else []))


class PersistTests(unittest.TestCase):
    def test_errors_name_each_unrelated_lbu_change(self):
        lvm = 'U  etc/lvm/backup/vg0'
        for statuses, message in (
                ([lvm + '\nU  usr/local/sbin/vm-update-transaction\nA  etc/foo'],
                 'unrelated dom0 changes prevent LVM metadata persistence; '
                 'lbu status: U  usr/local/sbin/vm-update-transaction; A  etc/foo$'),
                ([lvm, 'U  etc/hosts'], 'changed during retirement persistence; lbu status: U  etc/hosts$')):
            outputs = iter(statuses)
            def run(argv):
                return SimpleNamespace(stdout=next(outputs) if argv == ['lbu', 'status'] else '')
            with self.subTest(statuses=statuses), patch.object(retirement, 'commit'), \
                    self.assertRaisesRegex(RuntimeError, message):
                retirement.persist(SimpleNamespace(run=run))


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        root = Path(temporary.name); (root / 'xen').mkdir(); (root / 'work').mkdir()
        self.f = SimpleNamespace(root=root)
        # The dom0 helpers that a retirement step passes; see vm_service_retirement.py.
        self.m = SimpleNamespace(run=None, same_device=lambda a, b: a == b, XEN=root / 'xen',
                                 safe_file=lambda path, limit: None, MIB=1024**2)
        self.state = {'root_lv': '/dev/vg0/lv_ops', 'work': str(root / 'work')}

    def test_live_guest_disk_and_boot_references_refuse(self):
        for guest in ({'config': {'disks': [{'pdev_path': self.state['root_lv']}]}},
                      {'config': {'kernel': self.state['work'] + '/kernel'}}):
            with self.subTest(guest=guest), patch.object(self.m, 'run', return_value=SimpleNamespace(stdout=json.dumps([{'domid': 0}, guest]))):
                with self.assertRaisesRegex(RuntimeError, 'live guest'):
                    retirement.no_references(self.m, self.state)

    def test_an_installed_configuration_refuses_only_the_exact_volume(self):
        # The current controller uses /dev/vg0/lv_ops_data; the old root is /dev/vg0/lv_ops.
        disk, config = self.state['root_lv'], self.m.XEN / 'ops.cfg'
        with patch.object(self.m, 'run', return_value=SimpleNamespace(stdout='[{"domid":0}]')):
            config.write_text("disk = ['phy:/dev/vg0/vmupd_ops_root,xvda,w', 'phy:" + disk + "_data,xvdb,w']\n")
            retirement.no_references(self.m, self.state)
            for line in ("disk = ['phy:" + disk + ",xvda,w']\n", "disk = ['" + disk + "']\n", "root = " + disk + "\n"):
                config.write_text(line)
                with self.subTest(line=line), self.assertRaisesRegex(RuntimeError, 'installed Xen configuration'):
                    retirement.no_references(self.m, self.state)

    def test_loop_reference_refuses(self):
        backing = self.f.root / 'backing_file'; backing.write_text(self.state['work'] + '/kernel')
        original = Path.glob
        def glob(path, pattern):
            return iter([backing]) if str(path) == '/sys/block' else original(path, pattern)
        with patch.object(self.m, 'run', return_value=SimpleNamespace(stdout='[{"domid":0}]')), patch.object(Path, 'glob', glob):
            with self.assertRaisesRegex(RuntimeError, 'loop device'):
                retirement.no_references(self.m, self.state)

    def test_mounted_filesystem_refuses(self):
        import os
        original_exists, original_stat, original_read = Path.exists, Path.stat, Path.read_text
        disk = self.state['root_lv']
        def exists(path): return True if str(path) == disk else original_exists(path)
        def stat(path, *args, **kwargs):
            return SimpleNamespace(st_rdev=os.makedev(253, 42)) if str(path) == disk else original_stat(path, *args, **kwargs)
        def read(path, *args, **kwargs):
            return '1 0 253:42 / /mounted rw - ext4 /dev/alias rw' if str(path) == '/proc/self/mountinfo' else original_read(path, *args, **kwargs)
        with patch.object(self.m, 'run', return_value=SimpleNamespace(stdout='[{"domid":0}]')), \
                patch.object(Path, 'exists', exists), patch.object(Path, 'stat', stat), patch.object(Path, 'read_text', read):
            with self.assertRaisesRegex(RuntimeError, 'mounted filesystem'):
                retirement.no_references(self.m, self.state)


if __name__ == '__main__': unittest.main()
