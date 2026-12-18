"""Exercise retained infrastructure migration only on disposable Xen test data."""
import hashlib
import json
import os
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import uuid

import vm_infrastructure_storage as storage

CHECKS = dict.fromkeys(('copy_verified','numeric_ownership','sqlite','symlinks','hardlinks',
                       'resume','no_reseed','wrong_volume_refused'),True)


def fixture_guard(name):
    """Run only in the networkless Xen test guest, with the fixture disk xvdd unmounted."""
    if (os.geteuid() != 0 or Path('/sys/hypervisor/type').read_text().strip() != 'xen' or
            Path('/sys/hypervisor/uuid').read_text().strip() == '00000000-0000-0000-0000-000000000000' or
            {p.name for p in Path('/sys/class/net').iterdir()} != {'lo'}):
        raise RuntimeError(name + ' requires a networkless Xen test guest, never dom0')
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        fields = line.split()
        if fields[fields.index('-') + 2].startswith('/dev/xvdd'):
            raise RuntimeError(name + ' disk is already mounted')


def test(run, operation, role):
    fixture_guard('infrastructure fixture')
    if role not in ('ops','air') or int(Path('/sys/class/block/xvdd/size').read_text())*512 != 256*1024**2:
        raise RuntimeError('infrastructure fixture requires its disposable 256 MiB disk')
    directory=Path('/mnt/control-storage-fixture');directory.mkdir(mode=0o700)
    source=directory/'old';source.mkdir()
    data=directory/'data'
    accounts={'neo':[1000,1000],**({'smith':[2001,2002],'minion':[2003,2004]} if role=='ops' else {'agent':[2001,2002]})}
    relative='home/smith/private/klokast/apps' if role=='ops' else 'home/agent'
    state=source/relative;state.mkdir(parents=True)
    payload=state/'state.db'
    with closing(sqlite3.connect(payload)) as connection, connection:
        connection.execute('CREATE TABLE state (value TEXT)')
        connection.execute('INSERT INTO state VALUES (?)',('before replacement',))
    payload.chmod(0o600);os.chown(payload,2001,2002)
    record_path='home/smith/private/klokast/air-maintenance/'+operation+'/progress.json'
    if role=='ops':
        record=source/record_path;record.parent.mkdir(parents=True)
        record.write_text('{"phase":"complete"}\n');record.chmod(0o600);os.chown(record,2001,2002)
    (state/'state-link').symlink_to('state.db');os.link(payload,state/'state-hardlink')
    filesystem=str(uuid.uuid4())
    value={'box':'boxa','role':role,'accounts':accounts,'filesystem_uuid':filesystem,
           'operation':operation,'machine_id':'a'*128,'migrate':True}
    previous_data,previous_device=storage.DATA,storage.DEVICE
    storage.DATA,storage.DEVICE=data,'/dev/xvdd'
    mounted=False
    try:
        # These are test disks selected and sized by the existing Xen harness.
        run(['dd','if=/dev/zero','of=/dev/xvdd','bs=1M','count=256','conv=fsync'])
        if role=='ops':
            # An existing controller filesystem can still be smaller than its
            # extended LV until the next Xen attachment exposes the new size.
            run(['mkfs.ext4','-F','-b','4096','-U',filesystem,'/dev/xvdd','32768'])
            data.mkdir()
            run(['mount','-t','ext4','/dev/xvdd',str(data)]);mounted=True
            (data/'growth-sentinel').write_bytes(b'preserve existing filesystem content')
            run(['umount',str(data)]);mounted=False
            # Require a recorded check after the last mount, as on a live
            # controller. A read-only e2fsck cannot satisfy resize2fs here.
            run(['tune2fs','-T','20000101000000','/dev/xvdd'])
        storage.mount(value,initialize=role=='air');mounted=True
        if role=='ops':
            if (data/'growth-sentinel').read_bytes()!=b'preserve existing filesystem content':
                raise RuntimeError('filesystem growth changed existing controller data')
            (data/'growth-sentinel').unlink()
            storage.atomic(data/'platform-ops-data.json',{'box':'boxa','filesystem_uuid':filesystem})
            (data/'download-sources').mkdir()
        original=storage.copy_state
        def interrupted(*args):
            original(*args)
            raise RuntimeError('synthetic interrupted copy')
        def interrupt(attempt):
            storage.copy_state=interrupted
            try:
                try:storage.seed(source,attempt)
                except RuntimeError as error:
                    if str(error)!='synthetic interrupted copy':raise
                else:raise RuntimeError('migration did not exercise interruption')
            finally:storage.copy_state=original
        interrupt(value)
        other='f'*24 if operation!='f'*24 else 'e'*24
        try:storage.seed(source,dict(value,operation=other,machine_id='0'*128))
        except RuntimeError:pass
        else:raise RuntimeError('migration accepted the partial copy of another source')
        # An abandoned partial copy of the same source restarts under the new operation.
        (data/'state'/'abandoned-partial').write_text('stale')
        value=dict(value,operation=other)
        interrupt(value)
        if (data/'state'/'abandoned-partial').exists():
            raise RuntimeError('migration kept an abandoned partial copy')
        storage.seed(source,value)
        if role=='ops' and (data/"state"/record_path).read_bytes()!=(source/record_path).read_bytes():
            raise RuntimeError('controller maintenance record was not retained')
        copied=data/'state'/relative
        target=copied/'state.db'
        if (hashlib.sha512(target.read_bytes()).digest()!=hashlib.sha512(payload.read_bytes()).digest() or
                (target.stat().st_uid,target.stat().st_gid,target.stat().st_mode&0o777)!=(2001,2002,0o600) or
                os.readlink(copied/'state-link')!='state.db' or not target.samefile(copied/'state-hardlink')):
            raise RuntimeError('infrastructure state content or metadata changed')
        with closing(sqlite3.connect(target)) as connection, connection:
            if connection.execute('PRAGMA integrity_check').fetchone()!=('ok',):raise RuntimeError('copied database is corrupt')
            connection.execute('UPDATE state SET value=?',('after first boot',))
        storage.seed(source,dict(value,migrate=False))
        with closing(sqlite3.connect(target)) as connection, connection:
            if connection.execute('SELECT value FROM state').fetchone()!=('after first boot',):
                raise RuntimeError('replacement restored stale root data')
        run(['umount',str(data)]);mounted=False
        try:storage.mount(dict(value,filesystem_uuid=str(uuid.uuid4())))
        except RuntimeError:pass
        else:
            mounted=True;raise RuntimeError('replacement accepted a different filesystem')
        return dict(CHECKS)
    finally:
        if mounted:run(['umount',str(data)])
        storage.DATA,storage.DEVICE=previous_data,previous_device
        shutil.rmtree(directory)
