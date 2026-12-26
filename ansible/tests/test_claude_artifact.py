"""Claude Code image inputs and binary extraction; klokast-air tests the runner side."""
import contextlib
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
sys.path.insert(0, str(REPO / 'ansible/tests'))
import claude_artifact
from platform_updates import UpdateError

def package(version='2.1.311-r1', binary=b'#!/bin/sh\n'):
    """A minimal APK v2 layout: concatenated gzip tar segments."""
    output = io.BytesIO()
    for members in ((('.PKGINFO', ('pkgname = claude-code\npkgver = ' + version + '\narch = x86_64\n').encode()),),
                    (('usr/bin/claude', binary),)):
        segment = io.BytesIO()
        with tarfile.open(fileobj=segment, mode='w') as archive:
            for name, content in members:
                item = tarfile.TarInfo(name); item.size = len(content); item.mode = 0o755
                archive.addfile(item, io.BytesIO(content))
        output.write(gzip.compress(segment.getvalue()))
    return output.getvalue()


def frozen(directory, version='2.1.311-r1'):
    root = Path(directory) / 'claude'; root.mkdir()
    data = package(version)
    (root / ('claude-code-' + version + '.apk')).write_bytes(data)
    (root / 'APKINDEX.tar.gz').write_bytes(b'signed index')
    (root / claude_artifact.KEY_NAME).write_bytes(claude_artifact.KEY)
    return {'version': version, 'repository': claude_artifact.REPOSITORY,
            'file': 'claude/claude-code-' + version + '.apk', 'bytes': len(data),
            'sha512': hashlib.sha512(data).hexdigest(),
            'index_sha512': hashlib.sha512(b'signed index').hexdigest()}


class Artifact(unittest.TestCase):
    def test_pinned_key_and_versions_compare_numerically(self):
        self.assertEqual(hashlib.sha512(claude_artifact.KEY).hexdigest(), claude_artifact.KEY_SHA512)
        self.assertGreater(claude_artifact.version('2.1.311-r1'), claude_artifact.version('2.1.99'))
        self.assertEqual(claude_artifact.version('2.1.311 '[:-1]), claude_artifact.version('2.1.311-r2'))
        with self.assertRaisesRegex(UpdateError, 'unsupported'):
            claude_artifact.version('2.1.311-beta')

    def test_frozen_package_index_and_key_are_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            record = frozen(directory)
            claude_artifact.verify(directory, record)
            for change in ({'repository': 'https://example.invalid/apk'}, {'file': 'claude/other.apk'},
                           {'sha512': '0' * 128}, {'index_sha512': '0' * 128}, {'extra': True}):
                with self.assertRaises(UpdateError):
                    claude_artifact.verify(directory, dict(record, **change))
            (Path(directory) / 'claude' / claude_artifact.KEY_NAME).write_bytes(b'other key')
            with self.assertRaisesRegex(UpdateError, 'pinned key'):
                claude_artifact.verify(directory, record)

    def test_unexpected_artifact_file_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            record = frozen(directory)
            (Path(directory) / 'claude/extra').write_text('')
            with self.assertRaisesRegex(UpdateError, 'set changed'):
                claude_artifact.verify(directory, record)

    def test_stable_selection_requires_one_exact_package(self):
        resolver = claude_artifact.Resolver.__new__(claude_artifact.Resolver)
        for output, expected in (('claude-code-2.1.311-r1\n', '2.1.311-r1'), ('', None),
                                 ('claude-code-2.1.311-r1\nclaude-code-2.1.312-r1\n', None),
                                 ('claude-code-2.1.311\n', None)):
            with patch.object(resolver, 'apk', return_value=output, create=True):
                if expected:
                    self.assertEqual(resolver.latest(), expected)
                else:
                    with self.assertRaises(UpdateError):
                        resolver.latest()

    def test_a_failed_apk_step_keeps_its_native_text_without_the_url_query(self):
        resolver = claude_artifact.Resolver.__new__(claude_artifact.Resolver)
        resolver.options = ['/sbin/apk']
        for stderr, expected in (
                ('WARNING: updating and opening https://x/APKINDEX.tar.gz?t=SECRET: HTTP 403: Forbidden <b>\n',
                 'Claude Code APK update failed (exit status 1: WARNING: updating and opening '
                 'https://x/APKINDEX.tar.gz[redacted] HTTP 403: Forbidden <b>); '
                 'downloads.claude.ai refuses the network path in use'),
                ('ERROR: HTTP 503: Service Unavailable\n',
                 'Claude Code APK update failed (exit status 1: ERROR: HTTP 503: Service Unavailable)'),
                ('ERROR: DNS lookup error\n', 'Claude Code APK update failed (exit status 1: ERROR: DNS lookup error)')):
            with self.subTest(stderr=stderr), \
                    patch.object(claude_artifact.subprocess, 'run', return_value=Mock(returncode=1, stdout='', stderr=stderr)):
                with self.assertRaises(UpdateError) as caught:
                    resolver.apk('update', timeout=1)
                self.assertEqual(str(caught.exception), expected)


class BuildGuest(unittest.TestCase):
    def guest(self):
        loader = importlib.machinery.SourceFileLoader(
            'claude_build_guest', str(REPO / 'ansible/roles/vm-template-builder/files/vm-template-build-guest'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec); loader.exec_module(module)
        return module

    def test_only_the_verified_binary_is_installed_outside_the_package_database(self):
        guest = self.guest()
        with tempfile.TemporaryDirectory() as directory:
            inputs = Path(directory) / 'inputs'; inputs.mkdir()
            root = Path(directory) / 'root'; root.mkdir()
            record = frozen(inputs)
            with patch.object(guest, 'INPUT', inputs), patch.object(guest, 'ROOT', root), \
                    patch.object(guest, 'run', return_value='2.1.311 (Claude Code)') as run:
                guest.install_claude(record)
            self.assertEqual((root / 'opt/claude/bin/claude').read_bytes(), b'#!/bin/sh\n')
            self.assertEqual(str((root / 'usr/local/bin/claude').readlink()), '/opt/claude/bin/claude')
            self.assertEqual(json.loads((root / 'etc/klokast-claude.json').read_text()), record)
            self.assertFalse((root / 'lib/apk').exists())
            self.assertIn('--version', run.call_args.args[0])

    def test_changed_package_or_identity_is_refused(self):
        guest = self.guest()
        with tempfile.TemporaryDirectory() as directory:
            inputs = Path(directory) / 'inputs'; inputs.mkdir()
            root = Path(directory) / 'root'; root.mkdir()
            record = frozen(inputs)
            with patch.object(guest, 'INPUT', inputs), patch.object(guest, 'ROOT', root):
                with self.assertRaisesRegex(RuntimeError, 'checksum'):
                    guest.install_claude(dict(record, sha512='0' * 128))
                with self.assertRaisesRegex(RuntimeError, 'identity'):
                    guest.install_claude(dict(record, version='2.1.312-r1', file=record['file']))


if __name__ == '__main__':
    unittest.main()
