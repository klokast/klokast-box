"""Pin the runner setup in the Instance: kk air source calls it; see doc/airunner.md#runner-source.

The operator confirms each pin. The runner agent can push to the repository, but
only the Instance selects the commit that the next runner image takes.
"""
import hashlib
import json
from pathlib import Path
import tempfile

import connector_change
import connector_source
import klokast_instance
import platform_source

FIELD = 'airunner-source'
REQUEST = {'commit', 'repository', 'maintainer-key'}


class ChangeError(connector_change.ChangeError):
    pass


def requested(request, instance):
    """Return (before, after): the pinned source, and the source of the request."""
    if not isinstance(request, dict) or 'commit' not in request or set(request) - REQUEST:
        raise ChangeError('a runner source request has a commit, and can have a repository and a maintainer-key')
    before = instance.get(FIELD)
    repository = request.get('repository') or (before or {}).get('repository')
    if not repository:
        raise ChangeError('the first runner source needs its repository')
    after = {'repository': repository, 'commit': request['commit']}
    # Without a new key, the pin keeps the declared key; without any key, only a development deployment accepts it.
    key = request.get('maintainer-key') or (before or {}).get('maintainer-key')
    if key:
        after['maintainer-key'] = key
    return before, connector_source.validate(after)


def report(request, instance_sha512, before, after):
    """The facts that the operator confirms, with their digest. Each pin needs the confirmation."""
    value = {'request': request, 'instance_sha512': instance_sha512, 'before': before, 'source': after,
             'key_fingerprint': connector_change.fingerprint(after),
             'new_key': before is None or before.get('maintainer-key') != after.get('maintainer-key'),
             'changed': before != after, 'confirm': True}
    value['approval'] = klokast_instance.digest(value)
    return value


def prepare(request, root):
    """Verify the requested commit and return its report for the published Instance at ROOT."""
    raw = (root / klokast_instance.INSTANCE_PATH).read_bytes()
    instance = json.loads(raw, object_pairs_hook=platform_source.unique)
    before, after = requested(request, instance)
    if connector_source.runner_copy_path(after).is_dir():
        connector_source.verify(connector_source.runner_copy_path(after), after)
    else:
        with tempfile.TemporaryDirectory(prefix='klokast-air-source-') as directory:
            # Unconfirmed: this fetch stays temporary.
            connector_source.fetch(directory, after)
    return report(request, hashlib.sha512(raw).hexdigest(), before, after), after


def publish(request, root, approval):
    """Pin the approved commit in a private clone, check the Instance, push it, then use it."""
    shown, after = prepare(request, root)
    if shown['approval'] != approval:
        raise ChangeError('the Instance or the runner source changed after the confirmation; run the command again')
    connector_source.ensure_runner(after)
    return publish_instance(root, shown, lambda instance: instance.update({FIELD: after}),
                            'Runner source ' + after['commit'][:12])


def publish_instance(root, shown, edit, message):
    """Commit EDIT of the Instance in a private clone, check it, push it, then use it."""
    git = connector_change.git
    if not shown['changed']:
        return dict(shown, commit=git(root, 'rev-parse', 'HEAD'))
    with tempfile.TemporaryDirectory(prefix='klokast-air-change-') as directory:
        candidate = Path(directory) / 'instance'
        platform_source.command(['git', 'clone', '-q', '--no-hardlinks', root, candidate])
        path = candidate / klokast_instance.INSTANCE_PATH
        instance = json.loads(path.read_bytes(), object_pairs_hook=platform_source.unique)
        edit(instance)
        path.write_text(json.dumps(instance, indent=2) + '\n')
        git(candidate, 'commit', '-q', '-m', message, '--', klokast_instance.INSTANCE_PATH)
        snapshot, check = klokast_instance.load(candidate)
        if snapshot is None:
            raise ChangeError('the changed Instance is invalid; nothing was published: ' +
                              '; '.join(d['path'] + ' ' + d['message'] for d in check['diagnostics']))
        git(root, 'fetch', '-q', candidate, 'HEAD')
        commit = git(root, 'rev-parse', 'FETCH_HEAD')
    git(root, 'push', '-q', 'origin', commit + ':refs/heads/main')
    git(root, 'merge', '-q', '--ff-only', commit)
    return dict(shown, commit=commit)
