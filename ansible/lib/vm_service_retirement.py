"""Checked service root retirement.

The records of the common VM updates remain audit evidence. The record of an
original generation, from before its first common update, is deleted after
its root is retired: no code reads it after that.
"""
import json
import os
from pathlib import Path
import shutil
import uuid
from types import SimpleNamespace

import ops_retirement
import vm_lifecycle_roles as vm_roles
from vm_lifecycle_roles import INFRASTRUCTURE, RETAINED


def retained(role):
    """True for a role whose records name its own retirement kind."""
    return vm_roles.kind(role) in RETAINED


def adapter(m):
    return SimpleNamespace(run=m.run, XEN=m.t.XEN, MIB=m.MIB,
        safe_file=lambda p, limit: m.t.secure(p, limit=limit),
        same_device=lambda a,b: m.t.Native().device(a) == m.t.Native().device(b))


def generation_root(record):
    """Return the root volume name of a service generation.

    The name has the role and the operation. A generation from before that
    rule has the operation only, and keeps its name.
    """
    plain = '/dev/vg0/vmupd_'+record['operation_id']+'_root'
    return plain if plain in record.get('new_disks', {}) else '/dev/vg0/vmupd_'+record['role']+'_'+record['operation_id']+'_root'


def released(m, work, record):
    path = work/'retired.json'
    if not path.exists(): return False
    proof = m.read(path)
    request = m.read(work/'request.json') if record.get('kind') == 'klokast.vm-service-update.v1' else None
    # The proof is in the directory of its operation; a reader ignores its
    # record, request and plan digests (doc/cryptography.md#digest-removal).
    if proof.get('kind') != ('klokast.'+record['role']+'-generation-retired.v1' if retained(record.get('role')) else 'klokast.vpn-generation-retired.v1'):
        raise RuntimeError('service retirement proof differs from its audit records')
    root = proof.get('root_lv')
    # A generation with a data LV (a retained role, or a gateway since its data LV) retires its root.
    expected = [generation_root(record)] if request and (retained(record.get('role')) or 'retained_disks' in request) else (list(record.get('new_disks', {})) if request else [record.get('root_lv','/dev/vg0/lv_'+record['role'])])
    if request and root not in record.get('new_disks',{}):
        raise RuntimeError('retirement root is not owned by its service record')
    if expected != [root] or not proof.get('lv_uuid'):
        raise RuntimeError('retirement proof selects an unexpected service root')
    if Path(root).exists() or Path(root).is_symlink():
        raise RuntimeError('retired service LV name is present again; preserve image references')
    if 'data_lv' in proof:
        if not request or not never_accepted(m, work, record) or [proof['data_lv']] != created_data(request):
            raise RuntimeError('retirement proof selects an unexpected data LV')
        if Path(proof['data_lv']).exists() or Path(proof['data_lv']).is_symlink():
            raise RuntimeError('retired service LV name is present again; preserve image references')
    for name in proof['files']:
        if name not in ('kernel', 'initramfs', 'new.cfg', 'vpn-egress.cfg', 'router.cfg', 'ops.cfg', 'air.cfg'):
            raise RuntimeError('retirement proof names an unexpected boot file')
        if (work/name).exists() or (work/name).is_symlink():
            raise RuntimeError('retired service boot file remains; preserve image references')
    audit = proof.get('audit_files', {})
    if audit:
        if not request or not never_accepted(m, work, record) or set(audit) != {'new.cfg'}:
            raise RuntimeError('retired candidate audit configuration differs from its request')
        for name, expected in audit.items():
            path=work/name;m.t.secure(path,limit=m.MIB)
            # A proof holds the configuration content. A proof from before that holds its digest.
            if (path.read_text()!=expected['content'] if 'content' in expected else m.checksum(path)!=expected['sha512']) or path.stat().st_size!=expected['bytes']:
                raise RuntimeError('retired candidate audit configuration changed')
    return True


