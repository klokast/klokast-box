"""MacBook commands for Platform updates, reboots, status, boot history and power cuts."""
import argparse
import calendar
import datetime
import functools
import hashlib
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import time
import unicodedata
import zoneinfo

import air
import controller_setup

REMOTE_REPO='/home/smith/src/klokast/klokast-box'
# The guard of each controller and this client compute controller authority with the same code.
GUARD=Path(__file__).resolve().parents[2]/'ansible/roles/ops-controller/files/klokast-controller-guard'
# The roles that the guardian of a box replaces or updates; platform_source.GUARDED_ROLES on the controller.
GUARDED=('ops','router','dom0')


def remote(user,host,argv,*,data=None,timeout=90,last_json=False,show=False):
    # show: let the remote progress and error lines reach this terminal.
    result=subprocess.run([*air.SSH,user+'@'+host,shlex.join(argv)],input=data,
        stdout=subprocess.PIPE,stderr=None if show else subprocess.PIPE,timeout=timeout)
    if result.returncode:
        raise RuntimeError(host+': '+(result.stderr.decode(errors='replace').strip()[-1500:] if not show else
            'the command failed with exit status %d; see its output above'%result.returncode))
    try:return json.loads(result.stdout.strip().splitlines()[-1] if last_json else result.stdout)
    except ValueError:raise RuntimeError(host+' returned an invalid operation result') from None


def declared_controllers(instance):
    """Return the controller boxes of Instance in ring order."""
    path=Path(instance).expanduser()/'klokast-instance.json'
    boxes=air.read_json(path).get('controllers')
    if isinstance(boxes,dict):
        # The removed placement form; the published Instance has the box list.
        raise ValueError('%s has the old controllers form {"active": ..., "standby": ...}. '
                         'Update this Instance checkout: git -C %s pull --ff-only'%(path,shlex.quote(str(path.parent))))
    if (not isinstance(boxes,list) or not boxes or len(set(boxes))!=len(boxes) or
            any(not isinstance(b,str) or not air.BOX.fullmatch(b) for b in boxes)):
        raise ValueError('%s: controllers must list distinct boxes, for example ["k001", "k002"]'%path)
    return sorted(boxes)


def authority(instance):
    """Return the owner and the guardian of each box of the local Instance; see doc/architecture.md#controller."""
    if not instance:raise ValueError('select a private Instance worktree with --instance PATH or KLOKAST_INSTANCE')
    path=Path(instance).expanduser()/'klokast-instance.json'
    declared_controllers(instance)
    loader=SourceFileLoader('klokast_guard',str(GUARD));spec=importlib.util.spec_from_loader('klokast_guard',loader)
    guard=importlib.util.module_from_spec(spec);loader.exec_module(guard)
    try:return guard.authority(air.read_json(path))
    except (ValueError,TypeError,AttributeError) as error:raise ValueError(str(path)+': '+str(error)) from None


def machine_box(instance,target):
    """Return the declared box of a BOX-ROLE machine name."""
    boxes=[b for b in declared_boxes(instance) if target.startswith(b+'-') and len(target)>len(b)+1]
    if not boxes:raise ValueError(target[:63]+' is not a machine of a declared box. '+LIST_HINT)
    return max(boxes,key=len)


def executor(instance,box,role):
    """Return the controller box that runs work on BOX-ROLE: the guardian for its ops VM, its router and its dom0, else the owner."""
    value=authority(instance)
    if role in GUARDED:
        guardian=value['guardians'][box]
        if guardian is None:
            raise ValueError(box+' has no guardian: a Platform with one controller box cannot replace '+box+
                             '-ops or '+box+'-router, or update '+box+'-dom0 yet')
        return guardian
    return value['owners'][box]


POLL_SECONDS=15
REPEAT_SECONDS=120
# A long stage prints its current playbook task at most this often.
TASK_SECONDS=60
ROLES=('air','router','vpn-egress','ops')
LIST_HINT='List the machines with `kk status`'


def table(rows):
    """Print rows in aligned columns. The last column is not padded."""
    widths=[max(len(r[i]) for r in rows if r) for i in range(len(rows[0])-1)]
    for r in rows:
        if not r:print();continue
        print(('  '.join(v.ljust(w) for v,w in zip(r,widths))+'  '+r[-1]).rstrip())


def declared_boxes(instance):
    if not instance:raise ValueError('select a private Instance worktree with --instance PATH or KLOKAST_INSTANCE')
    boxes=air.read_json(Path(instance).expanduser()/'klokast-instance.json').get('boxes')
    if not isinstance(boxes,dict):raise ValueError('Instance boxes must be an object')
    return sorted(boxes)


def update_target(instance,target):
    """Split BOX-ROLE. The controller checks the declaration and authority."""
    boxes=declared_boxes(instance)
    for role in ('dom0',)+ROLES:
        box=target[:-len(role)-1]
        if target.endswith('-'+role) and box in boxes and air.BOX.fullmatch(box):return box,role
    raise ValueError('update needs a BOX-ROLE target on a declared box; roles: '+', '.join(ROLES)+'. '+LIST_HINT)


def utc(seconds,*,full=False):
    return time.strftime('%Y-%m-%d %H:%M:%S' if full else '%Y-%m-%d %H:%M',time.gmtime(seconds)) if type(seconds) is int else 'unknown'


def banner(title):
    """Print the report header: the target name, or the command name for a report on all targets."""
    print('---------------------- '+title+' ----------------------',flush=True)


def section(title):
    print('\n# '+title+'\n',flush=True)


def bullet(text):
    print('- '+text,flush=True)


def report_footer():
    print('\n------------- '+time.strftime('%a %Y-%m-%d %H:%M:%S UTC',time.gmtime())+' -------------',flush=True)


def summary(issues,notes=()):
    """Print the Summary section: each problem on its own line, then the warnings, which do not need attention now."""
    section('Summary')
    if not issues and not notes:bullet('No problem found.');return
    if issues:
        bullet(('1 item needs attention:' if len(issues)==1 else '%d items need attention:'%len(issues)))
        for issue in issues:print('  - '+issue,flush=True)
    for note in notes:bullet('Warning: '+note)


def controller_states(instance):
    """Read the guard of each declared controller. Return the table rows, the reachable boxes, the problems and their causes."""
    value=authority(instance)
    rows=[('TARGET','STATE','GUARDS')];reachable=[];issues=[];causes=[]
    for box in declared_controllers(instance):
        host=box+'-ops'
        try:
            state=remote('smith',host,['/usr/local/sbin/klokast-controller-guard','--status','--json'])
            if not isinstance(state,dict) or state.get('hostname')!=host:raise RuntimeError('invalid controller status')
        except (RuntimeError,subprocess.SubprocessError) as error:
            issues.append(host+' is unreachable.');rows.append((host,'unreachable','-'))
            causes.append(host+' is unreachable. Cause: '+str(error)[-300:]);continue
        reachable.append(box)
        if state.get('configured') is not True or state.get('schema_version')!=2:
            issues.append(host+' is not a configured controller: '+str(state.get('error') or 'its guard is out of date'))
            rows.append((host,'not configured','-'));continue
        expected=(sorted(b for b,o in value['owners'].items() if o==box),sorted(b for b,g in value['guardians'].items() if g==box))
        if (state.get('owned_boxes'),state.get('guarded_boxes'))!=expected:
            issues.append(host+' reads another controller authority than your Instance checkout.')
        # Each controller owns its own box, so the table names only the boxes that it guards.
        rows.append((host,'configured'+(', platform owner' if state.get('platform') else ''),
                     ','.join(state.get('guarded_boxes') or []) or '-'))
    return value,rows,reachable,issues,causes


def nightly_issues(box,kind,target,run):
    """Return the problems and the warnings of the last nightly KIND run of BOX-ops on TARGET."""
    when=lambda v:v[:16].replace('T',' ') if isinstance(v,str) else '-'
    issues=[];warnings=[]
    name='The nightly '+kind+' run of '+target+' on '+box+'-ops'
    detail=str(run.get('error') or run.get('reason') or '')
    if run['state'] in ('failed','interrupted'):
        issues.append(name+' '+run['state']+(': '+detail[-200:] if detail else '.'))
    if run['state']=='skipped':
        warnings.append(name+' was skipped'+(': '+detail[-200:] if detail else '.'))
    if run['state']=='cancelled':
        warnings.append(name+' was cancelled'+(': '+detail[-200:] if detail else '.'))
    warnings.extend(name+': '+str(w)[-300:] for w in run.get('warnings') or [])
    # Each box has its own maintenance window; see doc/architecture.md#schedule-and-locks.
    window=run.get('window') if isinstance(run.get('window'),dict) else {}
    if window.get('on_schedule') is False:
        warnings.append(name+' started outside its maintenance window: a manual run, or a controller '
                        'that its guardian has not yet replaced after a schedule change.')
    if window.get('overran'):
        warnings.append(name+' ended after its maintenance window ('+when(window.get('end'))+' UTC). '
                        'It can overlap the maintenance of the next box.')
    boots=run.get('boots') if kind=='owner' and isinstance(run.get('boots'),dict) else {}
    if boots.get('state')=='failed':
        issues.append('The boot check of '+target+' on '+box+'-ops failed: '+str(boots.get('error') or boots.get('errors'))[-200:])
    return issues,warnings


