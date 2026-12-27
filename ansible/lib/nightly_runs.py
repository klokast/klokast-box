"""The running nightly runs of this controller, their IDs and their cancel requests.

ops-controller-nightly writes one record for each run kind and box. A running run has an ID,
and each machine update that it will do has a job ID and the state queued, then running.
vm-image-update reads these records: it refuses a request for a machine that a running
run updates now or later, it stops a run or one of its machine updates by its ID, and it
lists the machine updates of the kept runs. See doc/controller.md#nightly-coordinator.
"""
import calendar
import contextlib
import fcntl
import json
from pathlib import Path
import time

STATE = Path('/var/lib/klokast/ops-nightly')
KINDS = ('owner', 'guardian')
# The machine updates that a request must not start a second time.
PENDING = ('queued', 'running')


class Cancelled(Exception):
    """A cancel request stops a machine update before it changes its machine."""


def record_name(kind, box):
    """Each run kind and box keeps one latest record."""
    return kind + '-' + box + '.json'


def status(kind, box, state=None):
    """Read the latest run record of one kind and box without taking the run lock."""
    state = STATE if state is None else state
    try:
        value = json.loads((state / record_name(kind, box)).read_text())
    except FileNotFoundError:
        return {'state': 'none'}
    if value.get('state') == 'running':
        try:
            alive = b'ops-controller-nightly' in Path('/proc/' + str(int(value['pid'])) + '/cmdline').read_bytes()
        except (OSError, KeyError, TypeError, ValueError):
            alive = False
        if not alive:
            value = dict(value, state='interrupted', error='the run stopped before it recorded a result; inspect the run log')
            # The machine updates that the run was doing or would do have no end either.
            value['machines'] = [dict(m, state='interrupted') if isinstance(m, dict) and m.get('state') in PENDING else m
                                 for m in value.get('machines') or []]
    return value


def running(state=None):
    """Return the records of the nightly runs of this controller that run now."""
    state = STATE if state is None else state
    runs = []
    for path in sorted(state.glob('*-*.json')):
        kind, _, box = path.stem.partition('-')
        if kind in KINDS and box:
            record = status(kind, box, state)
            if record.get('state') == 'running':
                runs.append(record)
    return runs


def seconds(value):
    """Return the epoch seconds of a run record time such as 2026-11-29T19:00:01Z, or None."""
    try:
        return calendar.timegm(time.strptime(value, '%Y-%m-%dT%H:%M:%SZ'))
    except (TypeError, ValueError):
        return None


def machine_updates(state=None):
    """Return each machine update of the kept run records of this controller (kk update --list).

    The coordinator keeps the record of each of its last runs next to the run log. A run that
    runs now, or that stopped before it recorded a result, has only its latest record.
    """
    state = STATE if state is None else state
    runs = {}
    # The kept records (20...Z-KIND-BOX.json) sort before the latest records (KIND-BOX.json), which replace them.
    for path in sorted(state.glob('*-*.json')):
        kind, _, box = path.stem.partition('-')
        try:
            # status() marks a running record whose process ended as interrupted.
            record = status(kind, box, state) if kind in KINDS and box else json.loads(path.read_text())
        except ValueError as error:
            raise ValueError(str(path) + ': ' + str(error)) from None
        runs[record.get('id') or path.name] = record
    rows = []
    for run in runs.values():
        for entry in run.get('machines') or []:
            if not isinstance(entry, dict) or not entry.get('job'):
                continue
            ended = {'finished_at': seconds(entry.get('finished'))} if seconds(entry.get('finished')) else {}
            started = {'created_at': seconds(entry.get('started'))} if seconds(entry.get('started')) else {}
            rows.append(dict(target=str(entry.get('target')), operation=entry['job'], state=str(entry.get('state')),
                             by='plan' if run.get('plan') else 'nightly', run_started=seconds(run.get('started')),
                             detail=str(entry.get('error') or entry.get('reason') or '')[:500], **started, **ended))
    return rows


def pending(target, state=None):
    """Return the running run and its machine entry that update TARGET now or later, or None."""
    state = STATE if state is None else state
    for record in running(state):
        for entry in record.get('machines') or []:
            if isinstance(entry, dict) and entry.get('target') == target and entry.get('state') in PENDING:
                return record, entry
    return None


def describe(record, entry):
    """Name the machine update ENTRY of the running run RECORD, and how to cancel it or the run."""
    work = 'updates ' + entry['target'] + ' now' if entry['state'] == 'running' else 'will update ' + entry['target']
    # Each cancel command names its ID once.
    return ('the nightly ' + str(record.get('kind')) + ' run of ' + str(record.get('box')) +
            ', which started at ' + str(record.get('started')) + ', ' + work +
            '. Cancel this update with `kk update --cancel ' + str(entry.get('job')) +
            '`. Cancel the whole nightly run with `kk update --cancel ' + str(record.get('id')) + '`')


@contextlib.contextmanager
def cancel_lock(state=None):
    """Serialize a cancel request with the last check before a machine update changes its machine."""
    state = STATE if state is None else state
    with (state / 'cancel.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def marker(identifier, state=None):
    """The file that requests the stop of the run or the machine update IDENTIFIER; the run deletes it at its end."""
    state = STATE if state is None else state
    return state / ('cancel-' + identifier)


def cancel(identifier, state=None):
    """Request the stop of the running run IDENTIFIER, or of its machine update IDENTIFIER.

    Return the run record and the machine entry, or None when no running run of this
    controller has this ID. The run checks the request before each machine update and
    just before the first change of a machine. A machine update that already changes its
    machine runs to its end: a cancel of that update refuses, and a cancel of the run
    stops the run after it.
    """
    state = STATE if state is None else state
    with cancel_lock(state):
        for record in running(state):
            entry = next((e for e in record.get('machines') or [] if isinstance(e, dict) and e.get('job') == identifier), None)
            if record.get('id') != identifier and entry is None:
                continue
            if entry is not None:
                target = str(entry.get('target'))
                if entry.get('state') not in PENDING:
                    raise RuntimeError('job ' + identifier + ' of ' + target + ' is ' + str(entry.get('state')) + '; nothing to cancel')
                if entry.get('changing'):
                    raise RuntimeError('job ' + identifier + ' already changes ' + target + ' and cannot stop safely; '
                                       'follow it with `kk log -f ' + target + '`')
            marker(identifier, state).touch()
            return record, entry
    return None


def cancelled(run, job, state=None):
    """Return why the machine update JOB of the run RUN must stop, or None."""
    state = STATE if state is None else state
    if job and marker(job, state).exists():
        return 'job ' + job + ' was cancelled on request'
    if run and marker(run, state).exists():
        return 'the nightly run ' + run + ' was cancelled on request'
    return None
