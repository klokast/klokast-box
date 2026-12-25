#!/usr/bin/env python3
"""The controller side of a connector operation: the peer check, the exchange and the input limits."""
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import connector_operation as operation

SPEC = {'node': 'k002', 'node_hostname': 'k002-site', 'tailnet_tag': 'tag:app-static-site',
        'image': {'operations': [{'id': 'tunnel-token', 'input': 'secret', 'max_bytes': 64, 'rationale': 'R.'},
                                 {'id': 'republish', 'input': 'none', 'rationale': 'R.'}]}}


def status(*peers):
    return {'Peer': {str(index): dict({'HostName': 'k002-site', 'Tags': ['tag:app-static-site'], 'Online': True,
                                       'TailscaleIPs': ['100.64.0.9', 'fd7a:115c:a1e0::9']}, **peer)
                     for index, peer in enumerate(peers)}}


class FakeEntryPoint:
    """One connection: read the request until the controller ends its direction, then answer."""
    def __init__(self, answer):
        self.answer, self.request = answer, b''
        self.server = socket.create_server(('127.0.0.1', 0))
        self.port = self.server.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        connection, _ = self.server.accept()
        with connection:
            while part := connection.recv(4096):
                self.request += part
            connection.sendall(self.answer)
        self.server.close()


class ConnectorOperationTest(unittest.TestCase):
    def run_operation(self, answer, name='tunnel-token', data=b'secret-token'):
        fake = FakeEntryPoint(answer)
        events = []
        with patch.object(operation, 'compiled', return_value=[SPEC]), \
                patch.object(operation, 'peer_address', return_value='127.0.0.1'), \
                patch.object(operation.events, 'record', side_effect=lambda subject, text: events.append(text)):
            try:
                return operation.run('static-site', name, None, data, status=dict, port=fake.port), fake, events
            finally:
                fake.thread.join(5)
                # The input of an operation never reaches the event log.
                self.assertFalse([text for text in events if data and data.decode() in text], events)

    def test_the_input_goes_after_the_operation_line_and_ok_ends_the_answer(self):
        result, fake, events = self.run_operation(b'token saved\nok\n')
        self.assertEqual(fake.request, b'tunnel-token\nsecret-token')
        self.assertEqual(result, {'vm': 'k002-site', 'operation': 'tunnel-token', 'answer': 'token saved'})
        self.assertEqual(events, ['operation tunnel-token started', 'operation tunnel-token complete'])

    def test_an_answer_without_ok_is_a_refusal_and_never_shows_the_input(self):
        with self.assertRaisesRegex(operation.OperationError, r'k002-site refused the operation tunnel-token: '
                                                              r'bad token \[the input\]\n\?\[31m') as caught:
            self.run_operation(b'bad token secret-token\n\x1b[31m\n')
        self.assertNotIn('secret-token', str(caught.exception))

    def test_an_answer_keeps_its_lines_but_no_format_character(self):
        self.assertEqual(operation.answer_text('one\ttab\nréseau \u202eliam\x9b\nok\n'.encode(), b''),
                         (True, 'one\ttab\nréseau ?liam?'))

    def test_an_answer_is_bounded(self):
        with self.assertRaisesRegex(operation.OperationError, 'larger than 65536 bytes'):
            self.run_operation(b'x' * (operation.ANSWER_LIMIT + 1))

    def test_the_input_matches_the_declaration_before_any_connection(self):
        cases = {('tunnel-token', b''): 'needs its secret on stdin', ('tunnel-token', b'x' * 65): 'larger than 64 bytes',
                 ('tunnel-token', b'a\0b'): 'NUL byte', ('republish', b'x'): 'takes no input',
                 ('remove-all', b''): 'has no operation remove-all. Its operations: republish, tunnel-token'}
        for (name, data), message in cases.items():
            with self.subTest(name=name, data=data), \
                    patch.object(operation, 'compiled', return_value=[SPEC]), \
                    patch.object(operation, 'exchange', side_effect=AssertionError('connected')), \
                    self.assertRaisesRegex(operation.OperationError, message):
                operation.run('static-site', name, None, data, status=dict)

    def test_two_boxes_need_a_box(self):
        other = dict(SPEC, node='k001', node_hostname='k001-site')
        with patch.object(operation, 'compiled', return_value=[SPEC, other]):
            with self.assertRaisesRegex(operation.OperationError, 'on the boxes k001, k002: select one with --box'):
                operation.target('static-site', 'republish', None)
            self.assertEqual(operation.target('static-site', 'republish', 'k001')[0], other)
            self.assertEqual(operation.declared('static-site')[0]['boxes'], ['k001', 'k002'])

    def test_the_input_goes_only_to_the_one_online_peer_with_the_tag(self):
        self.assertEqual(operation.peer_address('k002-site', 'tag:app-static-site', status({})), '100.64.0.9')
        cases = {'not 1': status(), 'not tag:app-static-site': status({'Tags': ['tag:app-static-site', 'tag:ops']}),
                 'not connected': status({'Online': False}), 'no Tailnet IPv4': status({'TailscaleIPs': ['fd7a::9']})}
        cases['2 Tailnet machines'] = status({}, {})
        for message, value in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(operation.OperationError, message):
                operation.peer_address('k002-site', 'tag:app-static-site', value)

    def test_a_long_operation_keeps_its_connection_in_the_filters(self):
        # The connection tracking forgets a half-closed connection after 60 seconds without a packet.
        fake, connect, options = FakeEntryPoint(b'ok\n'), socket.create_connection, []

        class Recorder(socket.socket):
            def setsockopt(self, *option):
                options.append(option)
                super().setsockopt(*option)

        def recorded(*arguments, **named):
            return Recorder(fileno=connect(*arguments, **named).detach())
        with patch.object(operation.socket, 'create_connection', recorded):
            self.assertEqual(operation.exchange('127.0.0.1', fake.port, b'status\n'), b'ok\n')
        self.assertIn((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1), options)
        for name in (socket.TCP_KEEPIDLE, socket.TCP_KEEPINTVL):
            self.assertLess(next(value for _, option, value in options if option == name), 60)

    def test_a_closed_port_names_the_vm_address(self):
        with socket.create_server(('127.0.0.1', 0)) as server:
            port = server.getsockname()[1]
        with self.assertRaisesRegex(operation.OperationError, 'cannot exchange with 127.0.0.1:%d' % port):
            operation.exchange('127.0.0.1', port, b'republish\n')


if __name__ == '__main__':
    unittest.main()
