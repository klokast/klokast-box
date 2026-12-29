"""Tailscale distsign verification with test keys and a fake server; no network."""
import base64
import hashlib
import io
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import tailscale_distsign as distsign

NAME = 'tailscale_1.102.4_amd64.tgz'
SERVER = 'https://pkgs.example/'
LIMIT = 1024 * 1024


def raw(key):
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def pem(kind, key):
    body = base64.b64encode(raw(key)).decode()
    return ('-----BEGIN ' + kind + '-----\n' + body + '\n-----END ' + kind + '-----\n').encode()


class Response(io.BytesIO):
    def __init__(self, body, length=None):
        super().__init__(body)
        self.headers = {'Content-Length': str(len(body) if length is None else length)}


class Server:
    """Serve the four distsign files; tests change one of them."""

    def __init__(self):
        self.root, self.signer = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        self.archive = b'archive bytes ' * 100
        self.bundle = pem('SIGNING PUBLIC KEY', self.signer)
        self.lengths = {}
        self.refresh()

    def refresh(self):
        digest = hashlib.blake2s(self.archive, digest_size=32).digest()
        self.files = {
            'distsign.pub': self.bundle, 'distsign.pub.sig': self.root.sign(self.bundle),
            'stable/' + NAME: self.archive,
            'stable/' + NAME + '.sig': self.signer.sign(digest + len(self.archive).to_bytes(8, 'little'))}

    def roots(self):
        return (base64.b64encode(raw(self.root)).decode(),)

    def open(self, url, timeout):
        self.timeout = timeout
        path = url.removeprefix(SERVER)
        if path not in self.files:
            raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)
        return Response(self.files[path], self.lengths.get(path))


class DistsignTests(unittest.TestCase):
    def download(self, server, directory, **arguments):
        return distsign.download(NAME, directory, limit=LIMIT, open_url=server.open, server=SERVER,
                                 roots=arguments.pop('roots', server.roots()), **arguments)

    def test_a_failed_connection_is_asked_again_until_the_deadline(self):
        server, now = Server(), [0]
        cut = urllib.error.URLError(ssl.SSLEOFError('unexpected EOF'))

        def download(*failures):
            left = list(failures)

            def open_url(url, timeout):
                now[0] += 10
                if left:
                    raise left.pop(0)
                return server.open(url, timeout)
            with tempfile.TemporaryDirectory() as directory, mock.patch('sys.stderr', new_callable=io.StringIO) as shown, \
                    mock.patch.object(distsign.time, 'monotonic', lambda: now[0]), mock.patch.object(distsign.time, 'sleep'):
                try:
                    distsign.download(NAME, directory, limit=LIMIT, open_url=open_url, server=SERVER, roots=server.roots())
                    return 'done', shown.getvalue().count('unexpected EOF'), len(left)
                except distsign.DistsignError as error:
                    return str(error), shown.getvalue().count('unexpected EOF'), len(left)
        self.assertEqual(download(cut, cut), ('done', 2, 0))
        # The deadline keeps the native error, and an untrusted certificate or an answer of the server is final.
        self.assertIn('unexpected EOF', download(*[cut] * 40)[0])
        for final in (urllib.error.URLError(ssl.SSLCertVerificationError('untrusted')),
                      urllib.error.HTTPError(SERVER, 503, 'Busy', {}, None)):
            self.assertEqual(download(final, cut)[1:], (0, 1))

    def test_valid_signature_publishes_the_archive(self):
        server = Server()
        with tempfile.TemporaryDirectory() as directory:
            proof = self.download(server, directory)
            self.assertEqual(proof, {'archive': NAME, 'bytes': len(server.archive),
                                     'sha512': hashlib.sha512(server.archive).hexdigest()})
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), [NAME])
            self.assertEqual((Path(directory) / NAME).read_bytes(), server.archive)
            self.assertEqual((Path(directory) / NAME).stat().st_mode & 0o777, 0o600)

    def test_each_changed_input_is_refused_and_leaves_no_file(self):
        def other_root(server):
            server.files['distsign.pub.sig'] = Ed25519PrivateKey.generate().sign(server.bundle)

        def other_signer(server):
            server.bundle = pem('SIGNING PUBLIC KEY', Ed25519PrivateKey.generate())
            server.files.update({'distsign.pub': server.bundle, 'distsign.pub.sig': server.root.sign(server.bundle)})

        def changed_archive(server):
            server.files['stable/' + NAME] = server.archive[:-1] + b'X'

        def longer_archive(server):
            server.files['stable/' + NAME] = server.archive + b'\0'

        def short_signature(server):
            server.files['stable/' + NAME + '.sig'] = server.files['stable/' + NAME + '.sig'][:63]

        def root_type_bundle(server):
            server.bundle = pem('ROOT PUBLIC KEY', server.signer)
            server.files.update({'distsign.pub': server.bundle, 'distsign.pub.sig': server.root.sign(server.bundle)})

        def text_before_keys(server):
            server.bundle = b'comment\n' + pem('SIGNING PUBLIC KEY', server.signer)
            server.files.update({'distsign.pub': server.bundle, 'distsign.pub.sig': server.root.sign(server.bundle)})

        def truncated_archive(server):
            server.lengths['stable/' + NAME] = len(server.archive) + 10

        def missing_signature(server):
            del server.files['stable/' + NAME + '.sig']

        expected = {other_root: 'pinned Tailscale root key', other_signer: 'current Tailscale signing keys',
                    changed_archive: 'current Tailscale signing keys', longer_archive: 'current Tailscale signing keys',
                    short_signature: 'current Tailscale signing keys', root_type_bundle: 'SIGNING PUBLIC KEY blocks',
                    text_before_keys: 'SIGNING PUBLIC KEY blocks', truncated_archive: 'not its Content-Length',
                    missing_signature: 'HTTP Error 404: Not Found'}
        for change, reason in expected.items():
            with self.subTest(change.__name__), tempfile.TemporaryDirectory() as directory:
                server = Server()
                change(server)
                with self.assertRaises(distsign.DistsignError) as caught:
                    self.download(server, directory)
                self.assertIn(reason, str(caught.exception))
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_a_second_signing_key_in_the_bundle_is_accepted(self):
        server = Server()
        server.bundle = pem('SIGNING PUBLIC KEY', Ed25519PrivateKey.generate()) + b'\n' + server.bundle
        server.refresh()
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.download(server, directory)['archive'], NAME)

    def test_size_limit_and_name_are_checked_before_writing(self):
        server = Server()
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(distsign.DistsignError, 'Content-Length from 1 to 10 bytes'):
                distsign.download(NAME, directory, limit=10, open_url=server.open, server=SERVER, roots=server.roots())
            for name in ('tailscale_1.102.4_arm64.tgz', '../' + NAME, 'tailscale_1.103.0-rc1_amd64.tgz'):
                with self.assertRaisesRegex(distsign.DistsignError, 'not a stable Linux amd64'):
                    distsign.download(name, directory, limit=LIMIT, open_url=server.open, server=SERVER,
                                      roots=server.roots())
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_pinned_roots_are_the_upstream_ed25519_keys(self):
        keys = [base64.b64decode(root, validate=True) for root in distsign.ROOTS]
        self.assertEqual([len(key) for key in keys], [32, 32])
        self.assertEqual(hashlib.sha512(b''.join(keys)).hexdigest(),
                         'b52c3da1a54f6db7398319245668c2a6c57e448668504753a4bb5f9ccb6516ad'
                         '26599dba17054fe10ea32a80b068ff6641bb598acfdb332d7c437a935d4d57cb')


if __name__ == '__main__':
    unittest.main()
