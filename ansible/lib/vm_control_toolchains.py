"""Resolve the public controller Ansible collection before freezing replacement inputs.

This is official release metadata: a declared VPN client reads it through its
same-box gateway; see doc/vpn-egress.md#controller-public-downloads. One
resolution serves the process, so the configuration identity and the frozen
replacement inputs name the same releases.
"""
import copy
import hashlib
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

import command_failure

GALAXY='https://galaxy.ansible.com/api/v3/plugin/ansible/content/published/collections/index/community/general/'
ARTIFACTS='https://galaxy.ansible.com/api/v3/plugin/ansible/content/published/collections/artifacts/'
COLLECTION_BYTES=16*1024**2
RESOLVED=None


def metadata(url):
    # curl inherits the proxy variables of an open gateway tunnel.
    result=subprocess.run(['curl','--fail','--silent','--show-error','--location',
        '--proto','=https','--proto-redir','=https','--connect-timeout','10','--max-time','60',url],
        capture_output=True,text=True,timeout=75)
    if result.returncode:
        detail='curl '+command_failure.detail(result)
    elif len(result.stdout)>4*1024**2:
        detail='the response is larger than 4 MiB'
    else:
        try:
            return json.loads(result.stdout)
        except ValueError:
            detail='the response is not JSON'
    raise RuntimeError('cannot freeze public controller tool metadata from '+urlsplit(url).hostname+
                       ' ('+detail+'); no replacement was started')


def validate(value):
    collection=value['collection']
    if (set(value)!={'collection'} or
            not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',collection['version']) or
            collection['artifact']['filename']!='community-general-'+collection['version']+'.tar.gz' or
            not re.fullmatch('[0-9a-f]{64}',collection['artifact']['sha256'])):
        raise RuntimeError('public controller tool artifact identity is invalid')
    return value


def fetch():
    version=metadata(GALAXY)['highest_version']['version']
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',version):
        raise RuntimeError('controller collection release is not a stable version')
    collection=metadata(GALAXY+'versions/'+version+'/')
    return validate({'collection':{'version':version,'artifact':{k:collection['artifact'][k] for k in ('filename','sha256')}}})


def download(value, directory):
    """Download the frozen collection archive into DIRECTORY and check its published digest. Return its path.

    The finalizer installs it before the first boot; see doc/controller.md#controller-source.
    """
    artifact=validate(value)['collection']['artifact']
    path=Path(directory)/artifact['filename']
    # curl inherits the proxy variables of an open gateway tunnel.
    result=subprocess.run(['curl','--fail','--silent','--show-error','--location','--proto','=https','--proto-redir','=https',
        '--connect-timeout','10','--max-time','300','--max-filesize',str(COLLECTION_BYTES),'--output',str(path),
        ARTIFACTS+artifact['filename']],capture_output=True,text=True,timeout=320)
    if result.returncode:
        raise RuntimeError('cannot download the controller collection '+artifact['filename']+' (curl '+
                           command_failure.detail(result)+'); no replacement was started')
    digest=hashlib.sha256(path.read_bytes()).hexdigest()  # SHA-256 upstream: Galaxy publishes it (doc/cryptography.md)
    if digest!=artifact['sha256']:
        raise RuntimeError('the downloaded controller collection '+artifact['filename']+' has SHA-256 '+digest+
                           ', not the published '+artifact['sha256']+'; no replacement was started')
    return path


def resolve():
    global RESOLVED
    if RESOLVED is None:
        RESOLVED=fetch()
    return copy.deepcopy(RESOLVED)
