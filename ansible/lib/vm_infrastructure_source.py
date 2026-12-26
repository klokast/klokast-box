"""Check that an ops or air replacement starts from its common assignment."""
import vm_lifecycle_roles as vm_roles


def recovered_service(engine, box, role, assignment):
    """Resolve the accepted source of a recovered attempt without reseeding it."""
    # The release identity is the image build operation.
    if assignment.get('profile') is None and assignment.get('image') is None:
        return None  # Recovery before first migration has no accepted service.
    if assignment.get('profile') != vm_roles.profile(role):
        raise RuntimeError('recovered infrastructure source has another image profile')
    matches=[]
    for path in (engine.t.BASE/'operations').glob('*/service.json'):
        record=engine.read(path)
        if record.get('new_uuid') != assignment['vm_uuid']:continue
        work=path.parent;request=engine.read(work/'request.json');journal=engine.read(work/'journal.json')
        if (record.get('kind') != 'klokast.vm-service-update.v1' or
                request.get('kind') != engine.t.RETAINED_KIND or
                record.get('box') != box or record.get('role') != role or
                request.get('box') != box or request.get('role') != role or
                record.get('operation_id') != work.name or request.get('operation_id') != work.name or
                journal.get('stage') != 'complete' or
                record.get('reboot_verification',{}).get('status') != 'complete' or
                request.get('new_uuid') != assignment['vm_uuid'] or
                record.get('new_disks') != assignment['disks'] or request.get('new_disks') != assignment['disks'] or
                request.get('image') != assignment['image'] or
                request.get('image_profile') != assignment['profile']):
            raise RuntimeError('recovered infrastructure source differs from its accepted service evidence')
        matches.append(record)
    if len(matches) != 1:
        raise RuntimeError('recovered infrastructure source requires one exact accepted service record')
    return matches[0]


def require(engine, box, role, config, old_uuid, disks, boot):
    """BOOT is the content of the installed Xen configuration.

    The replaced generation must be the common assignment: the adoption of a
    root of the old creation path is removed (doc/platform-updates.md#vm-creation).
    """
    with engine.t.current_assignment(role, lock_held=True) as tx:
        stage = tx.journal['stage'] if tx else None
        holder, side = (tx.published() or (tx, None)) if stage in ('complete', 'recovered', 'failed') else (tx, None)
        if (side is None or holder.request[side + '_uuid'] != old_uuid or
                holder.request[side + '_disks'] != disks or
                not holder.assigned(side, boot)):
            raise RuntimeError('infrastructure replacement requires its complete, recovered or failed common assignment')
    if len(disks) == 2 and config['before']['retained_uuid'] is None:
        raise RuntimeError('infrastructure data attachment has no verified filesystem identity')
