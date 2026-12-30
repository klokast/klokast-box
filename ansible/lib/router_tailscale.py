"""Freeze one signed upstream Tailscale archive for a VM template build.

The resolver runs on a controller. It has no guest, enrollment, or
installation authority. APK packages and this upstream component stay separate.
"""

import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import time
import urllib.request

from command_failure import exception
from platform_updates import UpdateError

METADATA = 'https://pkgs.tailscale.com/stable/?mode=json'
VERIFIER_SOURCE = 'ansible/lib/tailscale_distsign.py'
VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')
HASH = re.compile(r'[0-9a-f]{128}')
SOURCE_TREE = re.compile(r'[0-9a-f]{40}')
MAX_METADATA = 64 * 1024
MAX_ARCHIVE = 256 * 1024 * 1024
MAX_BINARY = 64 * 1024 * 1024
OPENRC = Path(__file__).resolve().parents[1] / 'roles/router-alpine-rootfs/files/tailscale-openrc'
# The other profiles keep the file paths and conf.d settings of the Alpine package.
COMMON_OPENRC = Path(__file__).resolve().parents[1] / 'roles/vm-template-builder/files/tailscale-openrc'
OPENRC_FILE = 'components/tailscale-openrc'


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise UpdateError('Tailscale source contains a duplicate JSON field')
        result[key] = value
    return result


def sha512(path):
    value = hashlib.sha512()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def select(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_METADATA:
        raise UpdateError('upstream Tailscale stable metadata is empty or too large')
    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError) as error:
        raise UpdateError('upstream Tailscale stable metadata is not valid JSON: ' + exception(error)) from error
    if not isinstance(value, dict):
        raise UpdateError('upstream Tailscale stable metadata is not an object')
    version = value.get('Version')
    tarball_version = value.get('TarballsVersion')
    tarballs = value.get('Tarballs')
    if (not isinstance(version, str) or not VERSION.fullmatch(version) or
            version != tarball_version or not isinstance(tarballs, dict) or
            tarballs.get('amd64') != 'tailscale_' + version + '_amd64.tgz'):
        raise UpdateError('latest upstream stable Tailscale has no matching Linux amd64 archive')
    return version, tarballs['amd64'], hashlib.sha512(raw).hexdigest()


def fetch_metadata():
    import tailscale_distsign
    request = urllib.request.Request(METADATA, headers={'Accept': 'application/json'})
    # Ambient proxy settings are ignored; the router of the box selects the path.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with tailscale_distsign.connect(lambda url, timeout: opener.open(request, timeout=min(15, timeout)),
                                        METADATA, time.monotonic() + 60) as response:
            if response.url != METADATA or response.status != 200:
                raise UpdateError('Tailscale stable metadata redirected or failed')
            raw = response.read(MAX_METADATA + 1)
    except (OSError, TimeoutError) as error:
        raise UpdateError('cannot read fresh upstream Tailscale stable metadata from ' + METADATA + ': ' +
                          exception(error)) from error
    return select(raw)


def verifier_identity(repo, verifier=None):
    """Name the committed verifier source that this process runs.

    The record field keeps its name: it holds the Git object ID of the
    verifier source, as it held the tree of the earlier compiled verifier.
    """
    # Only the controller verifies signatures; dom0 stages this module without the verifier.
    import tailscale_distsign
    verifier = Path(verifier or tailscale_distsign.__file__)
    objects = []
    for arguments in (['rev-parse', 'HEAD:' + VERIFIER_SOURCE], ['hash-object', '--no-filters', '--', str(verifier)]):
        try:
            objects.append(subprocess.run(['git', '-C', str(repo), *arguments], stdin=subprocess.DEVNULL,
                                          capture_output=True, text=True, timeout=10, check=True).stdout.strip())
        except (OSError, subprocess.SubprocessError) as error:
            cause = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
            raise UpdateError('cannot identify the Tailscale signature verifier source: git ' + arguments[0] + ': ' +
                              (cause.strip() or type(error).__name__)[-300:]) from error
    committed, running = objects
    if not SOURCE_TREE.fullmatch(committed) or running != committed:
        raise UpdateError('the Tailscale signature verifier ' + str(verifier) + ' differs from ' +
                          VERIFIER_SOURCE + ' at HEAD of ' + str(repo) + '; commit it or install the committed modules')
    return committed, sha512(verifier)


