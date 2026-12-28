"""nanokvm-virtual-media with a stand-in NanoKVM: the real remote program runs in sh.

The stand-in ssh runs its stdin like the device does, and the stand-in curl is
the NanoKVM API. Each command records its arguments, because an argument list
is public to every process on the controller and on the NanoKVM.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
import urllib.parse

REPO = Path(__file__).resolve().parents[2]
PASSWORD = 'synthetic-$ecret \'pass"word'
TOKEN = 'synthetic.login-token'
TEXT = "typed 'secret' $(id) \u20ac\n"

RECORD = '''#!/bin/sh
{ printf '%s' "${0##*/}"; for value; do printf ' %s' "$value"; done; echo; } >>"$KVM_TEST/argv"
'''
CURL = '''#!/usr/bin/env python3
import json, os, sys
root, args = os.environ['KVM_TEST'], sys.argv[1:]
with open(root + '/argv', 'a') as stream:
    print('curl', *args, file=stream)
if '-w' in args:
    print('200', end='')
    sys.exit()
def value(name):
    text = args[args.index(name) + 1]
    if not text.startswith('@') and '@' in text:
        text = text[text.index('@'):]
    return sys.stdin.read() if text in ('@-', '-') else open(text[1:]).read()
url = next(v for v in args if v.startswith('https://127.0.0.1'))
config = value('--config') if '--config' in args else ''
body = value('--data-urlencode' if '--data-urlencode' in args else '--data')
account = root + '/kvm/pwd'
with open(root + '/api', 'a') as stream:
    print(json.dumps({'url': url, 'config': config, 'body': body,
                      'account': open(account).read() if os.path.exists(account) else None}), file=stream)
failed = os.environ.get('KVM_FAIL') and url.endswith(os.environ['KVM_FAIL'])
# The limits of server 2.3.6 (bytes) and of later servers (characters).
failed = failed or url.endswith('/paste') and (len(body.encode()) > 1024 or len(body) > 833)
print(json.dumps({'code': -1, 'msg': 'refused by the device'} if failed else
                 {'code': 0, 'data': {'token': os.environ['KVM_TOKEN']}}))
'''


class VirtualMedia(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ('ansible/bin', 'ansible/lib', 'path', 'kvm', 'data', 'tmp'):
            (self.root / name).mkdir(parents=True)
        self.tool = self.root / 'ansible/bin/nanokvm-virtual-media'
        shutil.copy(REPO / 'ansible/bin/nanokvm-virtual-media', self.tool)
        remote = (REPO / 'ansible/lib/nanokvm-remote.sh').read_text()
        # The paths of the device, inside the test directory.
        places = {'/etc/kvm/pwd': 'kvm/pwd', '/tmp/': 'tmp/', '/sys/kernel/config/': 'config/',
                  '/sys/class/udc': 'udc'}
        for path in places:
            self.assertIn(path, remote)
        remote = re.sub('|'.join(places), lambda match: str(self.root / places[match[0]]) +
                        ('/' if match[0].endswith('/') else ''), remote)
        (self.root / 'ansible/lib/nanokvm-remote.sh').write_text(remote)
        self.account = self.root / 'kvm/pwd'
        self.account.write_text('original account')
        for name in ('python3', 'base64'):
            self.command(name, RECORD + f'exec {shutil.which(name)} "$@"\n')
        self.command('passwd', RECORD)
        # A reversible stand-in: the runner has no openssl, and only the device can check the real cipher.
        self.command('openssl', RECORD + f'{{ printf cipher:; cat; }} | {shutil.which("base64")}\n')
        self.command('ssh', RECORD + 'for last; do :; done\nexec sh -c "$last"\n')
        self.command('curl', CURL.replace('/usr/bin/env python3', shutil.which('python3')))
        self.password_file = self.write('password', PASSWORD + '\n')

    def command(self, name, text):
        path = self.root / 'path' / name
        path.write_text(text)
        path.chmod(0o755)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text)
        return path

    def run_tool(self, *args, code=0, stdin='', **environment):
        result = subprocess.run(
            ['bash', self.tool, *map(str, args), '--host', 'kvm.invalid', '--data-dir', self.root / 'data'],
            input=stdin, capture_output=True, text=True,
            env={**os.environ, 'PATH': f"{self.root / 'path'}:{os.environ['PATH']}",
                 'KVM_TEST': str(self.root), 'KVM_TOKEN': TOKEN, **environment})
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(list((self.root / 'tmp').iterdir()), [], 'files stay on the device')
        return json.loads(result.stdout) if code == 0 else result.stderr

    def calls(self):
        return [json.loads(line) for line in (self.root / 'api').read_text().splitlines()]

    def assert_no_secret_argument(self, *secrets):
        arguments = (self.root / 'argv').read_text()
        self.assertIn('ssh ', arguments)
        self.assertIn('curl ', arguments)
        bodies = [json.loads(v['body'])['password'] for v in self.calls() if '/api/auth/' in v['url']]
        for secret in (TOKEN, *secrets, *bodies, *map(urllib.parse.unquote, bodies)):
            for form in (secret, base64.b64encode(secret.encode()).decode().rstrip('=')[:-1]):
                self.assertNotIn(form, arguments)

    def clear_password(self, body):
        cipher = urllib.parse.unquote(json.loads(body)['password'])
        return base64.b64decode(cipher).decode().removeprefix('cipher:')

    def test_status_reports_the_images_and_the_missing_gadget(self):
        (self.root / 'data/one.iso').touch()
        value = self.run_tool('--status')
        self.assertEqual(value['available_images'], [str(self.root / 'data/one.iso')])
        self.assertFalse(value['gadget_available'])
        self.assertEqual(value['https_status'], '200')

    def test_paste_logs_in_and_types_the_text_without_a_secret_argument(self):
        value = self.run_tool('--hid-paste-file', self.write('text', TEXT), '--hid-layout', 'fr',
                              '--api-password-file', self.password_file)
        self.assertEqual((value['hid_chunks'], value['hid_layout']), ('1', 'fr'))
        login, paste = self.calls()
        self.assertEqual(self.clear_password(login['body']), PASSWORD)
        self.assertEqual(paste['config'], f'cookie = "nano-kvm-token={TOKEN}"\n')
        self.assertEqual(paste['body'], TEXT)
        self.assert_no_secret_argument(PASSWORD, TEXT, TEXT.strip())

    def test_a_long_text_is_typed_in_order_with_a_token_file(self):
        text = ''.join(f'line {number}\n' for number in range(300)) + 'x' + '\u20ac' * 1000
        value = self.run_tool('--hid-paste-file', self.write('text', text), '--token-file',
                              self.write('token', TOKEN + '\n'))
        self.assertEqual(''.join(call['body'] for call in self.calls()), text)
        self.assertEqual(value['hid_chunks'], str(len(self.calls())))
        self.assert_no_secret_argument()

    def test_the_text_comes_from_stdin_or_from_an_argument(self):
        token = self.write('token', TOKEN + '\n')
        self.run_tool('--hid-paste-file', '-', '--token-file', token, stdin=TEXT)
        self.run_tool('--hid-paste', TEXT.strip(), '--hid-enter', '--token-file', token)
        self.assertEqual([call['body'] for call in self.calls()], [TEXT, TEXT])
        self.assertIn('empty HID payload', self.run_tool('--hid-paste-file', '-', '--token-file', token, code=1))
        self.assertIn('absent', self.run_tool('--hid-paste-file', self.root / 'absent', '--token-file', token,
                                              code=1))

    def test_a_refused_paste_names_the_device_error_and_leaves_no_text(self):
        error = self.run_tool('--hid-paste-file', self.write('text', TEXT), '--api-password-file',
                              self.password_file, code=1, KVM_FAIL='/api/hid/paste')
        self.assertIn('HID paste', error)
        self.assertIn('refused by the device', error)

    def test_a_token_is_minted_and_the_account_returns(self):
        output = self.root / 'minted'
        value = self.run_tool('--mint-token', '--token-out', output)
        self.assertEqual(output.read_text(), TOKEN + '\n')
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(TOKEN, json.dumps(value))
        self.assertNotIn('token_b64', value)
        temporary = json.loads(self.calls()[0]['account'])
        self.assertEqual(self.account.read_text(), 'original account')
        self.assert_no_secret_argument(temporary['password'], self.clear_password(self.calls()[0]['body']))

    def test_the_account_returns_after_a_refused_login(self):
        error = self.run_tool('--mint-token', '--token-out', self.root / 'minted', code=1,
                              KVM_FAIL='/api/auth/login')
        self.assertIn('refused by the device', error)
        self.assertEqual(self.account.read_text(), 'original account')
        self.assertFalse((self.root / 'minted').exists())

    def test_a_password_reset_saves_the_password_that_the_device_accepted(self):
        output = self.root / 'private/new.password'
        value = self.run_tool('--reset-api-password', '--api-password-out', output)
        self.assertTrue(value['reset_verified'])
        login, change, verify = self.calls()
        self.assertTrue(change['url'].endswith('/api/auth/password'))
        self.assertIn(TOKEN, change['config'])
        self.assertEqual(self.clear_password(change['body']) + '\n', output.read_text())
        self.assertEqual(change['body'], verify['body'])
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assert_no_secret_argument(output.read_text().strip(), json.loads(login['account'])['password'])

    def test_a_refused_password_reset_keeps_the_old_password(self):
        output = self.write('old.password', 'old\n')
        error = self.run_tool('--reset-api-password', '--api-password-out', output, code=1,
                              KVM_FAIL='/api/auth/password')
        self.assertIn('refused by the device', error)
        self.assertEqual(output.read_text(), 'old\n')
        self.assertEqual(self.account.read_text(), 'original account')
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith('.old.password')], [])

    def connect_usb(self):
        """The USB gadget of the device, with its empty media."""
        lun = self.root / 'config/usb_gadget/g0/functions/mass_storage.disk0/lun.0'
        lun.mkdir(parents=True)
        for name, value in {'file': '/dev/mmcblk0p3', 'cdrom': '0', 'ro': '0', 'inquiry_string': ''}.items():
            (lun / name).write_text(value)
        (self.root / 'config/usb_gadget/g0/UDC').write_text('port')
        (self.root / 'udc/port').mkdir(parents=True)
        return lun / 'file'

    def bootstrap_iso(self, content, **pin):
        value = {'name': 'pinned.iso', 'sha512': hashlib.sha512(b'accepted ISO').hexdigest(), **pin}
        self.write('ansible/bootstrap-iso.json', json.dumps(value))
        iso = self.root / 'data/pinned.iso'
        iso.write_bytes(content)
        # The sidecar always agrees with the file: who replaces one can replace both.
        self.write('data/pinned.iso.sha512', hashlib.sha512(content).hexdigest() + '  pinned.iso\n')
        return iso

    def test_the_pinned_bootstrap_iso_is_loaded(self):
        media, iso = self.connect_usb(), self.bootstrap_iso(b'accepted ISO')
        value = self.run_tool('--load-bootstrap-iso')
        self.assertEqual((media.read_text(), value['mounted_name'], value['cdrom'], value['ro']),
                         (str(iso), 'pinned.iso', '1', '1'))

    def test_a_replaced_bootstrap_iso_is_not_loaded(self):
        media, iso = self.connect_usb(), self.bootstrap_iso(b'replaced ISO')
        error = self.run_tool('--load-bootstrap-iso', code=1)
        for text in (str(iso), 'ansible/bootstrap-iso.json', hashlib.sha512(b'accepted ISO').hexdigest(),
                     hashlib.sha512(b'replaced ISO').hexdigest()):
            self.assertIn(text, error)
        self.assertEqual(media.read_text(), '/dev/mmcblk0p3')

    def test_a_missing_or_unreadable_bootstrap_iso_is_not_loaded(self):
        media, iso = self.connect_usb(), self.bootstrap_iso(b'accepted ISO')
        self.command('sha512sum', '#!/bin/sh\necho "read error" >&2\nexit 1\n')
        error = self.run_tool('--load-bootstrap-iso', code=1)
        self.assertIn('read error', error)
        self.assertIn('cannot calculate the SHA-512 of ' + str(iso), error)
        iso.unlink()
        self.assertIn('image does not exist: ' + str(iso), self.run_tool('--load-bootstrap-iso', code=1))
        self.assertEqual(media.read_text(), '/dev/mmcblk0p3')

    def test_an_invalid_pin_never_disables_the_check(self):
        media = self.connect_usb()
        for pin in ({'sha512': ''}, {'sha512': 'abc'}, {'sha512': None}, {'name': '../pinned.iso'}, {'name': 'a b.iso'}):
            with self.subTest(pin=pin):
                self.bootstrap_iso(b'replaced ISO', **pin)
                self.assertIn('bootstrap-iso.json', self.run_tool('--load-bootstrap-iso', code=1))
        (self.root / 'ansible/bootstrap-iso.json').unlink()
        self.assertIn('No such file', self.run_tool('--load-bootstrap-iso', code=1))
        self.assertEqual(media.read_text(), '/dev/mmcblk0p3')

    def test_the_sidecar_finds_a_damaged_image(self):
        media, iso = self.connect_usb(), self.bootstrap_iso(b'any ISO')
        self.run_tool('--load', 'pinned.iso', '--verify-sha512-sidecar')
        self.assertEqual(media.read_text(), str(iso))
        media.write_text('/dev/mmcblk0p3')
        iso.write_bytes(b'damaged')
        self.assertIn('pinned.iso.sha512 has', self.run_tool('--load', 'pinned.iso', '--verify-sha512-sidecar', code=1))
        self.assertEqual(media.read_text(), '/dev/mmcblk0p3')

    def test_the_repository_pin_is_valid(self):
        pin = json.loads((REPO / 'ansible/bootstrap-iso.json').read_text())
        self.assertEqual(sorted(pin), ['name', 'sha512'])
        self.assertRegex(pin['sha512'], r'\A[0-9a-f]{128}\Z')
        self.assertRegex(pin['name'], r'\Aklokast-bootstrap-debian-[a-z]+-amd64\.iso\Z')

    def test_an_image_name_cannot_leave_the_data_directory(self):
        (self.root / 'outside.iso').touch()
        for name in ('../outside.iso', str(self.root / 'outside.iso')):
            with self.subTest(name=name):
                self.assertIn('remote_error=', self.run_tool('--delete', name, code=1))
        self.assertTrue((self.root / 'outside.iso').exists())

    def test_a_missing_remote_program_is_named(self):
        (self.root / 'ansible/lib/nanokvm-remote.sh').unlink()
        self.assertIn('nanokvm-remote.sh', self.run_tool('--status', code=1))


if __name__ == '__main__':
    unittest.main()
