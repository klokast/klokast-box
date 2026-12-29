"""Download one stable Tailscale archive and verify its upstream signature.

The steps are those of tailscale.com/clientupdate/distsign at v1.102.4. A
pinned root key signs the bundle of signing keys, distsign.pub. A signing key
of that bundle signs the BLAKE2s-256 digest of the archive followed by the
archive length as an unsigned 64-bit little-endian integer. Ed25519 comes from
py3-cryptography and BLAKE2s from hashlib: this module implements no
cryptographic primitive. See doc/cryptography.md#exceptions.

The module has no credentials and no installation authority. Downloads set no
proxy: the router of the box selects the path; see
doc/vpn-egress.md#controller-public-downloads.
"""
import base64
import hashlib
import http.client
import os
from pathlib import Path
import re
import ssl
import sys
import time
import urllib.error
import urllib.request

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

import command_failure

SERVER = 'https://pkgs.tailscale.com/'
# The bodies of tailscale.com/clientupdate/distsign/roots/*.pem at v1.102.4.
ROOTS = ('Psrabv2YNiEDhPlnLVSMtB5EKACm7zxvKxfvYD4i7X8=',  # crawshaw-root.pem
         'ZjjKhUHBtLNRSO1dhOTjrXJGJ8lDe1594WM2XDuheVQ=')  # distsign-prod-root-1-pub.pem
ARCHIVE = re.compile(r'tailscale_[0-9]+\.[0-9]+\.[0-9]+_amd64\.tgz')
BLOCK = re.compile(rb'-----BEGIN ([A-Z ]+)-----\n([A-Za-z0-9+/=\n]*?)-----END \1-----\n?')
KEY_BUNDLE_LIMIT = 1 << 20
SIGNATURE_BYTES = 64
KEY_BYTES = 32
TIMEOUT = 180


class DistsignError(RuntimeError):
    pass


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    # The package server answers directly; urllib reports a redirect as an HTTP error.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener():
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), RefuseRedirect(),
                                       urllib.request.HTTPSHandler(context=context)).open


def remaining(deadline, url):
    left = deadline - time.monotonic()
    if left <= 0:
        raise DistsignError('cannot download ' + url + ': the verification exceeded ' + str(TIMEOUT) + ' s')
    return left


def connect(open_url, url, deadline):
    """Open URL. After a failed connection, ask again until the deadline.

    The VPN gateway changes its relay only after repeated failures, so its clients ask again (doc/vpn-egress.md).
    """
    while True:
        try:
            return open_url(url, timeout=remaining(deadline, url))
        except (OSError, http.client.HTTPException) as error:
            if (isinstance(error, urllib.error.HTTPError) or time.monotonic() + 2 >= deadline or
                    isinstance(getattr(error, 'reason', None), ssl.SSLCertVerificationError)):
                raise
            print('cannot download ' + url + ': ' + command_failure.detail(error) + '; wait of 1 second',
                  file=sys.stderr, flush=True)
        time.sleep(1)


def fetch(open_url, url, limit, deadline):
    try:
        with connect(open_url, url, deadline) as response:
            body = response.read(limit + 1)
    except (OSError, http.client.HTTPException) as error:
        raise DistsignError('cannot download ' + url + ': ' + command_failure.detail(error)) from error
    if len(body) > limit:
        raise DistsignError(url + ' is larger than ' + str(limit) + ' bytes')
    return body


def verify_any(keys, message, signature):
    if len(signature) != SIGNATURE_BYTES:
        return False
    for key in keys:
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(signature, message)
            return True
        except InvalidSignature:
            continue
    return False


def public_keys(bundle, kind, source):
    """Return the Ed25519 keys of a bundle that has only PEM blocks of this kind."""
    keys, end = [], 0
    for match in BLOCK.finditer(bundle):
        if bundle[end:match.start()].strip() or match.group(1) != kind:
            break
        try:
            key = base64.b64decode(match.group(2).replace(b'\n', b''), validate=True)
        except ValueError:
            break
        if len(key) != KEY_BYTES:
            break
        keys.append(key)
        end = match.end()
    else:
        if keys and not bundle[end:].strip():
            return keys
    raise DistsignError(source + ' is not a bundle of PEM ' + kind.decode() + ' blocks')


def signing_keys(open_url, server, roots, deadline):
    url = server + 'distsign.pub'
    bundle = fetch(open_url, url, KEY_BUNDLE_LIMIT, deadline)
    signature = fetch(open_url, url + '.sig', SIGNATURE_BYTES, deadline)
    if not verify_any([base64.b64decode(root, validate=True) for root in roots], bundle, signature):
        raise DistsignError('signature ' + url + '.sig does not validate the signing keys with a pinned '
                            'Tailscale root key; the server or the path changed the keys')
    return public_keys(bundle, b'SIGNING PUBLIC KEY', url)


def download_archive(open_url, url, path, limit, deadline):
    digest, checksum, size = hashlib.blake2s(digest_size=32), hashlib.sha512(), 0
    try:
        with connect(open_url, url, deadline) as response:
            declared = response.headers.get('Content-Length', '')
            if not declared.isdigit() or not 0 < int(declared) <= limit:
                raise DistsignError(url + ' has no Content-Length from 1 to ' + str(limit) +
                                    ' bytes: ' + repr(declared))
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, 'wb') as stream:
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > int(declared):
                        raise DistsignError(url + ' sent more than its Content-Length of ' + declared + ' bytes')
                    remaining(deadline, url)
                    digest.update(chunk)
                    checksum.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
    except (OSError, http.client.HTTPException) as error:
        raise DistsignError('cannot download ' + url + ': ' + command_failure.detail(error)) from error
    if size != int(declared):
        raise DistsignError(url + ' sent ' + str(size) + ' bytes, not its Content-Length of ' + declared)
    return digest.digest(), checksum.hexdigest(), size


def download(archive, directory, *, limit, open_url=None, server=SERVER, roots=ROOTS):
    """Download stable/ARCHIVE into an empty private directory and verify its signature.

    The archive gets its final name only after its signature is valid. Returns
    the archive name, its length and its SHA-512.
    """
    if not ARCHIVE.fullmatch(archive):
        raise DistsignError('not a stable Linux amd64 Tailscale archive name: ' + repr(archive))
    open_url = open_url or opener()
    deadline = time.monotonic() + TIMEOUT
    keys = signing_keys(open_url, server, roots, deadline)
    url = server + 'stable/' + archive
    target = Path(directory) / archive
    unverified = target.with_name(archive + '.unverified')
    try:
        digest, checksum, size = download_archive(open_url, url, unverified, limit, deadline)
        signature = fetch(open_url, url + '.sig', SIGNATURE_BYTES, deadline)
        if not verify_any(keys, digest + size.to_bytes(8, 'little'), signature):
            raise DistsignError('signature ' + url + '.sig does not validate the archive with the current '
                                'Tailscale signing keys; the archive changed or the key that signed it is retired')
        os.link(unverified, target)
    finally:
        unverified.unlink(missing_ok=True)
    return {'archive': archive, 'bytes': size, 'sha512': checksum}