def inspect_archive(path, version):
    path = Path(path)
    if (path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= MAX_ARCHIVE or
            not VERSION.fullmatch(version)):
        raise UpdateError('signed Tailscale archive is missing or exceeds its size limit')
    prefix = 'tailscale_' + version + '_amd64/'
    allowed = {prefix.rstrip('/'), prefix + 'tailscale', prefix + 'tailscaled', prefix + 'systemd',
               prefix + 'systemd/tailscaled.service', prefix + 'systemd/tailscaled.defaults',
               prefix + 'systemd/tailscale-online.target', prefix + 'systemd/tailscale-wait-online.service'}
    binaries = {}
    try:
        with tarfile.open(path, 'r:gz') as archive:
            members = []
            expanded = 0
            for member in archive:
                members.append(member)
                expanded += member.size
                if len(members) > len(allowed) or expanded > 2 * MAX_BINARY + 4 * 1024 * 1024:
                    raise UpdateError('signed Tailscale archive exceeds its bounded file set')
            if len(members) != len(allowed) or {m.name for m in members} != allowed:
                raise UpdateError('signed Tailscale archive has an unsupported file set')
            for member in members:
                if member.name in {prefix.rstrip('/'), prefix + 'systemd'}:
                    if not member.isdir():
                        raise UpdateError('signed Tailscale archive has an unsafe directory')
                elif (not member.isfile() or member.size <= 0 or
                      member.size > (MAX_BINARY if member.name in {prefix + 'tailscale', prefix + 'tailscaled'} else 1024 * 1024)):
                    raise UpdateError('signed Tailscale archive has an unsafe file')
                if member.name in {prefix + 'tailscale', prefix + 'tailscaled'}:
                    stream = archive.extractfile(member)
                    if stream is None or stream.read(4) != b'\x7fELF':
                        raise UpdateError('signed Tailscale archive has a non-ELF binary')
                    value = hashlib.sha512(b'\x7fELF')
                    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                        value.update(chunk)
                    binaries[member.name.rsplit('/', 1)[1] + '_sha512'] = value.hexdigest()
    except (OSError, tarfile.TarError) as error:
        raise UpdateError('signed Tailscale archive cannot be inspected: ' + exception(error)) from error
    return binaries


class KeptArchive(io.FileIO):
    """An open kept archive, with the length header that the verifier reads from a server."""

    def __init__(self, path):
        super().__init__(path, 'rb')
        self.headers = {'Content-Length': str(os.fstat(self.fileno()).st_size)}


def fetch_archive(name, components, kept, download):
    """Put the verified archive NAME in COMPONENTS, from the KEPT copy of an earlier build if there is one.

    The verifier gets the kept bytes in place of the answer of the server. The signing keys and the signature
    still come from upstream, thus a kept copy is data, not trusted input. A copy that does not pass is
    deleted, and the archive is downloaded.
    """
    import tailscale_distsign
    if kept is not None and kept.is_file() and not kept.is_symlink():
        network = tailscale_distsign.opener()
        url = tailscale_distsign.SERVER + 'stable/' + name
        used = []

        def open_url(asked, timeout):
            if asked != url:
                return network(asked, timeout=timeout)
            used.append(asked)
            return archive
        with KeptArchive(kept) as archive:
            try:
                proof = download(name, components, limit=MAX_ARCHIVE, open_url=open_url)
                print('tailscale: ' + name + ' comes from the kept copy; its upstream signature is valid',
                      file=sys.stderr, flush=True)
                return proof
            except tailscale_distsign.DistsignError as error:
                if not used:
                    raise  # The signing keys failed; the kept copy was not read.
                print('tailscale: the kept copy ' + str(kept) + ' is deleted and ' + name + ' is downloaded: ' +
                      str(error), file=sys.stderr, flush=True)
        kept.unlink(missing_ok=True)
    return download(name, components, limit=MAX_ARCHIVE)


def keep_archive(path, kept):
    """Keep only this verified archive for the later builds of the box."""
    try:
        if kept.parent.is_symlink():
            raise UpdateError('the directory of the kept Tailscale archive is a symlink: ' + str(kept.parent))
        kept.parent.mkdir(mode=0o700, exist_ok=True)
        try:
            # The build directories are in the cache too, on the same volume. Nothing writes to a frozen input.
            os.link(path, kept)
        except FileExistsError:
            pass  # The copy that this build used, or the copy of a build that ran at the same time.
        for other in kept.parent.glob('*.tgz'):
            if other != kept:
                other.unlink(missing_ok=True)
    except OSError as error:
        raise UpdateError('cannot keep the Tailscale archive for later builds: ' + exception(error)) from error


