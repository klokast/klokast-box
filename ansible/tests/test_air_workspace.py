import contextlib
import importlib.util
import json
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/tests'))
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import live_tmux_guard  # noqa: F401  Before the workspace code.


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


air = load('client_air', ROOT / 'klokast-dev/lib/air.py')
workspace = load('workspace_air', ROOT / 'ansible/lib/air_workspace.py')


class SelectionTest(unittest.TestCase):
    def status(self, **kwargs):
        return dict(dict(available=True, workspace=False, maintenance=False), **kwargs)

    def choose(self, values, explicit=None):
        return air.choose(['k002', 'k001'], explicit, values.__getitem__)

    def instance(self, countries, llms=None, suffix='fixture.ts.net'):
        value = {'tailscale': {'tailnet-dns-name': suffix}, 'boxes': {b: {'country': c} for b, c in countries.items()}}
        if llms is not None: value['airunner-llms'] = llms
        return value

    def test_preferred_first_and_backup_only_when_it_is_not_usable(self):
        values = {'k001': self.status(), 'k002': self.status()}
        self.assertEqual(self.choose(values), 'k002')
        values['k002']['available'] = False
        with patch('sys.stderr', new_callable=io.StringIO) as notice:
            self.assertEqual(self.choose(values), 'k001')
        self.assertIn('skipped k002-air', notice.getvalue())
        values['k002']['available'] = True
        self.assertEqual(self.choose(values), 'k002')
        with self.assertRaisesRegex(ValueError, 'unavailable|probe failed'):
            values['k002']['available'] = False
            self.choose(values, explicit='k002')

    def test_a_closed_runner_is_skipped(self):
        values = {'k001': self.status(), 'k002': self.status()}
        values['k002'].update(maintenance=True, reservation={'operation': 'a' * 24, 'owner': 'dom0'})
        with patch('sys.stderr', new_callable=io.StringIO) as notice:
            self.assertEqual(self.choose(values), 'k001')
        self.assertIn('skipped k002-air: closed for dom0 update operation ' + 'a' * 24, notice.getvalue())

    def test_unsupported_country_goes_last_whatever_the_hash(self):
        for suffix in ('one.ts.net', 'two.ts.net', 'three.ts.net', 'four.ts.net'):
            order, reasons = air.preference(self.instance({'k001': 'CN', 'k002': 'FR'}, ['claude', 'codex'], suffix),
                                            ['k001', 'k002'])
            self.assertEqual(order, ['k002', 'k001'])
        self.assertIn('Anthropic and OpenAI do not support CN', reasons['k001'])
        order, reasons = air.preference(self.instance({'k001': 'AF', 'k002': 'FR'}, ['codex']), ['k001', 'k002'])
        self.assertEqual(reasons['k001'], 'supported by the LLM providers')
        order, _ = air.preference(self.instance({'k001': 'AF', 'k002': 'FR'}, ['claude']), ['k001', 'k002'])
        self.assertEqual(order, ['k002', 'k001'])

    def test_provider_country_comes_first(self):
        order, reasons = air.preference(self.instance({'k001': 'FR', 'k002': 'US', 'k003': 'DE'}, ['claude', 'codex']),
                                        ['k001', 'k002', 'k003'])
        self.assertEqual(order[0], 'k002')
        self.assertEqual(reasons['k002'], 'in US, the country of the LLM providers')

    def test_stable_hash_selects_among_equal_runners(self):
        value = self.instance({'k001': 'FR', 'k002': 'DE', 'k003': 'IT'}, ['claude'])
        first = air.preference(value, ['k001', 'k002', 'k003'])[0]
        self.assertEqual(air.preference(value, ['k003', 'k001', 'k002'])[0], first)
        self.assertEqual(sorted(first), ['k001', 'k002', 'k003'])
        # A new runner takes the first place only when its own hash wins.
        grown = air.preference(dict(value, boxes=dict(value['boxes'], k004={'country': 'ES'})),
                               ['k001', 'k002', 'k003', 'k004'])[0]
        self.assertEqual([b for b in grown if b != 'k004'], first)

    def test_unknown_client_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'unknown LLM client'):
            air.preference(self.instance({'k001': 'FR'}, ['gemini']), ['k001'])

    def test_explicit_requires_declaration(self):
        with self.assertRaisesRegex(ValueError, 'not declared'):
            self.choose({}, explicit='k003')

    def test_explicit_closed_runner_names_its_closing_operation(self):
        values = {'k001': self.status(workspace=True), 'k002': self.status()}
        values['k001'].update(maintenance=True, reservation={'operation': 'a' * 24, 'owner': 'air'})
        with self.assertRaisesRegex(ValueError, 'k001-air: closed for runner replacement operation ' + 'a' * 24 +
                                    '; it opens again when that operation ends'):
            self.choose(values, explicit='k001')

    def test_mosh_preserves_ssh_configuration_and_clients(self):
        with patch.object(air.shutil, 'which', return_value='/usr/bin/mosh'), patch.object(air.subprocess, 'run') as run:
            run.return_value.returncode = 0
            self.assertEqual(air.attach('k001'), 0)
            args = run.call_args.args[0]
            self.assertIn('agent@k001-air', args)
            self.assertEqual(args[-2:], [air.HELPER, 'open'])
            self.assertNotIn('-d', args)
            self.assertFalse(any('ProxyCommand' in value for value in args))

    def test_probe_separates_transport_command_timeout_and_response_failures(self):
        failures = [
            (subprocess.CompletedProcess([], 255, '', 'Permission denied'), 'SSH connection failed (exit 255): Permission denied'),
            (subprocess.CompletedProcess([], 1, '', 'cannot inspect tmux sessions: access denied'), 'remote workspace status command failed (exit 1)'),
            (subprocess.CompletedProcess([], 0, 'not JSON', ''), 'remote workspace status is invalid JSON'),
            (subprocess.CompletedProcess([], 0, '[]', ''), 'incompatible workspace status'),
            (subprocess.TimeoutExpired('ssh', 20), 'probe timed out after 20 seconds'),
            (FileNotFoundError('ssh is missing'), 'could not run the local SSH probe'),
        ]
        for result, message in failures:
            with self.subTest(message=message):
                kwargs = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
                with patch.object(air.subprocess, 'run', **kwargs):
                    value = air.probe('k001')
                self.assertFalse(value['available'])
                self.assertIn(message, value['error'])

    def test_probe_accepts_readiness_details_and_older_helpers(self):
        value = dict(schema_version=1, hostname='k001-air', attached=0, busy_pids=[], **self.status())
        for details in ({}, {'readiness_errors': ['runner repository is missing: /test/repo']}):
            expected = dict(value, **details)
            with patch.object(air.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(expected), '')):
                self.assertEqual(air.probe('k001'), expected)

    def test_status_shows_the_closing_operation_and_a_missing_prerequisite(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, XDG_CONFIG_HOME=temporary):
            instance = Path(temporary) / 'instance'
            instance.mkdir()
            (instance / 'klokast-instance.json').write_text(json.dumps({
                'schema-version': 1, 'tailscale': {'tailnet-dns-name': 'fixture.ts.net'},
                'boxes': {'k001': {'country': 'CN'}, 'k002': {'country': 'FR'}}, 'airunners': ['k001-air', 'k002-air'],
                'airunner-llms': ['claude', 'codex']}))
            values = {
                'k001': dict(self.status(), attached=1, busy_pids=[]),
                'k002': dict(self.status(), attached=0, busy_pids=[]),
            }
            values['k001'].update(maintenance=True, reservation={'operation': 'replacement-id', 'owner': 'air'})
            values['k002'].update(available=False, readiness_errors=['required runner command is missing: mosh-server'])
            with patch.object(air, 'probe', side_effect=values.__getitem__), patch('sys.stdout', new_callable=io.StringIO) as output:
                self.assertEqual(air.main(['--instance', str(instance), '--status']), 0)
            self.assertIn('closed=True workspace=False attached=1 work=0 closed_by=replacement-id', output.getvalue())
            self.assertIn('error=required runner command is missing: mosh-server', output.getvalue())
            self.assertTrue(output.getvalue().startswith('Preferred runner: k002-air (supported by the LLM providers)'))


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        state = patch.object(workspace, 'STATE', self.directory)
        state.start(); self.addCleanup(state.stop)

    def test_controller_locale_uses_printable_tmux_fields(self):
        calls=[]
        def run(argv,**kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv,0,'main|0|900|800\nuser|notes|1|901|850\n' if argv[0]=='tmux' else '', '')
        with patch.object(workspace,'run',side_effect=run),patch.object(workspace,'processes',return_value={}), \
                patch.object(workspace,'codex_writers',return_value=[]), \
                patch.object(workspace.os,'geteuid',return_value=0), \
                patch.object(workspace,'REPO',self.directory):
            value=workspace.status()
        self.assertEqual(value['attached'],1)
        self.assertTrue(value['workspace'])
        self.assertEqual(value['sessions'][1]['name'],'user|notes')
        self.assertNotIn('\t',next(c for c in calls if c[0]=='tmux')[-1])

    def test_missing_runner_prerequisites_are_reported_separately(self):
        for missing in ('repository', 'tmux', 'mosh-server'):
            with self.subTest(missing=missing):
                def run(argv, **kwargs):
                    if argv[0] == 'tmux':
                        self.assertNotEqual(missing, 'tmux')
                        return subprocess.CompletedProcess(argv, 1, '', 'no server running')
                    return subprocess.CompletedProcess(argv, int(argv[-1] == 'command -v ' + missing), '', '')
                repo = self.directory / 'absent' if missing == 'repository' else self.directory
                with patch.object(workspace, 'run', side_effect=run), patch.object(workspace, 'processes', return_value={}), \
                        patch.object(workspace, 'codex_writers', return_value=[]), \
                        patch.object(workspace.os, 'geteuid', return_value=0), patch.object(workspace, 'REPO', repo):
                    value = workspace.status()
                self.assertFalse(value['available'])
                self.assertEqual(len(value['readiness_errors']), 1)
                self.assertIn(missing, value['readiness_errors'][0])

    def test_detached_work_blocks_but_idle_shells_and_probe_do_not(self):
        rows = {1: dict(parent=0, owned=False, name='init', argv=['init']),
                10: dict(parent=1, owned=True, name='tmux: server', argv=['tmux']),
                11: dict(parent=10, owned=True, name='bash', argv=['-bash']),
                12: dict(parent=11, owned=True, name='python3', argv=['python3', 'long-job.py']),
                13: dict(parent=1, owned=True, name='bash', argv=['bash', '-c', 'sleep 90']),
                20: dict(parent=1, owned=True, name='sshd', argv=['sshd']),
                21: dict(parent=20, owned=True, name='python3', argv=['python3', 'probe'])}
        self.assertEqual(workspace.classify(rows, 21), [12, 13])
        self.assertEqual(workspace.describe(rows, [12, 13]), ['12 python3 (parent 11)', '13 bash (parent 1)'])

    def test_idle_has_no_delay_after_activity(self):
        idle = dict(attached=0, busy_pids=[], sessions=[])
        self.assertTrue(workspace.idle_check(idle, now=100)['idle'])
        for active in (dict(idle, attached=1), dict(idle, busy_pids=[42]),
                       dict(idle, codex_threads=['live'])):
            self.assertFalse(workspace.idle_check(active, now=101)['idle'])
            result = workspace.idle_check(idle, now=102)
            self.assertTrue(result['idle'])
            self.assertEqual(result['hold_seconds'], 0)
        idle['sessions'] = [{'activity': 103}]
        self.assertTrue(workspace.idle_check(idle, now=104)['idle'])
        workspace.write(self.directory / 'activity.json',
                        dict(idle_since=None, last_busy=104, latest_tmux=103))
        self.assertTrue(workspace.idle_check(idle, now=104)['idle'])

    def test_image_idle_matches_fork_parent_but_preserves_unknown_work(self):
        rows={42:dict(parent=1,owned=True,name='codex',argv=['codex','fork','parent']),
              43:dict(parent=1,owned=True,name='codex',argv=['codex','fork','other']),
              44:dict(parent=42,owned=True,name='python3',argv=['python3','work.py'])}
        # A forked TUI keeps its parent ID in argv. Codex reports the commands of its threads natively.
        self.assertEqual(workspace.agent_work(rows,{},['child'],['parent']),[(43,None)])
        value=dict(attached=0,busy_pids=[42,43,44],codex_threads=['child'],sessions=[])
        native=dict(threads=['child'],fork_parents=['parent'],latest=10)
        with patch.object(workspace,'status',side_effect=lambda:dict(value)), \
                patch.object(workspace,'run',return_value=subprocess.CompletedProcess([],0,json.dumps(native),'')):
            # The probe that passed decides; status lists every process that is not an idle shell.
            self.assertTrue(workspace.image_idle()['idle'])
            # The final check detaches each tmux client; other maintenance still waits for a detach.
            value['attached']=1
            self.assertTrue(workspace.image_idle()['idle'])
            self.assertFalse(workspace.idle_check(dict(value,busy_pids=[]))['idle'])
        with patch.object(workspace,'status',return_value=dict(value,attached=0)), \
                patch.object(workspace,'run',side_effect=RuntimeError('Codex discussion is active or needs attention')):
            self.assertFalse(workspace.image_idle()['idle'])
        refusal=subprocess.CompletedProcess([],1,'','AIR image workspace: Claude Code discussion is active or needs attention: PID 8 is waiting\n')
        with patch.object(workspace,'status',return_value=dict(value,attached=0)), \
                patch.object(workspace,'run',return_value=refusal):
            self.assertEqual(workspace.image_idle()['reason'],
                             'Claude Code discussion is active or needs attention: PID 8 is waiting')
        self.assertFalse(workspace.known_codex(rows[42]['argv'],['child']))

    def test_exited_process_does_not_block_but_stopped_and_unknown_work_do(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc = Path(temporary)
            for pid, state in ((10, 'Z'), (11, 'T'), (12, 'S')):
                directory = proc / str(pid)
                directory.mkdir()
                (directory / 'status').write_text(
                    'Name:\tcodex\nState:\t' + state + '\nPPid:\t1\nUid:\t1004 1004 1004 1004\n')
                (directory / 'cmdline').write_bytes(b'')
            rows = workspace.processes(1004, proc)
        self.assertEqual(workspace.classify(rows, 99), [11, 12])
        current = dict(attached=0, sessions=[], busy_pids=workspace.classify({10: rows[10]}, 99))
        self.assertTrue(workspace.idle_check(current, now=100)['idle'])
        self.assertTrue(workspace.idle_check(current, now=7300)['idle'])

    def test_idle_daemon_does_not_block_but_loaded_discussions_and_other_commands_do(self):
        rows={10:dict(parent=1,owned=True,name='codex',argv=['/usr/bin/codex','app-server','daemon','pid-update-loop']),
              11:dict(parent=1,owned=True,name='codex',argv=['/usr/bin/codex','app-server','--listen','unix://','--analytics-default-enabled','--managed-daemon']),
              12:dict(parent=11,owned=True,name='python3',argv=['python3','work.py'])}
        self.assertEqual(workspace.classify(rows,99,live_codex=False),[12])
        self.assertEqual(workspace.classify(rows,99,live_codex=True),[10,11,12])
        value=dict(attached=0,busy_pids=[],sessions=[],codex_threads=['live'])
        self.assertFalse(workspace.idle_check(value,now=10000)['idle'])

    def test_closure_belongs_to_one_operation_and_never_expires(self):
        with patch.object(workspace.os,'geteuid',return_value=0),patch.object(workspace,'image_idle',return_value={'idle':True}):
            self.assertEqual(workspace.close('a'*24,'air'),{'schema_version':2,'operation':'a'*24,'owner':'air'})
            # The same operation closes again on resume; another operation cannot take it over.
            self.assertEqual(workspace.close('a'*24,'air')['operation'],'a'*24)
            with self.assertRaisesRegex(RuntimeError,'closed for runner replacement operation a{24}; resume'):
                workspace.close('b'*24,'dom0')
            with self.assertRaisesRegex(RuntimeError,'not for operation b{24}'):
                workspace.release('b'*24)
        self.assertEqual(workspace.closure(),
                         {'schema_version':2,'operation':'a'*24,'owner':'air'})

    def test_close_refuses_a_running_agent_and_keeps_the_runner_open(self):
        with patch.object(workspace.os,'geteuid',return_value=0), \
                patch.object(workspace,'image_idle',return_value={'idle':False,'reason':'Claude Code session x runs'}):
            with self.assertRaisesRegex(RuntimeError,'an agent runs on the runner.*session x runs'):
                workspace.close('a'*24,'air')
        self.assertIsNone(workspace.closure())

    def test_planned_reservation_of_an_older_helper_does_not_close_the_runner(self):
        workspace.write(self.directory/'maintenance.json',{'operation':'old','phase':'planned','expires_at':10**10})
        self.assertIsNone(workspace.closure())
        with patch.object(workspace.os,'geteuid',return_value=0),patch.object(workspace,'image_action') as restore:
            self.assertEqual(workspace.release('a'*24),{'cleared':True})
        restore.assert_not_called();self.assertFalse((self.directory/'maintenance.json').exists())

    def test_release_restores_and_reports_a_missing_checkpoint(self):
        for restored,expected in (({'restored':False},'not restored: checkpoint missing'),({'phase':'complete'},'restored')):
            with self.subTest(expected=expected):
                workspace.write(self.directory/'maintenance.json',{'schema_version':2,'operation':'a'*24,'owner':'dom0'})
                with patch.object(workspace.os,'geteuid',return_value=0),patch.object(workspace,'image_action',return_value=restored):
                    self.assertEqual(workspace.release('a'*24),{'cleared':True,'workspace':expected})
                self.assertFalse((self.directory/'maintenance.json').exists())

    def test_image_begin_detaches_clients_after_the_final_check(self):
        (self.directory/'workspace.lock').touch()
        order=[]
        with patch.object(workspace.os,'geteuid',return_value=0),patch.object(workspace.time,'time',return_value=100), \
                patch.object(workspace,'image_idle',side_effect=lambda:order.append('check') or {'idle':True}), \
                patch.object(workspace,'detach_clients',side_effect=lambda:order.append('detach') or 2), \
                patch.object(workspace,'image_action',side_effect=lambda action,operation:order.append(action)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(workspace.main(['image-begin','--operation','a'*24,'--owner','air']),0)
        # The closure that refuses a new connection exists before the detach.
        self.assertEqual(order,['check','detach','checkpoint'])
        self.assertEqual((json.loads(out.getvalue())['detached_clients'],json.loads((self.directory/'maintenance.json').read_text())['owner']),
                         (2,'air'))
        (self.directory/'maintenance.json').unlink();order.clear()
        with patch.object(workspace.os,'geteuid',return_value=0), \
                patch.object(workspace,'image_idle',return_value={'idle':False,'reason':'Claude Code discussion is active'}), \
                patch.object(workspace,'detach_clients') as detach,patch.object(workspace,'image_action') as action, \
                contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(workspace.main(['image-begin','--operation','a'*24,'--owner','dom0']),1)
            self.assertEqual(workspace.main(['image-begin','--operation','a'*24]),1)
        detach.assert_not_called();action.assert_not_called()
        self.assertIn('needs --operation and --owner',error.getvalue())
        self.assertIn('an agent runs on the runner or its activity check is unavailable: Claude Code discussion is active',error.getvalue())

    def test_detach_ends_each_client_with_a_message(self):
        listing=subprocess.CompletedProcess([],0,'/dev/pts/3\n/dev/pts/7\nbad;name\n','')
        with patch.object(workspace,'run',side_effect=[listing,None,None]) as run, \
                patch.object(workspace.socket,'gethostname',return_value='k002-air'):
            self.assertEqual(workspace.detach_clients(),2)
        detach=[c.args[0] for c in run.call_args_list[1:]]
        self.assertEqual([argv[:5] for argv in detach],[['tmux','-u','detach-client','-t','/dev/pts/3'],
                                                       ['tmux','-u','detach-client','-t','/dev/pts/7']])
        self.assertEqual(detach[0][5:],['-E','printf "%s\\n" \'k002-air is being updated, so the tmux workspace closed. '
                                       'It returns when the update ends. Check it on the MacBook with `kk status`\''])
        self.assertTrue(all(c.kwargs=={'user':True,'check':False} for c in run.call_args_list))
        # Without a tmux server there is no client; the stop ends any other connection.
        with patch.object(workspace,'run',return_value=subprocess.CompletedProcess([],1,'','no server running')):
            self.assertEqual(workspace.detach_clients(),0)

    def test_open_reattaches_without_detaching_clients_or_new_name(self):
        (self.directory / 'workspace.lock').touch()
        with patch.object(workspace.os, 'geteuid', return_value=1004), patch.object(workspace.pwd, 'getpwnam') as user, \
                patch.object(workspace, 'status', return_value=dict(available=True, maintenance=False, reservation=None)), \
                patch.object(workspace.subprocess, 'call', return_value=0) as execute:
            user.return_value.pw_uid = 1004
            self.assertEqual(workspace.main(['open']), 0)
            self.assertEqual(execute.call_args.args[0], ['tmux', '-u', 'new-session', '-A', '-s', 'main', '-c', str(workspace.REPO)])

    def test_closed_runner_refuses_to_open_and_names_the_operation(self):
        (self.directory/'workspace.lock').touch()
        closed={'schema_version':2,'operation':'a'*24,'owner':'dom0'}
        with patch.object(workspace.os,'geteuid',return_value=1004),patch.object(workspace.pwd,'getpwnam') as user, \
                patch.object(workspace,'status',return_value=dict(available=True,maintenance=True,reservation=closed)), \
                patch.object(workspace.subprocess,'call') as attach,patch('sys.stderr',new_callable=io.StringIO) as error:
            user.return_value.pw_uid=1004
            self.assertEqual(workspace.main(['open','--reconnect']),1)
        attach.assert_not_called()
        self.assertIn('stays closed until dom0 update operation '+'a'*24+' finishes',error.getvalue())

    def test_handoff_and_placement_actions_are_removed(self):
        # Discussions stay on their runner: no action moves, receives or places a workspace.
        for action in ('ready', 'idle', 'handoff-complete', 'placement'):
            with self.subTest(action=action), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                workspace.main([action])

    def test_image_installs_no_handoff_or_placement_file(self):
        import vm_template_inputs
        files=vm_template_inputs.air_root_files(ROOT)
        self.assertFalse({'codex_handoff.py','codex_discussion.py','codex_storage_v0163.json'}
                         &{Path(name).name for name in files})
        self.assertNotIn('usr/local/bin/klokast-codex-handoff',files)

    def test_editor_is_the_busybox_vi_that_the_alpine_image_provides(self):
        shell=(ROOT/'ansible/roles/vm-template-builder/files/air-root/klokast-air.sh').read_text()
        for variable in ('EDITOR','VISUAL','GIT_EDITOR'):
            self.assertIn(f'export {variable}=vi\n',shell)
        self.assertNotIn('=vim',shell)

    def test_shell_tmux_and_git_settings_are_root_owned_and_no_home_startup_file_is_retained(self):
        import yaml
        import vm_template_inputs
        sys.path.insert(0,str(ROOT/'ansible/roles/vm-template-builder/files'))
        import vm_infrastructure_storage as storage
        files=vm_template_inputs.air_root_files(ROOT)
        # The image owns the shell and tmux settings as root files outside the retained home.
        self.assertEqual(files['etc/bash/klokast-air.sh']['mode'],0o644)
        self.assertEqual(files['etc/tmux.conf']['mode'],0o644)
        self.assertTrue(all(name.startswith(('etc/','usr/local/')) for name in files),sorted(files))
        sys.path.insert(0,str(ROOT/'ansible/roles/vm-template-builder/files'))
        import vm_infrastructure_personalize as personalize
        # The controller renders only the files that depend on Instance values.
        self.assertFalse(set(personalize.RUNNER_FILES)&set(files))
        tasks=yaml.safe_load((ROOT/'ansible/roles/air-candidate/tasks/main.yml').read_text())
        written=[t['ansible.builtin.copy']['dest'] for t in tasks if 'ansible.builtin.copy' in t]
        self.assertEqual(written,['{{ air_candidate_result }}'])
        self.assertFalse(any(m in t for t in tasks for m in ('ansible.builtin.file','ansible.builtin.blockinfile','ansible.builtin.template')))
        startup={'.bashrc','.bash_profile','.profile','.tmux.conf','.gitconfig'}
        self.assertEqual(startup&set(storage.AIR_HOME),set())
        self.assertNotIn('.local/bin',' '.join(storage.AIR_HOME)+files['etc/bash/klokast-air.sh']['content'])

    def test_failed_login_attach_returns_to_the_interactive_shell(self):
        import pty
        import textwrap
        block=(ROOT/'ansible/roles/vm-template-builder/files/air-root/klokast-air.sh').read_text()
        helper=self.directory/'helper';helper.write_text('#!/bin/sh\nexit 1\n');helper.chmod(0o700)
        tmux=self.directory/'tmux';tmux.write_text('#!/bin/sh\nexit 0\n');tmux.chmod(0o700)
        block=block.replace('/usr/local/bin/klokast-air-workspace',str(helper))
        env=dict(os.environ,PATH=str(self.directory)+':'+os.environ['PATH']);env.pop('TMUX',None)
        master,slave=pty.openpty()
        try:
            p=subprocess.Popen(['bash','--noprofile','--norc','-ic',block+'\nprintf SHELL_REMAINS_OPEN'],
                stdin=slave,stdout=slave,stderr=slave,env=env)
            p.wait(timeout=10);os.close(slave);slave=None
            output=b''
            while True:
                try:data=os.read(master,4096)
                except OSError:break
                if not data:break
                output+=data
            self.assertIn(b'SHELL_REMAINS_OPEN',output)
        finally:
            if slave is not None:os.close(slave)
            os.close(master)


if __name__ == '__main__':
    unittest.main()
