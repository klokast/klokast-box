"""Native activity and wrapper decisions must preserve active work."""
import contextlib
import itertools
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import ANY,Mock,patch
REAL_RUN=subprocess.run
import authority_fixture
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'lib'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import nightly_runs

class MacCommands(unittest.TestCase):
    def setUp(self):
        import importlib.util
        root=Path(__file__).resolve().parents[2]
        sys.path.insert(0,str(root/'klokast-dev/lib'))
        spec=importlib.util.spec_from_file_location('air_update_mac',root/'klokast-dev/lib/platform_client.py')
        self.client=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.client)
    def test_rejects_other_roles_before_connecting(self):
        import argparse
        for target in ('boxa-print','boxb-air','boxa','air'):
            args=argparse.Namespace(instance='/fixture',target=target,detach=True)
            with patch.object(self.client,'declared_boxes',return_value=['boxa']),patch.object(self.client,'executor') as controller:
                with self.assertRaisesRegex(ValueError,'BOX-ROLE target on a declared box'):self.client.image_update(args)
                controller.assert_not_called()
    def test_each_common_role_selects_the_same_controller_job(self):
        import argparse
        for role in self.client.ROLES:
            args=argparse.Namespace(instance='/fixture',target='box-a-'+role,detach=True)
            with patch.object(self.client,'declared_boxes',return_value=['box-a']),patch.object(self.client,'show_nightly',return_value=False), \
                    patch.object(self.client,'executor',return_value='boxb'),patch.object(self.client,'remote',return_value={'state':'waiting'}) as remote:
                self.client.image_update(args)
            command=remote.call_args.args[2]
            self.assertTrue(command[0].endswith('/ansible/bin/vm-image-update'))
            self.assertEqual(command[1:],['start','--box','box-a','--role',role])
    def test_repeated_request_names_the_job_that_the_controller_selected(self):
        import argparse,contextlib,io
        args=argparse.Namespace(instance='/fixture',target='boxa-air',detach=True);at=time.time()-7
        for answer,line in (({'request':'restarted','previous':'failed'},'failed update restarted'),
                            ({'request':'restarted','previous':'interrupted'},'interrupted update restarted'),
                            ({'request':'new'},'update started')):
            with patch.object(self.client,'declared_boxes',return_value=['boxa']),patch.object(self.client,'executor',return_value='boxb'), \
                    patch.object(self.client,'show_nightly',return_value=False), \
                    patch.object(self.client,'remote',return_value=dict(answer,state='waiting',operation='b'*24,requested_at=at)) as remote, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.client.image_update(args)
            self.assertEqual(remote.call_args.args[0:2],('smith','boxb-ops'));self.assertNotIn('--operation',remote.call_args.args[2])
            # The controller clock times the request, like each stage that follows it.
            first=output.getvalue().splitlines()[0]
            self.assertEqual(first,time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(at))+' boxb-ops boxa-air: '+line+
                             '. Ctrl-C or closing the terminal does not stop the job. Follow progress with `kk log -f boxa-air`. '
                             'Stop job before it changes boxa-air with `kk update --cancel '+'b'*24+'`')
    def test_a_nightly_run_that_updates_the_target_stops_the_request_before_the_start(self):
        import argparse,contextlib,io
        cancel='. Cancel this update with `kk update --cancel '+'e'*24+'`. Cancel the whole nightly run with `kk update --cancel '+'c'*24+'`'
        for target,air,code,lines in (
                ('boxa-air','queued',1,['not started: this run will update boxa-air'+cancel]),
                ('boxa-air','running',1,['not started: this run updates boxa-air now'+cancel]),
                ('boxa-vpn-egress','running',0,['boxa-vpn-egress is not part of this run']),
                ('boxa-ops','running',0,['boxa-ops is not part of this run'])):
            run={'id':'c'*24,'kind':'owner','box':'boxa','started':'2026-12-06T01:00:00Z',
                 'machines':[{'target':'boxa-vpn-egress','job':'d'*24,'state':'complete'},{'target':'boxa-air','job':'e'*24,'state':air}]}
            calls=[]
            def remote(user,host,argv,**kwargs):
                calls.append((host,argv[1:]))
                if argv[1:]==['--running']:return [run] if host=='boxa-ops' else []
                return {'state':'waiting','operation':'b'*24,'request':'new'}
            with self.subTest(target=target,air=air),patch.object(self.client,'declared_boxes',return_value=['boxa']), \
                    patch.object(self.client,'authority',return_value={'controllers':['boxa','boxb'],'owners':{'boxa':'boxa'},'guardians':{'boxa':'boxb'}}), \
                    patch.object(self.client,'remote',side_effect=remote),contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self.client.image_update(argparse.Namespace(instance='/fixture',target=target,detach=True)),code)
            said=[line.split(' kk: ',1)[1] for line in output.getvalue().splitlines() if ' kk: ' in line]
            # Each controller tells its running nightly runs; the request starts only for a machine outside them.
            self.assertEqual(said[0],'boxa-ops runs the nightly owner run '+'c'*24+' of boxa, which started at 2026-12-06T01:00:00Z: '
                             'boxa-vpn-egress complete, boxa-air '+air)
            self.assertEqual(said[1:2],lines)
            self.assertEqual([c[1][0] for c in calls if c[1][0]!='--running'],[] if code else ['start'])
            self.assertEqual([c[0] for c in calls if c[1]==['--running']],['boxa-ops','boxb-ops'])
    def cancel(self,argv,answers):
        import contextlib,io
        calls=[]
        def remote(user,host,command,**kwargs):
            calls.append((host,command[1:]));answer=answers.pop(0)
            if isinstance(answer,Exception):raise answer
            return answer
        with patch.object(self.client,'authority',return_value={'controllers':['boxa','boxb']}), \
                patch.object(self.client,'remote',side_effect=remote),patch.object(self.client.time,'sleep'), \
                contextlib.redirect_stdout(io.StringIO()) as output,contextlib.redirect_stderr(io.StringIO()) as error:
            code=self.client.main(['--instance','/fixture','update',*argv])
        return code,output.getvalue()+error.getvalue(),calls
    def test_cancel_selects_the_job_by_its_id_on_the_controller_that_has_it(self):
        import contextlib,io
        record={'state':'cancelled','operation':'b'*24,'box':'boxa','role':'air','reason':'cancelled on request before the update changed the VM'}
        code,out,calls=self.cancel(['--cancel','b'*24],[{'state':'absent','operation':'b'*24},record])
        self.assertEqual(code,0,out)
        self.assertEqual(calls,[('boxa-ops',['cancel','--operation','b'*24]),('boxb-ops',['cancel','--operation','b'*24])])
        self.assertIn('Cancelled: cancelled on request before the update changed the VM',out)
        self.assertIn(' kk: request it again: kk update boxa-air\n',out)
        # No controller has the ID: the command names it and changes nothing.
        code,out,calls=self.cancel(['--cancel','b'*24],[{'state':'absent'},{'state':'absent'}])
        self.assertEqual(code,2);self.assertIn('no job or nightly run with ID '+'b'*24+' runs on the controllers',out)
        # A refusal of the controller that has the job stops the request.
        code,out,calls=self.cancel(['--cancel','b'*24],[RuntimeError('boxa-ops: VM update: job '+'b'*24+' already changes boxa-vpn-egress')])
        self.assertEqual((code,len(calls)),(2,1));self.assertIn('already changes boxa-vpn-egress',out)
        for argv,message in ((['boxa-air','--cancel','b'*24],'name no target'),(['--cancel','B'*24],'24 hexadecimal characters'),
                             (['--cancel','b'*24,'--detach'],'not allowed with argument'),(['boxa-air','--resume','b'*24],'unrecognized arguments: --resume')):
            error=io.StringIO()
            with self.subTest(argv=argv),contextlib.redirect_stderr(error):
                try:self.client.main(['--instance','/fixture','update',*argv])
                except SystemExit:pass
            self.assertIn(message,error.getvalue())
    def test_cancel_of_a_nightly_run_or_of_one_of_its_updates(self):
        answer={'state':'cancel requested','nightly':True,'operation':'e'*24,'run':'c'*24,'kind':'owner','box':'boxa','target':'boxa-vpn-egress'}
        code,out,_=self.cancel(['--cancel','e'*24],[answer])
        self.assertEqual(code,0)
        self.assertIn(' kk: cancel of job '+'e'*24+' of the nightly run '+'c'*24+' on boxa-ops accepted: boxa-vpn-egress stops at its next '
                      'check, at the latest before it changes. Follow progress with `kk log -f boxa-vpn-egress`',out)
        answer={'state':'cancel requested','nightly':True,'operation':'c'*24,'run':'c'*24,'kind':'owner','box':'boxa'}
        code,out,_=self.cancel(['--cancel','c'*24],[answer])
        self.assertEqual(code,0)
        self.assertIn(' kk: cancel of the nightly owner run '+'c'*24+' of boxa on boxa-ops accepted: it starts no further machine update',out)
    def test_cancel_of_a_running_job_follows_it_until_it_stops(self):
        running={'state':'updating','operation':'b'*24,'box':'boxa','role':'vpn-egress','progress':'image build: run the boot tests','cancel_requested':True}
        stopped={'state':'cancelled','operation':'b'*24,'reason':'cancelled on request before the update changed the VM'}
        code,out,calls=self.cancel(['--cancel','b'*24],[running,stopped])
        self.assertEqual(code,0,out)
        self.assertEqual(calls[1],('boxa-ops',['status','--box','boxa','--role','vpn-egress','--operation','b'*24]))
        self.assertIn(' kk: cancel of job '+'b'*24+' accepted. The current stage ends first; then the job stops before it changes boxa-vpn-egress\n',out)
        self.assertIn('Image build: run the boot tests; cancel requested: the job stops before it changes boxa-vpn-egress',out)
        self.assertIn('Cancelled: cancelled on request before the update changed the VM',out)
        self.assertIn(' kk: request it again: kk update boxa-vpn-egress\n',out)
    def test_a_long_stage_prints_its_current_task_instead_of_the_same_line(self):
        import contextlib,io
        stage={'state':'updating','operation':'b'*24,'progress':'configuring the replacement boxa-ops','progress_at':1,
               'stages':[[1,'configuring the replacement boxa-ops']]}
        records=[dict(stage),dict(stage),
                 dict(stage,task='ops-controller : Read the package policy'),
                 dict(stage,task='ops-controller : Install the Apply toolchain'),
                 dict(stage,task='ops-controller : Install the Apply toolchain'),
                 dict(stage,task='ops-controller : Install the Apply toolchain'),
                 {'state':'complete','operation':'b'*24}]
        clock=iter([0,60,130,200,270,300,395,600])
        with patch.object(self.client,'remote',side_effect=records),patch.object(self.client.time,'sleep'), \
                patch.object(self.client.time,'monotonic',side_effect=lambda:next(clock)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.client.follow('boxb','boxa-ops','b'*24,dict(stage),'boxa','ops'),0)
        lines=[line.split(' kk: ',1)[1] for line in output.getvalue().splitlines() if ' kk: ' in line]
        # Only a line that repeats the previous line tells the stage and task times.
        self.assertEqual(lines,['boxa-ops: Configuring the replacement boxa-ops (2 min in this stage)',
            'boxa-ops: Configuring the replacement boxa-ops: ops-controller : Read the package policy',
            'boxa-ops: Configuring the replacement boxa-ops: ops-controller : Install the Apply toolchain',
            'boxa-ops: Configuring the replacement boxa-ops (6 min in this stage): ops-controller : Install the Apply toolchain (this task for 2 min)'])
    def instance(self,directory):
        value={'boxes':{'boxa':{'vpn-egress':{'clients':[]}},
                        'boxb':{},'boxc':{}},
               'controllers':['boxa','boxb'],'platform-owner':'boxa','airunners':{'boxb-air':{'harness':'claude','privilege':'klokast'}}}
        (Path(directory)/'klokast-instance.json').write_text(json.dumps(value))
        return value
    def test_missing_or_unknown_target_names_the_status_command(self):
        import contextlib,io
        for arguments,message in ((['update'],'name one BOX-ROLE target, or use --all or --list. List the machines with `kk status`'),
                                  (['update','boxa-air','--list'],'--list lists the jobs of all machines; name no target'),
                                  (['update','boxa-air','--status'],'unrecognized arguments: --status'),
                                  (['promote','boxb-ops'],"invalid choice: 'promote'")):
            error=io.StringIO()
            with contextlib.redirect_stderr(error),self.assertRaises(SystemExit):self.client.main(arguments)
            self.assertIn(message,error.getvalue())
        with tempfile.TemporaryDirectory() as directory:
            self.instance(directory)
            with self.assertRaisesRegex(ValueError,'kk status'):self.client.update_target(directory,'boxa-print')
    def declared(self,directory):
        value=self.instance(directory);value.update(tailscale={'tailnet-dns-name':'example.ts.net'},airunners={name: {'harness': 'claude', 'privilege': 'klokast'} for name in ('boxa-air', 'boxb-air')})
        value['schema-version']=1;(Path(directory)/'klokast-instance.json').write_text(json.dumps(value))
    def test_applications_show_vm_names_box_placement_and_the_command_of_a_connector(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'klokast-instance.json'
            value={'boxes':{'k002':{},'k001':{}},'apps':{
                'print-server':{'desired-state':'present','placement':{'mode':'multi-box','boxes':['k001']}},
                'music':{'desired-state':'absent','source':{}},
                'exit-node':{'desired-state':'present','placement':{'mode':'multi-box','boxes':['k001']}}}}
            path.write_text(json.dumps(value))
            def show():
                output=io.StringIO()
                with contextlib.redirect_stdout(output):self.client.show_applications(directory)
                return [line.split() for line in output.getvalue().splitlines() if not line.startswith('- ')]
            self.assertEqual(show()[:5],[['NAME','k001','k002','COMMAND'],[],
                ['exit-node','present','absent','-'],['music','absent','absent','-'],['print-server','present','absent','-']])
            # An absent app offers no command.
            output=io.StringIO()
            with contextlib.redirect_stdout(output):self.client.target_status(directory,'music')
            self.assertIn('MacBook command: none',output.getvalue());self.assertNotIn('kk app music',output.getvalue())
            # The application name selects the application details without a remote call.
            with patch.object(self.client,'remote') as remote,contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self.client.target_status(directory,'print-server'),0)
            remote.assert_not_called();self.assertIn('Application: print-server',output.getvalue())
            self.assertEqual(output.getvalue().splitlines()[0],'---------------------- print-server ----------------------')
            for placement,states in (({'mode':'single-box','box':'k002'},['absent','present']),
                                     ({'mode':'multi-box','boxes':['k001','k002']},['present','present']),
                                     ({'mode':'active-passive','active':'k002','passive':'k001'},['passive','present'])):
                value['apps']['music']={'desired-state':'present','source':{},'placement':placement}
                path.write_text(json.dumps(value))
                self.assertEqual(show()[3],['music',*states,'kk','app','music'])

    def test_machine_groups_sort_by_package_count_then_role_and_target(self):
        import machine_status
        counts={'dom0':13,'router':22,'vpn-egress':22,'ops':37,'air':48}
        # Each profile forms one group; equal counts sort by role.
        groups=[['boxa-'+role,'boxb-'+role] for role in ('dom0','router','vpn-egress','ops','air')]
        rows=[]
        for role,count in counts.items():
            for box in ('boxb','boxa'):
                row=machine_status.summary({'target':box+'-'+role,'state':'reachable','packages':[{}]*count})
                if box=='boxb' and role=='ops':row['packages']=36
                if box=='boxa' and role=='vpn-egress':
                    row['state']='unreachable';row['error']='no answer';del row['packages']
                rows.append(row)
        def render(rows):
            output=io.StringIO()
            with contextlib.redirect_stdout(output):issues=self.client.show_machines({'machines':rows},{'owners':{},'guardians':{}},{},set())
            self.assertEqual(issues,['boxa-vpn-egress is unreachable (no answer).'])
            blocks=output.getvalue().split('\n\n')
            self.assertEqual(blocks[0].split()[0],'TARGET')
            self.assertEqual([[line.split()[0] for line in block.splitlines() if not line.startswith('- ')]
                              for block in blocks[1:]],groups)
            self.assertIn('- boxa-vpn-egress is unreachable. Cause: no answer',output.getvalue())
        render(rows)
        render(list(reversed(rows)))
        # Counts, rather than a fixed role list, determine group order.
        for row in rows:
            if row['role']=='air':row['packages']=1
        groups.insert(0,groups.pop())
        render(rows)
        # An entire group without counts stays visible at the end.
        for row in rows:
            if row['role']=='router':del row['packages']
        groups.append(groups.pop(2))
        render(rows)

    def test_status_summarizes_controllers_runners_and_unfinished_operations(self):
        import contextlib,io,authority_fixture
        guard=['/usr/local/sbin/klokast-controller-guard','--status','--json']
        base='/home/smith/src/klokast/klokast-box/ansible/bin/'
        answers={('boxa-ops',(base+'vm-image-update','list')):[],('boxb-ops',(base+'vm-image-update','list')):[
                     {'target':'boxa-dom0','operation':'a'*24,'state':'complete','created_at':1763974800,'finished_at':1763978400,
                      'detail':'update of boxa-dom0 is complete'}],
                 # One record per run kind and box: boxa-ops owns boxa and boxc and guards boxb and boxc.
                 ('boxa-ops',(base+'ops-controller-nightly','--status','--box','boxa')):{'state':'complete','kind':'owner',
                     'started':'2026-11-14T03:00:01Z','finished':'2026-11-14T04:12:09Z','log':'/var/lib/klokast/ops-nightly/x.log',
                     'window':{'start':'2026-11-14T03:00:00Z','end':'2026-11-14T09:00:00Z','on_schedule':True,'overran':False},
                     # An older nightly update of boxa-dom0 does not hide the newer job.
                     'machines':[{'target':'boxa-dmz','started':'2026-11-14T03:10:00Z','finished':'2026-11-14T03:40:00Z','state':'complete'},
                                 {'target':'boxa-dom0','started':'2025-11-01T03:10:00Z','finished':'2025-11-01T03:40:00Z','state':'failed',
                                  'error':'old'}]},
                 ('boxa-ops',(base+'ops-controller-nightly','--status','--box','boxc')):{'state':'none'},
                 ('boxa-ops',(base+'ops-controller-nightly','--status','--box','boxb','--guardian')):{'state':'complete','kind':'guardian',
                     'started':'2026-11-14T12:00:01Z','finished':'2026-11-14T12:40:00Z',
                     'guarded':[{'box':'boxb','state':'complete','ops_update':'unchanged'}]},
                 ('boxa-ops',(base+'ops-controller-nightly','--status','--box','boxc','--guardian')):{'state':'complete','kind':'guardian',
                     'started':'2026-11-14T18:00:01Z','finished':'2026-11-14T18:05:00Z',
                     'guarded':[{'box':'boxc','state':'complete','dom0':{'state':'skipped','reason':'not qualified'}}]},
                 ('boxb-ops',(base+'ops-controller-nightly','--status','--box','boxb')):{'state':'complete','kind':'owner',
                     'started':'2026-11-14T09:00:00Z','finished':'2026-11-14T09:20:04Z'},
                 ('boxb-ops',(base+'ops-controller-nightly','--status','--box','boxa','--guardian')):{'state':'none'},
                 ('boxa-ops',(base+'machine-status','list')):{'observed_at':1794560000,'machines':[
                     {'target':'boxa-dom0','state':'reachable','updated_at':1791430986,'updated_by':'manual','alpine':'3.23.6','packages':95},
                     {'target':'boxa-dmz','state':'reachable','updated_at':1794543961,'alpine':'3.24.4','packages':143},
                     {'target':'boxb-exit','declared':'stopped','state':'stopped'}]}}
        used={}
        def remote(user,host,argv,**kw):
            if argv==['/usr/local/sbin/platform-source','controllers']:
                return {'instance_sha512':used.get('sha512') or __import__('hashlib').sha512(
                    (Path(directory)/'klokast-instance.json').read_bytes()).hexdigest()}
            if argv==guard and (host,tuple(argv)) not in answers:
                return authority_fixture.status(host[:-4],json.loads((Path(directory)/'klokast-instance.json').read_text()))
            value=answers[(host,tuple(argv))]
            if isinstance(value,Exception):raise value
            return value
        probes={'boxa-air':dict(available=True,workspace=False,maintenance=False,attached=0,busy_pids=[]),
                'boxb-air':dict(available=True,workspace=True,maintenance=False,attached=2,busy_pids=[7])}
        def run(directory):
            output=io.StringIO()
            with contextlib.redirect_stdout(output),contextlib.redirect_stderr(output):code=self.client.main(['--instance',directory,'status'])
            return code,output.getvalue()
        credentials={'boxa-ops':True,'boxb-ops':True}
        def report(host):
            return {'hostname':host,'role':'fixture','ready':credentials[host],
                    'items':[{'id':'tailscale-policy','required':True,'state':'ok' if credentials[host] else 'absent','detail':'fixture'}]}
        with tempfile.TemporaryDirectory() as directory,patch.object(self.client,'remote',side_effect=remote), \
                patch.object(self.client.air,'probe',side_effect=lambda box:probes[box]), \
                patch.object(self.client.controller_setup,'report',side_effect=report):
            self.declared(directory);value=json.loads((Path(directory)/'klokast-instance.json').read_text())
            value['apps']={'music':{'desired-state':'present','placement':{'mode':'multi-box','boxes':['boxa']}},
                           'nextcloud':{'desired-state':'absent'}}
            (Path(directory)/'klokast-instance.json').write_text(json.dumps(value));code,output=run(directory)
            self.assertEqual(code,0,output);lines=output.splitlines()
            self.assertEqual(lines[0],'---------------------- kk status ----------------------')
            self.assertEqual([line for line in lines if line.startswith('# ')],
                ['# Machines','# Credentials','# Applications','# Controllers','# Runners','# Help','# Summary'])
            self.assertEqual(output.count('UTC'),1)
            self.assertEqual(lines[-3],'- No problem found.')
            # boxa-ops owns its box and boxc, which has no controller; each controller guards the other one.
            self.assertIn('TARGET    STATE                       GUARDS',lines)
            self.assertIn('boxa-ops  configured, platform owner  boxb,boxc',lines)
            self.assertIn('boxb-ops  configured                  boxa',lines)
            # UPDATED and BY come from the dom0 update history, whatever started the update; LAST RUN
            # is the newest job or nightly machine update, which can be older than a manual update.
            for line in ('TARGET     ALPINE  PACKAGES  UPDATED           BY      LAST RUN          STATUS',
                         'boxa-dom0  3.23.6  95        2026-10-08 03:43  manual  2025-11-24 09:00  update complete',
                         'boxa-dmz   3.24.4  143       2026-11-13 04:26  -       2026-11-14 03:10  update complete',
                         'boxb-exit  -       -         -                 -       -                 stopped; no update run recorded',
                         'NAME       boxa     boxb    boxc    COMMAND',
                         'present  Tailscale policy and enrollment client  fixture',
                         'nextcloud  absent   absent  absent  -',
                         '- `kk status TARGET` for details',
                         'boxa-air  available  none       0        0','boxb-air  available  present    2        1',
                         '- Instance: boxa-ops uses the same desired state as your Instance checkout.',
                         '- Instance: boxb-ops uses the same desired state as your Instance checkout.'):
                self.assertIn(line,lines)
            self.assertNotIn('Guardian run of',output);self.assertNotIn('LAST UPDATE',output)
            self.assertRegex(lines[-1],r'^------------- [A-Z][a-z]{2} \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC -------------$')
            # One section shows only its own table and reads only the state that it shows.
            def section(name):
                with patch.object(self.client.air,'probe',side_effect=lambda box:probes[box]) as probe, \
                        patch.object(self.client.controller_setup,'report',side_effect=report) as setup:
                    output=io.StringIO()
                    with contextlib.redirect_stdout(output),contextlib.redirect_stderr(output):
                        code=self.client.main(['--instance',directory,'status',name])
                return code,output.getvalue(),probe.called,setup.called
            code,output,probed,setup=section('machines');lines=output.splitlines()
            self.assertEqual((code,probed,setup),(0,False,False),output)
            self.assertEqual(lines[0],'---------------------- kk status machines ----------------------')
            self.assertEqual([line for line in lines if line.startswith('# ')],['# Machines','# Help','# Summary'])
            self.assertIn('boxa-dmz   3.24.4  143       2026-11-13 04:26  -       2026-11-14 03:10  update complete',lines)
            self.assertIn('- `kk status` for all sections: machines, credentials, applications, controllers, runners',lines)
            self.assertEqual(lines[-3],'- No problem found.')
            with patch.object(self.client,'remote') as remote_call:
                code,output,probed,setup=section('runners')
            self.assertEqual((code,probed,setup),(0,True,False),output);remote_call.assert_not_called()
            self.assertEqual([line for line in output.splitlines() if line.startswith('# ')],['# Runners','# Help','# Summary'])
            # An application with the name of a section would hide the section or the application.
            value['apps']['runners']={'desired-state':'absent'};(Path(directory)/'klokast-instance.json').write_text(json.dumps(value))
            code,output,_probed,_setup=section('runners')
            self.assertEqual(code,2);self.assertIn('the Instance application runners has the name of the status section runners',output)
            del value['apps']['runners'];(Path(directory)/'klokast-instance.json').write_text(json.dumps(value))
            # Each problem is shown and makes the exit status 1.
            credentials['boxa-ops']=False;used['sha512']='0'*128
            answers[('boxb-ops',tuple(guard))]=RuntimeError('boxb-ops: connection timed out')
            answers[('boxa-ops',(base+'vm-image-update','list'))]=[
                {'target':'boxa-dmz','operation':'c'*24,'state':'failed','created_at':1794000000,'finished_at':1794000600,
                 'detail':'service step failed'},
                {'target':'boxb-dom0','operation':'e'*24,'state':'interrupted','created_at':1762935240,'reboot':True},
                {'target':'boxc-iot','operation':'d'*24,'state':'updating','created_at':1762935240,'detail':'preparing the image'}]
            answers[('boxa-ops',(base+'ops-controller-nightly','--status','--box','boxa'))]={'state':'interrupted','started':'2026-11-14T03:00:01Z',
                'log':'/var/lib/klokast/ops-nightly/x.log','error':'the run stopped before it recorded a result; inspect the run log'}
            answers[('boxa-ops',(base+'ops-controller-nightly','--status','--box','boxb','--guardian'))]={'state':'failed',
                'started':'2026-11-14T13:30:01Z','finished':'2026-11-14T15:10:00Z','error':'boxb: incomplete VM operation',
                'window':{'start':'2026-11-14T09:00:00Z','end':'2026-11-14T15:00:00Z','on_schedule':False,'overran':True},
                'guarded':[{'box':'boxb','state':'failed','error':'incomplete VM operation'}]}
            answers[('boxa-ops',(base+'machine-status','list'))]['machines'][1]={'target':'boxa-dmz',
                'state':'unreachable','error':'no answer in 30 seconds'}
            probes['boxa-air']={'available':False,'workspace':False,'maintenance':True,'attached':0,'busy_pids':[],'error':'SSH connection failed'}
            code,output=run(directory);self.assertEqual(code,1,output);lines=output.splitlines()
            self.assertTrue(any(re.fullmatch(r'boxb-ops +unreachable +-',l) for l in lines),output)
            self.assertIn('- boxb-ops is unreachable. Cause: boxb-ops: connection timed out',lines)
            self.assertIn('boxa-air  unreachable  unknown    -        -     SSH connection failed',lines)
            # The records of the unreachable boxb-ops are not read.
            # The dom0 history still gives the last update when the controller record is not read.
            self.assertIn('boxa-dom0  3.23.6  95        2026-10-08 03:43  manual  -                 update record not read',lines)
            self.assertIn('- `kk update boxa-dmz` to restart job '+'c'*24,lines);self.assertNotIn('`kk update boxc-iot`',output)
            self.assertIn('- `kk reboot boxb-dom0` to restart job '+'e'*24,lines)
            self.assertIn('boxa-dmz   -       -         -                 -       2026-11-06 21:20  unreachable; update failed: service step failed',lines)
            self.assertIn('- boxa-dmz is unreachable. Cause: no answer in 30 seconds',lines)
            self.assertIn('  - `boxa-ops:/var/lib/klokast/ops-nightly/x.log`',lines)
            self.assertIn('- Not shown: the controller is unreachable.',lines)
            self.assertIn('- `kk setup --controller boxa-ops` for missing credentials',lines)
            self.assertIn('- Instance: boxa-ops uses another desired state than your Instance checkout, so the reports '
                          'can be out of date. Run git pull in your Instance checkout. If they still differ, update the '
                          'controller copy, with its connector copies: `tailscale ssh smith@boxa-ops`, then '
                          '`cd src/klokast/klokast-box && ansible/bin/platform-instance sync`',lines)
            # The summary names each problem instead of a bare count.
            summary=lines[lines.index('# Summary')+2:-2]
            self.assertEqual(summary,['- 10 items need attention:',
                '  - boxb-ops is unreachable.',
                '  - The boxa-dmz update is failed: service step failed',
                '  - The boxb-dom0 reboot is interrupted.',
                '  - The nightly owner run of boxa on boxa-ops interrupted: the run stopped before it recorded a result; inspect the run log',
                '  - The nightly guardian run of boxb on boxa-ops failed: boxb: incomplete VM operation',
                '  - The guardian run of boxa-ops failed on boxb.',
                '  - boxa-dmz is unreachable (no answer in 30 seconds).',
                '  - boxa-ops misses a required credential.',
                '  - boxa-ops uses another Instance than your checkout.',
                '  - boxa-air is unreachable.',
                # A run outside its window can overlap the maintenance of another box.
                '- Warning: The nightly guardian run of boxb on boxa-ops started outside its maintenance window: '
                'a manual run, or a controller that its guardian has not yet replaced after a schedule change.',
                '- Warning: The nightly guardian run of boxb on boxa-ops ended after its maintenance window '
                '(2026-11-14 15:00 UTC). It can overlap the maintenance of the next box.'],output)
            # A controller whose guard reads another Instance needs attention.
            answers[('boxb-ops',tuple(guard))]=dict(authority_fixture.status('boxb',value),owned_boxes=['boxb','boxc'])
            code,output=run(directory);self.assertEqual(code,1)
            self.assertIn('boxb-ops reads another controller authority than your Instance checkout.',output)
            # A section alone that reads the controllers names the cause of an unreachable controller.
            answers[('boxb-ops',tuple(guard))]=RuntimeError('boxb-ops: connection timed out')
            output=io.StringIO()
            with contextlib.redirect_stdout(output),contextlib.redirect_stderr(output):
                code=self.client.main(['--instance',directory,'status','machines'])
            self.assertEqual(code,1);self.assertIn('- boxb-ops is unreachable. Cause: boxb-ops: connection timed out',output.getvalue().splitlines())
            self.assertIn('  - boxb-ops is unreachable.',output.getvalue().splitlines())
    def test_old_controller_placement_names_the_checkout_to_update(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'klokast-instance.json'
            path.write_text(json.dumps({'controllers':{'active':'boxa','standby':'boxb'}}))
            with self.assertRaisesRegex(ValueError,'old controllers form.*git -C '+directory+' pull --ff-only'):
                self.client.declared_controllers(directory)
            path.write_text(json.dumps({'controllers':['boxa','boxa']}))
            with self.assertRaisesRegex(ValueError,'klokast-instance.json: controllers must list distinct boxes'):
                self.client.declared_controllers(directory)
            path.write_text(json.dumps({'controllers':['boxb','boxa']}))
            self.assertEqual(self.client.declared_controllers(directory),['boxa','boxb'])

    def test_the_owner_runs_vm_work_and_the_guardian_runs_ops_router_and_dom0_work(self):
        with tempfile.TemporaryDirectory() as directory:
            self.declared(directory)
            for box,role,expected in (('boxa','vpn-egress','boxa'),('boxb','air','boxb'),('boxc','vpn-egress','boxa'),
                                      ('boxa','vpn-egress','boxa'),('boxa','ops','boxb'),('boxa','router','boxb'),
                                      ('boxb','router','boxa'),('boxb','dom0','boxa'),('boxc','dom0','boxa'),
                                      ('boxc','router','boxa')):
                with self.subTest(target=box+'-'+role):
                    self.assertEqual(self.client.executor(directory,box,role),expected)
            value=json.loads((Path(directory)/'klokast-instance.json').read_text())
            value.update(controllers=['boxa'])
            (Path(directory)/'klokast-instance.json').write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError,'boxa has no guardian'):self.client.executor(directory,'boxa','ops')
            with self.assertRaisesRegex(ValueError,'boxa has no guardian'):self.client.executor(directory,'boxa','router')

    def test_the_client_and_the_controller_name_the_same_guardian_roles(self):
        import platform_source
        self.assertEqual(self.client.GUARDED,platform_source.GUARDED_ROLES)

    def test_guardian_problems_name_each_failed_box(self):
        run={'state':'failed','guarded':[{'box':'boxb','state':'complete','ops_update':'replaced',
                                          'dom0':{'state':'complete'}},
                                         {'box':'boxc','state':'failed','error':'unfinished dom0 update'}]}
        self.assertEqual(self.client.guardian_issues(run,'boxa'),['The guardian run of boxa-ops failed on boxc.'])

