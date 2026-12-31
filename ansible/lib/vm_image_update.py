"""Bounded controller jobs that update one VM or one dom0 host.

kk update starts a job in its own worker process. A nightly run does the same job for
each VM in its own process; see doc/controller.md#nightly-coordinator.
"""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

import air_maintenance_cycle as cycle
import air_maintenance
from vm_service_updates import RUNNER_BUSY
import ops_replacement_inputs as inputs
import nightly_runs
import platform_events as events
from platform_maintenance import write
from vm_lifecycle_roles import INFRASTRUCTURE, is_runner, kind as common_role


def running(operation, proc=Path('/proc')):
    """Tell if another local process names this operation in its arguments."""
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid(): continue
        try:
            if operation.encode() in (entry / 'cmdline').read_bytes(): return True
        except OSError: continue
    return False


def live(record):
    """Tell if the job runs: in its worker process, or in the nightly run that its record names."""
    if record.get('run'):
        nightly=nightly_runs.pending(record['box']+'-'+record.get('role','air'))
        return bool(nightly) and nightly[1].get('job')==record['operation']
    return running(record['operation'])


def selected(record,box,role):
    # Records written before role selection belong to the runner.
    return record['box']==box and record.get('role','air')==role


def status(box,operation=None,role='air'):
    cycle.source.require_controller()
    paths=[cycle.ROOT/operation/'image-job.json'] if operation else list(cycle.ROOT.glob('*/image-job.json'))
    records=[(p,json.loads(p.read_text())) for p in paths if p.exists()]
    records=[(p,r) for p,r in records if selected(r,box,role)]
    if not records:return {'state':'absent','box':box,'role':role}
    path,record=max(records,key=lambda item:item[1]['created_at'])
    progress=path.parent/'progress.json'
    if record['state']=='updating' and progress.exists():
        stage=json.loads(progress.read_text())
        record.update(progress=stage['progress'],progress_at=stage.get('updated_at'),stages=stage.get('stages',[]))
        if stage.get('task'):record.update(task=stage['task'],task_at=stage.get('task_at'))
    if record['state'] in ('waiting','updating') and (path.parent/CANCEL).exists():record['cancel_requested']=True
    return record


def tasks(target=None):
    """Return the stage and the playbook task of each running job of TARGET, with their ages in seconds (kk log -f)."""
    rows=[];now=time.time()
    for path in cycle.ROOT.glob('*/image-job.json'):
        record=json.loads(path.read_text());subject=record['box']+'-'+record.get('role','air')
        if record['state']!='updating' or not events.matches(subject,target):continue
        # The job publishes the progress file after its first stage, and removes it before a new attempt.
        try:stage=json.loads((path.parent/'progress.json').read_text())
        except FileNotFoundError:continue
        if not stage.get('task') or not live(record):continue
        rows.append({'subject':subject,'stage':events.clean(stage['progress']),'task':events.clean(stage['task']),
                     'stage_seconds':max(0,int(now-stage['updated_at'])),'task_seconds':max(0,int(now-stage['task_at']))})
    return sorted(rows,key=lambda row:row['subject'])


def save(path,record):
    """Write the job record with the time of each passed check and of the last stage change.

    Each change of the state, the reason or the error, and each new check, is also an event (kk log).
    """
    now=time.time();old=json.loads(path.read_text()) if path.exists() else {}
    changed=any(record.get(k)!=old.get(k) for k in ('state','reason','error'))
    if 'changed_at' not in record or changed:record['changed_at']=now
    times=record.get('check_times',{})
    record['check_times']={check:times.get(check,now) for check in record.get('checks',[])}
    write(path,record)
    subject=record['box']+'-'+record.get('role','air')
    # A nightly run records the end of its job itself (MachineUpdates in ops-controller-nightly).
    if changed and not (record.get('run') and record.get('state') in ENDED):
        detail=record.get('error') if record.get('state')=='failed' else record.get('reason')
        events.record(subject,'%s job %s: %s%s'%(kind(record.get('reboot')),record['operation'],record.get('state'),
                                                 ': '+str(detail) if detail else ''))
    for check in record.get('checks',[]):
        if check not in (old.get('checks') or []):events.record(subject,str(check))