def never_accepted(m, work, record):
    """True for a candidate that dom0 never selects again: abandoned before boot, or failed.

    A failed operation selects the last accepted generation, never its own candidate.
    """
    journal = m.read(work/'journal.json') if (work/'journal.json').exists() else {}
    return (record.get('stage') == 'abandoned' and journal.get('stage') == 'recovered') or journal.get('stage') == 'failed'


def created_data(request):
    """Return the data LV that a first migration created, or no LV.

    A later generation keeps the data LV of its predecessor; a first migration
    allocates a new one. Only an unused candidate releases that new LV.
    """
    return [path for path in request.get('retained_disks', {}) if path not in request['old_disks']]


def candidate_data(m, record, request, accepted_disks):
    """Return the checked fields of the data LV that an unused gateway candidate created.

    A gateway data LV holds only a copy of the controller record and caches;
    see doc/platform-updates.md. An accepted generation keeps a data LV that it shares.
    """
    if record.get('role') != 'vpn-egress': return {}
    for data in created_data(request):
        if data in accepted_disks: continue
        if record['new_disks'].get(data) != request['retained_disks'][data]:
            raise RuntimeError('candidate data LV differs from its service record')
        tag = 'klokast.vm-update.'+record['operation_id']+'.data'
        found = m.owned(data, tag=tag)
        if found != request['retained_disks'][data]:
            raise RuntimeError('retirement LV UUID or size differs')
        return {'data_lv':data, 'data_identity':found, 'data_tag':tag}
    return {}


def resource(m, work, record, request=None, *, boot_config=None, unused=False, accepted_disks=()):
    if released(m, work, record):
        # On 2026-12-06 the retirement of two returned first migrations of
        # k001-vpn-egress released their roots and kept their new data LVs.
        proof = m.read(work/'retired.json')
        if not (request and unused) or 'data_lv' in proof: return None
        if not any(Path(path).exists() for path in created_data(request)): return None
        data = candidate_data(m, record, request, accepted_disks)
        if not data: return None
        item = dict({k:v for k,v in proof.items() if k not in ('kind','plan_sha512')}, **data)
        ops_retirement.no_references(adapter(m), dict(item, root_lv=data['data_lv']))
        return item
    if request:
        journal = m.read(work/'journal.json')
        finished = never_accepted(m, work, record) if unused else (
                        journal['stage'] == 'complete' and record['reboot_verification']['status'] == 'complete')
        if (not finished or
                request['new_disks'] != record['new_disks'] or request['new_uuid'] != record['new_uuid'] or
                len(record['new_disks']) not in ((1,2) if record.get('role') == 'vpn-egress' else (2,) if retained(record.get('role')) else (1,))):
            raise RuntimeError('service generation has incomplete or conflicting ownership evidence')
        root = generation_root(record)
        if root in request.get('retained_disks', {}):
            raise RuntimeError('generation retirement must never select a retained disk')
        identity = record['new_disks'][root]
        tag = 'klokast.vm-update.'+record['operation_id']+'.root'
        names = ('kernel','initramfs','new.cfg')
        expected = {Path(k).name:v for k,v in request['new_artifacts'].items()}
    else:
        if record.get('stage') != 'ready' or vm_roles.kind(record.get('role')) not in ('vpn-egress', *INFRASTRUCTURE):
            raise RuntimeError('original service assignment is not ready')
        root = record.get('root_lv','/dev/vg0/lv_'+record['role']); identity = {'uuid':record['lv_uuid']}
        tag = record.get('lv_tag'); names = ('kernel','initramfs',record['role']+'.cfg')
        if not tag:
            raise RuntimeError('original service root lacks protected ownership evidence')
        expected = record['artifacts']
        if not boot_config: raise RuntimeError('original service boot assignment has no protected boot configuration')
    actual = m.owned(root, tag=tag)
    if actual['uuid'] != identity['uuid'] or ('bytes' in identity and actual['bytes'] != identity['bytes']):
        raise RuntimeError('retirement LV UUID or size differs')
    state = {'root_lv':root,'lv_uuid':identity['uuid'],'lv_tag':tag,'work':str(work)}
    ops_retirement.no_references(adapter(m), state)
    if request and unused:
        state.update(candidate_data(m, record, request, accepted_disks))
        if 'data_lv' in state:
            ops_retirement.no_references(adapter(m), dict(state, root_lv=state['data_lv']))
    files = {}
    for name in names:
        path = work/name; m.t.secure(path, limit=256*m.MIB)
        if name.endswith('.cfg'):
            # The staged candidate configuration is its own record; an original
            # boot file must match the content that its assignment holds.
            content = path.read_text()
            if boot_config is not None and content != boot_config:
                raise RuntimeError('service retirement boot configuration differs')
            files[name] = {'content':content,'bytes':path.stat().st_size}
            continue
        if m.checksum(path) != expected[name]['sha512']:
            raise RuntimeError('service retirement boot checksum differs')
        files[name] = {'sha512':expected[name]['sha512'],'bytes':path.stat().st_size}
    # Recovery reads both staged configurations even after an unused candidate
    # disk is retired. Keep the small checked configuration as audit evidence.
    audit = {'new.cfg':files.pop('new.cfg')} if unused else {}
    return dict(state, bytes=actual['bytes'], files=files, audit_files=audit)