class ControllerJobs(unittest.TestCase):
    def setUp(self):
        import air_image_update,vm_image_update
        self.job=vm_image_update;self.fresh=air_image_update
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        nightly=tempfile.TemporaryDirectory();self.addCleanup(nightly.cleanup);self.nightly=Path(nightly.name)
        for obj,name,kwargs in ((self.job.cycle,'ROOT',{'new':Path(temporary.name)}),
                (self.job.nightly_runs,'STATE',{'new':self.nightly}),
                (self.job.inputs,'update_checkout',{'return_value':'e'*40}),
                (self.job.cycle.source,'require_controller',{'return_value':None}),
                (self.job.cycle.source,'snapshot',{'return_value':authority_fixture.view('boxa',authority_fixture.instance(
                    airunners=['boxa-air','boxb-air'],
                    boxes=('boxa','boxb')) | {'boxes':{'boxa':{'vpn-egress':{'clients':[]}},'boxb':{}}})})):
            m=patch.object(obj,name,**kwargs);m.start();self.addCleanup(m.stop)
    def test_status_reports_the_published_stage_only_while_updating(self):
        import platform_maintenance
        directory=self.job.cycle.ROOT/('a'*24);directory.mkdir()
        record=dict(operation='a'*24,box='boxa',state='updating',reason='preparing and verifying the replacement image',created_at=1)
        (directory/'image-job.json').write_text(json.dumps(record))
        with patch.dict(os.environ,KLOKAST_PROGRESS=str(directory/'progress.json')):
            platform_maintenance.progress('image build: assemble the scriptless builder boot environment')
        self.assertEqual(self.job.status('boxa')['progress'],'image build: assemble the scriptless builder boot environment')
        (directory/'image-job.json').write_text(json.dumps(dict(record,state='complete')))
        self.assertNotIn('progress',self.job.status('boxa','a'*24))

    def test_status_keeps_the_recent_stages_so_a_short_stage_is_not_lost(self):
        import platform_maintenance
        directory=self.job.cycle.ROOT/('a'*24);directory.mkdir()
        (directory/'image-job.json').write_text(json.dumps(dict(operation='a'*24,box='boxa',state='updating',reason='x',created_at=1)))
        with patch.dict(os.environ,KLOKAST_PROGRESS=str(directory/'progress.json')), \
                patch.object(platform_maintenance,'PROGRESS_STAGES',2):
            for text in ('first','all 3 VMs are online','checking the health'):platform_maintenance.progress(text)
        record=self.job.status('boxa')
        self.assertEqual(record['progress'],'checking the health')
        self.assertEqual([text for _at,text in record['stages']],['all 3 VMs are online','checking the health'])

    def test_tasks_list_the_stage_and_task_of_each_running_job_for_kk_log(self):
        def job(operation,box,role,state,progress=None):
            directory=self.job.cycle.ROOT/operation;directory.mkdir()
            (directory/'image-job.json').write_text(json.dumps(dict(operation=operation,box=box,role=role,state=state,created_at=1)))
            if progress:(directory/'progress.json').write_text(json.dumps(progress))
        stage={'progress':'configuring the replacement boxa-ops','updated_at':1000.0,'stages':[]}
        job('a'*24,'boxa','ops','updating',dict(stage,task='ops-controller : Clone\nrepositories',task_at=1300.0))
        job('b'*24,'boxb','vpn-egress','updating',stage)  # A stage without a task yet.
        job('c'*24,'boxb','router','updating')  # The job has not published a stage yet.
        job('d'*24,'boxa','air','complete',dict(stage,task='x',task_at=1300.0))
        job('e'*24,'boxb','air','updating',dict(stage,task='x',task_at=1300.0))  # Its worker process ended.
        with patch.object(self.job.time,'time',return_value=1420.5), \
                patch.object(self.job,'running',side_effect=lambda operation:operation!='e'*24):
            self.assertEqual(self.job.tasks(),[{'subject':'boxa-ops','stage':'configuring the replacement boxa-ops',
                'task':'ops-controller : Clone repositories','stage_seconds':420,'task_seconds':120}])
            self.assertEqual(self.job.tasks('boxb'),[])
            self.assertEqual([row['subject'] for row in self.job.tasks('boxa-ops')],['boxa-ops'])

    def test_status_reports_the_task_that_the_playbook_publishes_for_the_current_stage(self):
        import platform_maintenance
        directory=self.job.cycle.ROOT/('a'*24);directory.mkdir()
        (directory/'image-job.json').write_text(json.dumps(dict(operation='a'*24,box='boxa',state='updating',reason='x',created_at=1)))
        play=directory/'play.yml'
        play.write_text('- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n'
                        '    - name: Install the   controller tools\n      ansible.builtin.debug: {msg: x}\n')
        repo=Path(__file__).resolve().parents[1]
        def run():
            result=subprocess.run(['ansible-playbook','-i','localhost,',str(play)],text=True,capture_output=True,timeout=120,
                env=dict(os.environ,ANSIBLE_CONFIG=str(repo/'ansible.cfg'),KLOKAST_PROGRESS=str(directory/'progress.json')))
            self.assertEqual(result.returncode,0,result.stderr+result.stdout)
        run()
        self.assertFalse((directory/'progress.json').exists())   # No stage yet: the plugin creates no file.
        with patch.dict(os.environ,KLOKAST_PROGRESS=str(directory/'progress.json')):
            platform_maintenance.progress('configuring the replacement boxa-ops')
        run()
        record=self.job.status('boxa')
        self.assertEqual((record['progress'],record['task']),('configuring the replacement boxa-ops','Install the controller tools'))
        self.assertEqual([text for _at,text in record['stages']],['configuring the replacement boxa-ops'])
        self.assertEqual([p.name for p in directory.iterdir() if p.name.startswith('.record-')],[])
        with patch.dict(os.environ,KLOKAST_PROGRESS=str(directory/'progress.json')):
            platform_maintenance.progress('running health checks on the replacement boxa-ops')
        self.assertNotIn('task',self.job.status('boxa'))     # A new stage removes the task of the previous stage.

    def test_list_shows_the_latest_job_of_each_target(self):
        def job(operation,**fields):
            directory=self.job.cycle.ROOT/operation;directory.mkdir()
            (directory/'image-job.json').write_text(json.dumps(dict(operation=operation,**fields)))
        job('a'*24,box='boxa',state='failed',error='old failure',created_at=1.5)            # superseded by a later job
        job('b'*24,box='boxa',state='complete',reason='update verified',created_at=2.5,changed_at=9.5)
        job('c'*24,box='boxa',role='vpn-egress',state='failed',error='x'*600,reason='stage',created_at=3.5)
        job('d'*24,box='boxb',role='vpn-egress',state='updating',reason='preparing the image',created_at=4.5)
        job('e'*24,box='boxb',role='router',state='waiting',reason='checking the lock',created_at=5.5)
        (self.job.cycle.ROOT/('f'*24)).mkdir()                                                  # maintenance record without a job
        with patch.object(self.job,'running',side_effect=lambda operation:operation=='d'*24):
            rows=self.job.latest()
        self.assertEqual(rows,[
            {'target':'boxa-air','operation':'b'*24,'state':'complete','created_at':2,'finished_at':9,'detail':'update verified'},
            {'target':'boxa-vpn-egress','operation':'c'*24,'state':'failed','created_at':3,'detail':'x'*500},
            {'target':'boxb-router','operation':'e'*24,'state':'interrupted','created_at':5,'detail':'checking the lock'},
            {'target':'boxb-vpn-egress','operation':'d'*24,'state':'updating','created_at':4,'detail':'preparing the image'}])
        self.job.cycle.source.require_controller.assert_called()

    def test_history_lists_each_job_and_each_machine_update_of_the_kept_runs(self):
        directory=self.job.cycle.ROOT/('a'*24);directory.mkdir()
        (directory/'image-job.json').write_text(json.dumps(dict(operation='a'*24,box='boxa',role='dom0',state='complete',
                                                                reboot=True,created_at=1.5,changed_at=9.5)))
        # An ended run has its kept record and its latest record; the history names each machine update once.
        ended={'id':'b'*24,'kind':'owner','box':'boxa','state':'complete','started':'2026-12-05T01:00:00Z','machines':[
            {'target':'boxa-vpn-egress','job':'c'*24,'state':'complete','started':'2026-12-05T01:00:05Z','finished':'2026-12-05T01:29:05Z'}]}
        for name in ('20261205T010000.000000Z-owner-boxa.json','owner-boxa.json'):(self.nightly/name).write_text(json.dumps(ended))
        # An older kept run of a plan; a newer run replaced its latest record.
        older=dict(ended,id='d'*24,plan='e'*24,started='2026-12-04T01:00:00Z',machines=[
            {'target':'boxa-air','job':'f'*24,'state':'failed','error':'image build failed','started':'2026-12-04T01:00:05Z',
             'finished':'2026-12-04T01:05:05Z'}])
        (self.nightly/'20261204T010000.000000Z-owner-boxa.json').write_text(json.dumps(older))
        # A running guardian run whose process ended: the history shows its updates as interrupted.
        stopped={'id':'1'*24,'kind':'guardian','box':'boxb','state':'running','pid':0,'started':'2026-12-06T02:00:00Z','machines':[
            {'target':'boxb-ops','job':'2'*24,'state':'running','started':'2026-12-06T02:00:05Z'},
            {'target':'boxb-dom0','job':'3'*24,'state':'queued'}]}
        (self.nightly/'guardian-boxb.json').write_text(json.dumps(stopped))
        rows=sorted(self.job.history(),key=lambda row:row['operation'])
        self.assertEqual(rows,[
            {'target':'boxb-ops','operation':'2'*24,'state':'interrupted','by':'nightly','run_started':1796522400,
             'detail':'','created_at':1796522405},
            {'target':'boxb-dom0','operation':'3'*24,'state':'interrupted','by':'nightly','run_started':1796522400,'detail':''},
            {'target':'boxa-dom0','operation':'a'*24,'state':'complete','created_at':1,'finished_at':9,'detail':'','reboot':True,'by':'manual'},
            {'target':'boxa-vpn-egress','operation':'c'*24,'state':'complete','by':'nightly','run_started':1796432400,'detail':'',
             'created_at':1796432405,'finished_at':1796434145},
            {'target':'boxa-air','operation':'f'*24,'state':'failed','by':'plan','run_started':1796346000,'detail':'image build failed',
             'created_at':1796346005,'finished_at':1796346305}])
        (self.nightly/'owner-boxa.json').write_text('{')
        with self.assertRaisesRegex(ValueError,'owner-boxa.json: Expecting'):self.job.history()

    def test_list_command_accepts_no_selector(self):
        tool=str(Path(__file__).resolve().parents[1]/'bin/vm-image-update')
        for arguments,message in ((['list','--box','boxa'],'list accepts no'),(['history','--role','air'],'history accepts no'),
                                  (['status'],'status needs --box and --role')):
            result=subprocess.run([sys.executable,tool,*arguments],capture_output=True,text=True)
            self.assertEqual(result.returncode,2);self.assertIn(message,result.stderr)

    def test_target_mismatch_cannot_overwrite_an_operation(self):
        with patch.object(self.job.subprocess,'Popen'):
            self.job.launch_job('boxa','a'*24)
            with self.assertRaisesRegex(RuntimeError,'another update target'):self.job.launch_job('boxb','a'*24)
            with self.assertRaisesRegex(RuntimeError,'another update target'):self.job.launch_job('boxa','a'*24,'vpn-egress')
    def test_start_selects_the_operation_and_refuses_one_from_the_request(self):
        tool=str(Path(__file__).resolve().parents[1]/'bin/vm-image-update')
        result=subprocess.run([sys.executable,tool,'start','--box','boxa','--role','air','--operation','a'*24],capture_output=True,text=True)
        self.assertEqual(result.returncode,1);self.assertIn('start selects the job of the target',result.stderr)
    def test_request_uses_the_common_target_authority(self):
        with patch.object(self.job.subprocess,'Popen') as launch:
            with self.assertRaisesRegex(RuntimeError,'belong to its guardian boxb-ops'):self.job.start('boxa','ops')
            with self.assertRaisesRegex(RuntimeError,'belongs to boxb-ops'):self.job.start('boxb','air')
            with self.assertRaisesRegex(RuntimeError,'VPN gateway is not declared'):self.job.start('boxb','vpn-egress')
            with self.assertRaisesRegex(RuntimeError,'not declared'):self.job.start('boxc','air')
            for role in ('bak','dmz','iot','usr'):
                with self.assertRaisesRegex(RuntimeError,'service target is not declared'):self.job.start('boxa',role)
            launch.assert_not_called()
            record=self.job.start('boxb','ops')
        self.assertEqual((record['role'],record['reason'],record['request']),('ops','checking that no other update work is ongoing','new'))
        self.assertEqual(launch.call_args.args[0][2:],['worker','--box','boxb','--role','ops','--operation',record['operation']])
    def test_roles_on_one_box_have_separate_jobs(self):
        with patch.object(self.job.subprocess,'Popen'):
            record=self.job.start('boxa','vpn-egress')
        self.assertEqual(self.job.status('boxa')['state'],'absent')
        self.assertEqual(self.job.status('boxa',role='vpn-egress')['operation'],record['operation'])
    def test_completed_job_is_not_relaunched_and_a_new_request_starts_a_new_job(self):
        directory=self.job.cycle.ROOT/('a'*24);directory.mkdir()
        (directory/'image-job.json').write_text(json.dumps({'state':'complete','box':'boxa','operation':'a'*24,'created_at':1}))
        with patch.object(self.job.subprocess,'Popen') as launch:
            record,launched=self.job.launch_job('boxa','a'*24)
            self.assertEqual((record['state'],launched),('complete',False));launch.assert_not_called()
            record=self.job.start('boxa')
        self.assertEqual(record['request'],'new');self.assertNotEqual(record['operation'],'a'*24)
    def test_a_request_refuses_a_target_whose_job_runs(self):
        import fcntl
        directory=self.job.cycle.ROOT/('a'*24);directory.mkdir()
        record=dict(state='updating',box='boxa',operation='a'*24,created_at=1,progress='image build: run the boot tests')
        (directory/'image-job.json').write_text(json.dumps(record))
        with (directory/'worker.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            with patch.object(self.job.subprocess,'Popen') as launch:
                with self.assertRaises(RuntimeError) as refused:self.job.start('boxa')
                launch.assert_not_called()
                self.job.inputs.update_checkout.assert_not_called()
        self.assertEqual(str(refused.exception),'not started: the update job of boxa-air is updating (image build: run the boot tests). '
                         'Follow it with `kk log -f boxa-air`. Cancel it with `kk update --cancel '+'a'*24+'`')
        self.assertEqual([p.name for p in self.job.cycle.ROOT.iterdir() if p.is_dir()],['a'*24])
    def test_a_request_refuses_a_target_that_a_running_nightly_run_updates_now_or_later(self):
        from test_ops_nightly import nightly_process
        process=contextlib.ExitStack();pid=process.enter_context(nightly_process());self.addCleanup(process.close)
        (self.nightly/'owner-boxa.json').write_text(json.dumps({'state':'running','kind':'owner','box':'boxa','id':'c'*24,'pid':pid,
            'started':'2026-12-06T01:00:00Z','machines':[{'target':'boxa-vpn-egress','job':'d'*24,'state':'complete'},
                                                         {'target':'boxa-air','job':'e'*24,'state':'queued'}]}))
        with patch.object(self.job.subprocess,'Popen') as launch:
            with self.assertRaisesRegex(RuntimeError,'^not started: the nightly owner run of boxa, which started at '
                                        '2026-12-06T01:00:00Z, will update boxa-air\\. Cancel this update with `kk update --cancel '+
                                        'e'*24+'`\\. Cancel the whole nightly run with `kk update --cancel '+'c'*24+'`$'):
                self.job.start('boxa','air')
            launch.assert_not_called()
            # A machine that the run updated already, or that it does not update, starts.
            self.assertEqual(self.job.start('boxa','vpn-egress')['request'],'new')
    def test_cancel_selects_a_job_or_a_nightly_update_by_its_id(self):
        self.assertEqual(self.job.cancel('a'*24),{'state':'absent','operation':'a'*24})
        with patch.object(self.job.nightly_runs,'cancel',return_value=({'id':'c'*24,'kind':'owner','box':'boxb'},
                                                                        {'target':'boxb-air','job':'e'*24})) as nightly:
            self.assertEqual(self.job.cancel('e'*24),{'state':'cancel requested','nightly':True,'operation':'e'*24,'run':'c'*24,
                                                      'kind':'owner','box':'boxb','target':'boxb-air'})
        nightly.assert_called_once_with('e'*24)
        tool=str(Path(__file__).resolve().parents[1]/'bin/vm-image-update')
        for arguments in (['cancel'],['cancel','--box','boxa','--role','air'],['cancel','--operation','a'*24,'--box','boxa']):
            result=subprocess.run([sys.executable,tool,*arguments],capture_output=True,text=True)
            self.assertEqual(result.returncode,2);self.assertIn('cancel needs --operation ID and no --box or --role',result.stderr)
    def test_request_restarts_the_failed_or_interrupted_job_with_its_operation(self):
        # Only the operation of the failed job holds its recorded VM transaction.
        for state,previous,role,operation in (('failed','failed','vpn-egress','a'*24),('updating','interrupted','air','b'*24)):
            with self.subTest(state=state):
                directory=self.job.cycle.ROOT/operation;directory.mkdir()
                (directory/'image-job.json').write_text(json.dumps(
                    dict(state=state,box='boxa',role=role,operation=operation,created_at=1,error='old failure')))
                with patch.object(self.job.subprocess,'Popen') as launch:
                    record=self.job.start('boxa',role)
                self.assertEqual((record['operation'],record['request'],record['previous'],record['state']),
                                 (operation,'restarted',previous,'waiting'))
                self.assertEqual(launch.call_args.args[0][-1],operation)

    def test_failed_dom0_job_whose_transaction_ended_gets_a_new_operation(self):
        import dom0_updates,shutil
        with tempfile.TemporaryDirectory() as d, patch.object(dom0_updates,'STATE',Path(d)), \
                patch.object(dom0_updates,'authority'), patch.object(self.job.subprocess,'Popen'):
            directory=self.job.cycle.ROOT/('a'*24);directory.mkdir()
            (directory/'image-job.json').write_text(json.dumps(
                dict(state='failed',box='boxa',role='dom0',operation='a'*24,created_at=1,error='rolled back')))
            (Path(d)/('a'*24)).mkdir()
            # A failed job with a pending host transaction restarts with its operation.
            self.assertEqual(self.job.start('boxa','dom0')['operation'],'a'*24)
            (directory/'image-job.json').write_text(json.dumps(
                dict(state='failed',box='boxa',role='dom0',operation='a'*24,created_at=1,error='rolled back')))
            for state in ('rolled-back','aborted'):
                (Path(d)/('a'*24)/'abort-result.json').write_text(json.dumps({'state':state}))
                record=self.job.start('boxa','dom0')
                self.assertEqual(record['request'],'new');self.assertNotEqual(record['operation'],'a'*24)
                for path in self.job.cycle.ROOT.glob('*/image-job.json'):
                    if path.parent.name!='a'*24:shutil.rmtree(path.parent)

    def test_new_worker_starts_after_controller_source_update(self):
        with patch.object(self.job.subprocess,'Popen',side_effect=lambda *a,**k:
                self.job.inputs.update_checkout.assert_called_once_with(self.job.cycle.source.REPO)):
            self.job.start('boxa')

    def test_source_failure_does_not_launch_or_replace_a_failed_job_record(self):
        directory=self.job.cycle.ROOT/('a'*24);directory.mkdir()
        path=directory/'image-job.json'
        record=dict(state='failed',box='boxa',operation='a'*24,created_at=1,error='old failure')
        path.write_text(json.dumps(record))
        self.job.inputs.update_checkout.side_effect=RuntimeError('preserve local changes')
        with patch.object(self.job.subprocess,'Popen') as launch:
            with self.assertRaisesRegex(RuntimeError,'preserve local changes'):
                self.job.start('boxa')
            launch.assert_not_called()
        self.assertEqual(json.loads(path.read_text()),record)

    def test_versions_compare_numerically_and_reject_unverified_channels(self):
        import codex_artifact
        self.assertGreater(codex_artifact.version('0.170.0'),codex_artifact.version('0.99.9'))
        with self.assertRaisesRegex(RuntimeError,'unsupported'):
            self.fresh.require_current('boxa-air',{'codex':'0.170.0-alpha'},installed={})

    def test_pre_shutdown_freshness_check_stops_when_metadata_is_rate_limited(self):
        import github_metadata
        with patch.object(github_metadata,'fetch',side_effect=RuntimeError('GitHub metadata is rate limited')) as fetch, \
                patch.object(self.fresh.subprocess,'run') as remote:
            with self.assertRaisesRegex(RuntimeError,'rate limited'):
                self.fresh.require_current('boxa-air',{'codex':'1.2.3'})
        fetch.assert_called_once_with('codex-stable');remote.assert_not_called()

    def test_fenced_runner_uses_its_frozen_versions_without_a_connection(self):
        import github_metadata, codex_artifact
        with patch.object(github_metadata,'fetch',return_value={}),patch.object(codex_artifact,'selection',return_value={'version':'1.2.3'}), \
                patch.object(self.fresh.subprocess,'run') as remote:
            self.fresh.require_current('boxa-air',{'codex':'1.2.3'},installed={'codex':['1.2.3']})
            with self.assertRaisesRegex(RuntimeError,'downgrade Codex'):
                self.fresh.require_current('boxa-air',{'codex':'1.2.3'},installed={'codex':['1.3.0'],'claude':[]})
            with self.assertRaisesRegex(RuntimeError,'names no harness'):
                self.fresh.require_current('boxa-air',{})
        remote.assert_not_called()

    def test_installed_versions_come_from_the_named_runner(self):
        import github_metadata, codex_artifact, claude_artifact
        answer=Mock(returncode=0,stdout=json.dumps({'codex':['codex-cli 1.2.4\n'],'claude':['2.1.3 (Claude Code)\n']}))
        with patch.object(codex_artifact,'latest',return_value='1.2.3'),patch.object(claude_artifact,'latest',return_value='2.1.3'), \
                patch.object(self.fresh.subprocess,'run',return_value=answer) as remote:
            with self.assertRaisesRegex(RuntimeError,'downgrade Codex'):
                self.fresh.require_current('boxa-air-test',{'codex':'1.2.3','claude':'2.1.3-r1'})
        self.assertIn('agent@boxa-air-test',remote.call_args.args[0])
        # The script that the runner gets is valid shell and Python, and reads the real programs.
        script=remote.call_args.kwargs['input']
        self.assertEqual(json.loads(REAL_RUN(['sh','-s'],input=script.replace('/usr/local/bin/','/nonexistent/').replace('/usr/bin/claude','/nonexistent/claude').replace('/home/agent/','/nonexistent/'),
            capture_output=True,text=True,check=True).stdout),{'codex':[],'claude':[]})

class NightlyJobs(unittest.TestCase):
    """A nightly run does the job of kk update for each VM, in its own process (JOBS-1, JOBS-2)."""
    class Run:
        """The control that a nightly run gives to its jobs."""
        run='c'*24;frozen=True;idle_wait=7200;locks_held=False
        def __init__(self):self.requested=False;self.changing=False;self.calls=[]
        def check(self):
            if self.requested and not self.changing:raise nightly_runs.Cancelled('job '+'b'*24+' was cancelled on request')
        def before_change(self):self.check();self.changing=True;self.calls.append('changing')
        def unchanged(self):self.changing=False;self.calls.append('unchanged')

    def setUp(self):
        import vm_image_update as job,guardian_locks
        self.job=job;self.run_control=self.Run()
        context=patch.dict(os.environ);context.start();self.addCleanup(context.stop)
        os.environ.pop('KLOKAST_PROGRESS',None)
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup);self.root=Path(temporary.name)/'jobs';self.root.mkdir()
        self.nightly=Path(temporary.name)/'nightly';self.nightly.mkdir()
        self.path=self.root/('b'*24)/'image-job.json'
        for target,name,kwargs in ((job.cycle,'ROOT',{'new':self.root}),(nightly_runs,'STATE',{'new':self.nightly}),
                (job.cycle.source,'require_controller',{}),(job.cycle.source,'snapshot',{'return_value':{}}),
                (guardian_locks,'guardian_work',{'return_value':None}),
                (job.inputs,'moved',{'return_value':''}),(job.inputs,'update_checkout',{}),(job.os,'execv',{}),
                (job.cycle.runtime,'vm_update_installation_lock',{'side_effect':lambda **_:contextlib.nullcontext()}),
                (job.cycle.service,'step',{'return_value':{'installed':{'image':'old'}}}),
                (job.air_maintenance,'remote',{'return_value':{'idle':True}}),
                (job.cycle,'step',{'return_value':{'state':'complete','replaced':False,'image':'old'}})):
            context=patch.object(target,name,**kwargs);setattr(self,'mock_'+name,context.start());self.addCleanup(context.stop)
        # Two objects have a step function; the last one is the update.
        self.update=job.cycle.step

    def do(self,role='air'):
        with contextlib.redirect_stderr(io.StringIO()):return self.job.run_job('boxa',role,'b'*24,self.run_control)

    def record(self,**fields):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(dict(dict(operation='b'*24,box='boxa',role='air',created_at=1),**fields)))

    def live_run(self,state='running'):
        """Record a nightly run that does the job now, in a process that lives until the returned context closes."""
        from test_ops_nightly import nightly_process
        process=contextlib.ExitStack();pid=process.enter_context(nightly_process());self.addCleanup(process.close)
        (self.nightly/'owner-boxa.json').write_text(json.dumps({'state':'running','kind':'owner','box':'boxa','id':'c'*24,'pid':pid,
            'machines':[{'target':'boxa-air','job':'b'*24,'state':state}]}))
        return process

    def test_the_job_keeps_the_source_of_the_run_and_returns_the_result(self):
        def update(*_args,**_kwargs):
            self.assertEqual(os.environ['KLOKAST_PROGRESS'],str(self.path.parent/'progress.json'))
            return {'state':'complete','replaced':False,'image':'old'}
        self.update.side_effect=update
        self.assertEqual(self.do(),{'state':'complete','replaced':False,'image':'old',
            'reason':'image and configuration unchanged; health checks passed'})
        self.update.assert_called_once_with('update','boxa','b'*24,'air',lock_held=True,before_change=self.run_control.before_change)
        self.mock_update_checkout.assert_not_called();self.mock_execv.assert_not_called()
        saved=json.loads(self.path.read_text())
        self.assertEqual((saved['state'],saved['run'],saved['checks']),('complete','c'*24,['Discussions on boxa-air are not active: OK',
            'No other update work is ongoing: OK','The guardian of boxa does not work on boxa: OK']))
        # The later steps of the run are not stages of this job.
        self.assertNotIn('KLOKAST_PROGRESS',os.environ)

    def test_a_guardian_run_holds_the_peer_locks_for_its_router_and_ops_jobs(self):
        import guardian_locks
        view=authority_fixture.view('boxb',authority_fixture.instance(airunners=[],boxes=('boxa','boxb')))
        for held in (True,False):
            self.run_control.locks_held=held
            for role in ('router','ops'):
                with self.subTest(role=role,held=held),patch.object(self.job.cycle.source,'snapshot',return_value=view), \
                        patch.object(guardian_locks,'hold',side_effect=lambda *_,**__:contextlib.nullcontext()) as hold:
                    self.assertEqual(self.do(role)['state'],'complete')
                self.assertEqual(hold.call_count,0 if held else 1)
        # The guardian of the box does this work, so the job does not ask it.
        self.mock_guardian_work.assert_not_called()

    def test_the_run_and_not_the_job_checks_the_machine(self):
        with patch('update_checks.after_update') as check:self.assertEqual(self.do()['state'],'complete')
        check.assert_not_called()

    def test_the_run_and_not_the_job_records_the_end_event(self):
        with patch.object(self.job.events,'record') as event:
            self.do()
            messages=[c.args[1] for c in event.call_args_list]
            self.assertTrue(any(': updating: ' in m for m in messages),messages)
            self.assertFalse(any(': complete' in m for m in messages),messages)

    def test_a_moved_checkout_stops_the_job_before_the_vm_changes(self):
        self.mock_moved.return_value='/src from aaaaaaaaaaaa to dddddddddddd'
        result=self.do()
        self.assertEqual(result['state'],'skipped')
        self.assertIn('the controller source moved during the nightly run: /src from aaaaaaaaaaaa to dddddddddddd',result['reason'])
        self.update.assert_not_called();self.assertEqual(json.loads(self.path.read_text())['state'],'cancelled')

    def test_a_busy_runner_is_skipped_after_the_bound_of_the_run(self):
        self.mock_remote.return_value={'idle':False,'attached':0,'busy_pids':[7]}
        clock=iter(range(0,10**6,600))
        with patch.object(self.job.time,'sleep'),patch.object(self.job.time,'monotonic',side_effect=lambda:next(clock)):
            result=self.do()
        self.assertEqual((result['state'],result['reason']),('skipped','stopped after 120 minutes: Discussions or other work on boxa-air are '
            'active. The update did not change the VM. When the runner is idle, start a new job with `kk update boxa-air`'))
        self.update.assert_not_called()

    def test_a_new_attempt_starts_in_the_process_of_the_run(self):
        ended={'state':'abandoned','operation_id':'a'*24,'reason':'VM operation '+'a'*24+' ended before the new boxa-air started'}
        self.update.side_effect=[ended,{'state':'skipped','reason':self.job.RUNNER_BUSY},{'state':'complete','replaced':True}]
        self.assertEqual(self.do()['state'],'complete')
        self.assertEqual(self.update.call_count,3);self.mock_execv.assert_not_called()
        self.assertEqual(self.run_control.calls,['unchanged'])
        self.assertEqual(len(json.loads(self.path.read_text())['checks']),3)

    def test_an_interrupted_job_resumes_and_can_no_longer_be_cancelled(self):
        self.record(state='updating',run='9'*24)
        (self.path.parent/'update-air.json').write_text(json.dumps({'vm_operation':'a'*24}))
        self.assertEqual(self.job.nightly_job('boxa','air'),('b'*24,None))
        def update(*_args,**_kwargs):
            self.run_control.requested=True;self.run_control.check()
            return {'state':'complete'}
        self.update.side_effect=update
        self.assertEqual(self.do()['state'],'complete')
        # The recorded VM operation needs no idle runner and no new source.
        self.mock_remote.assert_not_called();self.mock_moved.assert_not_called()
        self.assertEqual(self.run_control.calls,['changing'])

    def test_a_cancel_before_the_start_keeps_the_job_that_can_resume(self):
        self.record(state='failed',error='boxa-dom0 did not answer')
        (self.path.parent/'update-air.json').write_text(json.dumps({'vm_operation':'a'*24}))
        self.run_control.requested=True
        self.assertEqual(self.do()['state'],'cancelled')
        self.assertEqual(json.loads(self.path.read_text())['state'],'failed')
        self.assertEqual(self.job.nightly_job('boxa','air'),('b'*24,None))

    def test_a_cancel_during_the_image_build_stops_the_job_before_the_change(self):
        def update(*_args,before_change,**_kwargs):
            self.run_control.requested=True;before_change();raise AssertionError('the VM change must not start')
        self.update.side_effect=update
        result=self.do('vpn-egress')
        self.assertEqual((result['state'],result['reason']),
                         ('cancelled','job '+'b'*24+' was cancelled on request before the update changed the VM'))
        self.assertEqual(json.loads(self.path.read_text())['state'],'cancelled')

    def test_a_failed_job_fails_the_run_and_the_next_update_continues_it(self):
        (self.path.parent).mkdir()
        (self.path.parent/'update-air.json').write_text(json.dumps({'vm_operation':'a'*24}))
        self.update.side_effect=RuntimeError('the candidate did not pass; resume with: ansible/bin/platform-update update --box boxa --role air '
                                             '--resume '+'a'*24)
        with self.assertRaisesRegex(RuntimeError,'^the candidate did not pass$'):self.do()
        self.assertEqual(json.loads(self.path.read_text())['error'],'the candidate did not pass')
        self.assertEqual(self.job.nightly_job('boxa','air'),('b'*24,None))
        # kk update continues it too; its record is then the record of a requested job.
        view=authority_fixture.view('boxa',authority_fixture.instance(airunners=['boxa-air'],boxes=('boxa','boxb')))
        with patch.object(self.job.cycle.source,'snapshot',return_value=view),patch.object(self.job.subprocess,'Popen'):
            record=self.job.start('boxa','air')
        self.assertEqual((record['operation'],record['request']),('b'*24,'restarted'));self.assertNotIn('run',record)

    def test_the_run_leaves_a_target_to_its_requested_job(self):
        self.assertRegex(self.job.nightly_job('boxa','air')[0],'^[0-9a-f]{24}$')
        self.record(state='updating')
        with patch.object(self.job,'running',return_value=True):
            self.assertEqual(self.job.nightly_job('boxa','air'),(None,'the update job '+'b'*24+' of boxa-air runs now'))
        self.assertEqual(self.job.nightly_job('boxa','air'),('b'*24,None))

    def test_the_run_records_list_its_jobs_and_a_cancel_goes_to_the_run(self):
        self.record(state='updating',run='c'*24)
        process=self.live_run()
        self.assertEqual(self.job.jobs(),[])
        self.assertTrue(self.job.live(json.loads(self.path.read_text())))
        self.assertEqual(self.job.cancel('b'*24),{'state':'cancel requested','nightly':True,'operation':'b'*24,'run':'c'*24,'kind':'owner',
                                                  'box':'boxa','target':'boxa-air'})
        self.assertTrue((self.nightly/('cancel-'+'b'*24)).exists());self.assertFalse((self.path.parent/self.job.CANCEL).exists())
        # Without its run, the job is interrupted: a cancel ends it, except when it recorded a VM operation.
        process.close()
        self.assertFalse(self.job.live(json.loads(self.path.read_text())))
        (self.path.parent/'update-air.json').write_text(json.dumps({'vm_operation':'a'*24}))
        with self.assertRaisesRegex(RuntimeError,'resumes a recorded VM operation'):self.job.cancel('b'*24)
        (self.path.parent/'update-air.json').unlink()
        self.assertEqual(self.job.cancel('b'*24)['state'],'cancelled')

    def test_a_run_waits_for_the_shared_lock_for_a_bounded_time(self):
        clock=iter((0,60,7200))
        with patch.object(self.job.time,'monotonic',side_effect=lambda:next(clock)),patch('guardian_locks.holder',return_value='process 7'):
            waiting=self.job.lock_waiting(self.path,dict(operation='b'*24,box='boxa',role='air',state='waiting'),self.run_control)
            self.path.parent.mkdir();waiting()
            self.assertIn('process 7 runs on this controller',json.loads(self.path.read_text())['reason'])
            with self.assertRaisesRegex(RuntimeError,'the shared update lock was busy for 120 minutes: process 7'):waiting()


