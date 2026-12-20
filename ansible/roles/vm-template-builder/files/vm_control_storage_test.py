"""Exercise retained infrastructure storage only on disposable Xen test data."""
import os
from pathlib import Path
import shutil
import uuid

import vm_infrastructure_storage as storage

CHECKS = dict.fromkeys(('creation_seed','numeric_ownership','growth','no_reseed',
                       'no_marker_refused','wrong_volume_refused'),True)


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
    """Seed a new retained volume, keep it on a replacement, and refuse others (doc/platform-updates.md#vm-creation)."""
    fixture_guard('infrastructure fixture')
    if role not in ('ops','air') or int(Path('/sys/class/block/xvdd/size').read_text())*512 != 256*1024**2:
        raise RuntimeError('infrastructure fixture requires its disposable 256 MiB disk')
    directory=Path('/mnt/control-storage-fixture');directory.mkdir(mode=0o700)
    data=directory/'data'
    accounts={'neo':[1000,1000],**({'smith':[2001,2002],'minion':[2003,2004]} if role=='ops' else {'agent':[2001,2002]})}
    filesystem=str(uuid.uuid4())
    value={'box':'boxa','role':role,'accounts':accounts,'filesystem_uuid':filesystem,
           'operation':operation,'machine_id':None,'migrate':False,'initialize':True}
    previous_data,previous_device=storage.DATA,storage.DEVICE
    storage.DATA,storage.DEVICE=data,'/dev/xvdd'
    mounted=False
    try:
        # These are test disks selected and sized by the existing Xen harness.
        run(['dd','if=/dev/zero','of=/dev/xvdd','bs=1M','count=256','conv=fsync'])
        # A filesystem smaller than its LV grows at mount and keeps its content.
        run(['mkfs.ext4','-F','-b','4096','-U',filesystem,'/dev/xvdd','32768'])
        data.mkdir()
        run(['mount','-t','ext4','/dev/xvdd',str(data)]);mounted=True
        (data/'growth-sentinel').write_bytes(b'preserve existing filesystem content')
        run(['umount',str(data)]);mounted=False
        # Require a recorded check after the last mount, as on a live
        # controller. A read-only e2fsck cannot satisfy resize2fs here.
        run(['tune2fs','-T','20000101000000','/dev/xvdd'])
        storage.mount(value);mounted=True
        if (data/'growth-sentinel').read_bytes()!=b'preserve existing filesystem content':
            raise RuntimeError('filesystem growth changed existing data')
        (data/'growth-sentinel').unlink()
        try:storage.seed(value)
        except RuntimeError:pass
        else:raise RuntimeError('a replacement seeded a volume without an ownership record')
        if role=='ops':
            storage.seed(dict(value,creation=True))
            owner=(data/'download-sources').stat()
            if (owner.st_uid,owner.st_gid,owner.st_mode&0o777)!=(2001,2002,0o700):
                raise RuntimeError('created download-source state has other ownership')
        else:
            # Only a controller can be created; a runner volume gets the same seed here.
            storage.atomic(data/'platform-infrastructure-storage.json',storage.contract(value))
            for relative,kind in storage.mappings(role).items():
                if kind=='directory':
                    target=storage.safe_path(data/'state',relative);target.mkdir(parents=True,exist_ok=True)
                    os.chown(target,2001,2002)
        relative='home/smith/private/klokast' if role=='ops' else 'home/agent'
        state=data/'state'/relative
        if (state.stat().st_uid,state.stat().st_gid)!=(2001,2002):
            raise RuntimeError('created retained state has other numeric ownership')
        (state/'after-first-boot').write_text('kept')
        storage.seed(value)
        if (state/'after-first-boot').read_text()!='kept':
            raise RuntimeError('a replacement changed retained state')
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
