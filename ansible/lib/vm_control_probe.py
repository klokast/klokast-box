"""Bounded infrastructure health and conservative runner activity checks."""
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'roles/vm-template-builder/files'))
from vm_controller_state import PROVIDER_FILES
import vm_control_personalize as finalizer
import vm_lifecycle_roles as vm_roles

REPO = Path(__file__).resolve().parents[2]
# The controller paths that the probe reads on an ops root. The finalizer
# writes the rendered files and installs the tree; doc/controller.md#controller-checks.
CONTROLLER = {'public': str(finalizer.PUBLIC), 'instance': '/home/smith/private/klokast/instance',
              'tree': finalizer.TREE_FILES, 'rendered': sorted('/' + v for v in finalizer.OPS_FILES),
              'commands': ['ansible-inventory', 'ansible-playbook', 'doas', 'git', 'jq', 'openssl', 'platform-known-hosts',
                           'platform-tailscale-ssh', 'podman', 'python3', 'skopeo', 'tailscale'],
              # Codex belongs on the runner; the controller had a GitHub deploy key before the Instance key.
              'absent': ['/usr/bin/codex', '/usr/local/bin/codex', '/opt/codex', '/usr/local/lib/node_modules/@openai/codex',
                         '/home/smith/.local/bin/codex', '/home/smith/.npm-global/bin/codex',
                         '/home/smith/.ssh/github-klokast-box', '/home/smith/.ssh/github-klokast-box.pub']}

