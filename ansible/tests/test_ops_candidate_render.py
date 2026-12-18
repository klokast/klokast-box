"""The guardian renders the controller files for the finalizer before the freeze."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/roles/vm-template-builder/files'))
sys.path.insert(0, str(ROOT / 'ansible/lib'))
import vm_control_personalize as guest

STUB = '/usr/local/sbin/platform-source'
GROUP = yaml.safe_load((ROOT / 'ansible/inventory-policy/group_vars/ops.yml').read_text())


def reply():
    """The platform-source reply of k002-ops, calculated with the guard."""
    import authority_fixture
    return {'schema_version': 2, 'source': 'instance', 'controllers': authority_fixture.controllers(
        'k002', authority_fixture.instance(('k001', 'k002'), boxes=('k001', 'k002'), platform_owner='k002'))}


@unittest.skipUnless(shutil.which('ansible-playbook'), 'ansible-playbook is required')
class ControllerRender(unittest.TestCase):
    def render(self, nightly):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            for role in ('ops-candidate', 'ops-controller'):
                shutil.copytree(ROOT / 'ansible/roles' / role, work / 'roles' / role)
            (work / 'playbooks').mkdir()
            shutil.copy(ROOT / 'ansible/playbooks/74-ops-candidate-render.yml', work / 'playbooks')
            stub = work / 'platform-source'
            stub.write_text("#!/bin/sh\necho '" + json.dumps(reply()) + "'\n")
            stub.chmod(0o700)
            tasks = work / 'roles/ops-controller/tasks/nightly-schedule.yml'
            self.assertIn(STUB, tasks.read_text())
            tasks.write_text(tasks.read_text().replace(STUB, str(stub)))
            # The connection values of the real inventory: the render must not use them.
            host = {'node_hostname': 'k001-ops', 'ansible_connection': 'ssh', 'ansible_host': '192.0.2.1',
                    'ansible_become': True, 'ansible_become_method': 'doas', 'ansible_user': 'neo',
                    'ansible_python_interpreter': '/nonexistent/python3',
                    'platform_magicdns_suffix': 'tail0000.ts.net', 'ops_infra_user': 'smith', 'ops_app_user': 'minion', 'ops_approved_state_root': '/var/lib/klokast/approved-state',
                    'ops_git_user_name': GROUP['ops_git_user_name'], 'ops_git_user_email': 'smith@k001-ops',
                    'ops_controller_tailscale_wrappers': GROUP['ops_controller_tailscale_wrappers'],
                    'ops_github_known_hosts': GROUP['ops_github_known_hosts'],
                    'ops_controller_secret_authority_wrappers': ['ksa-static-site', 'ksa-instance-key', 'ksa-air-git'],
                    'ops_controller_nightly_time': '03:00'}
            (work / 'hosts.json').write_text(json.dumps({'all': {'children': {'ops': {'hosts': {'k001-ops': host}}}}}))
            result = work / 'out/ops-files.json'; result.parent.mkdir()
            (work / 'args.json').write_text(json.dumps({
                'ops_candidate_result': str(result), 'ops_controller_nightly_service_roles': nightly['roles'],
                'ops_controller_nightly_services': nightly['all'], 'ops_controller_nightly_enabled': nightly['enabled'],
                'ops_controller_nightly_dom0': nightly['dom0']}))
            run = subprocess.run(['ansible-playbook', '-i', str(work / 'hosts.json'),
                                  str(work / 'playbooks/74-ops-candidate-render.yml'),
                                  '--limit', 'k001-ops', '-e', '@' + str(work / 'args.json')],
                                 cwd=work, capture_output=True, text=True, timeout=120,
                                 env=dict(os.environ, ANSIBLE_ROLES_PATH=str(work / 'roles')))
            self.assertEqual(run.returncode, 0, run.stdout[-3000:] + run.stderr[-3000:])
            return json.loads(result.read_text())

    def test_the_render_gives_exactly_the_files_that_the_finalizer_accepts(self):
        files = self.render({'roles': ['vpn-egress', 'air'], 'all': False, 'enabled': True, 'dom0': False})
        guest.validate_ops_files({'infrastructure_creation': {'ops_files': files}})
        self.assertEqual(files['/home/smith/.gitconfig']['content'],
                         '[user]\n\tname = Klokast Infra\n\temail = smith@k001-ops\n'
                         '[init]\n\tdefaultBranch = main\n[pull]\n\tff = only\n')
        self.assertIn('CanonicalDomains tail0000.ts.net\n',
                      files['/etc/ssh/ssh_config.d/20-klokast-tailnet-hosts.conf']['content'])
        # GitHub host keys come from the root that the finalizer writes, never from the retained home.
        self.assertEqual(files['/etc/ssh/ssh_known_hosts']['content'], '\n'.join(GROUP['ops_github_known_hosts']) + '\n')
        self.assertRegex(files['/etc/ssh/ssh_known_hosts']['content'], r'\Agithub[.]com ssh-rsa [A-Za-z0-9+/]+={0,3}\n\Z')
        self.assertIn('Host github.com ssh.github.com\n    StrictHostKeyChecking yes\n    UpdateHostKeys no\n'
                      '    UserKnownHostsFile none\n    GlobalKnownHostsFile /etc/ssh/ssh_known_hosts\n',
                      files['/etc/ssh/ssh_config.d/10-klokast-github.conf']['content'])
        self.assertIn('/usr/local/sbin/ts-authkey-mint, ', files['/etc/sudoers.d/10-smith-tailscale']['content'])
        self.assertIn('permit nopass smith as root cmd /usr/local/sbin/ksa-github-metadata\n',
                      files['/etc/doas.d/20-klokast-controller.conf']['content'])
        hours = reply()['controllers']['maintenance_hours']
        job = ' * * * /usr/bin/timeout 43200 /usr/local/sbin/ops-controller-nightly '
        log = ' >/dev/null 2>>/var/lib/klokast/ops-nightly/cron.log\n'
        self.assertEqual(files['/etc/crontabs/smith']['content'],
                         '# Managed by the ops-controller role. See doc/platform-deploy.md#nightly-schedule.\n'
                         '0 ' + str((3 + hours['k001']['owner']) % 24) + job +
                         '--box k001 --service-role vpn-egress --service-role air' + log +
                         '0 ' + str((3 + hours['k002']['guardian']) % 24) + job + '--guardian --box k002' + log)

    def test_a_disabled_schedule_keeps_its_jobs_as_comments_and_the_guardian_can_update_dom0(self):
        files = self.render({'roles': [], 'all': True, 'enabled': False, 'dom0': True})
        lines = files['/etc/crontabs/smith']['content'].splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(line.startswith('#0 ') for line in lines[1:]), lines)
        self.assertIn('--box k001 --services >', lines[1])
        self.assertIn('--guardian --box k002 --dom0 >', lines[2])

    def test_the_guardian_probe_reads_the_rendered_selection_again(self):
        import shlex
        import textwrap
        import types
        import vm_control_probe
        # The nightly part of the remote probe, run on the rendered schedule.
        start = vm_control_probe.PROBE.index(' cron=subprocess.run(')
        end = vm_control_probe.PROBE.index("'dom0':any(", start)
        end = vm_control_probe.PROBE.index('\n', end)
        code = textwrap.dedent(vm_control_probe.PROBE[start:end])
        for nightly in ({'roles': ['air'], 'all': False, 'enabled': True, 'dom0': True},
                        {'roles': ['vpn-egress', 'air'], 'all': False, 'enabled': False, 'dom0': False}):
            content = self.render(nightly)['/etc/crontabs/smith']['content']
            fake = types.SimpleNamespace(run=lambda *_a, **_k: types.SimpleNamespace(returncode=0, stdout=content))
            scope = {'subprocess': fake, 'shlex': shlex}
            exec(code, scope)
            self.assertEqual(scope['nightly'], nightly)

class ControllerFreeze(unittest.TestCase):
    def test_the_render_receives_the_schedule_selection_of_the_current_root(self):
        import vm_control_configuration
        nightly = {'roles': ['air'], 'all': False, 'enabled': True, 'dom0': True}
        written = {}

        def playbook(argv, **_kwargs):
            arguments = json.loads(Path(argv[argv.index('-e') + 1][1:]).read_text())
            written.update(arguments)
            Path(arguments['ops_candidate_result']).write_text('{}')
            return subprocess.CompletedProcess(argv, 0)
        with patch.object(vm_control_configuration.subprocess, 'run', side_effect=playbook):
            self.assertEqual(vm_control_configuration.ops_files('k001', nightly), {})
        self.assertEqual({k: v for k, v in written.items() if k != 'ops_candidate_result'},
                         {'ops_controller_nightly_service_roles': ['air'], 'ops_controller_nightly_services': False,
                          'ops_controller_nightly_enabled': True, 'ops_controller_nightly_dom0': True})


if __name__ == '__main__':
    unittest.main()
