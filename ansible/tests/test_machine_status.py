import os
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'lib'))
import machine_status as status

HEAD='hostname boxa-router\nclock 2000\nuptime 500\nrelease 3.24.4\nidentity 1700\ndatabase 1200\nimage 1200\n'
OUTPUT=HEAD+'world\nbusybox\nzlib\npackages\nP:zlib\nV:1.3.1-r2\nt:900\nP:busybox\nV:1.37.0-r30\nt:800\nupstream\n'
INSTANCE={'boxes':{'boxa':{'vpn-egress':{'clients':[]}},'boxb':{},'boxc':{}},
          'controllers':['boxa','boxb'],'airunners':['boxb-air']}


class MachineStatus(unittest.TestCase):
    def test_summary_uses_the_lifecycle_image_profile_even_without_package_counts(self):
        for role,profile in {'dom0':'dom0-alpine-v1',**status.PROFILES}.items():
            row=status.summary({'target':'box-with-hyphens-'+role,'state':'unreachable'})
            self.assertEqual((row['role'],row['profile']),(role,profile))

    def test_lists_each_dom0_both_controllers_and_the_declared_guests(self):
        rows=status.machines(INSTANCE)
        # The same role on different boxes is listed together.
        self.assertEqual(list(rows),['boxb-air','boxa-dom0','boxb-dom0','boxc-dom0','boxa-ops','boxb-ops',
            'boxa-router','boxb-router','boxc-router','boxa-vpn-egress'])
        for role in ('bak','dmz','iot','usr'): self.assertNotIn('boxa-'+role,rows)

    def test_an_additional_runner_is_a_machine_with_the_profile_of_the_runners(self):
        claude={'harness':'claude','privilege':'klokast'}
        instance=dict(INSTANCE,airunners={'boxb-air':claude,'boxb-air-x':dict(claude,number=2)})
        self.assertEqual([name for name in status.machines(instance) if '-air' in name],['boxb-air','boxb-air-x'])
        self.assertEqual((status.role_of('boxb-air-x'),status.box_of('boxb-air-x')),('air-x','boxb'))
        self.assertEqual(status.summary({'target':'boxb-air-x','state':'unreachable'})['profile'],'air-alpine-v1')
        good=subprocess.CompletedProcess([],0,'{"checks":[{"name":"x","state":"ok","detail":""}]}','')
        with patch.object(status.subprocess,'run',return_value=good) as called:status.health('boxb-air-x')
        self.assertEqual(called.call_args[0][0][1:],['health','--name','boxb-air-x'])

    def test_role_health_runs_the_tool_of_the_role_and_validates_its_checks(self):
        good={'checks':[{'name':'Proxy service','state':'ok','detail':'started'}]}
        def run(stdout,code=0):
            return patch.object(status.subprocess,'run',return_value=subprocess.CompletedProcess([],code,stdout,'tool: broken'))
        with run('log line\n'+__import__('json').dumps(good)+'\n') as called:
            self.assertEqual(status.health('box-a-vpn-egress'),good['checks'])
        self.assertEqual(called.call_args[0][0][1:],['health','--box','box-a'])
        for stdout in ('',' {"checks": 1}','{"checks":[{"name":"x","state":"fine","detail":""}]}',
                       '{"checks":[{"name":"x","state":"ok","detail":2}]}','{"checks":[{"name":"x","state":"ok"}]}'):
            with self.subTest(stdout=stdout),run(stdout),self.assertRaises(RuntimeError):status.health('box-a-vpn-egress')
        with run('',1),self.assertRaisesRegex(RuntimeError,'tool: broken'):status.health('box-a-vpn-egress')

    def test_parse_returns_the_times_and_the_sorted_packages(self):
        value=status.parse('boxa-router',OUTPUT)
        self.assertEqual({k:v for k,v in value.items() if k!='packages'},
            {'alpine':'3.24.4','booted_at':1500,'updated_at':1700,'image_built_at':1200})
        self.assertEqual(value['packages'],[{'name':'busybox','version':'1.37.0-r30','built_at':800},{'name':'zlib','version':'1.3.1-r2','built_at':900}])
        # An in-place upgrade changes the package database after the identity. A dom0 has no image marker.
        value=status.parse('boxa-router',OUTPUT.replace('database 1200','database 1900').replace('image 1200\n',''))
        self.assertEqual((value['updated_at'],value['image_built_at']),(1900,None))

    def test_parse_refuses_values_that_the_machine_must_not_state(self):
        for output in (OUTPUT.replace('boxa-router','boxa-ops'),OUTPUT.replace('clock 2000','clock soon'),OUTPUT.replace('uptime 500\n',''),
                       OUTPUT.replace('P:zlib','P:\x1b[31mzlib'),OUTPUT+'P:zlib\nV:2\n',OUTPUT+'V:2\n',OUTPUT+'P:orphan\n',
                       OUTPUT+'x:1\n',HEAD+'packages\n',HEAD,OUTPUT.replace('release 3.24.4','release 3.24.4\nrelease 3.24.5')):
            with self.subTest(output=output[-40:]),self.assertRaises(RuntimeError):status.parse('boxa-router',output)

    def test_only_explicit_packages_and_upstream_tools_are_counted(self):
        output=OUTPUT.replace('world\nbusybox\nzlib\n','world\nbusybox@main>=1.0\n')
        output+='P:tailscale\nV:1.92.1\nP:codex\nV:0.120.0\nP:claude-code\nV:2.1.0\n'
        packages=status.parse('boxa-router',output)['packages']
        self.assertEqual([p['name'] for p in packages],['busybox','claude-code','codex','tailscale'])
        self.assertEqual(status.summary({'packages':packages})['packages'],4)
        self.assertNotIn('built_at',packages[1])
        for invalid in ('busybox;id','busybox\x1b[31m','busybox>='):
            with self.subTest(invalid=invalid),self.assertRaises(RuntimeError):
                status.parse('boxa-router',output.replace('busybox@main>=1.0',invalid))

    def test_posix_probe_reads_world_and_versions_without_duplicate_tailscale(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            script=status.PROBE.replace('$(hostname)','boxa-router')
            files={'/etc/apk/world':'busybox>=1.0\n',
                   '/lib/apk/db/installed':'P:busybox\nV:1.37.0-r30\nt:800\n\nP:zlib\nV:1.3-r0\n',
                   '/etc/alpine-release':'3.24.4\n','/etc/hostname':'boxa-router\n',
                   '/etc/klokast-template.json':None}
            for index,(path,content) in enumerate(files.items()):
                replacement=root/str(index)
                if content is not None:replacement.write_text(content)
                script=script.replace(path,str(replacement))
            for tool,version in (('tailscale','1.92.1\n  commit: abc'),('codex','codex-cli 0.120.0'),('claude','2.1.0 (Claude Code)')):
                binary=root/tool;binary.write_text("#!/bin/sh\nprintf '%s\\n' '"+version+"'\n");binary.chmod(0o755)
            env=dict(os.environ,PATH=str(root)+':'+os.environ['PATH'])
            def probe():
                result=subprocess.run(['sh','-s'],input=script,text=True,capture_output=True,env=env,check=True)
                return status.parse('boxa-router',result.stdout)['packages']
            self.assertEqual([(p['name'],p['version']) for p in probe()],
                [('busybox','1.37.0-r30'),('claude-code','2.1.0'),('codex','0.120.0'),('tailscale','1.92.1')])
            (root/'0').write_text('busybox\ntailscale\n')
            with (root/'1').open('a') as stream:stream.write('P:tailscale\nV:1.90.0-r0\n')
            self.assertEqual([p for p in probe() if p['name']=='tailscale'],[{'name':'tailscale','version':'1.90.0-r0'}])

    def test_probe_is_unprivileged_and_uses_the_account_of_the_role(self):
        done=subprocess.CompletedProcess([],0,OUTPUT,'')
        with patch.object(status.subprocess,'run',return_value=done) as run,patch.object(status.socket,'gethostname',return_value='boxa-ops.example'):
            status.probe('boxa-router');self.assertEqual(run.call_args.args[0],['tailscale','ssh','neo@boxa-router','sh','-s'])
            self.assertNotIn('doas',run.call_args.kwargs['input'])
            with self.assertRaises(RuntimeError):status.probe('boxb-ops')
            self.assertEqual(run.call_args.args[0],['tailscale','ssh','smith@boxb-ops','sh','-s'])
            with self.assertRaises(RuntimeError):status.probe('boxa-ops')
            self.assertEqual(run.call_args.args[0],['sh','-s'])

    def test_report_names_each_failure(self):
        def probe(target):
            if target=='boxa-router':return status.parse(target,OUTPUT)
            raise RuntimeError('no answer in 30 seconds')
        with patch.object(status.platform_source,'snapshot',return_value={'instance':INSTANCE}),patch.object(status,'probe',side_effect=probe), \
                patch.object(status,'resource_plan',return_value={'apps':{},'app_vm_specs':[]}):
            listed=status.report()['machines'];rows={row['target']:row for row in listed}
            self.assertEqual([row['target'] for row in listed],list(status.machines(INSTANCE)))
            self.assertEqual((rows['boxa-router']['state'],rows['boxa-router']['packages']),('reachable',2))
            self.assertEqual((rows['boxa-vpn-egress']['state'],rows['boxa-vpn-egress']['error']),('unreachable','no answer in 30 seconds'))
            self.assertEqual(len(status.report('boxa-router')['packages']),2)
            with self.assertRaisesRegex(RuntimeError,'not a declared machine'):status.report('boxc-air')


class Drift(unittest.TestCase):
    """Running VMs that the Platform does not declare."""
    PLAN={'app_vm_specs':[{'node':'boxa','runtime_state':'running','tailnet_hostname':'boxa-print',
                           'guest_spec':{'guest_name':'print'}}],
          'apps':{}}

    def test_parse_reads_the_guests_and_the_autostart_links(self):
        dom0=OUTPUT.replace('boxa-router','boxa-dom0')+'guests\nrouter\nair\nautostart\nair\nrouter\n'
        value=status.parse('boxa-dom0',dom0,('guests','autostart'))
        self.assertEqual((value['guests'],value['autostart']),(['air','router'],['air','router']))
        self.assertEqual(status.parse('boxa-dom0',OUTPUT.replace('boxa-router','boxa-dom0')+'guests\nautostart\n',
                                      ('guests','autostart'))['guests'],[])
        self.assertNotIn('guests',status.parse('boxa-router',OUTPUT))
        # A machine that is not a dom0 answers no extra section.
        with self.assertRaises(RuntimeError):status.parse('boxa-router',OUTPUT+'containers\nweb false\n')
        for output,sections in ((dom0.replace('guests\n',''),('guests','autostart')),
                                (dom0.replace('router\nair','Router\nair'),('guests','autostart')),
                                (dom0.replace('router\nair','air\nair'),('guests','autostart'))):
            with self.subTest(output=output[-30:]),self.assertRaises(RuntimeError):status.parse(output.split()[1],output,sections)

    def test_probe_adds_the_xen_list_to_a_dom0_only(self):
        scripts={}
        def run(argv,input,**kwargs):
            scripts[argv[2]]=input
            raise subprocess.TimeoutExpired(argv,1)
        with patch.object(status.subprocess,'run',side_effect=run):
            for target in ('boxa-dom0','boxa-router','boxa-vpn-egress'):
                with self.assertRaises(RuntimeError):status.probe(target)
        self.assertIn('doas -n /usr/sbin/xl list',scripts['neo@boxa-dom0']);self.assertIn('/etc/xen/auto/',scripts['neo@boxa-dom0'])
        for target in ('neo@boxa-router','neo@boxa-vpn-egress'):
            self.assertEqual(scripts[target],status.PROBE)

    def test_the_xen_part_of_the_dom0_probe_lists_guests_and_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'auto').mkdir()
            (root/'auto'/'air.cfg').symlink_to('../air.cfg');(root/'auto'/'gone.cfg').symlink_to('../missing.cfg')
            doas=root/'doas';doas.write_text('#!/bin/sh\nshift\nprintf "Name ID\\nDomain-0 0\\nair 1\\nold 2\\n"\n');doas.chmod(0o755)
            script='set -eu\n'+status.DOM0_PROBE.replace('/etc/xen/auto',str(root/'auto'))
            env=dict(os.environ,PATH=str(root)+':'+os.environ['PATH'])
            result=subprocess.run(['sh','-s'],input=script,text=True,capture_output=True,check=True,env=env)
            # A failed xl list fails the probe; it never reports an empty guest list.
            doas.write_text('#!/bin/sh\necho "doas: xl: command not found" >&2\nexit 1\n')
            failed=subprocess.run(['sh','-s'],input=script,text=True,capture_output=True,env=env)
            self.assertNotEqual(failed.returncode,0);self.assertNotIn('guests',failed.stdout)
        # A dangling link still starts nothing, but it is drift in the autostart directory.
        self.assertEqual(result.stdout,'guests\nair\nold\nautostart\nair\ngone\n')

    def test_drift_names_the_undeclared_vms(self):
        rows=[{'target':'boxa-dom0','role':'dom0','state':'reachable','guests':['router','old','print','bak']},
              {'target':'boxb-dom0','role':'dom0','state':'unreachable'}]
        with patch.object(status,'machines',return_value={'boxa-router':'running'}):
            value=status.drift(INSTANCE,self.PLAN,rows)
        # A leftover VM of a removed shared zone is drift like any other undeclared VM.
        self.assertEqual(value,{'vms':[{'box':'boxa','guest':'old'},{'box':'boxa','guest':'bak'}]})

    def test_report_keeps_the_machine_list_when_the_declaration_cannot_be_compiled(self):
        view={'instance':INSTANCE}
        with patch.object(status.platform_source,'snapshot',return_value=view), \
                patch.object(status,'machines',return_value={'boxa-dom0':'running'}), \
                patch.object(status,'observe',return_value={'target':'boxa-dom0','state':'unreachable','error':'x'}), \
                patch.object(status,'resource_plan',side_effect=RuntimeError('cannot compile the declared applications: bad')):
            value=status.report()
        self.assertEqual(len(value['machines']),1)
        self.assertEqual(value['drift_error'],'cannot compile the declared applications: bad')


if __name__=='__main__':unittest.main()