PROBE = r'''
import fcntl,grp,hashlib,json,os,pathlib,pwd,subprocess
P=pathlib.Path
def run(argv):
 p=subprocess.run(argv,capture_output=True,text=True,timeout=45)
 if p.returncode or len(p.stdout)>1024*1024:raise RuntimeError('infrastructure probe failed: '+argv[0])
 return p.stdout
def sha(path):
 p=P(path)
 if p.is_symlink() or not p.is_file():raise RuntimeError('required regular infrastructure file is absent: '+path)
 return hashlib.sha512(p.read_bytes()).hexdigest()
role=ROLE
def native(argv,user=None):
 env={'PATH':'/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C.UTF-8'}
 if user:env.update(HOME='/home/smith',GIT_CONFIG_GLOBAL='/dev/null',GIT_CONFIG_NOSYSTEM='1')
 p=subprocess.run(argv,capture_output=True,text=True,timeout=60,env=env,cwd='/',
                  **({'user':user[0],'group':user[1],'extra_groups':[]} if user else {}))
 if p.returncode:raise RuntimeError(' '.join(argv)+' failed with exit status '+str(p.returncode)+': '+(p.stderr or p.stdout).strip()[-500:])
 return p.stdout
def described(path):
 p=P(path)
 if p.is_symlink() or not p.is_file():return None
 info=p.stat()
 return {'sha512':hashlib.sha512(p.read_bytes()).hexdigest(),'mode':format(info.st_mode&0o7777,'04o'),'uid':info.st_uid,'gid':info.st_gid}
def checkout(path,smith):
 git=['git','-c','core.hooksPath=/dev/null','-c','core.fsmonitor=false','-C',path]
 return {'head':native(git+['rev-parse','HEAD'],smith).strip(),'origin':native(git+['remote','get-url','origin'],smith).strip(),
         'clean':not native(git+['status','--porcelain'],smith).strip()}
def tree_differences(public):
 # The rule of vm_control_personalize.install_tree: each installed file is its checkout source, as root.
 value=json.loads(P(public,CONTROLLER['tree']).read_text());differs=[];count=0
 def compare(source,destination,mode):
  nonlocal count;count+=1
  src=P(public,source);installed=described(destination)
  if (os.path.realpath(src)!=str(src) or not src.is_file() or installed is None or installed['uid'] or installed['gid'] or
      installed['mode']!=mode or installed['sha512']!=hashlib.sha512(src.read_bytes()).hexdigest()):differs.append(destination)
 for entry in value['files']:compare(entry['source'],entry['destination'],entry['mode'])
 for entry in value['modules']:
  names={v.name for v in P(public,entry['source']).glob('*.py')}
  for name in sorted(names):compare(entry['source']+'/'+name,entry['destination']+'/'+name,'0644')
  differs.extend(sorted(str(v) for v in P(entry['destination']).glob('*.py') if v.name not in names))
 for name in value['boot_services']:
  link='/etc/runlevels/boot/'+name
  if not os.path.islink(link) or os.readlink(link)!='/etc/init.d/'+name:differs.append(link)
 return {'count':count,'differs':differs[:20],'differ_count':len(differs)}
def controller_state(smith):
 # Each value and check of the controller after boot; an error is reported, not raised, so a
 # probe of an older root still answers (doc/controller.md#controller-checks).
 state={'checks':{}}
 def check(name,action):
  try:
   value=action()
   state['checks'][name]=None
   return value
  except Exception as error:
   state['checks'][name]=type(error).__name__+': '+str(error)[-500:]
 box=os.uname().nodename[:-4]
 state['public']=check('public',lambda:checkout(CONTROLLER['public'],smith))
 state['instance']=check('instance',lambda:checkout(CONTROLLER['instance'],smith))
 state['tree']=check('tree',lambda:tree_differences(CONTROLLER['public']))
 state['rendered']={path:described(path) for path in CONTROLLER['rendered']}
 link='/usr/local/share/klokast/ansible/current'
 state['collection']=os.readlink(link) if os.path.islink(link) else None
 state['alpine_country']=check('alpine',lambda:json.loads(P('/var/lib/klokast/download-sources/alpine.json').read_text())['country'])
 check('network',lambda:native(['python3','/usr/local/libexec/klokast/ops_network_guest.py','verify']))
 check('retained_data',lambda:native(['python3','/usr/local/libexec/vm_ops_data.py','--box',box,'--verify']))
 def system():
  if 'ID=alpine' not in P('/etc/os-release').read_text().splitlines():raise RuntimeError('/etc/os-release does not name Alpine')
  if not P('/lib/modules',os.uname().release,'modules.dep').stat().st_size:raise RuntimeError('modules.dep of the running kernel is empty')
  import shutil
  missing=[v for v in CONTROLLER['commands'] if not shutil.which(v,path='/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin')]
  if missing:raise RuntimeError('commands are absent: '+', '.join(missing))
  found=[v for v in CONTROLLER['absent'] if os.path.lexists(v)]
  if found:raise RuntimeError('files that belong to no controller are present: '+', '.join(found))
 check('system',system)
 check('modules',lambda:native(['python3','-B','-c',"import sys; sys.path.insert(0,'/usr/local/lib/klokast'); import bcrypt, tailscale_distsign; "
                                "from app_support.tailscale_ssh import ansible_environment; ansible_environment({})"]))
 def ssh_policy():
  effective=native(['ssh','-G','controller-policy-check.invalid'],smith).splitlines()
  wanted=[v for v in P(CONTROLLER['public'],'ansible/lib/ssh-crypto-policy.conf').read_text().splitlines() if v and not v.startswith('#')]
  missing=[v for v in wanted if v.split(' ',1)[0].lower()+' '+v.split(' ',1)[1] not in effective]
  if missing:raise RuntimeError('the SSH client does not apply: '+'; '.join(missing))
 check('ssh_policy',ssh_policy)
 def deployment():
  if json.loads(P('/etc/klokast/deployment.json').read_text())!={'schema_version':1,'lifecycle':'development'}:
   raise RuntimeError('/etc/klokast/deployment.json does not declare the development lifecycle')
 check('deployment',deployment)
 # Run as smith: the checkout is writable by smith, so its code never runs as root here.
 check('checkout_modules',lambda:native(['python3','-B','-c',"import sys; sys.path.insert(0,'"+CONTROLLER['public']+"/ansible/lib'); "
       "import platform_resource_model, platform_resource_guests, platform_resource_compiler, platform_resource_runtime, "
       "platform_update_images, vpn_egress_provisioning, vm_service_updates, vm_service_runtime, vm_service_execution, klokast_instance"],smith))
 check('instance_valid',lambda:native(['/usr/local/bin/klokast','check','--instance',CONTROLLER['instance'],'--json'],smith))
 # doc/cryptography.md#rollout: each Tailscale SSH peer has a usable RSA host key.
 check('known_hosts',lambda:native(['python3','/usr/local/bin/platform-known-hosts','--check'],smith))
 return state
tail=json.loads(run(['tailscale','status','--json']))
names=('neo','smith','minion') if role=='ops' else ('neo','agent')
accounts={n:[pwd.getpwnam(n).pw_uid,pwd.getpwnam(n).pw_gid] for n in names}
packages={}
for block in P('/lib/apk/db/installed').read_text().strip().split('\n\n'):
 fields={v[0]:v[2:] for v in block.splitlines() if v.startswith(('P:','V:'))}
 if set(fields)!={'P','V'} or fields['P'] in packages:raise RuntimeError('ambiguous package manifest')
 packages[fields['P']]=fields['V']
mounts=[v.split() for v in P('/proc/mounts').read_text().splitlines()]
root=[v for v in mounts if v[1]=='/']
# A disposable controller root (OPS-1) is a tmpfs overlay over the read-only root disk.
disposable=len(root)==1 and root[0][2]=='overlay'
if disposable:root=[v for v in mounts if v[1]=='/media/root-ro']
if len(root)!=1 or root[0][0] not in ('/dev/xvda','/dev/xvda3'):raise RuntimeError('unsupported infrastructure root')
if disposable and 'ro' not in root[0][3].split(','):raise RuntimeError('the disposable root disk is not mounted read-only')
data=[v for v in mounts if v[1]=='/srv/retained']
retained=None
if data:
 if len(data)!=1 or data[0][2]!='ext4':raise RuntimeError('unexpected infrastructure data mount')
 retained=run(['blkid',data[0][0]]).strip()
marker=P('/etc/klokast-'+role+'-storage.json')
storage=json.loads(run(['python3','/usr/local/libexec/vm_infrastructure_storage.py','--verify'])) if marker.exists() else None
identity={'hostname':os.uname().nodename,'tailscale_id':tail['Self']['ID'],
 'tailscale_hostname':tail['Self']['HostName'],'tailscale_tags':sorted(tail['Self'].get('Tags',[])),
 'tailscale_key':tail['Self']['PublicKey'],
 'machine_id':sha('/etc/machine-id') if P('/etc/machine-id').exists() else None,
 'ssh_keys':{p.name:sha(str(p)) for p in sorted(P('/etc/ssh').glob('ssh_host_*_key.pub'))}}
busy=[]
if role=='air':
 activity=json.loads(run(['/usr/local/bin/klokast-air-workspace','status']))
 busy=activity['busy_pids']
 if 'wheel' in run(['id','-Gn','agent']).split():raise RuntimeError('agent must remain unprivileged')
 tool=json.loads(P('/etc/klokast-codex.json').read_text())
 if run(['/usr/local/bin/codex','--version']).strip()!='codex-cli '+tool['version']:raise RuntimeError('runner Codex artifact differs')
 if P('/etc/klokast-claude.json').exists():
  tool=json.loads(P('/etc/klokast-claude.json').read_text())
  if run(['/usr/local/bin/claude','--version']).strip()!=tool['version'].rsplit('-r',1)[0]+' (Claude Code)':raise RuntimeError('runner Claude Code artifact differs')
 if P('/etc/runlevels/default/sshd').exists():raise RuntimeError('runner bootstrap listener remains enabled')
else:
 credentials={}
 for relative in PROVIDER_FILES:
  path=P('/'+relative)
  if not os.path.lexists(path):continue
  info=path.lstat()
  expected=accounts['smith'] if relative.startswith('home/smith/') else [0,0]
  if [info.st_uid,info.st_gid]!=expected or info.st_mode&0o777!=0o600:raise RuntimeError('controller credential metadata differs: '+relative)
  credentials[relative]={'sha512':sha(str(path)),'uid':info.st_uid,'gid':info.st_gid,'mode':info.st_mode&0o777}
 with P('/var/lib/klokast/updates/discovery/build.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
 guard=json.loads(run(['/usr/local/sbin/klokast-controller-guard','--status','--json']))
 if not guard.get('configured') or guard.get('schema_version')!=2:raise RuntimeError('controller target is not a configured controller: '+str(guard.get('error','')))
 controller=controller_state(accounts['smith'])
 identity['instance_read_key']=sha('/home/smith/.ssh/github-klokast-instance.pub')
 # The entries that the boots of this root removed from the bound retained directories.
 removed_record=P('/var/lib/klokast/retained-removed.jsonl')
 removed_text=removed_record.read_text() if removed_record.is_file() and not removed_record.is_symlink() else ''
 if len(removed_text)>65536:raise RuntimeError('the retained removal record is larger than 64 KiB: '+str(removed_record))
 retained_removed=sorted({n for v in removed_text.splitlines() for n in json.loads(v)['removed']})
 # Only a controller that was created with an OpenSSH server has this file.
 identity['recovery_keys']=sha('/home/smith/.ssh/authorized_keys') if P('/home/smith/.ssh/authorized_keys').exists() else None
for name in names:
 if (len([u for u in pwd.getpwall() if u.pw_uid==accounts[name][0]])!=1 or
     len([g for g in grp.getgrall() if g.gr_gid==accounts[name][1]])!=1 or
     grp.getgrgid(accounts[name][1]).gr_name!=name):raise RuntimeError('ambiguous infrastructure account')
allowed={'/','/boot','/srv/retained','/var/lib/klokast/download-sources'}
if disposable:allowed.add('/media/root-ro')
if role=='air':allowed.add('/home/agent/.codex-archives')
if storage:allowed.update(json.loads(marker.read_text())['bindings'])
if any(v[0].startswith('/dev/') and v[1] not in allowed for v in mounts):raise RuntimeError('unrecorded infrastructure persistent mount')
run(['nft','-c','-f','/etc/nftables.nft'])
result={'identity':identity,'accounts':accounts,'root_partition':'3' if root[0][0].endswith('3') else '','disposable_root':disposable,
 'retained_uuid':retained,'persistent_storage':storage,'busy_pids':sorted(busy),
 'bootstrap_dns':json.loads(P('/etc/klokast-infrastructure.json').read_text())['configuration'].get('bootstrap_dns',['1.1.1.1','8.8.8.8']) if P('/etc/klokast-infrastructure.json').is_file() else None,
 'source_files':{n:sha('/'+n) for n in ('etc/passwd','etc/group')},
 'kernel':os.uname().release,'kernel_modules':P('/lib/modules/'+os.uname().release).is_dir(),
 'packages_sha512':hashlib.sha512(json.dumps(packages,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
 'boot_id':P('/proc/sys/kernel/random/boot_id').read_text().strip(),
 'xen_uuid':P('/sys/hypervisor/uuid').read_text().strip(),'online':tail['BackendState']=='Running',
 'firewall':bool(run(['nft','list','ruleset']).strip()),'service':True,
 'workloads':{'running':[],'containers':[],'images':[],'volumes':[]}}
if role=='ops':result.update(guard=guard,credentials=credentials,controller=controller,retained_removed=retained_removed)
else:result['activity']=activity
print(json.dumps(result,sort_keys=True))
'''


