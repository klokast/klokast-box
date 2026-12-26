"""Finalize a stopped service candidate in a networkless Xen guest."""
import hashlib
import json
import os
import shutil
import uuid

from xen_build_runtime import (attach_loop, boot_guest, resume_guest, detach_loop,
                               domain, loop_devices, read_slot, write)
import vm_update_engine as t

MIB = 1024**2
# The controller source archive of a controller replacement: the Git bundles of
# the frozen public and Instance commits (doc/controller.md#controller-source).
SOURCE = 'source.slot'
SOURCE_BYTES = 320 * MIB


def store_source(work, config, source):
    """Keep the source archive of a new controller operation in its work directory."""
    wanted = 'controller_source' in config
    if wanted != (source is not None):
        raise RuntimeError('a controller replacement with frozen source commits requires their source archive, '
                           'and no other operation accepts one')
    if not wanted: return
    if config['role'] != 'ops': raise RuntimeError('only a controller replacement has a source archive')
    if source.is_symlink() or not source.is_file() or not 0 < source.stat().st_size <= SOURCE_BYTES:
        raise RuntimeError('the controller source archive is absent, not a regular file, or larger than '
                           + str(SOURCE_BYTES) + ' bytes: ' + str(source))
    shutil.copyfile(source, work / SOURCE); (work / SOURCE).chmod(0o600)


def require_source(work, state, source):
    """On a resumed prepare, require the stored archive until the finalizer used it."""
    if 'controller_source' not in state['requested_configuration']: return
    if state['stage'] != 'finalized' and not (work / SOURCE).is_file():
        raise RuntimeError('the controller source archive of operation ' + state['operation_id'] +
                           ' is missing from ' + str(work) + '; abandon the attempt and start a new update')


def drop_source(work, state):
    """Delete the source archive when the finalizer used it or the attempt is abandoned."""
    if state['stage'] in ('finalized', 'abandoned') and not loop_devices(work / SOURCE):
        (work / SOURCE).unlink(missing_ok=True)


def volume(state, name):
    """Name a disk of this generation after its role and operation.

    An operation that recorded its root before names had the role keeps the
    older name, so that a resume selects the same disks.
    """
    plain = '/dev/vg0/vmupd_' + state['operation_id'] + '_root'
    legacy = plain in state['new_disks'] or state.get('root_lv') == plain
    return '/dev/vg0/vmupd_' + ('' if legacy else state['role'] + '_') + state['operation_id'] + '_' + name


def disk_order(state):
    if state['old_uuid'] is None:
        # A creation has no old side (doc/platform-updates.md#vm-creation).
        paths = []
    else:
        old, paths = t.configuration((t.BASE / 'operations' / state['operation_id'] / 'old.cfg').read_text(), state['role'], state['old_uuid'])
    new = [state['root_lv'], state['data_lv']]
    if set(paths) != set(state['old_disks']) or set(new) != set(state['new_disks']):
        raise RuntimeError('service disk order differs from its recorded configuration')
    return paths, new


def release_slots(work):
    native = t.Native()
    for name in ('config', 'result', 'source'):
        path = work / (name + '.slot')
        attached = loop_devices(path)
        if len(attached) > 1: raise RuntimeError('service slot has multiple loop attachments')
        if attached:
            device = native.device(attached[0])
            for guest in native.inventory():
                for disk in guest.get('config', {}).get('disks', []):
                    if native.device(disk['pdev_path']) == device:
                        raise RuntimeError('a guest still holds the recorded service slot')
            native.check_unmounted({attached[0]: {'device':device}})
            detach_loop(path, attached[0])


def finalizer_result(work, state, digest):
    result = read_slot(work / 'result.slot')
    if result.get('inputs_sha512') != digest or result.get('operation_id') != state['operation_id']:
        raise RuntimeError('service finalizer result belongs to other inputs or another operation')
    if result.get('kind') != 'klokast.infrastructure-finalize.v1' or result.get('success') is not True:
        raise RuntimeError('service finalizer failed: ' + str(result.get('error') or 'it recorded no error')[:1000] +
                           '; its console log is on the dom0')
    if state['role'] == 'router':
        request = t.read(work / 'request.json')
        if result.get('router_state') != request['router_state']:
            raise RuntimeError('router finalizer did not verify its retained-state contract')
        t.store(work / 'router-state-ready.json', {
            'operation_id': state['operation_id'],
            'contract': request['router_state'], 'ready': True})
    if t.kind(state['role']) in ('ops', 'air'):
        expected = {'kind':'klokast.infrastructure-storage.v1','box':state['box'],
                    'role':t.kind(state['role']),'filesystem_uuid':state['data_uuid'],
                    'accounts':state['requested_configuration']['accounts']}
        if result.get('infrastructure_storage') != expected:
            raise RuntimeError('infrastructure finalizer did not verify retained storage')
    state['stage'] = 'finalized'; write(work / 'service.json', state)


