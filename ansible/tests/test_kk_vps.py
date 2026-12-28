"""kk vps with a stand-in Terraform and a stand-in ssh: no machine is made. ssh-keygen and `ssh -G` are real."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'klokast-dev/lib'))
import vps  # noqa: E402

TOKEN = 'synthetic-provider-token'
# Terraform keeps its state in the file that `init` names. Each call records its arguments and its environment.
TERRAFORM = r'''#!/usr/bin/env python3
import json, os, signal, sys, time
root, args = os.environ['VPS_TEST'], sys.argv[1:]
with open(root + '/terraform-calls', 'a') as stream:
    print(json.dumps({'args': args, 'env': {k: v for k, v in os.environ.items()
                      if k.startswith(('TF_', 'HCLOUD_', 'VULTR_', 'CHECKPOINT'))}}), file=stream)
action, data = args[1], os.environ['TF_DATA_DIR']
if action == os.environ.get('VPS_FAIL'):
    print('Error: native ' + action + ' error', file=sys.stderr)
    if action == 'apply':
        open(json.load(open(data + '/state-path')), 'w').write('partial')
    sys.exit(1)
if action == 'init':
    os.makedirs(data, exist_ok=True)
    path = next(a for a in args if a.startswith('-backend-config=path=')).split('path=', 1)[1]
    json.dump(path, open(data + '/state-path', 'w'))
elif action == 'apply':
    if os.environ.get('VPS_INTERRUPT'):
        # Ctrl-C reaches the whole process group; Terraform needs a moment to save its state.
        os.kill(os.getppid(), signal.SIGINT)
        time.sleep(0.5)
    open(json.load(open(data + '/state-path')), 'w').write('state')
    if os.environ.get('VPS_INTERRUPT'):
        sys.exit(1)
elif action == 'output':
    print('192.0.2.7', end='')
'''
SSH = r'''#!/bin/sh
echo "$*" >>"$VPS_TEST/ssh-calls"
[ -z "${VPS_SSH_FAIL:-}" ] || { echo "Host key verification failed." >&2; exit 255; }
[ "$4" != sh ] || cat >"$VPS_TEST/provision"
'''


# The stand-in swiftc writes a stand-in program. That one "encrypts" with base64, and records its arguments.
SWIFTC = r'''#!/bin/sh
[ -z "${VPS_SWIFT_FAIL:-}" ] || { echo "error: native swiftc error" >&2; exit 1; }
[ "$1" = -o ] && [ -f "$3" ] || exit 9
cat >"$2" <<'PROGRAM'
#!/bin/sh
echo "$*" >>"$VPS_TEST/touch-id-calls"
[ -z "${VPS_TOUCH_FAIL:-}" ] || { echo "Touch ID: native error" >&2; exit 1; }
case $1 in seal) base64 ;; open) base64 -d ;; esac
PROGRAM
chmod 755 "$2"
'''


class DisposableMachine(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'bin').mkdir()
        self.command('terraform', TERRAFORM.replace('/usr/bin/env python3', sys.executable))
        self.command('ssh', SSH)
        self.command('swiftc', SWIFTC)
        self.machine = self.root / '.local/state/klokast/vps/build'
        patches = [mock.patch.dict(os.environ, {
            'HOME': str(self.root), 'VPS_TEST': str(self.root), 'PATH': f"{self.root / 'bin'}:{os.environ['PATH']}",
            'TF_LOG': 'trace', 'TF_CLI_ARGS': '-target=other', 'HCLOUD_TOKEN': 'token of another project'}),
            mock.patch('getpass.getpass', return_value=TOKEN), mock.patch.object(vps, 'POLL', 0)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def command(self, name, text):
        (self.root / 'bin' / name).write_text(text)
        (self.root / 'bin' / name).chmod(0o755)

    def kk(self, *args, code=0, confirm='y', **environment):
        output, error = io.StringIO(), io.StringIO()
        # The first answer is the confirmation; the second one is "do not open the browser".
        with mock.patch.dict(os.environ, environment), mock.patch('builtins.input', side_effect=[confirm, 'n']), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            self.assertEqual(vps.main(list(args)), code, error.getvalue())
        return output.getvalue() if code != 2 else error.getvalue()

    def calls(self):
        path = self.root / 'terraform-calls'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_machine_is_made_provisioned_listed_and_deleted(self):
        for provider, variable in (('hetzner', 'HCLOUD_TOKEN'), ('vultr', 'VULTR_API_KEY')):
            with self.subTest(provider=provider):
                (self.root / 'terraform-calls').unlink(missing_ok=True)
                self.assertIn('kk vps delete build', self.kk('create', 'build', '--provider', provider))
                self.assertIn('live-build', (self.root / 'provision').read_text())
                self.assertRegex(self.kk('list'), r'build +%s' % provider)
                self.assertEqual(self.machine.stat().st_mode & 0o777, 0o700)
                for path in self.machine.iterdir():
                    if path.is_file() and not path.name.endswith(('.pub', '.tfstate')):
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)
                    if path.is_file():
                        self.assertNotIn(TOKEN, path.read_text(), path)
                self.kk('delete', 'build')
                self.assertFalse(self.machine.exists())
                self.assertEqual([call['args'][1] for call in self.calls()], ['init', 'apply', 'output', 'init', 'destroy'])
                for call in self.calls():
                    self.assertEqual(call['args'][0], '-chdir=' + str(REPO / 'klokast-dev/terraform' / provider))
                    self.assertNotIn(TOKEN, ' '.join(call['args']))
                    self.assertEqual(call['env'], {variable: TOKEN, 'TF_DATA_DIR': str(self.machine / 'terraform'),
                                                   'TF_IN_AUTOMATION': '1', 'CHECKPOINT_DISABLE': '1'})
                self.assertIn('-lockfile=readonly', self.calls()[0]['args'])

    def test_the_first_connection_knows_the_host_key_and_obeys_the_policy(self):
        self.kk('create', 'build', '--provider', 'hetzner')
        variables = json.loads((self.machine / 'variables.tfvars.json').read_text())
        self.assertRegex(variables['public_key'], r'\Aecdsa-sha2-nistp384 \S+\Z')
        header, document = variables['user_data'].split('\n', 1)
        self.assertEqual(header, '#cloud-config')
        first_boot = json.loads(document)
        self.assertEqual((self.machine / 'known_hosts').read_text(), 'build ' + first_boot['ssh_keys']['rsa_public'] + '\n')
        self.assertEqual(first_boot['ssh_keys']['rsa_private'], (self.machine / 'host_key').read_text())
        server = first_boot['write_files'][0]
        self.assertEqual(server['path'], '/etc/ssh/sshd_config.d/00-klokast.conf')
        policy = (REPO / 'ansible/lib/ssh-crypto-policy.conf').read_text()
        for line in ('PasswordAuthentication no', 'HostKey /etc/ssh/ssh_host_rsa_key', *policy.splitlines()):
            self.assertIn(line, server['content'].splitlines())
        # The real client: the first value of an option wins.
        client = subprocess.run(['ssh', '-G', '-F', self.machine / 'ssh_config', 'build'], capture_output=True, text=True,
                                env={**os.environ, 'PATH': os.environ['PATH'].split(':', 1)[1]})
        self.assertEqual(client.returncode, 0, client.stderr)
        options = dict(line.split(' ', 1) for line in client.stdout.splitlines() if ' ' in line)
        for option, value in {'hostname': '192.0.2.7', 'user': 'root', 'stricthostkeychecking': 'true', 'hostkeyalias': 'build',
                              'kexalgorithms': 'mlkem768x25519-sha256', 'hostkeyalgorithms': 'rsa-sha2-512',
                              'ciphers': 'aes256-gcm@openssh.com', 'pubkeyacceptedalgorithms': 'ecdsa-sha2-nistp384',
                              'userknownhostsfile': str(self.machine / 'known_hosts'), 'forwardagent': 'no'}.items():
            self.assertEqual(options[option], value, option)

    def test_a_failed_creation_names_the_deletion_and_can_be_deleted(self):
        error = self.kk('create', 'build', '--provider', 'vultr', code=2, VPS_FAIL='apply')
        self.assertIn('terraform apply failed with exit status 1', error)
        self.assertIn('can exist and cost money', error)
        self.assertIn('kk vps delete build', error)
        self.assertIn('exists', self.kk('create', 'build', '--provider', 'vultr', code=2))
        self.kk('delete', 'build')
        self.assertEqual(self.calls()[-1]['args'][1], 'destroy')
        self.assertFalse(self.machine.exists())

    def test_a_deletion_without_a_state_needs_no_provider(self):
        self.kk('create', 'build', '--provider', 'vultr', code=2, VPS_FAIL='init')
        before = len(self.calls())
        self.kk('delete', 'build')
        self.assertEqual(len(self.calls()), before)
        self.assertFalse(self.machine.exists())

    def test_a_failed_deletion_keeps_the_state(self):
        self.kk('create', 'build', '--provider', 'hetzner')
        self.assertIn('terraform destroy failed', self.kk('delete', 'build', code=2, VPS_FAIL='destroy'))
        self.assertTrue((self.machine / 'terraform.tfstate').is_file())
        self.assertTrue((self.machine / 'variables.tfvars.json').is_file())

    def test_ctrl_c_lets_terraform_save_the_state(self):
        self.assertIn('kk vps delete build', self.kk('create', 'build', '--provider', 'hetzner', code=2, VPS_INTERRUPT='1'))
        self.assertEqual((self.machine / 'terraform.tfstate').read_text(), 'state')

    def test_a_machine_that_does_not_answer_gives_the_error_of_ssh(self):
        with mock.patch.object(vps, 'BOOT_DEADLINE', 0):
            error = self.kk('create', 'build', '--provider', 'hetzner', code=2, VPS_SSH_FAIL='1')
        self.assertIn('Host key verification failed.', error)
        self.assertFalse((self.root / 'provision').exists())

    def test_nothing_happens_without_the_confirmation(self):
        self.kk('create', 'build', '--provider', 'hetzner', code=1, confirm='')
        self.assertFalse(self.machine.exists())
        self.kk('create', 'build', '--provider', 'hetzner')
        before = len(self.calls())
        self.kk('delete', 'build', code=1, confirm='n')
        self.assertTrue(self.machine.exists())
        self.assertEqual(len(self.calls()), before)

    def test_wrong_names_and_missing_programs_are_named(self):
        for name in ('../build', 'Build', 'build-', 'a' * 31, ''):
            with self.subTest(name=name):
                self.assertIn('a machine name has', self.kk('create', name, '--provider', 'hetzner', code=2))
        self.assertIn('has no machine other', self.kk('delete', 'other', code=2))
        self.assertIn('has no machine other', self.kk('ssh', 'other', code=2))
        with mock.patch('shutil.which', return_value=None):
            self.assertIn('brew install hashicorp/tap/terraform', self.kk('create', 'build', '--provider', 'hetzner', code=2))
        self.assertFalse(self.machine.exists())

    def test_the_location_has_a_default_and_can_be_selected(self):
        for provider, arguments, size, location in (
                ('hetzner', (), 'cx23', 'hel1'), ('vultr', (), 'vc2-1c-1gb', 'icn'),
                ('hetzner', ('--location', 'nbg1', '--size', 'cx33'), 'cx33', 'nbg1')):
            with self.subTest(provider=provider, arguments=arguments):
                self.kk('create', 'build', '--provider', provider, *arguments)
                variables = json.loads((self.machine / 'variables.tfvars.json').read_text())
                self.assertEqual((variables['size'], variables['location']), (size, location))
                self.kk('delete', 'build')
        # A code of the other provider stops before the token and before Terraform.
        before = len(self.calls())
        error = self.kk('create', 'build', '--provider', 'vultr', '--location', 'hel1', code=2)
        self.assertIn('vultr has no location hel1', error)
        self.assertIn('icn (Seoul)', error)
        self.assertEqual(len(self.calls()), before)
        self.assertFalse(self.machine.exists())

    def test_the_help_lists_the_providers_and_their_locations(self):
        for arguments in (['--help'], ['create', '--help']):
            output = io.StringIO()
            with self.subTest(arguments=arguments), contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
                vps.main(arguments)
            text = ' '.join(output.getvalue().split())
            for provider, value in vps.PROVIDERS.items():
                self.assertIn(provider + ': default size ' + value['size'], text)
                for code, city in value['locations'].items():
                    self.assertIn('%s (%s)' % (code, city), text)

    def test_a_saved_token_needs_the_fingerprint_and_no_paste(self):
        saved = self.root / '.local/state/klokast/vps-tokens/hetzner'
        output = self.kk('token', 'hetzner', confirm='n')
        self.assertNotIn(TOKEN, output + saved.read_text())
        self.assertEqual((saved.stat().st_mode & 0o777, saved.parent.stat().st_mode & 0o777), (0o600, 0o700))
        with mock.patch('getpass.getpass', side_effect=AssertionError('kk asked for the token')):
            self.kk('create', 'build', '--provider', 'hetzner')
            self.kk('delete', 'build')
        self.assertEqual({call['env']['HCLOUD_TOKEN'] for call in self.calls()}, {TOKEN})
        self.assertEqual((self.root / 'touch-id-calls').read_text().splitlines(), ['seal hetzner', 'open hetzner', 'open hetzner'])
        # The token of one provider is not used for the other one.
        with mock.patch('getpass.getpass', return_value='other-token'):
            self.kk('create', 'build', '--provider', 'vultr')
            self.kk('delete', 'build')
        self.assertEqual(self.calls()[-1]['env']['VULTR_API_KEY'], 'other-token')
        # Without the saved token, kk asks again.
        self.assertIn('still valid at the provider', self.kk('token', 'hetzner', '--delete'))
        self.assertFalse(saved.exists())
        self.assertIn('kk vps token hetzner', self.kk('create', 'build', '--provider', 'hetzner'))
        self.assertIn('has no saved hetzner API token', self.kk('token', 'hetzner', '--delete', code=2))

    def test_a_refused_fingerprint_makes_nothing_and_names_the_commands(self):
        self.kk('token', 'hetzner', confirm='n')
        with mock.patch('getpass.getpass', side_effect=AssertionError('kk asked for the token')):
            error = self.kk('create', 'build', '--provider', 'hetzner', code=2, VPS_TOUCH_FAIL='1')
        self.assertIn('Touch ID did not give the hetzner API token, exit status 1', error)
        self.assertIn('kk vps token hetzner --delete', error)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.machine.exists())

    def test_a_token_that_cannot_be_protected_is_not_saved(self):
        for failure, text in (('VPS_TOUCH_FAIL', 'Touch ID did not give'), ('VPS_SWIFT_FAIL', 'swiftc could not build')):
            with self.subTest(failure=failure):
                self.assertIn(text, self.kk('token', 'vultr', confirm='n', code=2, **{failure: '1'}))
        with mock.patch('shutil.which', return_value=None), \
                mock.patch('getpass.getpass', side_effect=AssertionError('kk asked for the token')):
            self.assertIn('xcode-select --install', self.kk('token', 'vultr', confirm='n', code=2))
        self.assertFalse((self.root / '.local/state/klokast/vps-tokens').exists())

    def test_ssh_runs_a_command_on_the_machine(self):
        self.kk('create', 'build', '--provider', 'hetzner')
        with mock.patch('os.execvp') as execute:
            vps.main(['ssh', 'build', 'uname', '-a'])
        execute.assert_called_once_with('ssh', ['ssh', '-F', str(self.machine / 'ssh_config'), 'build', 'uname', '-a'])


class Modules(unittest.TestCase):
    def test_each_provider_has_a_locked_module_with_one_open_port(self):
        directory = REPO / 'klokast-dev/terraform'
        self.assertEqual(sorted(path.name for path in directory.iterdir()), sorted(vps.PROVIDERS))
        self.assertLessEqual(set(vps.PROVIDERS), set(json.loads((REPO / 'cloud-providers.json').read_text())))
        for provider in vps.PROVIDERS:
            with self.subTest(provider=provider):
                text = (directory / provider / 'main.tf').read_text()
                lock = (directory / provider / '.terraform.lock.hcl').read_text()
                version = re.search(r'source += "[^"]+"\n +version = "([0-9.]+)"', text)[1]
                self.assertIn('version     = "%s"' % version, lock)
                self.assertGreaterEqual(lock.count('"h1:'), 3, 'Mac with Apple silicon, Mac with Intel, Linux')
                self.assertEqual(re.findall(r'\bport\s+= "([^"]+)"', text), ['22'])
                self.assertIn('sensitive = true', text)


if __name__ == '__main__':
    unittest.main()
