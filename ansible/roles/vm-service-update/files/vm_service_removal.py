"""Delete a runner VM and all its data from dom0 (doc/platform-updates.md#runner-removal).

The Instance no longer declares the runner. Each step finds its work again from
the operation records, so a second run continues an interrupted removal.
"""
import shutil

import ops_retirement
import vm_lifecycle_roles as roles
import vm_service_retirement
import vm_update_engine as t


def records(engine, box, role):
    """The work directory and the service record of each operation of BOX-ROLE."""
    found = []
    for path in sorted((t.BASE / 'operations').glob('*/service.json')):
        record = engine.read(path)
        if record.get('role') != role:
            continue
        if record.get('box') != box or record.get('operation_id') != path.parent.name:
            raise RuntimeError('service operation belongs to another target: ' + str(path))
        found.append((path.parent, record))
    return found


def guests(role, found):
    """The Xen guests of the runner: its VM, and a finalizer or an enrollment boot of an unfinished operation."""
    selected = []
    operations = [record['operation_id'] for _work, record in found]
    temporary = {prefix + operation for operation in operations for prefix in ('finalize-service-', 'enroll-' + role + '-')}
    identities = {record.get(key) for _work, record in found for key in ('old_uuid', 'new_uuid')}
    for guest in t.Native().inventory():
        info = guest['config']['c_info']
        if info['name'] == role and info['uuid'] not in identities:
            raise RuntimeError('the running guest ' + role + ' is not in the operation records; nothing was removed')
        if info['name'] == role or info['name'] in temporary:
            selected.append(guest)
    return selected


def stop(selected):
    """Stop the guests. Return the names of those that did not shut down in time."""
    native, forced = t.Native(), []
    for guest in selected:
        try:
            native.stop(guest, True)
        except t.Refused:
            # The data of this guest is deleted next, so a forced stop loses nothing.
            native.stop(guest, False)
            forced.append(guest['config']['c_info']['name'])
    return forced


def volumes(engine, role, found):
    """The logical volumes that the records of this runner name, with their LVM UUIDs."""
    disks = {}
    for _work, record in found:
        for path, identity in (*record.get('old_disks', {}).items(), *record.get('new_disks', {}).items()):
            if disks.setdefault(path, identity['uuid']) != identity['uuid']:
                raise RuntimeError('the records of ' + role + ' give two identities to ' + path)
    for path in sorted((t.BASE / 'operations').glob('*/service.json')):
        record = engine.read(path)
        shared = disks.keys() & {*record.get('old_disks', {}), *record.get('new_disks', {})}
        if record.get('role') != role and shared:
            raise RuntimeError('another VM records a disk of ' + role + ': ' + ', '.join(sorted(shared)))
    return disks


def remove(engine, box, role):
    """Delete the VM, its disks and its records. The caller holds the dom0 operation locks."""
    if not roles.is_runner(role):
        raise RuntimeError('only a runner can be removed')
    trash = t.BASE / ('removal-' + role)
    found = records(engine, box, role)
    disks = volumes(engine, role, found)
    selected = guests(role, found)
    # The boot assignment goes first: at a boot, dom0 recovers each active pointer
    # before it starts any guest, and a pointer to a deleted disk would stop them all.
    for path in (t.XEN / 'auto' / (role + '.cfg'), t.XEN / (role + '.cfg'), t.BASE / 'active' / (role + '.json')):
        path.unlink(missing_ok=True)
        t.syncdir(path.parent)
    t.Native().persist()
    forced = stop(selected)
    removed = []
    adapter = vm_service_retirement.adapter(engine)
    for work, _record in found:
        engine.release_slots(work)
    for path, identity in sorted(disks.items()):
        rows = engine.run(['lvs', '--noheadings', '-o', 'lv_path', 'vg0']).stdout.split()
        if path not in rows:
            continue
        if t.Native().lv(path)['uuid'] != identity:
            raise RuntimeError('the disk ' + path + ' was replaced after its record; it was not deleted')
        for work, _record in found:
            ops_retirement.no_references(adapter, {'root_lv': path, 'work': str(work)})
        engine.run(['lvremove', '--yes', path])
        removed.append(path)
    # A renamed directory is complete or absent for every reader of the operations.
    trash.mkdir(mode=0o700, exist_ok=True)
    for work, _record in found:
        work.rename(trash / work.name)
    t.syncdir(t.BASE / 'operations')
    shutil.rmtree(trash)
    retirement = t.BASE / ('retirement-' + role)
    if retirement.exists():
        shutil.rmtree(retirement)
    t.syncdir(t.BASE)
    return {'state': 'removed' if found else 'absent', 'box': box, 'role': role, 'removed_disks': removed,
            'operations': [work.name for work, _record in found], 'forced_stop': forced}
