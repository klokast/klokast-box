"""The controller renders the Instance-dependent runner files for the finalizer."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/roles/vm-template-builder/files'))
import vm_infrastructure_personalize as personalize

HOOK = """#!/bin/sh
# bootstrap-dns: 1.1.1.1 8.8.8.8
# Static network DNS is desired configuration; resolv.conf is runtime output.
set -eu
[ "${IFACE:-}" = eth0 ] || exit 0
/usr/sbin/nft -f /etc/klokast/dns-filter.nft
# Images and older guests can have resolver output without OpenResolv signature.
/usr/sbin/resolvconf -u
{
    printf 'nameserver %s\\n' NAMESERVERS
} | /usr/sbin/resolvconf -a eth0.klokast
"""


@unittest.skipUnless(shutil.which('ansible-playbook'), 'ansible-playbook is required')
class RunnerRender(unittest.TestCase):
    def render(self, harness='claude'):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            for role in ('air-candidate', 'vm-dns'):
                shutil.copytree(ROOT / 'ansible/roles' / role, work / 'roles' / role)
            (work / 'playbooks').mkdir()
            shutil.copy(ROOT / 'ansible/playbooks/74-air-candidate-render.yml', work / 'playbooks')
            stub = work / 'platform-source'
            # The platform-source reply of k002-ops, calculated with the guard.
            import authority_fixture
            reply = {'schema_version': 2, 'source': 'instance', 'controllers': authority_fixture.controllers(
                'k002', authority_fixture.instance(('k001', 'k002'), boxes=('k001', 'k002'), platform_owner='k002'))}
            stub.write_text("#!/bin/sh\necho '" + json.dumps(reply) + "'\n")
            stub.chmod(0o700)
            tasks = work / 'roles/air-candidate/tasks/main.yml'
            tasks.write_text(tasks.read_text().replace('/usr/local/sbin/platform-source', str(stub)))
            # The connection values of the real inventory: the render must not use them.
            host = {'node_hostname': 'k002-air', 'ansible_connection': 'ssh', 'ansible_host': '192.0.2.1',
                    'ansible_become': True, 'ansible_become_method': 'doas', 'ansible_user': 'neo',
                    'ansible_python_interpreter': '/nonexistent/python3'}
            inventory = {'all': {'children': {'air': {'hosts': {'k002-air': host}}},
                'vars': {'platform_vpn_egress': {'ipv4_address': '192.168.200.41'}}}}
            (work / 'hosts.json').write_text(json.dumps(inventory))
            result = work / 'out/runner-files.json'; result.parent.mkdir()
            (work / 'args.json').write_text(json.dumps({'air_candidate_result': str(result),
                                                        'air_candidate_bootstrap_dns': ['1.1.1.1', '8.8.8.8'],
                                                        'air_candidate_git_user': 'lechat',
                                                        'air_candidate_retention_days': 21,
                                                        'air_candidate_harness': harness}))
            run = subprocess.run(['ansible-playbook', '-i', str(work / 'hosts.json'),
                                  str(work / 'playbooks/74-air-candidate-render.yml'),
                                  '--limit', 'k002-air', '-e', '@' + str(work / 'args.json')],
                                 cwd=work, capture_output=True, text=True, timeout=120,
                                 env=dict(os.environ, ANSIBLE_ROLES_PATH=str(work / 'roles')))
            self.assertEqual(run.returncode, 0, run.stdout[-3000:] + run.stderr[-3000:])
            return json.loads(result.read_text())

    def test_the_runner_keeps_the_bootstrap_resolvers_and_has_no_proxy(self):
        files = self.render()
        self.assertEqual(set(files), {'etc/gitconfig', 'etc/claude-code/managed-settings.json',
                                      'etc/klokast/dns-filter.nft', 'etc/network/if-up.d/10-klokast-dns'})
        self.assertEqual(files['etc/gitconfig'], '# BEGIN KLOKAST RUNNER AUTHOR\n[user]\n    name = lechat\n'
                                                 '    email = lechat@k002-air\n# END KLOKAST RUNNER AUTHOR\n')
        self.assertEqual(files['etc/network/if-up.d/10-klokast-dns'],
                         HOOK.replace("NAMESERVERS\n", "1.1.1.1\n    printf 'nameserver %s\\n' 8.8.8.8\n"))
        self.assertNotIn('chain output', files['etc/klokast/dns-filter.nft'])
        settings = json.loads(files['etc/claude-code/managed-settings.json'])
        self.assertEqual(settings['permissions']['allow'], ['Bash(tailscale ssh smith@k001-ops:*)',
                                                            'Bash(tailscale ssh smith@k002-ops:*)'])
        self.assertEqual(settings['env']['DISABLE_AUTOUPDATER'], '1')
        self.assertEqual(settings['cleanupPeriodDays'], 21)
        # Each session start and end writes the live workspace record of the runner.
        for event in ('SessionStart', 'SessionEnd'):
            self.assertEqual(settings['hooks'][event], [{'hooks': [{
                'type': 'command', 'timeout': 30, 'command': '/usr/local/bin/klokast-air-workspace record --claude-hook'}]}])
        personalize.validate_runner_files({'role': 'air', 'runner_files': files})
        # A runner without Claude Code gets the same files without the Claude Code settings.
        del files['etc/claude-code/managed-settings.json']
        codex = self.render('codex')
        self.assertEqual(codex, files)
        personalize.validate_runner_files({'role': 'air', 'runner_files': codex})


class RunnerFileValidation(unittest.TestCase):
    FILES = {'etc/gitconfig': 'a\n', 'etc/claude-code/managed-settings.json': '{}\n',
             'etc/klokast/dns-filter.nft': 'b\n', 'etc/network/if-up.d/10-klokast-dns': 'c\n'}

    def test_only_the_runner_has_complete_rendered_files(self):
        personalize.validate_runner_files({'role': 'air', 'runner_files': dict(self.FILES)})
        personalize.validate_runner_files({'role': 'ops'})
        for value in ({'role': 'air'}, {'role': 'ops', 'runner_files': dict(self.FILES)},
                      {'role': 'air', 'runner_files': {k: v for k, v in self.FILES.items() if k != 'etc/gitconfig'}},
                      {'role': 'air', 'runner_files': dict(self.FILES, **{'etc/klokast/vpn-egress.json': '{}'})},
                      {'role': 'air', 'runner_files': dict(self.FILES, **{'etc/shadow': 'x'})},
                      {'role': 'air', 'runner_files': dict(self.FILES, **{'etc/gitconfig': ''})}):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, 'runner'):
                personalize.validate_runner_files(value)


class RunnerFreeze(unittest.TestCase):
    def test_the_declared_harness_gives_the_git_user(self):
        sys.path.insert(0, str(ROOT / 'ansible/lib'))
        from vm_control_configuration import declared_runner
        instance = {'airunners': {'boxa-air': {'harness': 'codex', 'privilege': 'klokast'}},
                    'airunner-git-users': {'claude': 'claude', 'codex': 'coder'}}
        self.assertEqual(declared_runner('boxa-air', instance), {'harness': 'codex', 'git_user': 'coder', 'retention_days': 14})
        self.assertEqual(declared_runner('boxa-air', dict(instance, **{'airunner-retention-days': 30}))['retention_days'], 30)
        with self.assertRaisesRegex(RuntimeError, 'does not declare the runner boxa-air-x'):
            declared_runner('boxa-air-x', instance)

    def test_a_runner_replacement_freezes_its_rendered_files(self):
        from unittest.mock import patch
        sys.path.insert(0, str(ROOT / 'ansible/lib'))
        import vm_control_updates
        public = {'role': 'air', 'bootstrap_dns': ['1.1.1.1', '8.8.8.8']}
        files = dict(RunnerFileValidation.FILES)
        with patch.object(vm_control_updates.platform_source, 'snapshot',
                          return_value={'rendered': {'projection': {}}}), \
                patch.object(vm_control_updates, 'guest_config', return_value=public), \
                patch.object(vm_control_updates, 'runner_files', return_value=files) as render:
            values = vm_control_updates.configuration('boxa', 'air', {'accounts': {}, 'persistent_storage': True})
        render.assert_called_once_with('boxa-air', public)
        self.assertEqual(values['infrastructure_creation']['runner_files'], files)


if __name__ == '__main__':
    unittest.main()
