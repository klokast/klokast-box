"""kk vps: one disposable amd64 Debian machine at a cloud provider (klokast-dev/README.md#disposable-machines).

Terraform makes and deletes the machine. The API token of the provider goes to Terraform in the environment
only: it is in no argument list or message. kk asks for it at each use, or `kk vps token` saves it in a file
that only the Secure Enclave of this MacBook can decrypt, after Touch ID.

The machine gets its SSH host key from this MacBook, so the first connection already proves which machine
answers. Without this, a person on the network path could answer as the machine and return a changed ISO.
The provider can read this key, as it can read the full machine.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time

import controller_setup as prompts
import platform_client as client

REPO = Path(__file__).resolve().parents[2]
MODULES = REPO / 'klokast-dev/terraform'
SSH_POLICY = REPO / 'ansible/lib/ssh-crypto-policy.conf'
TOUCH_ID = REPO / 'klokast-dev/lib/touch_id_secret.swift'
# The SSH user key of doc/cryptography.md#exceptions. It comes before the lines of the policy file: ssh and
# sshd use the first value of an option.
USER_KEY = 'PubkeyAcceptedAlgorithms ecdsa-sha2-nistp384\n'
NAME = re.compile(r'[a-z](?:[a-z0-9-]{0,28}[a-z0-9])?')
# Each default size is the cheapest amd64 machine of the provider in its default location (2026-12-28).
# The locations are the codes of the provider: docs.hetzner.com/cloud/general/locations and api.vultr.com/v2/regions.
PROVIDERS = {
    'hetzner': {'token': 'HCLOUD_TOKEN', 'size': 'cx23', 'location': 'hel1', 'locations': {
        'fsn1': 'Falkenstein', 'nbg1': 'Nuremberg', 'hel1': 'Helsinki', 'ash': 'Ashburn', 'hil': 'Hillsboro', 'sin': 'Singapore'}, 'page': 'https://console.hetzner.com/projects',
                'help': 'Make a separate project for disposable machines, then Security, API tokens, Read & Write.'},
    'vultr': {'token': 'VULTR_API_KEY', 'size': 'vc2-1c-1gb', 'location': 'icn', 'locations': {
        'ams': 'Amsterdam', 'atl': 'Atlanta', 'blr': 'Bangalore', 'bom': 'Mumbai', 'cdg': 'Paris', 'del': 'Delhi',
        'dfw': 'Dallas', 'ewr': 'New Jersey', 'fra': 'Frankfurt', 'hnl': 'Honolulu', 'icn': 'Seoul', 'itm': 'Osaka',
        'jnb': 'Johannesburg', 'lax': 'Los Angeles', 'lhr': 'London', 'mad': 'Madrid', 'man': 'Manchester',
        'mel': 'Melbourne', 'mex': 'Mexico City', 'mia': 'Miami', 'mxp': 'Milan', 'nrt': 'Tokyo', 'ord': 'Chicago',
        'sao': 'Sao Paulo', 'scl': 'Santiago', 'sea': 'Seattle', 'sgp': 'Singapore', 'sjc': 'Silicon Valley',
        'sto': 'Stockholm', 'syd': 'Sydney', 'tlv': 'Tel Aviv', 'waw': 'Warsaw', 'yto': 'Toronto'}, 'page': 'https://my.vultr.com/settings/#settingsapi',
              'help': 'Enable the API, and permit only the public IP address of this MacBook under Access Control.'},
}
# A new machine answers after 1 to 3 minutes.
BOOT_DEADLINE = 600
POLL = 5
# The build packages of github.com/klokast/klokast-bootstrap-iso, README.md, "Build".
PACKAGES = 'ca-certificates curl git golang-go live-build xorriso'
PROVISION = '''set -eu
# Status 2 is a warning of cloud-init, for example an old option in the data of the provider.
cloud-init status --wait --long || [ $? -eq 2 ]
. /etc/os-release
machine="$ID $VERSION_ID $(dpkg --print-architecture)"
[ "$machine" = "debian 13 amd64" ] || { echo "this machine is $machine, not debian 13 amd64" >&2; exit 1; }
/usr/sbin/sshd -T | grep -qix "passwordauthentication no" || { echo "sshd accepts passwords: its configuration does not include /etc/ssh/sshd_config.d" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive
# A new machine can run its daily package job now: wait for its lock. This script is the standard input: keep it.
apt-get -o DPkg::Lock::Timeout=300 update </dev/null
apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends ''' + PACKAGES + ' </dev/null\n'


class VpsError(RuntimeError):
    pass


def folder(name):
    """The files of one machine: keys, SSH configuration and Terraform state. `kk vps delete` removes them."""
    if not NAME.fullmatch(name):
        raise VpsError('a machine name has 1 to 30 characters a-z, 0-9 or "-", starts with a letter and does not end with "-"')
    return machines() / name


def machines():
    return Path.home() / '.local/state/klokast/vps'


def read(path):
    return json.loads((path / 'machine.json').read_text())


def write(path, text):
    """Write an owner-only file: some of them hold a private key."""
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as stream:
        stream.write(text)


def need(program, advice):
    if not shutil.which(program):
        raise VpsError(program + ' is missing: ' + advice)


def saved_token(provider):
    return Path.home() / '.local/state/klokast/vps-tokens' / provider


def touch_id(action, provider, data):
    """Encrypt ("seal") or decrypt ("open") DATA with a key of the Secure Enclave. macOS asks for the fingerprint."""
    need('swiftc', 'run `xcode-select --install`')
    # The program is built at each use: a saved one could be older than its source.
    with tempfile.TemporaryDirectory() as directory:
        program = directory + '/kk-vps'
        build = subprocess.run(['swiftc', '-o', program, str(TOUCH_ID)], stdin=subprocess.DEVNULL)
        if build.returncode:
            raise VpsError('swiftc could not build %s, exit status %d; its error is above' % (TOUCH_ID, build.returncode))
        result = subprocess.run([program, action, provider], input=data, stdout=subprocess.PIPE, text=True)
    if result.returncode:
        raise VpsError('Touch ID did not give the %s API token, exit status %d; its error is above' % (provider, result.returncode))
    return result.stdout


def paste_token(provider):
    prompts.say('%s API token. %s' % (provider, PROVIDERS[provider]['help']))
    prompts.offer(PROVIDERS[provider]['page'])
    return prompts.ask('  Token (it does not show): ', secret=True)


def get_token(provider):
    path = saved_token(provider)
    if not path.is_file():
        client.bullet('To use Touch ID the next time, save the token with: kk vps token ' + provider)
        return paste_token(provider)
    client.bullet('Touch ID: use your fingerprint to give the saved %s API token to Terraform.' % provider)
    try:
        return touch_id('open', provider, path.read_text())
    except VpsError as error:
        raise VpsError('%s. A change of the enrolled fingerprints makes a saved token useless: save it again with '
                       '`kk vps token %s`. To paste the token at each use, run `kk vps token %s --delete`' % (
                           error, provider, provider)) from error


def terraform(path, provider, token, *arguments, capture=False):
    """Run Terraform on the module of PROVIDER with the state in PATH; its messages go to the terminal."""
    # A TF_LOG or an option from the shell profile could print the token or change the command.
    environment = {key: value for key, value in os.environ.items() if not key.startswith(('TF_', 'HCLOUD_', 'VULTR_'))}
    environment.update({PROVIDERS[provider]['token']: token, 'TF_DATA_DIR': str(path / 'terraform'),
                        'TF_IN_AUTOMATION': '1', 'CHECKPOINT_DISABLE': '1'})
    # Ctrl-C reaches Terraform too: it stops, then it saves its state. If kk stopped first, Terraform would be
    # killed, and it would forget a machine that the provider has already made.
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        process = subprocess.Popen(['terraform', '-chdir=' + str(MODULES / provider), *arguments], env=environment,
                                   text=True, stdout=subprocess.PIPE if capture else None)
        output, _ = process.communicate()
    finally:
        signal.signal(signal.SIGINT, previous)
    if process.returncode:
        raise VpsError('terraform %s failed with exit status %d; its error is above' % (arguments[0], process.returncode))
    return output


def initialize(path, provider, token):
    # The lock file of the module has the checksums of the provider program; another one is refused.
    terraform(path, provider, token, 'init', '-input=false', '-lockfile=readonly',
              '-backend-config=path=' + str(path / 'terraform.tfstate'))


def make_key(path, *kind):
    result = subprocess.run(['ssh-keygen', '-q', '-N', '', '-C', '', '-f', str(path), *kind], capture_output=True, text=True)
    if result.returncode:
        raise VpsError('ssh-keygen failed with exit status %d: %s' % (result.returncode, result.stderr.strip()))
    return path.read_text(), ' '.join(path.with_suffix('.pub').read_text().split()[:2])


def cloud_config(host_private, host_public):
    """The first boot: the host key of this MacBook, and an sshd that accepts only our key and the policy values."""
    sshd = ('HostKey /etc/ssh/ssh_host_rsa_key\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n'
            'PermitRootLogin prohibit-password\n' + USER_KEY + SSH_POLICY.read_text())
    # Each JSON document is also YAML.
    return '#cloud-config\n' + json.dumps({
        'ssh_keys': {'rsa_private': host_private, 'rsa_public': host_public}, 'ssh_pwauth': False,
        'write_files': [{'path': '/etc/ssh/sshd_config.d/00-klokast.conf', 'content': sshd, 'permissions': '0644'}]})


def ssh_config(path, name, address):
    def quoted(file):
        return '"' + str(path / file).replace('%', '%%') + '"'
    return ('Host %s\nHostName %s\nHostKeyAlias %s\nUser root\nIdentityFile %s\nIdentitiesOnly yes\nIdentityAgent none\n'
            'UserKnownHostsFile %s\nGlobalKnownHostsFile /dev/null\nStrictHostKeyChecking yes\nBatchMode yes\n'
            'ConnectTimeout 10\nServerAliveInterval 15\n' % (name, address, name, quoted('key'), quoted('known_hosts'))
            + USER_KEY + SSH_POLICY.read_text())


def ssh(path, *command):
    return ['ssh', '-F', str(path / 'ssh_config'), path.name, *command]


def wait_for_boot(path):
    deadline = time.monotonic() + BOOT_DEADLINE
    while True:
        result = subprocess.run(ssh(path, 'true'), stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if not result.returncode:
            return
        if time.monotonic() > deadline:
            raise VpsError('%s did not accept an SSH connection within %d s: %s' % (path.name, BOOT_DEADLINE, result.stderr.strip()))
        time.sleep(POLL)


def places(provider):
    return ', '.join('%s (%s)' % item for item in PROVIDERS[provider]['locations'].items())


def provider_help():
    """The providers with their defaults and their location codes, for the end of the help."""
    lines = ['providers:']
    for name, value in sorted(PROVIDERS.items()):
        lines += ['  %s: default size %s, default location %s (%s)' % (
            name, value['size'], value['location'], value['locations'][value['location']]),
            # A no-break space keeps a code and its city on one line.
            textwrap.fill('locations: ' + places(name).replace(' ', '\xa0').replace(',\xa0', ', '), 100, initial_indent='    ',
                          subsequent_indent='      ').replace('\xa0', ' ')]
    return '\n'.join([*lines, 'A provider does not have each size in each location.'])


def create(args):
    path = folder(args.name)
    provider = PROVIDERS[args.provider]
    size, location = args.size or provider['size'], args.location or provider['location']
    if location not in provider['locations']:
        raise VpsError('%s has no location %s. Use one of: %s' % (args.provider, location, places(args.provider)))
    if path.exists():
        raise VpsError('%s exists. Use another name, or delete it with: kk vps delete %s' % (args.name, args.name))
    need('terraform', 'run `brew install hashicorp/tap/terraform`')
    need('ssh-keygen', 'install OpenSSH')
    client.bullet('Machine: %s at %s, size %s, location %s, Debian 13 amd64, SSH from any address with a new key.' % (
        args.name, args.provider, size, '%s (%s)' % (location, provider['locations'][location])))
    client.bullet('The provider charges for it until you delete it with: kk vps delete ' + args.name)
    if not prompts.confirm('Create this machine?'):
        print('Nothing was created.')
        return 1
    token = get_token(args.provider)
    path.mkdir(mode=0o700, parents=True)
    write(path / 'machine.json', json.dumps({
        'provider': args.provider, 'size': size, 'location': location,
        'created': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}))
    try:
        _, public_key = make_key(path / 'key', '-t', 'ecdsa', '-b', '384')
        host_private, host_public = make_key(path / 'host_key', '-t', 'rsa', '-b', '3072')
        write(path / 'known_hosts', args.name + ' ' + host_public + '\n')
        write(path / 'variables.tfvars.json', json.dumps({
            'name': 'klokast-' + args.name, 'size': size, 'location': location, 'public_key': public_key,
            'user_data': cloud_config(host_private, host_public)}))
        initialize(path, args.provider, token)
        terraform(path, args.provider, token, 'apply', '-input=false', '-auto-approve',
                  '-var-file=' + str(path / 'variables.tfvars.json'))
        address = terraform(path, args.provider, token, 'output', '-raw', 'address', capture=True).strip()
        write(path / 'ssh_config', ssh_config(path, args.name, address))
        client.bullet('The machine has the address %s. Waiting until it accepts SSH.' % address)
        wait_for_boot(path)
        client.bullet('Installing the packages: ' + PACKAGES)
        result = subprocess.run(ssh(path, 'sh', '-s'), input=PROVISION, text=True)
        if result.returncode:
            raise VpsError('the installation on %s failed with exit status %d; its error is above' % (args.name, result.returncode))
    except (VpsError, OSError, KeyboardInterrupt) as error:
        raise VpsError('%s. The machine can exist and cost money. Delete it with: kk vps delete %s' % (
            str(error) or 'interrupted', args.name)) from error
    client.bullet('Ready. Connect with: kk vps ssh ' + args.name)
    client.bullet('Copy a file with: scp -F %s %s:FILE .' % (path / 'ssh_config', args.name))
    client.bullet('Put no credential on it. Delete it with: kk vps delete ' + args.name)
    return 0


def existing(name):
    path = folder(name)
    if not (path / 'machine.json').is_file():
        raise VpsError('this MacBook has no machine %s. List the machines with: kk vps list' % name)
    return path


def show(_):
    rows = [('NAME', 'PROVIDER', 'SIZE', 'LOCATION', 'CREATED')]
    for path in sorted(machines().glob('*/machine.json')):
        value = read(path.parent)
        rows.append((path.parent.name, value['provider'], value['size'], value['location'], value['created']))
    if rows[1:]:
        client.table(rows)
    print('Machines that this MacBook made and did not delete: %d' % len(rows[1:]))
    return 0


def connect(args):
    path = existing(args.name)
    if not (path / 'ssh_config').is_file():
        raise VpsError('%s has no address: its creation failed. Delete it with: kk vps delete %s' % (args.name, args.name))
    command = ssh(path, *args.command)
    os.execvp(command[0], command)


def delete(args):
    path = existing(args.name)
    value = read(path)
    if (path / 'terraform.tfstate').is_file():
        need('terraform', 'run `brew install hashicorp/tap/terraform`')
        client.bullet('Machine: %s at %s, created %s. Its files are lost.' % (args.name, value['provider'], value['created']))
        if not prompts.confirm('Delete this machine?'):
            print('Nothing was deleted.')
            return 1
        token = get_token(value['provider'])
        initialize(path, value['provider'], token)
        terraform(path, value['provider'], token, 'destroy', '-input=false', '-auto-approve',
                  '-var-file=' + str(path / 'variables.tfvars.json'))
    # Without a state, Terraform made nothing at the provider.
    shutil.rmtree(path)
    client.bullet(args.name + ' is deleted, with its keys.')
    return 0


def token(args):
    path = saved_token(args.provider)
    if args.delete:
        if not path.is_file():
            raise VpsError('this MacBook has no saved %s API token' % args.provider)
        path.unlink()
        client.bullet('The saved %s API token is deleted here. It is still valid at the provider: %s' % (
            args.provider, PROVIDERS[args.provider]['page']))
        return 0
    need('swiftc', 'run `xcode-select --install`')
    value = paste_token(args.provider)
    client.bullet('Touch ID: use your fingerprint to test the protection of the token.')
    protected = touch_id('seal', args.provider, value)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write(path, protected)
    client.bullet('Saved. `kk vps create` and `kk vps delete` now ask for your fingerprint, not for the %s API token.' % args.provider)
    return 0


def main(argv=None):
    raw = {'formatter_class': argparse.RawDescriptionHelpFormatter, 'epilog': provider_help()}
    parser = argparse.ArgumentParser(prog='kk vps', description='One disposable amd64 Debian machine at a cloud provider.', **raw)
    actions = parser.add_subparsers(dest='action', required=True)
    action = actions.add_parser('create', help='make a machine and install the packages for the bootstrap ISO build', **raw)
    action.add_argument('name', metavar='NAME')
    action.add_argument('--provider', required=True, choices=sorted(PROVIDERS))
    action.add_argument('--size', help='size code of the provider, for an amd64 machine; the default is below')
    action.add_argument('--location', help='location code of the provider; the codes and the default are below')
    action.set_defaults(run=create)
    action = actions.add_parser('list', help='show the machines that this MacBook made and did not delete')
    action.set_defaults(run=show)
    action = actions.add_parser('ssh', help='connect to a machine as root, or run COMMAND there')
    action.add_argument('name', metavar='NAME')
    action.add_argument('command', metavar='COMMAND', nargs=argparse.REMAINDER)
    action.set_defaults(run=connect)
    action = actions.add_parser('delete', help='delete a machine at the provider, with its files and keys')
    action.add_argument('name', metavar='NAME')
    action.set_defaults(run=delete)
    action = actions.add_parser('token', help='save the API token of a provider behind Touch ID, or replace the saved one')
    action.add_argument('provider', choices=sorted(PROVIDERS))
    action.add_argument('--delete', action='store_true', help='delete the saved token; kk then asks for it at each use')
    action.set_defaults(run=token)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except (VpsError, prompts.SetupError, OSError, ValueError, KeyError) as error:
        print('kk vps %s: %s' % (args.action, error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
