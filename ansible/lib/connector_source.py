"""The connector of an application: its pinned commit, maintainer signature and controller copy.

See doc/connectors.md. A connector is data on a controller: Git reads its
objects from a bare repository, and nothing of it is executed or checked out.
"""
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import tempfile

import command_failure
import platform_source

# Retained across controller replacements: vm_controller_state.PRESERVE.
COPIES = Path('/home/smith/private/klokast/apps')
# The copy of the pinned runner setup (Instance field airunner-source); see doc/airunner.md#runner-source.
RUNNER_COPIES = Path('/home/smith/private/klokast/air')
MANIFEST = 'platform-resources.yml'
# The limits of doc/connectors.md#reconstruction. A maintainer can make a revision that
# expands when Git decompresses it (a decompression bomb): MAX_PACK bounds only the
# compressed download, so the other limits bound the size after decompression.
MAX_MANIFEST = 256 * 1024
MAX_FILE = 16 * 1024 * 1024
MAX_UNPACKED = 64 * 1024 * 1024
MAX_PACK = 64 * 1024 * 1024
# Git decompresses each object of a fetch in memory to check its hash.
MAX_MEMORY = 512 * 1024 * 1024
PROTOCOL = 'https'
# The Instance schema has the same three patterns.
REPOSITORY = re.compile(r'https://(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+')
COMMIT = re.compile(r'[0-9a-f]{40}')
KEY = re.compile(r'ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhB[A-Za-z0-9+/]{129}==')


class ConnectorError(RuntimeError):
    pass


def validate(source):
    """Return the checked source: repository, commit and the optional maintainer key."""
    if not isinstance(source, dict) or not {'repository', 'commit'} <= set(source) <= {'repository', 'commit', 'maintainer-key'}:
        raise ConnectorError('a connector source has a repository, a commit and a maintainer-key')
    for field, pattern, rule in (
            ('repository', REPOSITORY, 'must be an HTTPS URL without credentials, port, query or fragment'),
            ('commit', COMMIT, 'must be a full commit ID of 40 hexadecimal characters; a branch or a tag can move'),
            ('maintainer-key', KEY, 'must be one ecdsa-sha2-nistp384 public key without a comment')):
        if field in source and (not isinstance(source[field], str) or not pattern.fullmatch(source[field])):
            raise ConnectorError('connector ' + field + ' ' + rule)
    return source


def limits():
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_PACK, MAX_PACK))
    resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY, MAX_MEMORY))


