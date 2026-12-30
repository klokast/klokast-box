"""kk log: show, follow and save the Platform event log; review, expire, view and download the log files.

usage:
  kk log [TARGET] [-n LINES]           show the last events of all boxes, or of one box or machine
  kk log -f [TARGET] [-n LINES]        show the last events, then follow the new ones until Ctrl-C
  kk log --all [TARGET] [--to DIR]     save all events in one file on the MacBook
  kk log files [MACHINE] [--expired]   report the log files of all machines, or list those of one machine
  kk log clean [--apply]               show the expired log files, or delete them
  kk log view MACHINE PATH             read one log file in vi
  kk log get MACHINE PATH [--to DIR]   download one log file

Each controller records the events of the work that it runs and serves only its own event log.
This client merges the event logs of all controllers in time order. Each line has the syslog form
TIME HOST SUBJECT: MESSAGE, with an RFC 3339 UTC time.
Each controller reports and expires its own files and those of the dom0 and the other VMs of
the boxes that it owns. The controllers apply the checked-in retention policy;
see ansible/ansible.md#log-retention and doc/architecture.md#controller.
"""
import argparse
import os
from pathlib import Path
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import time

import air
import platform_client as client

TOOL = client.REMOTE_REPO + '/ansible/bin/platform-logs'
JOURNAL = '/var/lib/klokast/operations-journal'
SCAN_SECONDS = 1900
FETCH_SECONDS = 600
EVENT_SECONDS = 120
SHOWN = 50
FOLLOW_SHOWN = 10
# After this time without a new event, kk prints a line, so a quiet terminal does not look stalled.
QUIET_SECONDS = 300
STAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')
NAME = r'[a-z][a-z0-9-]{0,62}'
# A line that does not have this form, or that has a control character, is not printed.
LINE = re.compile(STAMP.pattern + ' ' + NAME + ' ' + NAME + r': [^\x00-\x1f\x7f-\x9f]*')
TEXT = re.compile(r'[^\x00-\x1f\x7f-\x9f]{1,2000}')
FILE_ACTIONS = ('files', 'clean', 'view', 'get')


def size(value):
    for unit in ('B', 'KiB', 'MiB', 'GiB'):
        if value < 1024 or unit == 'GiB': return ('%d %s' if unit == 'B' else '%.1f %s') % (value, unit)
        value /= 1024


def controllers(instance):
    """Return the reachable declared controllers and the errors."""
    boxes, errors = [], []
    for box in client.declared_controllers(instance):
        try:
            state = client.remote('smith', box + '-ops', ['/usr/local/sbin/klokast-controller-guard', '--status', '--json'])
        except (RuntimeError, subprocess.SubprocessError) as error:
            errors.append(box + '-ops is unreachable: ' + str(error)[-300:]); continue
        if state.get('configured') is not True or state.get('hostname') != box + '-ops':
            errors.append(box + '-ops is not a configured controller: ' + str(state.get('error', ''))[-300:]); continue
        boxes.append(box)
    return boxes, errors


def collect(instance, action, extra=()):
    """Run one platform-logs action on each controller: its own logs and those of the boxes that it owns."""
    boxes, errors = controllers(instance)
    owners = client.authority(instance)['owners']
    machines, logs = [], []
    calls = [(box, 'local') for box in boxes] + [(box, 'platform') for box in boxes]
    for box in sorted(set(owners.values()) - set(boxes)):
        errors.append(box + '-ops does not answer, so the logs of the boxes that it owns are not shown')
    for box, scope in calls:
        try:
            value = client.remote('smith', box + '-ops', [TOOL, action, '--scope', scope, *extra], timeout=SCAN_SECONDS)
            machines += value['machines']; logs.append(box + '-ops:' + value['log'])
        except (RuntimeError, subprocess.SubprocessError, KeyError, TypeError) as error:
            errors.append(box + '-ops ' + scope + ' scope failed: ' + str(error)[-300:])
    return sorted(machines, key=lambda m: m['machine']), errors, logs


