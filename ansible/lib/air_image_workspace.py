"""Same-machine workspace checkpoints; native history remains on retained storage."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

import codex_workspace as workspace
from codex_workspace import atomic
from codex_live import LiveRPC


def inspect():
    """Refuse running agents only. Image replacement ends every other process."""
    codex=inspect_codex()
    value=dict(codex,claude=inspect_claude(),claude_background=inspect_claude('bg'))
    inspect_work(codex)
    return value


def claude_idle(client):
    """A client that runs no turn. Claude Code writes its status after the first turn.

    Without a status, a client with a conversation can run its first turn.
    A client without one, for example on the session picker, has nothing to lose.
    A client that waits but wrote no message since it started has started no
    turn: it shows a dialog before its first message, for example "Resume this
    conversation?" after a workspace restore. Its pane restores it again.
    """
    if not client['session']:return False
    if client['status']=='idle':return True
    if client['status']=='unknown':return not workspace.claude_transcript(client['session'])
    return (client['status']=='waiting' and client.get('started') is not None and
            not workspace.claude_message_since(client['session'],client['started']))


def inspect_claude(kind='interactive'):
    from air_workspace import claude_clients, processes
    rows=processes(os.geteuid());clients=claude_clients(rows)
    blocked=[(pid,c) for pid,c in sorted(clients.items()) if not claude_idle(c)]
    if blocked:
        panes=tmux_panes()
        blocked=['PID %d %s %s'%(pid,claude_window(pid,rows,panes),claude_activity(c)) for pid,c in blocked]
        raise RuntimeError('Claude Code discussion is active or needs attention: '+', '.join(blocked)+
                           '; answer or close it')
    return sorted(c['session'] for c in clients.values() if c['kind']==kind)


def inspect_work(codex):
    from air_workspace import agent_work, claude_clients, processes
    rows=processes(os.geteuid());clients=claude_clients(rows)
    work=agent_work(rows,clients,codex['threads'],codex.get('fork_parents',[]),os.getpid())
    if not work:return
    panes=tmux_panes()
    def label(pid,owner):
        name=''.join(c for c in rows[pid]['name'] if c.isprintable())[:16]
        if owner is None:return 'PID %d %s is a Codex run without an open discussion'%(pid,name)
        where='in a background session' if clients[owner]['kind']=='bg' else claude_window(owner,rows,panes)
        return 'PID %d %s runs for Claude Code PID %d %s'%(pid,name,owner,where)
    raise RuntimeError('agent work runs outside a turn: '+', '.join(label(*w) for w in work[:3])+
                       (' and %d more'%(len(work)-3) if len(work)>3 else '')+'; wait for it or stop it')


def stop_claude_background():
    # Background sessions have no tmux pane to restore. Their transcripts stay
    # on retained storage; `claude --resume` reopens them.
    result=subprocess.run([workspace.CLAUDE_BINARY,'daemon','stop','--any'],capture_output=True,text=True,timeout=90)
    if result.returncode:
        raise RuntimeError('cannot stop idle Claude Code background sessions: '+result.stderr.strip()[-400:])


def stop_claude_clients(sessions):
    """End idle interactive clients outside the workspace; their transcripts stay for `claude --resume`."""
    from air_workspace import claude_clients, processes
    for pid,client in claude_clients(processes(os.geteuid())).items():
        if client['session'] in sessions and client['kind']=='interactive':
            try:os.kill(pid,signal.SIGTERM)
            except ProcessLookupError:pass


def inspect_codex():
    binary=workspace.codex_binary()
    try:
        daemon=json.loads(subprocess.check_output([binary,'app-server','daemon','version'],text=True,stderr=subprocess.PIPE,timeout=15))
    except subprocess.CalledProcessError:
        if workspace.live_writers():raise RuntimeError('Codex control is unavailable while native writers exist')
        subprocess.check_output([binary,'--version'],text=True,timeout=15)
        return {'threads':[], 'latest':0}
    if daemon.get('status')!='running':
        return {'threads':[], 'latest':0}
    with LiveRPC(binary) as rpc:
        threads=workspace.loaded(rpc)
        blocked=[t for t in threads if t.get('status',{}).get('type')!='idle']
        if blocked:
            panes=tmux_panes()
            raise RuntimeError('Codex discussion is active or needs attention: '+', '.join(
                codex_window(t,panes)+' '+codex_activity(t.get('status',{})) for t in blocked)+'; answer or close it')
        for thread in threads:
            jobs=rpc.call('thread/backgroundTerminals/list',{'threadId':thread['id']})
            if jobs.get('data') or jobs.get('nextCursor'):
                raise RuntimeError('Codex has background terminals: '+codex_window(thread,tmux_panes()))
    # A forked TUI keeps its parent's ID in argv after it loads the new thread.
    return {'threads':[t['id'] for t in threads],
            'fork_parents':sorted({t['forkedFromId'] for t in threads if t.get('forkedFromId')}),
            'latest':max([t.get('updatedAt',0) for t in threads]+[0])}



def tmux_panes():
    """Pane process, window and title of each tmux pane; a refusal names its window."""
    result=workspace.tmux('list-panes','-a','-F',
        '#{pane_pid}\t#{session_name}:#{window_index}\t#{window_name}\t#{pane_current_path}\t#{pane_title}\t#{session_attached}',
        check=False)
    if result.returncode:return []
    return [row for row in (line.split('\t') for line in result.stdout.splitlines()) if len(row)==6]


def window_label(row):
    name=''.join(c for c in row[2] if c.isprintable())[:40]
    if row[5]!='0':return 'tmux window %s "%s"'%(row[1],name)
    # A detached session does not show in the user's terminal; name the command that shows it.
    session=''.join(c for c in row[1].rpartition(':')[0] if c.isprintable())[:40]
    return 'tmux window %s "%s" of detached session "%s" (tmux attach -t %s)'%(row[1],name,session,session)


def codex_window(thread,panes):
    name,cwd=thread.get('name'),thread.get('cwd')
    for row in panes:
        if name and cwd==row[3] and row[4].endswith(name+' | '+Path(cwd).name):return window_label(row)
    return 'discussion %s (no tmux window)'%str(thread.get('id',''))[:8]


def claude_activity(client):
    if not client['session']:return 'has no session record'
    # A client writes its status after its first turn.
    if client['status']=='unknown':return 'records no status yet and has a conversation: its first turn can run'
    return 'is '+''.join(c for c in client['status'] if c.isprintable())[:40]


def claude_window(pid,rows,panes):
    windows={row[0]:row for row in panes}
    for _ in range(16):
        if str(pid) in windows:return 'in '+window_label(windows[str(pid)])
        pid=rows.get(pid,{}).get('parent')
        if not pid:break
    return '(no tmux window)'


def codex_activity(status):
    flags=status.get('activeFlags') or []
    if 'waitingOnApproval' in flags:return 'waits for an approval'
    if 'waitingOnUserInput' in flags:return 'waits for an answer'
    return {'active':'runs a turn','systemError':'stopped on a system error',
            'notLoaded':'is not loaded'}.get(status.get('type'),'has unknown status '+str(status.get('type'))[:40])

def stop_daemon(binary):
    # The native CLI writes its own JSON status. Keep the workspace protocol's
    # stdout limited to the single result emitted by main().
    result=subprocess.run([binary,'app-server','daemon','stop'],capture_output=True,text=True,timeout=90)
    if result.returncode:
        raise RuntimeError('cannot stop the idle Codex daemon: '+result.stderr.strip()[-400:])


def checkpoint(operation):
    path=workspace.ROOT/'workspaces'/operation/'image.json'
    if path.exists():
        saved=json.loads(path.read_text())
        if saved['phase']=='closed':return saved
        if saved['phase']=='closing':
            observed=inspect();background=observed.get('claude_background',[])
            if observed['threads'] or set(observed['claude'])&pane_claude(saved['workspace']):
                raise RuntimeError('interrupted closure still has native writers; preserve the checkpoint')
            if background:stop_claude_background()
            outside=set(observed['claude'])
            if outside:stop_claude_clients(outside)
            wait_closed(set(background)|outside)
            discard_previous_start(path.parent)
            saved['phase']='closed';atomic(path,saved);return saved
    # A resumed operation replaces the image again. Refuse before closing
    # panes if its previous start did not finish.
    previous_start(path.parent)
    observed=inspect();background=observed.get('claude_background',[])
    value=workspace.inventory(operation)
    # A native fork keeps its idle parent loaded without a pane. Its history
    # stays on disk; the open child is the discussion to resume.
    if set(observed['threads'])-set(value['discussions'])-set(observed.get('fork_parents',[])):
        raise RuntimeError('Codex has discussions outside the saved tmux workspace')
    # A Claude Code client without a conversation has no discussion; closing
    # it loses nothing. An idle client outside tmux ends with the old VM; its
    # transcript stays for `claude --resume`.
    unused=set(value.get('claude_unused',[]));clients=pane_claude(value)
    rows=[p for s in value['sessions'] for w in s['windows'] for p in w['panes']]
    panes=[p['source_pane'] for p in rows if p['discussion']]
    claude=[p['source_pane'] for p in rows if p.get('claude') or p.get('claude_unused')]
    with workspace.frozen_tuis(panes),workspace.frozen_tuis(claude,'claude'):
        # Check again after preventing TUI input; never interrupt a turn.
        fenced=inspect()
        if (set(fenced['claude'])!=set(observed['claude']) or
                fenced.get('claude_background',[])!=background or
                any(workspace.claude_transcript(sid) for sid in unused)):
            raise RuntimeError('Claude Code discussions changed while fencing; retry when they are idle')
        saved={'phase':'closing','workspace':value,'boot_id':current_boot()}
        if background:saved['claude_background']=background
        atomic(path,saved)
        # This checkpoint replaces the live record of this boot, and the
        # records of earlier boots wait for the next login; see record.
        with live_lock():
            consume(saved['boot_id']);(live()/(saved['boot_id']+'.json')).unlink(missing_ok=True)
        # The previous start receipt describes the previous checkpoint. If it
        # stays, restore only verifies the new workspace and never starts it.
        discard_previous_start(path.parent)
        stop_daemon(workspace.codex_binary())
        # Claude Code appends each message to its transcript. Closing the
        # idle pane ends the client; native --resume continues it later.
        for p in rows:
            if p['discussion'] or p.get('claude') or p.get('claude_unused'):
                workspace.tmux('respawn-pane','-k','-t',p['source_pane'],'-c',p['cwd'],'/bin/bash -l')
        if background:stop_claude_background()
        outside=set(fenced['claude'])-clients
        if outside:stop_claude_clients(outside)
    wait_closed(clients|outside|set(value.get('claude',[]))|set(background))
    saved['phase']='closed';atomic(path,saved)
    return saved


def pane_claude(value):
    """The Claude Code client of each workspace pane. A client that parked its conversation resumes another session."""
    rows=[p for s in value['sessions'] for w in s['windows'] for p in w['panes']]
    return {p.get('claude_client',p['claude']) for p in rows if p.get('claude')}|set(value.get('claude_unused',[]))


def previous_start(directory):
    receipt=directory/'restored.json'
    if not receipt.exists():return None
    if json.loads(receipt.read_text()).get('phase')!='complete':
        raise RuntimeError('the previous workspace start did not finish; preserve recovery state')
    return receipt


def discard_previous_start(directory):
    receipt=previous_start(directory)
    if receipt:receipt.unlink()


def wait_closed(sessions):
    deadline=time.monotonic()+30
    while sessions&workspace.claude_live():
        if time.monotonic()>=deadline:raise RuntimeError('a closed Claude Code client is still running; preserve the checkpoint')
        time.sleep(0.5)


def restore(operation):
    path=workspace.ROOT/'workspaces'/operation/'image.json'
    # The runner closure decides whether a missing checkpoint is a defect.
    if not path.exists():return {'restored':False}
    saved=json.loads(path.read_text())
    if saved['phase'] not in ('closed','restored'):raise RuntimeError('workspace checkpoint did not finish; preserve recovery state')
    receipt=path.parent/'restored.json'
    if saved['phase']!='restored' and not receipt.exists():
        select_image_package()
    result=workspace.restore(saved['workspace'],operation)
    saved['phase']='restored';atomic(path,saved)
    return result


def select_image_package():
    """Select verified image bytes only after the old runtime has stopped."""
    record=json.loads(Path('/etc/klokast-codex.json').read_text())
    def version(v):return tuple(map(int,v.split('.')))
    target=workspace.HOME/'packages/app-server-daemon/current'
    if (target/'bin/codex').exists():
        old=subprocess.check_output([str(target/'bin/codex'),'--version'],text=True,timeout=15).strip().split()[-1]
        if version(old)>version(record['version']):raise RuntimeError('image would downgrade a retained Codex package')
    stop_daemon(workspace.CODEX)
    # The retained Codex home names its app-server package; it is the image package.
    target.parent.mkdir(parents=True,exist_ok=True)
    if target.exists() and not target.is_symlink():raise RuntimeError('unmanaged Codex path requires explicit recovery: '+str(target))
    temporary=target.with_name(target.name+'.image-selection')
    if temporary.is_symlink():temporary.unlink()
    temporary.symlink_to('/opt/codex');temporary.replace(target)
    settings=workspace.HOME/'app-server-daemon/settings.json'
    value=json.loads(settings.read_text()) if settings.exists() else {}
    value.setdefault('updater',{})['autoUpdateEnabled']=False
    atomic(settings,value)


# The live record of each boot: the workspace that returns after an unplanned
# stop, for example a power cut. See doc/airunner.md#unplanned-stop.
def live():
    return workspace.ROOT/'live'


RUNLEVEL=Path('/run/openrc/softlevel')
UUID=re.compile('[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def current_boot():
    boot=workspace.BOOT_ID.read_text().strip()
    if not UUID.fullmatch(boot):raise RuntimeError('unsupported boot ID: '+boot[:40])
    return boot


def recovery_operation(boot):
    """The workspace operation that restores the record of `boot`."""
    return boot.replace('-','')[:24]


@contextlib.contextmanager
def live_lock(merge=False):
    """Hold the lock of the live record. Yield whether this writer holds it.

    A tmux event gives no data, so one writer that takes its inventory after
    the event records it. A restore makes many events at once: with `merge`,
    a writer yields False when another `merge` writer waits for the lock and
    has not taken its inventory yet. Without this, the writers waited in a
    queue on a busy runner for more than 20 seconds.
    """
    live().mkdir(parents=True,exist_ok=True,mode=0o700)
    fd=os.open(live()/'.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    waiting=None
    try:
        if merge:
            waiting=os.open(live()/'.waiting',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
            try:fcntl.flock(waiting,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                yield False;return
        deadline=time.monotonic()+20
        while True:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
            except BlockingIOError:
                if time.monotonic()>=deadline:raise RuntimeError('another writer holds the workspace record lock for 20 seconds: '+str(live()/'.lock'))
                time.sleep(0.1)
        # The next event after this point needs a new inventory: let its writer wait.
        if waiting is not None:os.close(waiting);waiting=None
        yield True
    finally:
        os.close(fd)
        if waiting is not None:os.close(waiting)


def hook_event(text):
    """The pane change of a Claude Code SessionStart or SessionEnd hook, or None when there is none."""
    value=json.loads(text)
    sid,event=value.get('session_id'),value.get('hook_event_name')
    if not isinstance(sid,str) or not UUID.fullmatch(sid):raise RuntimeError('the Claude Code hook gave no session ID')
    pane=os.environ.get('TMUX_PANE','')
    if event=='SessionStart':
        return {'started':{pane:sid} if re.fullmatch('%[0-9]{1,6}',pane) else {},'ended':set()}
    # 'other' is a signal, for example the stop of the VM: the discussion stays in the record.
    if event=='SessionEnd' and value.get('reason')!='other':
        return {'started':{},'ended':{sid}}
    return None


def record(hook=None):
    """Write the workspace of this boot to the live record. Return whether it was written.

    A planned stop owns the workspace from its checkpoint until the old VM
    stops, and a shutdown ends each client: neither changes the record.
    """
    from air_workspace import closure
    boot=current_boot()
    held=closure()
    if held:
        saved=workspace.ROOT/'workspaces'/held['operation']/'image.json'
        if saved.exists() and json.loads(saved.read_text()).get('boot_id')==boot:return False
    if RUNLEVEL.exists() and RUNLEVEL.read_text().strip() in ('shutdown','reboot'):return False
    change={'started':{},'ended':set()}
    if hook is not None:
        change=hook_event(hook)
        if change is None:return False
    # A Claude Code hook gives the session that starts or ends; no other writer has it.
    with live_lock(merge=hook is None) as writer:
        if not writer:return False
        value=workspace.inventory(recovery_operation(boot),record=change)
        atomic(live()/(boot+'.json'),{'boot_id':boot,'workspace':value})
    return True


def consume(boot):
    """Turn the records of earlier boots into pending workspace saves. Hold live_lock."""
    found=[p for p in live().glob('*.json') if p.stem!=boot]
    for path in sorted(found,key=lambda p:p.stat().st_mtime):
        saved=json.loads(path.read_text())
        target=workspace.ROOT/'workspaces'/saved['workspace']['operation']/'image.json'
        # Never replace a save: a resumed recovery keeps its own state.
        if not target.exists():
            atomic(target,{'phase':'closed','stop':'unplanned','boot_id':saved['boot_id'],'workspace':saved['workspace']})
        path.unlink()


def unopened(value):
    """The saved workspace without the discussions that cannot or need not start again.

    A discussion that already runs stays where it is, and a Claude Code
    session without a conversation has nothing to resume: their panes
    restore as shells.
    """
    claude=workspace.claude_live();codex=workspace.live_writers() if value['discussions'] else set()
    value=json.loads(json.dumps(value))
    for s in value['sessions']:
        for w in s['windows']:
            for p in w['panes']:
                if p.get('claude') and (p['claude'] in claude or not workspace.claude_transcript(p['claude'])):
                    del p['claude']
                if p['discussion'] in codex:p['discussion']=None
    panes=[p for s in value['sessions'] for w in s['windows'] for p in w['panes']]
    value['claude']=sorted(p['claude'] for p in panes if p.get('claude'))
    value['discussions']=sorted(p['discussion'] for p in panes if p['discussion'])
    return value


def recover():
    """Start again the workspace of a boot that ended without a planned checkpoint.

    A failed start keeps its save and is not repeated; the error names the
    discussions to open with their native resume command.
    """
    boot=current_boot()
    with live_lock():consume(boot)
    restored=[]
    for path in sorted((workspace.ROOT/'workspaces').glob('*/image.json')):
        saved=json.loads(path.read_text())
        if saved.get('stop')!='unplanned' or saved['phase']!='closed':continue
        value=unopened(saved['workspace'])
        windows=sum(len(s['windows']) for s in value['sessions'])
        if windows:
            print('air workspace: starting again the %d tmux windows and %d discussions that were open when boot %s '
                  'stopped without a checkpoint' % (windows,len(value['claude'])+len(value['discussions']),saved['boot_id']),
                  file=sys.stderr,flush=True)
            try:
                workspace.restore(value,value['operation'])
            except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as error:
                saved['phase']='failed';saved['error']=str(error);atomic(path,saved)
                ids=value['claude']+value['discussions']
                raise RuntimeError('the workspace of boot '+saved['boot_id']+' did not start again: '+str(error)+
                                   '. Its save: '+str(path)+('. Open its discussions with claude --resume or codex resume: '+
                                   ', '.join(ids) if ids else '')) from error
            restored.append(value['operation'])
        saved['phase']='restored';atomic(path,saved)
    return {'restored':restored}


def main():
    import argparse
    p=argparse.ArgumentParser();p.add_argument('action',choices=('inspect','checkpoint','restore','record','recover'))
    p.add_argument('--operation');p.add_argument('--claude-hook',action='store_true');args=p.parse_args()
    if args.action=='record':
        # A hook gives its event on stdin; tmux hooks give none. Nothing goes to stdout:
        # tmux shows the output of a hook in the pane, and Claude Code adds it to the conversation.
        record(sys.stdin.read(65536) if args.claude_hook else None);return
    if args.action=='recover':
        print(json.dumps(recover()));return
    if args.action!='inspect':
        if not args.operation or not re.fullmatch('[0-9a-f]{24}',args.operation):raise RuntimeError('invalid image workspace operation')
    print(json.dumps(inspect() if args.action=='inspect' else globals()[args.action](args.operation)))


if __name__=='__main__':
    try:main()
    except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as error:
        print('AIR image workspace: '+str(error),file=sys.stderr);sys.exit(1)
