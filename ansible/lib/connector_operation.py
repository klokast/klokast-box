"""Send one operation of a connector to the entry point in its VM (doc/connectors.md#operations).

kk app NAME OPERATION calls this on the platform owner, with the input on stdin. The input
passes this process in memory only: it is in no argument list, file, event or log. The
controller finds the VM by its Tailnet name and tag, so the input goes to no other machine.
No connector code runs here: the answer of the entry point is text that this module bounds.
"""
import json
from pathlib import Path
import re
import socket
import subprocess
import time

import platform_events as events
from platform_resource_model import OPERATION_PORT

REPO = Path(__file__).resolve().parents[2]
# The answer of the entry point: at most this many bytes, within DEADLINE seconds.
ANSWER_LIMIT = 64 * 1024
CONNECT_TIMEOUT = 30
DEADLINE = 300
# After the end of the input, a connection without a packet leaves the connection tracking in 60
# seconds (nf_conntrack_tcp_timeout_close_wait). The filters then drop a later answer.
KEEPALIVE = 20


class OperationError(RuntimeError):
    pass


def compiled(app):
    """The compiled connector VMs of APP: the Instance and the manifest of the pinned commit decide them."""
    shown = subprocess.run([str(REPO / 'ansible/bin/platform-resources'), '--app', app, 'show'],
                           capture_output=True, text=True)
    if shown.returncode:
        raise OperationError('platform-resources cannot compile ' + app + ': ' + shown.stderr.strip()[-2000:])
    return [spec for spec in json.loads(shown.stdout)['app_vm_specs'] if spec['app'] == app and spec.get('image')]


def declared(app):
    """Each operation of APP, its input and the boxes of the VMs that take it."""
    result = {}
    for spec in compiled(app):
        for operation in spec['image'].get('operations', ()):
            entry = result.setdefault(operation['id'], dict(operation, boxes=[]))
            entry['boxes'].append(spec['node'])
    return [dict(entry, boxes=sorted(entry['boxes'])) for _, entry in sorted(result.items())]


def target(app, name, box):
    """The compiled VM that takes the operation NAME, and the operation."""
    found = [(spec, operation) for spec in compiled(app) for operation in spec['image'].get('operations', ())
             if operation['id'] == name and box in (None, spec['node'])]
    if not found:
        known = ', '.join(entry['id'] for entry in declared(app)) or 'none'
        raise OperationError('%s has no operation %s%s. Its operations: %s' % (
            app, name, ' on ' + box if box else '', known))
    if len(found) > 1:
        raise OperationError('%s takes %s on the boxes %s: select one with --box' % (
            app, name, ', '.join(sorted(spec['node'] for spec, _ in found))))
    return found[0]


def peer_address(hostname, tag, status):
    """The Tailnet IPv4 address of the one online peer named HOSTNAME with exactly the tag TAG."""
    peers = [peer for peer in (status.get('Peer') or {}).values() if peer.get('HostName') == hostname]
    if len(peers) != 1:
        raise OperationError('the controller sees %d Tailnet machines named %s, not 1. The policy lets the '
                             'controllers reach a VM that takes operations; check that the VM runs and that the '
                             'network of the application is applied' % (len(peers), hostname))
    peer = peers[0]
    if sorted(peer.get('Tags') or []) != [tag]:
        raise OperationError('%s has the Tailnet tags %s, not %s: the input is not sent' % (
            hostname, ', '.join(peer.get('Tags') or ['none']), tag))
    if not peer.get('Online'):
        raise OperationError(hostname + ' is not connected to the Tailnet')
    addresses = [address for address in peer.get('TailscaleIPs') or () if re.fullmatch(r'100\.[0-9.]+', address)]
    if not addresses:
        raise OperationError(hostname + ' has no Tailnet IPv4 address')
    return addresses[0]


def tailnet_status():
    result = subprocess.run(['tailscale', 'status', '--json'], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise OperationError('tailscale status failed: ' + result.stderr.strip()[-500:])
    return json.loads(result.stdout)


def exchange(address, port, request):
    """Send REQUEST, end the sending direction, and return the answer, at most ANSWER_LIMIT bytes."""
    start = time.monotonic()
    try:
        with socket.create_connection((address, port), timeout=CONNECT_TIMEOUT) as connection:
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, KEEPALIVE)
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, KEEPALIVE)
            connection.sendall(request)
            connection.shutdown(socket.SHUT_WR)
            answer = b''
            while True:
                left = DEADLINE - (time.monotonic() - start)
                if left <= 0:
                    raise OperationError('the VM did not answer within %d seconds' % DEADLINE)
                connection.settimeout(left)
                part = connection.recv(65536)
                if not part:
                    return answer
                answer += part
                if len(answer) > ANSWER_LIMIT:
                    raise OperationError('the answer of the VM is larger than %d bytes' % ANSWER_LIMIT)
    except socket.timeout:
        raise OperationError('the VM did not answer within %d seconds' % DEADLINE) from None
    except OSError as error:
        raise OperationError('cannot exchange with %s:%d: %s' % (address, port, error)) from error


def answer_text(answer, data):
    """The answer as printable text, without the input. Its last line is `ok` when the operation succeeded."""
    if data:
        answer = answer.replace(data, b'[the input]')
    text = ''.join(c if c.isprintable() or c in '\t\n' else '?' for c in answer.decode('utf-8', errors='replace'))
    lines = text.rstrip('\n').split('\n')
    return lines[-1] == 'ok', '\n'.join(lines[:-1] if lines[-1] == 'ok' else lines).strip()


def run(app, name, box, data, status=tailnet_status, port=OPERATION_PORT):
    """Run the operation NAME of APP with the input DATA; return the text of the entry point."""
    spec, operation = target(app, name, box)
    if operation['input'] == 'none' and data:
        raise OperationError('the operation %s takes no input' % name)
    if operation['input'] == 'secret':
        if not data:
            raise OperationError('the operation %s needs its secret on stdin' % name)
        if len(data) > operation['max_bytes']:
            raise OperationError('the input of %s is larger than %d bytes' % (name, operation['max_bytes']))
        if b'\0' in data:
            raise OperationError('the input of %s contains a NUL byte' % name)
    hostname, subject = spec['node_hostname'], spec['node_hostname']
    try:
        address = peer_address(hostname, spec['tailnet_tag'], status())
        events.record(subject, 'operation %s started' % name)
        succeeded, text = answer_text(exchange(address, port, name.encode() + b'\n' + data), data)
    except OperationError as error:
        events.record(subject, 'operation %s failed: %s' % (name, error))
        raise
    if not succeeded:
        # The event log keeps no text of the VM: a connector could repeat its input there.
        events.record(subject, 'operation %s failed: the VM refused it' % name)
        raise OperationError('%s refused the operation %s: %s' % (hostname, name, text or 'the VM gave no answer'))
    events.record(subject, 'operation %s complete' % name)
    return {'vm': hostname, 'operation': name, 'answer': text}
