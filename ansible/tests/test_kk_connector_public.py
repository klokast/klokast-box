#!/usr/bin/env python3
"""kk connector public: the Cloudflare setup of a connector, against a simulated Cloudflare API."""
import contextlib
import datetime
import io
import json
import sys
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'klokast-dev/lib'))
import connector_client as cc  # noqa: E402
import connector_public as public  # noqa: E402

TOKEN = 'cfat_' + 'S' * 40
TUNNEL_TOKEN = 'eyJhIjoiVFVOTkVMLVNFQ1JFVCJ9'
OPERATIONS = [{'id': 'status', 'input': 'none', 'rationale': 'Status.', 'boxes': ['boxa']},
              {'id': 'tunnel-token', 'input': 'secret', 'max_bytes': 4096, 'rationale': 'Token.', 'boxes': ['boxa']}]
UUID = '11111111-2222-3333-4444-%012d'


def day(days):
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')


class FakeCloudflare:
    """The opener of urllib: the state of one account behind the endpoints that the command uses."""

    def __init__(self):
        self.zones = [{'id': 'z1', 'name': 'example.com', 'status': 'active', 'account': {'id': 'a1', 'name': 'Family'}}]
        self.tunnels, self.configurations, self.records, self.rules = {}, {}, [], None
        self.settings = {'always_use_https': 'off', 'min_tls_version': '1.0'}
        self.expires, self.refuse, self.requests = day(6), {}, []

    def open(self, request, timeout):
        assert request.full_url.startswith(public.API + '/'), request.full_url
        assert request.get_header('Authorization') == 'Bearer ' + TOKEN
        url = urllib.parse.urlsplit(request.full_url[len(public.API):])
        fields = {key: value[0] for key, value in urllib.parse.parse_qs(url.query).items()}
        body = json.loads(request.data) if request.data else None
        method = request.get_method()
        self.requests.append((method, url.path, body))
        if (method, url.path) in self.refuse:
            status, raw = self.refuse[method, url.path]
        else:
            result = self.answer(method, url.path, fields, body)
            status, raw = (404, json.dumps({'success': False, 'errors': [{'code': 7003, 'message': 'not found'}], 'result': None})) \
                if result is None else (200, json.dumps({'success': True, 'errors': [], 'result': result}))
        if status >= 300:
            raise urllib.error.HTTPError(request.full_url, status, 'x', {}, io.BytesIO(raw.encode()))
        response = io.BytesIO(raw.encode())
        response.status = status
        return response

    def answer(self, method, path, fields, body):
        parts = path.strip('/').split('/')
        if path == '/zones':
            return self.zones
        if path == '/accounts/a1/tokens/verify':
            return {'id': 't', 'status': 'active', **({'expires_on': self.expires} if self.expires else {})}
        if path == '/accounts/a1/cfd_tunnel':
            if method == 'POST':
                assert body['config_src'] == 'cloudflare'
                return self.add_tunnel(body['name'])
            return [t for t in self.tunnels.values() if t['name'] == fields['name'] and fields['is_deleted'] == 'false']
        if parts[2] == 'cfd_tunnel':
            tunnel = self.tunnels.get(parts[3])
            if len(parts) == 4 or tunnel is None:
                return tunnel
            if parts[4] == 'token':
                return TUNNEL_TOKEN
            if method == 'PUT':
                self.configurations[parts[3]] = body['config']
            return {'tunnel_id': parts[3], 'config': self.configurations.get(parts[3])}
        if (method, path) == ('POST', '/zones/z1/dns_records/batch'):
            assert set(body) == {'deletes', 'posts'}
            gone = [item['id'] for item in body['deletes']]
            assert set(gone) <= {record['id'] for record in self.records}
            self.records = [record for record in self.records if record['id'] not in gone] + body['posts']
            return body
        if parts[2] == 'dns_records':
            if method == 'POST':
                self.records.append(body)
                return body
            return [record for record in self.records if record['name'] == fields['name']]
        if parts[2] == 'settings':
            if method == 'PATCH':
                self.settings[parts[3]] = body['value']
            return {'id': parts[3], 'value': self.settings[parts[3]]}
        if path == '/zones/z1/rulesets/phases/http_request_dynamic_redirect/entrypoint':
            return None if self.rules is None else {'id': 'r1', 'rules': self.rules}
        if (method, path) == ('POST', '/zones/z1/rulesets'):
            assert self.rules is None and body['phase'] == 'http_request_dynamic_redirect' and body['kind'] == 'zone'
            self.rules = body['rules']
            return {}
        if (method, path) == ('POST', '/zones/z1/rulesets/r1/rules'):
            self.rules.append(body)
            return {}
        raise AssertionError((method, path))

    def add_tunnel(self, name, status='inactive', **config):
        identifier = UUID % (len(self.tunnels) + 1)
        self.tunnels[identifier] = {'id': identifier, 'name': name, 'status': status, 'deleted_at': None}
        if config:
            self.configurations[identifier] = config
        return self.tunnels[identifier]

    def by_hand(self):
        """The setup that a person makes in the dashboard, with the forms that the dashboard writes."""
        tunnel = self.add_tunnel('site', 'healthy', ingress=[
            {'hostname': 'www.example.com', 'service': 'http://127.0.0.1:8080', 'path': '', 'originRequest': {}},
            {'service': 'http_status:404'}])
        self.records = [record('CNAME', 'www.example.com', tunnel['id'] + '.cfargotunnel.com'),
                        record('A', 'example.com', '192.0.2.1'), record('MX', 'example.com', 'mail.example.net', False)]
        self.rules = [{'id': 'r', 'description': 'root to www', 'enabled': True, 'action': 'redirect',
                       'expression': '(http.host eq "example.com")', 'action_parameters': {'from_value': {
                           'status_code': 301, 'preserve_query_string': True, 'target_url': {
                               'expression': 'concat("https://www.example.com", http.request.uri.path)'}}}}]
        self.settings = {'always_use_https': 'on', 'min_tls_version': '1.3'}

    def changes(self):
        return [(method, path) for method, path, _ in self.requests if method != 'GET']


