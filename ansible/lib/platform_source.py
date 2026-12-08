"""Validated development Instance views. Observations never supply policy."""
import hashlib
import json
import os
from pathlib import Path
import pwd
import socket
import stat
import subprocess

import command_failure

INSTANCE = Path('/home/smith/private/klokast/instance')
REPO = Path('/home/smith/src/klokast/klokast-box')
MODE = Path('/etc/klokast/deployment.json')
BINARY = Path('/usr/local/bin/klokast')
GUARD = Path('/usr/local/sbin/klokast-controller-guard')


class SourceError(RuntimeError):
    pass


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SourceError('JSON contains a duplicate field: ' + key)
        result[key] = value
    return result


def digest(value):
    return hashlib.sha512(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def read_json(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 16 * 1024 * 1024:
        raise SourceError('required JSON file is absent, unsafe, or too large: ' + str(path))
    return json.loads(path.read_text(), object_pairs_hook=unique)


def require_development():
    info = MODE.lstat()
    if info.st_uid != 0 or info.st_mode & 0o022:
        raise SourceError('deployment lifecycle record must be root-owned and protected')
    if read_json(MODE) != {'schema_version': 1, 'lifecycle': 'development'}:
        raise SourceError('this automation supports development only; production requires an admitted Platform release')


def command(argv):
    result = subprocess.run([str(v) for v in argv], capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=120, check=False,
                            env={key: value for key, value in os.environ.items()
                                 if key not in {'PYTHONPATH', 'PYTHONHOME'}})
    if result.returncode:
        # klokast check writes its findings to stdout; detail() keeps them when stderr is empty.
        raise SourceError('command failed: ' + str(argv[0]) + ': ' + command_failure.detail(result))
    return result.stdout


def require_controller():
    """Require a declared controller. Each operation then checks its own scope; see doc/architecture.md#controller."""
    if pwd.getpwuid(os.geteuid()).pw_name not in {'smith', 'root'}:
        raise SourceError('run on a declared controller as smith')
    status = json.loads(command([GUARD, '--status', '--json', '--require-controller']), object_pairs_hook=unique)
    local = socket.gethostname().split('.')[0]
    if (status.get('configured') is not True or status.get('hostname') != local or
            status.get('box') + '-ops' != local or status.get('schema_version') != 2):
        raise SourceError('operation requires a configured box controller')
    require_development()
    return status


def require_owner(view, box):
    """Require that this controller owns BOX: its guests, its VM images and its checks."""
    authority = view['controllers']
    if box not in authority['owners']:
        raise SourceError('box ' + box + ' is not declared in Instance')
    if authority['owners'][box] != authority['local']:
        raise SourceError('box ' + box + ' belongs to ' + authority['owners'][box] + '-ops; run the operation there')
    return authority['local']


def owned_boxes(view):
    """Return the boxes that this controller owns, in order."""
    authority = view['controllers']
    return sorted(box for box, owner in authority['owners'].items() if owner == authority['local'])


# The guardian of a box replaces the guests that carry the network of its controller, and it updates the dom0.
# A controller cannot replace them itself: a failure would leave it without a way to repair them.
GUARDED_ROLES = ('ops', 'router', 'dom0')


def require_guardian(view, box):
    """Require that this controller guards BOX: it replaces BOX-ops and BOX-router and updates BOX-dom0."""
    authority = view['controllers']
    if box not in authority['guardians']:
        raise SourceError('box ' + box + ' is not declared in Instance')
    guardian = authority['guardians'][box]
    if guardian is None:
        raise SourceError('box ' + box + ' has no guardian: a Platform with one controller box cannot replace its '
                          'ops VM or its router, or update its dom0 yet')
    if guardian != authority['local']:
        raise SourceError('the ops VM, the router and the dom0 of ' + box + ' belong to its guardian ' + guardian +
                          '-ops; run the operation there')
    return guardian


def require_platform(view):
    """Require the Instance platform-owner, for the Platform-scope operations."""
    authority = view['controllers']
    if authority['platform_owner'] != authority['local']:
        raise SourceError('Platform-scope operations belong to the platform-owner ' + authority['platform_owner'] +
                          '-ops; run the operation there')
    return authority['local']


def require_local_image(box):
    """This scope does not read Instance or authorize Platform-wide changes."""
    status = json.loads(command([GUARD, '--status', '--json', '--require-local-image-box', box]),
                        object_pairs_hook=unique)
    if (status.get('local_image_box') != box or status.get('box') != box or
            status.get('hostname') != box + '-ops' or status.get('configured') is not True):
        raise SourceError('local image authority does not match the requested box')
    return status


def as_controller(argv):
    return command(['/usr/bin/doas', '-u', 'smith', *argv] if os.geteuid() == 0 else argv)


def implementation():
    names = as_controller(['git', '-C', REPO, 'ls-files', '-z', '--cached', '--others',
                           '--exclude-standard', '--', 'schemas', 'ansible', 'klokast-ops', 'apps',
                           'templates/instance', 'cloud-providers.json']).split('\0')
    content = hashlib.sha512()
    for name in sorted(set(names) - {''}):
        path = REPO / name
        if path.is_symlink():
            data = os.fsencode(os.readlink(path))
        elif not path.exists():
            continue
        elif path.is_file():
            data = path.read_bytes()
        else:
            raise SourceError('implementation source must be a regular file or symlink: ' + name)
        content.update(name.encode() + b'\0')
        content.update(b'link\0' if path.is_symlink() else b'file\0')
        content.update(hashlib.sha512(data).digest())
    return {'commit': as_controller(['git', '-C', REPO, 'rev-parse', 'HEAD']).strip(),
            'dirty': bool(as_controller(['git', '-C', REPO, 'status', '--porcelain']).strip()),
            'source_sha512': content.hexdigest()}


def snapshot():
    status = require_controller()
    raw = (INSTANCE / 'klokast-instance.json').read_bytes()
    sha = hashlib.sha512(raw).hexdigest()
    registry = json.loads(as_controller([BINARY, 'registry', '--instance', INSTANCE, '--json']), object_pairs_hook=unique)
    if (registry.get('valid') is not True or registry.get('kind') != 'klokast.registry.v1' or
            registry.get('inputs') != [{'path': 'klokast-instance.json', 'sha512': sha}]):
        raise SourceError('Instance validation failed or desired state changed during rendering')
    instance = json.loads(raw, object_pairs_hook=unique)
    if (INSTANCE / 'klokast-instance.json').read_bytes() != raw:
        raise SourceError('Instance changed during rendering; retry the operation')
    # The guard read the same Instance file; refuse a view that changed between the two reads.
    if (status['controllers'] != sorted(instance.get('controllers', [])) or
            status['platform_owner'] != instance.get('platform-owner') or sorted(status['owners']) != sorted(instance['boxes'])):
        raise SourceError('Instance changed during the authority check; retry the operation')
    authority = {'local': status['box'], 'platform_owner': status['platform_owner'], 'owners': status['owners'],
                 'guardians': status['guardians'], 'maintenance_window_hours': status['maintenance_window_hours'],
                 'maintenance_hours': status['maintenance_hours']}
    return {'instance': instance, 'instance_sha512': sha, 'rendered': registry,
            'implementation': implementation(), 'controllers': authority}


def registry_status(view=None):
    view = view or snapshot()
    return {'schema_version': 1, 'kind': 'klokast.registry-source-status.v1',
            'source': 'instance', 'instance_sha512': view['instance_sha512'],
            'engine_commit': view['implementation']['commit'], 'rendered': view['rendered']}


def controllers(view=None):
    view = view or snapshot()
    return {'schema_version': 2, 'kind': 'klokast.controller-authority-status.v2',
            'source': 'instance', 'instance_sha512': view['instance_sha512'],
            'engine_commit': view['implementation']['commit'], 'controllers': view['controllers']}


def retention(view=None):
    view = view or snapshot()
    projection = {'boxes': sorted(view['instance']['boxes']), 'datasets': [
        {'app': app, 'dataset': dataset, 'box': data['box'], 'retention': data['retention'],
         'desired_state': binding['desired-state']}
        for app, binding in sorted(view['instance']['apps'].items())
        for dataset, data in sorted(binding.get('data', {}).items())]}
    return {'schema_version': 1, 'kind': 'klokast.vm-retention-source.v1', 'source': 'instance',
            'instance_sha512': view['instance_sha512'], 'engine_commit': view['implementation']['commit'],
            'private_commit': view['rendered']['repository'].get('head_commit', ''),
            'inputs': view['rendered']['inputs'], 'projection': projection,
            'projection_sha512': digest(projection), 'adoption_authorized': False}
