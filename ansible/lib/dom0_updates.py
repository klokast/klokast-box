"""Active-peer coordination of diskless updates, with explicit recovery."""
import calendar
import contextlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time

import air_maintenance
import infrastructure_images
import machine_status
import ops_replacement_inputs
import platform_resource_runtime
import platform_source
import update_history
from platform_maintenance import progress
from platform_update_runtime import REPO, command, load, write
from platform_updates import UpdateError
import vm_lifecycle_roles as vm_roles
from vm_lifecycle_roles import PROFILES

STATE = Path('/var/lib/klokast/updates/discovery/dom0-operations')
# A reboot normally completes in a few minutes; a host that does not answer
# within this bound needs console inspection.
VERIFY_SECONDS = 1200
# The bound for the declared guests to start and connect to Tailscale after
# the host answers.
GUEST_SECONDS = 900
# The base VMs that the dom0 acceptance needs; see doc/dom0-updates.md#guest-restart-and-acceptance.
# Each other VM is reported by name and does not stop the update.
BASE_GUESTS = ('router', 'ops', 'vpn-egress')
# The trial guard of a candidate restarts the host with its accepted generation
# TRIAL_SECONDS after the guard starts, unless the acceptance stops it
# (TRIAL_SECONDS in roles/dom0-update/files/dom0_update.py). The job waits that
# long, and for the boot of the accepted generation, before it gives up.
# See doc/dom0-updates.md#trial-guard.
TRIAL_RETURN_SECONDS = 3600 + 600


def busy(value):
    """Describe in words why the runner cannot stop now."""
    causes = []
    if value.get('available') is not True:
        causes.append('the workspace is unavailable')
    # The final runner check detaches clients; only a runner image older than that waits for them.
    if value.get('attached') and not value.get('busy_work') and not value.get('reason'):
        causes.append('%d attached tmux client(s)' % value['attached'])
    if value.get('busy_work'):
        causes.append('running work: ' + '; '.join(str(v) for v in value['busy_work'][:5]))
    if value.get('reason'):
        causes.append(str(value['reason']))
    if value.get('readiness_errors'):
        causes.append('; '.join(str(v) for v in value['readiness_errors'][:5]))
    if value.get('reservation'):
        causes.append(air_maintenance.closed_by(value['reservation']) + ' is not finished')
    return ', '.join(causes) or 'the activity check did not report an idle runner'


def declared_runners(view, box):
    """The names of the runners of BOX, which its host reboot stops."""
    return [box + '-' + role for role in vm_roles.runner_roles(view['instance'].get('airunners', []), box)]


def close_runners(runners, operation):
    """Save the workspace of each runner and close it to new sessions; leave none closed when one refuses."""
    closed = []
    try:
        for runner in runners:
            progress('saving the ' + runner + ' workspace and closing it to new sessions')
            air_maintenance.before_stop(runner, operation, 'dom0')
            closed.append(runner)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        open_runners(closed, operation)
        raise


def open_runners(runners, operation):
    for runner in runners:
        progress('opening ' + runner)
        air_maintenance.release(runner, operation)


def preflight(box, *, operation=None, view=None):
    """Check the runners that the host reboot stops. Runners of other boxes keep working."""
    view = view or platform_source.snapshot()
    if box not in view['instance']['boxes']:
        raise RuntimeError('dom0 update requires a declared box')
    for runner in declared_runners(view, box):
        value = air_maintenance.remote(runner, 'image-idle')
        reservation = value.get('reservation')
        own = reservation and operation and reservation.get('operation') == operation
        if (value.get('idle') is not True or value.get('available') is not True or
                (reservation and not own)):
            raise RuntimeError('an agent session or other work is open on ' + runner + ', which the ' + box +
                               '-dom0 reboot stops: ' + busy(value) + '. Close it, then run the command again.')
    return {'state': 'ready', 'box': box}


# Causes that a boot in progress explains: no SSH answer yet, the old boot
# before the reboot worker stops it, the transaction locks that the reboot
# worker holds while it stops the guests, or Tailscale that has not started.
# The host gives every other refusal again on each try of the same boot.
BOOTING = ('exit status 4', 'UNREACHABLE', 'could not be sent to remote host', 'timed out',
           'dom0 has not rebooted', ' operation holds ',
           'dom0 Tailscale identity is unavailable', 'dom0 update command failed: tailscale')