def report(instance):
    """Print the log situation of the Platform. Return 1 when an item needs attention."""
    print('---------------------- kk log files ----------------------', flush=True)
    machines, errors, logs = collect(instance, 'scan')
    platform_owner = client.authority(instance)['platform_owner']
    attention = len(errors)
    client.section('Machines')
    rows = [('MACHINE', 'STATE', 'FILES', 'SIZE', 'EXPIRED', 'UNREGISTERED', 'LARGE')]
    for value in machines:
        totals = value.get('totals')
        if value['state'] not in ('reachable', 'stopped'): attention += 1
        if not totals:
            rows.append((value['machine'], value['state'], '-', '-', '-', '-', value.get('error', '')))
            continue
        attention += bool(totals['unregistered'] or totals['large'])
        rows.append((value['machine'], value['state'], str(totals['files']), size(totals['bytes']),
                     '%d (%s)' % (totals['expire'], size(totals['expire_bytes'])),
                     str(totals['unregistered']), str(totals['large'])))
    client.table(rows)
    client.section('Largest groups')
    groups = sorted(((v['machine'], r) for v in machines for r in v.get('roots', [])), key=lambda g: -g[1]['files'])
    rows = [('MACHINE', 'ROOT', 'RULE', 'FILES', 'SIZE', 'EXPIRED', 'OLDEST')]
    for machine, value in groups[:15]:
        rows.append((machine, value['root'], value['rule'], str(value['files']), size(value['bytes']),
                     str(value['expire']), client.utc(value['oldest'])))
    client.table(rows)
    client.section('Operations journal')
    rows = [('CONTROLLER', 'ROLE', 'CASES', 'FORUM', 'SIZE', 'OLDEST', 'NEWEST', 'OTHER FILES')]
    for value in machines:
        groups = {g['rule']: g for g in value.get('roots', []) if g['root'] == JOURNAL}
        if not groups: continue
        entries = groups.get('audit', {'children': {}, 'bytes': 0, 'oldest': None, 'newest': None})
        other = groups.get('age', {'files': 0, 'expire': 0, 'bytes': 0})
        rows.append((value['machine'], 'platform owner' if value['machine'] == platform_owner + '-ops' else 'controller',
                     str(entries.get('children', {}).get('cases', 0)), str(entries.get('children', {}).get('forum', 0)),
                     size(entries['bytes']), client.utc(entries['oldest']), client.utc(entries['newest']),
                     '%d (%s), %d expired' % (other['files'], size(other['bytes']), other['expire'])))
    if len(rows) > 1: client.table(rows)
    else: client.bullet('No journal entry found.')
    client.bullet('CASES and FORUM count entries; no rule deletes them. Other files expire after 14 days.')
    client.section('Attention')
    for error in errors: client.bullet(error)
    for value in machines:
        for row in value.get('unregistered', []):
            client.bullet('%s: unregistered %s (%s); add a rule or stop its producer' % (value['machine'], row['path'], size(row['bytes'])))
        large = value.get('large', [])
        if len(large) > 3:
            client.bullet('%s: %d large files (%s); see `kk log files %s`' % (
                value['machine'], value['totals']['large'], size(sum(r['bytes'] for r in large)), value['machine']))
            continue
        for row in large:
            client.bullet('%s: large %s (%s)' % (value['machine'], row['path'], size(row['bytes'])))
    if not attention: client.bullet('Nothing.')
    client.section('Help')
    client.bullet('`kk log files MACHINE` to list the files of one machine')
    client.bullet('`kk log clean` to show the expired files; `kk log clean --apply` to delete them')
    client.bullet('`kk log view MACHINE PATH` to read one file in vi; `kk log get MACHINE PATH` to download it')
    client.bullet('The nightly run applies the same policy on each controller.')
    for log in logs: client.bullet('Run log: `' + log + '`')
    client.section('Summary')
    client.bullet('No problem found.' if not attention else '%d item(s) need attention; see above.' % attention)
    client.report_footer()
    return 1 if attention else 0


def route(instance, machine):
    """Return the controller box and the scope that own MACHINE: a controller keeps its own logs, the owner the others."""
    if machine.endswith('-ops'):
        box = machine[:-4]
        if box not in client.declared_controllers(instance): raise ValueError(machine + ' is not a declared controller')
        return box, 'local'
    return client.authority(instance)['owners'][client.machine_box(instance, machine)], 'platform'


def listing(instance, machine, expired):
    box, scope = route(instance, machine)
    value = client.remote('smith', box + '-ops', [TOOL, 'scan', '--scope', scope, '--machine', machine, '--files'],
                          timeout=SCAN_SECONDS)['machines'][0]
    if 'files' not in value: raise RuntimeError(machine + ' is ' + value['state'] + ' ' + value.get('error', ''))
    rows = [('MODIFIED', 'SIZE', 'RULE', 'STATE', 'PATH')]
    for row in sorted(value['files'], key=lambda r: (r['mtime'], r['path'])):
        if expired and row['state'] == 'keep': continue
        rows.append((client.utc(row['mtime']), size(row['bytes']), str(row['rule'] or '-'),
                     row['state'] + (' large' if row['large'] else ''), row['path']))
    client.table(rows)
    print('%d file(s); policy: %d days, newest %d runs kept' % (len(rows) - 1, value['days'], value['runs']))
    return 0


