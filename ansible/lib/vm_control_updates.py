"""Controller and runner configuration within the common VM lifecycle."""
import os
from pathlib import Path
import subprocess
import tempfile

import ops_replacement_inputs as inputs
import platform_source
from vm_control_configuration import guest_config, ops_files, runner_files


def configuration(box, role, before, observed, *, migrate):
    view = platform_source.snapshot()
    public = guest_config(box, role, *before['accounts'].get('agent', [1004,1004]),
                          view=view['rendered']['projection'])
    if role == 'air':
        public['runner_files'] = runner_files(box, public)
    if role == 'ops':
        public['ops_files'] = ops_files(box, before['nightly'])
    source = observed.get('infrastructure_source')
    persistent = bool(before.get('persistent_storage'))
    if not persistent and not migrate:
        raise RuntimeError('first infrastructure transition requires --migrate-root-data; nightly cannot migrate state')
    if persistent and migrate:
        raise RuntimeError('infrastructure state is already retained; omit --migrate-root-data')
    values = {'infrastructure_creation': public, 'infrastructure_source': source,
              'migrate_root_data': migrate}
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


def playbook(box, name, variables, *, repo, inventory=None):
    with tempfile.TemporaryDirectory(prefix='infrastructure-update-') as temporary:
        path=Path(temporary)/'variables.json'; inputs.save(path,variables)
        result=subprocess.run(['ansible-playbook','-vv','-i',str(inventory or repo/'ansible/execution-inventory/hosts'),
            str(repo/'ansible/playbooks'/name),'--limit',box,'-e','@'+str(path)],cwd=repo,
            env=dict(os.environ,ANSIBLE_CONFIG=str(repo/'ansible/ansible.cfg')),timeout=7200)
        if result.returncode:raise RuntimeError('infrastructure configuration or verification failed; inspect the operation log')


def configure(box, role, work, variables):
    config=variables['service_configuration']
    values={'service_configuration':config,'service_role':role,'service_box':box,
            'ops_replace_box':box,'ops_replace_guardian_box':config.get('guardian'),
            'ops_instance_repo_url':variables.get('ops_instance_repo_url',''),
            **({'ops_frozen_toolchain':config['toolchains']} if role=='ops' else {}),
            'ops_replacement':{'stage':'booted','requested_configuration':config},
            'infrastructure_agent_uid':config['accounts'].get('agent',[1004,1004])[0],
            'infrastructure_agent_gid':config['accounts'].get('agent',[1004,1004])[1]}
    if role=='ops':
        nightly=config['before']['nightly']
        values.update(ops_controller_nightly_service_roles=nightly['roles'],
                      ops_controller_nightly_services=nightly['all'],
                      ops_controller_nightly_enabled=nightly['enabled'],
                      ops_controller_nightly_dom0=nightly.get('dom0',False))
    playbook(box,'74-vm-infrastructure-configure.yml',values,repo=work/'public',inventory=work/'inventory/hosts.json')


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


def grow_data(box, *, repo):
    """Explicit first-migration maintenance, before replacement inputs freeze."""
    playbook(box, '66-ops-data.yml', {'ops_data_size_gib': 50}, repo=repo)


def network_configuration(box, public):
    import vpn_routing_runtime
    current=platform_source.snapshot()['rendered']['projection']
    view=dict(registry=current['registry'],registry_sha512=current['registry_sha512'],
        registry_path=str(platform_source.INSTANCE/'klokast-instance.json'),
        installed_routing_profiles=vpn_routing_runtime.installed_profiles(current['registry']),
        installed_air_bootstrap=vpn_routing_runtime.installed_air_bootstrap(current['registry']))
    view['installed_air_bootstrap'][box]=public['bootstrap_dns']
    return view
