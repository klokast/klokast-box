"""Upstream archive selection and byte-contract checks without network or guests."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from platform_updates import UpdateError
import router_tailscale as source
import tailscale_distsign


def archive(path, *, extra=False, symlink=False):
    prefix = 'tailscale_1.102.4_amd64'
    with tarfile.open(path, 'w:gz') as output:
        for name in (prefix, prefix + '/systemd'):
            member = tarfile.TarInfo(name)
            member.type = tarfile.DIRTYPE
            output.addfile(member)
        for name in ('tailscale', 'tailscaled'):
            member = tarfile.TarInfo(prefix + '/' + name)
            if symlink and name == 'tailscaled':
                member.type = tarfile.SYMTYPE
                member.linkname = '/etc/shadow'
                output.addfile(member)
            else:
                payload = b'\x7fELF' + name.encode()
                member.size = len(payload)
                output.addfile(member, io.BytesIO(payload))
        for name in ('tailscaled.service', 'tailscaled.defaults', 'tailscale-online.target',
                     'tailscale-wait-online.service'):
            payload = name.encode()
            member = tarfile.TarInfo(prefix + '/systemd/' + name)
            member.size = len(payload)
            output.addfile(member, io.BytesIO(payload))
        if extra:
            member = tarfile.TarInfo(prefix + '/unexpected')
            member.size = 1
            output.addfile(member, io.BytesIO(b'x'))


class TailscaleSourceTests(unittest.TestCase):
    def test_verifier_identity_names_the_committed_source_that_runs(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            module = repo / source.VERIFIER_SOURCE
            module.parent.mkdir(parents=True)
            module.write_bytes(Path(tailscale_distsign.__file__).read_bytes())
            git = ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid']
            for arguments in (['init', '-q'], ['add', '-A'], ['commit', '-qm', 'verifier']):
                subprocess.run(git + arguments, check=True, capture_output=True)
            blob = subprocess.run(git + ['rev-parse', 'HEAD:' + source.VERIFIER_SOURCE], check=True,
                                  capture_output=True, text=True).stdout.strip()
            self.assertEqual(source.verifier_identity(repo, module), (blob, source.sha512(module)))
            # An installed copy elsewhere is accepted when it has the committed bytes.
            copy = repo / 'installed.py'
            copy.write_bytes(module.read_bytes())
            self.assertEqual(source.verifier_identity(repo, copy)[0], blob)
            copy.write_bytes(module.read_bytes() + b'# changed\n')
            with self.assertRaisesRegex(UpdateError, 'differs from ansible/lib/tailscale_distsign.py at HEAD'):
                source.verifier_identity(repo, copy)
            with tempfile.TemporaryDirectory() as elsewhere, \
                    self.assertRaisesRegex(UpdateError, 'git rev-parse: fatal: not a git repository'):
                source.verifier_identity(elsewhere, module)

    def test_latest_stable_metadata_requires_matching_static_archive(self):
        valid = {'Version': '1.102.4', 'TarballsVersion': '1.102.4',
                 'Tarballs': {'amd64': 'tailscale_1.102.4_amd64.tgz'}}
        version, name, checksum = source.select(json.dumps(valid).encode())
        self.assertEqual((version, name), ('1.102.4', 'tailscale_1.102.4_amd64.tgz'))
        self.assertEqual(len(checksum), 128)
        for mutation in (
                lambda v: v.update(Version='1.102.5'),
                lambda v: v.update(Version='1.103.0-rc1', TarballsVersion='1.103.0-rc1'),
                lambda v: v['Tarballs'].update(amd64='tailscale_1.102.4_arm64.tgz')):
            changed = json.loads(json.dumps(valid))
            mutation(changed)
            with self.assertRaises(UpdateError):
                source.select(json.dumps(changed).encode())
        with self.assertRaises(UpdateError):
            source.select(b'{"Version":"1.102.4","Version":"1.102.5"}')

    def test_each_tailscaled_listens_on_the_port_that_the_firewalls_open(self):
        # The router WAN rule opens only UDP 41641. With a random port, every path
        # to the router went via-DERP (PATHS-1, 70d159e6).
        repo = Path(source.__file__).resolve().parents[2]
        self.assertIn('udp dport 41641 accept', (repo / 'ansible/roles/router/templates/nftables.nft.j2').read_text())
        for service in (source.OPENRC, source.COMMON_OPENRC):
            arguments = [line for line in service.read_text().splitlines() if line.startswith('command_args=')]
            with self.subTest(service=service.name):
                self.assertEqual(len(arguments), 1)
                self.assertIn(' --port=41641', arguments[0])

    def test_failed_metadata_read_names_the_url_and_native_error(self):
        import urllib.error
        opener = source.urllib.request.OpenerDirector()
        with patch.object(source.urllib.request, 'build_opener', return_value=opener), \
                patch.object(opener, 'open', side_effect=urllib.error.URLError(TimeoutError('timed out'))) as opened, \
                patch.object(source.time, 'monotonic', lambda: 20.0 * opened.call_count), \
                patch.object(source.time, 'sleep'), patch('sys.stderr'):
            with self.assertRaises(UpdateError) as caught:
                source.fetch_metadata()
        self.assertEqual(str(caught.exception), 'cannot read fresh upstream Tailscale stable metadata from ' +
                         source.METADATA + ': <urlopen error timed out>')
        self.assertEqual(opened.call_count, 3)

    def test_signed_archive_shape_and_frozen_binary_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            components = root / 'components'
            components.mkdir()
            path = components / 'tailscale_1.102.4_amd64.tgz'
            archive(path)
            service = components / 'tailscale-openrc'
            service.write_bytes(source.OPENRC.read_bytes())
            binaries = source.inspect_archive(path, '1.102.4')
            self.assertEqual(binaries['tailscale_sha512'], hashlib.sha512(b'\x7fELFtailscale').hexdigest())
            record = {'kind': 'klokast.router-tailscale-input.v1', 'version': '1.102.4',
                      'file': 'components/' + path.name, 'bytes': path.stat().st_size,
                      'sha512': source.sha512(path), **binaries,
                      'openrc_file': 'components/tailscale-openrc',
                      'openrc_sha512': source.sha512(service),
                      'metadata_sha512': 'a' * 128, 'verifier_source_tree': 'b' * 40,
                      'verifier_sha512': 'c' * 128, 'signature_verified': True}
            self.assertEqual(source.verify(root, record), record)
            record['tailscaled_sha512'] = 'd' * 128
            with self.assertRaises(UpdateError):
                source.verify(root, record)
            record['tailscaled_sha512'] = binaries['tailscaled_sha512']
            service.write_text('changed service\n')
            with self.assertRaises(UpdateError):
                source.verify(root, record)
            service.write_bytes(source.OPENRC.read_bytes())
            for mutation in ({'extra': True}, {'symlink': True}):
                archive(path, **mutation)
                with self.assertRaises(UpdateError):
                    source.inspect_archive(path, '1.102.4')


    def test_failed_verification_reports_the_verifier_reason(self):
        def download(name, directory, limit):
            self.assertEqual((name, limit), ('tailscale_1.104.7_amd64.tgz', source.MAX_ARCHIVE))
            raise tailscale_distsign.DistsignError(
                'cannot download https://pkgs.tailscale.com/stable/x: <urlopen error timed out>')
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(source, 'verifier_identity', return_value=('a' * 40, 'b' * 128)):
                with self.assertRaises(UpdateError) as caught:
                    source.freeze(temporary, temporary, download=download, metadata=(
                        '1.104.7', 'tailscale_1.104.7_amd64.tgz', 'c' * 128))
        self.assertIn('verification failed: cannot download https://pkgs.tailscale.com/stable/x', str(caught.exception))
        self.assertIn('timed out', str(caught.exception))

    def test_freeze_records_the_verified_archive(self):
        def download(name, directory, limit):
            archive(Path(directory) / name)
            path = Path(directory) / name
            return {'archive': name, 'bytes': path.stat().st_size, 'sha512': source.sha512(path)}
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(source, 'verifier_identity', return_value=('a' * 40, 'b' * 128)):
                record = source.freeze(temporary, temporary, download=download, metadata=(
                    '1.102.4', 'tailscale_1.102.4_amd64.tgz', 'c' * 128))
            self.assertEqual((record['verifier_source_tree'], record['verifier_sha512']), ('a' * 40, 'b' * 128))
            self.assertEqual(source.verify(temporary, record), record)


if __name__ == '__main__':
    unittest.main()
