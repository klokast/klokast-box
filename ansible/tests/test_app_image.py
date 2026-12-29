"""The platform part of a connector VM image: boot, storage, network and one connector service."""
from pathlib import Path
import sys
import unittest

FILES=Path(__file__).resolve().parents[1]/'roles/appliance/files'
sys.path.insert(0,str(FILES))
sys.path.insert(0,str(FILES.parents[2]/'lib'))
CONFIG=dict(hostname='boxb-exit',gateway='192.168.200.1',tailscale_port=42002,network_interfaces='')


class ConnectorImageTest(unittest.TestCase):
    CONFIG=dict(CONFIG,tag='tag:app-demo',exit_node=True,service='demo',packages=['nftables'],dns_name='boxb-exit.example.ts.net',
                devices={'printer':'192.168.150.78','scan-unit':'192.168.150.79'},lan_subnet='192.168.1.0/24',data_dir='/var/lib/data/chain',role='passive',peer='boxa-exit',features={'prune-mib':10000,'rpcauth':'u:s$h','lan-rpc':False},
                containers=[],accounts=[],operations=[],operation_program=None,tailnet_ports=[80,8332],lan_ports=[631],files=[dict(name='connector-file-0',target='/etc/init.d/demo',mode='0755')])

    def configure(self,services=(),accounts='root:x:0:0::/:/bin/sh\n',**change):
        import app_image,json,shutil,tempfile
        directory=tempfile.TemporaryDirectory();self.addCleanup(directory.cleanup)
        root,inputs=Path(directory.name)/'root',Path(directory.name)/'inputs';inputs.mkdir()
        for level in ('default','boot'):(root/'etc/runlevels'/level).mkdir(parents=True)
        (root/'etc/init.d').mkdir(parents=True)
        for name in services:(root/'etc/init.d'/name).write_text('#!/sbin/openrc-run\n')
        (root/'etc/runlevels/default/crond').symlink_to('/etc/init.d/crond')
        for name in ('klokast-storage.openrc','klokast-storage','klokast-network.openrc','klokast-network',
                     'klokast-containers.openrc','klokast-containers','klokast-podman','klokast-operations.openrc','klokast-operation',
                     'app-selftest'):shutil.copy(FILES/name,inputs)
        (inputs/'connector-file-0').write_text('#!/sbin/openrc-run\n')
        (root/'etc/passwd').write_text(accounts);(root/'etc/group').write_text('root:x:0:\n')
        app_image.configure(root,{},dict(self.CONFIG,**change),inputs)
        return root

    def test_the_platform_owns_the_boot_and_starts_one_connector_service(self):
        root=self.configure()
        self.assertEqual({p.name for p in (root/'etc/runlevels/default').iterdir()},{'klokast-storage','klokast-network','demo'})
        self.assertEqual((root/'etc/klokast-app.conf').read_text().splitlines(),['KLOKAST_HOSTNAME=boxb-exit',
                         'KLOKAST_DNS_NAME=boxb-exit.example.ts.net','KLOKAST_TAG=tag:app-demo','KLOKAST_GATEWAY=192.168.200.1',
                         'KLOKAST_TAILSCALE_PORT=42002',
                         'KLOKAST_EXIT_NODE=1','KLOKAST_SERVICE=demo','KLOKAST_LAN_SUBNET=192.168.1.0/24','KLOKAST_DATA_DIR=/var/lib/data/chain',
                         'KLOKAST_ROLE=passive','KLOKAST_PEER=boxa-exit',
                         'KLOKAST_DEVICE_PRINTER=192.168.150.78','KLOKAST_DEVICE_SCAN_UNIT=192.168.150.79',
                         "KLOKAST_FEATURE_LAN_RPC='false'","KLOKAST_FEATURE_PRUNE_MIB='10000'","KLOKAST_FEATURE_RPCAUTH='u:s$h'"])
        self.assertEqual((root/'etc/init.d/demo').stat().st_mode&0o777,0o755)
        for target in ('/etc/init.d/klokast-network','/usr/local/libexec/app-selftest','/etc/runlevels/default/x'):
            with self.subTest(target=target),self.assertRaisesRegex(RuntimeError,'belongs to the Platform'):
                self.configure(files=[dict(name='connector-file-0',target=target,mode='0755')])
        with self.assertRaisesRegex(RuntimeError,'/etc/init.d/other'):self.configure(service='other')
        for features in ({'a':"x'y"},{'a':'x y'},{'A':'x'}):
            with self.subTest(features=features),self.assertRaisesRegex(RuntimeError,'invalid connector parameter'):
                self.configure(features=features)

    def test_lo_is_up_before_the_connector_service(self):
        # The service starts before the network. Without lo, Tor cannot bind 127.0.0.1, and bitcoind cannot
        # bind even 0.0.0.0: musl getaddrinfo with AI_ADDRCONFIG finds no IPv4 address.
        root=self.configure(services=('hostname','modules','localmount','loopback'))
        self.assertEqual({p.name for p in (root/'etc/runlevels/boot').iterdir()},{'hostname','modules','localmount','loopback'})
        # The self-test does not boot OpenRC: it starts loopback itself, before the service.
        lines=(FILES/'app-selftest').read_text().splitlines()
        loopback=[i for i,line in enumerate(lines) if line.startswith('/etc/init.d/loopback --nodeps start')]
        service=[i for i,line in enumerate(lines) if line.startswith('"/etc/init.d/$KLOKAST_SERVICE" --nodeps start')]
        self.assertEqual(len(loopback),1)
        self.assertEqual(len(service),1)
        self.assertLess(loopback[0],service[0])

    def test_device_modes_are_set_before_the_connector_service(self):
        # The initramfs leaves /dev/null at mode 0660; git as nobody then refuses to start.
        root=self.configure(services=('devfs','mdev'))
        self.assertTrue((root/'etc/runlevels/sysinit/mdev').is_symlink())
        lines=(FILES/'app-selftest').read_text().splitlines()
        mdev=[i for i,line in enumerate(lines) if line.startswith('/etc/init.d/mdev --nodeps start')]
        openrc=[i for i,line in enumerate(lines) if line.startswith('echo default >/run/openrc/softlevel')]
        service=[i for i,line in enumerate(lines) if line.startswith('"/etc/init.d/$KLOKAST_SERVICE" --nodeps start')]
        self.assertEqual([len(mdev),len(openrc),len(service)],[1,1,1])
        self.assertLess(openrc[0],mdev[0])
        self.assertLess(mdev[0],service[0])

    def test_only_an_image_with_container_images_has_podman(self):
        import app_image,appliance_common
        root=self.configure()
        self.assertFalse((root/'etc/containers').exists() or (root/'etc/init.d/klokast-containers').exists())
        self.assertIn('usr/bin/podman',appliance_common.ADMINISTRATIVE)
        images=[dict(name='server',image='ghcr.io/team/app@sha256:'+'a'*64,manifest='b'*64)]
        root=self.configure(containers=images)
        self.assertEqual({p.name for p in (root/'etc/runlevels/default').iterdir()},
                         {'klokast-storage','klokast-containers','klokast-network','demo'})
        # The VM runs only the images of its sealed root.
        self.assertEqual((root/'etc/containers/policy.json').read_text(),'{"default":[{"type":"reject"}]}\n')
        self.assertIn('additionalimagestores = ["/'+app_image.STORE+'"]',(root/'etc/containers/storage.conf').read_text())
        self.assertEqual((root/'etc/subuid').read_text(),'containers:100000:65536\n')
        with self.assertRaisesRegex(RuntimeError,'belongs to the Platform'):
            self.configure(containers=images,files=[dict(name='connector-file-0',target='/etc/containers/policy.json',mode='0644')])

    def test_the_account_of_the_containers_keeps_its_number(self):
        # The number owns the files of the data disk (R-DATA-ONLY), and the scripts of the VM use it.
        import app_image
        root=self.configure()
        for name,text in (('passwd','root:x:0:0::/:/bin/sh\n'),('group','root:x:0:\n'),('shadow','root:!::0:::::\n')):
            (root/'etc'/name).write_text(text)
        app_image.add_account(root)
        self.assertEqual((root/'etc/passwd').read_text().splitlines()[1],'containers:x:1000:1000::/run/containers-home:/sbin/nologin')
        self.assertEqual((root/'etc/shadow').read_text().splitlines()[1],'containers:!::0:::::')
        with self.assertRaisesRegex(RuntimeError,'already uses the account'):app_image.add_account(root)
        self.assertIn('--reuid=1000 --regid=1000 --clear-groups',(FILES/'klokast-podman').read_text())
        self.assertIn('chown 1000:1000',(FILES/'klokast-containers').read_text())

    PROGRAM=dict(operations=['put-secret','status'],operation_program=dict(path='/usr/local/libexec/demo/operation',user='demo'))

    def test_the_platform_runs_the_listener_as_the_account_of_the_connector(self):
        root=self.configure()
        self.assertFalse((root/'etc/init.d/klokast-operations').exists())
        self.assertNotIn('OPERATION',(root/'etc/klokast-app.conf').read_text())
        with self.assertRaisesRegex(RuntimeError,'operation_program: no package makes the account demo'):
            self.configure(accounts='root:x:0:0::/:/bin/sh\ndemonstration:x:9:9::/:/sbin/nologin\n',**self.PROGRAM)
        root=self.configure(accounts='demo:x:101:101::/:/sbin/nologin\n',**self.PROGRAM)
        self.assertEqual({p.name for p in (root/'etc/runlevels/default').iterdir()},{'klokast-storage','klokast-network','klokast-operations','demo'})
        self.assertEqual([line for line in (root/'etc/klokast-app.conf').read_text().splitlines() if 'OPERATION' in line],
                         ["KLOKAST_OPERATIONS='put-secret status'",'KLOKAST_OPERATION_PROGRAM=/usr/local/libexec/demo/operation','KLOKAST_OPERATION_USER=demo'])
        for target in ('/usr/local/libexec/klokast-operation','/etc/init.d/klokast-operations'):
            with self.subTest(target=target),self.assertRaisesRegex(RuntimeError,'belongs to the Platform'):
                self.configure(files=[dict(name='connector-file-0',target=target,mode='0755')],**self.PROGRAM)

    def answer(self,request,program):
        """The answer of the listener to one connection, as the controller reads it."""
        import connector_operation,subprocess,tempfile
        with tempfile.TemporaryDirectory() as directory:
            directory=Path(directory)
            (directory/'program').write_text('#!/bin/sh\n'+program);(directory/'program').chmod(0o755)
            (directory/'conf').write_text("KLOKAST_OPERATIONS='put-secret status'\nKLOKAST_OPERATION_PROGRAM=%s/program\n"%directory)
            (directory/'entry').write_text((FILES/'klokast-operation').read_text().replace('/etc/klokast-app.conf',str(directory/'conf')))
            result=subprocess.run(['sh',str(directory/'entry')],input=request,capture_output=True)
        self.assertEqual(result.stderr,b'')
        return connector_operation.answer_text(result.stdout,b'')

    def test_the_exit_status_of_the_program_decides_the_result(self):
        self.assertEqual(self.answer(b'put-secret\nthe value\nline 2','echo "$1:"; cat'),(True,'put-secret:\nthe value\nline 2'))
        self.assertEqual(self.answer(b'status\n','printf fine'),(True,'fine'))
        # A text `ok` of a failed program is no success.
        self.assertEqual(self.answer(b'status\n','echo broken >&2; echo ok; exit 3'),
                         (False,'broken\nok\n\nThe operation status failed with exit status 3.'))
        for request in (b'',b'\n',b'other\n',b'put-secret status\n',b'*\n',b'status/\n',b'$(id)\n'):
            with self.subTest(request=request):
                self.assertEqual(self.answer(request,'echo ran'),(False,'This VM does not have that operation.'))

    def test_the_filter_opens_only_the_ports_of_the_plan(self):
        import app_image,platform_resource_model,shutil,subprocess
        self.assertEqual(app_image.OPERATION_PORT,platform_resource_model.OPERATION_PORT)
        def rules(**change):return app_image.filter_rules(dict(self.CONFIG,**change))
        node=rules(exit_node=False)
        self.assertEqual([line.strip() for line in node.splitlines() if 'dport' in line],
                         ['iifname "eth0" udp dport 42002 accept','iifname "tailscale0" tcp dport { 80, 8332 } accept',
                          'iifname "eth0" ip saddr 192.168.1.0/24 tcp dport { 631 } accept'])
        self.assertEqual(node.count('policy drop;'),2)
        # Only the forwarding of an exit node is the task of the connector.
        self.assertNotIn('chain forward',rules(exit_node=True))
        self.assertIn('iifname "tailscale0" tcp dport 1024-65535 accept',rules(exit_node=True))
        operations=rules(exit_node=False,operations=['status'])
        self.assertIn('iifname "tailscale0" tcp dport { 80, 8332, 7700 } accept',operations)
        self.assertLess(operations.index('iifname "lo" tcp dport 7700 drop'),operations.index('iifname "lo" accept'))
        closed=rules(exit_node=False,tailnet_ports=[],lan_ports=[],lan_subnet='')
        self.assertFalse([line for line in closed.splitlines() if 'tcp dport' in line])
        # A connector filter that starts with `flush ruleset` still loads after this one, or before it.
        if shutil.which('nft') and subprocess.run(['unshare','-rn','true'],capture_output=True).returncode==0:
            for text in (node,operations,closed,rules(exit_node=True)):
                checked=subprocess.run(['unshare','-rn','nft','--check','--file','-'],input=text,text=True,capture_output=True)
                self.assertEqual((checked.returncode,checked.stderr),(0,''))
        network=(FILES/'klokast-network').read_text().splitlines()
        self.assertLess(network.index('nft --file /etc/klokast.nft'),network.index('ifup eth0'))
        # The VM sends from the port that its filter and the router permit: doc/architecture.md#connector-ipv6.
        self.assertTrue(any(line.startswith('/usr/sbin/tailscaled --port="$KLOKAST_TAILSCALE_PORT" ') for line in network))

    def test_a_declared_account_keeps_its_number_whatever_the_other_packages_are(self):
        # R-DATA-OWNER: a package takes the next free number, and the files of the data disk keep the old one.
        import app_image,os,tempfile
        from unittest import mock
        uid,gid=os.getuid(),os.getgid()
        def fixed(first,accounts):
            directory=tempfile.TemporaryDirectory();self.addCleanup(directory.cleanup)
            root=Path(directory.name);(root/'etc').mkdir();(root/'var').mkdir()
            (root/'etc/passwd').write_text('root:x:0:0::/:/bin/sh\n'+first+'tor:x:%d:%d::/var/lib/tor:/sbin/nologin\nbitcoin:x:%d:%d::/:/sbin/nologin\n'%(uid,gid,uid+1,gid))
            (root/'etc/group').write_text('root:x:0:\ntor:x:%d:bitcoin\nbitcoin:x:%d:\n'%(gid,gid+1))
            (root/'var/state').write_text('x');(root/'var/state').chmod(0o4750);(root/'var/link').symlink_to('state')
            changes=[]
            with mock.patch.object(os,'lchown',lambda path,*owner:changes.append((os.path.relpath(path,root),owner))):
                app_image.fix_accounts(root,accounts)
            self.assertEqual((root/'var/state').stat().st_mode&0o7777,0o4750)
            return (root/'etc/passwd').read_text().splitlines(),(root/'etc/group').read_text().splitlines(),changes
        numbers=[dict(name='tor',number=2001),dict(name='bitcoin',number=2002)]
        for first in ('','another:x:%d:%d::/:/sbin/nologin\n'%(uid+7,gid+7)):
            users,groups,changes=fixed(first,numbers)
            # Each primary group follows its group; the home directory and the members stay.
            self.assertEqual(users[-2:],['tor:x:2001:2001::/var/lib/tor:/sbin/nologin','bitcoin:x:2002:2001::/:/sbin/nologin'])
            self.assertEqual(groups,['root:x:0:','tor:x:2001:bitcoin','bitcoin:x:2002:'])
            self.assertLessEqual({('var/state',(2001,2001)),('var/link',(2001,2001))},set(changes))
        self.assertEqual(fixed('',[])[2],[])
        with self.assertRaisesRegex(RuntimeError,'no package makes the account cloudflared'):fixed('',[dict(name='cloudflared',number=2003)])
        with self.assertRaisesRegex(RuntimeError,'2001 is already in use in /etc/passwd'):fixed('x:x:2001:5::/:/x\n',numbers)

    def test_the_data_disk_holds_data_and_never_programs(self):
        # R-DATA-ONLY: the only mount of the data disk has no executables, devices or set-ID files.
        mounts=[line.strip() for line in (FILES/'klokast-storage').read_text().splitlines() if '/dev/xvdb' in line]
        self.assertEqual(mounts,['mount -t ext4 -o nosuid,nodev,noexec /dev/xvdb "$KLOKAST_DATA_DIR"','resize2fs /dev/xvdb'])

    def test_only_an_image_with_a_data_disk_keeps_the_resize_tool(self):
        import app_image,appliance_build,json
        from unittest import mock
        kept=[]
        with mock.patch.object(app_image.appliance_common,'seal',lambda root,kind,runtime,permitted:kept.append(set(runtime))):
            for data_dir in ('/var/lib/data/chain',''):
                with mock.patch.object(app_image.Path,'read_text',lambda path:json.dumps(dict(self.CONFIG,data_dir=data_dir))):
                    app_image.seal(Path('/'),{})
        self.assertEqual(kept[0]-kept[1],{'e2fsprogs','e2fsprogs-extra'})
        # The build input holds each kept package: the profile or the build adds it.
        profile=json.loads((FILES.parents[2]/'update-profiles/app-alpine-v1.json').read_text())['packages']
        self.assertLessEqual(set(app_image.DATA_DISK_RUNTIME),{*profile,*appliance_build.DATA_DISK_PACKAGES})



if __name__=='__main__':unittest.main()
