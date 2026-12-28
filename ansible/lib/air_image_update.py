"""Freshness checks for AIR image replacement."""
import json
import subprocess

import harness_catalog as catalog
from platform_updates import UpdateError

# PATHS is the JSON of the catalog paths. The quoted here-document expands nothing.
SCRIPT = '''set -eu
python3 - <<'PYREMOTE'
import json,pathlib,subprocess
print(json.dumps({name:[subprocess.check_output([p,'--version'],text=True,timeout=15) for p in paths if pathlib.Path(p).exists()]
                  for name,paths in PATHS.items()}))
PYREMOTE
'''


def installed_versions(runner, names):
    """Read the installed releases of the harnesses NAMES on the running machine RUNNER as agent."""
    paths = json.dumps({name: catalog.harness(name)['installed'] for name in names})
    script = SCRIPT.replace('PATHS', paths)
    result = subprocess.run(['tailscale', 'ssh', 'agent@' + runner, 'sh', '-s'], input=script,
                            capture_output=True, text=True, timeout=90)
    if result.returncode:
        import command_failure
        raise RuntimeError('cannot read the installed ' + catalog.names_text(names) + ' versions on ' + runner +
                           ' (' + command_failure.detail(result) + ')')
    return {name: [catalog.installed_version(name, text) for text in texts]
            for name, texts in json.loads(result.stdout).items()}


def require_current(runner, selected, installed=None):
    """Refuse an image older than the latest releases or than the installed harnesses.

    SELECTED is {harness: version} of the image. INSTALLED replaces the runner
    query for a fenced runner, which is stopped: the frozen versions of the
    fenced generation, as {harness: [version, ...]}.
    """
    if not selected:
        raise RuntimeError('the runner image names no harness version')
    try:
        compare(runner, selected, installed)
    except UpdateError as error:
        # The callers end their operation in a defined state only for a RuntimeError.
        raise RuntimeError(str(error)) from error


def compare(runner, selected, installed):
    for name, version in sorted(selected.items()):
        module = catalog.artifact(name)
        if module.version(version) < module.version(module.latest()):
            raise RuntimeError('a newer ' + catalog.harness(name)['name'] + ' release is available; prepare a fresh AIR image')
    installed = installed_versions(runner, sorted(selected)) if installed is None else installed
    for name, version in sorted(selected.items()):
        module = catalog.artifact(name)
        if any(module.version(found) > module.version(version) for found in installed.get(name, [])):
            raise RuntimeError('selected image would downgrade ' + catalog.harness(name)['name'] + '; prepare a newer image')