def clean(instance, apply):
    machines, errors, logs = collect(instance, 'clean', ['--apply'] if apply else [])
    rows = [('MACHINE', 'STATE', 'EXPIRED', 'SIZE', 'DELETED', 'SESSIONS', 'OLD PROMPTS', 'ERRORS')]
    for value in machines:
        totals, deleted = value.get('totals'), value.get('deleted', {})
        rows.append((value['machine'], value['state'], str(totals['expire']) if totals else '-',
                     size(totals['expire_bytes']) if totals else '-', str(deleted.get('files', 0)),
                     str(deleted.get('sessions', 0)), str(totals.get('expire_prompts', 0)) if totals else '-',
                     str(len(value.get('errors', []))) if totals else value.get('error', '')))
        errors += [value['machine'] + ': ' + e for e in value.get('errors', [])]
    client.table(rows)
    for error in errors: client.bullet(error)
    for log in logs: client.bullet('Run log: `' + log + '`')
    if not apply: print('\nNothing was deleted. Run `kk log clean --apply` to delete the expired files.')
    return 1 if errors else 0


def require_macbook():
    # Log contents are Platform private state; they must not reach a runner.
    if platform.system() != 'Darwin': raise RuntimeError('view and get run only on the operator MacBook')


def fetch(instance, machine, path, destination):
    """Copy one listed file from its controller into destination, which must not exist."""
    require_macbook()
    box, _ = route(instance, machine)
    with destination.open('xb') as stream:
        os.chmod(destination, 0o600)
        result = subprocess.run([*air.SSH, 'smith@' + box + '-ops', shlex.join([TOOL, 'fetch', '--machine', machine, '--path', path])],
                                stdout=stream, stderr=subprocess.PIPE, timeout=FETCH_SECONDS)
    if result.returncode:
        destination.unlink()
        raise RuntimeError(result.stderr.decode(errors='replace').strip()[-1500:] or 'the copy failed')


def view(instance, machine, path):
    require_macbook()
    with tempfile.TemporaryDirectory(prefix='kk-logs.') as directory:
        local = Path(directory) / Path(path).name
        fetch(instance, machine, path, local)
        return subprocess.run(['vi', '-R', str(local)]).returncode


def get(instance, machine, path, directory):
    require_macbook()
    target = Path(directory).expanduser() / machine
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    local = target / Path(path).name
    if local.exists(): raise RuntimeError(str(local) + ' exists; move it or use --to DIRECTORY')
    fetch(instance, machine, path, local)
    print(str(local))
    return 0


def task_row(row):
    """Tell if ROW is a valid stage and task of a running job."""
    return (isinstance(row, dict) and set(row) == {'subject', 'stage', 'task', 'stage_seconds', 'task_seconds'} and
            isinstance(row['subject'], str) and re.fullmatch(NAME, row['subject']) is not None and
            all(isinstance(row[k], str) and TEXT.fullmatch(row[k]) for k in ('stage', 'task')) and
            all(type(row[k]) is int and row[k] >= 0 for k in ('stage_seconds', 'task_seconds')))


def events(box, target=None, since=None, lines=None):
    """Read the event log of BOX-ops.

    Return the time at which the controller started to read, the valid lines, and the valid
    stages and tasks of its running jobs. A controller checkout without tasks gives none.
    """
    argv = [TOOL, 'events', *(['--target', target] if target else []), *(['--since', since] if since else []),
            *(['--lines', str(lines)] if lines else [])]
    value = client.remote('smith', box + '-ops', argv, timeout=EVENT_SECONDS)
    if not isinstance(value, dict) or not isinstance(value.get('lines'), list) or not STAMP.fullmatch(str(value.get('now'))):
        raise RuntimeError(box + '-ops returned an invalid event log')
    tasks = value.get('tasks') if isinstance(value.get('tasks'), list) else []
    return (value['now'], [line for line in value['lines'] if isinstance(line, str) and LINE.fullmatch(line)],
            [row for row in tasks if task_row(row)])


def merged(lines):
    """Sort the lines of several controllers by time. Lines with the same time keep the order of their log."""
    return sorted(lines, key=lambda line: line[:20])