def epoch(value):
    """Return the seconds of a nightly record time such as 2026-11-29T19:00:01Z, or None."""
    try:return calendar.timegm(time.strptime(value,'%Y-%m-%dT%H:%M:%SZ'))
    except (TypeError,ValueError):return None


def update_feedback(state,detail):
    """Describe the result of the last update of a machine for the STATUS column."""
    text={'none':'no update run recorded','complete':'update complete','failed':'update failed',
          'interrupted':'update interrupted','cancelled':'update cancelled','skipped':'update skipped',
          'waiting':'update waiting','updating':'update running','running':'update running',
          'queued':'update queued in a nightly run'}.get(state,'update '+state)
    # A complete or running update has no message to show; the details are in `kk status TARGET`.
    return text+(': '+detail[:200] if detail and state in ('failed','interrupted','skipped') else '')


def read_updates(value,reachable):
    """Read the update jobs and the nightly runs of each reachable controller.

    Return the latest update of each machine as {target: (started, finished, state, detail)}, the
    controllers whose records were not read, and the problems, warnings, help lines, logs and causes.
    """
    # An unreachable controller has records that are not read too.
    latest={};unread={*value['owners'].values(),*value['guardians'].values()}-{None,*reachable}
    issues=[];warnings=[];help_lines=[];logs=[];causes=[]
    def offer(target,started,finished,state,detail):
        if target not in latest or (started or 0)>(latest[target][0] or 0):latest[target]=(started,finished,state,detail)
    for box in reachable:
        # Each controller runs the jobs of the boxes that it owns and of the box that it guards.
        try:
            jobs=remote('smith',box+'-ops',[REMOTE_REPO+'/ansible/bin/vm-image-update','list'],timeout=60)
            if not isinstance(jobs,list) or any(not isinstance(j,dict) for j in jobs):raise RuntimeError('invalid job list')
            for job in jobs:
                target,operation,state=(str(job.get(k)) for k in ('target','operation','state'))
                work='reboot' if job.get('reboot') else 'update'
                offer(target,job.get('created_at'),job.get('finished_at'),state,str(job.get('detail') or ''))
                if state in ('failed','interrupted'):
                    issues.append('The '+target+' '+work+' is '+state+(': '+str(job['detail'])[-200:] if job.get('detail') else '.'))
                    help_lines.append('`kk '+work+' '+target+'` to restart job '+operation)
        except (RuntimeError,subprocess.SubprocessError) as error:
            unread.add(box);issues.append('The update jobs of '+box+'-ops are not shown.')
            causes.append('Update jobs not read from '+box+'-ops. Cause: '+str(error)[-300:])
        # One owner run per owned box and one guardian run per guarded box.
        selected=[('owner',b,[]) for b,o in sorted(value['owners'].items()) if o==box]
        selected+=[('guardian',b,['--guardian']) for b,g in sorted(value['guardians'].items()) if g==box]
        for kind,target,extra in selected:
            try:
                run=remote('smith',box+'-ops',[REMOTE_REPO+'/ansible/bin/ops-controller-nightly','--status','--box',target,*extra],timeout=60)
                if not isinstance(run,dict) or not isinstance(run.get('state'),str):raise RuntimeError('invalid nightly run record')
                if run.get('log') and run['state'] in ('failed','interrupted'):logs.append(box+'-ops:'+str(run['log']))
            except (RuntimeError,subprocess.SubprocessError) as error:
                unread.add(box);issues.append('The nightly '+kind+' run of '+target+' on '+box+'-ops is not shown.')
                causes.append('Nightly '+kind+' run of '+target+' not read from '+box+'-ops. Cause: '+str(error)[-300:]);continue
            problems,warned=nightly_issues(box,kind,target,run);issues+=problems;warnings+=warned
            for machine in run.get('machines') or []:
                if isinstance(machine,dict) and isinstance(machine.get('target'),str):
                    offer(machine['target'],epoch(machine.get('started')),epoch(machine.get('finished')),
                          str(machine.get('state')),str(machine.get('error') or machine.get('reason') or ''))
            if kind=='owner':
                problems,warned=nightly_health(run,box);issues+=problems;warnings+=warned
            else:issues+=guardian_issues(run,box)
    return latest,unread,issues,warnings,help_lines,logs,causes


STATUS_SECTIONS=('machines','credentials','applications','controllers','runners')


class Status:
    """The problems, warnings and help of one status report. Each section reads only the state that it shows,
    and each shared read occurs at most once."""

    def __init__(self,instance):
        self.instance=instance;self.issues=[];self.warnings=[];self.help_lines=[];self.logs=[]

    @functools.cached_property
    def controllers(self):
        """The guard of each declared controller. Its problems join the report at the first read."""
        value,rows,reachable,issues,causes=controller_states(self.instance)
        self.issues+=issues
        return value,rows,reachable,causes

    @functools.cached_property
    def machine_list(self):
        """The machine list and the drift, as (report, None) or (None, error)."""
        value,_rows,reachable,_causes=self.controllers
        # Any controller can read the machines; the platform owner answers first.
        reader=value['platform_owner'] if value['platform_owner'] in reachable else (reachable[0] if reachable else None)
        if reader is None:return None,'no controller answered.'
        try:
            report=remote('smith',reader+'-ops',[REMOTE_REPO+'/ansible/bin/machine-status','list'],timeout=180)
            if not isinstance(report,dict):raise RuntimeError('invalid machine list from '+reader+'-ops')
            return report,None
        except (RuntimeError,subprocess.SubprocessError) as error:return None,str(error)[-300:]

    def machines(self):
        value,_rows,reachable,_causes=self.controllers
        # The Machines table shows the result of the last update of each machine.
        updates,unread,found,warnings,help_lines,logs,causes=read_updates(value,reachable)
        self.issues+=found;self.warnings+=warnings;self.help_lines+=help_lines;self.logs+=logs
        report,error=self.machine_list
        try:
            if report is None:raise RuntimeError(error)
            self.issues+=show_machines(report,value,updates,unread)
            if report.get('drift_error'):
                self.issues.append('The running VMs are not compared with the declaration.')
                bullet('VMs not compared with the declaration: '+str(report['drift_error'])[-300:])
        except (RuntimeError,TypeError,AttributeError) as failure:
            self.issues.append('The machine list is not shown.');bullet('Not shown: '+str(failure)[-300:])
        for cause in causes:bullet(cause)

    def credentials(self):
        _value,_rows,reachable,_causes=self.controllers
        for box in declared_controllers(self.instance):
            print('\n## '+box+'-ops\n',flush=True)
            if box not in reachable:bullet('Not shown: the controller is unreachable.');continue
            try:
                entries=controller_setup.report(box+'-ops')
                rows=[(controller_setup.mark(entry),controller_setup.LABELS.get(entry['id'],entry['id']),entry['detail'])
                      for entry in entries['items']]
                if rows:table([('STATE','CREDENTIAL','DETAIL'),*rows])
                if not entries['ready']:
                    self.issues.append(box+'-ops misses a required credential.')
                    self.help_lines.append('`kk setup --controller '+box+'-ops` for missing credentials')
            except controller_setup.SetupError as error:
                self.issues.append('The credentials of '+box+'-ops are not shown.');bullet('Not shown: '+str(error)[-300:])

    def applications(self):
        show_applications(self.instance)
        report,error=self.machine_list
        error=error or report.get('drift_error')
        if error:
            self.issues.append('The running VMs are not compared with the declaration.')
            bullet('VMs not compared with the declaration: '+str(error)[-300:])

    def controllers_section(self):
        _value,rows,reachable,causes=self.controllers
        table(rows)
        for cause in causes:bullet(cause)
        for box in reachable:self.issues+=show_instance_source(self.instance,box)

    def runners(self):
        try:runners=air.declarations(self.instance)[1]
        except ValueError as error:
            self.issues.append('The runners are not shown.');bullet('Not shown: '+str(error));return
        rows=[('TARGET','STATE','WORKSPACE','CLIENTS','WORK','DETAIL')]
        for box in runners:
            status=air.probe(box)
            if status.get('error'):
                self.issues.append(box+'-air is unreachable.')
                rows.append((box+'-air','unreachable','unknown','-','-',status['error']));continue
            workspace='present' if status['workspace'] else 'none'
            detail=[]
            if not status['available']:
                detail.append(air.unavailable_reason(status));self.issues.append(box+'-air is unavailable: '+detail[-1]+'.')
            if status['maintenance']:detail.append(air.closed_reason(status))
            rows.append((box+'-air','available' if status['available'] else 'unavailable',workspace,str(status['attached']),
                         str(len(status['busy_pids'])),'; '.join(detail)))
        if runners:table(rows)


