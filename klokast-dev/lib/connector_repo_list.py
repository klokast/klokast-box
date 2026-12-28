"""kk connector repo list: the family and Klokast repositories, and which runner can push to each.

GitHub holds the grants (deploy keys) and each runner holds its private keys, so a grant is valid only
when both sides have the same key. The comparison uses the key, not its title or the repository name:
a renamed repository keeps its key. The command changes nothing.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shlex
import subprocess

import air
import connector_client as connectors
import platform_client as client

PLATFORM = 'klokast/klokast-box'
FIELDS = 'nameWithOwner,visibility,isArchived,viewerPermission'
# Each public key of the runner, as PATH:TYPE BASE64 [COMMENT]. A runner without a key prints nothing.
READ_KEYS = ['find', '.ssh', '-name', '*.pub', '-exec', 'grep', '-H', '', '{}', '+']
CONNECTOR_KEY = re.compile(r'\.ssh/klokast-connectors/([^/]+/[^/]+)\.pub')
ERRORS = (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


def attempt(call, *argv):
    """Return (value, None) or (None, error text): one source that fails does not hide the others."""
    try:
        return call(*argv), None
    except ERRORS as error:
        return None, str(error)


def runner_keys(runner):
    """Return {public key: path} of the runner."""
    air.learn_host(runner)
    result = subprocess.run([*air.SSH, 'agent@' + runner, shlex.join(READ_KEYS)], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[-1500:] or 'exit status %d without error text' % result.returncode)
    keys = {}
    for line in result.stdout.splitlines():
        path, _, text = line.partition(':')
        keys[' '.join(text.split()[:2])] = path
    return keys


def instance_repository(instance):
    """Return OWNER/NAME of the Instance; its owner is the GitHub organization of the family."""
    result = subprocess.run(['git', '-C', str(Path(instance).expanduser()), 'remote', 'get-url', 'origin'],
                            capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise RuntimeError('cannot read the GitHub repository of the Instance: ' + result.stderr.strip()[-500:])
    match = re.search(r'[:/]([^/:]+/[^/]+?)(?:\.git)?/?$', result.stdout.strip())
    if not match:
        raise ValueError('the origin of the Instance is not a GitHub repository URL')
    return connectors.repository_name(match[1])


def uses(value, instance_name):
    """Return {repository in lower case: [what the Instance uses it for]}."""
    found = {instance_name.lower(): ['Instance'], PLATFORM: ['Platform']}

    def add(url, text):
        match = re.fullmatch(r'https://github\.com/([^/]+/[^/]+?)(?:\.git)?/?', url) if isinstance(url, str) else None
        if match:
            found.setdefault(match[1].lower(), []).append(text)
    add((value.get('airunner-source') or {}).get('repository'), 'AI runners')
    for name, app in sorted(value['apps'].items()):
        if app.get('desired-state') == 'present':
            add((app.get('source') or {}).get('repository'), name)
            for parameter in (app.get('features') or {}).values():
                add(parameter, name + ' content')
    return found


def access(key):
    if key.get('enabled') is False:
        return 'disabled'
    return ('read' if key['read_only'] else 'push') + (', used ' + key['last_used'][:10] if key.get('last_used') else ', never used')


def compare(repository, keys, runners):
    """Return (the cell of each runner, the other keys, the issues) of one repository.

    RUNNERS maps each declared runner to its {public key: path}, or to None when it was not read.
    """
    cells, others, issues = dict.fromkeys(runners, '-'), [], []
    for key in keys:
        public = ' '.join(key['key'].split()[:2])
        holder = next((name for name, held in runners.items() if held and public in held), None)
        titled = next((name for name in runners if key['title'] == connectors.KEY_TITLE % name), None)
        if holder:
            cells[holder] = access(key)
        elif titled and runners[titled] is None:
            cells[titled] = access(key) + ' (runner not read)'
        elif titled:
            cells[titled] = 'broken'
            issues.append('%s: %s does not have the private key of its deploy key. Replace it: `kk connector repo revoke %s --runner %s`, '
                          'then `kk connector repo grant %s --runner %s`' % (repository, titled, repository, titled, repository, titled))
        else:
            others.append('%s (%s)' % (key['title'], access(key)))
            if key['title'].startswith(connectors.KEY_TITLE % ''):
                issues.append('%s: the deploy key "%s" is for a runner that the Instance does not declare. Delete it: '
                              '`gh api --method DELETE repos/%s/keys/%d`' % (repository, key['title'], repository, key['id']))
    return cells, others, issues


def show(instance):
    value = air.read_json(Path(instance).expanduser() / 'klokast-instance.json')
    names = air.runners(instance)
    own = instance_repository(instance)
    used = uses(value, own)
    family, klokast = own.partition('/')[0], PLATFORM.partition('/')[0]
    issues, notes = [], []
    with ThreadPoolExecutor(8) as pool:
        owners = list(dict.fromkeys((family, klokast)))
        listed = [pool.submit(connectors.gh, 'repo', 'list', owner, '--limit', '1000', '--json', FIELDS) for owner in owners]
        read = dict(zip(names, pool.map(lambda name: attempt(runner_keys, name), names)))
        repositories = {row['nameWithOwner']: row for rows in listed for row in json.loads(rows.result())}
        runners = {name: held for name, (held, _) in read.items()}
        issues += ['%s: its keys were not read: %s' % (name, error) for name, (_, error) in read.items() if error]

        # A runner names a key after the repository at the time of the grant: GitHub resolves an old name.
        connector_keys = [(name, public, match[1]) for name, held in runners.items() for public, path in sorted((held or {}).items())
                          if (match := CONNECTOR_KEY.fullmatch(path))]
        current = {name: name for name in repositories}
        for old in sorted({old for _, _, old in connector_keys} - set(current)):
            text, error = attempt(connectors.gh, 'repo', 'view', old, '--json', FIELDS)
            if error:
                issues.append('%s: a runner has a key for it, but GitHub does not show it: %s' % (old, error))
                continue
            row = json.loads(text)
            current[old] = row['nameWithOwner']
            repositories.setdefault(row['nameWithOwner'], row)

        readable = sorted(name for name, row in repositories.items() if row['viewerPermission'] == 'ADMIN')
        keys = dict(zip(readable, pool.map(lambda name: attempt(connectors.repository_keys, name), readable)))
    rows = {}
    for name, row in repositories.items():
        found, error = keys.get(name, (None, None))
        if error:
            issues.append('%s: its deploy keys were not read: %s' % (name, error))
        if found is None:
            cells, others = dict.fromkeys(names, '?'), ['?']
        else:
            cells, others, problems = compare(name, found, runners)
            issues += problems
        rows[name] = [name, row['visibility'].lower() + (' (archived)' if row['isArchived'] else ''),
                      ', '.join(used.get(name.lower(), [])) or '-', *(cells[runner] for runner in names), ', '.join(others) or '-']
        for runner, public, old in connector_keys:
            if current.get(old) != name or found is None:
                continue
            if all(public != ' '.join(key['key'].split()[:2]) for key in found):
                if cells[runner] != 'broken':
                    issues.append('%s: %s has a key that GitHub does not accept. Give access with `kk connector repo grant %s --runner %s`, '
                                  'or delete the key with `kk connector repo revoke %s --runner %s`' % (name, runner, old, runner, old, runner))
            elif old != name:
                notes.append('%s: %s keeps its key under the old name; revoke it with `kk connector repo revoke %s --runner %s`'
                             % (name, runner, old, runner))
    hidden = sorted(set(repositories) - set(readable))
    if hidden:
        issues.append('your GitHub login is not an administrator of these repositories, so it cannot read their grants: ' + ', '.join(hidden))

    header = ['REPOSITORY', 'VISIBILITY', 'USED BY', *names, 'OTHER KEYS']
    groups = [('Family repositories (%s)' % family, lambda owner: owner == family)]
    if klokast != family:
        groups.append(('Klokast repositories (%s)' % klokast, lambda owner: owner == klokast))
    groups.append(('Other repositories', lambda owner: owner not in (family, klokast)))
    client.banner('kk connector repo list')
    for title, member in groups:
        selected = [rows[name] for name in sorted(rows) if member(name.partition('/')[0])]
        if selected:
            client.section(title)
            client.table([header, *selected])
    client.section('Help')
    client.bullet('push: the runner can push; read: it can only read; -: no grant; ?: not known')
    client.bullet('Give access: `kk connector repo grant OWNER/NAME --runner NAME`')
    client.bullet('End access: `kk connector repo revoke OWNER/NAME --runner NAME`')
    client.summary(issues, notes)
    client.report_footer()
    return 1 if issues else 0