class Feed:
    """Read the new events of each controller since the previous read (kk log -f, kk update --all).

    Each read asks a controller for the lines from the time at which its previous read started,
    and drops the lines of that second that were printed already. While a job runs a playbook,
    kk prints its current task; see show_task. When no job runs a playbook and no new event
    comes for QUIET_SECONDS, kk prints a line that names the controllers that answer.
    """
    def __init__(self, instance, target=None, since=None, lines=None, seen=None):
        self.boxes = client.declared_controllers(instance)
        # With SINCE, the first read shows all events from that time.
        self.target, self.lines = target, None if since else lines
        self.since = dict.fromkeys(self.boxes, since)
        self.seen = {box: set((seen or {}).get(box, ())) for box in self.boxes}
        self.silent = {}
        # The running jobs of each controller, and the last task line of each job.
        self.tasks, self.told = {}, {}
        self.first = True
        self.event = self.shown = time.monotonic()

    def poll(self):
        """Return the new lines of all controllers in time order. Tell when a controller stops or starts to answer."""
        found, answered = [], []
        for box in self.boxes:
            since = self.since[box]
            try:
                now, got, self.tasks[box] = events(box, self.target, since, None if since else self.lines)
            except (RuntimeError, subprocess.SubprocessError) as error:
                self.tasks.pop(box, None)
                if box not in self.silent:
                    self.silent[box] = time.monotonic()
                    client.say(box + '-ops does not answer; a dom0 update can reboot it. Retrying. Cause: ' + str(error)[-300:])
                continue
            answered.append(box)
            found += [line for line in got if line not in self.seen[box]]
            self.since[box] = now
            self.seen[box] = {line for line in got if line[:20] >= now}
        for box in answered:
            if self.silent.pop(box, None) is not None: client.say(box + '-ops answers again.')
        found = merged(found)
        # The first read shows only the last lines of all controllers together.
        if self.first and self.lines: found = found[-self.lines:]
        self.first = False
        return found

    def show(self):
        found = self.poll()
        for line in found: print(line, flush=True)
        now = time.monotonic()
        if found: self.event = self.shown = now
        jobs = [job for box in self.boxes for job in self.tasks.get(box, [])]
        for job in jobs: self.show_task(job, now)
        self.told = {job['subject']: self.told[job['subject']] for job in jobs if job['subject'] in self.told}
        answering = [box + '-ops' for box in self.boxes if box not in self.silent]
        # A controller that does not answer has its own line. The task lines of a running job replace this line.
        if answering and not jobs and now - self.shown >= QUIET_SECONDS:
            client.say('no new event for %d min; %s answer%s. Waiting.' % (
                (now - self.event) // 60, ', '.join(answering), 's' if len(answering) == 1 else ''))
            self.shown = now

    def show_task(self, job, now):
        """Print the stage and task of a running job when they changed, at most once each TASK_SECONDS.

        When they did not change for QUIET_SECONDS, print them again with the time in the stage and in the task.
        """
        current, last = (job['stage'], job['task']), self.told.get(job['subject'])
        if last is None or (last[0] != current and now - last[1] >= client.TASK_SECONDS): times = None
        elif last[0] == current and now - last[1] >= QUIET_SECONDS: times = (job['stage_seconds'], job['task_seconds'])
        else: return
        stage = job['stage'][:1].upper() + job['stage'][1:]
        client.say(client.progress_line(job['subject'], stage, job['task'], times))
        self.told[job['subject']] = (current, now)
        self.event = self.shown = now

    def lost(self, seconds):
        """Return the controllers that did not answer for SECONDS."""
        return sorted(box for box, since in self.silent.items() if time.monotonic() - since >= seconds)


def target_name(instance, target):
    """Check that TARGET is a declared box or a machine of a declared box."""
    if target is None or target in client.declared_boxes(instance): return target
    box = client.machine_box(instance, target)
    if target[len(box) + 1:] not in ('dom0',) + client.ROLES:
        raise ValueError(target[:63] + ' is not a declared box or a BOX-ROLE machine. ' + client.LIST_HINT)
    return target


def show(instance, target, lines):
    """Print the last LINES events. Return 1 when a controller did not answer."""
    found, errors = [], []
    for box in client.declared_controllers(instance):
        try: found += events(box, target, lines=lines)[1]
        except (RuntimeError, subprocess.SubprocessError) as error:
            errors.append(box + '-ops does not answer, so its events are not shown: ' + str(error)[-300:])
    for line in merged(found)[-lines:]: print(line, flush=True)
    for error in errors: client.say(error, stream=sys.stderr)
    return 1 if errors else 0


def follow(instance, target, lines):
    """Print the last LINES events, then the new events of all controllers until Ctrl-C, like tail -f."""
    feed = Feed(instance, target, lines=lines)
    try:
        while True:
            feed.show()
            time.sleep(client.POLL_SECONDS)
    except KeyboardInterrupt:
        print(flush=True)
        return 130


def save_all(instance, target, directory):
    """Write all events of all controllers in time order to a new file on the MacBook. Return 1 when one is missing."""
    require_macbook()
    found, errors = [], []
    for box in client.declared_controllers(instance):
        try: found += events(box, target)[1]
        except (RuntimeError, subprocess.SubprocessError) as error:
            errors.append(box + '-ops does not answer, so the file has no event of it: ' + str(error)[-300:])
    folder = Path(directory).expanduser()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    local = folder / ('klokast-events-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + ('-' + target if target else '') + '.log')
    with local.open('x') as stream:
        os.chmod(local, 0o600)
        stream.writelines(line + '\n' for line in merged(found))
    for error in errors: client.say(error, stream=sys.stderr)
    print('%s (%d events)' % (local, len(found)), flush=True)
    return 1 if errors else 0


def file_main(instance, argv):
    """kk log files, clean, view and get: the log files of the machines."""
    parser = argparse.ArgumentParser(prog='kk log', description='Review, expire, view and download the log files of the machines.')
    sub = parser.add_subparsers(dest='action', required=True)
    s = sub.add_parser('files', help='report the log files of all machines, or list the files of MACHINE')
    s.add_argument('machine', nargs='?', metavar='MACHINE')
    s.add_argument('--expired', action='store_true', help='with MACHINE: only expired and unregistered files')
    s = sub.add_parser('clean', help='show the expired files, or delete them with --apply')
    s.add_argument('--apply', action='store_true')
    for name, text in (('view', 'read one file in vi'), ('get', 'download one file')):
        s = sub.add_parser(name, help=text); s.add_argument('machine', metavar='MACHINE'); s.add_argument('path', metavar='PATH')
        if name == 'get': s.add_argument('--to', default='~/Downloads/klokast-logs', metavar='DIRECTORY')
    args = parser.parse_args(argv)
    machine = getattr(args, 'machine', None)
    if machine is not None and not re.fullmatch(NAME, machine): raise ValueError('invalid machine name')
    if args.action == 'files':
        if machine is None:
            if args.expired: raise ValueError('--expired needs a MACHINE')
            return report(instance)
        return listing(instance, machine, args.expired)
    if args.action == 'clean': return clean(instance, args.apply)
    if args.action == 'view': return view(instance, args.machine, args.path)
    return get(instance, args.machine, args.path, args.to)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    base = argparse.ArgumentParser(add_help=False)
    base.add_argument('--instance', default=os.environ.get('KLOKAST_INSTANCE', ''))
    known, rest = base.parse_known_args(argv)
    parser = argparse.ArgumentParser(prog='kk log', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('target', nargs='?', metavar='TARGET', help='a box, for example k002, or a machine, for example k002-dom0')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('-f', '--follow', action='store_true', help='then print the new events until Ctrl-C')
    mode.add_argument('--all', action='store_true', help='save all events in one file on the MacBook')
    parser.add_argument('-n', '--lines', type=int, metavar='LINES', help='the number of last events to show: %d by default, %d with -f' % (SHOWN, FOLLOW_SHOWN))
    parser.add_argument('--to', metavar='DIRECTORY', help='with --all: the directory of the file; ~/Downloads/klokast-logs by default')
    try:
        if rest[:1] and rest[0] in FILE_ACTIONS: return file_main(known.instance, rest)
        args = parser.parse_args(rest)
        if args.lines is not None and (args.all or not 1 <= args.lines <= 100000):
            parser.error('-n takes a number from 1 through 100000, and --all saves all events')
        if args.to is not None and not args.all: parser.error('--to needs --all')
        target = target_name(known.instance, args.target)
        if args.all: return save_all(known.instance, target, args.to or '~/Downloads/klokast-logs')
        if args.follow: return follow(known.instance, target, args.lines or FOLLOW_SHOWN)
        return show(known.instance, target, args.lines or SHOWN)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        print('kk log: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__': raise SystemExit(main())
