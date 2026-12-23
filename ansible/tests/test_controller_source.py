"""The controller source: frozen public and Instance commits reach the new ops root before boot.

See doc/controller.md#controller-source.
"""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for path in ('ansible/lib', 'ansible/roles/vm-update-recovery/files', 'ansible/roles/vm-service-update/files',
             'ansible/roles/vm-template-builder/files'):
    sys.path.insert(0, str(ROOT / path))
import vm_control_updates
import vm_service_finalization as finalization
import vm_control_personalize as guest

ORIGIN = 'ssh://git@ssh.github.com:443/example/klokast-instance.git'
OWNER = (os.getuid(), os.getgid())
REAL_RUN = subprocess.run


def unprivileged(command, **options):
    """Run Git as this test user: only root can set the user, group and groups of a child."""
    for key in ('user', 'group', 'extra_groups'):
        options.pop(key, None)
    return REAL_RUN(command, **options)


def git(*argv):
    return REAL_RUN(['git', *map(str, argv)], check=True, capture_output=True, text=True,
                    env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')).stdout.strip()


def repository(path, *messages):
    """Create a repository on main with one commit for each message; return the commit IDs."""
    git('init', '-q', '-b', 'main', path)
    commits = []
    for message in messages:
        (path / 'file').write_text(message + '\n')
        git('-C', path, 'add', 'file')
        git('-C', path, '-c', 'user.name=t', '-c', 'user.email=t@example.org', 'commit', '-q', '-m', message)
        commits.append(git('-C', path, 'rev-parse', 'HEAD'))
    return commits


# The frozen collection of a replacement; a test downloads no archive.
TOOLCHAIN = {'collection': {'version': '14.1.0', 'artifact': {'filename': 'community-general-14.1.0.tar.gz', 'sha256': 'c' * 64}}}


def fake_download(value, directory):
    path = Path(directory) / value['collection']['artifact']['filename']
    path.write_bytes(b'collection')
    return path


class ControllerArchiveTests(unittest.TestCase):
    def setUp(self):
        import vm_control_toolchains
        patcher = patch.object(vm_control_toolchains, 'download', side_effect=fake_download)
        patcher.start(); self.addCleanup(patcher.stop)

    def test_archive_holds_bundles_of_the_frozen_clones(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            public = repository(work / 'public', 'one', 'two')
            instance = repository(work / 'instance', 'a')
            archive = vm_control_updates.source_archive(work, public[-1], instance[-1], TOOLCHAIN)
            self.assertEqual(archive, work / vm_control_updates.SOURCE_ARCHIVE)
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            with tarfile.open(archive) as stream:
                self.assertEqual(stream.getnames(), ['public.bundle', 'instance.bundle', 'collection.tar.gz'])
            # The bundle must name the frozen commit, so a moved clone fails.
            archive.unlink()
            with self.assertRaisesRegex(RuntimeError, 'not the frozen commit'):
                vm_control_updates.source_archive(work, public[0], instance[-1], TOOLCHAIN)
            self.assertFalse(archive.exists())
            self.assertEqual([p.name for p in work.iterdir() if p.name.startswith('controller-source-')], [])


class Dom0SlotTests(unittest.TestCase):
    def test_only_a_controller_operation_with_source_commits_stores_an_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / 'upload.tar'; source.write_bytes(b'x' * 512)
            config = {'role': 'ops', 'controller_source': {}}
            with self.assertRaisesRegex(RuntimeError, 'requires their source archive'):
                finalization.store_source(work, config, None)
            with self.assertRaisesRegex(RuntimeError, 'no other operation accepts one'):
                finalization.store_source(work, {'role': 'router'}, source)
            finalization.store_source(work, {'role': 'router'}, None)
            self.assertFalse((work / finalization.SOURCE).exists())
            finalization.store_source(work, config, source)
            self.assertEqual((work / finalization.SOURCE).read_bytes(), source.read_bytes())
            state = {'operation_id': 'a' * 24, 'requested_configuration': config, 'stage': 'allocated'}
            finalization.require_source(work, state, None)
            finalization.drop_source(work, state)
            self.assertTrue((work / finalization.SOURCE).exists())
            for stage in ('finalized', 'abandoned'):
                (work / finalization.SOURCE).write_bytes(b'x')
                finalization.drop_source(work, dict(state, stage=stage))
                self.assertFalse((work / finalization.SOURCE).exists())
            # Until the finalizer used it, a resumed prepare needs the stored archive.
            with self.assertRaisesRegex(RuntimeError, 'is missing'):
                finalization.require_source(work, state, source)
            finalization.require_source(work, dict(state, stage='finalized'), None)


class GuestTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.public = repository(self.root / 'upstream-public', 'p1', 'p2')
        self.instance = repository(self.root / 'upstream-instance', 'i1', 'i2')
        self.bundles = self.root / 'bundles'; self.bundles.mkdir()
        for name, path in (('public.bundle', 'upstream-public'), ('instance.bundle', 'upstream-instance')):
            git('-C', self.root / path, 'bundle', 'create', self.bundles / name, 'HEAD')
        self.source = {'public_commit': self.public[-1], 'instance_commit': self.instance[-1],
                       'instance_origin': ORIGIN, 'collection': TOOLCHAIN['collection']}
        self.state = self.root / 'state'
        (self.state / 'home/smith/private/klokast').mkdir(parents=True)
        patcher = patch.object(guest.subprocess, 'run', side_effect=unprivileged)
        patcher.start(); self.addCleanup(patcher.stop)
        self.addCleanup(self.directory.cleanup)

    def private(self):
        return self.state / guest.PRIVATE

    def checkout(self):
        return self.private() / 'instance'

    def bundles_at(self, commit):
        """Return a bundle directory whose Instance bundle names COMMIT, as the controller makes it."""
        directory = Path(tempfile.mkdtemp(dir=self.root))
        clone = directory / 'clone'
        git('clone', '-q', self.root / 'upstream-instance', clone)
        git('-C', clone, 'checkout', '-q', '--detach', commit)
        git('-C', clone, 'bundle', 'create', directory / 'instance.bundle', 'HEAD')
        return directory

    def test_validation_accepts_only_commits_and_an_instance_origin(self):
        guest.validate_source({'role': 'ops', 'controller_source': self.source})
        guest.validate_source({'role': 'ops'})
        other = dict(TOOLCHAIN['collection'], artifact={'filename': 'community-general-1.0.0.tar.gz', 'sha256': 'c' * 64})
        for change in ({'public_commit': 'HEAD'}, {'instance_origin': 'https://example.org/x.git'},
                       {'extra': 1}, {'collection': other}):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, 'controller source'):
                guest.validate_source({'role': 'ops', 'controller_source': dict(self.source, **change)})
        with self.assertRaisesRegex(RuntimeError, 'controller source'):
            guest.validate_source({'role': 'air', 'controller_source': self.source})

    def test_archive_from_the_controller_unpacks_on_the_read_only_disk(self):
        work = self.root / 'work'
        for name in ('public', 'instance'):
            git('clone', '-q', self.root / ('upstream-' + name), work / name)
        import vm_control_toolchains
        with patch.object(vm_control_toolchains, 'download', side_effect=fake_download):
            archive = vm_control_updates.source_archive(work, self.public[-1], self.instance[-1], TOOLCHAIN)
        readonly = self.root / 'ro'; readonly.write_text('1\n')
        target = self.root / 'unpacked'; target.mkdir()
        with patch.object(guest, 'SOURCE_DEVICE', archive), patch.object(guest, 'SOURCE_READONLY', readonly):
            guest.unpack_source(target)
            self.assertEqual(sorted(p.name for p in target.iterdir()), ['collection.tar.gz', 'instance.bundle', 'public.bundle'])
            readonly.write_text('0\n')
            with self.assertRaisesRegex(RuntimeError, 'read-only'):
                guest.unpack_source(target)

    def test_unexpected_or_missing_members_are_refused(self):
        readonly = self.root / 'ro'; readonly.write_text('1\n')
        for names in (('public.bundle', 'evil'), ('public.bundle',), ('public.bundle', 'public.bundle')):
            archive = self.root / 'archive.tar'
            with tarfile.open(archive, 'w') as stream:
                for name in names:
                    entry = tarfile.TarInfo(name); entry.size = 1
                    stream.addfile(entry, io.BytesIO(b'x'))
            target = Path(tempfile.mkdtemp(dir=self.root))
            with self.subTest(names=names), patch.object(guest, 'SOURCE_DEVICE', archive), \
                    patch.object(guest, 'SOURCE_READONLY', readonly), self.assertRaises(RuntimeError):
                guest.unpack_source(target)

    def test_public_clone_is_on_main_at_the_frozen_commit_with_the_github_origin(self):
        public = self.root / 'home/smith/src/klokast/klokast-box'
        (self.root / 'home/smith').mkdir(parents=True)
        with patch.object(guest, 'PUBLIC', public):
            guest.install_public(OWNER, self.bundles, self.public[-1])
            self.assertEqual(git('-C', public, 'rev-parse', 'HEAD'), self.public[-1])
            self.assertEqual(git('-C', public, 'symbolic-ref', '--short', 'HEAD'), 'main')
            self.assertEqual(git('-C', public, 'remote', 'get-url', 'origin'), guest.PUBLIC_ORIGIN)
            self.assertEqual(git('-C', public, 'status', '--porcelain'), '')
            with self.assertRaisesRegex(RuntimeError, 'already has a public checkout'):
                guest.install_public(OWNER, self.bundles, self.public[-1])
        other = self.root / 'other/src/klokast/klokast-box'
        (self.root / 'other').mkdir()
        with patch.object(guest, 'PUBLIC', other), self.assertRaisesRegex(RuntimeError, 'not the frozen commit'):
            guest.install_public(OWNER, self.bundles, self.public[0])

    def test_first_replacement_creates_the_instance_checkout(self):
        guest.make_instance(OWNER, self.bundles, self.source, self.private(), '/home/smith/.ssh/github-klokast-instance')
        self.assertEqual(git('-C', self.checkout(), 'rev-parse', 'HEAD'), self.instance[-1])
        self.assertEqual(git('-C', self.checkout(), 'symbolic-ref', '--short', 'HEAD'), 'main')
        self.assertEqual(git('-C', self.checkout(), 'remote', 'get-url', 'origin'), ORIGIN)
        self.assertEqual(git('-C', self.checkout(), 'config', 'remote.origin.fetch'), '+refs/heads/main:refs/remotes/origin/main')
        self.assertEqual(git('-C', self.checkout(), 'config', 'branch.main.merge'), 'refs/heads/main')
        self.assertEqual(git('-C', self.checkout(), 'config', 'core.sshCommand'),
                         guest.INSTANCE_SSH.format('/home/smith/.ssh/github-klokast-instance'))
        self.assertEqual(git('-C', self.checkout(), 'status', '--porcelain'), '')

    def test_the_retained_checkout_is_made_again_and_none_of_its_git_configuration_runs(self):
        marker = self.root / 'planted-command-ran'
        for change in ('hook', 'fsmonitor', 'filter', 'local', 'branch', 'origin', 'diverged'):
            with self.subTest(change=change):
                if self.checkout().exists(): __import__('shutil').rmtree(self.checkout())
                git('clone', '-q', self.root / 'upstream-instance', self.checkout())
                git('-C', self.checkout(), 'remote', 'set-url', 'origin', ORIGIN)
                git('-C', self.checkout(), 'checkout', '-q', '-B', 'main', self.instance[0])
                command = 'touch ' + str(marker)
                if change == 'hook':
                    hook = self.checkout() / '.git/hooks/post-checkout'
                    hook.write_text('#!/bin/sh\n' + command + '\n'); hook.chmod(0o755)
                if change == 'fsmonitor':
                    git('-C', self.checkout(), 'config', 'core.fsmonitor', command + '; false #')
                if change == 'filter':
                    (self.checkout() / '.git/info').mkdir(exist_ok=True)
                    (self.checkout() / '.git/info/attributes').write_text('* filter=planted\n')
                    git('-C', self.checkout(), 'config', 'filter.planted.clean', command + '; cat')
                if change == 'local': (self.checkout() / 'file').write_text('local\n')
                if change == 'branch': git('-C', self.checkout(), 'checkout', '-q', '-b', 'topic')
                if change == 'origin': git('-C', self.checkout(), 'remote', 'set-url', 'origin', ORIGIN.replace('example', 'other'))
                if change == 'diverged':
                    (self.checkout() / 'file').write_text('diverged\n')
                    git('-C', self.checkout(), '-c', 'user.name=t', '-c', 'user.email=t@example.org', 'commit', '-q', '-am', 'local')
                (self.checkout() / 'planted.py').write_text('raise SystemExit(1)\n')
                guest.make_instance(OWNER, self.bundles, self.source, self.private(),
                                    '/home/smith/.ssh/github-klokast-instance-write')
                self.assertFalse(marker.exists())
                self.assertEqual(git('-C', self.checkout(), 'rev-parse', 'HEAD'), self.instance[-1])
                self.assertEqual(git('-C', self.checkout(), 'symbolic-ref', '--short', 'HEAD'), 'main')
                self.assertEqual(git('-C', self.checkout(), 'remote', 'get-url', 'origin'), ORIGIN)
                self.assertFalse((self.checkout() / 'planted.py').exists())
                self.assertFalse((self.checkout() / '.git/info/attributes').exists())
                self.assertEqual(sorted(p.name for p in (self.checkout() / '.git/hooks').iterdir() if not p.name.endswith('.sample')), [])
                self.assertEqual(git('-C', self.checkout(), 'config', 'core.sshCommand'),
                                 guest.INSTANCE_SSH.format('/home/smith/.ssh/github-klokast-instance-write'))

    def test_the_checkout_uses_the_retained_write_key_only_when_it_is_present(self):
        ssh = self.state / 'home/smith/.ssh'; ssh.mkdir(parents=True)
        self.assertEqual(guest.instance_key(self.state), '/home/smith/.ssh/github-klokast-instance')
        (ssh / 'github-klokast-instance-write').write_text('')
        self.assertEqual(guest.instance_key(self.state), '/home/smith/.ssh/github-klokast-instance')
        (ssh / 'github-klokast-instance-write').write_text('key\n')
        self.assertEqual(guest.instance_key(self.state), '/home/smith/.ssh/github-klokast-instance-write')

    def test_an_ops_replacement_refuses_local_instance_changes_on_the_old_root(self):
        import vm_control_updates
        clean = {'controller': {'instance': {'head': 'a' * 40, 'origin': ORIGIN, 'clean': True}, 'checks': {'instance': None}}}
        vm_control_updates.require_clean_instance('boxa', clean)
        dirty = {'controller': {'instance': {'head': 'a' * 40, 'origin': ORIGIN, 'clean': False}, 'checks': {'instance': None}}}
        with self.assertRaisesRegex(RuntimeError, 'boxa-ops has local changes in /home/smith/private/klokast/instance.*No disks'):
            vm_control_updates.require_clean_instance('boxa', dirty)
        # A broken root that cannot report its checkout is still replaced; the progress names the error.
        broken = {'controller': {'instance': None, 'checks': {'instance': 'RuntimeError: git rev-parse HEAD failed'}}}
        with patch('platform_maintenance.progress') as progress:
            vm_control_updates.require_clean_instance('boxa', broken)
        self.assertIn('git rev-parse HEAD failed', progress.call_args.args[0])

    def test_smith_reaches_the_retained_checkout_through_a_bind_at_its_boot_path(self):
        # The retained state root is root-only; Git as smith works only through the bind.
        calls = []
        with patch.object(guest.base, 'run', side_effect=calls.append):
            with guest.retained_private(self.state) as private:
                self.assertEqual(private, Path('/home/smith/private/klokast'))
                self.assertEqual(calls, [['mount', '-o', 'bind', str(self.private()), '/home/smith/private/klokast']])
            self.assertEqual(calls[-1], ['umount', '/home/smith/private/klokast'])
            calls.clear()
            with self.assertRaisesRegex(RuntimeError, 'failed'), guest.retained_private(self.state):
                raise RuntimeError('failed')
            self.assertEqual(calls[-1], ['umount', '/home/smith/private/klokast'])

    def test_errors_name_the_git_command_and_its_native_text(self):
        with self.assertRaisesRegex(RuntimeError, r'git -C .* rev-parse HEAD failed with exit status \d+: fatal'):
            guest.git(OWNER, '-C', self.root / 'absent', 'rev-parse', 'HEAD')


def rendered_declaration():
    import yaml
    tasks = yaml.safe_load((ROOT / 'ansible/roles/ops-controller/tasks/rendered-files.yml').read_text())
    files = dict(tasks[1]['ansible.builtin.set_fact']['ops_controller_rendered_files'])
    schedule = yaml.safe_load((ROOT / 'ansible/roles/ops-controller/tasks/nightly-schedule.yml').read_text())
    files.update(schedule[-1]['ansible.builtin.set_fact']['ops_controller_nightly_files'])
    return files


class RenderedFileTests(unittest.TestCase):
    """The controller files that the guardian renders from inventory values."""

    def files(self):
        return {path: dict(entry, content='rendered ' + path + '\n') for path, entry in rendered_declaration().items()}

    def value(self, files):
        return {'role': 'ops', 'accounts': {'smith': [os.getuid(), os.getgid()], 'minion': [os.getuid(), os.getgid()]},
                'infrastructure_creation': {'ops_files': files}}

    def test_the_declaration_and_the_finalizer_list_name_the_same_files_modes_and_owners(self):
        declared = {path: (entry['mode'], entry['owner'], entry['group']) for path, entry in rendered_declaration().items()}
        listed = {'/' + name: (format(mode, '04o'), owner, group) for name, (mode, owner, group) in guest.OPS_FILES.items()}
        self.assertEqual(declared, listed)

    def test_the_finalizer_writes_each_file_and_checks_each_sudoers_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = []
            with patch.object(guest.os, 'fchown'), patch.object(guest.os, 'chown'), \
                    patch.object(guest.base, 'run', side_effect=calls.append):
                guest.write_ops_files(self.value(self.files()), root=root)
            for name, (mode, _owner, _group) in guest.OPS_FILES.items():
                self.assertEqual((root / name).read_text(), 'rendered /' + name + '\n')
                self.assertEqual((root / name).stat().st_mode & 0o777, mode, name)
            self.assertEqual(sorted(tuple(call[:-1]) for call in calls),
                             sorted(tuple(check) for check in guest.CHECKS.values()))
            self.assertEqual(len(calls), 6)
            self.assertEqual([p.name for p in root.rglob('.ops-file-*')], [])

    def test_the_declared_entry_point_is_valid_shell(self):
        import subprocess
        for name in ('ops-controller-nightly',):
            content = rendered_declaration()['/usr/local/sbin/' + name]['content']
            subprocess.run(['/bin/sh', '-n'], input=content, text=True, check=True)

    def test_a_failed_sudoers_check_writes_no_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def visudo(argv):
                raise RuntimeError('guest finalization command failed: /usr/sbin/visudo: syntax error')
            with patch.object(guest.os, 'fchown'), patch.object(guest.os, 'chown'), \
                    patch.object(guest.base, 'run', side_effect=visudo), self.assertRaisesRegex(RuntimeError, 'syntax error'):
                guest.write_ops_files(self.value(self.files()), root=root)
            self.assertFalse((root / 'etc/sudoers.d/10-smith-tailscale').exists())
            self.assertEqual([p.name for p in root.rglob('.ops-file-*')], [])

    def test_a_render_with_another_file_list_mode_or_owner_is_refused(self):
        files = self.files()
        guest.validate_ops_files({'infrastructure_creation': {'ops_files': files}})
        guest.validate_ops_files({'infrastructure_creation': {}})
        for change in ({'/etc/shadow': dict(files['/etc/conf.d/ntpd'])},
                       {'/etc/sudoers.d/20-minion-immich': dict(files['/etc/sudoers.d/20-minion-immich'], mode='0644')},
                       {'/home/smith/.gitconfig': dict(files['/home/smith/.gitconfig'], owner='root')},
                       {'/etc/conf.d/ntpd': dict(files['/etc/conf.d/ntpd'], content='')}):
            with self.subTest(change=list(change)), self.assertRaisesRegex(RuntimeError, 'rendered controller file'):
                guest.validate_ops_files({'infrastructure_creation': {'ops_files': dict(files, **change)}})


class TreeFileTests(unittest.TestCase):
    """The static controller files: one list for the finalizer and the ops-controller role."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name in ('chown', 'fchown'):
            patcher = patch.object(guest.os, name); patcher.start(); self.addCleanup(patcher.stop)
        self.value = json.loads((ROOT / guest.TREE_FILES).read_text())

    def test_the_finalizer_installs_each_listed_file_and_module_from_the_public_tree(self):
        # The image has the init scripts of its packages.
        (self.root / 'etc/init.d').mkdir(parents=True)
        for name in self.value['default_services']:
            (self.root / 'etc/init.d' / name).write_text('#!/sbin/openrc-run\n')
        count = guest.install_tree(public=ROOT, root=self.root)
        for name in ('crond', 'ntpd'):
            self.assertEqual(os.readlink(self.root / 'etc/runlevels/default' / name), '/etc/init.d/' + name)
        modules = len(list((ROOT / 'ansible/lib').glob('*.py'))) + len(list((ROOT / 'ansible/lib/app_support').glob('*.py')))
        self.assertEqual(count, len(self.value['files']) + modules)
        for entry in self.value['files']:
            target = self.root / entry['destination'][1:]
            self.assertEqual(target.read_bytes(), (ROOT / entry['source']).read_bytes(), entry['destination'])
            self.assertEqual(oct(target.stat().st_mode & 0o777), oct(int(entry['mode'], 8)), entry['destination'])
        self.assertEqual(os.readlink(self.root / 'etc/runlevels/boot/klokast-controller-runtime'),
                         '/etc/init.d/klokast-controller-runtime')
        self.assertTrue((self.root / 'usr/local/lib/klokast/app_support').is_dir())
        # A second run on the same root gives the same result.
        self.assertEqual(guest.install_tree(public=ROOT, root=self.root), count)

    def test_unsafe_sources_and_destinations_are_refused(self):
        public = self.root / 'public'; (public / 'bin').mkdir(parents=True)
        (public / 'bin/tool').write_text('#!/bin/sh\n')
        (public / 'bin/link').symlink_to('/etc/shadow')
        for source, destination, message in (('bin/link', '/usr/local/sbin/x', 'not a regular file'),
                                             ('bin/../bin/tool', '/usr/local/sbin/x', 'invalid controller tree source'),
                                             ('bin/tool', '/etc/shadow', 'invalid controller tree destination'),
                                             ('bin/tool', '/usr/local/sbin/../../../etc/x', 'invalid controller tree destination')):
            with self.subTest(source=source, destination=destination), self.assertRaisesRegex(RuntimeError, message):
                guest.put_tree_file(guest.tree_source(public, source), guest.tree_destination(self.root, destination), 0o755)

    def test_the_list_holds_the_declared_wrappers(self):
        import yaml
        variables = yaml.safe_load((ROOT / 'ansible/inventory-policy/group_vars/ops.yml').read_text())
        installed = {entry['destination'] for entry in self.value['files']}
        secret = ['ksa-static-site', 'ksa-instance-key', 'ksa-air-git']
        self.assertIn(str(secret), variables['ops_controller_secret_authority_wrappers'].replace('"', "'"))
        for name in variables['ops_controller_tailscale_wrappers'] + secret:
            self.assertIn('/usr/local/sbin/' + name, installed)
        self.assertEqual(len(installed), len(self.value['files']))

    def test_the_role_installs_the_listed_files_only_through_the_list(self):
        import yaml
        listed = {entry['destination'] for entry in self.value['files']}
        def walk(tasks):
            for task in tasks or []:
                yield from walk(task.get('block'))
                yield task
        for path in sorted((ROOT / 'ansible/roles/ops-controller/tasks').glob('*.yml')):
            for task in walk(yaml.safe_load(path.read_text())):
                copy = task.get('ansible.builtin.copy')
                if isinstance(copy, dict) and copy.get('dest') in listed:
                    self.fail(path.name + ' installs ' + copy['dest'] + ' outside the tree file list')


class DirectoryTests(unittest.TestCase):
    """The controller directories of the tree list, on the new root or in the retained state."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.owners = []
        patcher = patch.object(guest.os, 'chown', side_effect=lambda path, uid, gid: self.owners.append((str(path), uid, gid)))
        patcher.start(); self.addCleanup(patcher.stop)
        self.accounts = {'smith': [1002, 1002], 'minion': [1003, 1003]}
        self.entries = [{'path': '/var/lib/klokast/approved-state/apps', 'owner': 'root', 'group': 'minion', 'mode': '2770'},
                        {'path': '/var/lib/klokast/approved-state', 'owner': 'root', 'group': 'minion', 'mode': '0750'},
                        {'path': '/var/log/klokast', 'owner': 'root', 'group': 'root', 'mode': '0755'}]

    def test_the_root_gets_each_directory_outside_a_retained_bind_with_its_owner_and_mode(self):
        guest.make_directories(self.entries, self.accounts, self.base, ('var/log/klokast',), retained=False)
        state = self.base / 'var/lib/klokast/approved-state'
        self.assertEqual(oct(state.stat().st_mode & 0o7777), '0o750')
        self.assertEqual(oct((state / 'apps').stat().st_mode & 0o7777), '0o2770')
        self.assertIn((str(state / 'apps'), 0, 1003), self.owners)
        self.assertFalse((self.base / 'var/log/klokast').exists())
        guest.make_directories(self.entries, self.accounts, self.base, ('var/log/klokast',), retained=True)
        self.assertTrue((self.base / 'var/log/klokast').is_dir())

    def test_a_symbolic_link_in_a_path_is_refused(self):
        (self.base / 'var/lib').mkdir(parents=True)
        (self.base / 'var/lib/klokast').symlink_to(self.base)
        with self.assertRaisesRegex(RuntimeError, 'controller directory path is unsafe'):
            guest.make_directories(self.entries, self.accounts, self.base, (), retained=False)

    def test_the_tree_list_names_only_safe_directories(self):
        value = guest.tree_value(ROOT)
        self.assertIn({'path': '/home/smith/.ssh', 'owner': 'smith', 'group': 'smith', 'mode': '0700'}, value['directories'])
        self.assertEqual(len({v['path'] for v in value['directories']}), len(value['directories']))
        for path in ('/etc/klokast/../shadow', '/root/x', '/var/lib/klokast/.'):
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, 'invalid controller directory'):
                bad = dict(value, directories=[{'path': path, 'owner': 'root', 'group': 'root', 'mode': '0700'}])
                with patch.object(guest, 'tree_source') as source:
                    source.return_value.read_text.return_value = json.dumps(bad)
                    guest.tree_value(ROOT)

    def test_the_mirror_of_the_image_repositories_is_published_with_a_newline(self):
        (self.base / 'etc/apk').mkdir(parents=True)
        (self.base / 'etc/apk/repositories').write_text(
            'https://mirrors.example.cn/alpine/v3.25/main\nhttps://mirrors.example.cn/alpine/v3.25/community\n')
        self.assertEqual(guest.publish_mirror(self.base), 'https://mirrors.example.cn/alpine')
        self.assertEqual((self.base / 'etc/klokast-alpine-mirror').read_text(), 'https://mirrors.example.cn/alpine\n')
        (self.base / 'etc/apk/repositories').write_text('/media/cdrom/apks\n')
        with self.assertRaisesRegex(RuntimeError, 'no HTTPS Alpine mirror'):
            guest.publish_mirror(self.base)




