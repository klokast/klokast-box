"""Controller-owned build and retirement of the disposable VMs of connectors."""
import fcntl
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time

import container_images
import platform_source
import platform_resource_runtime
import router_tailscale
import vm_template_inputs
import vm_local_images
from platform_update_metadata import mirror_stable_branch
from platform_update_runtime import CACHE

REPO=Path(__file__).resolve().parents[2]
FILES=REPO/'ansible/roles/appliance/files'
# The rootless container runtime of a VM with container images.
CONTAINER_PACKAGES=('podman','setpriv')
# resize2fs of a VM with a data disk (klokast-storage); the profile has e2fsprogs.
DATA_DISK_PACKAGES=('e2fsprogs-extra',)
PLAYBOOK=REPO/'ansible/playbooks/80-platform-appliance.yml'
# The only kind is app: one VM of a connector. VM is its compiled name, disk, memory and CPUs.
# The kind names the image profile app-alpine-v1, the key wrapper ts-authkey-app and the image job.


def cache():
    """The image input cache on the retained data volume (platform_update_runtime.CACHE)."""
    CACHE.mkdir(mode=0o700, exist_ok=True)
    return CACHE


def blobs(vm):
    """The container layers of the last build of a VM (container_images.fetch)."""
    return cache()/('containers-'+vm['name'])


def root(kind,vm=None):
    return Path('/var/lib/klokast/connector-vms')/vm['name']


def label(kind,vm=None):
    return 'connector VM '+vm['name']


def require_controller(kind,box,vm=None):
    if kind!='app' or vm is None:raise RuntimeError('unsupported appliance kind')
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
    title={'retire':'retirement','build':'build'}[action]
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
            if blobs(vm).exists():shutil.rmtree(blobs(vm))
    print(label(kind,vm)+': retired; evidence '+str(evidence),flush=True)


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
    containers=config.get('containers') or []
    # The builder imports the images with the Podman of its own boot archive, which holds these packages.
    packages=[*packages,*(CONTAINER_PACKAGES if containers else ()),*(DATA_DISK_PACKAGES if config['data_dir'] else ())]
    profile['packages']=[*profile['packages'],*[name for name in packages if name not in profile['packages']]]
    branch,_=mirror_stable_branch(profile['architecture'])
    with platform_resource_runtime.vm_update_installation_lock(), (directory/'build.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix=kind+'-',dir=cache()) as temporary:
            work=Path(temporary);work.chmod(0o700)
            status=json.loads(subprocess.check_output(['tailscale','status','--json'],text=True))
            inventory=vm_local_images.inventory(REPO,work/'inventory',box,status)
            # All downloads come before the previous VM stops: a failed download changes nothing.
            if containers:
                config=dict(config,containers=container_images.fetch(containers,blobs(vm),work/'images.tar'))
                (evidence/'containers.json').write_text(json.dumps(config['containers'],indent=2)+'\n')
            inputs=vm_template_inputs.freeze_local(work/'inputs',profile,branch,implementation['commit'],expected_profile=profile_name,
                                                   apk_network_timeout=10,cache_root=cache(),
                                                   component_resolver=lambda directory:router_tailscale.freeze(
                                                       directory,REPO,openrc=router_tailscale.COMMON_OPENRC,cache_root=cache()))
            (evidence/'inputs.json').write_text(json.dumps(inputs,indent=2)+'\n')
            playbook(kind,box,operation,work,evidence,'retire',inventory,vm)
            revoke(config['hostname'],tag)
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
                         public=dict(bridge=spec['guest_spec']['vifs'][0]['bridge'],mac=spec['guest_spec']['vifs'][0]['mac'],
                                     ipv4=spec['vm_ipv4_address'],ipv6=spec['vm_ipv6_address']))
            if containers:request['files']['images.tar']=record(work/'images.tar')
            (work/'request.json').write_text(json.dumps(request)+'\n')
            playbook(kind,box,operation,work,evidence,'build',inventory,vm)
    print(label(kind,vm)+': installed; evidence '+str(evidence),flush=True)