ENDED=('complete','cancelled','failed')


def jobs():
    """Return each requested job of this controller, with its start and, when it ended, its end.

    The records of the nightly runs list the jobs of those runs.
    """
    rows=[]
    for path in cycle.ROOT.glob('*/image-job.json'):
        record=json.loads(path.read_text())
        if record.get('run'):continue
        # A waiting or updating record without its worker process was interrupted.
        state=record['state'] if record['state'] in ENDED or running(record['operation']) else 'interrupted'
        # save() writes changed_at at each state change, so an ended job keeps the time at which it ended.
        ended={'finished_at':int(record['changed_at'])} if state in ENDED and 'changed_at' in record else {}
        rows.append(dict(target=record['box']+'-'+record.get('role','air'),operation=record['operation'],state=state,
            created_at=int(record['created_at']),**ended,detail=str(record.get('error') or record.get('reason') or '')[:500],
            **({'reboot':True} if record.get('reboot') else {})))
    return rows


def latest():
    """List the latest job of each target, with its start and, when it ended, its end."""
    cycle.source.require_controller()
    found={}
    for row in jobs():
        if row['target'] not in found or row['created_at']>found[row['target']]['created_at']:found[row['target']]=row
    return [found[target] for target in sorted(found)]


def history():
    """List each job of this controller and each machine update of its kept nightly and plan runs (kk update --list)."""
    cycle.source.require_controller()
    return [dict(row,by='manual') for row in jobs()]+nightly_runs.machine_updates()


def kind(reboot):
    return 'reboot' if reboot else 'update'


@contextlib.contextmanager
def launching():
    """Serialize the selection and the start of jobs, so two requests or a request and a nightly run never start two jobs of one target."""
    cycle.ROOT.mkdir(parents=True,mode=0o700,exist_ok=True)
    with (cycle.ROOT/'launch.lock').open('a') as launch:
        fcntl.flock(launch,fcntl.LOCK_EX)
        yield


def previous_job(box,role,reboot=False):
    """Return the job that the next update of the target continues, or None: an unfinished job, or its failed latest job.

    Only the operation of that job holds its recorded VM or host transaction; a new operation
    cannot continue it. A dom0 transaction that was rolled back or aborted has ended; a new
    operation starts.
    """
    records=[r for r in (json.loads(p.read_text()) for p in cycle.ROOT.glob('*/image-job.json')) if selected(r,box,role)]
    active=[r for r in records if r['state'] in ('waiting','updating')]
    if active:return min(active,key=lambda r:r['created_at'])
    latest=max(records,key=lambda r:r['created_at']) if records else None
    if not latest or latest['state']!='failed' or latest.get('reboot',False)!=reboot:return None
    if role=='dom0':
        import dom0_updates
        if dom0_updates.ended(latest['operation']):return None
    return latest


def nightly_job(box,role):
    """Select the job ID for the target of a nightly run. The caller holds launching().

    Return the ID and None, or None and the reason for which the run leaves the target to its running job.
    """
    previous=previous_job(box,role)
    if previous and live(previous):return None,'the update job '+previous['operation']+' of '+box+'-'+role+' runs now'
    return previous['operation'] if previous else secrets.token_hex(12),None


