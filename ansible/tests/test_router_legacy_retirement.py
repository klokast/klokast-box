"""The common recovery removes the legacy router chain before its data, in a fixed order."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest

import yaml

ROLE = Path(__file__).resolve().parents[1] / 'roles/vm-update-recovery/tasks'
STORES = ['klokast-router-templates', 'klokast-router-copy-tests', 'klokast-router-compatibility',
          'klokast-router-candidate-tests', 'klokast-router-native-tests', 'klokast-router-updates']
COMMON = ['usr/local/sbin/vm-update-transaction', 'usr/local/sbin/vm_update_engine.py',
          'usr/local/sbin/vm_update_native.py', 'etc/init.d/klokast-vm-update-recovery',
          'etc/conf.d/xendomains', 'etc/runlevels/default/klokast-vm-update-recovery']


class LegacyRouterRetirement(unittest.TestCase):
    def setUp(self):
        self.tasks = yaml.safe_load((ROLE / 'main.yml').read_text())
        self.names = [task['name'] for task in self.tasks]

    def test_data_goes_only_after_the_archive_holds_the_common_chain_without_the_legacy_chain(self):
        order = [self.names.index(name) for name in (
            'Install the transaction engine and native operations',
            'Retire the legacy router boot chain',
            'Persist recovery configuration without including persistent data',
            'Verify the persisted recovery boot chain and data exclusion',
            'Remove the retired legacy router data')]
        self.assertEqual(order, sorted(order))
        self.assertEqual(order[-1], len(self.tasks) - 1)
        data = self.tasks[order[-1]]
        self.assertEqual(data['ansible.builtin.include_tasks'], 'retire-router-legacy-data.yml')
        self.assertEqual(data['vars']['router_legacy_stores'], STORES)

    def test_retirement_refuses_a_recorded_legacy_operation_or_an_unconverted_router(self):
        tasks = yaml.safe_load((ROLE / 'retire-router-legacy.yml').read_text())
        records = next(t for t in tasks if 'ansible.builtin.stat' in t)
        self.assertEqual(records['loop'], ['pending.json', 'cold-test.json', 'installation.json', 'accepted.json'])
        refusal = next(t for t in tasks if 'ansible.builtin.assert' in t)
        self.assertLess(tasks.index(refusal), min(i for i, t in enumerate(tasks) if 'ansible.builtin.file' in t))
        self.assertIn('(router_legacy_owner.stdout | from_json).managed is sameas true',
                      ' '.join(refusal['ansible.builtin.assert']['that']))
        data = yaml.safe_load((ROLE / 'retire-router-legacy-data.yml').read_text())
        pending = next(t for t in data if 'ansible.builtin.stat' in t)
        self.assertEqual(pending['ansible.builtin.stat']['path'], '/mnt/dom0_data/klokast-dom0-updates/pending.json')
        removal = data[-1]
        self.assertEqual(removal['ansible.builtin.file'], {'path': '/mnt/dom0_data/{{ item }}', 'state': 'absent'})
        check = data[-2]['ansible.builtin.command']['argv'][2]
        for command in ('xl list -l', 'losetup -a', '/proc/mounts', '/etc/xen', '/etc/conf.d/xendomains'):
            self.assertIn(command, check)

    def test_uplink_migration_records_go_only_below_the_ops_record_store(self):
        task = self.tasks[self.names.index('Remove the records of the retired controller uplink migration')]
        self.assertEqual(task['ansible.builtin.file'],
                         {'path': '/mnt/dom0_data/klokast-infrastructure/ops/{{ item }}', 'state': 'absent'})
        self.assertEqual(task['loop'], ['network.json', 'router-network.json', 'network-tools'])

    @unittest.skipUnless(shutil.which('awk'), 'requires awk')
    def test_archive_check_refuses_each_legacy_entry(self):
        script = self.tasks[self.names.index('Verify the persisted recovery boot chain and data exclusion')]
        program = re.search(r"awk '\n(.*?)\n'", script['ansible.builtin.shell'], re.S).group(1)
        def check(entries):
            return subprocess.run(['awk', program], input=''.join('./' + e + '\n' for e in entries),
                                  capture_output=True, text=True)
        self.assertEqual(check(COMMON).returncode, 0)
        for legacy in ('usr/local/sbin/router-update-transaction', 'usr/local/lib/klokast/router-updates/',
                       'usr/local/lib/klokast/router-updates/current.json',
                       'etc/init.d/klokast-router-update-recovery',
                       'etc/runlevels/default/klokast-router-update-recovery'):
            with self.subTest(legacy=legacy):
                result = check(COMMON + [legacy])
                self.assertEqual(result.returncode, 1)
                self.assertIn('legacy router chain: ' + legacy, result.stderr)


if __name__ == '__main__':
    unittest.main()
