#!/usr/bin/env python3
"""Shared paths and bounded command execution of local image preparation."""

import datetime as dt
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import tempfile
from platform_updates import UpdateError, canonical, unique_object
import platform_source

REPO = Path(__file__).resolve().parents[2]
STATE = Path("/var/lib/klokast/updates/discovery")
# The controller root is a RAM overlay (OPS-1), too small for image inputs. The
# cache is on the retained data volume; a later build reuses a package only after
# native APK checks it against its signed index (vm_template_inputs).
CACHE = STATE / "cache"
GUARD = Path("/usr/local/sbin/klokast-controller-guard")
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

def now():
    return dt.datetime.now(dt.timezone.utc)


def load(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 64 * 1024 * 1024:
        raise UpdateError("evidence file is absent, unsafe, or too large: " + str(path))
    return json.loads(path.read_text(), object_pairs_hook=unique_object)


def optional(path):
    return load(path) if path.exists() else None


def write(path, value):
    # State paths are fixed and live outside both Git repositories.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".update-", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(canonical(value) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        temporary.replace(path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def command(argv, *, timeout=120, log=None):
    environment = os.environ.copy()
    environment['ANSIBLE_CONFIG'] = str(REPO / 'ansible/ansible.cfg')
    try:
        # Each bounded child has its own group. A timeout also stops its SSH
        # and Ansible children instead of leaving an abandoned scan running.
        with subprocess.Popen([str(v) for v in argv], stdin=subprocess.DEVNULL,
                              stdout=log or subprocess.PIPE, stderr=log or subprocess.PIPE,
                              text=True, start_new_session=True, env=environment) as process:
            try:
                stdout, _stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                raise UpdateError("bounded inspection command timed out")
            if process.returncode:
                raise UpdateError(failure(argv, process.returncode, log))
            return stdout or ""
    except OSError as error:
        raise UpdateError("required controller tool is unavailable") from error


def message_value(lines, index):
    """Return the msg value at lines[index]; the Ansible YAML output wraps it on more-indented lines."""
    line = lines[index]
    indent = len(line) - len(line.lstrip())
    parts = [line.split('msg:', 1)[1].strip()]
    for following in lines[index + 1:]:
        if not following.strip() or len(following) - len(following.lstrip()) <= indent:
            break
        parts.append(following.strip())
    if parts[0] in ('|', '|-', '>', '>-'):
        parts = parts[1:]
    text = ' '.join(parts)
    if len(text) > 1 and text[0] == text[-1] and text[0] in '\'"':
        text = text[1:-1].replace("''", "'") if text[0] == "'" else text[1:-1]
    return text


def failure(argv, code, log):
    """Name the failed step, its remote cause when the log shows one, and the log."""
    name = Path(str(argv[0])).name
    if argv[0] == 'ansible-playbook':
        name += ' ' + next((Path(str(v)).name for v in argv if str(v).endswith('.yml')), '')
    message = name + " failed with exit status " + str(code)
    path = getattr(log, 'name', None)
    if not path:
        return message
    log.flush()
    try:
        with open(path, errors='replace') as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 256 * 1024))
            lines = stream.read().splitlines()
    except OSError:
        lines = []
    causes = [m.group(1) for m in map(re.compile(r'^\s*(?:\w+Error|\w+Exception): (.+)$').match, lines) if m]
    msgs = [message_value(lines, index) for index, line in enumerate(lines) if line.lstrip().startswith('msg:')]
    # A guest error can have 1000 characters; keep it whole after its prefix.
    cause = ''.join(c if c.isprintable() else '?' for c in (causes or msgs or [''])[-1][:1500])
    return message + (": " + cause if cause else "") + "; full log on the controller: " + path


def require_controller():
    """Require a declared controller as smith. Each box operation checks its own scope; see doc/architecture.md#controller."""
    if os.geteuid() == 0 or __import__("pwd").getpwuid(os.geteuid()).pw_name != "smith":
        raise UpdateError("run platform-update as smith on a declared controller")
    try:
        return platform_source.require_controller()
    except platform_source.SourceError as error:
        raise UpdateError(str(error)) from None


