"""The coding harnesses that an AI runner can have: the only list that names them.

The controller code and the kk client import this module. Code that runs
alone on dom0, in the image builder or in a guest cannot import it and keeps its own
names; ansible/tests/test_harness_catalog.py compares each of them with this
list. See doc/airunner.md#harness-catalog, also for the steps that add one.
"""
import importlib
import re

HARNESSES = {
    'claude': {
        'name': 'Claude Code',
        'provider': 'Anthropic',
        # The controller module that gets and verifies the release: latest(), version(),
        # resolve(), verify() and files().
        'artifact': 'claude_artifact',
        'image_profile': {'channel': 'stable'},
        'checksum': 'sha512',  # the field of the release record that identifies the artifact
        'package': 'claude-code',  # the name in kk status and in the update history
        'program': '/usr/local/bin/claude',
        # Each older path that can still hold an installed release.
        'installed': ('/usr/local/bin/claude', '/usr/bin/claude'),
        'version_field': 0,  # `claude --version` prints "VERSION (Claude Code)"
        # What each boot keeps in /home/agent. A folder that is missing here is deleted.
        'state': ('.claude', '.claude.json'),
        'prompt_history': '.claude/history.jsonl',
        # The image turns the self-update off.
        'update_off': 'DISABLE_AUTOUPDATER in etc/claude-code/managed-settings.json (air-candidate)',
        'resume': 'claude --resume',
    },
    'codex': {
        'name': 'Codex',
        'provider': 'OpenAI',
        'artifact': 'codex_artifact',
        'image_profile': {'channel': 'stable', 'target': 'x86_64-unknown-linux-musl'},
        'checksum': 'sha256',
        'package': 'codex',
        'program': '/usr/local/bin/codex',
        'installed': ('/usr/local/bin/codex',
                      '/home/agent/.codex/packages/app-server-daemon/current/bin/codex'),
        'version_field': -1,  # `codex --version` prints "codex-cli VERSION"
        'state': ('.codex',),
        'prompt_history': '.codex/history.jsonl',
        'update_off': 'updater.autoUpdateEnabled in .codex/app-server-daemon/settings.json (runner source)',
        'resume': 'codex resume',
    },
}
NAMES = tuple(sorted(HARNESSES))


def harness(name):
    """Return the catalog entry of NAME; the error lists the supported names."""
    if name not in HARNESSES:
        raise ValueError('unknown harness ' + repr(name)[:80] + '; supported: ' + ', '.join(NAMES))
    return HARNESSES[name]


def require(name):
    harness(name)
    return name


def artifact(name):
    """Return the module that gets and verifies the release of NAME."""
    return importlib.import_module(harness(name)['artifact'])


def names_text(joiner=' and '):
    return joiner.join(HARNESSES[name]['name'] for name in NAMES)


def resume_text():
    """How to open a discussion again when its workspace did not return."""
    return 'reopen them with ' + ' or '.join(HARNESSES[name]['resume'] for name in reversed(NAMES))


def frozen_versions(manifest):
    """Return {harness: version} of the harnesses in the inputs of one image."""
    return {name: manifest[name]['version'] for name in NAMES if (manifest.get(name) or {}).get('version')}


def recorded_versions(configuration):
    """Return {harness: version} from the NAME_version fields of a recorded VM configuration."""
    return {name: configuration[name + '_version'] for name in NAMES if configuration.get(name + '_version')}


def installed_version(name, output):
    """Return the version in the output of `PROGRAM --version`."""
    fields = output.split()
    version = fields[HARNESSES[name]['version_field']] if fields else ''
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise ValueError('cannot read the ' + HARNESSES[name]['name'] + ' version from ' + repr(output.strip())[:200])
    return version