def booting(error):
    """Return True when a later verification of the same boot can pass."""
    if not isinstance(error, (UpdateError, RuntimeError)):
        return True  # A controller-side failure says nothing about the host.
    return any(cause in str(error) for cause in BOOTING)


def unreachable(error):
    """Shorten the usual verification failure; keep other causes."""
    text = str(error)
    if 'exit status 4' in text or 'UNREACHABLE' in text or 'could not be sent to remote host' in text:
        return 'no SSH answer through Tailscale'
    return text[-300:]


def authority(box):
    """Require the guardian of BOX: a dom0 update reboots the whole box, its own controller included."""
    view = platform_source.snapshot()
    try:
        platform_source.require_guardian(view, box)
    except platform_source.SourceError as error:
        raise RuntimeError('dom0 update refused: ' + str(error)) from None
    return view


def ended(operation):
    """Tell if the host transaction of OPERATION was rolled back or aborted.

    The EFI recovery and the dom0 journal of the operation keep the evidence of
    that transaction, so a new request needs a new operation."""
    path = STATE / operation / 'abort-result.json'
    return path.is_file() and load(path).get('state') in ('rolled-back', 'aborted')


def step(box, operation, action, directory, image=None, sha512=None, guests=(), commit=None):
    authority(box)
    result_file = directory / (action + '-result.json')
    arguments = directory / (action + '-args.json')
    write(arguments, {'dom0_update_box': box, 'dom0_update_operation': operation,
          'dom0_update_action': action, 'dom0_update_image': image or '', 'dom0_update_sha512': sha512 or '', 'dom0_update_commit': commit or '',
          'dom0_update_guests': list(guests), 'dom0_update_result_file': str(result_file),
          'dom0_update_trigger': update_history.trigger()})
    with (directory / (action + '.log')).open('a') as log:
        command(['ansible-playbook', '-vv', '-i', REPO / 'ansible/execution-inventory/hosts',
                 REPO / 'ansible/playbooks/74-dom0-update.yml', '--limit', box + '-dom0',
                 '-e', '@' + str(arguments)], timeout=300, log=log)
    return {'state': 'started'} if action == 'reboot' else load(result_file)


