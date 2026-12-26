"""Controller and runner configuration within the common VM lifecycle."""
import os
from pathlib import Path
import subprocess
import tempfile

import ops_replacement_inputs as inputs
import platform_source
import vm_lifecycle_roles as vm_roles
from vm_control_configuration import guest_config, ops_files, runner_files


def configuration(box, role, before):
    view = platform_source.snapshot()
    public = guest_config(box, role, *before['accounts'].get('agent', [1004,1004]),
                          view=view['rendered']['projection'])
    if vm_roles.is_runner(role):
        public['runner_files'] = runner_files(box + '-' + role, public)
    if role == 'ops':
        public['ops_files'] = ops_files(box)
    if not before.get('persistent_storage'):
        raise RuntimeError(box + '-' + role + ' has no retained data volume; only a creation makes one '
                           '(doc/platform-updates.md#vm-creation)')
    values = {'infrastructure_creation': public}
    if role == 'ops':
        guardian = platform_source.require_guardian(view, box)
        if before['guard'].get('guardians', {}).get(box) != guardian:
            raise RuntimeError(box + '-ops names another guardian; fast-forward its Instance checkout first')
        public['replacement'] = {'guardian':guardian, 'old_root_partition':before['root_partition'],
                                 'accounts':{n:before['accounts'][n] for n in ('smith','minion')}}
        values['guardian'] = guardian
        # The probe compares the measured Alpine mirrors with this country after boot.
        values['download_country'] = view['instance']['boxes'][box].get('country', '')
        import vm_control_toolchains
        values['toolchains'] = vm_control_toolchains.resolve()
    return values


def initialize_mirrors(box, country):
    """Measure the Alpine mirrors of a new controller once, before its checks; see doc/platform-updates.md#vm-creation."""
    completed = subprocess.run(['tailscale', 'ssh', 'smith@' + box + '-ops', 'sh', '-s', '--', box, country],
                               input='python3 /usr/local/libexec/alpine_mirrors.py --box "$1" --country "$2" --initialize\n',
                               capture_output=True, text=True, timeout=900)
    if completed.returncode:
        raise RuntimeError('the Alpine mirror selection failed on ' + box + '-ops: ' +
                           (completed.stderr or completed.stdout or 'exit status ' + str(completed.returncode)).strip()[-1000:])


def creation_configuration(box, role, accounts):
    """The inputs of a new controller or runner of BOX, from the declaration only; see doc/platform-updates.md#vm-creation."""
    view = platform_source.snapshot()
    if vm_roles.is_runner(role):
        public = guest_config(box, role, *accounts['agent'], view=view['rendered']['projection'])
        public['runner_files'] = runner_files(box + '-' + role, public)
        return {'infrastructure_creation': public}
    public = guest_config(box, 'ops', view=view['rendered']['projection'])
    public['ops_files'] = ops_files(box)
    guardian = platform_source.require_guardian(view, box)
    public['replacement'] = {'guardian': guardian, 'old_root_partition': '',
                             'accounts': {n: accounts[n] for n in ('smith', 'minion')}}
    import vm_control_toolchains
    return {'infrastructure_creation': public, 'guardian': guardian, 'download_country': view['instance']['boxes'][box].get('country', ''),
            'toolchains': vm_control_toolchains.resolve()}


def playbook(host, name, variables, *, repo, inventory=None):
    with tempfile.TemporaryDirectory(prefix='infrastructure-update-') as temporary:
        path=Path(temporary)/'variables.json'; inputs.save(path,variables)
        result=subprocess.run(['ansible-playbook','-vv','-i',str(inventory or repo/'ansible/execution-inventory/hosts'),
            str(repo/'ansible/playbooks'/name),'--limit',host,'-e','@'+str(path)],cwd=repo,
            env=dict(os.environ,ANSIBLE_CONFIG=str(repo/'ansible/ansible.cfg')),timeout=7200)
        if result.returncode:raise RuntimeError(name + ' failed on ' + host + '; inspect the operation log')


