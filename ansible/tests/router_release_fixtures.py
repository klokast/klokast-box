"""Shared router input fixtures."""
import hashlib
import json
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'ansible/lib'))
from platform_updates import digest

ENGINE = 'a' * 40
PROFILE = json.loads((REPO / 'ansible/update-profiles/router-alpine-v2.json').read_text())


def package(name, version='1-r0'):
    return {'name': name, 'version': version, 'origin': name, 'architecture': 'x86_64',
            'file': 'packages/' + name + '-' + version + '.apk', 'bytes': 100,
            'sha512': hashlib.sha512((name + version).encode()).hexdigest()}


def inputs(branch='v3.23'):
    value = {'kind': 'klokast.vm-template-inputs.v1', 'profile': 'router-alpine-v2',
                   'profile_sha512': digest(PROFILE), 'engine_commit': ENGINE,
                   'architecture': 'x86_64', 'branch': branch, 'world': sorted(PROFILE['packages']),
                   'repositories': [PROFILE['repository_origin'] + '/' + branch + '/' + name
                                    for name in PROFILE['repositories']],
                   'keys': {'alpine.pub': 'b' * 128},
                   'indexes': {'APKINDEX.111.tar.gz': 'c' * 128, 'APKINDEX.222.tar.gz': 'd' * 128},
                   'packages': sorted([package(name) for name in PROFILE['packages']], key=lambda p: p['name']),
                   'tailscale': {'kind': 'klokast.router-tailscale-input.v1', 'version': '1.102.4',
                       'file': 'components/tailscale_1.102.4_amd64.tgz', 'bytes': 100,
                       'openrc_file': 'components/tailscale-openrc',
                       'openrc_sha512': hashlib.sha512((Path(__file__).resolve().parents[1] /
                           'roles/router-alpine-rootfs/files/tailscale-openrc').read_bytes()).hexdigest(),
                       'sha512': 'e' * 128,
                       'tailscale_sha512': hashlib.sha512(b'\x7fELFtailscale').hexdigest(),
                       'tailscaled_sha512': hashlib.sha512(b'\x7fELFtailscaled').hexdigest(),
                       'metadata_sha512': 'f' * 128, 'verifier_source_tree': 'a' * 40,
                       'verifier_sha512': 'b' * 128, 'signature_verified': True}}
    return dict(value, inputs_sha512=digest(value))


def branch(name, date='2026-01-01'):
    return {'rel_branch': name, 'git_branch': name[1:] + '-stable', 'branch_date': date,
            'eol_date': '2028-01-01', 'arches': ['x86_64'],
            'repos': [{'name': 'main', 'eol_date': '2028-01-01'},
                      {'name': 'community', 'eol_date': '2027-01-01'}],
            'releases': [{'version': name[1:] + '.0', 'date': date}]}


