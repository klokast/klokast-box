"""Entrypoint installation and frozen interpreter contracts."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO/'ansible/lib'))
import vm_service_updates as updates


class ModuleContracts(unittest.TestCase):
    def test_recovery_install_reads_the_assignment_of_each_supported_role(self):
        import yaml
        sys.path.insert(0, str(REPO/'ansible/roles/vm-update-recovery/files'))
        from vm_update_native import ROLES
        tasks = yaml.safe_load((REPO/'ansible/roles/vm-update-recovery/tasks/main.yml').read_text())
        [task] = [t for t in tasks if isinstance(t.get('ansible.builtin.command'), dict)
                  and 'assignment-status' in t['ansible.builtin.command'].get('argv', [])]
        # A removed role fails this check, and the role then never persists the installed recovery code.
        self.assertEqual(sorted(task['loop']), sorted(ROLES))

    def test_service_playbook_admits_router_and_checks_target_before_execution(self):
        import yaml
        if not shutil.which('ansible-playbook'):
            self.skipTest('controller Ansible is required')
        source = yaml.safe_load((REPO/'ansible/playbooks/74-vm-service-update.yml').read_text())[0]
        with tempfile.TemporaryDirectory() as temporary:
            play = Path(temporary)/'admission.yml'
            play.write_text(yaml.safe_dump([{'hosts':'all', 'connection':'local', 'gather_facts':False,
                'tasks':[source['pre_tasks'][0]]}]))
            for role, hosts, succeeds in [('router','boxa-dom0,',True), ('vpn-egress','boxa-dom0,',True), ('bak','boxa-dom0,',False),
                    ('unknown','boxa-dom0,',False), ('router','boxb-dom0,',False),
                    ('router','boxa-dom0,boxb-dom0,',False)]:
                with self.subTest(role=role,hosts=hosts):
                    result = subprocess.run(['ansible-playbook','-i',hosts,str(play),'-e',json.dumps({
                        'service_box':'boxa','service_role':role,'service_action':'prepare'})],
                        text=True,capture_output=True,timeout=60,
                        env=dict(os.environ,ANSIBLE_STDOUT_CALLBACK='default',ANSIBLE_NOCOLOR='1'))
                    self.assertEqual(result.returncode == 0,succeeds,result.stdout+result.stderr)

    def test_service_command_runs_with_only_the_ansible_staged_modules(self):
        import yaml
        play = yaml.safe_load((REPO/'ansible/playbooks/74-vm-service-update.yml').read_text())[0]
        stage = play['vars']['service_helper_sources']
        writer = play['tasks'][1]['block'][1]['ansible.builtin.command']['argv'][2]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            files = {item['name']: (REPO/'ansible/playbooks'/item['source']).read_text() for item in stage}
            files.update({'config.json': json.dumps({'role': 'bak'}), 'receipt.json': json.dumps({'files': {}})})
            staged = subprocess.run([sys.executable, '-c', writer, str(directory)],
                                    input=json.dumps(files), text=True, capture_output=True, timeout=30)
            self.assertEqual(staged.returncode, 0, staged.stderr)
            self.assertEqual({p.name: p.read_text() for p in directory.iterdir()}, files)
            self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in directory.iterdir()))
            result = subprocess.run([sys.executable, str(directory/'vm-service-update'), '--help'],
                                    cwd='/', text=True, capture_output=True, timeout=30,
                                    env={k:v for k,v in os.environ.items() if k != 'PYTHONPATH'})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('reboot-complete', result.stdout)

    def test_helper_staging_refuses_path_escape_and_existing_files(self):
        import yaml
        play = yaml.safe_load((REPO/'ansible/playbooks/74-vm-service-update.yml').read_text())[0]
        writer = play['tasks'][1]['block'][1]['ansible.builtin.command']['argv'][2]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)/'stage'; directory.mkdir()
            kept = directory/'kept'; kept.write_text('original')
            for files in ({'../outside': 'bad'}, {'/absolute': 'bad'}, {'..': 'bad'},
                          {'kept': 'changed'}, {'valid': None}):
                with self.subTest(files=files):
                    result = subprocess.run([sys.executable, '-c', writer, str(directory)],
                                            input=json.dumps(files), text=True, capture_output=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(kept.read_text(), 'original')
                    self.assertEqual(list(directory.iterdir()), [kept])
                    self.assertEqual(list(Path(temporary).iterdir()), [directory])

    def test_installed_transaction_cli_imports_only_its_adjacent_modules(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = REPO/'ansible/roles/vm-update-recovery/files'
            for name in ('vm-update-transaction', 'vm_update_engine.py', 'vm_update_native.py'):
                shutil.copyfile(source/name, directory/name)
            result = subprocess.run([sys.executable, '-I', str(directory/'vm-update-transaction'), '--help'],
                                    cwd='/', text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('assignment-status', result.stdout)

    def test_frozen_worker_does_not_use_inherited_python_modules(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            public = work/'public'
            (public/'ansible/bin').mkdir(parents=True)
            (public/'ansible/lib').mkdir()
            shutil.copyfile(REPO/'ansible/bin/vm-service-resume', public/'ansible/bin/vm-service-resume')
            (public/'ansible/lib/ops_replacement_inputs.py').write_text(
                'from pathlib import Path\n'
                'def recover(record, **kw):\n'
                '    return Path(__file__).resolve().parents[3], {"service_configuration": {}}\n')
            (public/'ansible/lib/vm_service_updates.py').write_text(
                'from pathlib import Path\nimport sys\nROOT = Path("/unused")\n'
                'def authority(box, role): return None\n'
                'def finish(*args, **kw):\n'
                '    print("live progress", flush=True)\n'
                '    print("live diagnostic", file=sys.stderr, flush=True)\n'
                '    log = Path(__file__).resolve().parents[3] / "execution.log"\n'
                '    assert "live progress" in log.read_text() and "live diagnostic" in log.read_text()\n'
                '    assert log.stat().st_mode & 0o777 == 0o600\n'
                '    return {"module": str(Path(__file__).resolve())}\n')
            poison = work/'poison'; poison.mkdir()
            (poison/'vm_service_updates.py').write_text('raise RuntimeError("current checkout imported")\n')
            with patch.dict(os.environ, {'PYTHONPATH': str(poison)}):
                result = updates.finish_frozen('boxa', 'vpn-egress', work,
                    {'service_configuration': {}}, {}, 'a'*24, 'b'*24, 'c'*128)
            self.assertEqual(result['module'], str(public/'ansible/lib/vm_service_updates.py'))

    def test_a_failed_frozen_worker_gives_its_native_error_and_one_resume_command(self):
        resume = '; resume with: ansible/bin/platform-update update --box boxa --role air --resume ' + 'a'*24
        native = ('runner maintenance failed on boxa-air: air workspace: workspace command failed: su: AIR image workspace: '
                  'cannot identify one Claude Code discussion in a workspace pane')
        worker = 'vm-service-resume: '
        for code, cause in (
                # The worker adds its resume command to its error.
                (f'print("PLAY RECAP", flush=True); sys.exit({worker + native + resume!r})', native),
                (f'print({worker + "first line"!r}); print("second line"); sys.exit(1)', 'first line | second line'),
                # A worker that ended without its error line: its last lines name the cause.
                ('raise ImportError("no module named x")', 'ImportError: no module named x'),
                ('sys.exit(3)', 'exit status 3: ')):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as temporary:
                work = Path(temporary)
                (work/'public/ansible/bin').mkdir(parents=True)
                (work/'public/ansible/bin/vm-service-resume').write_text('import sys\n' + code + '\n')
                with self.assertRaises(RuntimeError) as failed:
                    updates.finish_frozen('boxa', 'air', work, {'service_configuration': {}}, {}, 'a'*24, 'b'*24, 'c'*128)
                text = str(failed.exception)
                self.assertTrue(text.startswith('frozen service execution failed: '), text)
                self.assertIn(cause, text)
                self.assertTrue(text.endswith('; inspect ' + str(work/'execution.log') + resume), text)
                self.assertEqual(text.count('resume with: '), 1)

    def test_command_help_and_retired_contracts(self):
        for command, selectors in (('platform-update', ['update', '--help']),
                                   ('platform-vpn-egress', ['--help'])):
            result = subprocess.run([sys.executable, str(REPO/'ansible/bin'/command), *selectors],
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([sys.executable, str(REPO/'ansible/bin/platform-update'), 'replace'],
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn('invalid choice', result.stderr)

    def test_rebuild_resume_retirement_and_nightly_selectors_are_mutually_exclusive(self):
        for command,args in (
            ('platform-update',['update','--box','boxa','--role','vpn-egress','--rebuild','--resume','a'*24]),
            ('platform-update',['update','--box','boxa','--role','vpn-egress','--retire-older','--rebuild']),
            ('ops-controller-nightly',['--services','--service-role','vpn-egress'])):
            result=subprocess.run([sys.executable,str(REPO/'ansible/bin'/command),*args],
                                  text=True,capture_output=True,timeout=30)
            self.assertEqual(result.returncode,2,result.stderr)
            self.assertIn('not allowed' if command=='ops-controller-nightly' else 'cannot accompany',result.stderr)
