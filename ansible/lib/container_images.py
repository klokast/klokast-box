"""Fetch the pinned container images of a connector VM on a controller (doc/connectors.md#container-images).

Each image is named by its digest. The controller reads only the JSON manifests: it writes the layers as
they come and never decompresses them. The isolated build VM imports them, without a network.
"""
import hashlib
import http.client
import json
from pathlib import Path
import re
import ssl
import sys
import tarfile
import time
import urllib.error
import urllib.request

import command_failure

# The registries and their anonymous pull tokens. A name outside this list has no source.
REGISTRIES = {
    'docker.io': ('registry-1.docker.io', 'https://auth.docker.io/token?service=registry.docker.io&scope=repository:%s:pull'),
    'ghcr.io': ('ghcr.io', 'https://ghcr.io/token?scope=repository:%s:pull')}
IMAGE = re.compile(r'(docker\.io|ghcr\.io)/([a-z0-9]+(?:[._/-]+[a-z0-9]+)*)@sha256:([0-9a-f]{64})')
DIGEST = re.compile('sha256:([0-9a-f]{64})')
INDEXES = ('application/vnd.oci.image.index.v1+json', 'application/vnd.docker.distribution.manifest.list.v2+json')
MANIFESTS = ('application/vnd.oci.image.manifest.v1+json', 'application/vnd.docker.distribution.manifest.v2+json')
LAYERS = ('application/vnd.oci.image.layer.v1.tar', 'application/vnd.oci.image.layer.v1.tar+gzip',
          'application/vnd.oci.image.layer.v1.tar+zstd', 'application/vnd.docker.image.rootfs.diff.tar.gzip')
MAX_JSON = 4 * 1024**2
MAX_LAYERS = 128
# All images of one VM, compressed. appliance-dom0.py bounds the archive that holds them.
MAX_BYTES = 2 * 1024**3
# How long one request waits for a registry that refuses it with the status 429, or for a connection. The VPN
# gateway changes its relay after two failures within 60 seconds, so its clients ask again (doc/vpn-egress.md).
MAX_WAIT = 60


class HttpsRedirect(urllib.request.HTTPRedirectHandler):
    """A registry sends each layer request to its CDN; the digest proves the content."""

    def redirect_request(self, request, stream, code, message, headers, url):
        if not url.startswith('https://'):
            raise RuntimeError('the registry redirects ' + request.full_url + ' to a URL without TLS')
        return super().redirect_request(request, stream, code, message, headers, url)


def request(url, token=None, start=0):
    """Open URL, or its content from the byte START on."""
    asked = urllib.request.Request(url, headers={'Accept': ', '.join(INDEXES + MANIFESTS)})
    if start:
        asked.add_header('Range', 'bytes=%d-' % start)
    if token:
        # Not sent to the CDN of a redirect.
        asked.add_unredirected_header('Authorization', 'Bearer ' + token)
    deadline = time.monotonic() + MAX_WAIT
    while True:
        try:
            source = urllib.request.build_opener(HttpsRedirect).open(asked, timeout=60)
            if start and source.status != 206:
                with source:
                    raise RuntimeError('download of ' + url + ' cannot continue at byte %d: the server answers with the '
                                       'status %d' % (start, source.status))
            return source
        except (OSError, http.client.HTTPException) as error:
            failure = 'download of ' + url + ' failed: ' + command_failure.exception(error)
            code, text = getattr(error, 'code', None), b''
            if code is not None:
                # The refusal is an open response: without this, each one keeps its connection.
                with error:
                    text = error.read(500)
            if code not in (None, 429) or isinstance(getattr(error, 'reason', None), ssl.SSLCertVerificationError):
                raise RuntimeError(failure) from error
            if code:
                # ghcr.io has one limit for all its users together, and names the wait in the text of the refusal,
                # less than a second: its limit refuses some requests of each large image.
                failure += ': ' + repr(text)[1:]
            if time.monotonic() >= deadline:
                raise RuntimeError(failure + ', still after %d seconds' % MAX_WAIT) from error
            print(failure + '; wait of 1 second', file=sys.stderr, flush=True)
        time.sleep(1)


def document(raw, what):
    if len(raw) > MAX_JSON:
        raise RuntimeError(what + ' is larger than %d bytes' % MAX_JSON)
    try:
        value = json.loads(raw)
    except ValueError as error:
        raise RuntimeError(what + ' is not valid JSON: ' + command_failure.exception(error)) from error
    if not isinstance(value, dict):
        raise RuntimeError(what + ' is not a JSON object')
    return value


def platform_manifest(index, what):
    """The digest of the one linux/amd64 image of a multi-platform index."""
    found = [entry.get('digest') for entry in index.get('manifests') or () if isinstance(entry, dict) and
             {key: value for key, value in (entry.get('platform') or {}).items() if key in ('architecture', 'os', 'variant')} ==
             {'architecture': 'amd64', 'os': 'linux'}]
    if len(found) != 1 or not DIGEST.fullmatch(str(found[0])):
        raise RuntimeError(what + ' has %d images for linux/amd64, not one' % len(found))
    return DIGEST.fullmatch(found[0])[1]