def selected_image(box, image):
    # Public build evidence stays on its owning controller. Only a small
    # public selection receipt crosses this link; the bundle remains on dom0.
    script = '''set -eu
cd /home/smith/src/klokast/klokast-box
python3 - "$1" "$2" <<'PY'
import json,re,sys
from pathlib import Path
box,image=sys.argv[1:]
if not re.fullmatch('[0-9a-f]{24}',image):raise SystemExit('invalid dom0 image ID')
root=Path('/var/lib/klokast/updates/discovery/dom0-builds')/image
value=json.loads((root/'build-result.json').read_text())
if value.get('box')!=box or value.get('state')!='bundle-built':raise SystemExit('dom0 build is incomplete or belongs to another box')
print(json.dumps(value))
PY
'''
    result = subprocess.run(['tailscale', 'ssh', 'smith@' + box + '-ops', 'sh', '-s', '--', box, image],
                            input=script, text=True, capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError('cannot read the selected same-box dom0 build: ' + result.stderr[-500:])
    return json.loads(result.stdout)


def health(box, directory, label):
    with (directory / (label + '-health.log')).open('a') as log:
        command([REPO / 'ansible/bin/platform-check', '--box', box, '--target', 'dom0'], timeout=360, log=log)


def connected():
    """Name the Tailscale machines that are connected to the control server now."""
    result = subprocess.run(['doas', '/usr/local/sbin/ts-devices-list'], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError('cannot list the Tailscale machines: ' + result.stderr.strip()[-300:])
    return {device.get('hostname', '').split('.')[0] for device in json.loads(result.stdout).get('devices', [])
            if device.get('connectedToControl') is True}


def reconcile_guests(box, operation, directory, view, reboot):
    """Make the guests of the host equal to the declaration.

    It starts the declared guests that Xen did not start at boot, waits until each one is online,
    and then shuts down the guests that run but that the Platform does not declare. Only a base VM
    (BASE_GUESTS) that does not start or come online fails the job. Return the warnings for the job
    result and the Tailscale names of the other VMs that are not online.
    """
    host = box + '-dom0'
    guests = machine_status.declared_guests(view['instance'], machine_status.resource_plan(), box)
    deadline = time.monotonic() + GUEST_SECONDS
    # The same command restarts the failed job; the controller selects it.
    resume = ' Restart job %s when they answer: kk %s %s' % (operation, 'reboot' if reboot else 'update', host)
    shown = None
    progress('starting the VMs of %s: %s' % (host, ', '.join(sorted(guests.values()))))
    while True:
        result = step(box, operation, 'start-guests', directory, guests=sorted(guests))
        if result['state'] != 'waiting':
            break
        if time.monotonic() >= deadline:
            raise RuntimeError('Xen did not start the VMs of %s within %d minutes: %s. Inspect the host console.%s' % (
                host, GUEST_SECONDS // 60, result['reason'], resume))
        text = 'waiting for Xen to start the VMs of ' + host + ': ' + result['reason']
        if text != shown:
            progress(text); shown = text
        time.sleep(10)
    base_failed = {name: error for name, error in result['failed'].items() if name in BASE_GUESTS}
    if base_failed:
        raise RuntimeError('Xen could not start ' + '; '.join(guests[name] + ' (' + error + ')' for name, error in
                                                         sorted(base_failed.items())) +
                           ' on ' + host + '. Full log on the controller: ' + str(directory / 'start-guests.log') + '.' +
                           resume)
    warnings = []
    for name, error in sorted(result['failed'].items()):
        if name not in BASE_GUESTS:
            warnings.append('Xen could not start %s on %s: %s. The update continues without it. Full log on the '
                            'controller: %s' % (guests[name], host, error, directory / 'start-guests.log'))
    base = {guests[name] for name in guests if name in BASE_GUESTS}
    expected = set(guests.values()) - {guests[name] for name in result['failed']}
    started = [guests[name] for name in result['started']]
    if started:
        progress('started ' + ', '.join(started) + ', which Xen did not start at boot')
        warnings.append('The job started ' + ', '.join(started) + ', which Xen did not start at boot.')
    # Xen starts the guests of /etc/xen/auto at each boot, also after a power cut.
    for name in sorted(set(guests) - set(result['autostart'])):
        warnings.append('Xen does not start %s at boot: /etc/xen/auto/%s.cfg is missing on %s.' % (guests[name], name, host))
    for name in sorted(set(result['autostart']) - set(guests)):
        warnings.append('/etc/xen/auto/%s.cfg on %s starts the VM %s at each boot, but the Platform does not '
                        'declare it.' % (name, host, name))
    error = None
    while True:
        # A machine that stops is disconnected from Tailscale within seconds,
        # so a connected machine runs its new boot.
        try:
            online = connected() & expected; error = None
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as failure:
            online = set(); error = failure
        waiting = sorted(expected - online)
        if not waiting:
            progress('all %d VMs of %s are online: %s' % (len(expected), host, ', '.join(sorted(expected))))
            break
        if time.monotonic() >= deadline:
            late = sorted(set(waiting) & base)
            if late:
                raise RuntimeError('%s did not come online within %d minutes after the reboot of %s%s. Check that %s '
                                   'in xl list on %s, and read its console with xl console NAME.%s' % (
                                       ', '.join(late), GUEST_SECONDS // 60, host,
                                       ' (last cause: ' + str(error)[-300:] + ')' if error else '',
                                       'it runs' if len(late) == 1 else 'they run', host, resume))
            for name in waiting:
                warnings.append('%s did not come online within %d minutes after the reboot of %s. The update '
                                'continues without it. Check that it runs in xl list on %s, and read its console '
                                'with xl console NAME.' % (name, GUEST_SECONDS // 60, host, host))
            break
        text = '%d of %d VMs of %s are online; waiting for %s' % (
            len(expected) - len(waiting), len(expected), host, ', '.join(waiting))
        if text != shown:
            progress(text); shown = text
        time.sleep(10)
    undeclared = sorted(set(result['running']) - set(guests))
    if undeclared:
        progress('stopping ' + ', '.join(undeclared) + ' on ' + host + ', which the Platform does not declare')
        stopped = step(box, operation, 'stop-guests', directory, guests=undeclared)
        if stopped['failed']:
            raise RuntimeError('cannot stop ' + '; '.join(name + ' (' + cause + ')' for name, cause in
                                                     sorted(stopped['failed'].items())) +
                               ' on ' + host + ', which the Platform does not declare. The job never force-destroys '
                               'a VM: inspect it on the host console. Full log on the controller: ' +
                               str(directory / 'stop-guests.log') + '. Then resume operation ' + operation + '.')
        if stopped['stopped']:
            warnings.append('The job stopped the VM ' + ', '.join(stopped['stopped']) + ' on ' + host +
                            ', which the Platform does not declare.')
    absent = (set(guests.values()) - expected) | set(waiting)
    return warnings, absent


def finish_return(box, pending, image, view, reboot, runners, cause=None):
    """Record the return of a trial that the host left for its accepted generation, then fail.

    dom0 restores the saved overlay and boot selection, and deletes the candidate
    generation and its bundle. The same candidate is not tried again."""
    operation, host = pending['operation'], box + '-dom0'
    directory = STATE / operation
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    progress('recording the rollback: ' + host + ' started its accepted generation again')
    result = step(box, operation, 'abort', directory)
    _warnings, absent = reconcile_guests(box, operation, directory, view, reboot)
    progress('checking the health of ' + host + ' after the rollback')
    health(box, directory, 'after')
    open_runners([runner for runner in runners if runner not in absent], operation)
    raise RuntimeError(host + ' did not accept the trial boot of image %s%s and runs its accepted generation '
                       'again. The update is rolled back%s. The same image is not tried again with the same Platform '
                       'commit. Full log on the controller: %s' % (
                           image, '' if cause is None else ' (cause: ' + str(cause)[-600:] + ')',
                           '' if not result.get('bundle_warning') else '; ' + result['bundle_warning'],
                           directory / 'verify.log'))


def await_return(box, pending, view, reboot, runners, cause, deadline):
    """Wait until the trial guard starts the accepted generation, then record the return."""
    operation, host = pending['operation'], box + '-dom0'
    directory = STATE / operation
    progress('%s is not accepted (cause: %s). Waiting until %s for its trial guard to start the accepted '
             'generation' % (host, str(cause)[-300:], time.strftime('%H:%MZ', time.gmtime(deadline))))
    error = None
    while time.time() < deadline:
        try:
            if step(box, operation, 'status', directory).get('fallback'):
                break
            error = None
        except (UpdateError, OSError, subprocess.SubprocessError) as failure:
            error = failure
        except RuntimeError as failure:
            if not booting(failure):
                raise
            error = failure
        time.sleep(30)
    else:
        raise RuntimeError('%s is not accepted (cause: %s), and it did not start its accepted generation by %s%s. '
                           'A power cycle of the box starts the accepted generation; a later dom0 run then records the '
                           'rollback. Full log on the controller: %s' % (
                               host, str(cause)[-600:], time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(deadline)),
                               '' if error is None else ' (last cause: ' + unreachable(error) + ')',
                               directory / 'status.log'))
    # Outside the loop: the rollback error repeats the cause, which can name a booting state.
    finish_return(box, pending, pending['image'], view, reboot, runners, cause)


def execute(box, *, image=None, resume=None, operation=None, dry_run=False, abort=False, status=False, lock_held=False,
            verify_reboot=False, manual=False, before_change=None):
    # operation names a new or a pending transaction; resume requires a pending one.
    # before_change runs just before the first change of the host; it can stop a requested job there.
    view = authority(box)
    host = box + '-dom0'
    for value in (image, resume, operation):
        if value and not re.fullmatch('[0-9a-f]{24}', value):
            raise RuntimeError('dom0 image and operation IDs must have 24 hexadecimal characters')
    if dry_run:
        return {'state': 'planned', 'box': box, 'role': 'dom0', 'image': image,
                'reboot': True, 'coordinator': view['controllers']['local'], 'one_box_per_run': True}
    os.umask(0o077)
    with contextlib.nullcontext() if lock_held else platform_resource_runtime.vm_update_installation_lock():
        operation = resume or operation or secrets.token_hex(12)
        directory = STATE / operation
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        progress('reading the update state of ' + host)
        state = step(box, operation, 'status', directory)
        if status:
            return state
        pending = state.get('pending')
        if pending and state.get('fallback'):
            # The trial guard or a power cycle started the accepted generation after the job ended.
            finish_return(box, pending, pending['image'], view, bool(pending.get('reboot_test')),
                          declared_runners(view, box))
        if pending and pending['operation'] != operation:
            raise RuntimeError('unfinished dom0 update; resume with: ansible/bin/platform-update update --box ' + box +
                               ' --role dom0 --resume ' + pending['operation'])
        runners = declared_runners(view, box)
        accepted = state.get('accepted') or {}
        if not pending and accepted.get('operation') == operation:
            # An earlier run accepted the host after the VMs were online again;
            # only the steps after the accept remain.
            progress(host + ' passed and recorded the ' + ('verified reboot' if accepted.get('reboot_test') else
                     'update to image ' + str(accepted.get('image'))) + ' in an earlier run; its VMs do not stop again')
            open_runners(runners, operation)
            return {'state': 'complete', 'role': 'dom0', 'box': box, 'operation': operation,
                    'image': accepted.get('image'), 'replaced': not accepted.get('reboot_test', False),
                    'reboot_verified': True, 'warnings': []}
        if resume and not pending:
            raise RuntimeError('no matching pending dom0 update exists')
        if abort:
            result = step(box, operation, 'abort', directory)
            open_runners(runners, operation)
            return result
        for runner in runners if not pending else ():
            # No host update is pending, so a runner closure of a dom0 update has ended.
            air_maintenance.reopen(runner, 'dom0', air_maintenance.remote(runner, 'status').get('reservation'))
        # A reboot or a selected image does not wait for a build, so the runner
        # closes to new sessions right after its check.
        closed = bool(not pending and manual and runners and (verify_reboot or image))
        if closed:
            progress('checking that no agent session is open on ' + ' and '.join(runners))
            preflight(box, operation=operation, view=view)
            close_runners(runners, operation)
        try:
            if not pending and verify_reboot:
                progress('checking the health of ' + host + ' before the reboot')
                health(box, directory, 'before-reboot-test')
                if before_change: before_change()
                pending = step(box, operation, 'test-reboot', directory)
            if not pending:
                if image is None and not state.get('accepted'):
                    return {'state': 'skipped', 'role': 'dom0', 'box': box,
                            'reason': 'first hardware qualification requires an explicit --image'}
                if manual and not closed:
                    if runners: progress('checking that no agent session is open on ' + ' and '.join(runners))
                    preflight(box, operation=operation, view=view)
                elif not manual and not all(air_maintenance.remote(runner, 'image-idle')['idle'] for runner in runners):
                    return {'state': 'skipped', 'box': box, 'role': 'dom0', 'reason': 'runner busy'}
                progress('preparing the dom0 image on ' + box + '-ops; a new build can take an hour' if not image else
                         'reading the selected dom0 build ' + image)
                built = selected_image(box, image) if image else infrastructure_images.local_action(
                    box, 'dom0-alpine-v1', ops_replacement_inputs.revision(REPO, True), 'prepare')
                image = built['operation_id']
                progress('checking the health of ' + host + ' before the update')
                health(box, directory, 'before')
                if before_change: before_change()
                progress('copying the boot files of image ' + image + ' to the EFI partition of ' + host)
                pending = step(box, operation, 'prepare', directory, image, built['bundle']['sha512'],
                               commit=ops_replacement_inputs.run(['git', '-C', REPO, 'rev-parse', 'HEAD']))
                if pending['state'] == 'unchanged':
                    if closed: open_runners(runners, operation)
                    return dict(pending, role='dom0', replaced=False)
                if pending['state'] == 'returned-before':
                    if closed: open_runners(runners, operation)
                    return {'state': 'skipped', 'role': 'dom0', 'box': box, 'replaced': False,
                            'reason': 'image %s has the same content as the candidate of operation %s, which returned '
                                      'with the same Platform commit; a new candidate needs new inputs or new code' % (
                                          image, pending['returned_operation'])}
        except BaseException:
            # The host has no pending change yet, so the runner opens again.
            if closed and not pending: open_runners(runners, operation)
            raise
        # Reserve launcher access and checkpoint the runner before any shutdown.
        # Resume after reboot uses the saved reservation rather than requiring idle.
        if manual and not closed and pending['state'] in ('prepared', 'selecting', 'selected'):
            if runners: progress('checking again that no agent session is open on ' + ' and '.join(runners))
            preflight(box, operation=operation, view=view)
        if not closed and pending['state'] in ('prepared', 'selecting', 'selected'):
            close_runners(runners, operation)
        if pending['state'] in ('prepared', 'selecting'):
            # A reboot test and a resumed selection keep the current boot entries.
            progress('setting ' + host + ' to start image ' + pending['image'] + ' at the next boot only; '
                     'if that boot fails, the next one starts the current image again')
        pending = step(box, operation, 'select', directory)
        if manual and pending['state'] == 'selected':
            preflight(box, operation=operation, view=authority(box))
        if pending['state'] in ('selected', 'rebooting'):
            progress('stopping the VMs of ' + host)
            step(box, operation, 'reboot', directory)
        started = time.monotonic()
        error = None
        shown = None
        trial = bool(pending.get('trial'))
        # A candidate that never answers returns through its trial guard within this wait.
        limit = TRIAL_RETURN_SECONDS if trial else VERIFY_SECONDS
        while time.monotonic() - started < limit:
            minutes = int(time.monotonic() - started) // 60
            if minutes != shown:
                # One stage line each minute shows that the wait continues and
                # why the last verification failed.
                progress('waiting for %s to pass the verification after the reboot: %d of %d minutes%s' % (
                    host, minutes, limit // 60, '' if error is None else '; last cause: ' + unreachable(error)))
                shown = minutes
            try:
                accepted = step(box, operation, 'verify', directory)
                break
            except (UpdateError, RuntimeError, OSError, subprocess.SubprocessError) as failure:
                error = failure
                if not booting(failure):
                    # The host answered and refused its new boot. A retry gets
                    # the same refusal, so the wait stops here.
                    if trial:
                        await_return(box, pending, view, verify_reboot, runners, unreachable(failure),
                                     time.time() + limit - (time.monotonic() - started))
                    raise RuntimeError(
                        '%s answered after the reboot but refused its new boot: %s. The job does not start the '
                        'VMs of %s. Correct the cause on %s, then resume operation %s with: kk %s %s. '
                        'Full log on the controller: %s' % (
                            host, unreachable(failure), host, host, operation,
                            'reboot' if verify_reboot or pending.get('reboot_test') else 'update', host,
                            directory / 'verify.log'))
                time.sleep(10)
        else:
            # A trial selection is one-time: the next boot starts the accepted generation.
            recover = ('Its trial guard did not start the accepted generation either. A power cycle of the box '
                       'starts it; a later dom0 run then records the rollback' if trial else
                       'Check the dom0 console. Resume operation ' + operation + ' when the host answers')
            raise RuntimeError(host + ' did not pass the verification within %d minutes after the reboot (last cause: %s). '
                               'The host and its guests can run without Tailscale. %s. Full log on the controller: %s' % (
                                   limit // 60, unreachable(error), recover, directory / 'verify.log'))
        if accepted['state'] == 'fallback':
            finish_return(box, pending, accepted['image'], view, verify_reboot, runners)
        try:
            warnings, absent = reconcile_guests(box, operation, directory, view, verify_reboot)
            progress('checking the health of ' + host + ' after the reboot')
            health(box, directory, 'after')
            progress('recording the verified reboot of ' + host if pending.get('reboot_test') else
                     'making image ' + pending['image'] + ' the default boot image of ' + host)
            accepted = step(box, operation, 'accept', directory)
        except (UpdateError, RuntimeError, OSError, subprocess.SubprocessError) as failure:
            if not trial:
                raise
            # The candidate reported when its guard restarts it; the boot of the accepted generation follows.
            deadline = (calendar.timegm(time.strptime(accepted['trial_guard_deadline'], '%Y-%m-%dT%H:%M:%SZ')) + 600
                        if accepted.get('trial_guard_deadline') else
                        time.time() + limit - (time.monotonic() - started))
            await_return(box, pending, view, verify_reboot, runners, failure, deadline)
        # The history is evidence; a failed write does not undo the accepted update.
        if accepted.get('history_warning'): warnings.append(accepted['history_warning'])
        if accepted.get('bundle_warning'): warnings.append(accepted['bundle_warning'])
        if accepted.get('guard_warning'): warnings.append(host + ': ' + accepted['guard_warning'])
        for runner in runners:
            if runner in absent:
                # The next dom0 run reopens the closure (air_maintenance.reopen).
                warnings.append(runner + ' is not online, so its workspace stays closed until the next run of '
                                'kk update ' + host + ' or kk reboot ' + host + '.')
        open_runners([runner for runner in runners if runner not in absent], operation)
        return {'state': 'complete', 'role': 'dom0', 'box': box, 'operation': operation,
                'image': accepted['image'], 'replaced': not accepted.get('reboot_test', False),
                'reboot_verified': True, 'warnings': warnings}