def platform_status(instance,only=None):
    """Print a read-only report, from machines to operations and attention points, or only its section ONLY."""
    banner('kk status'+(' '+only if only else ''))
    report=Status(instance)
    for name in [only] if only else STATUS_SECTIONS:
        section(name.capitalize())
        getattr(report,'controllers_section' if name=='controllers' else name)()
    # The Controllers section names the cause of each unreachable controller; the other sections that read
    # the controllers name it here when they are shown alone.
    if only in ('machines','credentials','applications'):
        for cause in report.controllers[3]:bullet(cause)
    section('Help')
    bullet('`kk status TARGET` for details')
    if only:bullet('`kk status` for all sections: '+', '.join(STATUS_SECTIONS))
    for line in report.help_lines:bullet(line)
    if report.logs:
        bullet('Relevant full logs:')
        for log in report.logs:print('  - `'+log+'`')
    summary(report.issues,report.warnings)
    report_footer()
    return 1 if report.issues else 0


def nightly_health(run,box):
    """Return the problems and the warnings of the nightly health checks of one owner run."""
    health=run.get('health') if isinstance(run.get('health'),dict) else None
    if health is None:return [],[]
    if health.get('state')=='failed':
        return ['The nightly health checks of '+box+'-ops failed: '+str(health.get('error'))[-200:]],[]
    if health.get('state')!='complete':return [],[]
    issues,notes=[],[]
    for machine in health.get('machines') or []:
        target=str(machine.get('target'))
        for problem in [*(machine.get('failed') or []),*[str(machine[k]) for k in ('error','health_error','health_stop_error') if machine.get(k)]]:
            issues.append('Nightly health check of '+target+': '+str(problem)[-200:])
        stop=machine.get('health_stop')
        if isinstance(stop,dict):
            notes.append(target+' is stopped until you '+str(stop.get('restart_requires'))+'. Then run `kk restart '+target+'`')
    return issues,notes


def show_instance_source(instance,box):
    """Compare the Instance of one controller with the local one. Return the problems found."""
    path=Path(instance).expanduser()/'klokast-instance.json'
    published=hashlib.sha512(path.read_bytes()).hexdigest()
    commit=subprocess.run(['git','-C',str(path.parent),'rev-parse','--short=12','HEAD'],capture_output=True,text=True)
    local='your Instance checkout'+(' (commit '+commit.stdout.strip()+')' if commit.returncode==0 else '')
    try:
        used=remote('smith',box+'-ops',['/usr/local/sbin/platform-source','controllers'],timeout=120).get('instance_sha512')
    except (RuntimeError,subprocess.SubprocessError,AttributeError) as error:
        bullet('Instance: not compared. '+box+'-ops did not report its Instance. Cause: '+str(error)[-300:])
        return [box+'-ops did not report its Instance.']
    if used==published:
        bullet('Instance: '+box+'-ops uses the same desired state as '+local+'.');return []
    bullet('Instance: '+box+'-ops uses another desired state than '+local+', so the reports can be out of date. '
           'Run git pull in your Instance checkout. If they still differ, update the controller copy, '
           'with its connector copies: `tailscale ssh smith@'+box+'-ops`, then '
           '`cd src/klokast/klokast-box && ansible/bin/platform-instance sync`')
    return [box+'-ops uses another Instance than your checkout.']


def guardian_issues(run,box):
    """Return the problems of the last guardian run of one controller."""
    return ['The guardian run of '+box+'-ops failed on '+str(entry.get('box'))+'.'
            for entry in run.get('guarded') or [] if isinstance(entry,dict) and entry.get('state')=='failed']


def applications(instance):
    """List the Instance applications as (name, declared state, client is available)."""
    apps=air.read_json(Path(instance).expanduser()/'klokast-instance.json').get('apps',{})
    if not isinstance(apps,dict):raise ValueError('Instance apps must be an object')
    rows=[]
    for name in sorted(apps):
        state=apps[name].get('desired-state') if isinstance(apps[name],dict) else None
        if not re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',name) or state not in ('present','absent'):
            raise ValueError('Instance contains an invalid application binding')
        rows.append((name,state,state=='present' and
                     (Path(__file__).resolve().parents[2]/'apps'/name/'bin'/(name+'-client')).is_file()))
    return rows


def application_name(name):
    """Use the dedicated VM suffix when the application has one VM resource."""
    import yaml
    path=Path(__file__).resolve().parents[2]/'apps'/name/'platform-resources.yml'
    if not path.is_file():return name
    manifest=yaml.safe_load(path.read_text())
    guests=[r.get('hostname_suffix',r['id']) for r in manifest.get('resources',{}).get('compute',[])
            if r.get('type')=='app_vm']
    return guests[0] if len(guests)==1 else name


def show_applications(instance):
    """Show declared placement for each application, with one column per box."""
    value=air.read_json(Path(instance).expanduser()/'klokast-instance.json')
    boxes=declared_boxes(instance);rows=[]
    for name,state,client in applications(instance):
        placement=value['apps'][name].get('placement') or {}
        present=set()
        if state=='present':
            if placement.get('mode')=='multi-box':present=set(placement.get('boxes',[]))
            elif placement.get('mode')=='single-box':present={placement.get('box')}
            elif placement.get('mode')=='active-passive':present={placement.get('active')}
        states=['present' if box in present else
                'passive' if state=='present' and placement.get('mode')=='active-passive' and box==placement.get('passive') else
                'absent' for box in boxes]
        rows.append((application_name(name),*states,'kk app '+name if client else '-'))
    if not rows:bullet('No declared application.');return
    table([('NAME',*boxes,'COMMAND'),(),*sorted(rows)])
    print(flush=True)
    bullet('The box columns show the placement that the Instance declares: present, passive (the standby '
           'copy of an active-passive application) or absent. They do not test the running service.')
    bullet('COMMAND is the MacBook command of the application; - means that it has none.')


def show_machines(report,value,updates,unread):
    """Print one line for each declared machine with its last update and the result of its last update run.
    Return the problems found.

    UPDATED and BY come from the update history that the dom0 keeps, so they include each trigger:
    nightly, plan or manual. updates maps each machine to its latest update job or nightly machine
    update, which can have failed; unread names the controllers whose records were not read.
    """
    machines=report.get('machines')
    if not isinstance(machines,list) or any(not isinstance(m,dict) for m in machines):raise RuntimeError('invalid machine list')
    groups={}
    for m in machines:
        role=m.get('role',str(m.get('target')).rsplit('-',1)[-1])
        groups.setdefault(m.get('profile',role),[]).append(m)
    def group_order(profile):
        counts=[m['packages'] for m in groups[profile] if type(m.get('packages')) is int]
        return (min(counts) if counts else float('inf'),profile)
    def status(m):
        target=str(m.get('target'))
        if target in updates:
            started,finished,state,detail=updates[target]
            feedback=update_feedback(state,detail)
        else:
            started=finished=None
            # The guardian keeps the records of the ops VM, the router and the dom0 of a box, the owner the others.
            role=m.get('role',target.rsplit('-',1)[-1]);box=target[:-len(role)-1]
            keeper=(value['guardians'] if role in GUARDED else value['owners']).get(box)
            feedback='update record not read' if keeper in unread else 'no update run recorded'
        when=lambda v:utc(v) if type(v) is int else '-'
        # A machine without a history entry has no recorded trigger.
        return (when(m.get('updated_at')),str(m.get('updated_by') or '-'),when(started),
                (feedback if m.get('state')=='reachable' else str(m.get('state'))+'; '+feedback))
    rows=[('TARGET','ALPINE','PACKAGES','UPDATED','BY','LAST RUN','STATUS')]
    for profile in sorted(groups,key=group_order):
        rows.append(())
        for m in sorted(groups[profile],key=lambda m:(m.get('role',''),str(m.get('target')))):
            rows.append((str(m.get('target')),str(m.get('alpine','-')),str(m.get('packages','-')),*status(m)))
    table(rows)
    failed=[m for m in machines if m.get('state')=='unreachable']
    for m in failed:bullet(str(m.get('target'))+' is unreachable. Cause: '+str(m.get('error'))[-300:])
    # An application that the Instance does not declare shows only as such VMs.
    undeclared=['%s-dom0 runs the VM %s, which the Platform does not declare.'%(v.get('box'),v.get('guest'))
                for v in (report.get('drift') or {}).get('vms') or []]
    for line in undeclared:bullet(line)
    return [str(m.get('target'))+' is unreachable ('+str(m.get('error'))[-200:]+').' for m in failed]+undeclared


def status_command(instance,target):
    """Print the full report, one of its sections, or the details of one machine or application."""
    if target is None:return platform_status(instance)
    if target not in STATUS_SECTIONS:return target_status(instance,target)
    # A section name never matches BOX-ROLE. An application with that name would be unreachable, so refuse it.
    for name,_state,_client in applications(instance):
        if target in (name,application_name(name)):
            raise ValueError('the Instance application '+name+' has the name of the status section '+target+
                             '; rename the application. Sections: '+', '.join(STATUS_SECTIONS))
    return platform_status(instance,target)