def probe(box, role, *, repair=False):
    if not re.fullmatch('[a-z0-9][a-z0-9-]{0,30}',box) or vm_roles.kind(role) not in vm_roles.INFRASTRUCTURE:
        raise RuntimeError('invalid infrastructure probe target')
    user='smith' if role=='ops' else 'neo'
    result=subprocess.run(['tailscale','ssh',user+'@'+box+'-'+role,'doas','-n','python3','-'],
                          input='ROLE = '+repr(vm_roles.kind(role))+'\nPROVIDER_FILES = '+repr(PROVIDER_FILES)+'\nCONTROLLER = '+repr(CONTROLLER)+'\n'+PROBE,text=True,capture_output=True,timeout=180)
    if result.returncode or len(result.stdout)>1024*1024:
        raise RuntimeError('infrastructure health probe failed for '+box+'-'+role+': '+result.stderr[-1000:])
    value=json.loads(result.stdout)
    if value['identity']['hostname']!=box+'-'+role or value['identity']['tailscale_hostname']!=box+'-'+role or not value['online']:
        raise RuntimeError('infrastructure machine identity or connectivity differs')
    expected=['tag:airunner'] if vm_roles.is_runner(role) else ['tag:ops']
    if value['identity']['tailscale_tags']!=expected:raise RuntimeError('infrastructure Tailnet tags differ')
    from vm_service_probe import filesystem_uuid
    value['retained_uuid']=filesystem_uuid(value['retained_uuid'])
    return value


