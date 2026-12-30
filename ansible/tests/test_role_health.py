"""The runner, appliance and connector VM health checks read state only and report each problem as a check."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'lib'))
import air_health
import health_checks
import machine_status

NOW=health_checks.parse_time('2026-11-28T00:00:00Z')
DEVICE={'hostname':'k001-air','tags':['tag:airunner'],'connectedToControl':True,'lastSeen':'2026-11-27T23:59:00Z',
        'keyExpiryDisabled':True,'expires':'2027-04-15T03:17:43Z'}


def states(checks):return {c['name']:c['state'] for c in checks}


class TailnetIdentity(unittest.TestCase):
    def test_one_connected_identity_with_the_declared_tags(self):
        self.assertEqual(states(health_checks.tailnet_identity('k001-air',['tag:airunner'],[DEVICE],NOW)),
                         {'Tailnet identity':'ok','Tailscale control':'ok','Tailscale key':'ok'})

    def test_each_identity_problem_is_a_check(self):
        self.assertEqual(health_checks.tailnet_identity('k001-air',['tag:airunner'],[DEVICE,DEVICE],NOW)[0]['state'],'failed')
        self.assertEqual(health_checks.tailnet_identity('k001-air',['tag:airunner'],[],NOW)[0]['state'],'failed')
        found=states(health_checks.tailnet_identity('k001-air',['tag:airunner'],
            [dict(DEVICE,tags=['tag:airunner','tag:ops'],connectedToControl=False,keyExpiryDisabled=False,expires='2026-12-10T00:00:00Z')],NOW))
        self.assertEqual(found,{'Tailnet identity':'failed','Tailscale control':'failed','Tailscale key':'warning'})
        expired=health_checks.tailnet_identity('k001-air',['tag:airunner'],
            [dict(DEVICE,keyExpiryDisabled=False,expires='2026-11-01T00:00:00Z')],NOW)
        self.assertEqual(expired[2]['state'],'failed')


class Dom0(unittest.TestCase):
    OUTPUT='Package0: 43°C\nCPU0: 43°C\nCPU4: 41°C\n'

    def test_the_cpu_temperature_has_a_limit(self):
        self.assertEqual(health_checks.cpu_temperature(self.OUTPUT),{'name':'CPU temperature','state':'ok','detail':'43 °C'})
        hot=health_checks.cpu_temperature(self.OUTPUT.replace('Package0: 43','Package0: 80'))
        self.assertEqual(hot['state'],'failed');self.assertIn('80 °C, limit 80 °C; check that the fan turns',hot['detail'])

    def test_a_missing_value_is_an_error_with_the_output(self):
        with self.assertRaisesRegex(RuntimeError,'no package temperature: Unable to fetch'):
            health_checks.cpu_temperature('Unable to fetch temperature (19 - No such device)\n')

    def test_the_dom0_health_only_reads_the_temperature(self):
        with patch.object(machine_status,'run_probe',return_value=self.OUTPUT) as probe:
            self.assertEqual(states(machine_status.health('k001-dom0')),{'CPU temperature':'ok'})
        probe.assert_called_once_with('k001-dom0','doas -n /usr/sbin/xenpm get-core-temp\n')


class Runner(unittest.TestCase):
    STATUS={'available':True,'readiness_errors':[],'maintenance':False,'reservation':None,'workspace':True,
            'sessions':[{'name':'main','attached':1,'activity':0}],'attached':1,'busy_pids':[12],'codex_threads':[]}
    OUTPUT='disk / 4%\ndisk /srv/retained 91%\nweb 200 1.33 \nweb 000 0.2 Could not resolve host: www.google.com\n'

    def test_workspace_state(self):
        self.assertEqual(states(air_health.workspace_checks(self.STATUS)),
                         {'Workspace':'ok','Maintenance':'ok','Sessions':'ok','Agent work':'ok'})
        closed=air_health.workspace_checks(dict(self.STATUS,available=False,readiness_errors=['tmux is missing'],
                                                maintenance=True,reservation={'owner':'air','operation':'a'*24}))
        self.assertEqual([c['state'] for c in closed[:2]],['failed','warning'])
        self.assertEqual(closed[1]['detail'],'closed by runner replacement operation '+'a'*24)

    def test_disk_and_sequential_web_answers(self):
        found=air_health.probe_checks(self.OUTPUT,'through k001-vpn-egress')
        self.assertEqual(states(found),{'Disk /':'ok','Disk /srv/retained':'warning','Web traffic: GitHub API':'ok','Web traffic: Google':'failed'})
        self.assertEqual(found[2]['detail'],'HTTP 200 in 1.3 s through k001-vpn-egress')
        self.assertEqual(found[3]['detail'],'no answer through k001-vpn-egress: Could not resolve host: www.google.com')
        with self.assertRaises(RuntimeError):air_health.probe_checks('disk / 4%\nweb 200 1\n','direct')

    def test_report_names_the_web_path_and_continues_after_a_failed_read(self):
        registry={'airunners':['k001-air'],'boxes':{'k001':{'vpn_egress':{'clients':['k001-air']}},'k002':{}}}
        run=subprocess.CompletedProcess([],0,self.OUTPUT.replace('000 0.2 Could not resolve host: www.google.com','204 2.1'),'')
        with patch.object(air_health.air_maintenance,'remote',side_effect=RuntimeError('runner maintenance failed')), \
                patch.object(air_health,'tailnet_devices',return_value=[DEVICE]), \
                patch.object(air_health.subprocess,'run',return_value=run) as called:
            checks=air_health.report('k001-air',registry)['checks']
        self.assertEqual(checks[0]['detail'],'declared runner; web traffic through k001-vpn-egress')
        self.assertEqual(states(checks)['Workspace'],'failed');self.assertEqual(states(checks)['Web traffic: Google'],'ok')
        self.assertEqual(called.call_args[0][0][:5],['tailscale','ssh','neo@k001-air','sh','-s'])
        self.assertEqual(air_health.report('k002-air',registry)['checks'][0]['state'],'failed')


OPERATION='8fddb1f889560300d38c842f';IMAGE='4a59'*16
INSTALLED=json.dumps({'hostname':'k002-exit','image':IMAGE,'operation_id':OPERATION,'state':'installed'})
RESULT={'success':True,'operation_id':OPERATION,'inputs_sha512':IMAGE,'packages':{'busybox':'1.37.0-r30','python3':'3.14.10-r2'}}
RECORD='installed\n'+INSTALLED+'\nbuilt\n1763192562\nresult\n'+json.dumps(RESULT)+'\n'
UPTIME='uptime\nexit 4  0:10:00\n'
SPEC={'app':'exit-node','node':'k002','node_hostname':'k002-exit','runtime_state':'running','image':{},'guest_spec':{'guest_name':'exit'}}


class ApplianceImage(unittest.TestCase):
    def test_a_newer_build_records_the_sealed_packages(self):
        sealed=RECORD.replace(json.dumps(RESULT),json.dumps(dict(RESULT,runtime_packages={'busybox':'1.37.0-r30','tailscale':'1.104.7'})))
        value=machine_status.appliance_image('k002-exit',sealed,'exit')
        self.assertEqual(value['package_source'],'sealed image')
        self.assertEqual(value['packages'],[{'name':'busybox','version':'1.37.0-r30'},{'name':'tailscale','version':'1.104.7'}])
        self.assertEqual((value['image'],value['operation']),(IMAGE[:24],OPERATION))

    def test_the_record_must_name_the_installed_image_and_valid_packages(self):
        for output in (RECORD.replace('k002-exit','k002-other'),RECORD.replace('"success": true','"success": false'),
                       RECORD.replace('"installed"}','"installing"}'),RECORD.replace('python3','python3;id'),
                       RECORD.replace('1763192562','soon'),RECORD.replace(json.dumps(RESULT),json.dumps(dict(RESULT,operation_id='0'*24))),'',
                       RECORD.replace(json.dumps(RESULT),json.dumps(dict(RESULT,packages={})))):
            with self.subTest(output=output[-60:]),self.assertRaises(RuntimeError):machine_status.appliance_image('k002-exit',output,'exit')

    def test_the_error_names_the_failed_check(self):
        # An install of 2026-12-08 recorded a 64-hex image beside a SHA-512 build result.
        old=RECORD.replace(IMAGE,'9243'*16,1)
        with self.assertRaisesRegex(RuntimeError,'names image 9243.* \\(64 hex digits\\) and its build result 4a59.*reinstall'):
            machine_status.appliance_image('k002-exit',old,'exit')
        with self.assertRaisesRegex(RuntimeError,'not an installed record of k002-exit'):
            machine_status.appliance_image('k002-exit',RECORD.replace('k002-exit','k002-other'),'exit')
        with self.assertRaisesRegex(RuntimeError,'record: JSONDecodeError: '):
            machine_status.appliance_image('k002-exit','','exit')

    def test_the_probe_reads_only_the_fixed_files_of_the_vm(self):
        script=machine_status.APPLIANCE_PROBE.replace('@DIRECTORY@','app-exit').replace('@KIND@','exit')
        self.assertEqual(script.count('doas -n'),4);self.assertIn('base=/mnt/dom0_data/klokast-app-exit\n',script)
        self.assertNotIn('health-stop',script)

    def test_the_uptime_parser(self):
        self.assertEqual(machine_status.uptime('exit 7  1 day, 2:16:29','exit'),86400+2*3600+16*60+29)
        self.assertIsNone(machine_status.uptime('','exit'))
        with self.assertRaises(ValueError):machine_status.uptime('router 8 0:01:00','exit')
        self.assertIsNone(machine_status.appliance_image('k002-exit',RECORD+'uptime\n\n','exit')['uptime'])


class ConnectorVm(unittest.TestCase):
    def test_status_uses_the_connector_tool_and_directory(self):
        plan={'app_vm_specs':[SPEC]}
        checks=[health_checks.check('Xen guest','ok','exit runs')]
        with patch.object(machine_status,'resource_plan',return_value=plan), \
                patch.object(machine_status,'run_probe',return_value=RECORD+UPTIME) as probe, \
                patch.object(machine_status,'command_checks',return_value=checks) as tool:
            row=machine_status.appliance('k002-exit')
        self.assertEqual((row['health'],row['uptime']),(checks,600))
        self.assertEqual(tool.call_args[0][0][1:],['health','--app','exit-node','--box','k002'])
        self.assertEqual(probe.call_args[0][0],'k002-dom0');self.assertIn('base=/mnt/dom0_data/klokast-app-exit\n',probe.call_args[0][1])
        self.assertEqual(machine_status.health_targets({'boxes':{}},plan),['k002-exit'])

    def test_a_failed_check_is_reported_and_the_vm_keeps_running(self):
        failed=health_checks.check('Service','failed','print is stopped')
        with patch.object(machine_status,'resource_plan',return_value={'app_vm_specs':[SPEC]}), \
                patch.object(machine_status,'run_probe',return_value=RECORD+UPTIME), \
                patch.object(machine_status,'command_checks',return_value=[failed]):
            row=machine_status.appliance('k002-exit')
        self.assertEqual((row['state'],row['health']),('appliance',[failed]))
        self.assertFalse(hasattr(machine_status,'restart'))


class Nightly(unittest.TestCase):
    def test_the_targets_are_the_running_machines_whose_role_has_a_health_check(self):
        instance={'boxes':{'k001':{'vpn-egress':{'clients':[]}},'k002':{}},'controllers':['k001','k002'],'airunners':['k001-air','k002-air']}
        # An in-tree application VM has no image record of a connector, so it has no health check here.
        plan={'app_vm_specs':[dict(SPEC),dict(SPEC,node_hostname='k001-exit',runtime_state='stopped'),
                              {'app':'music','node_hostname':'k001-music','runtime_state':'running'}]}
        self.assertEqual(machine_status.health_targets(instance,plan),['k001-air','k001-dom0','k001-vpn-egress','k002-air','k002-dom0','k002-exit'])

    def test_each_machine_is_checked_in_turn_and_summarized(self):
        rows={'k001-air':dict(target='k001-air',state='reachable',health=[health_checks.check('Disk /','warning','91% used'),
                                                                         health_checks.check('Workspace','failed','tmux is missing')]),
              'k002-exit':dict(target='k002-exit',state='appliance',health=[health_checks.check('Service','failed','exit is stopped')])}
        order=[]
        def report(target):
            order.append(target)
            if target=='k001-vpn-egress':raise RuntimeError('no answer')
            return rows[target]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(machine_status.events,'PATH',Path(directory)/'events.log'), \
                patch.object(machine_status.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
                patch.object(machine_status.platform_source,'snapshot',return_value=self.view('k001',('k001',))), \
                patch.object(machine_status,'resource_plan',return_value={}), \
                patch.object(machine_status,'health_targets',return_value=['k001-air','k001-vpn-egress','k002-exit']), \
                patch.object(machine_status,'report',side_effect=report):
            value=machine_status.nightly(['k001','k002'])
            # Each check records its start, so kk log -f shows the work after the last update.
            events=[line.split(' ',2)[2] for line in (Path(directory)/'events.log').read_text().splitlines()]
        self.assertEqual(events,['k001-air: health check started','k001-vpn-egress: health check started','k002-exit: health check started'])
        self.assertEqual(order,['k001-air','k001-vpn-egress','k002-exit'])
        air,vpn,exit_vm=value['machines']
        self.assertEqual((air['failed'],air['warnings']),(['Workspace: tmux is missing'],['Disk /: 91% used']))
        self.assertEqual((vpn['state'],vpn['error']),('unknown','no answer'))
        self.assertEqual((exit_vm['failed'],'health_stop' in exit_vm),(['Service: exit is stopped'],False))
        # With two controllers, each one checks only the machines of the box of the run that it owns.
        order.clear()
        with patch.object(machine_status.platform_source,'snapshot',return_value=self.view('k002',('k001','k002'))), \
                patch.object(machine_status,'resource_plan',return_value={}), \
                patch.object(machine_status,'health_targets',return_value=['k001-air','k001-vpn-egress','k002-exit']), \
                patch.object(machine_status,'report',side_effect=report):
            self.assertEqual([m['target'] for m in machine_status.nightly(['k001','k002'])['machines']],['k002-exit'])
            self.assertEqual(order,['k002-exit'])
            order.clear()
            self.assertEqual(machine_status.nightly(['k001'])['machines'],[])
        self.assertEqual(order,[])

    @staticmethod
    def view(local,controllers):
        import authority_fixture
        return authority_fixture.view(local,authority_fixture.instance(controllers,boxes=('k001','k002')))


class Sealed(unittest.TestCase):
    def test_the_sealed_list_omits_stripped_packages(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'roles/appliance/files'))
        import appliance_common
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'lib/apk/db').mkdir(parents=True)
            (root/'lib/apk/db/installed').write_text('C:Q1\nP:busybox\nV:1.37.0-r30\nF:bin\nR:busybox\n\nP:apk-tools\nV:3.0.1-r0\n\nP:cups\nV:2.4.16-r0\n')
            self.assertEqual(appliance_common.sealed_packages(root,['apk-tools']),{'busybox':'1.37.0-r30','cups':'2.4.16-r0'})


class Appliance(unittest.TestCase):
    def test_xen_guest_and_autostart(self):
        self.assertEqual(states(health_checks.xen_checks('exit',  'guests\nexit\nrouter\nautostart\nexit\n')),
                         {'Xen guest':'ok','Xen autostart':'ok'})
        self.assertEqual(states(health_checks.xen_checks('exit','guests\nrouter\nautostart\n')),
                         {'Xen guest':'failed','Xen autostart':'warning'})

    def test_status_of_an_appliance_reads_only_its_declaration_and_health(self):
        plan={'app_vm_specs':[SPEC]}
        checks=[health_checks.check('Xen guest','ok','exit runs')]
        with patch.object(machine_status,'resource_plan',return_value=plan),patch.object(machine_status,'command_checks',return_value=checks), \
                patch.object(machine_status,'probe') as probe, \
                patch.object(machine_status,'run_probe',return_value=RECORD+UPTIME) as dom0, \
                patch.object(machine_status.platform_source,'snapshot',return_value={'instance':{'boxes':{},'controllers':[]}}):
            row=machine_status.report('k002-exit')
            probe.assert_not_called()
            self.assertEqual({k:row[k] for k in ('target','declared','state','health')},
                             {'target':'k002-exit','declared':'running','state':'appliance','health':checks})
            self.assertEqual(dom0.call_args[0][0],'k002-dom0');self.assertIn('/mnt/dom0_data/klokast-app-exit',dom0.call_args[0][1])
            self.assertEqual((row['package_source'],row['image_built_at'],len(row['packages'])),('build closure',1763192562,2))
            with self.assertRaisesRegex(RuntimeError,'not a declared machine'):machine_status.report('k001-exit')


if __name__=='__main__':unittest.main()
