#!/usr/bin/env python3
"""Networkless appliance construction, using the common verified APK installer."""
import json
import os
from pathlib import Path
import subprocess
import base_build as base
import appliance_image


def main():
    args = base.parameters()
    base.require_disks()
    result = dict(kind='klokast.vm-template-build-result.v1', success=False,
                  operation_id=args['klokast_operation'], inputs_sha512=args['klokast_inputs'])
    loops = []
    try:
        manifest = base.unpack(args)
        config = json.loads((base.INPUT / 'appliance.json').read_text())
        # MBR layout: the read-only OS, then 128 MiB of disposable identity state at the end of the disk.
        state = int(Path('/sys/class/block/xvdb/size').read_text()) - 262144
        subprocess.run(['sfdisk', '/dev/xvdb'], input=f'label: dos\nstart=2048,size={state-2048},type=83\nstart={state},size=262144,type=83\n',
                       text=True, capture_output=True, check=True)
        base.run(['mdev','-s'])
        base.DISKS['root'] = Path('/dev/xvdb1')
        base.run(['mkfs.ext4', '-F', '-L', config['kind'] + '-state', '/dev/xvdb2'])
        Path('/state').mkdir()
        base.run(['mount', '/dev/xvdb2', '/state'])
        try:
            Path('/state').chmod(0o700)
            Path('/state/authkey').write_bytes((base.INPUT/'authkey').read_bytes())
            Path('/state/authkey').chmod(0o600)
        finally:
            base.run(['umount', '/state'])
        def baseline(m):
            base.install_tailscale(m)
            appliance_image.configure(base.ROOT, m, config, base.INPUT)
            if config['containers']:
                appliance_image.add_account(base.ROOT)
                appliance_image.import_containers(base.ROOT, config['containers'], '/dev/xvdf')
        base.baseline = baseline
        export = base.export_file
        sealed = {}
        def export_and_seal(path, device, maximum):
            value = export(path, device, maximum)
            if path.name == 'initramfs-virt':
                sealed.update(appliance_image.seal(base.ROOT, manifest))
            return value
        base.export_file = export_and_seal
        result.update(base.build(manifest), success=True)
        # base.build lists the build closure; the sealed image keeps only these packages.
        # Upstream Tailscale is installed at the paths of the Alpine package.
        result['runtime_packages'] = dict(sealed, tailscale=manifest['tailscale']['version'])
    except Exception as error:
        # Never emit subprocess output: the private capsule contains enrollment material.
        result['error'] = type(error).__name__ + ': ' + str(error)[:500]
        print(result['error'], flush=True)
    finally:
        for loop in reversed(loops):
            subprocess.run(['losetup', '-d', loop], check=True)
    with Path('/dev/xvde').open('wb', buffering=0) as stream:
        stream.write(json.dumps(result, sort_keys=True).encode()+b'\0')
        os.fsync(stream.fileno())
    return 0 if result['success'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