def start(box,role='air',reboot=False):
    """Start a new job for the target, or restart its interrupted or failed job.

    A request refuses a target that a running nightly run of this controller updates
    now or will update, and a target whose job runs: one update of a machine at a time.
    """
    cycle.source.require_controller()
    if reboot and role!='dom0':raise RuntimeError('only a dom0 job can reboot without an update')
    # The common target check is the only selection authority for a request.
    if role=='dom0':
        import dom0_updates
        dom0_updates.authority(box)
    else:
        cycle.service.target(cycle.source.snapshot(),box,role)
    target=box+'-'+role
    with launching():
        # The nightly runs of this controller update the machines whose requests this controller runs.
        nightly=nightly_runs.pending(target)
        if nightly:raise RuntimeError('not started: '+nightly_runs.describe(*nightly))
        previous=previous_job(box,role,reboot)
        operation=previous['operation'] if previous else secrets.token_hex(12)
        record,launched=launch_job(box,operation,role,reboot)
    # The client prints the request with the controller time, like each stage.
    if not previous:return dict(record,request='new',requested_at=time.time())
    if not launched:
        raise RuntimeError('not started: the '+kind(record.get('reboot'))+' job of '+target+' is '+str(record['state'])+
                           ' ('+str(record.get('progress') or record.get('reason') or 'no detail')+'). Follow it with `kk log -f '+target+
                           '`. Cancel it with `kk update --cancel '+operation+'`')
    return dict(record,request='restarted',previous='failed' if previous['state']=='failed' else 'interrupted',requested_at=time.time())