class OperationLockTests(unittest.TestCase):
    """A held installation lock names its path and the operation that holds it."""

    def test_the_error_names_the_lock_and_its_holder(self):
        import fcntl
        import platform_maintenance as maintenance
        import platform_source
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lock = root / 'operation.lock'
            lock.write_text('')
            inode = lock.stat().st_ino
            locks = root / 'locks'
            locks.write_text('1: POSIX  ADVISORY  WRITE 11 ca:10:%d 0 EOF\n2: FLOCK  ADVISORY  WRITE 9226 ca:10:%d 0 EOF\n'
                             % (inode + 1, inode))
            (root / '9226').mkdir()
            (root / '9226' / 'cmdline').write_bytes(b'/usr/bin/python3\0ops-controller-nightly\0--guardian\0--box\0k001\0')
            self.assertEqual(maintenance.lock_holder(inode, locks, root),
                             'PID 9226: /usr/bin/python3 ops-controller-nightly --guardian --box k001')
            self.assertEqual(maintenance.lock_holder(inode + 5, locks, root), 'no holder is listed in %s now' % locks)
            self.assertIn('its holder is unknown: %s' % (root / 'none'), maintenance.lock_holder(inode, root / 'none', root))
            # A real held lock, with the checks of the lock directory stubbed: this test does not run as root.
            held = os.open(lock, os.O_RDWR)
            fcntl.flock(held, fcntl.LOCK_EX)
            try:
                safe = os.stat_result((0o40755, 0, 0, 1, 0, 0, 0, 0, 0, 0))
                with patch.object(maintenance, 'LOCK', lock), \
                        patch.object(maintenance.Path, 'lstat', return_value=safe), \
                        patch.object(maintenance.os, 'fstat', return_value=os.stat_result((0o100600, inode, 0, 1, 0, 0, 0, 0, 0, 0))), \
                        patch.object(maintenance, 'lock_holder', return_value='PID 1: nightly'):
                    with self.assertRaisesRegex(platform_source.SourceError,
                                                'another operation holds the installation lock .*operation.lock '
                                                r'\(Resource temporarily unavailable\): PID 1: nightly'):
                        with maintenance.operation_lock():
                            pass
            finally:
                os.close(held)


if __name__ == '__main__':
    unittest.main()