def verify(before, after, state, *, unfinished=True, sources=None):
    """Compare the probe of a root with its operation.

    SOURCES is for a controller that already runs: the approved public and Instance commits of the guardian
    (doc/controller.md#running-controller). A new root has none: it must have the frozen commits.
    """
    config=state['requested_configuration']
    if before is None:
        # A creation has no earlier generation: the frozen inputs give the accounts,
        # and the reboot check keeps the new identity (doc/platform-updates.md#vm-creation).
        if not config.get('creation'):
            raise RuntimeError('only a creation has no evidence of an earlier generation')
        before={'identity':after['identity'],'accounts':config['accounts']}
    expected={'kind':'klokast.infrastructure-storage.v1','box':state['box'],'role':vm_roles.kind(state['role']),
              'filesystem_uuid':state['data_uuid'],'accounts':before['accounts']}
    if (after['identity']!=before['identity'] or after['accounts']!=before['accounts'] or
            after['persistent_storage']!=expected or after['retained_uuid']!=state['data_uuid'] or
            after['xen_uuid']!=state['new_uuid']):
        raise RuntimeError('infrastructure identity, accounts or retained data changed')
    if state['role']=='ops' and after['guard'].get('guardians',{}).get(state['box'])!=config['guardian']:
        raise RuntimeError('controller authority changed during replacement: '+state['box']+'-ops names another guardian')
    if state['role']=='ops' and 'credentials' in before and after.get('credentials')!=before['credentials']:
        raise RuntimeError('same-controller credential content, ownership or permissions changed')
    if state['role']=='ops' and not after.get('disposable_root'):
        raise RuntimeError('the replacement controller root is not disposable: / is not a tmpfs overlay (OPS-1)')
    if state['role']=='ops' and 'controller_source' in config:
        verify_controller(after['controller'],config,before['accounts'],sources)
    image=config['image_evidence']
    if after['kernel']!=image['kernel_release'] or after['packages_sha512']!=image['packages_sha512']:
        raise RuntimeError('infrastructure packages or kernel differ from the qualified image')
    if not all(after[k] for k in ('kernel_modules','online','firewall','service')):
        raise RuntimeError('replacement infrastructure health failed')
    return {k:True for k in ('boot','kernel_modules','identity','firewall','retained_state','workloads_unchanged','service','reboot')}