def resume_finalizer(work, state):
    saved = state.get('finalizer')
    if not saved: return False
    if (work / 'finalize.cfg').read_text() != saved.get('config'):
        raise RuntimeError('recorded service finalizer configuration changed')
    if not resume_guest(work,saved['name'],saved['uuid'],
            {'operation_id':state['operation_id'],'inputs_sha512':saved['inputs_sha512']},
            kind='klokast.infrastructure-finalize.v1',timeout=1800):return False
    release_slots(work)
    finalizer_result(work,state,saved['inputs_sha512'])
    drop_source(work, state)
    return True


def finalize(work, state):
    if resume_finalizer(work, state): return
    config = state['requested_configuration']
    old, new = disk_order(state)
    tx = t.Transaction(work)
    if tx.journal['stage'] != 'stopped' or tx.guest() is not None:
        raise RuntimeError('service state copy requires the exact stopped old generation')
    router = config['role'] == 'router'
    infrastructure = t.kind(config['role']) in ('ops', 'air')
    vpn = config['role'] == 'vpn-egress'
    value = {k: config[k] for k in ('box', 'role', 'root_partition', 'source_files', 'accounts')}
    value['kind'] = 'klokast.vm-service-finalize.v1'
    # A runner guest has the common role; only its hostname has the slug (doc/airunner.md#runner-names).
    value['role'] = t.kind(config['role'])
    for key in ('bootstrap_dns', 'routing_profile', 'vpn_creation', 'vpn_service'):
        if not router and not infrastructure and key in config: value[key] = config[key]
    if 'vpn_creation' in config:
        value['vpn_machine_id_sha512']=config['before']['identity']['machine_id']
    if vpn:
        # The finalizer reads the gateway record on this data LV; dom0 never reads it.
        value['vpn_storage'] = {'uuid': state['data_uuid'], 'initialize': state['initialize_data']}
    if router:
        value.update(router_state=config['router_state'], router_configuration=config['router_configuration'],
                     router_storage={'mode': 'migrate' if state['initialize_data'] else 'attach',
                                     'seed_id': state['operation_id']})
    elif infrastructure:
        value['infrastructure_creation'] = config['infrastructure_creation']
        creation = state['old_uuid'] is None
        value['infrastructure_storage'] = dict(box=state['box'], role=value['role'],
            filesystem_uuid=state['data_uuid'], accounts=config['accounts'],
            operation=state['operation_id'], initialize=state['initialize_data'],
            # No retained state is copied from an old root; images before 2026-12-20 read this field.
            migrate=False,
            machine_id=None if creation else config['before']['identity']['machine_id'],
            guardian=config.get('guardian'), **({'creation': True} if creation else {}))
        if 'controller_source' in config:
            value['controller_source'] = config['controller_source']
            if not (work / SOURCE).is_file():
                raise RuntimeError('the controller source archive is missing from ' + str(work))
    content = json.dumps(value, sort_keys=True).encode(); digest = hashlib.sha512(content).hexdigest()
    if len(content) >= MIB:
        raise RuntimeError('frozen service configuration exceeds its finalization slot')
    loops = {}; name = 'finalize-service-' + state['operation_id']; identity = str(uuid.uuid4())
    if domain(name): raise RuntimeError('an interrupted service finalizer remains; inspect its recorded identity')
    release_slots(work)
    try:
        for key in ('config', 'result'):
            path = work / (key + '.slot')
            with path.open('wb') as stream:
                if key == 'config': stream.write(content + b'\0')
                stream.truncate(MIB); stream.flush(); os.fsync(stream.fileno())
            path.chmod(0o600); loops[key] = attach_loop(path, readonly=key == 'config')
        if 'controller_source' in value:
            loops['source'] = attach_loop(work / SOURCE, readonly=True)
        cfg = {'name': name, 'uuid': identity, 'type': 'pvh', 'memory': 4096, 'vcpus': 2,
               'kernel': str(work / 'kernel'), 'ramdisk': str(work / 'initramfs'), 'vif': [],
               'extra': 'console=hvc0 panic=1 root=/dev/xvda rootfstype=ext4 modules=ext4 rw init=/usr/local/libexec/klokast-service-finalize klokast_operation=' + state['operation_id'] + ' klokast_inputs=' + digest,
               'disk': ['phy:' + new[0] + ',xvda,w', 'phy:' + loops['config'] + ',xvdb,r',
                        'phy:' + loops['result'] + ',xvdc,w'] + (['phy:' + old[0] + ',xvdd,r'] if old else []),
               'on_reboot': 'destroy', 'on_crash': 'destroy'}
        cfg['disk'].append('phy:'+state['data_lv']+',xvde,w')
        if 'source' in loops: cfg['disk'].append('phy:'+loops['source']+',xvdf,r')
        text = '\n'.join(k + ' = ' + repr(v) for k, v in cfg.items()) + '\n'
        t.atomic(work / 'finalize.cfg', text.encode())
        state['finalizer'] = {'name':name,'uuid':identity,'inputs_sha512':digest,'config':text}
        write(work / 'service.json',state)
        boot_guest(work, name, identity, work / 'finalize.cfg', {'operation_id': state['operation_id'], 'inputs_sha512': digest},
                   kind='klokast.infrastructure-finalize.v1', timeout=1800)
        finalizer_result(work, state, digest)
    finally:
        if domain(name) is None:
            for key, device in loops.items(): detach_loop(work / (key + '.slot'), device)
    drop_source(work, state)

