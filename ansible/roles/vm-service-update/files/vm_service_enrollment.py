"""The enrollment boot of a created VM on dom0 (doc/platform-updates.md#vm-creation).

It runs commands, so it is not part of the finalizer module, which has none.
"""
import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from xen_build_runtime import attach_loop, detach_loop, domain, run, write
import vm_update_engine as t

MIB = 1024**2

# The first Tailscale identity of a created controller (doc/platform-updates.md#vm-creation).
# The key exists only in tmpfs and in the guest; no record holds it.
ENROLLMENT = Path('/run/klokast-service-enrollment')
ENROLLMENT_KIND = 'klokast.guest-enrollment.v1'
ENROLLMENT_TAGS = {'ops': ['tag:ops'], 'air': ['tag:airunner']}
AUTH_KEY = re.compile(r'tskey-auth-[A-Za-z0-9_-]{10,500}')


def enroll(work, state, key, *, timeout=300, clock=time.monotonic, pause=time.sleep):
    """Boot the finalized root of a creation once with a one-use key; record its Tailscale device.

    The boot has another Xen name and UUID, so the engine never sees it as its
    candidate. It ends with a graceful shutdown, so that the Tailscale state on
    the retained disk is complete before the candidate starts.
    """
    if state['old_uuid'] is not None or t.kind(state['role']) not in ENROLLMENT_TAGS or state['stage'] != 'finalized':
        raise RuntimeError('only a finalized creation has an enrollment boot')
    if state.get('enrollment'):
        return state['enrollment']
    if not isinstance(key, str) or not AUTH_KEY.fullmatch(key):
        raise RuntimeError('a creation needs a one-use Tailscale auth key on standard input')
    tx = t.Transaction(work)
    if tx.journal['stage'] != 'stopped' or tx._role_guest() is not None:
        raise RuntimeError('the enrollment boot requires the stopped creation before its candidate starts')
    public = state['requested_configuration']['infrastructure_creation']
    attempt = uuid.uuid4().hex[:24]; identity = str(uuid.uuid4()); name = 'enroll-' + state['role'] + '-' + state['operation_id']
    if domain(name): raise RuntimeError('an enrollment boot of ' + state['operation_id'] + ' still runs; stop it with xl shutdown ' + name)
    request = {'kind': ENROLLMENT_KIND, 'attempt_id': attempt, 'vm_uuid': identity,
               'config_sha512': hashlib.sha512(json.dumps(public, sort_keys=True).encode()).hexdigest(),
               'hostname': state['box'] + '-' + state['role'], 'tags': ENROLLMENT_TAGS[t.kind(state['role'])], 'auth_key': key}
    directory = ENROLLMENT / state['operation_id']
    ENROLLMENT.mkdir(mode=0o700, exist_ok=True); directory.mkdir(mode=0o700)
    loops = {}
    try:
        for slot, content in (('input', json.dumps(request).encode()), ('result', b'')):
            path = directory / (slot + '.slot')
            with path.open('wb') as stream:
                stream.write(content + b'\0'); stream.truncate(MIB)
            path.chmod(0o600); loops[slot] = attach_loop(path, readonly=slot == 'input')
        request['auth_key'] = key = ''
        new = t.configuration((work / 'new.cfg').read_text(), state['role'], state['new_uuid'])[0]
        cfg = dict(new, name=name, uuid=identity, on_reboot='destroy', extra=new['extra'] + ' klokast_enrollment=' + attempt,
                   disk=new['disk'] + ['phy:' + loops['input'] + ',xvdg,r', 'phy:' + loops['result'] + ',xvdh,w'])
        t.atomic(directory / 'boot.cfg', ('\n'.join(k + ' = ' + repr(v) for k, v in cfg.items()) + '\n').encode())
        run(['xl', 'create', str(directory / 'boot.cfg')])
        deadline = clock() + timeout
        while True:
            result = read_enrollment(directory / 'result.slot')
            if result is not None:
                break
            if domain(name) is None:
                raise RuntimeError('the enrollment boot of ' + state['operation_id'] + ' stopped without a result')
            if clock() >= deadline:
                # The guest holds the key: stop it, so that the key leaves tmpfs too.
                run(['xl', 'shutdown', '-w', name], timeout=180)
                raise RuntimeError('the enrollment boot of ' + state['operation_id'] + ' gave no result in ' + str(timeout) +
                                   ' seconds; dom0 shut it down. The guest needs a route to the Tailscale control '
                                   'server through the ' + state['box'] + ' router')
            pause(2)
        # A graceful stop completes the Tailscale state on the retained disk.
        run(['xl', 'shutdown', '-w', name], timeout=180)
        if (result.get('attempt_id') != attempt or result.get('vm_uuid') != identity or
                result.get('config_sha512') != request['config_sha512'] or result.get('status') != 'enrolled' or
                result.get('hostname') != request['hostname'] or result.get('tags') != request['tags'] or
                not isinstance(result.get('device_id'), str) or not re.fullmatch('[A-Za-z0-9_-]{1,128}', result['device_id'])):
            raise RuntimeError('the enrollment boot of ' + state['operation_id'] + ' failed: ' +
                               str(result.get('error') or result.get('status'))[:500])
        state['enrollment'] = {k: result[k] for k in ('hostname', 'tags', 'device_id')}
        write(work / 'service.json', state)
        return state['enrollment']
    finally:
        if domain(name) is None:
            for slot, device in loops.items(): detach_loop(directory / (slot + '.slot'), device)
            for slot in ('input', 'result'):
                path = directory / (slot + '.slot')
                if path.exists():
                    with path.open('r+b') as stream: stream.write(b'\0' * MIB)
                    path.unlink()
            (directory / 'boot.cfg').unlink(missing_ok=True); directory.rmdir()


def read_enrollment(path):
    """The guest result, or None while the guest has not written it."""
    with path.open('rb') as stream:
        data = stream.read(MIB).split(b'\0', 1)[0]
    if not data:
        return None
    value = json.loads(data)
    if not isinstance(value, dict) or value.get('kind') != ENROLLMENT_KIND:
        raise RuntimeError('the enrollment result has an unexpected kind')
    return value
