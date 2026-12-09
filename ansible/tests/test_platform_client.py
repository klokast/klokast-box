"""The MacBook client follows update jobs and reads machine status through the owner of the box."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'klokast-dev/lib'))
import platform_client as client
import authority_fixture

# k001-ops owns k001 and k002-ops guards it; k002 is the platform owner.
AUTHORITY=authority_fixture.GUARD_MODULE.authority(authority_fixture.instance(('k001','k002'),platform_owner='k002'))


class ImageUpdate(unittest.TestCase):
    def run_update(self,argv,replies):
        calls=[]
        def remote(user,host,command,**kwargs):
            calls.append(command);return replies.pop(0)
        out=io.StringIO()
        with patch.object(client,'declared_boxes',return_value=['k001']), \
                patch.object(client,'authority',return_value=AUTHORITY),patch.object(client,'remote',side_effect=remote), \
                patch.object(client,'show_nightly',return_value=False), \
                patch.object(client.time,'sleep'),contextlib.redirect_stdout(out):
            code=client.main(['--instance','instance','update','k001-air',*argv])
        return code,out.getvalue(),calls

    MACHINE=dict(target='k001-air',declared='running',state='reachable',updated_at=1794549563,image_built_at=1794548675,
                 booted_at=1794549500,alpine='3.24.4',packages=[dict(name='zlib',version='1.3.1-r2',built_at=1776880594),
                                                                  dict(name='local-tool',version='1-r0')])

    def run_status(self,replies):
        calls=[]
        def remote(user,host,command,**kwargs):
            calls.append(command);return replies.pop(0)
        out=io.StringIO()
        with patch.object(client,'applications',return_value=[('music','present',True)]), \
                patch.object(client,'declared_boxes',return_value=['k001','k002']), \
                patch.object(client,'authority',return_value=AUTHORITY),patch.object(client,'remote',side_effect=remote), \
                contextlib.redirect_stdout(out):
            code=client.main(['--instance','instance','status','k001-air'])
        return code,out.getvalue(),calls

    def test_status_of_one_machine_shows_its_times_packages_and_update_job(self):
        code,out,calls=self.run_status([self.MACHINE,{'state':'absent','box':'k001','role':'air'}])
        self.assertEqual(out.splitlines()[0],'---------------------- k001-air ----------------------')
        self.assertEqual(code,0,out)
        self.assertEqual(out.count('UTC'),1)
        self.assertEqual([c[0].rsplit('/',1)[1:]+c[1:] for c in calls],[['machine-status','show','--target','k001-air'],
            ['vm-image-update','status','--box','k001','--role','air']])
        for line in ('- Machine: k001-air','- State: reachable','- Last update: 2026-11-13 05:59','- Image built: 2026-11-13 05:44',
                     '- Alpine release: 3.24.4','- Packages: 2','PACKAGE     VERSION   BUILT','zlib        1.3.1-r2  2026-04-22 17:56',
                     'local-tool  1-r0      unknown'):
            self.assertIn(line,out.splitlines())
        self.assertIn('No update job exists for k001-air',out)
        # An unreachable machine and a failed job make the exit status 1. A dom0 has no update job.
        code,out,_calls=self.run_status([dict(target='k001-air',declared='running',state='unreachable',error='no answer in 30 seconds'),
                                         dict(operation='c'*24,state='failed',error='AIR became busy')])
        self.assertEqual(code,1);self.assertIn('Cause: no answer in 30 seconds',out)
        self.assertIn('`kk update k001-air` to restart job '+'c'*24,out)

    def test_status_of_one_machine_shows_its_role_health(self):
        machine=dict(self.MACHINE,health=[dict(name='Proxy service',state='ok',detail='started'),
                                          dict(name='Selected relay',state='warning',detail='JP (dead at the last test)'),
                                          dict(name='Proxy traffic: Google',state='failed',detail='HTTP 503 in 1.0 s')])
        code,out,_calls=self.run_status([machine,{'state':'absent'}])
        self.assertEqual(code,1)
        for line in ('# Health','- OK: Proxy service: started','- WARNING: Selected relay: JP (dead at the last test)',
                     '- FAILED: Proxy traffic: Google: HTTP 503 in 1.0 s','  - k001-air: Proxy traffic: Google failed.'):
            self.assertIn(line,out.splitlines())
        code,out,_calls=self.run_status([dict(self.MACHINE,health_error='no health result in 400 seconds'),{'state':'absent'}])
        self.assertEqual(code,1);self.assertIn('- Not checked. Cause: no health result in 400 seconds',out.splitlines())
        # An appliance has no login: only its declaration and health show.
        code,out,_calls=self.run_status([dict(target='k001-air',declared='running',state='appliance',image_built_at=1794549563,
                                              image='a'*24,operation='b'*24,package_source='build closure',
                                              packages=[dict(name='busybox',version='1.37.0-r30')],
                                              health=[dict(name='Xen guest',state='ok',detail='exit runs')]),{'state':'absent'}])
        self.assertEqual(code,0)
        for line in ('- OK: Xen guest: exit runs','- Image built: 2026-11-13 05:59','PACKAGE  VERSION','busybox  1.37.0-r30'):
            self.assertIn(line,out.splitlines())
        self.assertIn('build-only packages',out)
        _code,out,_calls=self.run_status([dict(target='k001-air',declared='running',state='appliance',image_error='no answer'),{'state':'absent'}])
        self.assertIn('- Image record: not read. Cause: no answer',out.splitlines());self.assertNotIn('# Packages',out)
        # A role without health checks has no Health section.
        _code,out,_calls=self.run_status([self.MACHINE,{'state':'absent'}]);self.assertNotIn('# Health',out)

    def test_a_vm_that_its_health_check_stopped_names_the_restart(self):
        stopped=dict(target='k001-air',declared='running',state='stopped-health',packages=[],
                     health_stop=dict(check='CUPS queue',detail='queue epson is absent',restart_requires='power on the printer',at=1794549563))
        code,out,_calls=self.run_status([stopped,{'state':'absent'}])
        self.assertEqual(code,0)
        for line in ('- State: stopped by its health check',
                     '- Stopped at 2026-11-13 05:59 because it cannot work: CUPS queue: queue epson is absent',
                     '- Power on the printer, then run: `kk restart k001-air`',
                     '- Warning: k001-air is stopped until you power on the printer. Then run `kk restart k001-air`'):
            self.assertIn(line,out.splitlines())
        self.assertNotIn('No problem found',out)
        # A failed stop needs attention.
        code,out,_calls=self.run_status([dict(self.MACHINE,health=[dict(name='CUPS queue',state='warning',detail='absent')],
                                              health_stop_error='another VM update holds the installation lock'),{'state':'absent'}])
        self.assertEqual(code,1);self.assertIn('The health check could not stop it. Cause: another VM update',out)

    def test_restart_asks_the_controller_and_shows_the_result(self):
        calls=[]
        def remote(user,host,command,**kwargs):
            calls.append((host,command,kwargs.get('timeout')));return dict(self.MACHINE,restarted=True)
        out=io.StringIO()
        with patch.object(client,'declared_boxes',return_value=['k001']),patch.object(client,'authority',return_value=AUTHORITY), \
                patch.object(client,'remote',side_effect=remote),contextlib.redirect_stdout(out):
            code=client.main(['--instance','instance','restart','k001-air'])
        self.assertEqual(code,0)
        # The owner of the box restarts its VMs.
        self.assertEqual(calls[0][0],'k001-ops');self.assertEqual(calls[0][1][1:],['restart','--target','k001-air'])
        self.assertIn('starting k001-air through k001-ops',out.getvalue());self.assertIn('- State: reachable',out.getvalue())

    def test_the_nightly_health_checks_give_problems_and_warnings(self):
        run={'health':{'state':'complete','machines':[
            {'target':'k001-air','failed':['Workspace: tmux is missing'],'warnings':[]},
            {'target':'k002-print','failed':[],'warnings':['CUPS queue: absent'],'health_stop':{'restart_requires':'power on the printer'}},
            {'target':'k001-vpn-egress','failed':[],'warnings':[],'error':'no answer'}]}}
        issues,notes=client.nightly_health(run,'k001')
        self.assertEqual(issues,['Nightly health check of k001-air: Workspace: tmux is missing','Nightly health check of k001-vpn-egress: no answer'])
        self.assertEqual(notes,['k002-print is stopped until you power on the printer. Then run `kk restart k002-print`'])
        self.assertEqual(client.nightly_health({'health':{'state':'complete','machines':[{'target':'k002-exit'}]}},'k001'),([],[]))
        self.assertEqual(client.nightly_health({'health':{'state':'failed','error':'no answer'}},'k001'),
                         (['The nightly health checks of k001-ops failed: no answer'],[]))
        self.assertEqual(client.nightly_health({},'k001'),([],[]))

    def test_status_of_one_application_does_not_connect(self):
        out=io.StringIO()
        with patch.object(client,'applications',return_value=[('music','present',True)]),patch.object(client,'remote') as remote, \
                contextlib.redirect_stdout(out):
            self.assertEqual(client.main(['--instance','instance','status','music']),0)
        remote.assert_not_called();self.assertIn('Application: music',out.getvalue());self.assertIn('kk app music --help',out.getvalue())

    def test_update_follows_each_stage_until_completion(self):
        waiting=dict(operation='c'*24,box='k001',state='waiting',reason='Discussions or other work on k001-air are active: waiting',attached=1,busy_processes=2,checks=[])
        idle=['Discussions on k001-air are not active: OK']
        locked=dict(waiting,reason='checking that no other update work is ongoing',checks=idle);del locked['attached'],locked['busy_processes']
        done=dict(locked,state='complete',reason='update verified',result={'image':'d'*24},checks=idle+['No other update work is ongoing: OK'])
        code,out,calls=self.run_update([],[waiting,dict(waiting),locked,done])
        self.assertEqual(code,0)
        # The start is one log line that ends with the commands to follow and to stop the job.
        start=out.splitlines()[0]
        self.assertRegex(start,r'^- k\d+-ops k001-air: update started\. Ctrl-C or closing the terminal does not stop the job\. '
                         r'Follow progress with `kk log -f k001-air`\. '
                         r'Stop job before it changes k001-air with `kk update --cancel c{24}`$')
        self.assertEqual(out.count('active: waiting; busy processes: 2. Let the work on k001-air finish\n'),1)
        self.assertNotIn('attached clients',out)
        self.assertIn('Waiting: checking that no other update work is ongoing',out)
        for check in idle+['No other update work is ongoing: OK']:self.assertEqual(out.count(check),1)
        self.assertIn('Update verified; image '+'d'*24,out)
        self.assertEqual([c[1] for c in calls],['start','status','status','status'])
        self.assertTrue(all(c[-1]=='c'*24 for c in calls[1:]))

    def test_update_prints_each_short_stage_between_two_status_checks(self):
        now=client.time.time()
        stage=dict(operation='c'*24,box='k001',state='updating',reason='x',progress='a',progress_at=now,stages=[[now,'a']])
        later=dict(stage,progress='c',progress_at=now,stages=[[now,'a'],[now,'all 3 VMs are online'],[now,'c']])
        done=dict(stage,state='complete',reason='update verified',result={'image':'d'*24})
        code,out,_calls=self.run_update([],[stage,later,done])
        self.assertEqual(code,0)
        messages=[line.split(': ',1)[1] for line in out.splitlines()]
        self.assertEqual([m for m in messages if m in ('A','All 3 VMs are online','C')],['A','All 3 VMs are online','C'])
        self.assertTrue(out.startswith('- k001-ops k001-air: '),out)

    def test_update_shows_the_published_stage(self):
        updating=dict(operation='c'*24,box='k001',state='updating',reason='preparing and verifying the replacement image',
                      progress='image build: build the candidate in a networkless Xen guest on k001')
        code,out,_calls=self.run_status([self.MACHINE,updating])
        self.assertEqual(code,0);self.assertIn('Image build: build the candidate in a networkless Xen guest on k001',out)
        self.assertNotIn('preparing and verifying',out)

    def test_status_prints_the_recorded_times_and_not_the_time_of_the_request(self):
        check='No other update work is ongoing: OK'
        updating=dict(operation='c'*24,box='k001',state='updating',reason='preparing',checks=[check],check_times={check:3600},
                      changed_at=3700,progress='booting the replacement k001-air',progress_at=86400+7384)
        gmtime=client.time.gmtime
        with patch.object(client.time,'gmtime',side_effect=lambda seconds=86400+9000:gmtime(seconds)):
            _code,out,_calls=self.run_status([self.MACHINE,updating])
        self.assertIn('1970-01-01 01:00:00: '+check,out)
        self.assertIn('\n- 1970-01-02 02:03:04: Booting the replacement k001-air',out)
        # A record without recorded times must not show the time of the request.
        _code,out,_calls=self.run_status([self.MACHINE,dict(operation='c'*24,box='k001',state='waiting',reason='x',checks=[check])])
        self.assertIn('unknown: '+check,out);self.assertIn('unknown: Waiting: x',out)

    def test_failed_job_prints_the_error_and_how_to_inspect_it(self):
        code,out,_calls=self.run_update([],[dict(operation='c'*24,box='k001',state='updating',reason='x',request='restarted',previous='failed'),
            dict(operation='c'*24,box='k001',state='failed',error='AIR became busy')])
        self.assertEqual(code,1);self.assertIn('Failed: AIR became busy',out)
        self.assertIn(' k001-ops k001-air: failed update restarted. ',out)
        self.assertTrue(out.splitlines()[-1].endswith(' kk: inspect with `kk status k001-air` and `kk log k001-air`. '
                                                      'Fix the cause before a new request: `kk update k001-air`'))
        self.assertNotIn('--resume',out)

    def test_detach_and_status_do_not_follow(self):
        record=dict(operation='c'*24,box='k001',state='waiting',reason='checking that no agent runs on k001-air')
        code,out,calls=self.run_update(['--detach'],[record])
        self.assertEqual((code,len(calls)),(0,1));self.assertIn('Follow progress with `kk log -f k001-air`',out)
        code,out,calls=self.run_status([self.MACHINE,dict(record)])
        self.assertEqual((code,[c[1] for c in calls]),(0,['show','status']));self.assertIn('Waiting: checking that no agent runs on k001-air',out)


PLAN='f'*24
T='2026-11-30T16:08:%02dZ'


class UpdateAll(unittest.TestCase):
    """kk update --all starts the update plan on the platform owner, k002-ops, and prints the merged event log."""

    def run_all(self,polls,events,latest=None,start=None,sleep=None,running=None):
        """POLLS is the list of {controller: plan-status reply}, and EVENTS the list of {controller: event lines},
        one per display poll. A controller answers with its lines at or after the asked time."""
        calls=[];state={'poll':0}
        def remote(user,host,argv,**kwargs):
            box=host[:-4];calls.append((host,argv[1:]))
            index=state['poll']
            if argv[0].endswith('platform-logs'):
                lines=events[min(index,len(events)-1)][box]
                if isinstance(lines,Exception):raise lines
                since=argv[argv.index('--since')+1] if '--since' in argv else ''
                return {'now':max([since,*(l[:20] for l in lines)]) or T%0,'lines':[l for l in lines if l[:20]>=since]}
            if argv[1:]==['--running']:return (running or {}).get(box,[])
            if argv[1:]==['--plan-status']:return latest or {'plan':None,'driver':None,'runs':[]}
            if argv[1:]==['--start-plan']:
                return start or {'plan':PLAN,'state':'running','request':'new','started':T%1,
                                 'event':T%1+' k002-ops platform: started update plan '+PLAN}
            if argv[1:]!=['--plan-status',PLAN]:
                # An earlier plan has ended.
                return {'driver':{'state':'complete'},'runs':[]} if box=='k002' else {'runs':[]}
            reply=polls[min(index,len(polls)-1)][box]
            if box=='k002':state['poll']+=1
            if isinstance(reply,Exception):raise reply
            return reply
        out=io.StringIO()
        with patch.object(client,'authority',return_value=AUTHORITY),patch.object(client,'remote',side_effect=remote), \
                patch.object(client,'declared_controllers',return_value=['k001','k002']), \
                patch.object(client,'local_host',return_value='macbook'), \
                patch.object(client.time,'sleep',side_effect=sleep),contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code=client.main(['--instance','instance','update','--all'])
        return code,out.getvalue(),calls

    DRIVER={'plan':PLAN,'state':'complete','steps':[],'started':T%1}
    START=T%1+' k002-ops platform: started update plan '+PLAN
    HINT='. Ctrl-C or closing the terminal does not stop the task. Follow progress with `kk log -f`'
    EARLY={'k001':[T%2+' k001-ops k001: started the owner run of update plan '+PLAN,T%3+' k001-ops k001-dmz: update started'],
           'k002':[START]}
    LATE={'k001':EARLY['k001']+[T%9+' k001-ops k001-dmz: update complete',T%30+' k001-ops k002-dom0: update complete'],
          'k002':[START,T%5+' k002-ops k001-dom0: update started']}

    def complete(self):
        return {'k001':{'runs':[
                    {'kind':'owner','box':'k001','plan':PLAN,'state':'complete','started':'1','machines':[]},
                    {'kind':'guardian','box':'k002','plan':PLAN,'state':'complete','started':'3','machines':[],
                     'chain':{'state':'complete'}}]},
                'k002':{'driver':self.DRIVER,'runs':[
                    {'kind':'owner','box':'k002','plan':PLAN,'state':'complete','started':'1','machines':[]},
                    {'kind':'guardian','box':'k001','plan':PLAN,'state':'complete','started':'2','machines':[],
                     'chain':{'state':'handed off','next':'k002','controller':'k001'}}]}}

    def running(self):
        return {'k001':{'runs':[{'kind':'owner','box':'k001','plan':PLAN,'state':'running','started':'1','machines':[]}]},
                'k002':{'driver':dict(self.DRIVER,state='running'),'runs':[]}}

    def test_the_command_starts_the_plan_and_prints_each_event_once_in_time_order(self):
        nightly={'k001':[{'id':'c'*24,'kind':'guardian','box':'k002','started':T%0,
                          'machines':[{'target':'k002-router','job':'d'*24,'state':'running'}]}]}
        code,out,calls=self.run_all([self.running(),self.complete()],[self.EARLY,self.LATE],running=nightly)
        self.assertEqual(code,0,out)
        # The command first prints the nightly runs that run now; each run of the plan waits for them.
        self.assertEqual(calls[:4],[('k001-ops',['--running']),('k002-ops',['--running']),
                                    ('k002-ops',['--plan-status']),('k002-ops',['--start-plan'])])
        lines=out.splitlines()
        self.assertTrue(lines[0].endswith(' macbook kk: k001-ops runs the nightly guardian run '+'c'*24+' of k002, which started at '+
                                          T%0+': k002-router running'),lines[0])
        lines=lines[1:]
        # One line starts the plan; it gives the follow command that never starts a plan.
        self.assertEqual(lines[0],self.START+self.HINT)
        events=[line for line in lines[1:] if ' kk: ' not in line]
        self.assertEqual(events,sorted(set(self.LATE['k001']+self.LATE['k002'])-{self.START},key=lambda l:l[:20]))
        self.assertRegex(lines[-1],r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ macbook kk: update plan '+PLAN+' is complete$')
        # The events of the plan start when the plan starts.
        self.assertIn(('k001-ops',['events','--since',T%1]),calls)

    def test_a_handed_off_guardian_run_that_did_not_start_yet_keeps_the_display(self):
        waiting=self.complete();waiting['k001']['runs'].pop()
        code,out,calls=self.run_all([waiting,waiting,self.complete()],[self.EARLY])
        self.assertEqual(code,0,out)
        self.assertEqual(len([c for c in calls if c[1]==['--plan-status',PLAN]]),6)

    def test_a_running_plan_is_joined_and_not_started_again(self):
        code,out,calls=self.run_all([self.running(),self.complete()],[self.EARLY,self.LATE],latest={'plan':PLAN})
        self.assertNotIn(('k002-ops',['--start-plan']),calls)
        lines=out.splitlines()
        self.assertTrue(lines[0].endswith(' macbook kk: k002-ops already runs update plan '+PLAN+self.HINT),lines[0])
        # The events of the plan so far follow, from its start.
        self.assertEqual(lines[1],self.START)

    def test_a_finished_plan_does_not_stop_a_new_one(self):
        code,out,calls=self.run_all([self.complete()],[self.LATE],latest={'plan':'e'*24})
        self.assertIn(('k002-ops',['--start-plan']),calls)

    def test_a_failed_part_fails_the_command_with_the_cause(self):
        failed=self.complete()
        failed['k001']['runs'][1].update(state='failed',error='k002-ops did not start',chain={'state':'stopped','reason':'x'})
        code,out,calls=self.run_all([failed],[self.LATE])
        self.assertEqual(code,1,out)
        self.assertIn(' kk: update plan '+PLAN+' ended, but some parts did not complete; see the lines above.',out)

    def test_a_rebooting_controller_does_not_stop_the_display(self):
        silent=dict(self.EARLY,k001=RuntimeError('k001-ops: timeout'))
        code,out,calls=self.run_all([self.running(),self.complete()],[silent,self.LATE])
        self.assertEqual(code,0,out)
        self.assertIn(' macbook kk: k001-ops does not answer; a dom0 update can reboot it. Retrying.',out)
        self.assertIn(' macbook kk: k001-ops answers again.',out)
        # The events of the silent controller show when it answers again.
        self.assertIn(T%2+' k001-ops k001: started the owner run of update plan '+PLAN,out)

    def test_ctrl_c_stops_only_the_display_and_names_the_follow_command(self):
        code,out,calls=self.run_all([self.running()],[self.EARLY],sleep=KeyboardInterrupt)
        self.assertEqual(code,130)
        self.assertTrue(out.splitlines()[-1].endswith(' macbook kk: stopped following. The update plan '+PLAN+
                                                      ' continues on the controllers. Follow progress with `kk log -f`'))

    def test_all_refuses_a_target_and_the_options_of_one_job(self):
        for argv in (['update','--all','k001-air'],['update','--all','--detach'],['update','--all','--cancel','a'*24],['update'],['update','--all','--yes'],
                     ['update','--cancel']):
            with self.assertRaises(SystemExit),contextlib.redirect_stderr(io.StringIO()):client.main(['--instance','instance',*argv])


if __name__=='__main__':unittest.main()


class UpdateList(unittest.TestCase):
    """kk update --list prints the jobs of all controllers, newest first: those of the last 4 days, or the N newest."""
    NOW=1796522400  # 2026-12-06 02:00 UTC
    JOBS={'k001':[
            {'target':'k001-dom0','operation':'a'*24,'state':'complete','created_at':NOW-3600,'finished_at':NOW-3600+4380,
             'detail':'','reboot':True,'by':'manual'},
            {'target':'k001-bak','operation':'b'*24,'state':'failed','created_at':NOW-5*86400,'finished_at':NOW-5*86400+60,
             'detail':'too old','by':'manual'}],
          'k002':[
            {'target':'k002-air','operation':'c'*24,'state':'running','by':'nightly','run_started':NOW-600,'created_at':NOW-300,
             'detail':''},
            {'target':'k002-iot','operation':'d'*24,'state':'cancelled','by':'plan','run_started':NOW-7200,'created_at':NOW-7000,
             'finished_at':NOW-6700,'detail':'job '+'d'*24+' was cancelled on request before k002-iot changed'},
            {'target':'k002-dmz','operation':'e'*24,'state':'failed','by':'nightly','run_started':NOW-600,'created_at':NOW-590,
             'finished_at':NOW-580,'detail':'image build failed:\n  '+'x'*300},
            {'target':'k002-bak','operation':'f'*24,'state':'queued','by':'nightly','run_started':NOW-600,'detail':''}]}

    def run_list(self,argv,unreachable=()):
        calls=[]
        def remote(user,host,command,**kwargs):
            calls.append((host,command[1:]))
            if host[:-4] in unreachable:raise RuntimeError(host+': ssh: connect to host '+host+': Connection refused')
            return self.JOBS[host[:-4]]
        out=io.StringIO();err=io.StringIO()
        with patch.object(client,'declared_controllers',return_value=['k001','k002']),patch.object(client,'remote',side_effect=remote), \
                patch.object(client.time,'time',return_value=self.NOW),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code=client.main(['--instance','instance','update','--list',*argv])
        return code,out.getvalue(),err.getvalue(),calls

    def test_list_shows_the_jobs_of_the_last_four_days_newest_first(self):
        code,out,err,calls=self.run_list([])
        self.assertEqual((code,err),(0,''))
        self.assertEqual(calls,[('k001-ops',['history']),('k002-ops',['history'])])
        lines=out.splitlines()
        self.assertEqual(lines[0].split(),['ID','MACHINE','START','TIME','BY','DURATION','STATUS'])
        self.assertEqual([line.split()[0] for line in lines[1:]],['c'*24,'e'*24,'f'*24,'a'*24,'d'*24])
        self.assertEqual(lines[1].split(),['c'*24,'k002-air','2026-12-06','01:55','nightly','-','On-going'])
        self.assertEqual(lines[2].split()[1:6],['k002-dmz','2026-12-06','01:50','nightly','<1min'])
        self.assertIn('Failed: image build failed: '+'x'*177+'...',lines[2])
        self.assertEqual(lines[3].split(),['f'*24,'k002-bak','-','-','nightly','-','Queued'])
        self.assertEqual(lines[4].split()[1:7],['k001-dom0','2026-12-06','01:00','manual','reboot','1h13min'])
        # The status names the ID of its row once.
        self.assertTrue(lines[5].endswith('5min      Cancelled: cancelled on request before k002-iot changed'),lines[5])

    def test_n_lists_the_newest_jobs_of_any_age(self):
        code,out,_err,_calls=self.run_list(['-n','6'])
        self.assertEqual(code,0)
        self.assertEqual(out.splitlines()[-1].split()[0],'b'*24)
        code,out,_err,_calls=self.run_list(['-n','1'])
        self.assertEqual(len(out.splitlines()),2)

    def test_an_unreachable_controller_is_named_with_its_error(self):
        code,out,err,_calls=self.run_list([],unreachable=('k002',))
        self.assertEqual(code,1)
        self.assertEqual([line.split()[0] for line in out.splitlines()[1:]],['a'*24])
        self.assertIn('kk update: the jobs of k002-ops are not shown: k002-ops: ssh: connect to host k002-ops: Connection refused',err)

    def test_list_refuses_a_target_and_n_without_list(self):
        for argv in (['update','--list','k001-air'],['update','k001-air','-n','3'],['update','--list','-n','0'],
                     ['update','--list','--all']):
            with self.assertRaises(SystemExit),contextlib.redirect_stderr(io.StringIO()):
                client.main(['--instance','instance',*argv])


class VpnList(unittest.TestCase):
    """kk vpn list: see doc/vpn-egress.md#manual-relay-selection."""
    SERVERS=[dict(id='1'*64,name='JP 01',delay=None),dict(id='2'*64,name='SG \x1b[31m01\u202e',delay=95),
             dict(id='3'*64,name='US 01',delay=231)]
    LIST=dict(selected_server='SG \x1b[31m01\u202e',manual_choice=None,servers=SERVERS)

    def run_vpn(self,argv,replies,answers=(),tty=True,gateways=('k001',)):
        calls=[];answers=list(answers);out,err=io.StringIO(),io.StringIO()
        def remote(user,host,command,**kwargs):
            calls.append((user,host,command,kwargs.get('timeout')));return replies.pop(0)
        def ask(prompt):
            out.write(prompt+'\n')
            if not answers:raise EOFError
            return answers.pop(0)
        terminal=type('Terminal',(),{'isatty':lambda self:tty})()
        with patch.object(client,'gateway_boxes',return_value=list(gateways)),patch.object(client,'authority',return_value=AUTHORITY), \
                patch.object(client,'remote',side_effect=remote),patch('builtins.input',side_effect=ask), \
                patch.object(client.sys,'stdin',terminal),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code=client.main(['--instance','instance','vpn','list',*argv])
        return code,out.getvalue(),err.getvalue(),calls

    def test_the_list_shows_each_latency_then_selects_the_entered_number(self):
        code,out,_err,calls=self.run_vpn([],[dict(self.LIST),dict(selected=True,delay=88,selected_server='x')],answers=['9','two','2'])
        self.assertEqual(code,0)
        # The owner of the box runs both requests; the selection names the relay by its ID only.
        self.assertEqual([c[:2] for c in calls],[('smith','k001-ops')]*2)
        self.assertEqual(calls[0][2][1:],['list','--box','k001'])
        self.assertEqual(calls[1][2][1:],['select','--box','k001','--server','2'*64])
        for text in ('1  failed   JP 01','2  95 ms    SG ?[31m01?','3  231 ms   US 01','Current server is 2: SG ?[31m01?.',
                     'testing all servers of k001-vpn-egress at the same time','Enter only cancels','Enter a number from 1 to 3.','uses server 2: SG ?[31m01? (88 ms)'):
            self.assertIn(text,out)
        self.assertNotIn('\x1b',out);self.assertNotIn('\u202e',out)

    def test_enter_only_cancels_and_no_terminal_shows_the_list_only(self):
        code,out,_err,calls=self.run_vpn([],[dict(self.LIST)],answers=[''])
        self.assertEqual((code,len(calls)),(0,1));self.assertIn('Cancelled. The selection did not change.',out)
        code,out,_err,calls=self.run_vpn([],[dict(self.LIST,manual_choice=self.LIST['selected_server'])],tty=False)
        self.assertEqual((code,len(calls)),(0,1));self.assertIn('No terminal',out);self.assertNotIn('Enter only cancels',out)
        self.assertIn('You selected it.',out)

    def test_a_server_that_fails_its_test_now_is_not_selected(self):
        code,out,_err,_calls=self.run_vpn([],[dict(self.LIST),dict(selected=False,delay=None,selected_server='JP 01')],answers=['3'])
        self.assertEqual(code,1);self.assertIn('server 3 failed its test now, so the selection did not change. k001-vpn-egress uses JP 01.',out)

    def test_the_box_of_the_gateway(self):
        code,_out,err,calls=self.run_vpn([],[],gateways=('k001','k002'))
        self.assertEqual((code,calls),(2,[]));self.assertIn('several boxes have a VPN gateway: k001, k002. Name one with --box BOX',err)
        code,_out,err,calls=self.run_vpn(['--box','k002'],[],gateways=('k001',))
        self.assertEqual((code,calls),(2,[]));self.assertIn('Instance declares no VPN gateway on k002',err)
        code,_out,err,_calls=self.run_vpn(['--box','k001'],[dict(self.LIST,servers=[])],gateways=('k001','k002'))
        self.assertEqual(code,1)
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory)/'klokast-instance.json').write_text(json.dumps({'boxes':{'k001':{'vpn-egress':{'clients':[]}},'k002':{}}}))
            self.assertEqual(client.gateway_boxes(directory),['k001'])
