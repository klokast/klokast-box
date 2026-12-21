"""Controller-owned build and retirement of the fixed disposable appliances."""
import fcntl
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tarfile
import tempfile
import time

import platform_source
import platform_resource_runtime
import router_tailscale
import vm_template_inputs
import vm_local_images
from platform_update_metadata import mirror_stable_branch
from platform_update_runtime import CACHE

REPO=Path(__file__).resolve().parents[2]
FILES=REPO/'ansible/roles/appliance/files'
PLAYBOOK=REPO/'ansible/playbooks/80-platform-appliance.yml'
# Closed set: each kind has one image profile, one tag and one key wrapper.
KINDS=('print','exit')
# The kind app is one VM of a connector; VM is its compiled name, disk, memory and CPUs.


def cache():
    """The image input cache on the retained data volume (platform_update_runtime.CACHE)."""
    CACHE.mkdir(mode=0o700, exist_ok=True)
    return CACHE


def root(kind,vm=None):
    return Path('/var/lib/klokast/connector-vms')/vm['name'] if kind=='app' else Path('/var/lib/klokast/'+kind+'-appliance')


def label(kind,vm=None):
    return 'connector VM '+vm['name'] if kind=='app' else kind+'-appliance'


def require_controller(kind,box,vm=None):
    if (kind not in KINDS and kind!='app') or (kind=='app')!=(vm is not None):raise RuntimeError('unsupported appliance kind')
    if socket.gethostname().split('.')[0]!=box+'-ops':
        raise RuntimeError('build this image on the selected box controller as smith')
    platform_source.require_local_image(box)


def playbook(kind,box,operation,work,evidence,action,inventory,vm=None):
    arguments=dict(appliance_kind=kind,appliance_box=box,appliance_operation=operation,
                   appliance_input_dir=str(work),appliance_result_dir=str(evidence),appliance_action=action,appliance_vm=vm)
    (work/'arguments.json').write_text(json.dumps(arguments)+'\n')
    with (evidence/(action+'.log')).open('w') as log:
        result=subprocess.run(['ansible-playbook','-vv','-i',str(inventory),str(PLAYBOOK),
                              '--limit',box+'-dom0','-e','@'+str(work/'arguments.json')],cwd=REPO,
                             env=dict(os.environ,ANSIBLE_CONFIG=str(REPO/'ansible/ansible.cfg')),stdout=log,stderr=log)
    title={'retire':'retirement','build':'build','stop':'health stop','start':'restart'}[action]
    if result.returncode:raise RuntimeError(label(kind,vm)+' '+title+' failed; inspect '+str(evidence/(action+'.log')))


# Seconds for the control server to report a stopped VM disconnected.
OFFLINE_DEADLINE=120


def revoke(hostname,tag):
    devices=json.loads(subprocess.check_output(['doas','/usr/local/sbin/ts-devices-list'],text=True)).get('devices',[])
    old=[d for d in devices if d.get('hostname','').split('.')[0]==hostname]
    if len(old)>1:raise RuntimeError('multiple old '+hostname+' identities; reconcile before rebuilding')
    for device in old:
        if device.get('tags')!=[tag]:raise RuntimeError('old '+hostname+' identity has unexpected tags')
        # ts-device-delete-stale deletes only an offline device; exit status 5 means that the
        # control server does not yet report the stopped VM disconnected. Wait for that one state.
        start=time.monotonic()
        while True:
            result=subprocess.run(['doas','/usr/local/sbin/ts-device-delete-stale','--id',device['id'],
                                   '--hostname',hostname,'--tag',tag],capture_output=True,text=True)
            waited=round(time.monotonic()-start)
            if result.returncode!=5 or waited>=OFFLINE_DEADLINE:break
            time.sleep(10)
        if result.returncode:
            import command_failure
            raise RuntimeError('old '+hostname+' identity was not revoked after '+str(waited)+' seconds ('+
                               command_failure.detail(result)+'); check the controller peer status')
        print('old '+hostname+' identity revoked; it showed offline after '+str(waited)+' seconds',flush=True)


def operation_context(kind,vm=None):
    directory=root(kind,vm)
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    operation=secrets.token_hex(12)
    evidence=directory/operation;evidence.mkdir(mode=0o700)
    print(label(kind,vm)+': operation '+operation,flush=True)
    return directory,operation,evidence