def freeze(directory, repo, *, metadata=None, openrc=OPENRC, download=None, cache_root=None):
    """Freeze the latest stable archive. CACHE_ROOT keeps its last version between the builds of a box."""
    import tailscale_distsign
    download = download or tailscale_distsign.download
    directory = Path(directory)
    if not directory.is_dir() or directory.is_symlink():
        raise UpdateError('Tailscale source requires a new template input directory')
    tree, verifier_sha512 = verifier_identity(repo)
    version, archive_name, metadata_sha512 = metadata or fetch_metadata()
    if (not isinstance(version, str) or not VERSION.fullmatch(version) or
            archive_name != 'tailscale_' + version + '_amd64.tgz' or
            not isinstance(metadata_sha512, str) or not HASH.fullmatch(metadata_sha512)):
        raise UpdateError('Tailscale stable selection has an invalid identity')
    kept = Path(cache_root) / 'tailscale' / archive_name if cache_root is not None else None
    components = directory / 'components'
    try:
        components.mkdir(mode=0o700)
    except OSError as error:
        raise UpdateError('Tailscale source requires a new empty component directory: ' + exception(error)) from error
    try:
        # The verifier's own reason: a network failure, a timeout, and a bad signature need different actions.
        proof = fetch_archive(archive_name, components, kept, download)
    except tailscale_distsign.DistsignError as error:
        raise UpdateError('Tailscale archive signature verification failed: ' + str(error)) from error
    path = components / archive_name
    binaries = inspect_archive(path, version)
    if kept is not None:
        keep_archive(path, kept)
    service = directory / OPENRC_FILE
    if (openrc not in (OPENRC, COMMON_OPENRC) or openrc.is_symlink() or not openrc.is_file() or
            not 0 < openrc.stat().st_size <= 4096):
        raise UpdateError('checked Tailscale OpenRC service is missing or unsafe')
    service.write_bytes(openrc.read_bytes())
    return {'kind': 'klokast.router-tailscale-input.v1', 'version': version,
            'file': 'components/' + archive_name, 'bytes': proof['bytes'],
            'sha512': proof['sha512'], 'openrc_file': OPENRC_FILE,
            'openrc_sha512': sha512(service), **binaries, 'metadata_sha512': metadata_sha512,
            'verifier_source_tree': tree, 'verifier_sha512': verifier_sha512,
            'signature_verified': True}


def validate(value):
    if (not isinstance(value, dict) or set(value) != {
            'kind', 'version', 'file', 'bytes', 'sha512', 'tailscale_sha512',
            'tailscaled_sha512', 'metadata_sha512', 'verifier_source_tree',
            'verifier_sha512', 'signature_verified', 'openrc_file', 'openrc_sha512'} or
            value['kind'] != 'klokast.router-tailscale-input.v1' or
            not isinstance(value['version'], str) or not VERSION.fullmatch(value['version']) or
            value['file'] != 'components/tailscale_' + value['version'] + '_amd64.tgz' or
            value['openrc_file'] != OPENRC_FILE or
            type(value['bytes']) is not int or not 0 < value['bytes'] <= MAX_ARCHIVE or
            any(not isinstance(value[k], str) or not HASH.fullmatch(value[k]) for k in (
                'sha512', 'tailscale_sha512', 'tailscaled_sha512', 'metadata_sha512',
                'verifier_sha512', 'openrc_sha512')) or
            not isinstance(value['verifier_source_tree'], str) or
            not SOURCE_TREE.fullmatch(value['verifier_source_tree']) or
            value['signature_verified'] is not True):
        raise UpdateError('Tailscale upstream input has an invalid frozen contract')
    return value


def verify(directory, value):
    validate(value)
    directory = Path(directory)
    components = directory / 'components'
    path = directory / value['file']
    service = directory / value['openrc_file']
    if (components.is_symlink() or not components.is_dir() or
            {p.name for p in components.iterdir()} != {path.name, service.name} or
            path.is_symlink() or not path.is_file() or path.stat().st_size != value['bytes'] or
            sha512(path) != value['sha512'] or
            service.is_symlink() or not service.is_file() or sha512(service) != value['openrc_sha512'] or
            inspect_archive(path, value['version']) != {k: value[k] for k in ('tailscale_sha512', 'tailscaled_sha512')}):
        raise UpdateError('frozen Tailscale archive or binary hashes changed')
    return value