class PendingImageJob(unittest.TestCase):
    def tearDown(self):
        # The worker arms a real twelve-hour job alarm. A test that does not
        # patch signal.alarm leaves it armed, and it fires in a later test.
        import signal
        self.assertEqual(signal.alarm(0), 0, 'a worker test left its job alarm armed; patch signal.alarm')

    def setUp(self):
        # The worker names its progress file in its own environment.
        context=patch.dict(os.environ);context.start();self.addCleanup(context.stop)
        import vm_image_update as job
        import update_checks
        context=patch.object(update_checks,'after_update',return_value=[]);self.after_update=context.start();self.addCleanup(context.stop)
        # The controller checkout is already at upstream main unless a test moves it.
        for name in ('revision','update_checkout'):
            context=patch.object(job.inputs,name,return_value='c'*40);context.start();self.addCleanup(context.stop)
        # The guardian of the box does not work on it unless a test says so.
        import guardian_locks
        for target,name,value in ((guardian_locks,'guardian_work',None),(job.cycle.source,'snapshot',{})):
            context=patch.object(target,name,return_value=value);context.start();self.addCleanup(context.stop)

    def test_worker_restarts_on_source_that_moved_while_it_waited(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',created_at=time.time()-3600)))
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'),patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm') as alarm, \
                    patch.object(job.air_maintenance,'remote',return_value={'idle':True}), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.inputs,'update_checkout',return_value='d'*40), \
                    patch.object(job.os,'execv') as execv,patch.object(job.cycle,'step') as update, \
                    contextlib.redirect_stderr(io.StringIO()):
                job.worker('boxa','b'*24)
            update.assert_not_called()
            # The restarted worker keeps the twelve-hour bound of the job, not a new one.
            self.assertLessEqual(alarm.call_args.args[0],43200-3600)
            self.assertEqual(execv.call_args.args[1][-7:],['worker','--box','boxa','--role','air','--operation','b'*24])
            saved=json.loads(path.read_text())
            self.assertEqual(saved['state'],'waiting')
            self.assertIn('controller source moved to '+'d'*12,saved['reason'])

    def test_pending_replacement_resumes_without_requiring_an_accepted_generation(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            (directory/'update-air.json').write_text(json.dumps({'vm_operation':'a'*24}))
            record={'state':'failed','operation':'b'*24,'box':'boxa','created_at':1}
            with patch.object(job,'status',return_value=record),patch.object(job.cycle,'ROOT',Path(d)), \
                    patch.object(job.cycle.source,'require_controller'),patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.cycle.service,'step',return_value={'installed':None,'pending':[{'operation_id':'a'*24}]}) as probe, \
                    patch.object(job.cycle,'step',return_value={'state':'complete'}) as resume:
                job.worker('boxa','b'*24)
            probe.assert_not_called()
            resume.assert_called_once_with('update','boxa','b'*24,'air',lock_held=True,before_change=ANY)
            self.assertEqual(json.loads((directory/'image-job.json').read_text())['state'],'complete')

    def test_ended_vm_attempt_restarts_the_worker_for_a_new_attempt(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            (directory/'update-air.json').write_text(json.dumps({'vm_operation':'a'*24}))
            path=directory/'image-job.json'
            path.write_text(json.dumps({'state':'failed','operation':'b'*24,'box':'boxa','created_at':time.time()}))
            ended={'state':'abandoned','operation_id':'a'*24,'reason':'VM operation '+'a'*24+' ended before the new boxa-air started'}
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.cycle,'step',return_value=ended),patch.object(job.os,'execv') as execv, \
                    contextlib.redirect_stderr(io.StringIO()):
                job.worker('boxa','b'*24)
            # The new worker waits for an idle runner and fresh source again.
            self.assertEqual(execv.call_args.args[1][-7:],['worker','--box','boxa','--role','air','--operation','b'*24])
            saved=json.loads(path.read_text())
            self.assertEqual(saved['state'],'waiting');self.assertIn('ended before the new boxa-air started; starting a new attempt',saved['reason'])

    def test_failed_job_error_names_no_controller_resume_command_for_its_own_vm_operation(self):
        import vm_image_update as job
        with tempfile.TemporaryDirectory() as d:
            saved=Path(d)/'update-air.json';saved.write_text(json.dumps({'vm_operation':'a'*24}))
            hint='; resume with: ansible/bin/platform-update update --box boxa --role air --resume '
            self.assertEqual(job.job_error(RuntimeError('frozen service execution failed'+hint+'a'*24),saved,'boxa','air'),
                             'frozen service execution failed')
            # Another operation keeps its command: this job does not resume it.
            self.assertIn(hint+'c'*24,job.job_error(RuntimeError('pending'+hint+'c'*24),saved,'boxa','air'))

    def test_worker_waits_for_the_shared_lock_and_publishes_the_reason(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            record=dict(state='waiting',operation='b'*24,box='boxa',created_at=1)
            path.write_text(json.dumps(record))
            def lock(*,wait=False,waiting=None):
                self.assertTrue(wait);self.assertTrue(callable(waiting))
                saved=json.loads(path.read_text())
                self.assertEqual(saved['reason'],'checking that no other update work is ongoing')
                self.assertEqual(saved['checks'],['Discussions on boxa-air are not active: OK'])
                return contextlib.nullcontext()
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.air_maintenance,'remote',return_value={'idle':True}), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',side_effect=lock), \
                    patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                    patch.object(job.cycle,'step',side_effect=lambda *a,**k:(
                        self.assertEqual(os.environ['KLOKAST_PROGRESS'],str(directory/'progress.json')) or
                        {'state':'complete','workspace':'not restored: checkpoint missing'})) as update:
                job.worker('boxa','b'*24)
            update.assert_called_once_with('update','boxa','b'*24,'air',lock_held=True,before_change=ANY)
            self.assertEqual(json.loads(path.read_text())['state'],'complete')
            self.assertEqual(json.loads(path.read_text())['reason'],'update of boxa-air is complete; tmux workspace not restored: checkpoint missing')
            self.assertEqual(json.loads(path.read_text())['checks'][-2:],['No other update work is ongoing: OK','The guardian of boxa does not work on boxa: OK'])

    def test_a_job_that_waits_for_the_shared_lock_names_its_holder_and_stops_on_cancel(self):
        import vm_image_update as job
        import signal
        holder=('process 7, started 2026-12-07T09:18:40Z, holds /var/lib/klokast/updates/operation.lock: /usr/bin/python3 '
                '/home/smith/src/klokast/klokast-box/ansible/bin/vm-image-update worker --box boxb --role ops --operation '+'d'*24)
        reasons=[]
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',role='vpn-egress',created_at=1)))
            def lock(*,wait=False,waiting=None):
                # The holder is reported once; then a cancel request stops the wait.
                waiting();waiting();reasons.append(json.loads(path.read_text())['reason'])
                (directory/job.CANCEL).touch();waiting()
                return contextlib.nullcontext()
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch('guardian_locks.holder',return_value=holder) as read, \
                    patch.object(job.events,'record') as event, \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',side_effect=lock), \
                    patch.object(job.cycle,'step') as update:
                job.worker('boxa','b'*24,'vpn-egress')
            update.assert_not_called()
            self.assertEqual(read.call_count,2)
            self.assertEqual(reasons,['the update job '+'d'*24+' of boxb-ops runs on this controller; this job starts when it ends'])
            self.assertEqual(sum('runs on this controller' in c.args[1] for c in event.call_args_list),1)
            saved=json.loads(path.read_text())
            self.assertEqual((saved['state'],saved['reason']),('cancelled','cancelled on request before the update changed the VM'))
            self.assertNotIn('No other update work is ongoing: OK',saved['checks'])

    def test_ops_job_holds_the_locks_of_the_guarded_controller_until_it_ends(self):
        import vm_image_update as job
        import signal
        order=[]
        @contextlib.contextmanager
        def hold(box,caller,check=None,waiting=None):
            order.append(('lock',box,caller));yield;order.append('unlock')
        @contextlib.contextmanager
        def lock(*,wait=False,waiting=None):
            order.append('operation lock');yield;order.append('operation unlock')
        view={'instance':{'controllers':['boxa','boxb']},'controllers':{'local':'boxb'}}
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',role='ops',created_at=1)))
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(job.cycle.source,'snapshot',return_value=view),patch('guardian_locks.hold',side_effect=hold), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',side_effect=lock), \
                    patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                    patch.object(job.cycle,'step',side_effect=lambda *a,**k:order.append('update') or {'state':'complete'}):
                job.worker('boxa','b'*24,'ops')
            self.assertEqual(order,[('lock','boxa','boxb'),'operation lock','update','operation unlock','unlock'])
            saved=json.loads(path.read_text())
            self.assertEqual(saved['state'],'complete')
            self.assertEqual(saved['checks'][0],'boxa-ops has no nightly run and no update operation: OK')

    def test_the_waiting_reason_names_the_process_that_holds_a_lock(self):
        import vm_image_update as job
        import signal
        holder='boxa-ops process 7, started 2026-12-06T01:00:00Z, holds /var/lib/klokast/ops-nightly/run.lock: python3 ops-controller-nightly --box boxa'
        reasons=[]
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',role='ops',created_at=1)))
            @contextlib.contextmanager
            def hold(box,caller,check=None,waiting=None):
                waiting(holder);reasons.append(json.loads(path.read_text())['reason']);yield
            view={'instance':{'controllers':['boxa','boxb']},'controllers':{'local':'boxb'}}
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(job.cycle.source,'snapshot',return_value=view),patch('guardian_locks.hold',side_effect=hold), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                    patch.object(job.cycle,'step',return_value={'state':'complete'}):
                job.worker('boxa','b'*24,'ops')
        self.assertEqual(reasons,['waiting until boxa-ops has no nightly run and no update operation; '+holder])

    def test_a_requested_job_checks_its_machine_before_it_ends(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/('b'*24)/'image-job.json';path.parent.mkdir()
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',role='vpn-egress',created_at=time.time())))
            locked=[];states=[]
            @contextlib.contextmanager
            def lock(**_):
                locked.append(1);yield
                locked.pop()
            def check(box,role):
                states.append((box,role,json.loads(path.read_text())['state'],len(locked)));return ['Health check: Service: stopped']
            self.after_update.side_effect=check
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',side_effect=lock), \
                    patch.object(job.events,'record') as event, \
                    patch.object(job.cycle,'step',return_value={'state':'complete','warnings':['old kernel']}):
                job.worker('boxa','b'*24,'vpn-egress')
            saved=json.loads(path.read_text())
        # The client stops at the state complete, and the check does not hold the shared update lock.
        self.assertEqual(states,[('boxa','vpn-egress','updating',0)])
        self.assertEqual((saved['state'],saved['result']['warnings']),('complete',['old kernel','Health check: Service: stopped']))
        self.assertIn(('boxa-vpn-egress','Warning: Health check: Service: stopped'),[c.args for c in event.call_args_list])

    def test_fenced_runner_needs_no_idle_check_or_migration(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',created_at=time.time())))
            fenced={'installed':None,'failed':{'operation_id':'f'*24,'requested_configuration':{}},'assignment':{'operation_id':'f'*24,'stage':'failed'}}
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.air_maintenance,'remote') as remote, \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.inputs,'update_checkout',return_value=None),patch.object(job.inputs,'revision',return_value=None), \
                    patch.object(job.cycle.service,'step',return_value=fenced), \
                    patch.object(job.cycle,'step',return_value={'state':'complete'}) as update:
                job.worker('boxa','b'*24)
            remote.assert_not_called();update.assert_called_once()
            saved=json.loads(path.read_text())
            self.assertEqual(saved['state'],'complete')
            self.assertEqual(saved['checks'][0],'boxa-air is fenced after a failed update, so no agent runs on it: OK')

    def test_worker_names_the_blocking_activity(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',created_at=1)))
            seen=[]
            def sleep(_seconds):
                record=json.loads(path.read_text())
                # The wait checks for a cancel request each second; keep one sample per poll.
                if not seen or seen[-1]['reason']!=record['reason']:seen.append(record)
            # Only a runner image older than the client detach reports attached clients as the cause.
            replies=[{'idle':False,'attached':1,'busy_pids':[]},{'idle':False,'attached':1,'busy_pids':[7]},
                     {'idle':False,'attached':0,'busy_pids':[7,8],'reason':'Claude Code discussion is active or needs attention: PID 8 is waiting'},
                     {'idle':True}]
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'),patch.object(job.time,'sleep',side_effect=sleep), \
                    patch.object(job.air_maintenance,'remote',side_effect=replies), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                    patch.object(job.cycle,'step',return_value={'state':'complete'}):
                job.worker('boxa','b'*24)
            self.assertEqual([(r['reason'],r['checks']) for r in seen],[
                ('boxa-air tmux sessions are attached: waiting',[]),
                ('Discussions or other work on boxa-air are active: waiting',[]),
                ('Claude Code discussion is active or needs attention: PID 8 is waiting: waiting',[])])
            self.assertEqual(seen[-1]['busy_processes'],0)
            # A repeated wait reason keeps its time; each check keeps the time at which it passed.
            self.assertEqual(seen[1]['check_times'],seen[2]['check_times'])
            self.assertLess(seen[0]['changed_at'],seen[1]['changed_at'])
            saved=json.loads(path.read_text())
            self.assertEqual(sorted(saved['check_times']),sorted(saved['checks']))
            self.assertGreaterEqual(saved['changed_at'],saved['check_times']['No other update work is ongoing: OK'])
            self.assertEqual(json.loads(path.read_text())['checks'],[
                'Discussions on boxa-air are not active: OK','No other update work is ongoing: OK','The guardian of boxa does not work on boxa: OK'])

    def test_cancel_request_stops_a_waiting_worker_before_the_update(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',created_at=1)))
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'),patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.time,'sleep',side_effect=lambda _:(directory/job.CANCEL).touch()), \
                    patch.object(job.air_maintenance,'remote',return_value={'idle':False,'attached':0,'busy_pids':[7]}), \
                    patch.object(job.cycle,'step') as update:
                job.worker('boxa','b'*24)
            update.assert_not_called()
            saved=json.loads(path.read_text())
            self.assertEqual((saved['state'],saved['reason']),('cancelled','cancelled on request before the update changed the VM'))
            self.assertFalse((directory/job.CANCEL).exists())

    def test_busy_runner_stops_the_job_after_the_idle_bound(self):
        import vm_image_update as job
        import signal
        busy={'idle':False,'attached':0,'busy_pids':[7],'busy_work':['7 claude (parent 6)']}
        for waited,abandoned in ((job.IDLE_WAIT,['a'*24]),(job.IDLE_WAIT-5,None)):
            with tempfile.TemporaryDirectory() as d:
                directory=Path(d)/('b'*24);directory.mkdir()
                path=directory/'image-job.json'
                # A restarted worker keeps the time that the attempt already waited.
                path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',created_at=1,idle_waited=waited)))
                if abandoned:(directory/'update-air.json').write_text(json.dumps({'abandoned':abandoned}))
                clock=iter(range(0,10**6,10))
                with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'),patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                        patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                        patch.object(job.time,'sleep'),patch.object(job.time,'monotonic',side_effect=lambda:next(clock)), \
                        patch.object(job.air_maintenance,'remote',return_value=busy), \
                        patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                        patch.object(job.cycle,'step') as update:
                    job.worker('boxa','b'*24)
                update.assert_not_called()
                saved=json.loads(path.read_text())
                self.assertEqual(saved['state'],'cancelled')
                self.assertEqual(saved['reason'],'stopped after 15 minutes: Discussions or other work on boxa-air are active '
                    '[7 claude (parent 6)]. The update did not change the VM. When the runner is idle, start a new job with `kk update boxa-air`')

    def test_runner_busy_again_before_the_image_step_waits_again_within_the_bound(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',created_at=time.time(),idle_waited=120)))
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.air_maintenance,'remote',return_value={'idle':True}), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.inputs,'update_checkout',return_value=None),patch.object(job.inputs,'revision',return_value=None), \
                    patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                    patch.object(job.cycle,'step',return_value={'state':'skipped','reason':job.RUNNER_BUSY}), \
                    patch.object(job.os,'execv') as execv,contextlib.redirect_stderr(io.StringIO()):
                job.worker('boxa','b'*24)
            self.assertEqual(execv.call_args.args[1][-7:],['worker','--box','boxa','--role','air','--operation','b'*24])
            saved=json.loads(path.read_text())
            self.assertEqual((saved['state'],saved['reason']),('waiting','boxa-air became busy before the image step; waiting again'))
            self.assertGreaterEqual(saved['idle_waited'],120)

    def test_cancel_stops_a_job_only_before_it_changes_the_vm(self):
        import vm_image_update as job
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            def run(state,saved=None,live=False,role='air'):
                path.write_text(json.dumps(dict(state=state,operation='b'*24,box='boxa',role=role,created_at=1)))
                if saved:(directory/('update-'+role+'.json')).write_text(json.dumps(saved))
                with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                        patch.object(job,'running',return_value=live),patch.object(job.time,'sleep'), \
                        patch.object(job.time,'monotonic',side_effect=itertools.count(0,10)):
                    return job.cancel('b'*24)
            with self.assertRaisesRegex(RuntimeError,'nothing to cancel'):run('complete')
            self.assertEqual(run('waiting')['state'],'cancelled')
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'):
                self.assertEqual([r['state'] for r in job.latest()],['cancelled'])
            # A job that has not stopped yet keeps the request; it stops at its next check.
            self.assertTrue(run('waiting',live=True)['cancel_requested'])
            # A running image build ends first; the request stops the job before the VM changes.
            self.assertTrue(run('updating',live=True)['cancel_requested'])
            self.assertTrue((directory/job.CANCEL).exists())
            with self.assertRaises(job.Cancelled):job.before_change(directory)()
            self.assertFalse((directory/job.CHANGING).exists())
            # After the last check, the change starts and each cancel refuses.
            (directory/job.CANCEL).unlink()
            job.before_change(directory)()
            with self.assertRaisesRegex(RuntimeError,'already changes the VM'):run('updating',live=True)
            self.assertFalse((directory/job.CANCEL).exists())
            (directory/job.CHANGING).unlink()
            with self.assertRaisesRegex(RuntimeError,'recorded VM operation'):run('waiting',{'vm_operation':'a'*24})
            (directory/'update-air.json').unlink()
            # A dom0 job of older code has no marker; its host step arguments show the change.
            import dom0_updates
            with patch.object(dom0_updates,'STATE',Path(d)/'dom0'):
                (Path(d)/'dom0'/('b'*24)).mkdir(parents=True)
                (Path(d)/'dom0'/('b'*24)/'prepare-args.json').write_text('{}')
                with self.assertRaisesRegex(RuntimeError,'already changes the host'):run('updating',live=True,role='dom0')

    def test_cancel_request_stops_the_job_at_the_last_check_before_the_vm_change(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',role='vpn-egress',created_at=time.time())))
            def step(*_args,before_change,**_kwargs):
                # The request arrives during the image build; the build ends, then the check stops the job.
                (directory/job.CANCEL).touch();before_change();raise AssertionError('the VM change must not start')
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.inputs,'update_checkout',return_value=None),patch.object(job.inputs,'revision',return_value=None), \
                    patch.object(job.cycle.service,'step',return_value={'installed':{'image':'old'}}), \
                    patch.object(job.cycle,'step',side_effect=step):
                job.worker('boxa','b'*24,'vpn-egress')
            saved=json.loads(path.read_text())
            self.assertEqual((saved['state'],saved['reason']),('cancelled','cancelled on request before the update changed the VM'))
            self.assertFalse((directory/job.CANCEL).exists())
            self.assertFalse((directory/job.CHANGING).exists())

    def test_new_job_still_cannot_start_an_implicit_migration(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            record={'state':'waiting','operation':'b'*24,'box':'boxa','created_at':1}
            with patch.object(job,'status',return_value=record),patch.object(job.cycle,'ROOT',Path(d)), \
                    patch.object(job.cycle.source,'require_controller'),patch.object(signal,'signal'),patch.object(signal,'alarm'), \
                    patch.object(job.air_maintenance,'remote',return_value={'idle':True}), \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.cycle.service,'step',return_value={'installed':None,'assignment':{'stage':'unknown'}}),patch.object(job.cycle,'step') as update:
                with self.assertRaisesRegex(RuntimeError,'explicit retained-data migration'):job.worker('boxa','b'*24)
            update.assert_not_called()

    def test_service_role_skips_runner_checks_and_reports_an_unchanged_image(self):
        import vm_image_update as job
        import signal
        with tempfile.TemporaryDirectory() as d:
            directory=Path(d)/('b'*24);directory.mkdir()
            path=directory/'image-job.json'
            path.write_text(json.dumps(dict(state='waiting',operation='b'*24,box='boxa',role='vpn-egress',created_at=1)))
            with patch.object(job.cycle,'ROOT',Path(d)),patch.object(job.cycle.source,'require_controller'), \
                    patch.object(signal,'signal'),patch.object(signal,'alarm'),patch.object(job.air_maintenance,'remote') as runner, \
                    patch.object(job.cycle.runtime,'vm_update_installation_lock',return_value=contextlib.nullcontext()), \
                    patch.object(job.cycle.service,'step') as probe, \
                    patch.object(job.cycle,'step',return_value={'state':'complete','replaced':False,'image':'old'}) as update:
                job.worker('boxa','b'*24,'vpn-egress')
                runner.assert_not_called();probe.assert_not_called()
                update.assert_called_once_with('update','boxa','b'*24,'vpn-egress',lock_held=True,before_change=ANY)
                saved=json.loads(path.read_text())
                self.assertEqual((saved['state'],saved['reason'],saved['checks']),
                    ('complete','image and configuration unchanged; health checks passed',['No other update work is ongoing: OK','The guardian of boxa does not work on boxa: OK']))
                update.return_value={'state':'skipped','reason':'declared stopped'}
                with self.assertRaisesRegex(RuntimeError,'boxa-vpn-egress update is skipped: declared stopped'):job.worker('boxa','b'*24,'vpn-egress')
            self.assertEqual(json.loads(path.read_text())['state'],'failed')

    def test_owner_work_refuses_while_the_guardian_works_on_the_box(self):
        # A guardian that replaced the ops VM holds no lock of the new ops VM; it can still update the dom0.
        import vm_image_update as job
        import guardian_locks
        with patch.object(guardian_locks,'guardian_work',return_value='boxb-ops runs its nightly guardian run'):
            with self.assertRaisesRegex(RuntimeError,'boxb-ops runs its nightly guardian run on boxa; request the update again'):
                job.guardian_idle('boxa')
        with patch.object(guardian_locks,'guardian_work',side_effect=RuntimeError('boxb-ops did not report')):
            self.assertEqual(job.guardian_idle('boxa'),'The guardian of boxa did not answer (boxb-ops did not report): WARNING')