def contains(newer, older, repo=REPO):
    """Whether the public commit NEWER contains OLDER, in the history of the guardian checkout."""
    result = subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', older, newer],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    if result.returncode not in (0, 1):
        raise RuntimeError('cannot compare the public commits ' + older + ' and ' + newer + ' in ' + str(repo) + ': ' +
                           (result.stderr.strip() or 'git exit status ' + str(result.returncode))[-300:])
    return result.returncode == 0


def approved_sources(report, source, sources):
    """Return the public and the Instance commit that a running controller must have, and their name for an error.

    Two approved commands move the checkouts of a running controller. The Instance must be the published
    one. The public checkout moves forward on main at each run of the controller, so it can be at any commit
    from the frozen one to the one of the guardian.
    """
    head = report['public']['head']
    # A compromised controller can report any text; only a commit ID enters the Git command.
    if not isinstance(head, str) or not re.fullmatch('[0-9a-f]{40}', head):
        raise RuntimeError('the public checkout reports an invalid commit: ' + repr(head)[:80])
    if head != sources['public_commit'] and not (contains(sources['public_commit'], head) and contains(head, source['public_commit'])):
        head = sources['public_commit']
    return head, sources['instance_commit'], 'approved'


def verify_controller(report, config, accounts, sources=None):
    """Compare a controller report with the frozen inputs of its root; see doc/controller.md#controller-checks."""
    failed = [name + ': ' + text for name, text in sorted(report['checks'].items()) if text]
    if failed:
        raise RuntimeError('controller checks failed: ' + '; '.join(failed))
    source = config['controller_source']
    public, instance, kind = ((source['public_commit'], source['instance_commit'], 'frozen') if sources is None else
                              approved_sources(report, source, sources))
    for name, wanted in (('public', {'head': public, 'origin': finalizer.PUBLIC_ORIGIN, 'clean': True}),
                         ('instance', {'head': instance, 'origin': source['instance_origin'], 'clean': True})):
        if report[name] != wanted:
            raise RuntimeError('the ' + name + ' checkout ' + json.dumps(report[name], sort_keys=True) +
                               ' differs from the ' + kind + ' ' + json.dumps(wanted, sort_keys=True))
    if 'collection' in source and report['collection'] != '/usr/local/share/klokast/ansible/' + source['collection']['version']:
        raise RuntimeError('the current controller collection ' + repr(report['collection']) + ' is not the frozen ' +
                           source['collection']['version'])
    tree = report['tree']
    if tree['differ_count'] or not tree['count']:
        raise RuntimeError(str(tree['differ_count']) + ' installed controller files differ from the frozen public tree: ' +
                           ', '.join(tree['differs']))
    files = config['infrastructure_creation'].get('ops_files')
    if files is not None:
        ids = {'root': (0, 0), **{name: tuple(accounts[name]) for name in ('smith', 'minion')}}
        for path, entry in sorted(files.items()):
            wanted = {'sha512': hashlib.sha512(entry['content'].encode()).hexdigest(), 'mode': entry['mode'],
                      'uid': ids[entry['owner']][0], 'gid': ids[entry['group']][1]}
            if report['rendered'].get(path) != wanted:
                raise RuntimeError('the controller file ' + path + ' differs from the frozen rendered file: ' +
                                   json.dumps(report['rendered'].get(path), sort_keys=True))
    if 'download_country' in config and report['alpine_country'] != config['download_country']:
        raise RuntimeError('the Alpine mirrors were measured for country ' + repr(report['alpine_country']) +
                           ', but the Instance declares ' + repr(config['download_country']) +
                           '; measure them again as smith on '+config['box']+'-ops: python3 /usr/local/libexec/alpine_mirrors.py --box ' +
                           config['box']+' --country '+config['download_country']+' --initialize')