def target_status(instance,target):
    """Print the details of one application or one machine."""
    for name,state,client in applications(instance):
        if target not in (name,application_name(name)):continue
        banner(name);section('Application')
        bullet('Application: '+name);bullet('Declared state: '+state)
        bullet('MacBook command: '+('kk app '+name if client else 'none'))
        if client:
            section('Help');bullet('`kk app '+name+' --help` for commands')
        summary([])
        report_footer()
        return 0
    if not re.fullmatch('[a-z][a-z0-9-]{0,62}',target):raise ValueError('status needs a machine or application name. '+LIST_HINT)
    box=machine_box(instance,target)
    banner(target)
    # A role health check can include Ansible runs and public requests through the machine. It can
    # also stop an appliance that it finds unusable, so the owner of the box runs it.
    owner=authority(instance)['owners'][box]
    machine=remote('smith',owner+'-ops',[REMOTE_REPO+'/ansible/bin/machine-status','show','--target',target],timeout=480)
    # The guardian runs the jobs of the ops VM, the router and the dom0; the owner runs the other jobs.
    role=next((r for r in ('dom0',)+ROLES if target.endswith('-'+r)),None)
    jobs=authority(instance)['guardians'][box] if role in GUARDED else None
    return machine_report(owner,target,machine,jobs=jobs)


def restart(args):
    """Start a VM that its health check stopped, then show its status after its boot work."""
    target=args.target
    if not re.fullmatch('[a-z][a-z0-9-]{0,62}',target):raise ValueError('restart needs a BOX-ROLE machine name. '+LIST_HINT)
    owner=authority(args.instance)['owners'][machine_box(args.instance,target)]
    say('starting '+target+' through '+owner+'-ops. Its boot work and the health check take up to 6 minutes.')
    machine=remote('smith',owner+'-ops',[REMOTE_REPO+'/ansible/bin/machine-status','restart','--target',target],timeout=900)
    banner(target)
    return machine_report(owner,target,machine)


VPN_LIST_TIMEOUT=180  # the gateway tests all servers at once for 5 seconds at most; Ansible and SSH add time
VPN_SELECT_TIMEOUT=180


def gateway_boxes(instance):
    """Return the boxes on which Instance declares a shared VPN gateway."""
    if not instance:raise ValueError('select a private Instance worktree with --instance PATH or KLOKAST_INSTANCE')
    boxes=air.read_json(Path(instance).expanduser()/'klokast-instance.json').get('boxes')
    if not isinstance(boxes,dict):raise ValueError('Instance boxes must be an object')
    return sorted(b for b,v in boxes.items() if isinstance(v,dict) and 'vpn-egress' in v)


def printable(name):
    """Return a server name that cannot control the terminal: the subscription provider supplies it."""
    return ''.join('?' if unicodedata.category(c) in ('Cc','Cf','Cs','Co','Cn','Zl','Zp') else c for c in str(name))[:80]


def vpn_list(args):
    """Show the servers of a VPN gateway with their latency, then select one on request.

    The selection does not stop the automatic selection; see doc/vpn-egress.md#manual-relay-selection.
    """
    gateways=gateway_boxes(args.instance)
    if args.box:
        if args.box not in gateways:
            raise ValueError('Instance declares no VPN gateway on '+args.box[:31]+'. Boxes with a gateway: '+(', '.join(gateways) or 'none'))
        box=args.box
    elif len(gateways)==1:box=gateways[0]
    elif gateways:raise ValueError('several boxes have a VPN gateway: '+', '.join(gateways)+'. Name one with --box BOX')
    else:raise ValueError('Instance declares no VPN gateway')
    # The owner of the box runs the relay commands of its gateway.
    owner=authority(args.instance)['owners'][box]
    tool=[REMOTE_REPO+'/ansible/bin/platform-vpn-egress'];gateway=box+'-vpn-egress'
    say('testing all servers of '+gateway+' at the same time, through '+owner+'-ops.')
    value=remote('smith',owner+'-ops',[*tool,'list','--box',box],timeout=VPN_LIST_TIMEOUT,last_json=True)
    servers=value.get('servers') if isinstance(value,dict) else None
    if (not isinstance(servers,list) or
            any(not isinstance(s,dict) or not isinstance(s.get('name'),str) or
                not re.fullmatch('[0-9a-f]{64}',str(s.get('id'))) for s in servers)):
        raise RuntimeError(owner+'-ops returned an invalid server list')
    if not servers:
        print('The gateway has no server list. Renew it on '+owner+'-ops with: ansible/bin/platform-vpn-egress refresh --box '+box)
        return 1
    current=value.get('selected_server');rows=[('#','LATENCY','SERVER')]
    for number,server in enumerate(servers,1):
        latency='%d ms'%server['delay'] if type(server.get('delay')) is int else 'failed'
        rows.append((str(number),latency,printable(server['name'])))
    print();table(rows);print()
    position=next((n for n,s in enumerate(servers,1) if s['name']==current),None)
    if position:
        print('Current server is %d: %s.'%(position,printable(current))+
              (' You selected it.' if value.get('manual_choice')==current else ''))
    else:print('No server of the list is in use.')
    if not sys.stdin.isatty():
        print('No terminal: the command shows the list only.');return 0
    print('If the selected server fails, the gateway selects the next server that works.')
    while True:
        try:answer=input('Enter the number of a server, then Enter, to select it. Enter only cancels: ').strip()
        except (EOFError,KeyboardInterrupt):print();answer=''
        if not answer:print('Cancelled. The selection did not change.');return 0
        if re.fullmatch('[0-9]{1,6}',answer) and 1<=int(answer)<=len(servers):break
        print('Enter a number from 1 to %d.'%len(servers))
    chosen=servers[int(answer)-1]
    say('selecting server '+answer+' on '+gateway+' through '+owner+'-ops.')
    result=remote('smith',owner+'-ops',[*tool,'select','--box',box,'--server',chosen['id']],
                  timeout=VPN_SELECT_TIMEOUT,last_json=True)
    if not isinstance(result,dict) or type(result.get('selected')) is not bool:
        raise RuntimeError(owner+'-ops returned an invalid selection result')
    if result['selected']:
        say('%s uses server %s: %s (%s ms).'%(gateway,answer,printable(chosen['name']),result.get('delay')))
        return 0
    say('server %s failed its test now, so the selection did not change. %s uses %s.'%(
        answer,gateway,printable(result.get('selected_server'))))
    return 1


def machine_report(controller,target,machine,jobs=None):
    """Print the details of one machine from its machine-status result. Return the exit status.

    jobs names the controller that runs the update jobs of the machine, when it is not the controller.
    """
    if not isinstance(machine,dict):raise RuntimeError('invalid machine status')
    state=machine.get('state');issues=[target+' is unreachable.'] if state=='unreachable' else [];help_lines=[];notes=[]
    section('Machine')
    shown={'stopped-health':'stopped by its health check'}.get(state,state)
    # Only an appliance has a declared state: a declared VM runs.
    for line in ('Machine: '+target,*(('Declared state: '+str(machine['declared']),) if 'declared' in machine else ()),
                 'State: '+str(shown)):bullet(line)
    if state=='unreachable':bullet('Cause: '+str(machine.get('error'))[-300:])
    if state=='stopped-health':
        stop=machine.get('health_stop') or {}
        bullet('Stopped at '+utc(stop.get('at'))+' because it cannot work: '+str(stop.get('check'))+': '+str(stop.get('detail')))
        if machine.get('restarted'):bullet('The restart did not make it usable, so the health check stopped it again.')
        action=str(stop.get('restart_requires'))
        help_lines.append(action[:1].upper()+action[1:]+', then run: `kk restart '+target+'`')
        notes.append(target+' is stopped until you '+action+'. Then run `kk restart '+target+'`')
    packages=machine.get('packages') if isinstance(machine.get('packages'),list) else []
    if state in ('appliance','stopped-health'):
        bullet('Login: none. The packages come from the record of the image build on the dom0.')
        if machine.get('image_error'):bullet('Image record: not read. Cause: '+str(machine['image_error'])[-300:])
        else:
            bullet('Image built: '+utc(machine.get('image_built_at')))
            bullet('Image: '+str(machine.get('image'))+', build operation '+str(machine.get('operation')))
            bullet('Packages: %d'%len(packages)+(' in the sealed image' if machine.get('package_source')=='sealed image' else
                   ' in the build closure. This build recorded its packages before sealing, so the list also has '
                   'build-only packages that the image does not keep. The next build records the sealed list.'))
    if state=='reachable':
        bullet('Last update: '+('no recorded update' if machine.get('updated_at') is None else utc(machine['updated_at'])+
               (' ('+machine['updated_by']+')' if machine.get('updated_by') else '')))
        if machine.get('image_built_at') is not None:bullet('Image built: '+utc(machine['image_built_at']))
        bullet('Last boot: '+utc(machine.get('booted_at')))
        bullet('Alpine release: '+str(machine.get('alpine')));bullet('Packages: %d'%len(packages))
    if packages:
        section('Packages')
        # An appliance record has no build time for each package.
        if any('built_at' in p for p in packages):
            table([('PACKAGE','VERSION','BUILT'),*[(str(p.get('name')),str(p.get('version')),utc(p.get('built_at'))) for p in packages]])
        else:table([('PACKAGE','VERSION'),*[(str(p.get('name')),str(p.get('version'))) for p in packages]])
    if machine.get('health') or machine.get('health_error'):
        section('Health')
        issues+=show_health(machine,target)
        if machine.get('health_stop_deferred'):bullet('Not stopped yet: '+str(machine['health_stop_deferred']))
        if machine.get('health_stop_error'):
            bullet('The health check could not stop it. Cause: '+str(machine['health_stop_error'])[-300:])
            issues.append('The health check could not stop '+target+'.')
    if machine.get('updates') or machine.get('history_error'):
        section('Update history')
        show_history(machine)
    role=next((r for r in ('dom0',)+ROLES if target.endswith('-'+r)),None)
    if role:
        section('Updates')
        box=target[:-len(role)-1]
        job=remote('smith',(jobs or controller)+'-ops',[REMOTE_REPO+'/ansible/bin/vm-image-update','status','--box',box,'--role',role],timeout=120)
        if job.get('operation'):bullet('Operation: '+str(job['operation']))
        checks=job.get('checks') or [];times=job.get('check_times') or {}
        for check in checks:bullet(utc(times.get(check),full=True)+': '+str(check))
        published=job.get('state')=='updating' and job.get('progress')
        at=utc(job.get('progress_at' if published else 'changed_at'),full=True)
        for line in [describe(job,target),*warnings(job)]:bullet(at+': '+line)
        if job.get('state') in ('failed','interrupted'):
            issues.append('The '+target+' update is '+str(job['state'])+'.')
            if job.get('operation'):
                help_lines.append('`kk '+('reboot' if job.get('reboot') else 'update')+' '+target+'` to restart job '+
                                  str(job['operation']))
    if help_lines:
        section('Help')
        for line in help_lines:bullet(line)
    summary(issues,notes)
    report_footer()
    return 1 if issues else 0