def record(kind, name, content, proxied=True):
    return {'id': 'id-' + content, 'type': kind, 'name': name, 'content': content, 'proxied': proxied}


class PublicTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeCloudflare()
        self.sent = []

    def run_kk(self, *argv, answer='y', token=TOKEN, operations=OPERATIONS, platform='darwin'):
        def remote(user, host, command, *, data=None, **_):
            if command[1] == 'operations':
                return operations
            self.assertNotIn(TUNNEL_TOKEN, ' '.join(command))
            self.assertEqual((user, host), ('smith', 'boxa-ops'))
            self.sent.append((command[2:], data, [r['name'] for r in self.api.records if r['type'] == 'CNAME']))
            for tunnel in self.api.tunnels.values():
                tunnel['status'] = 'healthy'
            return {'vm': 'boxa-site', 'operation': 'tunnel-token', 'answer': 'connected'}
        out, err = io.StringIO(), io.StringIO()
        original = public.Cloudflare.__init__

        def init(this, value):
            original(this, value)
            this.opener = self.api
        with mock.patch.object(public.client, 'remote', remote), \
                mock.patch.object(public.client, 'authority', return_value={'platform_owner': 'boxa'}), \
                mock.patch.object(public.Cloudflare, '__init__', init), \
                mock.patch.object(public.sys, 'platform', platform), \
                mock.patch.object(public.sys.stdin, 'isatty', return_value=True, create=True), \
                mock.patch.object(public.prompts, 'offer') as self.offer, \
                mock.patch.object(public.prompts.getpass, 'getpass', return_value=token), \
                mock.patch('builtins.input', return_value=answer), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cc.main(['--instance', '/x', 'public', *argv])
        text = out.getvalue() + err.getvalue()
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(TUNNEL_TOKEN, text)
        return code, text

    def refused(self, *argv, message, **options):
        code, text = self.run_kk(*(argv or ('demo', 'www.example.com', '--redirect-apex')), **options)
        self.assertEqual(code, 2, text)
        self.assertIn(message, text)
        self.assertEqual((self.api.changes(), self.sent), ([], []))

    def test_a_new_setup_and_a_second_run_that_changes_nothing(self):
        code, text = self.run_kk('demo', 'www.example.com', '--redirect-apex')
        self.assertEqual(code, 0, text)
        (tunnel,) = self.api.tunnels.values()
        self.assertEqual(tunnel['name'], 'klokast-demo-boxa')
        self.assertEqual(self.api.configurations[tunnel['id']], {'ingress': [
            {'hostname': 'www.example.com', 'service': 'http://127.0.0.1:8080'}, {'service': 'http_status:404'}]})
        # The VM gets the token on stdin, and it is connected before the name points to the tunnel.
        self.assertEqual(self.sent, [(['--app', 'demo', '--operation', 'tunnel-token', '--box', 'boxa'], TUNNEL_TOKEN.encode(), [])])
        self.assertEqual([(r['type'], r['name'], r['content'], r['proxied']) for r in self.api.records], [
            ('CNAME', 'www.example.com', tunnel['id'] + '.cfargotunnel.com', True), ('AAAA', 'example.com', '100::', True)])
        self.assertEqual(self.api.rules[0]['expression'], 'http.host eq "example.com"')
        self.assertEqual(self.api.settings, {'always_use_https': 'on', 'min_tls_version': '1.3'})
        self.assertIn('Set "Minimum TLS Version" from 1.0 to 1.3, for all the names of example.com', text)
        self.assertIn('Delete the API token now', text)
        self.api.requests.clear()
        code, text = self.run_kk('demo', 'www.example.com', '--redirect-apex')
        self.assertEqual((code, self.api.changes(), len(self.sent)), (0, [], 1), text)
        self.assertIn('Nothing to change.', text)

    def test_a_correct_setup_by_hand_needs_no_change(self):
        self.api.by_hand()
        code, text = self.run_kk('demo', 'WWW.example.com', '--redirect-apex')
        self.assertEqual((code, self.api.changes(), self.sent), (0, [], []), text)
        self.assertIn('Nothing to change.', text)

    def test_nothing_changes_without_the_confirmation(self):
        code, text = self.run_kk('demo', 'www.example.com', answer='n')
        self.assertEqual((code, self.api.changes(), self.sent), (1, [], []), text)
        self.assertNotIn('redirect of', text)

    def test_a_tunnel_without_a_connection_gets_its_token_again(self):
        self.api.by_hand()
        next(iter(self.api.tunnels.values()))['status'] = 'down'
        code, text = self.run_kk('demo', 'www.example.com')
        self.assertEqual((code, self.api.changes(), len(self.sent)), (0, [], 1), text)

    def test_a_rule_is_added_to_the_existing_rules(self):
        other = {'id': 'o', 'enabled': True, 'expression': '(http.host eq "blog.example.com" and starts_with(http.request.uri.path, "/a"))'}
        off = {'id': 'd', 'enabled': False, 'expression': 'true'}
        self.api.rules = [other, off]
        code, text = self.run_kk('demo', 'www.example.com', '--redirect-apex')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.api.rules[:2], [other, off])
        self.assertEqual(len(self.api.rules), 3)

    def test_what_is_in_the_way_stops_before_the_first_change(self):
        def wrong_redirect(api):
            api.by_hand()
            api.rules[0]['expression'] = '(http.host eq "www.example.com")'

        def route(api):
            api.by_hand()
            api.configurations[UUID % 1]['ingress'].insert(0, {'hostname': 'b.example.com', 'service': 'ssh://127.0.0.1:22'})

        def rule(text):
            return lambda api: setattr(api, 'rules', [{'id': 'o', 'description': 'other', 'expression': text}])

        def set_records(*records):
            return lambda api: setattr(api, 'records', list(records))
        cases = (
            (set_records(record('A', 'www.example.com', '192.0.2.7'), record('MX', 'www.example.com', 'mail.example.net', False)),
             'in the way: MX www.example.com to mail.example.net (DNS only). A name'),
            (set_records(record('A', 'example.com', '192.0.2.7', False)), 'these records are not proxied: A example.com'),
            (route, 'b.example.com to ssh://127.0.0.1:22'),
            (lambda api: api.add_tunnel('klokast-demo-boxa', ingress=[{'service': 'http://10.0.0.1'}]), 'all other names to http://10.0.0.1'),
            (wrong_redirect, 'the redirect rule "root to www"'),
            (rule('true'), 'the redirect rule "other"'),
            (rule('http.host eq "blog.example.com" || true'), 'the redirect rule "other"'),
            (rule('http.host eq "blog.example.com" and ssl or true'), 'the redirect rule "other"'),
            (rule('not (http.host eq "blog.example.com")'), 'the redirect rule "other"'),
            (lambda api: api.zones.append({'name': 'second.org'}), 'reads 2 domains (example.com, second.org), not 1'),
            (lambda api: api.zones.clear(), 'reads 0 domains (none), not 1'),
            (lambda api: api.zones[0].update(status='pending'), 'is pending in Cloudflare, not active'),
            (lambda api: setattr(api, 'expires', None), 'the API token does not expire'),
            (lambda api: setattr(api, 'expires', day(30)), 'the API token expires on '),
        )
        for prepare, message in cases:
            with self.subTest(message=message):
                self.api = FakeCloudflare()
                prepare(self.api)
                self.refused(message=message)

    def test_the_old_address_of_the_hostname_is_replaced_in_one_transaction(self):
        mail = record('MX', 'example.com', 'mail.example.net', False)
        apex = record('A', 'example.com', '192.0.2.1')
        for old in ([record('CNAME', 'www.example.com', 'parking.example.net')],
                    [record('A', 'www.example.com', '192.0.2.7', False), record('AAAA', 'www.example.com', '2001:db8::7')],
                    [record('CNAME', 'www.example.com', UUID % 9 + '.cfargotunnel.com')]):
            with self.subTest(old=old):
                self.api, self.sent = FakeCloudflare(), []
                self.api.records = [mail, *old, apex]
                code, text = self.run_kk('demo', 'www.example.com', '--redirect-apex', answer='n')
                self.assertEqual((code, self.api.changes()), (1, []), text)
                self.assertIn('This deletes: ' + '; '.join(map(public.record_text, old)), text)
                code, text = self.run_kk('demo', 'www.example.com', '--redirect-apex')
                self.assertEqual(code, 0, text)
                self.assertEqual(self.api.records[:2], [mail, apex])
                self.assertEqual([(r['type'], r['name'], r['content']) for r in self.api.records[2:]],
                                 [('CNAME', 'www.example.com', UUID % 1 + '.cfargotunnel.com')])
                self.assertEqual([path for _, path in self.api.changes() if 'dns_records' in path], ['/zones/z1/dns_records/batch'])
        # A failed replacement keeps the old record.
        self.api = FakeCloudflare()
        self.api.records = [record('A', 'www.example.com', '192.0.2.7')]
        self.api.refuse['POST', '/zones/z1/dns_records/batch'] = (400, json.dumps({'success': False, 'errors': [{'code': 1, 'message': 'no'}]}))
        code, text = self.run_kk('demo', 'www.example.com')
        self.assertEqual(code, 2, text)
        self.assertEqual([r['content'] for r in self.api.records], ['192.0.2.7'])

    def test_a_wrong_request_does_not_ask_for_the_api_token(self):
        two = [dict(OPERATIONS[1], boxes=['boxa', 'boxb'])]
        for argv, options, message in (
                (('demo', 'example.com'), {}, 'must be a full name'),
                (('demo', 'www.example.com/x'), {}, 'must be a full name'),
                (('demo', 'www.example.com', '--service', 'http://192.168.1.1:80'), {}, '--service must be http://127.0.0.1:PORT'),
                (('demo', 'www.example.com'), {'operations': OPERATIONS[:1]}, 'has no operation tunnel-token'),
                (('demo', 'www.example.com'), {'operations': two}, 'select one with --box'),
                (('demo', 'www.example.com', '--box', 'boxc'), {'operations': two}, 'not on boxc'),
                (('demo', 'www.example.com'), {'platform': 'linux'}, 'in a terminal of the MacBook')):
            with self.subTest(message=message):
                self.refused(*argv, message=message, **options)
                self.offer.assert_not_called()
                self.assertEqual(self.api.requests, [])
        self.refused(message='it starts with cfat_', token='cfut_' + 'S' * 40)
        self.refused('demo', 'a.b.example.com', message='must be NAME.example.com')

    def test_a_refusal_of_cloudflare_names_the_request_the_error_and_the_permission(self):
        answer = json.dumps({'success': False, 'errors': [{'code': 10000, 'message': 'Authentication error ' + TOKEN}]})
        self.api.refuse['GET', '/zones/z1/settings/always_use_https'] = (403, answer)
        self.refused(message='Cloudflare GET /zones/z1/settings/always_use_https failed with HTTP 403: Authentication error '
                     '[the API token] (code 10000). The API token needs the permission "Specified Domains: Zone Settings, Edit"')
        self.api.refuse['GET', '/zones/z1/settings/always_use_https'] = (502, '<html>bad gateway')
        self.refused(message='HTTP 502: not a Cloudflare API answer: <html>bad gateway')

    def test_a_failure_in_the_middle_names_what_is_done_and_the_next_run_completes(self):
        self.api.refuse['POST', '/zones/z1/dns_records'] = (400, json.dumps({'success': False, 'errors': [{'code': 1, 'message': 'no'}]}))
        code, text = self.run_kk('demo', 'www.example.com')
        self.assertEqual(code, 2)
        self.assertIn('stopped at the step "Make the DNS record of www.example.com, to the tunnel"', text)
        self.assertIn('Done before it: Make the tunnel klokast-demo-boxa; Make the route', text)
        self.assertIn('Not done: Make the DNS record of www.example.com, to the tunnel; Set "Always Use HTTPS"', text)
        self.api.refuse.clear()
        code, text = self.run_kk('demo', 'www.example.com')
        self.assertEqual((code, len(self.api.tunnels), len(self.sent)), (0, 1, 1), text)

    def test_the_api_client_follows_no_redirect_and_needs_tls_1_3(self):
        api = public.Cloudflare(TOKEN)
        self.assertTrue(any(isinstance(handler, public.NoRedirect) for handler in api.opener.handlers))
        self.assertIsNone(public.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://example.net'))
        (https,) = [h for h in api.opener.handlers if isinstance(h, public.urllib.request.HTTPSHandler)]
        self.assertEqual(https._context.minimum_version, public.ssl.TLSVersion.TLSv1_3)
        self.assertTrue(https._context.check_hostname)


if __name__ == '__main__':
    unittest.main()
