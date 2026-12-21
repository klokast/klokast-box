"""The fixed dom0 driver of the appliances and the connector VMs."""
import ast
import importlib.util
import os
from pathlib import Path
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
    def test_kinds_are_a_closed_set_with_fixed_print_names(self):
        driver=load_driver()
        self.assertEqual(set(driver.APPLIANCES),{'print','exit'})
        driver.select('print')
        self.assertEqual((str(driver.BASE),driver.LV),('/mnt/dom0_data/klokast-print','/dev/vg0/lv_print_server_print'))
        driver.select('exit')
        self.assertEqual((str(driver.BASE),driver.LV),('/mnt/dom0_data/klokast-exit','/dev/vg0/lv_exit_node_exit'))
        with self.assertRaises(RuntimeError):driver.select('../print')
        vm=dict(name='exit',lv='lv_exit_node_exit',memory=512,vcpus=2)
        driver.select('app',vm)
        self.assertEqual((driver.KIND,str(driver.BASE),driver.LV),('exit','/mnt/dom0_data/klokast-app-exit','/dev/vg0/lv_exit_node_exit'))
        for change in ({'name':'ops'},{'name':'../x'},{'lv':'root'},{'memory':'512'},{'disk':'x'}):
            with self.subTest(change=change),self.assertRaises(RuntimeError):driver.select('app',dict(vm,**change))
        with self.assertRaises(RuntimeError):driver.select('print',vm)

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