def show_health(machine,target):
    """Print the checks that only the role of the machine has. Return the problems."""
    if machine.get('health_error'):
        bullet('Not checked. Cause: '+str(machine['health_error']));return [target+' health was not checked.']
    issues=[]
    for check in machine['health']:
        bullet(str(check.get('state')).upper()+': '+str(check.get('name'))+': '+str(check.get('detail')))
        if check.get('state')=='failed':issues.append(target+': '+str(check.get('name'))+' failed.')
    return issues


def show_history(machine):
    """Print the recorded updates of one machine, newest first, with what each one changed."""
    if machine.get('history_error'):bullet('Not read from the dom0. Cause: '+str(machine['history_error']))
    for entry in reversed(machine.get('updates') or []):
        bullet(utc(entry['at'])+': '+entry['kind']+'; image '+str(entry['image']['to'])+
              ('; by '+entry['trigger'] if entry.get('trigger') else '')+
              ' (recorded later, from the operation record)'*bool(entry.get('seeded')))
        packages=entry.get('packages')
        if packages is None:print('  - Packages: not compared; the previous set is unknown')
        else:
            parts=['%s %s -> %s'%(name,old,new) for name,(old,new) in sorted(packages['changed'].items())]
            parts+=['%s %s added'%item for item in sorted(packages['added'].items())]
            parts+=['%s %s removed'%item for item in sorted(packages['removed'].items())]
            print('  - Packages: '+(', '.join(parts) or 'no change'))
        # A dom0 update has no configuration identity; its commits name the Platform change.
        if entry.get('configuration') is not None:
            print('  - Configuration: '+(', '.join(entry['configuration']) or 'no change'))
        commits=[str(value)[:8] for value in (entry['commit']['from'],entry['commit']['to']) if value]
        if commits:print('  - Platform commit: '+' -> '.join(commits))


def describe(record,target):
    state=record.get('state','unknown')
    if state=='absent':return 'No update job exists for '+target
    if state=='failed':return 'Failed: '+str(record.get('error') or 'no error detail')
    if state=='cancelled':return 'Cancelled: '+str(record.get('reason') or 'no detail')
    # A running job shows only its stage; the other states name themselves.
    detail=str(record.get('progress') if state=='updating' and record.get('progress') else record.get('reason') or 'no detail')
    text=detail[:1].upper()+detail[1:] if state in ('updating','complete') else state.capitalize()+': '+detail
    if state=='waiting' and record.get('busy_processes'):
        text+='; busy processes: %s. Let the work on %s finish'%(record['busy_processes'],target)
    elif state=='waiting' and record.get('attached'):
        # Only a runner image older than the client detach waits for this.
        text+='; attached clients: %s. Detach from %s'%(record['attached'],target)
    if state in ('waiting','updating') and record.get('cancel_requested'):
        text+='; cancel requested: the job stops before it changes '+target
    result=record.get('result')
    if state=='complete' and isinstance(result,dict) and result.get('image'):text+='; image '+str(result['image'])
    return text


def warnings(record):
    """Return the warnings of a complete job. Each warning is a separate event."""
    result=record.get('result')
    if record.get('state')!='complete' or not isinstance(result,dict):return []
    return ['Warning: '+str(warning) for warning in result.get('warnings') or []]


# Each printed log line has the syslog form TIME HOST SUBJECT: MESSAGE, like the event log
# of the controllers (kk log). TIME is RFC 3339 UTC.
def stamp(seconds=None):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(seconds))


def local_host():
    return socket.gethostname().split('.')[0].lower() or 'localhost'


def say(text,*,stream=None):
    """Print a log line that this client writes: TIME HOST kk: TEXT."""
    print(stamp()+' '+local_host()+' kk: '+text,file=stream or sys.stdout,flush=True)


def say_at(at,origin,text):
    """Print a log line with the time that a controller recorded. ORIGIN is HOST SUBJECT, for example k002-ops k001-dom0."""
    print((stamp(at) if type(at) in (int,float) else '-')+' '+origin+': '+text,flush=True)


def show_checks(record,origin,shown=()):
    """Print the passed checks that were not printed yet."""
    checks=[str(c) for c in record.get('checks') or []]
    times=record.get('check_times') if isinstance(record.get('check_times'),dict) else {}
    for check in checks:
        if check not in shown:say_at(times.get(check),origin,check)
    return set(shown)|set(checks)


def show_stage(record,origin,text):
    """Print the job stage with the time at which the job entered it."""
    published=record.get('state')=='updating' and record.get('progress')
    at=record.get('progress_at' if published else 'changed_at')
    for line in [text,*warnings(record)]:say_at(at,origin,line)


def show_stages(record,origin,shown):
    """Print the recent job stages that were not printed yet. Return the printed stages and if one is new."""
    stages=[(at,str(text)) for at,text in record.get('stages') or [] if record.get('state')=='updating']
    new=[stage for stage in stages if stage not in shown]
    for at,text in new:say_at(at,origin,text[:1].upper()+text[1:])
    return shown|set(new),bool(new)


