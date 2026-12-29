"""The fixed dom0 driver of the appliances and the connector VMs."""
import ast
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

FILES=Path(__file__).resolve().parents[1]/'roles/appliance/files'
sys.path.insert(0,str(FILES))
sys.path.insert(0,str(FILES.parents[2]/'lib'))


def load_driver():
    spec=importlib.util.spec_from_file_location('appliance_dom0',FILES/'appliance-dom0.py')
    driver=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver)
    return driver


class ApplianceDriverTest(unittest.TestCase):
    def test_the_only_kind_is_a_compiled_connector_vm(self):
        driver=load_driver()
        self.assertFalse(hasattr(driver,'APPLIANCES'))
        vm=dict(name='exit',lv='lv_exit_node_exit',memory=512,vcpus=2)
        for kind in ('print','../print','exit'):
            with self.subTest(kind=kind),self.assertRaises(RuntimeError):driver.select(kind,vm)
        driver.select('app',vm)
        self.assertEqual((driver.KIND,str(driver.BASE),driver.LV),('exit','/mnt/dom0_data/klokast-app-exit','/dev/vg0/lv_exit_node_exit'))
        for change in ({'name':'ops'},{'name':'../x'},{'lv':'root'},{'memory':'512'},{'disk':'x'}):
            with self.subTest(change=change),self.assertRaises(RuntimeError):driver.select('app',dict(vm,**change))
        # The name of the earlier print appliance is free for the print-server connector.
        driver.select('app',dict(vm,name='print',lv='lv_print_server_print'))
        self.assertEqual(str(driver.BASE),'/mnt/dom0_data/klokast-app-print')
        driver.select('app',dict(vm,data={'lv':'lv_data.exit-node.chain','size':'40G'}))
        for data in ({'lv':'lv_exit_node_exit','size':'40G'},{'lv':'lv_data.a.b','size':'40'},{'lv':'lv_data.a.b'},
                     {'lv':'lv_data.a.b','size':'4G','path':'/dev/sda'},'lv_data.a.b'):
            with self.subTest(data=data),self.assertRaises(RuntimeError):driver.select('app',dict(vm,data=data))

    def data_driver(self,root,lvs,size='40G',lv_bytes=40<<30,extend_error=''):
        """A driver with a data disk, a fake LVM of the LV names in LVS and a record directory in ROOT."""
        driver=load_driver()
        driver.select('app',dict(name='demo',lv='lv_demo_demo',memory=512,vcpus=1,data={'lv':'lv_data.demo.chain','size':size}))
        driver.DATA=Path(root)/'data'
        calls=[]
        def run(argv,check=True,timeout=60):
            calls.append(argv[0])
            if argv[0]=='lvcreate':lvs['/dev/vg0/'+argv[argv.index('-n')+1]]='uuid-'+str(len(lvs))
            stdout=lvs.get(str(argv[-1]),'') if argv[0]=='lvs' else ''
            if 'lv_size' in argv:stdout='  '+str(lv_bytes)+'\n'
            if argv[0]=='lvextend':
                self.assertEqual(argv,['lvextend','-L',size,'/dev/vg0/lv_data.demo.chain'])
                return subprocess.CompletedProcess(argv,5 if extend_error else 0,stdout='',stderr=extend_error)
            return subprocess.CompletedProcess(argv,0,stdout=stdout,stderr='')
        for patch in (mock.patch.object(driver,'run',run),mock.patch.object(driver,'persist',lambda:calls.append('persist')),
                      mock.patch.object(driver.Path,'exists',lambda path:str(path) in lvs if str(path).startswith('/dev/') else os.path.lexists(path))):
            patch.start();self.addCleanup(patch.stop)
        return driver,calls

    def test_a_data_disk_is_created_and_formatted_once_and_then_only_attached(self):
        with tempfile.TemporaryDirectory() as root:
            lvs={}
            driver,calls=self.data_driver(root,lvs)
            self.assertEqual(str(driver.data_disk('a'*24)),'/dev/vg0/lv_data.demo.chain')
            self.assertEqual(calls,['lvcreate','lvs','persist','lvs','mkfs.ext4'])
            record=driver.DATA/'lv_data.demo.chain.json'
            self.assertEqual({k:v for k,v in json.loads(record.read_text()).items() if k!='operation_id'},
                             dict(lv_uuid='uuid-0',size='40G',state='formatted',vm='demo'))
            calls.clear()
            driver.data_disk('b'*24)
            self.assertEqual(calls,['lvs'])

    def test_a_data_disk_is_never_formatted_or_attached_without_its_record(self):
        with tempfile.TemporaryDirectory() as root:
            lvs={'/dev/vg0/lv_data.demo.chain':'uuid-x'}
            driver,calls=self.data_driver(root,lvs)
            with self.assertRaisesRegex(RuntimeError,'unrecorded data disk lv_data.demo.chain'):driver.data_disk('a'*24)
            driver.DATA.mkdir(exist_ok=True)
            record=driver.DATA/'lv_data.demo.chain.json'
            for value,message in ((dict(lv_uuid='uuid-y',size='40G',state='formatted'),'identity changed'),
                                  (dict(lv_uuid='uuid-x',size='50G',state='formatted'),'has 50G, and the manifest asks for 40G; a data disk can only grow'),
                                  (dict(lv_uuid='uuid-x',size='40G',state='mounted'),'invalid data disk record')):
                record.write_text(json.dumps(value))
                with self.subTest(message=message),self.assertRaisesRegex(RuntimeError,message):driver.data_disk('a'*24)
            for command in ('mkfs.ext4','lvcreate','lvextend'):self.assertNotIn(command,calls)
            del lvs['/dev/vg0/lv_data.demo.chain']
            with self.assertRaisesRegex(RuntimeError,'is missing, but .* records it'):driver.data_disk('a'*24)
            self.assertNotIn('lvcreate',calls)

    def test_a_data_disk_grows_without_a_format_and_an_interrupted_growth_completes(self):
        old=dict(lv_uuid='uuid-x',size='40G',state='formatted',vm='demo')
        for lv_bytes,error,expected in ((40<<30,'',['lvs','lvs','lvextend','persist']),(300<<30,'',['lvs','lvs','persist']),
                                        (40<<30,'insufficient free space',['lvs','lvs','lvextend','persist'])):
            with self.subTest(lv_bytes=lv_bytes,error=error),tempfile.TemporaryDirectory() as root:
                driver,calls=self.data_driver(root,{'/dev/vg0/lv_data.demo.chain':'uuid-x'},'300G',lv_bytes,error)
                driver.DATA.mkdir()
                record=driver.DATA/'lv_data.demo.chain.json'
                record.write_text(json.dumps(old))
                if error:
                    with self.assertRaisesRegex(RuntimeError,'growth to 300G failed: insufficient free space'):driver.data_disk('a'*24)
                else:driver.data_disk('a'*24)
                self.assertEqual(calls,expected)
                self.assertEqual(json.loads(record.read_text()),old if error else dict(old,size='300G'))

    def test_only_a_vm_with_container_images_has_a_larger_root_and_the_image_archive(self):
        vm=dict(name='photos',lv='lv_demo_photos',memory=8192,vcpus=4)
        driver=load_driver();driver.select('app',vm)
        self.assertEqual((driver.SLOTS['root'],driver.INPUTS),(4096*driver.MIB,{'capsule.tar','bootstrap-kernel','bootstrap-initramfs'}))
        driver=load_driver();driver.select('app',dict(vm,containers_root='12G'))
        self.assertEqual((driver.SLOTS['root'],'images.tar' in driver.INPUTS),(12*1024*driver.MIB,True))
        for size in ('3G','65G','12','12G ',12):
            with self.subTest(size=size),self.assertRaises(RuntimeError):load_driver().select('app',dict(vm,containers_root=size))

    def test_the_vif_of_the_vm_declares_its_address(self):
        # dom0 gives a guest port without a declared address no network: doc/architecture.md#flow-control-inside-a-zone.
        source=(FILES/'appliance-dom0.py').read_text()
        self.assertIn("ipv4,ipv6=ipaddress.IPv4Address(public['ipv4']),ipaddress.IPv6Address(public['ipv6'])",source)
        self.assertIn("""[f'bridge={public["bridge"]},mac={public["mac"]},ip={ipv4} {ipv6}']""",source)
        self.assertIn("ipv4=spec['vm_ipv4_address'],ipv6=spec['vm_ipv6_address']",(FILES.parents[2]/'lib/appliance_build.py').read_text())

    def test_a_rebuild_or_a_retirement_removes_only_the_vm_disk(self):
        source=(FILES/'appliance-dom0.py').read_text()
        removals=[ast.unparse(n) for n in ast.walk(ast.parse(source)) if isinstance(n,ast.List) and "'lvremove'" in ast.unparse(n)]
        self.assertEqual(removals,["['lvremove', '-f', LV]"])

    def test_a_retirement_saves_the_dom0_after_the_lvm_change(self):
        source=(FILES/'appliance-dom0.py').read_text()
        stop=next(n for n in ast.parse(source).body if isinstance(n,ast.FunctionDef) and n.name=='stop_appliance')
        lines=lambda text:[n.lineno for n in ast.walk(stop) if isinstance(n,ast.Call) and text in ast.unparse(n)]
        self.assertEqual(len(lines('persist()')),1)
        self.assertGreater(lines('persist()')[0],max(lines("'lvremove'")))
        # The save is in a finally block: a refusal after an unlink still saves the dom0.
        tries=[n for n in ast.walk(stop) if isinstance(n,ast.Try)]
        self.assertEqual([ast.unparse(s) for t in tries for s in t.finalbody],['persist()'])

    def test_the_driver_and_the_compiler_reserve_the_same_guest_names(self):
        import platform_resource_model
        driver=load_driver()
        self.assertEqual(set(driver.RESERVED)-{'Domain-0'},set(platform_resource_model.PLATFORM_GUEST_NAMES))

    def test_a_stop_refuses_a_xen_configuration_that_another_directory_installed(self):
        driver=load_driver()
        with tempfile.TemporaryDirectory() as root:
            driver.select('app',dict(name='demo',lv='lv_demo_demo',memory=512,vcpus=1))
            driver.BASE=Path(root)
            saved=[]
            with mock.patch.object(driver,'domain',return_value=None),\
                 mock.patch.object(driver,'persist',side_effect=lambda:saved.append(1)),\
                 mock.patch.object(driver.Path,'exists',lambda path:str(path)=='/etc/xen/demo.cfg' or os.path.lexists(path)),\
                 mock.patch.object(driver.Path,'unlink') as unlink:
                with self.assertRaisesRegex(RuntimeError,'unrecorded demo Xen configuration'):driver.stop_appliance()
            unlink.assert_not_called();self.assertEqual(saved,[])


if __name__ == "__main__":
    unittest.main()