def launch_job(box,operation,role='air',reboot=False):
    """Start a worker for the operation. Return the record and if a new worker started."""
    directory=cycle.ROOT/operation;directory.mkdir(parents=True,mode=0o700,exist_ok=True)
    with (directory/'launch.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        path=directory/'image-job.json'
        if path.exists() and not selected(json.loads(path.read_text()),box,role):raise RuntimeError('operation belongs to another update target')
        record=status(box,operation,role)
        if record['state']!='absent' and record.get('reboot',False)!=reboot:
            # A request never turns a running update into a reboot, or back.
            raise RuntimeError('job %s is the running %s job of %s-%s; follow it with kk %s %s-%s'%(
                operation,kind(record.get('reboot')),box,role,kind(record.get('reboot')),box,role))
        if record['state']=='complete':return record,False
        with (directory/'worker.lock').open('a') as worker_lock:
            try:fcntl.flock(worker_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return record,False
            # A new interpreter loads the updated modules. Joining a live worker
            # must not change the checkout from which it is preparing inputs.
            inputs.update_checkout(cycle.source.REPO)
        clear_requests(directory,role)
        reason=first_check(box,role)
        record=dict(operation=operation,box=box,role=role,state='waiting',reason=reason,checks=[],created_at=time.time(),
                    **({'reboot':True} if reboot else {}))
        save(path,record)
        with (directory/'image-job.log').open('ab') as log:
            subprocess.Popen([sys.executable,str(Path(__file__).resolve().parents[1]/'bin/vm-image-update'),
                              'worker','--box',box,'--role',role,'--operation',operation],stdin=subprocess.DEVNULL,
                             stdout=log,stderr=log,start_new_session=True,close_fds=True)
        return record,True


CANCEL='cancel-requested'
# The job writes this file just before its first change of the target; a cancel then refuses.
CHANGING='target-changing.json'


Cancelled=nightly_runs.Cancelled


def resumes(directory,role):
    """Tell if the job recorded a VM operation, which it then resumes."""
    saved=directory/('update-'+role+'.json')
    return saved.exists() and bool(json.loads(saved.read_text()).get('vm_operation'))


def clear_requests(directory,role):
    """Delete the cancel request of the last start of the job and, for a VM without a recorded operation, its change marker."""
    (directory/CANCEL).unlink(missing_ok=True)
    # A failed attempt that was closed changed nothing that runs, so a cancel can stop the next one.
    if role!='dom0' and not resumes(directory,role):(directory/CHANGING).unlink(missing_ok=True)


def first_check(box,role):
    return 'checking that no agent runs on '+box+'-'+role if is_runner(role) else 'checking that no other update work is ongoing'


# A runner that stays busy this long needs a person; the job stops before it changes the VM.
IDLE_WAIT=900


class Stopped(Exception):
    """The job stops before it changes the VM, for a reason that is not a failure."""


class Restart(Exception):
    """Start the worker again: the controller source moved, or an ended VM attempt needs a new one."""


def check_cancel(path):
    if (path.parent/CANCEL).exists():raise Cancelled()


@contextlib.contextmanager
def cancel_lock(directory):
    """Serialize a cancel request with the last check before the job changes its target."""
    with (directory/'cancel.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield


def before_change(directory):
    """Return the check that the job runs just before its first change of the target.

    The check stops a job that has a cancel request. Otherwise it records that
    the change starts, and each later cancel request refuses.
    """
    def check():
        with cancel_lock(directory):
            check_cancel(directory/'image-job.json')
            write(directory/CHANGING,{'at':time.time()})
    return check


class Request:
    """The control of a job that kk update started: what differs from the same job in a nightly run.

    A nightly run gives its own control with these names (MachineUpdates in ops-controller-nightly).
    """
    frozen=False  # A requested job starts again when the controller source moved.
    locks_held=False  # A requested guardian job takes the locks of the guarded controller itself.
    idle_wait=IDLE_WAIT

    def __init__(self,directory):
        self.directory=directory
        self.before_change=before_change(directory)

    def check(self):
        check_cancel(self.directory/'image-job.json')

    def unchanged(self):
        """The change that before_change recorded did not happen; a cancel can stop the new attempt."""
        (self.directory/CHANGING).unlink(missing_ok=True)


def changes_target(directory,record):
    """Tell if the job changed, or can have changed, its target."""
    if (directory/CHANGING).exists():return True
    # A dom0 job writes the arguments of each host step before it runs it. This
    # also covers a job that code without the marker started.
    if record.get('role')=='dom0':
        import dom0_updates
        return any((dom0_updates.STATE/record['operation']/(action+'-args.json')).exists() for action in ('prepare','test-reboot'))
    return False


def cancel(operation):
    """Request the stop of the job OPERATION before it changes its target.

    The job does not stop its current stage, for example an image build. It
    stops at the next check, at the latest just before its first change of the
    target. A job that changes its target always runs to its end. OPERATION can
    also be the ID of a nightly run of this controller or of one of its machine
    updates. Return {'state': 'absent'} when this controller has no such job.
    """
    cycle.source.require_controller()
    path=cycle.ROOT/operation/'image-job.json'
    # The run stops its own jobs. A job of a run that stopped is an interrupted job, as one that kk update started.
    if not path.exists() or json.loads(path.read_text()).get('run'):
        found=nightly_runs.cancel(operation)
        if found:
            run,entry=found
            return {'state':'cancel requested','nightly':True,'operation':operation,'run':run.get('id'),'kind':run.get('kind'),
                    'box':run.get('box'),**({'target':entry['target']} if entry else {})}
        if not path.exists():return {'state':'absent','operation':operation}
    with launching():
        saved_job=json.loads(path.read_text());box,role=saved_job['box'],saved_job.get('role','air')
        record=status(box,operation,role);target=box+'-'+role
        if record['state'] not in ('waiting','updating'):
            raise RuntimeError('update job '+operation+' of '+target+' is '+record['state']+'; nothing to cancel')
        directory=cycle.ROOT/record['operation'];path=directory/'image-job.json'
        thing='host' if role=='dom0' else 'VM'
        with cancel_lock(directory):
            if resumes(directory,role):
                raise RuntimeError('the '+target+' job resumes a recorded VM operation and cannot stop safely; let it finish')
            if changes_target(directory,record):
                raise RuntimeError('the '+target+' job already changes the '+thing+' and cannot stop safely; follow it with `kk status '+target+'`')
            if not live(record):
                record.update(state='cancelled',reason='cancelled on request; the job was not running');save(path,record)
                return record
            (directory/CANCEL).touch()
    # A waiting worker checks the request at least once each second.
    deadline=time.monotonic()+150
    while time.monotonic()<deadline:
        record=status(box,record['operation'],role)
        if record['state']!='waiting':break
        time.sleep(1)
    # The request stays until the job stops; the job checks it before it changes the target.
    return record


def wait_idle(target,path,record,control):
    """Wait until no agent runs on the runner, at most the idle_wait seconds of CONTROL in all.

    The attempt keeps its waited time when its worker restarts, so repeated
    restarts cannot extend the bound. An attached tmux client does not block:
    the final runner check detaches it.
    """
    waited=record.get('idle_waited',0);started=time.monotonic()
    while True:
        cycle.source.require_controller()
        activity=air_maintenance.remote(target,'image-idle')
        record['idle_waited']=int(waited+time.monotonic()-started)
        if activity['idle']:
            record['checks']=['Discussions on '+target+' are not active: OK']
            break
        attached=activity.get('attached',0);busy=len(activity.get('busy_pids',[]))
        if activity.get('reason'):
            # A refused inspection leaves busy_pids unfiltered; its count would mislead.
            reason=activity['reason']+': waiting';busy=0
        elif busy:
            work=activity.get('busy_work')
            reason='Discussions or other work on '+target+' are active'+(' ['+'; '.join(work)+']' if work else '')+': waiting'
        # A runner image older than this check waits for its clients to detach.
        elif attached:reason=target+' tmux sessions are attached: waiting'
        else:reason=target+' is not idle: waiting'
        record.update(state='waiting',reason=reason,checks=[],attached=attached,busy_processes=busy)
        save(path,record)
        if record['idle_waited']>=control.idle_wait:
            raise Stopped('stopped after %d minutes: %s. The update did not change the VM. When the runner is idle, start a new '
                          'job with `kk update %s`'%(control.idle_wait//60,reason.removesuffix(': waiting'),target))
        for _ in range(30):control.check();time.sleep(1)
    record.pop('attached',None);record.pop('busy_processes',None)


# The guardian replaces the ops VM and the router and updates the dom0 of a box. These jobs stop the
# owner work of that box, so they hold the locks of its controller; see doc/architecture.md#schedule-and-locks.
GUARDED=cycle.source.GUARDED_ROLES


@contextlib.contextmanager
def guarded(box,role,path,record,control):
    """Hold the nightly and operation locks of BOX-ops while a guardian job works on BOX.

    A box without a controller has no such locks, and a guardian run holds them for all its
    jobs. The job holds nothing of its own while it
    waits, so the owner work of the box can end, and a cancel request stops the wait.
    """
    view=cycle.source.snapshot() if role in GUARDED else None
    if view is None or control.locks_held or box not in view['instance']['controllers']:
        yield
        return
    import guardian_locks
    reason='waiting until '+box+'-ops has no nightly run and no update operation'
    record.update(state='waiting',reason=reason);save(path,record)
    # The reason names the process that holds a lock now, so the operator sees what the job waits for.
    waiting=lambda holder:(record.update(reason=reason+'; '+holder),save(path,record))
    with guardian_locks.hold(box,view['controllers']['local'],check=control.check,waiting=waiting):
        record['checks']=record.get('checks',[])+[box+'-ops has no nightly run and no update operation: OK'];save(path,record)
        yield


def lock_waiting(path,record,control):
    """Return the check that runs each second while the job waits for the shared update lock.

    The check stops the wait on a cancel request. The job reason names the
    process that holds the lock, so the operator sees what the job waits for.
    A nightly run has other machines and checks after this job, so it waits at
    most its idle_wait; the twelve-hour alarm of its worker bounds a requested job.
    """
    import guardian_locks
    told=[None];started=time.monotonic()
    def waiting():
        control.check()
        holder=guardian_locks.holder(str(cycle.runtime.VM_UPDATE_INSTALL_LOCK))
        if control.frozen and time.monotonic()-started>=control.idle_wait:
            raise RuntimeError('the shared update lock was busy for %d minutes: %s'%(control.idle_wait//60,holder or 'its holder just ended'))
        # The holder can end between the attempt and the read: then the next attempt takes the lock.
        if not holder or holder==told[0]:return
        told[0]=holder
        job=re.search(r'vm-image-update worker --box (\S+) --role (\S+) --operation ([0-9a-f]{24})',holder)
        if job:holder='the update job '+job[3]+' of '+job[1]+'-'+job[2]
        record.update(state='waiting',reason=holder+' runs on this controller; this job starts when it ends');save(path,record)
    return waiting


def guardian_idle(box):
    """Refuse owner work while the guardian of BOX works on BOX; return the check line.

    The caller holds the operation lock of this controller, so a guardian that starts later
    waits for it. A guardian that replaced this ops VM holds no lock here, but it can still
    update the dom0. An unreachable guardian cannot hold these locks either: the job continues.
    """
    import guardian_locks
    try:work=guardian_locks.guardian_work(cycle.source.snapshot(),box)
    except (RuntimeError,OSError,subprocess.SubprocessError) as error:
        return 'The guardian of '+box+' did not answer ('+str(error)[-200:]+'): WARNING'
    if work:raise RuntimeError(work+' on '+box+'; request the update again after that work ends')
    return 'The guardian of '+box+' does not work on '+box+': OK'


def checked(box,role,result):
    """Check the machine of a requested job that is done. Return RESULT with each problem as a warning, which is also an event."""
    import update_checks
    problems=update_checks.after_update(box,role)
    if not problems:return result
    for problem in problems:events.record(box+'-'+role,'Warning: '+problem)
    return dict(result,warnings=[*result.get('warnings',[]),*problems])


def dom0_worker(box,operation,path,record):
    """Run the recorded dom0 host update. Its runner check refuses instead of waiting."""
    import dom0_updates
    target=box+'-dom0';reboot=record.get('reboot',False);control=Request(path.parent)
    with (path.parent/'worker.lock').open('a') as lock,contextlib.ExitStack() as locks:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            cycle.source.require_controller()
            locks.enter_context(guarded(box,'dom0',path,record,control))
            record.update(state='waiting',reason='checking that no other update work is ongoing');save(path,record)
            with cycle.runtime.vm_update_installation_lock(wait=True,waiting=lock_waiting(path,record,control)):
                control.check()
                record['checks']=record.get('checks',[])+['No other update work is ongoing: OK']
                progress=path.parent/'progress.json';progress.unlink(missing_ok=True)
                os.environ['KLOKAST_PROGRESS']=str(progress)
                record.update(state='updating',reason=('rebooting ' if reboot else 'updating ')+target);save(path,record)
                result=dom0_updates.execute(box,operation=operation,manual=True,lock_held=True,
                                            before_change=control.before_change,
                                            **({'verify_reboot':True} if reboot else {}))
            if result['state']=='unchanged':reason='image unchanged; '+target+' did not reboot'
            # The client adds the image from the result.
            elif result['state']=='complete':reason=kind(reboot)+' of '+target+' is complete'
            else:raise RuntimeError(target+' update is '+str(result['state'])+': '+str(result.get('reason') or 'no detail'))
            record.update(state='complete',reason=reason,result=checked(box,'dom0',result));save(path,record)
        except Cancelled:
            record.update(state='cancelled',reason='cancelled on request before the '+kind(reboot)+' changed the host');save(path,record)
            (path.parent/CANCEL).unlink(missing_ok=True)
        except BaseException as error:
            record.update(state='failed',error=str(error));save(path,record);raise


def job_error(error,maintenance,box,role):
    """Drop the controller resume command of the recorded VM operation: a new request restarts this job, which resumes it."""
    text=str(error)
    saved=json.loads(maintenance.read_text()) if maintenance.exists() else {}
    if saved.get('vm_operation'):
        text=text.replace('; resume with: ansible/bin/platform-update update --box %s --role %s --resume %s'%(
            box,role,saved['vm_operation']),'')
    return text


def perform(box,role,operation,path,record,control):
    """Do one attempt of the job of a VM, record its end and return its result.

    CONTROL is the Request of kk update or the machine updates of a nightly run. Restart asks for a new attempt.
    """
    target=box+'-'+role;directory=path.parent;resuming=resumes(directory,role)
    with (directory/'worker.lock').open('a') as lock,contextlib.ExitStack() as locks:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            cycle.source.require_controller()
            # A recorded VM operation resumes; it must not wait for an idle runner again.
            if is_runner(role) and not resuming:
                observed=cycle.service.step(box,role,'status')
                if cycle.updates.needs_creation(role,observed):record['checks']=[target+' has no accepted generation; this job creates it: OK']
                elif observed.get('failed'):record['checks']=[target+' is fenced after a failed update, so no agent runs on it: OK']
                else:wait_idle(target,path,record,control)
            # The locks stay held until the job ends; a restarted worker takes them again.
            locks.enter_context(guarded(box,role,path,record,control))
            record.update(state='waiting',reason='checking that no other update work is ongoing');save(path,record)
            # The job holds the shared lock from this check to its end, so the check stays true.
            with cycle.runtime.vm_update_installation_lock(wait=True,waiting=lock_waiting(path,record,control)):
                control.check()
                if not resuming:current_source(target,path,record,control)
                record['checks']=record.get('checks',[])+['No other update work is ongoing: OK']
                if role not in GUARDED:record['checks'].append(guardian_idle(box))
                record.update(reason='checking the installed '+target+' service');save(path,record)
                if common_role(role) in INFRASTRUCTURE and not resuming:
                    observed=cycle.service.step(box,role,'status')
                    # A fenced generation already uses retained data; its replacement needs no migration.
                    if not observed.get('installed') and not observed.get('failed') and not cycle.updates.needs_creation(role,observed):
                        raise RuntimeError(target+' requires explicit retained-data migration before requested updates')
                # Update code in this process and its frozen worker publishes named stages here.
                progress=directory/'progress.json';progress.unlink(missing_ok=True)
                os.environ['KLOKAST_PROGRESS']=str(progress)
                control.check()
                record.update(state='updating',reason='preparing and verifying the replacement image');save(path,record)
                result=cycle.step('update',box,operation,role,lock_held=True,before_change=control.before_change)
            if result['state']=='abandoned':
                # The new attempt waits again for an idle runner and fresh source.
                # Dom0 kept the old generation, so a cancel can stop the new attempt.
                record.pop('idle_waited',None);control.unchanged()
                record.update(state='waiting',reason=result['reason']+'; starting a new attempt');save(path,record)
                raise Restart()
            if is_runner(role) and result['state']=='skipped' and result.get('reason')==RUNNER_BUSY:
                # Work started after the idle check; wait again within the same bound.
                record.update(state='waiting',reason=target+' became busy before the image step; waiting again');save(path,record)
                raise Restart()
            if result['state']!='complete':
                raise RuntimeError(target+' update is '+str(result['state'])+': '+str(result.get('reason') or 'resume after other work finishes'))
            reason='update of '+target+' is complete' if result.get('replaced',True) else 'image and configuration unchanged; health checks passed'
            if 'workspace' in result:reason+='; tmux workspace '+result['workspace']
            # A nightly run checks the box after all its updates; see doc/controller.md#checks-after-an-update.
            if not control.frozen:result=checked(box,role,result)
            record.update(state='complete',reason=reason,result=result);save(path,record)
            return dict(result,reason=reason)
        except Cancelled as request:
            reason=(str(request) or 'cancelled on request')+' before the update changed the VM'
            record.update(state='cancelled',reason=reason);save(path,record)
            (directory/CANCEL).unlink(missing_ok=True)
            return {'state':'cancelled','box':box,'role':role,'reason':reason}
        except Stopped as stop:
            record.update(state='cancelled',reason=str(stop));save(path,record)
            return {'state':'skipped','box':box,'role':role,'reason':str(stop)}
        except Restart:
            raise
        except BaseException as error:
            text=job_error(error,directory/('update-'+role+'.json'),box,role)
            record.update(state='failed',error=text);save(path,record)
            # The next update of the machine resumes the recorded VM operation, so no command is necessary.
            if text!=str(error):raise RuntimeError(text) from error
            raise


def current_source(target,path,record,control):
    """Check the source of a new VM operation. The caller holds the shared update lock, so no other update work moves it now."""
    if control.frozen:
        # The code of the run comes from the commit of its start; it must not drive the playbooks of another one.
        moved=inputs.moved()
        if moved:
            raise Stopped('the controller source moved during the nightly run: '+moved+'. The update did not change the VM. '
                          'The next nightly run or `kk update '+target+'` uses the new source')
        return
    # The update requires the checkout at upstream main. A long wait can outlast later pushes.
    before=inputs.revision(cycle.source.REPO)
    latest=inputs.update_checkout(cycle.source.REPO)
    if latest!=before:
        record.update(reason='controller source moved to '+latest[:12]+' while the job waited; '
                      'restarting the worker on it');save(path,record)
        raise Restart()


def run_job(box,role,operation,control):
    """Do the job OPERATION of a VM in the process of a nightly run, and return its result.

    CONTROL is the machine updates of the run. nightly_job() selected OPERATION, so an interrupted or
    a failed job continues, and the next kk update or nightly run continues this one.
    """
    directory=cycle.ROOT/operation;directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    path=directory/'image-job.json'
    try:
        # A recorded VM operation already changed the VM: from here, a cancel of this update refuses.
        # Before the record changes, so that a cancelled job keeps its record.
        (control.before_change if resumes(directory,role) else control.check)()
    except Cancelled as request:
        return {'state':'cancelled','box':box,'role':role,'reason':str(request)+' before the update started'}
    clear_requests(directory,role)
    record=dict(operation=operation,box=box,role=role,state='waiting',reason=first_check(box,role),checks=[],
                created_at=time.time(),run=control.run)
    save(path,record)
    previous=os.environ.get('KLOKAST_PROGRESS')
    try:
        while True:
            try:return perform(box,role,operation,path,record,control)
            except Restart:
                print('Restarting the update: '+record['reason'],file=sys.stderr,flush=True)
                record['checks']=[];record.pop('check_times',None)
    finally:
        # The later steps of the run are not stages of this job.
        if previous is None:os.environ.pop('KLOKAST_PROGRESS',None)
        else:os.environ['KLOKAST_PROGRESS']=previous


def worker(box,operation,role='air'):
    import signal
    signal.signal(signal.SIGALRM,lambda *_: (_ for _ in ()).throw(RuntimeError('update job reached its twelve-hour bound; request the update again to restart this job')))
    path=cycle.ROOT/operation/'image-job.json';record=status(box,operation,role)
    # A worker that restarts on fresher source keeps the bound of its job.
    signal.alarm(max(60,int(43200-(time.time()-record.get('created_at',time.time())))))
    record['checks']=[]
    for key in ('progress','progress_at','task','task_at','check_times'):record.pop(key,None)
    # Each stage that the update code publishes is also an event of the target (kk log).
    os.environ['KLOKAST_EVENT_SUBJECT']=box+'-'+role
    if role=='dom0':return dom0_worker(box,operation,path,record)
    try:
        perform(box,role,operation,path,record,Request(path.parent))
        return
    except Restart:
        pass
    # The locks are released. A new interpreter loads the fast-forwarded modules
    # instead of driving new playbooks with old code.
    print('Restarting the update worker: '+record['reason'],file=sys.stderr,flush=True)
    os.execv(sys.executable,[sys.executable,str(Path(__file__).resolve().parents[1]/'bin/vm-image-update'),
                             'worker','--box',box,'--role',role,'--operation',operation])