def git(repository, *arguments, timeout=30, text=True):
    """Run Git on a bare repository, without the settings, credentials and prompts of this account."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', GIT_TERMINAL_PROMPT='0',
                       GIT_ALLOW_PROTOCOL=PROTOCOL)
    try:
        return subprocess.run(['git', '-C', str(repository), *arguments], env=environment, stdin=subprocess.DEVNULL,
                              capture_output=True, text=text, timeout=timeout, preexec_fn=limits)
    except subprocess.TimeoutExpired as error:
        raise ConnectorError('git ' + arguments[0] + ': ' + command_failure.detail(error)) from error


def check_unpacked(repository, source):
    """Refuse a copy whose objects are larger than the limits after decompression.

    Git reads the size of each object from its header, so the check decompresses no content.
    """
    listed = git(repository, 'cat-file', '--batch-all-objects', '--batch-check=%(objectname) %(objecttype) %(objectsize)')
    if listed.returncode:
        raise ConnectorError('list the objects of connector commit ' + source['commit'] + ' in ' + str(repository) + ': ' +
                             command_failure.detail(listed))
    total = 0
    for line in listed.stdout.splitlines():
        name, kind, size = line.split()
        if kind == 'blob' and int(size) > MAX_FILE:
            raise ConnectorError('connector commit ' + source['commit'] + ' has a file of ' + size + ' bytes (object ' + name +
                                 '): a connector file is at most %d MiB after decompression' % (MAX_FILE // 1024 ** 2))
        total += int(size)
    if total > MAX_UNPACKED:
        raise ConnectorError('connector commit ' + source['commit'] + ' is %d bytes after decompression: ' % total +
                             'a connector revision is at most %d MiB' % (MAX_UNPACKED // 1024 ** 2))


def verify(repository, source):
    """Require the pinned commit within the size limits, signed by the declared key; without a key, a development deployment."""
    commit = source['commit']
    kind = git(repository, 'cat-file', '-t', commit)
    if kind.returncode or kind.stdout.strip() != 'commit':
        raise ConnectorError(commit + ' is not a commit in ' + str(repository) + ': ' +
                             (command_failure.detail(kind) if kind.returncode else 'it is a ' + kind.stdout.strip()))
    check_unpacked(repository, source)
    if 'maintainer-key' not in source:
        try:
            platform_source.require_development()
        except (platform_source.SourceError, OSError, ValueError) as error:
            raise ConnectorError('a connector without a maintainer-key needs a development deployment: ' +
                                 command_failure.detail(error)) from error
        return
    with tempfile.TemporaryDirectory(prefix='klokast-signers-') as directory:
        signers = Path(directory) / 'allowed_signers'
        signers.write_text('maintainer namespaces="git" ' + source['maintainer-key'] + '\n')
        # Git selects the verifier from the signature. Only an SSH signature can match the declared key.
        result = git(repository, '-c', 'gpg.ssh.allowedSignersFile=' + str(signers), '-c', 'gpg.openpgp.program=false',
                     '-c', 'gpg.x509.program=false', 'verify-commit', commit)
    if result.returncode:
        raise ConnectorError('commit ' + commit + ' of ' + source['repository'] + ' has no valid signature of the declared '
                             'maintainer-key: ' + command_failure.detail(result))


def fetch(repository, source):
    """Fetch only the pinned commit into a new bare repository, and verify it."""
    result = git(repository, 'init', '-q', '--bare', '.')
    if not result.returncode:
        # The gateway of the box carries this public download; see doc/vpn-egress.md#controller-public-downloads.
        result = git(repository, '-c', 'credential.helper=', '-c', 'transfer.fsckObjects=true',
                     '-c', 'http.lowSpeedLimit=1024', '-c', 'http.lowSpeedTime=20',
                     'fetch', '-q', '--depth', '1', '--no-tags', source['repository'],
                     source['commit'] + ':refs/heads/connector', timeout=180)
    if result.returncode:
        raise ConnectorError('fetch connector commit ' + source['commit'] + ' from ' + source['repository'] +
                             ' (at most %d MiB): ' % (MAX_PACK // 1024 ** 2) + command_failure.detail(result))
    verify(repository, source)


def copy_path(app, source):
    return COPIES / app / 'connector' / (source['commit'] + '.git')


def runner_copy_path(source):
    return RUNNER_COPIES / (source['commit'] + '.git')


def ensure(app, source):
    """Make the verified controller copy of the pinned commit if it is absent."""
    return ensure_copy(copy_path(app, validate(source)), source)


def ensure_runner(source):
    """Make the verified controller copy of the pinned runner setup if it is absent."""
    return ensure_copy(runner_copy_path(validate(source)), source)


def ensure_copy(path, source):
    if path.is_dir():
        verify(path, source)
        return path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.fetch-', dir=path.parent))
    try:
        fetch(temporary, source)
        temporary.rename(path)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    return path


def ensure_all(instance):
    """Make the copy of each connector and of the runner setup that this Instance document declares."""
    for app, value in sorted((instance.get('apps') or {}).items()):
        if 'source' in value:
            try:
                ensure(app, value['source'])
            except ConnectorError as error:
                raise ConnectorError('application ' + app + ': ' + str(error)) from error
    if 'airunner-source' in instance:
        try:
            ensure_runner(instance['airunner-source'])
        except ConnectorError as error:
            raise ConnectorError('airunner-source: ' + str(error)) from error


def manifest_text(repository, source):
    """Verify the commit, then return the text of its manifest."""
    verify(repository, source)
    return committed_manifest(repository, source)


def committed_manifest(repository, source):
    """Return the text of the manifest of a commit; the caller decides the trust in the commit."""
    name = source['commit'] + ':' + MANIFEST
    size = git(repository, 'cat-file', '-s', name)
    if size.returncode:
        raise ConnectorError('connector commit ' + source['commit'] + ' has no ' + MANIFEST + ': ' +
                             command_failure.detail(size))
    if int(size.stdout) > MAX_MANIFEST:
        raise ConnectorError(MANIFEST + ' of connector commit ' + source['commit'] + ' is larger than 256 KiB')
    content = git(repository, 'cat-file', 'blob', name, text=False)
    if content.returncode:
        raise ConnectorError('read ' + MANIFEST + ' of ' + source['commit'] + ': ' + command_failure.detail(content))
    try:
        return content.stdout.decode()
    except UnicodeDecodeError as error:
        raise ConnectorError(MANIFEST + ' of connector commit ' + source['commit'] + ' is not UTF-8: ' + str(error)) from error


def file_bytes(repository, source, path):
    """Return one regular file of the pinned commit; the caller has verified the commit through its manifest."""
    where = path + ' of connector commit ' + source['commit']
    entry = git(repository, 'ls-tree', '-l', '-z', source['commit'], '--', ':(top,literal)' + path)
    if entry.returncode:
        raise ConnectorError('read ' + where + ': ' + command_failure.detail(entry))
    fields = entry.stdout.partition('\t')[0].split()
    if len(fields) != 4 or fields[0] not in ('100644', '100755'):
        raise ConnectorError(where + ' is not a regular file: ' + (' '.join(fields[:2]) or 'it does not exist'))
    if int(fields[3]) > MAX_FILE:
        raise ConnectorError(where + ' is larger than 16 MiB')
    content = git(repository, 'cat-file', 'blob', fields[2], text=False)
    if content.returncode:
        raise ConnectorError('read ' + where + ': ' + command_failure.detail(content))
    return content.stdout


def recipe_files(repository, source, paths):
    """Return the bytes of each file that an image recipe names; together they are at most MAX_UNPACKED.

    A recipe can name one file for several targets, so the limit of the copy does not bound this sum.
    """
    contents, total = [], 0
    for path in paths:
        contents.append(file_bytes(repository, source, path))
        total += len(contents[-1])
        if total > MAX_UNPACKED:
            raise ConnectorError('the files of an image recipe of connector commit ' + source['commit'] +
                                 ' are more than %d MiB together' % (MAX_UNPACKED // 1024 ** 2))
    return contents


def copy_text(app, source):
    """Return the manifest text of the controller copy. It never downloads."""
    path = copy_path(app, validate(source))
    if not path.is_dir():
        raise ConnectorError('this computer has no copy of connector commit ' + source['commit'] + ' at ' + str(path) +
                             '; on a controller, platform-instance sync fetches it')
    return manifest_text(path, source)