def plan(m, box, role='vpn-egress'):
    observed = m.status(box, role, lock_held=True)
    if observed['pending']: raise RuntimeError('incomplete service operation blocks generation retirement')
    assignment = observed['assignment']; current = observed['installed']
    fenced = bool(assignment) and assignment.get('stage') == 'failed'
    if fenced:
        # A failed operation selects the last accepted generation, stopped. Keep
        # that root; the failed candidates are deleted below.
        current = next((m.read(path) for path in (m.t.BASE/'operations').glob('*/service.json')
                        if m.read(path).get('new_uuid') == assignment.get('vm_uuid')), None)
    if not current: return {'kind':('klokast.'+role+'-retirement.v1' if retained(role) else 'klokast.vpn-retirement.v1'),'box':box,'role':role,'current':None,'items':[],'records':{},'unknown_unchanged':[]}
    if retained(role) and assignment is None:
        return {'kind':'klokast.'+role+'-retirement.v1','box':box,'role':role,'current':None,'items':[],
                'records':{},'unknown_unchanged':[]}
    if assignment['configuration_drift'] or assignment['autostart_drift'] or assignment['runtime'] != ('stopped' if fenced else 'running'):
        raise RuntimeError('service current assignment differs; refuse generation retirement')
    if vm_roles.kind(role) in INFRASTRUCTURE and not fenced and current.get('reboot_verification', {}).get('status') != 'complete':
        raise RuntimeError('current '+role+' reboot verification must finish before root retirement')
    records = {}
    for path in sorted((m.t.BASE/'operations').glob('*/service.json')):
        value = m.read(path)
        if value.get('role') != role: continue
        if value.get('box') != box or value.get('operation_id') != path.parent.name:
            raise RuntimeError('service operation belongs to another target')
        if value['new_uuid'] in records:raise RuntimeError('service generation UUID is repeated')
        records[value['new_uuid']] = (path.parent, value)
    chain = []; selected = current; seen = set()
    while selected:
        if selected['new_uuid'] in seen: raise RuntimeError('service generation history has a cycle')
        seen.add(selected['new_uuid']); chain.append(records[selected['new_uuid']])
        previous = records.get(selected['old_uuid'])
        if previous:
            if previous[1]['new_disks'] != selected['old_disks']:
                raise RuntimeError('service predecessor disk identity differs')
            selected = previous[1]
        else: break
    items=[]; unknown=[]; bindings={}
    accepted_disks={path for _,record in chain for side in ('old_disks','new_disks') for path in record[side]}
    for work, record in chain:
        bindings[str(work/'service.json')] = record
    # Recovery never selects an older root after acceptance. Keep the current one only.
    kept = 1
    for work, record in chain[kept:]:
        try:
            # A root that an older failed operation selected keeps its staged configuration.
            item=resource(m,work,record,m.read(work/'request.json'),unused=never_accepted(m,work,record),accepted_disks=accepted_disks)
            if item:
                items.append(item)
                for name in ('request.json','journal.json'):
                    bindings[str(work/name)]=m.read(work/name)
        except (RuntimeError,OSError,KeyError) as error:
            unknown.append({'resource':str(work),'reason':str(error)})
    # Abandonment proves that boot was never attempted and the source was
    # recovered. A failed operation selects the last accepted generation. No
    # boot selects either candidate again, so its root uses the same checked deletion.
    for guest_uuid, (work, record) in records.items():
        if guest_uuid in seen or not never_accepted(m, work, record): continue
        try:
            item=resource(m,work,record,m.read(work/'request.json'),unused=True,accepted_disks=accepted_disks)
            if item:
                items.append(item)
                bindings[str(work/'service.json')]=record
                for name in ('request.json','journal.json'):
                    bindings[str(work/name)]=m.read(work/name)
        except (RuntimeError,OSError,KeyError) as error:
            unknown.append({'resource':str(work),'reason':str(error)})
    original = m.t.BASE.parent/'klokast-infrastructure'/role
    if role != 'router' and (original/'assignment.json').exists():
        record=m.read(original/'assignment.json'); oldest=chain[-1][1]
        root=record.get('root_lv','/dev/vg0/lv_'+role)
        if record.get('uuid') == oldest['old_uuid'] and oldest['old_disks'].get(root,{}).get('uuid') == record.get('lv_uuid'):
            bindings[str(original/'assignment.json')]=record
            old_request=m.read(chain[-1][0]/'request.json')
            # Common recovery can render the same source boot definition with
            # different bytes. The legacy controller record still owns its
            # saved boot file, which must match that record's exact content.
            source=m.t.secure(chain[-1][0]/'old.cfg').read_text()
            boot=record.get('boot_config',source) if role=='ops' else source
            work=Path(record.get('work',str(original)))
            try:
                item=resource(m,work,record,boot_config=boot)
                if item:items.append(item)
            except (RuntimeError,OSError,KeyError) as error:
                unknown.append({'resource':str(work),'reason':str(error)})
        else:unknown.append({'resource':str(original),'reason':'original assignment is not the recorded predecessor'})
    known=set(accepted_disks)
    known.update(path for item in items for path in (item['root_lv'],item.get('data_lv')) if path)
    volumes=json.loads(m.run(['lvs','--reportformat','json','-o','lv_path,lv_uuid','vg0']).stdout)
    for report in volumes['report']:
        for row in report['lv']:
            path=row['lv_path'].strip()
            if path.startswith('/dev/vg0/vmupd_') and path not in known:
                unknown.append({'resource':path,'reason':'outside accepted service history; left unchanged'})
    return {'kind':('klokast.'+role+'-retirement.v1' if retained(role) else 'klokast.vpn-retirement.v1'),'box':box,'role':role,'current':assignment,'items':items,'records':bindings,'unknown_unchanged':unknown}


