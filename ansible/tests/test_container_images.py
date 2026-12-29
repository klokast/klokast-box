"""The pinned container images of a connector VM: doc/connectors.md#container-images."""
import hashlib
import http.client
import io
import json
from pathlib import Path
import ssl
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
import urllib.error

LIB = Path(__file__).resolve().parents[1] / 'lib'
sys.path.insert(0, str(LIB))
import container_images


def digest(raw):
    return hashlib.sha256(raw).hexdigest()  # SHA-256 upstream: OCI image digests


class Registry:
    """Serve one multi-platform image and record each request."""

    def __init__(self, layer=b'layer bytes', layer_type=container_images.LAYERS[1], platforms=(('amd64', None),)):
        self.content, self.asked = {}, []
        config = self.add('blobs', b'{"config": 1}')
        data = self.add('blobs', layer)
        manifest = self.add('manifests', json.dumps({
            'schemaVersion': 2, 'mediaType': container_images.MANIFESTS[0],
            'config': {'digest': 'sha256:' + config, 'size': 13},
            'layers': [{'digest': 'sha256:' + data, 'size': len(layer), 'mediaType': layer_type}]}).encode())
        entries = [{'digest': 'sha256:' + manifest, 'platform': {
            'architecture': name, 'os': 'linux', **({'variant': variant} if variant else {})}} for name, variant in platforms]
        entries.append({'digest': 'sha256:' + '0' * 64, 'platform': {'architecture': 'unknown', 'os': 'unknown'}})
        self.index = self.add('manifests', json.dumps({
            'schemaVersion': 2, 'mediaType': container_images.INDEXES[0], 'manifests': entries}).encode())
        self.manifest, self.layer = manifest, data

    def add(self, kind, raw):
        self.content[kind + '/sha256:' + digest(raw)] = raw
        return digest(raw)

    def request(self, url, token=None, start=0):
        self.asked.append(url)
        if '/token?' in url:
            return io.BytesIO(b'{"token": "anonymous"}')
        assert token == 'anonymous'
        return io.BytesIO(self.content[url.split('/v2/team/app/')[1]])


class ContainerImagesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)

    def fetch(self, registry, name='images.tar'):
        with mock.patch.object(container_images, 'request', registry.request):
            return container_images.fetch([{'name': 'server', 'image': 'ghcr.io/team/app@sha256:' + registry.index}],
                                          self.base / 'cache', self.base / name)

    def test_an_index_gives_the_one_linux_amd64_image_as_a_directory(self):
        registry = Registry()
        records = self.fetch(registry)
        self.assertEqual(records, [{'name': 'server', 'image': 'ghcr.io/team/app@sha256:' + registry.index,
                                    'manifest': registry.manifest}])
        with tarfile.open(self.base / 'images.tar') as archive:
            members = {member.name: member for member in archive}
            self.assertEqual(digest(archive.extractfile('server/manifest.json').read()), registry.manifest)
        self.assertEqual(set(members), {'server/manifest.json', 'server/' + digest(b'{"config": 1}'), 'server/' + registry.layer})
        # The import runs as an unprivileged account.
        self.assertEqual({(member.mode, member.uid) for member in members.values()}, {(0o644, 0)})

    def test_the_next_build_reads_the_checked_cache_which_holds_only_the_current_images(self):
        first = Registry(layer=b'old layer')
        self.fetch(first, 'first.tar')
        damaged = self.base / 'cache' / first.layer
        damaged.write_bytes(b'bad layer')
        first.asked.clear()
        self.fetch(first, 'second.tar')
        self.assertEqual([url.rsplit(':', 1)[1] for url in first.asked if '/blobs/' in url], [first.layer])
        second = Registry(layer=b'new layer')
        self.fetch(second, 'third.tar')
        names = {path.name for path in (self.base / 'cache').iterdir()}
        self.assertIn(second.layer, names)
        self.assertNotIn(first.layer, names)

    def ask(self, *answers):
        opener, now = mock.Mock(), [0]
        opener.open.side_effect = [urllib.error.HTTPError('https://ghcr.io/x', answer, 'Refused', {}, io.BytesIO(b'retry-after: 84us'))
                                   if isinstance(answer, int) else answer for answer in answers]
        with mock.patch.object(container_images.urllib.request, 'build_opener', return_value=opener), \
                mock.patch.object(container_images.time, 'monotonic', lambda: now[0]), \
                mock.patch.object(container_images.time, 'sleep', lambda seconds: now.__setitem__(0, now[0] + seconds)), \
                mock.patch('sys.stderr', new_callable=io.StringIO) as shown:
            try:
                return container_images.request('https://ghcr.io/x'), shown.getvalue(), opener.open.call_count
            except RuntimeError as error:
                return str(error), shown.getvalue(), opener.open.call_count

    def test_a_request_waits_for_the_shared_limit_of_the_registry_and_shows_each_refusal(self):
        result, shown, count = self.ask(429, 429, 'the content')
        self.assertEqual((result, count, shown.count('429')), ('the content', 3, 2))
        self.assertIn('retry-after: 84us', shown)

    def test_the_wait_has_a_deadline_and_no_other_refusal_waits(self):
        result, _, count = self.ask(*[429] * (container_images.MAX_WAIT + 1))
        self.assertEqual(count, container_images.MAX_WAIT + 1)
        self.assertIn('retry-after: 84us', result)
        for status in (401, 404, 500, 503):
            result, shown, count = self.ask(status)
            self.assertEqual((count, shown), (1, ''))
            self.assertIn(str(status), result)

    def test_a_connection_that_fails_is_asked_again_and_an_untrusted_certificate_is_not(self):
        for cut in (urllib.error.URLError(ssl.SSLEOFError('unexpected EOF')), ConnectionResetError('reset'),
                    http.client.RemoteDisconnected('closed')):
            result, shown, count = self.ask(cut, cut, 'the content')
            self.assertEqual((result, count, shown.count('wait of 1 second')), ('the content', 3, 2))
        result, _, count = self.ask(*[ConnectionResetError('reset')] * (container_images.MAX_WAIT + 1))
        self.assertEqual(count, container_images.MAX_WAIT + 1)
        self.assertIn('reset, still after 60 seconds', result)
        result, _, count = self.ask(urllib.error.URLError(ssl.SSLCertVerificationError('untrusted')))
        self.assertEqual(count, 1)
        self.assertIn('untrusted', result)

    def test_a_cut_download_continues_at_the_next_byte(self):
        content = bytes(range(256)) * 12288  # 3 MiB
        path, starts = self.base / 'blob', []

        class Cut(io.BytesIO):
            def __init__(self, raw, end, error):
                super().__init__(raw[:end])
                self.length, self.error = len(raw) - len(raw[:end]), error

            def read(self, size):
                chunk = super().read(size)
                if not chunk and self.error:
                    raise self.error
                return chunk

        def download(*ends):
            starts.clear()
            left = list(ends)

            def request(url, token, start):
                starts.append(start)
                return Cut(content[start:], *left.pop(0))
            with mock.patch.object(container_images, 'request', request), \
                    mock.patch('sys.stderr', new_callable=io.StringIO) as shown:
                container_images.download('https://ghcr.io/x', None, path, digest(content), len(content))
            return shown.getvalue()
        mebibyte = 1024**2
        shown = download((mebibyte, ssl.SSLEOFError('unexpected EOF')), (mebibyte + 5, None), (None, None))
        self.assertEqual((starts, path.read_bytes() == content), ([0, mebibyte, 2 * mebibyte + 5], True))
        self.assertRegex(shown, 'stopped after 1048576 bytes: .*unexpected EOF')
        self.assertIn('the connection closed 1048571 bytes before the end', shown)
        path.unlink()
        # A connection that gives nothing ends the download.
        with self.assertRaisesRegex(RuntimeError, 'stopped after 1048576 bytes: .*reset'):
            download((mebibyte, None), (0, ConnectionResetError('reset')))
        self.assertFalse(path.exists())

    def test_a_server_that_does_not_continue_a_download_is_an_error(self):
        opener = mock.Mock()
        opener.open.return_value = mock.MagicMock(status=200)
        with mock.patch.object(container_images.urllib.request, 'build_opener', return_value=opener), \
                self.assertRaisesRegex(RuntimeError, 'cannot continue at byte 7: the server answers with the status 200'):
            container_images.request('https://ghcr.io/x', None, 7)
        self.assertEqual(opener.open.call_args[0][0].headers['Range'], 'bytes=7-')

    def test_changed_content_is_refused_and_not_kept(self):
        for change, message in ((b'other bytes', 'has the digest sha256:'), (b'layer bytes and more', 'is larger than 11 bytes')):
            registry = Registry()
            registry.content['blobs/sha256:' + registry.layer] = change
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, message):
                self.fetch(registry)
            self.assertFalse((self.base / 'cache' / registry.layer).exists())

    def test_an_image_without_one_amd64_platform_or_with_an_unknown_layer_type_is_refused(self):
        for registry, message in ((Registry(platforms=(('arm64', None),)), 'has 0 images for linux/amd64'),
                                  (Registry(platforms=(('amd64', None), ('amd64', None))), 'has 2 images for linux/amd64'),
                                  (Registry(layer_type='application/x-foreign'), "unsupported type 'application/x-foreign'")):
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                self.fetch(registry)
        # A second build variant of the processor is not a second image.
        self.fetch(Registry(platforms=(('amd64', None), ('amd64', 'v3'))))

    def test_all_images_of_a_vm_have_one_size_limit(self):
        registry = Registry()
        with mock.patch.object(container_images, 'MAX_BYTES', 20), self.assertRaisesRegex(RuntimeError, 'are larger than'):
            self.fetch(registry)
        self.assertFalse(any('/blobs/' in url for url in registry.asked))

    def test_a_redirect_without_tls_is_refused_and_the_token_stays_with_the_registry(self):
        asked = container_images.urllib.request.Request('https://ghcr.io/v2/x')
        with self.assertRaisesRegex(RuntimeError, 'without TLS'):
            container_images.HttpsRedirect().redirect_request(asked, None, 302, 'Found', {}, 'http://cdn.example/x')
        opened = []
        with mock.patch.object(container_images.urllib.request.OpenerDirector, 'open',
                               lambda self, request, timeout: opened.append(request)):
            container_images.request('https://ghcr.io/v2/x', 'secret')
        self.assertEqual((opened[0].headers.get('Authorization'), opened[0].unredirected_hdrs['Authorization']), (None, 'Bearer secret'))


if __name__ == '__main__':
    unittest.main()
