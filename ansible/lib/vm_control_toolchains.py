"""Resolve the existing public controller tools before freezing replacement inputs.

This is official release metadata: a declared VPN client reads it through its
same-box gateway; see doc/vpn-egress.md#controller-public-downloads. One
resolution serves the process, so the configuration identity and the frozen
replacement inputs name the same releases.
"""
import copy
import json
import re
import subprocess
from urllib.parse import urlsplit

import ops_vpn_proxy

GALAXY='https://galaxy.ansible.com/api/v3/plugin/ansible/content/published/collections/index/community/general/'
RESOLVED=None


def metadata(url):
    # curl inherits the proxy variables of an open gateway tunnel.
    result=subprocess.run(['curl','--fail','--silent','--show-error','--location',
        '--proto','=https','--proto-redir','=https','--connect-timeout','10','--max-time','60',url],
        capture_output=True,text=True,timeout=75)
    if result.returncode:
        detail=(result.stderr.strip().splitlines() or ['curl exit status '+str(result.returncode)])[-1][-300:]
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
    go=value['go'];artifact=value['go_artifact'];collection=value['collection']
    if (not re.fullmatch(r'go[0-9]+\.[0-9]+\.[0-9]+',go['version']) or
            artifact['filename']!=go['version']+'.linux-amd64.tar.gz' or
            not re.fullmatch('[0-9a-f]{64}',artifact['sha256']) or
            not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',collection['version']) or
            collection['artifact']['filename']!='community-general-'+collection['version']+'.tar.gz' or
            not re.fullmatch('[0-9a-f]{64}',collection['artifact']['sha256'])):
        raise RuntimeError('public controller tool artifact identity is invalid')
    return value


def fetch():
    releases=metadata('https://go.dev/dl/?mode=json')
    go=next(v for v in releases if v.get('stable') is True)
    artifact=next(v for v in go['files'] if (v['os'],v['arch'],v['kind'])==('linux','amd64','archive'))
    version=metadata(GALAXY)['highest_version']['version']
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',version):
        raise RuntimeError('controller collection release is not a stable version')
    collection=metadata(GALAXY+'versions/'+version+'/')
    return validate({'go':{'version':go['version']},
        'go_artifact':{k:artifact[k] for k in ('filename','sha256')},
        'collection':{'version':version,'artifact':{k:collection['artifact'][k] for k in ('filename','sha256')}}})


def resolve():
    global RESOLVED
    if RESOLVED is None:
        RESOLVED=ops_vpn_proxy.public_download(fetch,'controller tool metadata download')
    return copy.deepcopy(RESOLVED)
