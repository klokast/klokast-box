"""The legacy VM retirement removes only inspected, unreferenced, exclusive storage."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('legacy_vm_retirement', REPO / 'ansible/lib/legacy_vm_retirement.py')
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class Dom0:
    """A fake dom0: temporary paths, an LV table and the commands that read or change it."""

    def __init__(self, root, running=(), lvs=None):
        self.root = root
        self.running = list(running)
        self.lvs = dict(lvs or {})
        self.commands = []
        for name in ('xen/auto', 'data/xen_images', 'app-vms', 'data/tmp/klokast/debian-app-vm-images',
                     'data/klokast-vm-updates'):
            (root / name).mkdir(parents=True, exist_ok=True)
        (root / 'mounts').write_text('/dev/sda1 /media/sda1 vfat ro 0 0\n')

    def patches(self):
        root = self.root
        values = dict(XEN=root / 'xen', DATA=root / 'data', IMAGES=root / 'data/xen_images', MARKERS=root / 'app-vms',
                      DEBIAN_IMAGES=root / 'data/tmp/klokast/debian-app-vm-images',
                      LOCK=root / 'data/klokast-vm-updates/transaction.lock', MOUNTS=root / 'mounts')
        return [patch.object(MOD, key, value) for key, value in values.items()] + [patch.object(MOD, 'run', self.run)]

    def run(self, *argv):
        self.commands.append(argv)
        if argv[0] == 'xl':
            return 'Name ID Mem VCPUs State Time(s)\nDomain-0 0 2048 4 r----- 1.0\n' + ''.join(
                name + ' 1 512 1 -b---- 1.0\n' for name in self.running)
        if argv[0] == 'lvs':
            return json.dumps({'report': [{'lv': [dict(lv_name=path.rsplit('/', 1)[1], lv_path=path, **value)
                                                  for path, value in self.lvs.items()]}]})
        if argv[0] == 'losetup':
            return ''
        if argv[0] == 'lvremove':
            del self.lvs[argv[-1]]
        return ''


def volume(uuid, attr='-wi-a-----', origin=''):
    return {'lv_uuid': uuid, 'lv_attr': attr, 'origin': origin}


class RetirementTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def dom0(self, **kwargs):
        dom0 = Dom0(self.root, **kwargs)
        for item in dom0.patches():
            item.start()
            self.addCleanup(item.stop)
        return dom0

    def torrent(self, **kwargs):
        dom0 = self.dom0(lvs={'/dev/vg0/lv_torrent_torrent': volume('TORRENT'),
                              '/dev/vg0/vmupd_dmz_root': volume('DMZ')}, **kwargs)
        images = self.root / 'data/xen_images'
        (self.root / 'xen/torrent.cfg').write_text(
            '# Installer-stage comment\nname = "torrent"\n'
            'kernel = "' + str(images / 'torrent-kernel') + '"\nramdisk = "' + str(images / 'torrent-initramfs') + '"\n'
            "disk = [\n    'phy:/dev/vg0/lv_torrent_torrent,xvda,w'\n]\n")
        (self.root / 'xen/dmz.cfg').write_text("name = 'dmz'\ndisk = ['phy:/dev/vg0/vmupd_dmz_root,xvda,w']\n")
        (self.root / 'xen/auto/dmz.cfg').unlink(missing_ok=True)
        (self.root / 'xen/auto/dmz.cfg').symlink_to('../dmz.cfg')
        for name in ('torrent-kernel', 'torrent-initramfs'):
            (images / name).write_bytes(b'boot')
        (self.root / 'app-vms/torrent.json').write_text('{}')
        return dom0

    def test_an_app_vm_plan_names_its_exclusive_storage_and_apply_requires_it(self):
        dom0 = self.torrent()
        proposal, before = MOD.plan('torrent', 'torrent')
        self.assertEqual(proposal['disk'], {'path': '/dev/vg0/lv_torrent_torrent', 'lv_uuid': 'TORRENT'})
        self.assertEqual(len(proposal['config_sha512']), 128)
        self.assertEqual(sorted(Path(p).name for p in proposal['files']),
                         ['torrent-initramfs', 'torrent-kernel', 'torrent.json'])
        for uuid, checksum in (('OTHER', proposal['config_sha512']), ('TORRENT', 'f' * 128)):
            with self.subTest(uuid=uuid), self.assertRaises(MOD.Refused):
                MOD.apply({'lv_uuid': uuid, 'config_sha512': checksum}, proposal, before)
        self.assertNotIn('lvremove', [argv[0] for argv in dom0.commands])
        MOD.apply({'lv_uuid': 'TORRENT', 'config_sha512': proposal['config_sha512']}, proposal, before)
        self.assertEqual([argv[0] for argv in dom0.commands if argv[0].startswith('lv') and argv[0] != 'lvs'],
                         ['lvchange', 'lvremove'])
        self.assertEqual(list(dom0.lvs), ['/dev/vg0/vmupd_dmz_root'])
        self.assertFalse((self.root / 'xen/torrent.cfg').exists())
        self.assertFalse((self.root / 'app-vms/torrent.json').exists())
        self.assertTrue((self.root / 'xen/dmz.cfg').exists())

    def test_running_open_snapshotted_or_shared_disks_are_refused(self):
        cases = {
            'running': lambda dom0: dom0.running.append('torrent'),
            'open': lambda dom0: dom0.lvs['/dev/vg0/lv_torrent_torrent'].update(lv_attr='-wi-ao----'),
            'snapshot': lambda dom0: dom0.lvs.update({'/dev/vg0/saved': volume('S', 'swi-a-s---', 'lv_torrent_torrent')}),
            'shared': lambda dom0: (self.root / 'xen/other.cfg').write_text(
                "name = 'other'\ndisk = ['phy:/dev/vg0/lv_torrent_torrent,xvdb,w']\n"),
            'executable': lambda dom0: (self.root / 'xen/other.cfg').write_text("name = 'other'\nimport os\n"),
        }
        for case, change in cases.items():
            with self.subTest(case=case):
                (self.root / 'xen/other.cfg').unlink(missing_ok=True)
                dom0 = self.torrent()
                change(dom0)
                with self.assertRaises(MOD.Refused):
                    MOD.plan('torrent', 'torrent')

    def test_an_app_vm_disk_without_its_configuration_is_refused(self):
        self.dom0(lvs={'/dev/vg0/lv_torrent_torrent': volume('TORRENT')})
        with self.assertRaisesRegex(MOD.Refused, 'exists without its configuration'):
            MOD.plan('torrent', 'torrent')

    def test_the_template_has_no_configuration_and_removes_its_installer_inputs(self):
        dom0 = self.dom0(lvs={'/dev/vg0/lv_podman_template': volume('TEMPLATE')})
        images = self.root / 'data/xen_images'
        for name in (MOD.TEMPLATE_ISO, MOD.TEMPLATE_ISO + '.sha512', 'vmlinuz-virt', 'initramfs-virt', 'modloop-virt'):
            (images / name).write_bytes(b'input')
        (images / MOD.TEMPLATE_LINK).symlink_to(images / MOD.TEMPLATE_ISO)
        (images / MOD.TEMPLATE_PACKAGES / 'x86_64').mkdir(parents=True)
        (images / MOD.TEMPLATE_PACKAGES / 'x86_64/APKINDEX.tar.gz').write_bytes(b'index')
        (images / 'torrent-kernel').write_bytes(b'other')
        proposal, before = MOD.plan('podman', 'template')
        self.assertIsNone(proposal['config'])
        self.assertEqual(len(proposal['files']), 7)
        MOD.apply({'lv_uuid': 'TEMPLATE', 'config_sha512': ''}, proposal, before)
        self.assertEqual(sorted(path.name for path in images.iterdir()), ['torrent-kernel'])
        self.assertEqual(dom0.lvs, {})

    def test_a_template_input_that_a_guest_or_a_loop_device_uses_is_refused(self):
        dom0 = self.dom0(lvs={'/dev/vg0/lv_podman_template': volume('TEMPLATE')})
        images = self.root / 'data/xen_images'
        (images / 'vmlinuz-virt').write_bytes(b'kernel')
        (self.root / 'xen/old.cfg').write_text("name = 'old'\nkernel = '" + str(images / 'vmlinuz-virt') + "'\n")
        with self.assertRaisesRegex(MOD.Refused, 'refers to'):
            MOD.plan('podman', 'template')
        (self.root / 'xen/old.cfg').unlink()
        (images / 'modloop-virt').write_bytes(b'modules')
        with patch.object(dom0, 'run', side_effect=lambda *argv: '/dev/loop0: [0001]:2 (' + str(images / 'modloop-virt') + ')'
                          if argv[0] == 'losetup' else Dom0.run(dom0, *argv)), \
                patch.object(MOD, 'run', side_effect=lambda *argv: dom0.run(*argv)):
            with self.assertRaisesRegex(MOD.Refused, 'loop device'):
                MOD.plan('podman', 'template')

    def test_the_playbook_requires_the_owner_an_inactive_application_and_persists(self):
        plays = yaml.safe_load((REPO / 'ansible/playbooks/75-legacy-vm-retirement.yml').read_text())
        names = [task['name'] for task in plays[0]['pre_tasks'] + plays[0]['tasks']]
        self.assertEqual(names[0], 'Require the owner of the box')
        self.assertIn('--require-box', plays[0]['pre_tasks'][0]['ansible.builtin.command']['argv'])
        checks = plays[0]['pre_tasks'][3]['ansible.builtin.assert']['that']
        self.assertTrue(any('enabled' in check and 'legacy_vm_app' in check for check in checks))
        persist = next(task for task in plays[0]['tasks'] if 'include_tasks' in str(task))
        self.assertEqual(persist['ansible.builtin.include_tasks']['file'], 'tasks/dom0-persist.yml')
        self.assertEqual(persist['when'], 'legacy_vm_apply and not ansible_check_mode')


if __name__ == '__main__':
    unittest.main()