def apply(m, proposal):
    observed=m.status(proposal['box'],proposal.get('role','vpn-egress'),lock_held=True)
    if observed['pending'] or observed['assignment'] != proposal['current']:
        raise RuntimeError('service assignment changed during retirement')
    for path,value in proposal['records'].items():
        if m.read(Path(path)) != value:raise RuntimeError('service audit record changed during retirement')
    for item in proposal['items']:
        root=Path(item['root_lv']);work=Path(item['work'])
        ops_retirement.no_references(adapter(m), item)
        exists=root.exists() or root.is_symlink()
        if exists:
            m.owned(str(root),{'uuid':item['lv_uuid'],'bytes':item['bytes']},item['lv_tag'])
        audit=item.get('audit_files',{})
        for name, expected in dict(item['files'],**audit).items():
            path=work/name
            if name in audit or path.exists() or path.is_symlink():
                m.t.secure(path,limit=256*m.MIB)
                # A configuration entry holds the file content; an artifact entry its image checksum.
                if (path.read_text()!=expected['content'] if 'content' in expected else m.checksum(path)!=expected['sha512']) or path.stat().st_size!=expected['bytes']:
                    raise RuntimeError('planned service boot file changed during deletion')
        if exists:m.run(['lvremove','--yes',str(root)])
        if 'data_lv' in item:
            data=Path(item['data_lv'])
            ops_retirement.no_references(adapter(m), dict(item, root_lv=item['data_lv']))
            if data.exists() or data.is_symlink():
                m.owned(str(data),item['data_identity'],item['data_tag'])
                m.run(['lvremove','--yes',str(data)])
        for name in item['files']:
            (work/name).unlink(missing_ok=True);m.t.syncdir(work)
    ops_retirement.persist(adapter(m))
    for item in proposal['items']:
        work=Path(item['work']);m.t.store(work/'retired.json',dict(item,kind=('klokast.'+proposal['role']+'-generation-retired.v1' if retained(proposal.get('role')) else 'klokast.vpn-generation-retired.v1')))
    return {'state':'complete','complete':True,
            'removed_disks':[path for v in proposal['items'] for path in (v['root_lv'],v.get('data_lv')) if path],
            'unknown_unchanged':proposal['unknown_unchanged']}