def progress_line(target,text,task,times=None):
    """Return the line of a stage and its playbook task (kk update, kk log -f).

    Only a line that repeats the previous line gets TIMES, the seconds in the stage and in the task.
    """
    line=target+': '+text+(' (%d min in this stage)'%(times[0]//60) if times else '')
    return line+(': '+task+(' (this task for %d min)'%(times[1]//60) if times else '') if task else '')


def follow(controller,target,operation,record,box,role,want='complete'):
    """Print each job stage until the controller job ends. Return 0 when it ends in the wanted state."""
    argv=[REMOTE_REPO+'/ansible/bin/vm-image-update','status','--box',box,'--role',role,'--operation',operation]
    origin=controller+'-ops '+target
    checks=show_checks(record,origin);last=describe(record,target);shown=entered=began=time.monotonic();failures=0
    seen=told=''
    # A controller older than the stage list publishes only the current stage.
    stages,new=show_stages(record,origin,set())
    if not new:show_stage(record,origin,last)
    while record.get('state') in ('waiting','updating'):
        time.sleep(POLL_SECONDS)
        try:record=remote('smith',controller+'-ops',argv,timeout=120);failures=0
        except (RuntimeError,subprocess.SubprocessError) as error:
            failures+=1
            if failures>=5:raise RuntimeError('lost contact with '+controller+'-ops; the job continues there. Follow progress with `kk log -f '+target+'`') from error
            say('status check failed, retrying: '+str(error)[-300:],stream=sys.stderr);continue
        checks=show_checks(record,origin,checks);text=describe(record,target);stages,new=show_stages(record,origin,stages)
        task=str(record.get('task') or '');now=time.monotonic()
        if task!=seen:seen=task;began=now
        if new:last=text;shown=entered=now;told=''
        elif text!=last:show_stage(record,origin,text);last=text;shown=entered=now;told=''
        elif now-shown>=(TASK_SECONDS if task!=told else REPEAT_SECONDS):
            # A long stage prints its current playbook task, and still prints a line when it stalls.
            say(progress_line(target,text,task,(now-entered,now-began) if task==told else None));shown=now;told=task
    return 1 if record.get('state')!=want else 0


def stopped_following(target,work):
    """Tell after Ctrl-C that the job continues, and how to follow it without a new request."""
    print(flush=True)
    say('stopped following. The '+target+' '+work+' continues. Follow progress with `kk log -f '+target+'`')
    return 130


def announce(record,target,controller,work):
    """Print one line that names the controller and the selected job, then how to follow and stop it."""
    # The cancel command names the job ID once.
    operation=str(record.get('operation'))
    if record.get('request')=='restarted':head=str(record.get('previous') or 'failed')+' '+work+' restarted'
    else:head=work+' started'
    text=(head+'. Ctrl-C or closing the terminal does not stop the job. Follow progress with `kk log -f '+target+'`. '
          'Stop job before it changes '+target+' with `kk update --cancel '+operation+'`')
    say_at(record.get('requested_at'),controller+'-ops '+target,text)


def ended(code,target,work):
    # The line above names the cause. The same request without a fix fails again; see AGENTS.md#root-causes-not-retries.
    if code:say('inspect with `kk status '+target+'` and `kk log '+target+'`. Fix the cause before a new request: `kk '+work+' '+target+'`')
    return code


def dom0_update(args,box,reboot=False):
    # A reboot uses the same checks and job, without a new boot generation.
    target=box+'-dom0';work='reboot' if reboot else 'update'
    # The guardian of the box updates its dom0, so no controller reboots its own box.
    guardian=executor(args.instance,box,'dom0')
    if show_nightly(args.instance,target):return 1
    # The controller selects the job. A running job, or a failed job of the same
    # kind, continues; a reboot can have already stopped the runner, and the
    # job checks it while the reboot has not started.
    prior=remote('smith',guardian+'-ops',[REMOTE_REPO+'/ansible/bin/vm-image-update','status','--box',box,'--role','dom0'],timeout=120)
    if not (prior.get('state') in ('waiting','updating') or prior.get('state')=='failed' and bool(prior.get('reboot'))==reboot):
        # The reboot stops only the runner of this box.
        runner=box in air.declarations(args.instance)[1]
        say('Checking that no agent session is open on '+box+'-air.' if runner else 'Checking that '+target+' can be '+work+'ed.')
        remote('smith',guardian+'-ops',[REMOTE_REPO+'/ansible/bin/platform-update','dom0-preflight','--box',box],timeout=240)
        say('All checks passed.')
    record=remote('smith',guardian+'-ops',[REMOTE_REPO+'/ansible/bin/vm-image-update','start','--box',box,'--role','dom0',
                                         *(['--reboot'] if reboot else [])],timeout=120)
    announce(record,target,guardian,work)
    if args.detach:
        show_checks(record,guardian+'-ops '+target);show_stage(record,guardian+'-ops '+target,describe(record,target))
        return 1 if record.get('state')=='failed' else 0
    try:code=follow(guardian,target,str(record.get('operation')),record,box,'dom0')
    except KeyboardInterrupt:return stopped_following(target,work)
    return ended(code,target,work)


def dom0_reboot(args):
    box,role=update_target(args.instance,args.target)
    if role!='dom0':raise ValueError('kk reboot accepts only a BOX-dom0 target. To replace a VM, use `kk update '+args.target+'`')
    return dom0_update(args,box,reboot=True)


def image_update(args):
    box,role=update_target(args.instance,args.target)
    if role=='dom0':return dom0_update(args,box)
    runner=executor(args.instance,box,role)
    if show_nightly(args.instance,args.target):return 1
    record=remote('smith',runner+'-ops',[REMOTE_REPO+'/ansible/bin/vm-image-update','start','--box',box,'--role',role],timeout=120)
    announce(record,args.target,runner,'update')
    if args.detach:
        show_checks(record,runner+'-ops '+args.target);show_stage(record,runner+'-ops '+args.target,describe(record,args.target))
        return 1 if record.get('state')=='failed' else 0
    try:code=follow(runner,args.target,str(record.get('operation')),record,box,role)
    except KeyboardInterrupt:return stopped_following(args.target,'update')
    return ended(code,args.target,'update')


NIGHTLY=REMOTE_REPO+'/ansible/bin/ops-controller-nightly'


def show_nightly(instance,target=None):
    """Print the nightly runs that run now on the controllers, and if each one updates TARGET.

    Return True when a run updates TARGET now or will update it: then kk starts no second
    update. The executing controller refuses such a request too; see doc/controller.md#air-image-update-requests.
    Without TARGET, only print the runs.
    """
    busy=False
    for box in sorted(authority(instance)['controllers']):
        try:runs=remote('smith',box+'-ops',[NIGHTLY,'--running'],timeout=60)
        except (RuntimeError,subprocess.SubprocessError) as error:
            say('the nightly runs of '+box+'-ops are not known: '+str(error)[-300:],stream=sys.stderr);continue
        for run in runs if isinstance(runs,list) else []:
            machines=[m for m in run.get('machines') or [] if isinstance(m,dict)]
            work=', '.join(str(m.get('target'))+' '+str(m.get('state')) for m in machines) or 'no machine update yet'
            plan=' of update plan '+str(run['plan']) if run.get('plan') else ''
            say(box+'-ops runs the nightly '+str(run.get('kind'))+' run '+str(run.get('id'))+plan+' of '+str(run.get('box'))+
                ', which started at '+str(run.get('started'))+': '+work)
            if target is None:continue
            mine=next((m for m in machines if m.get('target')==target and m.get('state') in ('queued','running')),None)
            if mine is None:
                say(target+' is not part of this run');continue
            busy=True
            # Each cancel command names its ID once.
            say('not started: this run '+('updates '+target+' now' if mine['state']=='running' else 'will update '+target)+
                '. Cancel this update with `kk update --cancel '+str(mine.get('job'))+
                '`. Cancel the whole nightly run with `kk update --cancel '+str(run.get('id'))+'`')
    return busy
# A dom0 update reboots a box and its controller; the display waits this long for an answer.
PLAN_CONTACT_SECONDS=45*60


def plan_records(controllers,plan):
    """Read the driver and the run records of PLAN from each controller. Return them and the silent controllers."""
    driver,runs,silent=None,[],[]
    for box in controllers:
        try:value=remote('smith',box+'-ops',[NIGHTLY,'--plan-status',plan],timeout=120)
        except (RuntimeError,subprocess.SubprocessError):silent.append(box);continue
        if value.get('driver'):driver=value['driver']
        runs+=[r for r in value.get('runs') or [] if isinstance(r,dict)]
    return driver,runs,silent


def plan_finished(driver,runs):
    """Tell if no part of the plan runs or waits to start."""
    if not driver or driver.get('state')=='running' or any(r.get('state')=='running' for r in runs):return False
    ended={r.get('box') for r in runs if r.get('kind')=='guardian'}
    # A handed-off guardian run writes its record when it starts; until then it waits for its run lock.
    return not any((r.get('chain') or {}).get('state')=='handed off' and r['chain'].get('next') not in ended for r in runs)


def plan_failed(driver,runs):
    chains=[r['chain'].get('state') for r in runs if isinstance(r.get('chain'),dict)]
    return ((driver or {}).get('state')!='complete' or any(r.get('state')!='complete' for r in runs) or
            any(state in ('stopped','failed') for state in chains))


def update_all(args):
    """Start the update plan on the platform owner, or join the plan that runs; see doc/architecture.md#update-plans.

    The controllers run the plan. This command starts it, then prints the merged event log of all
    controllers until no part of the plan runs. kk log -f shows the same lines without a start request.
    """
    import log_client
    value=authority(args.instance)
    owner=value['platform_owner'];controllers=sorted(value['controllers'])
    # Each run of the plan waits for the run lock of its controller, so it starts after these runs.
    show_nightly(args.instance)
    hint='. Ctrl-C or closing the terminal does not stop the task. Follow progress with `kk log -f`'
    latest=remote('smith',owner+'-ops',[NIGHTLY,'--plan-status'],timeout=120)
    plan=latest.get('plan') if isinstance(latest,dict) else None;started=None;shown=[]
    if plan:
        driver,runs,silent=plan_records(controllers,plan)
        # A finished driver can still have a guardian run of the plan on another controller.
        if silent or not plan_finished(driver,runs):
            started=(driver or {}).get('started');say(owner+'-ops already runs update plan '+plan+hint)
        else:plan=None
    if not plan:
        record=remote('smith',owner+'-ops',[NIGHTLY,'--start-plan'],timeout=180,last_json=True)
        plan=str(record.get('plan'));started=record.get('started')
        if record.get('request')!='joined' and isinstance(record.get('event'),str):
            print(record['event']+hint,flush=True);shown.append(record['event'])
        else:say(owner+'-ops '+('already runs' if record.get('request')=='joined' else 'started')+' update plan '+plan+hint)
    # The events of the plan start when the plan starts; an unknown start shows the recent events.
    feed=log_client.Feed(args.instance,since=started if isinstance(started,str) and log_client.STAMP.fullmatch(started) else None,
                         lines=log_client.FOLLOW_SHOWN,seen={owner:shown})
    try:
        while True:
            feed.show()
            driver,runs,silent=plan_records(controllers,plan)
            lost=feed.lost(PLAN_CONTACT_SECONDS)
            if lost:
                raise RuntimeError('lost contact with '+', '.join(b+'-ops' for b in lost)+' for %d minutes; the update plan '
                                   'continues on the controllers. Follow progress with `kk log -f`'%(PLAN_CONTACT_SECONDS//60))
            if not silent and not feed.silent and plan_finished(driver,runs):break
            time.sleep(POLL_SECONDS)
        # Each run records its last event before its final record.
        feed.show()
    except KeyboardInterrupt:
        print(flush=True)
        say('stopped following. The update plan '+plan+' continues on the controllers. Follow progress with `kk log -f`')
        return 130
    if plan_failed(driver,runs):
        say('update plan '+plan+' ended, but some parts did not complete; see the lines above. '
            'Inspect with `kk status`. Correct the cause, then run `kk update --all` again')
        return 1
    say('update plan '+plan+' is complete')
    return 0


LIST_DAYS=4
JOB_STATES={'complete':'Success','updating':'On-going','running':'On-going','waiting':'Waiting','queued':'Queued',
            'failed':'Failed','interrupted':'Interrupted','cancelled':'Cancelled','skipped':'Skipped'}


UPDATE_EPILOG="""\
columns of --list:
  ID        the job ID; stop the job with `kk update --cancel ID`
  START     the start date of the job; TIME, its start time in UTC; - for a queued update
  BY        manual, nightly, or plan (`kk update --all`); a `kk reboot` job shows manual reboot
  DURATION  the time from the start to the end; - while the job runs
  STATUS    the state and its reason or error, cut at 200 characters;
            `kk status TARGET` and `kk log TARGET` show the full text

examples:
  kk update k001-air        update k001-air and follow the job
  kk update --list -n 20    list the 20 newest jobs

Full reference: klokast-dev/README.md#runner-and-maintenance-commands
"""


def duration(seconds):
    minutes=max(0,int(seconds))//60
    return '<1min' if minutes<1 else '%dmin'%minutes if minutes<60 else '%dh%02dmin'%divmod(minutes,60)


def job_status(job):
    """The STATUS column: the state of the job and its reason or error on one line."""
    state=str(job.get('state'));detail=' '.join(str(job.get('detail') or '').split())
    # The ID column names the job once; a nightly cancel reason starts with the same ID.
    detail=detail.removeprefix('job '+str(job.get('operation'))+' was ')
    text=JOB_STATES.get(state,state.capitalize())
    return text+(': '+(detail if len(detail)<=200 else detail[:197]+'...') if detail else '')


def update_list(args):
    """Print the update and reboot jobs and the nightly machine updates of all controllers, newest first.

    Without -n, print those of the last LIST_DAYS days. A queued machine update has no start; it sorts at the start of its run.
    """
    rows=[];problems=[]
    for box in declared_controllers(args.instance):
        host=box+'-ops'
        try:
            jobs=remote('smith',host,[REMOTE_REPO+'/ansible/bin/vm-image-update','history'],timeout=60)
            if not isinstance(jobs,list) or any(not isinstance(j,dict) for j in jobs):raise RuntimeError(host+' returned an invalid job list')
            rows+=jobs
        except (RuntimeError,subprocess.SubprocessError) as error:
            problems.append('the jobs of '+host+' are not shown: '+str(error))
    order=lambda job:job.get('created_at') or job.get('run_started') or 0
    rows.sort(key=order,reverse=True)
    if args.n is None:
        since=time.time()-LIST_DAYS*86400;rows=[j for j in rows if order(j)>=since]
    else:rows=rows[:args.n]
    if rows:
        lines=[('ID','MACHINE','START','TIME','BY','DURATION','STATUS')]
        for job in rows:
            start=utc(job.get('created_at')).split() if type(job.get('created_at')) is int else ['-','-']
            took=(duration(job['finished_at']-job['created_at']) if type(job.get('finished_at')) is int and
                  type(job.get('created_at')) is int else '-')
            by=str(job.get('by') or 'manual')+(' reboot' if job.get('reboot') else '')
            lines.append((str(job.get('operation')),str(job.get('target')),*start,by,took,job_status(job)))
        table(lines)
    else:print('No update job in the last %d days.'%LIST_DAYS if args.n is None else 'No update job.')
    for problem in problems:print('kk update: '+problem,file=sys.stderr)
    return 1 if problems else 0


def cancel_job(instance,identifier):
    """Request the stop of the job, nightly run or nightly machine update IDENTIFIER on the controller that has it.

    A manual job is followed until it stops. A nightly run stops before its next machine
    update; a machine update stops at its next check, at the latest before it changes its machine.
    """
    if not re.fullmatch('[0-9a-f]{24}',identifier or ''):
        raise ValueError('--cancel needs an ID of 24 hexadecimal characters, as `kk update` and `kk log` show it')
    unread=[]
    for box in sorted(authority(instance)['controllers']):
        try:record=remote('smith',box+'-ops',[REMOTE_REPO+'/ansible/bin/vm-image-update','cancel','--operation',identifier],timeout=240)
        except (RuntimeError,subprocess.SubprocessError) as error:
            # A refusal names the job; the other controllers do not have it.
            if 'VM update: ' in str(error):raise
            unread.append(box+'-ops ('+str(error)[-200:]+')');continue
        if not isinstance(record,dict):raise RuntimeError('invalid cancel result from '+box+'-ops')
        if record.get('state')=='absent':continue
        if record.get('nightly'):
            if record.get('target'):
                say('cancel of job '+identifier+' of the nightly run '+str(record.get('run'))+' on '+box+'-ops accepted: '+
                    str(record['target'])+' stops at its next check, at the latest before it changes. Follow progress with `kk log -f '+
                    str(record['target'])+'`')
            else:
                say('cancel of the nightly '+str(record.get('kind'))+' run '+identifier+' of '+str(record.get('box'))+' on '+box+
                    '-ops accepted: it starts no further machine update, and its current update stops before it changes its '
                    'machine. An update that already changes its machine ends first. Follow progress with `kk log -f`')
            return 0
        return follow_cancel(box,identifier,record)
    raise RuntimeError('no job or nightly run with ID '+identifier+' runs on the controllers'+
                       ('; not asked: '+', '.join(unread) if unread else ''))


def follow_cancel(controller,operation,record):
    """Follow the manual job OPERATION after its cancel request until it ends."""
    box,role=str(record.get('box')),str(record.get('role','air'));target=box+'-'+role
    if record.get('state') in ('waiting','updating'):
        # The current stage, for example an image build, runs to its end; the
        # job stops at its next check, before it changes the target.
        say('cancel of job '+operation+' accepted. The current stage ends first; then the job stops before it changes '+target)
        try:code=follow(controller,target,operation,record,box,role,want='cancelled')
        except KeyboardInterrupt:
            print(flush=True)
            say('stopped following. The cancel request stays; the job stops before it changes '+target+
                '. Follow progress with `kk log -f '+target+'`');return 130
        if code:
            say('the job did not stop. Inspect with `kk status '+target+'`');return code
    else:show_stage(record,controller+'-ops '+target,describe(record,target))
    say('request it again: kk '+('reboot' if record.get('reboot') else 'update')+' '+target)
    return 0


BOOTS_SHORT=3
BOOT_ENDS={'running':'running','clean':'clean stop','no stop record':'NO STOP RECORD','unknown':'-'}


def boot_rows(machine,limit=None):
    """Return the table rows of one machine, newest boot first."""
    rows=[]
    for boot in list(reversed(machine['boots']))[:limit]:
        end=BOOT_ENDS.get(boot.get('end'),'-')
        if boot.get('end')=='clean':end+=' '+utc(boot.get('stopped_at'))
        detail=[]
        if boot.get('operation'):detail.append(str(boot.get('work'))+' '+str(boot['operation']))
        if boot.get('source')=='live':detail.append('not recorded yet')
        if boot.get('source')=='check':detail.append('seen by the nightly check')
        if boot.get('corrected'):detail.append('clock corrected')
        if boot.get('kernel'):detail.append('kernel '+str(boot['kernel']))
        rows.append((machine['target'],utc(boot.get('at')),end,'; '.join(detail)))
    return rows


def boot_history(args):
    """Print when the selected machines started, newest first. Return 1 when a source cannot be read."""
    for target in args.machines:
        if not re.fullmatch('[a-z][a-z0-9-]{0,62}',target):raise ValueError(target[:63]+' is not a machine name. '+LIST_HINT)
    # Any controller can read the boot history; the platform owner answers.
    reader=authority(args.instance)['platform_owner']
    print('---------------------- kk boots ----------------------',flush=True)
    value=remote('smith',reader+'-ops',[REMOTE_REPO+'/ansible/bin/boot-history','show',*args.machines],timeout=240)
    if not isinstance(value,dict) or not isinstance(value.get('machines'),list):raise RuntimeError('invalid boot history')
    rows=[];issues=[]
    for machine in value['machines']:
        found=boot_rows(machine,None if args.machines else BOOTS_SHORT)
        rows+=([None] if rows and found else [])+found
        if not found:rows.append((machine['target'],'-','-','no recorded boot'))
        if machine.get('error'):issues.append(machine['target']+' did not report its current boot: '+str(machine['error']))
    histories=sorted({str(m['history_error']) for m in value['machines'] if m.get('history_error')})
    issues+=['The boot history was not read from '+error for error in histories]
    section('Boots')
    table([('MACHINE','STARTED','ENDED','DETAIL'),*rows])
    section('Help')
    bullet('A dom0 records each start and each clean stop. NO STOP RECORD means a power loss, a crash or a forced reboot.')
    bullet('A VM boot is recorded by the nightly check: only the last boot before each check, and not its end.')
    if not args.machines:bullet('`kk boots MACHINE...` for all recorded boots of those machines; this list shows the newest %d of each.'%BOOTS_SHORT)
    summary(issues)
    report_footer()
    return 1 if issues else 0


# The tz database of macOS. It lists the zones of each country, the main zone first.
ZONE_TAB=Path('/usr/share/zoneinfo/zone.tab')
POWER_CUT_HEADER=('#','DAY','START (ESTIMATED)','END','DURATION (MAX, ESTIMATED)')


def box_zone(country):
    """Return the time zone of a box: the first zone that the tz database lists for its declared country."""
    try:lines=ZONE_TAB.read_text().splitlines()
    except OSError as error:raise RuntimeError('cannot read the time zones of this computer: '+str(error)) from None
    for line in lines:
        fields=line.split('\t')
        if len(fields)>=3 and fields[0]==country:return fields[2]
    raise ValueError('the country '+country+' has no time zone in '+str(ZONE_TAB))


def power_cuts(machine):
    """Return (start, end) of each dom0 boot without a clean stop, oldest first.

    The start is the last time when that boot was known to run, or None when no record gives it.
    The end is the start of the next boot. A next boot of the same update operation is the watchdog
    return of a dom0 update candidate, not a power cut; see doc/dom0-updates.md.
    """
    boots=machine['boots'];cuts=[]
    for boot,later in zip(boots,boots[1:]):
        if boot.get('operation') and boot.get('operation')==later.get('operation'):continue
        if boot.get('end')=='no stop record' and type(later.get('at')) is int:
            start=boot.get('last_alive')
            cuts.append((start if type(start) is int else None,later['at']))
    return cuts


def power_cut_rows(cuts,zone):
    """Return the table rows of the cuts in the local time of the box."""
    rows=[]
    for number,(start,end) in enumerate(cuts,1):
        until=datetime.datetime.fromtimestamp(end,zone)
        began=datetime.datetime.fromtimestamp(start,zone) if start is not None else None
        day=(began or until).strftime('%Y-%m-%d')
        rows.append((str(number),day,began.strftime('%H:%M') if began else '-',
                     until.strftime('%H:%M' if until.strftime('%Y-%m-%d')==day else '%Y-%m-%d %H:%M'),
                     duration(end-start) if began else '-'))
    return rows


def power_cut_list(args):
    """Print the power cuts of each box, oldest first, in the local time of the box. Return 1 when a source cannot be read."""
    declared=declared_boxes(args.instance)
    for box in args.boxes:
        if box not in declared:raise ValueError(box[:63]+' is not a declared box; the boxes are '+', '.join(declared))
    boxes=sorted(set(args.boxes)) or declared
    path=Path(args.instance).expanduser()/'klokast-instance.json'
    instance=air.read_json(path);zones={}
    for box in boxes:
        country=(instance['boxes'][box] or {}).get('country')
        if not isinstance(country,str) or not re.fullmatch('[A-Z]{2}',country):raise ValueError(str(path)+': '+box+' declares no country')
        zones[box]=box_zone(country)
    # Any controller can read the boot history; the platform owner answers.
    reader=authority(args.instance)['platform_owner']
    banner('kk powercuts')
    value=remote('smith',reader+'-ops',[REMOTE_REPO+'/ansible/bin/boot-history','show',*(box+'-dom0' for box in boxes)],timeout=240)
    if not isinstance(value,dict) or not isinstance(value.get('machines'),list):raise RuntimeError('invalid boot history')
    found={m.get('target'):m for m in value['machines'] if isinstance(m,dict)}
    issues=[]
    for box in boxes:
        machine=found.get(box+'-dom0',{'boots':[]})
        section(box+' ('+zones[box]+')')
        if machine.get('history_error'):issues.append('The boot history was not read from '+str(machine['history_error']))
        rows=power_cut_rows(power_cuts(machine),zoneinfo.ZoneInfo(zones[box]))
        if rows:table([POWER_CUT_HEADER,*rows])
        else:bullet('No power cut is recorded.')
    section('Help')
    bullet('A power cut is a boot of the box without a clean stop. A crash or a forced reset gives the same record; '
           'the watchdog return of a dom0 update does not show here.')
    bullet('START is the last time when the box was known to run; dom0 notes it about every 11 minutes. END is the start of the next boot.')
    summary(issues)
    report_footer()
    return 1 if issues else 0


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--instance',default=os.environ.get('KLOKAST_INSTANCE',''))
    sub=parser.add_subparsers(dest='action',required=True)
    u=sub.add_parser('update',help='request a safe VM image replacement or restart the failed job of BOX-ROLE; refuse a machine that a job or a nightly run updates',
                     description='Update one machine, all machines, or stop or list update jobs.',epilog=UPDATE_EPILOG,
                     formatter_class=argparse.RawDescriptionHelpFormatter)
    u.prog='kk update'
    u.add_argument('target',nargs='?',metavar='BOX-ROLE',help='the machine to update, for example k001-air or k001-dom0. '+LIST_HINT)
    g=u.add_mutually_exclusive_group()
    g.add_argument('--detach',action='store_true',help='request the update and return without following progress')
    g.add_argument('--cancel',metavar='ID',help='stop the job, the nightly run or the nightly machine update ID before it changes a machine; an update that changes its machine continues')
    g.add_argument('--all',action='store_true',help='start the update plan of all declared machines on the controllers, or join the plan that runs; kk log -f follows it')
    g.add_argument('--list',action='store_true',help='list the update and reboot jobs and the nightly machine updates of the last %d days, newest first'%LIST_DAYS)
    u.add_argument('-n',type=int,metavar='N',help='with --list: list the N newest jobs, of any age')
    r=sub.add_parser('reboot',help='reboot one dom0 on its accepted boot generation and verify it, like an update; restart its failed reboot job. kk update --cancel ID stops a reboot job')
    r.prog='kk reboot'
    r.add_argument('target',metavar='BOX-dom0')
    r.add_argument('--detach',action='store_true',help='request the reboot and return without following progress')
    setup=sub.add_parser('setup');setup.add_argument('--update-time',required=True)
    t=sub.add_parser('status',help='show the machines, the applications and the unfinished operations, one section of them, or the details of TARGET')
    t.prog='kk status';t.add_argument('target',nargs='?',metavar='SECTION | TARGET',
                                      help='a section ('+', '.join(STATUS_SECTIONS)+'), a machine (BOX-ROLE or BOX-dom0) or an application')
    t.add_argument('--update-time',action='store_true')
    s=sub.add_parser('restart',help='start a VM that its health check stopped, after you fixed its cause')
    s.prog='kk restart';s.add_argument('target',metavar='BOX-ROLE')
    b=sub.add_parser('boots',help='show when the machines started and how the previous boots ended')
    b.prog='kk boots';b.add_argument('machines',nargs='*',metavar='MACHINE',help='a machine (BOX-ROLE or BOX-dom0); all machines without it')
    c=sub.add_parser('powercuts',help='list the power cuts of each box, in the local time of the box')
    c.prog='kk powercuts';c.add_argument('boxes',nargs='*',metavar='BOX',help='a declared box; all boxes without it')
    v=sub.add_parser('vpn',help='test the servers of the VPN gateway and select one; the automatic selection continues')
    v.prog='kk vpn';v.add_argument('command',choices=('list',))
    v.add_argument('--box',metavar='BOX',help='the box of the gateway; needed when several boxes have a gateway')
    args=parser.parse_args(argv)
    if args.action=='update' and args.cancel is not None and args.target:u.error('--cancel ID selects the job by its ID; name no target')
    if args.action=='update' and args.n is not None and (not args.list or args.n<1):u.error('-n N needs --list and a number of 1 or more')
    if args.action=='update' and args.list and args.target:u.error('--list lists the jobs of all machines; name no target')
    if args.action=='update' and args.cancel is None and not args.list and bool(args.all)==bool(args.target):
        u.error('name one BOX-ROLE target, or use --all or --list. '+LIST_HINT)
    try:
        if args.action=='setup' or (args.action=='status' and args.update_time):
            if args.action=='status' and args.target:raise ValueError('--update-time cannot accompany a status target')
            value=args.update_time if args.action=='setup' else None
            if value and not re.fullmatch(r'([01][0-9]|2[0-3]):[0-5][0-9]',value):raise ValueError('use HH:MM in UTC, from 00:00 through 23:59')
            # The nightly time is Platform-scope desired state; the platform owner publishes it.
            owner=authority(args.instance)['platform_owner']
            result=remote('smith',owner+'-ops',[REMOTE_REPO+'/ansible/bin/platform-instance','update-time',*([value] if value else [])],timeout=600,show=True,last_json=True)
            print('Nightly updates: '+result['time']+' UTC'+(' (default)' if result.get('default') else ''))
            return 0
        if args.action=='update' and args.cancel is not None:return cancel_job(args.instance,args.cancel)
        if args.action=='update' and args.list:return update_list(args)
        if args.action=='update':return update_all(args) if args.all else image_update(args)
        if args.action=='reboot':return dom0_reboot(args)
        if args.action=='status':return status_command(args.instance,args.target)
        if args.action=='boots':return boot_history(args)
        if args.action=='powercuts':return power_cut_list(args)
        if args.action=='restart':return restart(args)
        if args.action=='vpn':return vpn_list(args)
    except (OSError,ValueError,KeyError,TypeError,RuntimeError,subprocess.SubprocessError) as error:
        print('kk '+(args.action if args.action!='setup' else 'platform setup')+': '+str(error),file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