def blobs(manifest, what):
    """The [(digest, size)] of the config and the layers of a checked image manifest."""
    config, layers = manifest.get('config'), manifest.get('layers')
    if (manifest.get('schemaVersion') != 2 or manifest.get('mediaType', MANIFESTS[0]) not in MANIFESTS or
            not isinstance(config, dict) or not isinstance(layers, list) or not 1 <= len(layers) <= MAX_LAYERS):
        raise RuntimeError(what + ' is not an image manifest with 1 to %d layers' % MAX_LAYERS)
    result = {}
    for entry in (config, *layers):
        digest = DIGEST.fullmatch(str(entry.get('digest'))) if isinstance(entry, dict) else None
        size = entry.get('size') if digest else None
        if digest is None or type(size) is not int or not 0 < size <= MAX_BYTES:
            raise RuntimeError(what + ' has an entry without a SHA-256 digest or a valid size')
        if entry is not config and entry.get('mediaType') not in LAYERS:
            raise RuntimeError(what + ' has a layer of the unsupported type ' + repr(entry.get('mediaType'))[:100])
        result[digest[1]] = size
    return sorted(result.items())


def sha256(path):  # SHA-256 upstream: OCI image digests
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def download(url, token, path, digest, size):
    """Write the content of URL to PATH only if it has DIGEST and at most SIZE bytes.

    After a cut, a new connection continues at the next byte. A connection that gives nothing ends the download.
    """
    partial = path.with_name(path.name + '.part')
    count, value, complete = 0, hashlib.sha256(), False  # SHA-256 upstream: OCI image digests
    with partial.open('wb') as target:
        while not complete:
            start = count
            with request(url, token, start) as source:
                try:
                    while chunk := source.read(1024 * 1024):
                        count += len(chunk)
                        if count > size:
                            raise RuntimeError('the content of ' + url + ' is larger than %d bytes' % size)
                        value.update(chunk)
                        target.write(chunk)
                    # http.client gives no error when the connection closes before the declared end.
                    if missing := getattr(source, 'length', None):
                        raise ConnectionError('the connection closed %d bytes before the end' % missing)
                    complete = True
                except (OSError, http.client.HTTPException) as error:
                    failure = 'download of ' + url + ' stopped after %d bytes: ' % count + command_failure.exception(error)
                    if count == start:
                        raise RuntimeError(failure) from error
                    print(failure + '; it continues there', file=sys.stderr, flush=True)
    if value.hexdigest() != digest:
        raise RuntimeError('the content of ' + url + ' has the digest sha256:' + value.hexdigest())
    partial.rename(path)


def public(member):
    """The unprivileged account of the import reads each file."""
    member.mode, member.uid, member.gid, member.uname, member.gname = 0o644, 0, 0, '', ''
    return member


def fetch(images, cache, archive):
    """Write ARCHIVE with one directory for each image of IMAGES, in the `dir:` layout of Podman.

    CACHE keeps the blobs of the last build of this VM only. Return the record of each image: its name, the
    pinned reference, and the digest of the linux/amd64 manifest that the build VM checks.
    """
    cache.mkdir(mode=0o700, exist_ok=True)
    records, contents, total = [], {}, 0
    for image in images:
        host, repository, digest = IMAGE.fullmatch(image['image']).groups()
        api, issuer = REGISTRIES[host]
        with request(issuer % repository) as stream:
            token = document(stream.read(MAX_JSON + 1), 'the pull token of ' + host).get('token')
        base = 'https://' + api + '/v2/' + repository

        def manifest(digest):
            path = cache / digest
            if not path.is_file() or sha256(path) != digest:
                download(base + '/manifests/sha256:' + digest, token, path, digest, MAX_JSON)
            return document(path.read_bytes(), 'the manifest sha256:' + digest + ' of ' + repository)
        value = manifest(digest)
        if value.get('mediaType') in INDEXES or 'manifests' in value:
            digest = platform_manifest(value, 'the image index ' + image['image'])
            value = manifest(digest)
        entries = blobs(value, 'the manifest sha256:' + digest + ' of ' + repository)
        total += sum(size for _, size in entries)
        if total > MAX_BYTES:
            raise RuntimeError('the container images are larger than %d MiB together' % (MAX_BYTES >> 20))
        for blob, size in entries:
            path = cache / blob
            if not path.is_file() or path.stat().st_size != size or sha256(path) != blob:
                download(base + '/blobs/sha256:' + blob, token, path, blob, size)
        contents[image['name']] = (digest, [blob for blob, _ in entries])
        records.append({'name': image['name'], 'image': image['image'], 'manifest': digest})
    with tarfile.open(archive, 'x', format=tarfile.USTAR_FORMAT) as output:
        for name, (digest, entries) in contents.items():
            for blob, target in ((digest, 'manifest.json'), *((blob, blob) for blob in entries)):
                output.add(cache / blob, arcname=name + '/' + target, recursive=False, filter=public)
    used = {digest for digest, _ in contents.values()} | {blob for _, entries in contents.values() for blob in entries}
    used |= {IMAGE.fullmatch(image['image'])[3] for image in images}
    for path in cache.iterdir():
        if path.name not in used:
            path.unlink()
    return records