def remove_retired_original(m, role):
    """Delete klokast-infrastructure/ROLE when the common update owns the VM and its original root is retired."""
    original = m.t.BASE.parent/'klokast-infrastructure'/role
    path = original/'assignment.json'
    if role == 'router' or not path.exists() or not (m.t.BASE/'active'/(role+'.json')).exists():
        return None
    record = m.read(path)
    work = Path(record.get('work', str(original)))
    if work != original and original not in work.parents:
        raise RuntimeError('original '+role+' assignment names a work directory outside '+str(original))
    proof = work/'retired.json'
    if not proof.exists():
        return None
    root = record.get('root_lv', '/dev/vg0/lv_'+role)
    if m.read(proof).get('root_lv') != root:
        raise RuntimeError('retirement proof '+str(proof)+' names another root than '+root)
    if Path(root).exists() or Path(root).is_symlink():
        raise RuntimeError('retired original root '+root+' is present again')
    shutil.rmtree(original)
    m.t.syncdir(original.parent)
    return str(original)


def retire(m, box, dry_run=False, *, role='vpn-egress'):
    directory=m.t.BASE/('retirement-'+role if retained(role) else 'retirement');directory.mkdir(mode=0o700,exist_ok=True);m.t.secure(directory,True)
    pending=[p for p in directory.glob('*/plan.json') if not (p.parent/'complete.json').exists()]
    if len(pending)>1:raise RuntimeError('multiple interrupted service retirement plans require inspection')
    proposal=m.read(pending[0]) if pending else plan(m,box,role)
    if proposal['box']!=box or proposal.get('role','vpn-egress')!=role:
        raise RuntimeError('saved service deletion plan belongs to another box or role')
    if dry_run:return dict(proposal,state='planned')
    # An interrupted plan keeps its directory; a new plan gets a new random ID.
    work=pending[0].parent if pending else directory/uuid.uuid4().hex[:24];work.mkdir(mode=0o700,exist_ok=True)
    if (work/'complete.json').exists():result=m.read(work/'complete.json')
    else:
        if not (work/'plan.json').exists():m.t.store(work/'plan.json',proposal)
        result=apply(m,proposal);m.t.store(work/'complete.json',result)
    removed=remove_retired_original(m,role)
    return dict(result,removed_records=[removed]) if removed else result
