"""Router replacement in the common VM transaction: retained data and boot ownership."""
import copy
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_vm_update_transaction as common
t, REPO = common.t, common.REPO

CHECKS = ('boot', 'kernel_modules', 'identity', 'retained_state', 'firewall', 'forwarding', 'isolation',
          'dhcp_dns', 'wan', 'management', 'reboot')


class RouterTransactions(unittest.TestCase):
    tx = common.Transactions.tx

    def setUp(self):
        common.Transactions.setUp(self)
        renamed = self.base.with_name('klokast-vm-updates'); self.base.rename(renamed)
        self.base = renamed; self.work = self.base/'operations'/self.work.name; t.BASE = self.base
        # The first operation of this fixture makes the first common assignment.
        # assign() completes it; the tests replace that assignment.
        self.request.update(kind=t.RETAINED_KIND, role='router', image_profile=t.ROUTER_PROFILE,
                            replacement_seconds=3600, recovery_seconds=300, router_source=None,
                            router_state={'kind':'klokast.router-retained-state.v1', 'box':'boxa',
                                'filesystem_uuid':'12345678-1234-1234-1234-123456789abc',
                                'accounts':{'dnsmasq_uid':100,'dnsmasq_gid':101,'tailscale_gid':102}})
        self.request['old_disks'].pop('/dev/vg0/old-data')
        self.request['new_disks']['/dev/vg0/new-data']['bytes'] = 1024**3
        self.request['old_disks']['/dev/vg0/new-data'] = self.request['new_disks']['/dev/vg0/new-data']
        self.request['retained_disks'] = {'/dev/vg0/new-data':self.request['new_disks']['/dev/vg0/new-data']}
        for side in ('old','new'):
            cfg, _ = t.configuration((self.work/(side+'.cfg')).read_text(), 'vpn-egress', self.request[side+'_uuid'])
            cfg.update(name='router', vif=['bridge=br-wan,mac=02:00:00:00:00:01', 'bridge=br-bak,mac=02:00:00:00:00:02'])
            if side == 'new': cfg['vif'].append(t.control_link('boxa'))
            if side == 'old': cfg['disk'] = [cfg['disk'][0], 'phy:/dev/vg0/new-data,xvdb,w']
            self.config(side, cfg)
        (self.xen/'vpn-egress.cfg').unlink(); (self.xen/'router.cfg').write_bytes((self.work/'old.cfg').read_bytes())
        self.save()
        p=patch.object(t.socket,'gethostname',return_value='boxa-dom0');p.start();self.addCleanup(p.stop)

    def config(self, side, cfg):
        content='\n'.join(k+' = '+repr(v) for k,v in cfg.items())+'\n'
        (self.work/(side+'.cfg')).write_text(content)

    def save(self): t.store(self.work/'request.json',self.request)

    def ready(self):
        t.store(self.work/'router-state-ready.json', {
            'contract':self.request['router_state'],'operation_id':self.work.name,'ready':True})

    def owner(self):
        with patch.object(t,'operation_lock',return_value=nullcontext()):
            return t.router_owner(self.backend)

    def assign(self):
        """Complete the first assignment, then prepare a replacement that reattaches its data."""
        with patch.object(t, 'require_router_assignment'):
            tx=self.tx();tx.arm()
        tx.step('stop');self.ready();tx.step('start')
        t.store(self.work/'checks.json',{'checks':dict.fromkeys(CHECKS,True)})
        tx.step('tested');tx.step('accept');tx.step('complete')
        self.previous=copy.deepcopy(self.request); old=tx.assignment_content('new')
        self.first=self.work.name
        self.work=self.base/'operations'/('b'*24);self.work.mkdir()
        self.request.update(operation_id=self.work.name,router_source=None,old_uuid=self.previous['new_uuid'],
            new_uuid='33333333-3333-4333-8333-333333333333',old_disks=self.previous['new_disks'],
            old_artifacts=self.previous['new_artifacts'],new_disks={
                '/dev/vg0/next-os':{'uuid':'next-root-identity','bytes':4096},
                '/dev/vg0/new-data':self.previous['new_disks']['/dev/vg0/new-data']})
        (self.work/'old.cfg').write_bytes(old)
        cfg,_=t.configuration(old.decode(),'router',self.request['old_uuid'])
        cfg.update(uuid=self.request['new_uuid'],disk=['phy:/dev/vg0/next-os,xvda,w','phy:/dev/vg0/new-data,xvdb,w'])
        self.config('new',cfg);self.save();self.backend.running='old'

    def test_legacy_migration_and_unassigned_router_are_refused(self):
        t.store(self.work/'request.json',dict(self.request,router_source={'assignment_sha512':'a'*128,'generation_sha512':'b'*128}))
        with self.assertRaisesRegex(t.Refused,'legacy router is retired'):self.tx().arm()
        self.save()
        with self.assertRaisesRegex(t.Refused,'prior common assignment'):self.tx().arm()
        self.assertEqual(self.owner(),{'owner':'none','managed':False})
        self.assertEqual(self.backend.calls,[])
        self.assign();(self.base/'active/router.json').unlink();calls=list(self.backend.calls)
        with self.assertRaisesRegex(t.Refused,'prior common assignment'):self.tx().arm()
        self.assertEqual(self.backend.calls,calls)

    def test_replacement_reuses_data_and_keeps_logical_identity_contract(self):
        self.assign()
        tx=self.tx();tx.arm();tx.step('stop');self.ready();tx.step('start')
        self.assertEqual(tx.request['retained_disks'],self.previous['retained_disks'])
        self.assertEqual(tx.request['router_state'],self.previous['router_state'])
        self.assertEqual(self.owner()['operation_id'],'b'*24)
        self.assertEqual(self.owner()['selection'],'new')

    def interrupted(self, stage):
        self.assign()
        tx=self.tx();tx.arm()
        if stage=='stopping':
            self.backend.crash='stop'
            with self.assertRaises(InterruptedError):tx.step('stop')
            self.backend.crash=None
        elif stage=='stopped':tx.step('stop')
        self.tx().recover()
        self.assertEqual(self.backend.running,'old')
        self.assertEqual(self.owner()['owner'],'common-vm')
        self.assertEqual(self.owner()['selection'],'old')

    def test_interruption_after_arm_recovers_the_old_root(self): self.interrupted('armed')
    def test_interruption_during_stop_recovers_the_old_root(self): self.interrupted('stopping')
    def test_interruption_after_stop_recovers_the_old_root(self): self.interrupted('stopped')

    def test_lost_start_reply_and_dom0_reboot_never_restart_the_old_root(self):
        self.assign()
        tx=self.tx();tx.arm();tx.step('stop');self.ready();self.backend.crash='start'
        with self.assertRaises(InterruptedError):tx.step('start')
        self.assertEqual(self.tx().journal['stage'],'starting')
        self.backend.crash=None;self.backend.running=None
        self.tx().recover()
        self.assertEqual(self.owner()['selection'],'new');self.assertTrue(self.owner()['boot_ready'])
        self.assertNotIn(('start','old'),self.backend.calls)
        self.tx().step('start');self.assertEqual(self.backend.running,'new')

    def test_missing_data_disk_after_start_fences_instead_of_using_old(self):
        self.assign()
        tx=self.tx();tx.arm();tx.step('stop');self.ready();tx.step('start')
        actual=self.backend.lv
        def missing(path):
            if path.endswith('new-data'):raise t.Refused('data disk disappeared')
            return actual(path)
        with patch.object(self.backend,'lv',side_effect=missing),self.assertRaisesRegex(t.Refused,'disappeared'):
            self.tx().recover()
        self.assertNotIn(('start','old'),self.backend.calls)

    def test_another_guest_cannot_attach_data_during_replacement(self):
        self.assign()
        records=self.backend.inventory()+[{'domid':8,'config':{'c_info':{'name':'foreign','uuid':'foreign'},
                 'disks':[{'pdev_path':'/dev/vg0/new-data','vdev':'xvdb','readwrite':1}]}}]
        with patch.object(self.backend,'inventory',return_value=records),self.assertRaisesRegex(t.Refused,'another Xen guest'):
            self.tx().arm()
        self.assertEqual(t.read(self.base/'active/router.json')['operation_id'],self.first)

    def test_router_refuses_another_profile_and_another_controller_link(self):
        self.assign()
        self.request['image_profile']='vpn-egress-alpine-v1';self.save()
        with self.assertRaisesRegex(t.Refused,'profile'):self.tx()
        self.request['image_profile']=t.ROUTER_PROFILE
        cfg,_=t.configuration((self.work/'new.cfg').read_text(),'router',self.request['new_uuid'])
        cfg['vif'][-1]='bridge=br-ops,mac=02:00:00:00:00:03';self.config('new',cfg)
        self.save()
        with self.assertRaisesRegex(t.Refused,'router candidate NICs differ'):self.tx().arm()

    def test_corrupt_pointer_fails_closed_and_unassigned_router_is_not_fenced(self):
        (self.xen/'auto/router.cfg').symlink_to('../router.cfg')
        t.fence_autostart();self.assertTrue((self.xen/'auto/router.cfg').is_symlink())
        t.store(self.base/'active/router.json',{})
        with self.assertRaisesRegex(t.Refused,'pointer'):self.owner()
        t.fence_autostart();self.assertFalse((self.xen/'auto/router.cfg').exists())


if __name__=='__main__':unittest.main()