def retire(kind,box,hostname,tag,vm=None):
    """Stop the appliance, remove its disk and revoke its identity."""
    require_controller(kind,box,vm)
    directory,operation,evidence=operation_context(kind,vm)
    with platform_resource_runtime.vm_update_installation_lock(), (directory/'build.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix=kind+'-',dir=cache()) as temporary:
            work=Path(temporary);work.chmod(0o700)
            status=json.loads(subprocess.check_output(['tailscale','status','--json'],text=True))
            inventory=vm_local_images.inventory(REPO,work/'inventory',box,status)
            playbook(kind,box,operation,work,evidence,'retire',inventory,vm)
            revoke(hostname,tag)
    print(label(kind,vm)+': retired; evidence '+str(evidence),flush=True)


REASON_FIELDS=('check','detail','restart_requires')


def power(kind,box,action,reason=None):
    """Stop an appliance that the health check found unusable, or start it again after that stop.

    The dom0 keeps the stop record. Only the owner of the box acts, under the installation lock,
    through the execution inventory: no image changes, so the box need not be local.
    """
    if kind not in KINDS or action not in ('stop','start'):raise RuntimeError('unsupported appliance power action')
    if (action=='stop')!=(reason is not None):raise RuntimeError('a health stop needs its reason; a start takes none')
    if reason is not None and (not isinstance(reason,dict) or set(reason)!=set(REASON_FIELDS) or any(
            not isinstance(reason[k],str) or not 0<len(reason[k])<=400 or not reason[k].isprintable() for k in REASON_FIELDS)):
        raise RuntimeError('invalid health stop reason')
    platform_resource_runtime.require_box_owner(box)
    directory,operation,evidence=operation_context(kind)
    with platform_resource_runtime.vm_update_installation_lock(), (directory/'build.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix=kind+'-',dir=cache()) as temporary:
            work=Path(temporary);work.chmod(0o700)
            if reason is not None:(work/'health-stop.json').write_text(json.dumps(reason)+'\n')
            playbook(kind,box,operation,work,evidence,action,REPO/'ansible/execution-inventory/hosts')
    print(json.dumps(dict(state='stopped' if action=='stop' else 'started',kind=kind,box=box,operation=operation)),flush=True)


def power_command(kind,box,action):
    """The stop and start commands of the appliance tools. A stop reads its reason as JSON on stdin."""
    import sys
    power(kind,box,action,json.loads(sys.stdin.read(8192)) if action=='stop' else None)


def build(kind,box,config,spec,tag,files,vm=None,packages=()):
    """Build, qualify and replace one appliance.

    config becomes appliance.json in the capsule; files maps capsule names to
    the kind's runtime content, as a repository path, rendered text or bytes. A
    connector adds its APK packages to the profile of the kind.
    """
    require_controller(kind,box,vm)
    implementation=platform_source.implementation()
    if implementation['dirty']:raise RuntimeError('commit and push the implementation before building')
    directory,operation,evidence=operation_context(kind,vm)
    profile_name=kind+'-alpine-v1'
    profile=json.loads((REPO/'ansible/update-profiles'/(profile_name+'.json')).read_text())
    profile['packages']=[*profile['packages'],*[name for name in packages if name not in profile['packages']]]
    branch,_=mirror_stable_branch(profile['architecture'])
    with platform_resource_runtime.vm_update_installation_lock(), (directory/'build.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix=kind+'-',dir=cache()) as temporary:
            work=Path(temporary);work.chmod(0o700)
            status=json.loads(subprocess.check_output(['tailscale','status','--json'],text=True))
            inventory=vm_local_images.inventory(REPO,work/'inventory',box,status)
            playbook(kind,box,operation,work,evidence,'retire',inventory,vm)
            revoke(config['hostname'],tag)
            inputs=vm_template_inputs.freeze_local(work/'inputs',profile,branch,implementation['commit'],expected_profile=profile_name,
                                                   apk_network_timeout=10,cache_root=cache(),
                                                   component_resolver=lambda directory:router_tailscale.freeze(directory,REPO,openrc=router_tailscale.COMMON_OPENRC))
            (evidence/'inputs.json').write_text(json.dumps(inputs,indent=2)+'\n')
            base=REPO/'ansible/roles/vm-template-builder/files/vm-template-build-guest'
            boot=vm_template_inputs.bootstrap(work/'inputs',work/'boot',FILES/'build-guest.py',expected_profile=profile_name,
                                               job_files={'base_build.py':base,'appliance_image.py':FILES/(kind+'_image.py'),
                                                          'appliance_common.py':FILES/'appliance_common.py'})
            key=subprocess.check_output(['doas','/usr/local/sbin/ts-authkey-'+kind,'--hostname',config['hostname'],'--tags',tag],text=True).strip()
            (work/'authkey').write_text(key+'\n');(work/'authkey').chmod(0o600);key=''
            (work/'appliance.json').write_text(json.dumps(dict(config,kind=kind))+'\n')
            with tarfile.open(work/'capsule.tar','x',format=tarfile.USTAR_FORMAT) as archive:
                for relative in ['inputs.json',*[p['file'] for p in inputs['packages']],*['keys/'+k for k in inputs['keys']],
                                 inputs['tailscale']['file'],inputs['tailscale']['openrc_file']]:
                    archive.add(work/'inputs'/relative,arcname=relative,recursive=False)
                for name in ('appliance.json','authkey'):archive.add(work/name,arcname=name,recursive=False)
                for name,source in files.items():
                    if isinstance(source,(str,bytes)):
                        (work/name).write_bytes(source.encode() if isinstance(source,str) else source);source=work/name
                    archive.add(source,arcname=name,recursive=False)
            def record(path):return dict(bytes=path.stat().st_size,sha512=vm_template_inputs.sha512(path))
            request=dict(box=box,operation_id=operation,inputs_sha512=inputs['inputs_sha512'],
                         files={'capsule.tar':record(work/'capsule.tar'),'bootstrap-kernel':boot['kernel'],'bootstrap-initramfs':boot['initramfs']},
                         public=dict(bridge=spec['guest_spec']['vifs'][0]['bridge'],mac=spec['guest_spec']['vifs'][0]['mac']))
            (work/'request.json').write_text(json.dumps(request)+'\n')
            playbook(kind,box,operation,work,evidence,'build',inventory,vm)
    print(label(kind,vm)+': installed; evidence '+str(evidence),flush=True)
