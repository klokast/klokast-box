"""The event log of one controller: one syslog-style line per Platform event (kk log).

Each line is TIME HOST SUBJECT: MESSAGE, for example
2026-11-30T16:08:22Z k001-ops k001-vpn-egress: update started
TIME is RFC 3339 UTC. HOST is the controller that recorded the event. SUBJECT is
`platform`, a box or a machine. Each controller records only the work that it runs and
serves only its own file; the MacBook merges the files of all controllers.
See klokast-dev/README.md#events-and-log-files-with-kk-log.
"""
import fcntl
import os
from pathlib import Path
import re
import socket
import sys
import time

# This directory is retained across ops VM replacements and has a retention rule; see
# ansible/ansible.md#log-retention. The writer keeps at most two files of LIMIT bytes.
PATH = Path('/var/lib/klokast/ops-nightly/events.log')
LIMIT = 4 * 1024**2
TEXT_LIMIT = 2000
SUBJECT = re.compile(r'[a-z][a-z0-9-]{0,62}')
STAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')
LINE = re.compile(r'(?P<time>' + STAMP.pattern + r') (?P<host>[a-z][a-z0-9-]{0,62}) (?P<subject>' + SUBJECT.pattern +
                  r'): (?P<text>[^\x00-\x1f\x7f-\x9f]*)')
CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f]+')


def stamp(seconds=None):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(seconds))


def clean(text):
    """Return TEXT on one line, without control characters, within TEXT_LIMIT characters."""
    text = ' '.join(CONTROL.sub(' ', str(text)).split())
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT - 3] + '...'


def record(subject, text):
    """Append one event line. Return the line, or None when it was not written.

    An event is a display aid: a write error never stops the operation. A machine without
    the controller state directory, for example a test host, records nothing.
    """
    if not PATH.parent.is_dir():
        return None
    if not SUBJECT.fullmatch(subject):
        raise ValueError('invalid event subject: ' + repr(subject)[:80])
    line = stamp() + ' ' + socket.gethostname().split('.')[0] + ' ' + subject + ': ' + clean(text)
    try:
        with (PATH.parent / 'events.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if PATH.stat().st_size >= LIMIT:
                    PATH.replace(PATH.with_name(PATH.name + '.1'))
            except FileNotFoundError:
                pass
            descriptor = os.open(PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                os.write(descriptor, (line + '\n').encode())
            finally:
                os.close(descriptor)
    except OSError as error:
        print('event log: cannot record the event in ' + str(PATH) + ': ' + str(error), file=sys.stderr, flush=True)
        return None
    return line


def matches(subject, target):
    """Tell if an event about SUBJECT concerns TARGET: the same name, or a machine of the box TARGET."""
    return target is None or subject == target or subject.startswith(target + '-')


def read(since=None, target=None, lines=None):
    """Return the valid event lines of this controller, oldest first.

    since: only the lines at or after this RFC 3339 time. target: only the events of this box or
    machine. lines: only the last LINES lines. The answer also gives the time at which reading
    started, so a client that follows the log asks again from that time.
    """
    if since is not None and not STAMP.fullmatch(since):
        raise ValueError('since must be an RFC 3339 UTC time such as 2026-11-30T16:08:01Z')
    if target is not None and not SUBJECT.fullmatch(target):
        raise ValueError('invalid target name')
    started = stamp()
    found = []
    for path in (PATH.with_name(PATH.name + '.1'), PATH):
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except FileNotFoundError:
            continue
        for line in text.splitlines():
            match = LINE.fullmatch(line)
            if not match or (since and match['time'] < since) or not matches(match['subject'], target):
                continue
            found.append(line)
    return {'now': started, 'lines': found[-lines:] if lines else found}