def configure(box, role, work, variables):
    """Run the read-only checks after the first boot of a runner root.

    The finalizer wrote the complete root before its first boot. A controller
    root needs no play: the guardian probe checks it after this
    (doc/controller.md#controller-checks), so only the authority is checked here.
    """
    if role == 'ops':
        import vm_service_runtime
        vm_service_runtime.authority(box, role)
        if variables['service_configuration'].get('creation'):
            initialize_mirrors(box, variables['service_configuration']['download_country'])
        return
    config=variables['service_configuration']
    if config.get('creation'):
        # The home of a new runner is empty: give it its own Git key and the public source (doc/airunner.md#git-credentials).
        # An earlier creation of this name that failed can have registered another key.
        name = box + '-' + role
        inputs.run(['/usr/bin/doas', '/usr/local/sbin/ksa-air-git', 'revoke', '--runner', name], timeout=300)
        playbook(name,'69-air-user-bootstrap.yml',{},repo=work/'public',inventory=work/'inventory/hosts.json')
    values={'service_configuration':config,'service_role':role,'service_box':box}
    playbook(box+'-'+role,'74-vm-infrastructure-configure.yml',values,repo=work/'public',inventory=work/'inventory/hosts.json')


# The finalizer reads this archive from a read-only disk and clones both
# repositories before the first boot; see doc/controller.md#controller-source.
SOURCE_ARCHIVE = 'controller-source.tar'
SOURCE_MEMBERS = {'public.bundle': 256 * 1024**2, 'instance.bundle': 64 * 1024**2, 'collection.tar.gz': 16 * 1024**2}


def source_archive(work, public_commit, instance_commit, toolchain):
    """Write the Git bundles of the frozen public and Instance commits and the frozen collection
    archive of TOOLCHAIN into WORK. Return the archive path.

    The bundles come from the clones that the freeze made in WORK, detached at
    the frozen commits. Each holds the history up to that commit.
    """
    import tarfile
    with tempfile.TemporaryDirectory(prefix='controller-source-', dir=work) as temporary:
        for name, checkout, commit in (('public.bundle', work / 'public', public_commit),
                                       ('instance.bundle', work / 'instance', instance_commit)):
            path = Path(temporary) / name
            inputs.run(['git', '-C', str(checkout), 'bundle', 'create', str(path), 'HEAD'], timeout=600)
            heads = inputs.run(['git', '-C', str(checkout), 'bundle', 'list-heads', str(path)])
            if heads.split() != [commit, 'HEAD']:
                raise RuntimeError(name + ' of ' + str(checkout) + ' names ' + heads + ', not the frozen commit ' + commit)
            if path.stat().st_size > SOURCE_MEMBERS[name]:
                raise RuntimeError(name + ' is larger than its limit of ' + str(SOURCE_MEMBERS[name]) + ' bytes')
        import vm_control_toolchains
        os.replace(vm_control_toolchains.download(toolchain, temporary), Path(temporary) / 'collection.tar.gz')
        archive = work / SOURCE_ARCHIVE
        with tarfile.open(Path(temporary) / SOURCE_ARCHIVE, 'w', format=tarfile.PAX_FORMAT) as stream:
            for name in SOURCE_MEMBERS:
                stream.add(Path(temporary) / name, arcname=name, recursive=False)
        os.chmod(Path(temporary) / SOURCE_ARCHIVE, 0o600)
        os.replace(Path(temporary) / SOURCE_ARCHIVE, archive)
    return archive


def require_clean_instance(box, before):
    """Refuse an ops replacement while the old root has local changes in its Instance checkout.

    The finalizer makes that checkout again from the frozen Instance commit and
    never reads the retained one (doc/controller.md#controller-source), so the
    changes would be lost. A failed check of a broken root does not stop the
    replacement that repairs it; the error goes to the progress output.
    """
    controller = before.get('controller') or {}
    instance = controller.get('instance')
    if instance is None:
        from platform_maintenance import progress
        progress(box + '-ops did not report its Instance checkout (' + str(controller.get('checks', {}).get('instance')) +
                 '); the replacement makes the checkout again')
        return
    if not instance.get('clean'):
        raise RuntimeError(box + '-ops has local changes in /home/smith/private/klokast/instance. The replacement makes that '
                           'checkout again from the frozen Instance commit: commit and push the changes first. '
                           'No disks were allocated.')




def network_configuration(name, public):
    """The network inputs of a new root of the runner NAME."""
    import vpn_routing_runtime
    current=platform_source.snapshot()['rendered']['projection']
    view=dict(registry=current['registry'],registry_sha512=current['registry_sha512'],
        registry_path=str(platform_source.INSTANCE/'klokast-instance.json'),
        installed_routing_profiles=vpn_routing_runtime.installed_profiles(current['registry']),
        installed_air_bootstrap=vpn_routing_runtime.installed_air_bootstrap(current['registry']))
    view['installed_air_bootstrap'][name]=public['bootstrap_dns']
    return view
