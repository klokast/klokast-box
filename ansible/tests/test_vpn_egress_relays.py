"""The gateway relay check tests one relay at a time and renews only a due list; see doc/vpn-egress.md#relay-check."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import yaml

from test_infrastructure_guest import load, ROOT
import platform_vpn_egress as vpn

SCRIPT = ROOT / 'ansible/roles/vpn-egress-runtime/files/vpn-egress-relays'
NOW = 1_800_000_000
DAY = 86400


def stamp(seconds):
    import time
    return time.strftime('%Y-%m-%dT%H:%M:%S.123456789Z', time.gmtime(seconds))


class FakeMihomo:
    """The loopback API of the two relay providers and the fallback group, as v1.19.25 answers it.

    A relay is (name, delay) or (name, delay, server); delay None means that its test fails.
    Relays with the same server are copies of one relay. The subscription provider
    "relays" keeps its download in its cache file; a PUT downloads `renewed`. The
    file provider "ordered" reads its file on a PUT, with new relay objects without
    test results. `now` is the first relay of "ordered" that is not dead, else the
    first relay. A test stores the result as the alive state, as URLTest does.
    `fixed` is the manual choice of PUT proxies/VPN, which DELETE and the group test remove.
    """

    def __init__(self, relays, age=DAY, renewed=None, state=None, config=None):
        self.state, self.config = state, config
        self.renewed = renewed  # the list that a PUT loads, or None for a failed download
        self.calls, self.in_flight, self.most_in_flight, self.fixed, self.group_tests = [], 0, 0, '', 0
        self.download(relays, age)
        # At its first start the gateway prepares the file; Mihomo loads it.
        self.relays = []
        if state is not None:
            self.path('ordered').unlink(missing_ok=True)
            relays_module.prepare(config)
            self.reload()

    def path(self, provider):
        return Path(self.state) / self.config['proxy-providers'][provider]['path'][2:]

    def download(self, relays, age):
        self.delays = {r[0]: r[1] for r in relays}
        self.subscription = [r[0] for r in relays]
        self.updated = NOW - age
        if self.state is None: return
        entries = [{'name': r[0], 'type': 'ss', 'server': r[2] if len(r) > 2 else r[0].lower() + '.relay.invalid',
                    'port': 443, 'cipher': 'aes-128-gcm', 'password': 'p'} for r in relays]
        self.path('relays').parent.mkdir(parents=True, exist_ok=True)
        self.path('relays').write_text(yaml.safe_dump({'proxies': entries}, allow_unicode=True))

    def reload(self):
        names = [p['name'] for p in yaml.safe_load(self.path('ordered').read_text())['proxies']]
        self.relays = [{'name': name, 'alive': True, 'history': []} for name in names]

    def now(self):
        # As findAliveProxy of Mihomo v1.19.25: a dead choice is removed and the search continues
        # after it; a choice that is not in the list keeps the first relay, also a dead one.
        dead = lambda r: r['history'] and not r['alive']
        if self.fixed:
            names = [r['name'] for r in self.relays]
            if self.fixed not in names: return names[0]
            start = names.index(self.fixed)
            if not dead(self.relays[start]): return self.fixed
            self.fixed = ''
            live = [r for r in self.relays[start + 1:] if not dead(r)]
            return (live or self.relays)[0]['name']
        live = [r for r in self.relays if not dead(r)]
        return (live or self.relays)[0]['name']

    def test(self, relay):
        delay = self.delays.get(relay['name'])
        relay['alive'] = delay is not None; relay['history'].append({'delay': delay or 0})
        return delay

    def __call__(self, path, method='GET', timeout=10, body=None):
        self.calls.append((method, path))
        self.in_flight += 1; self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            if (method, path) == ('PUT', 'providers/proxies/relays'):
                if self.renewed is None: raise urllib.error.HTTPError(path, 503, 'https://subscription.invalid/token', {}, io.BytesIO())
                self.download(self.renewed, 0)
                return None
            if (method, path) == ('PUT', 'providers/proxies/ordered'):
                self.reload()
                return None
            if (method, path) == ('PUT', 'proxies/VPN'):
                if body['name'] not in [r['name'] for r in self.relays]: raise urllib.error.HTTPError(path, 400, 'no relay', {}, io.BytesIO())
                self.fixed = body['name']
                return None
            if (method, path) == ('DELETE', 'proxies/VPN'):
                self.fixed = ''
                return None
            if path == 'providers/proxies/relays':
                return {'updatedAt': stamp(self.updated), 'proxies': [{'name': n} for n in self.subscription]}
            if path == 'providers/proxies/ordered':
                return {'proxies': [{k: r[k] for k in ('name', 'alive', 'history')} for r in self.relays]}
            if path == 'proxies/VPN':
                return {'type': 'Fallback', 'now': self.now(), 'all': [r['name'] for r in self.relays], 'fixed': self.fixed}
            if path.startswith('group/VPN/delay?'):
                # As getGroupDelay: remove the manual choice, then test all relays at the same time.
                self.fixed, self.group_tests, self.query = '', self.group_tests + 1, path.split('?', 1)[1]
                passed = {r['name']: d for r in self.relays if (d := self.test(r)) is not None}
                if not passed: raise urllib.error.HTTPError(path, 504, 'all proxies timeout', {}, io.BytesIO())
                return passed
            prefix = 'providers/proxies/ordered/'
            assert path.startswith(prefix) and '/healthcheck?' in path, path
            name, self.query = path[len(prefix):].split('/healthcheck?')
            relay = next(r for r in self.relays if __import__('urllib.parse').parse.quote(r['name'], safe='') == name)
            delay = self.test(relay)
            if delay is None: raise urllib.error.HTTPError(path, 504, 'Timeout', {}, io.BytesIO())
            return {'delay': delay}
        finally:
            self.in_flight -= 1

    def tests(self):
        return [__import__('urllib.parse').parse.unquote(path.split('/')[3]) for method, path in self.calls
                if '/healthcheck?' in path]


class Clock:
    def __init__(self): self.value = 0.0
    def __call__(self): self.value += 5; return self.value  # each reading costs about one test


class Account:
    import os
    pw_uid, pw_gid = os.getuid(), os.getgid()


relays_module = None


class RelayCheckTests(unittest.TestCase):
    def setUp(self):
        global relays_module
        self.m = relays_module = load('vpn_egress_relays_test', SCRIPT)
        self.config = vpn.render_config('https://subscription.invalid/token', '192.168.200.41', [], 'x' * 32,
                                        profile=__import__('test_routing_profile').CN)
        self.test = self.m.test_settings(self.config)
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.state = directory.name
        for target, value in (('STATE', self.state), ('pwd', type('pwd', (), {'getpwnam': staticmethod(lambda name: Account)}))):
            patcher = patch.object(self.m, target, value); patcher.start(); self.addCleanup(patcher.stop)

    def mihomo(self, relays, **options):
        return FakeMihomo(relays, state=self.state, config=self.config, **options)

    def run_main(self, api, action='check', *arguments, rng=None):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'config.yml'; path.write_text(yaml.safe_dump(self.config))
        out, err = io.StringIO(), io.StringIO()
        with patch.object(self.m, 'CONFIG', str(path)), patch.object(self.m, 'LOCK', str(Path(directory.name) / 'lock')), \
                patch.object(self.m, 'Api', return_value=api), patch.object(self.m.time, 'sleep'), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.m.main([action, *arguments], clock=Clock(), now=lambda: NOW, rng=rng or random.Random(1))
        return code, (json.loads(out.getvalue()) if out.getvalue() else None), err.getvalue()

    def ordered(self):
        return [p['name'] for p in yaml.safe_load((Path(self.state) / 'proxies/ordered.yaml').read_text())['proxies']]

    def test_the_test_is_the_one_the_group_reads(self):
        self.assertEqual(self.test, {'url': vpn.RELAY_TEST_URL, 'expected': '204', 'timeout': 5000})

    def test_a_check_tests_each_relay_once_one_at_a_time_and_uses_a_random_quick_relay(self):
        relays = [('US', 2900), ('JP', 400), ('SG', 180), ('KR', 300), ('TW', 330), ('DE', 1100), ('CA', None), ('IN', 1250)]
        api = self.mihomo(relays)
        code, value, _ = self.run_main(api)
        self.assertEqual(code, 0)
        self.assertEqual(api.most_in_flight, 1)  # never two requests at once
        # Each relay once, then the relay in use once.
        self.assertEqual(sorted(api.tests()[:-1]), sorted(n for n, _ in relays))
        order = self.ordered()
        self.assertEqual(set(order[:5]), {'SG', 'KR', 'TW', 'JP', 'DE'})
        self.assertEqual(order[5:], ['IN', 'US', 'CA'])  # the other working relays by delay, then the failed
        self.assertEqual((value['selected_server'], api.tests()[-1]), (order[0], order[0]))
        self.assertEqual(value['check'], {'tests': 1, 'working': True, 'renewal': None, 'renewed': None,
                                          'order': {'relays': 8, 'tested': 8, 'working': 7}})
        self.assertIn('url=https%3A%2F%2Fwww.gstatic.com%2Fgenerate_204', api.query)
        self.assertNotIn(('PUT', 'providers/proxies/relays'), api.calls)
        # The quickest relays come in a random order, so the relay in use changes between checks.
        firsts = set()
        for seed in range(20):
            self.run_main(api, rng=random.Random(seed)); firsts.add(self.ordered()[0])
        self.assertGreater(len(firsts), 1); self.assertLessEqual(firsts, {'SG', 'KR', 'TW', 'JP', 'DE'})

    def test_copies_of_one_relay_under_information_labels_count_once(self):
        relays = [('剩余流量：1475.8 GB', 240, 'hy2.invalid'), ('套餐到期：长期有效', 240, 'hy2.invalid'),
                  ('JP-HY2', 240, 'hy2.invalid'), ('JP', 400)]
        api = self.mihomo(relays)
        code, value, _ = self.run_main(api)
        self.assertEqual((code, sorted(self.ordered())), (0, ['JP', 'JP-HY2']))
        self.assertEqual(sorted(api.tests()[:-1]), ['JP', 'JP-HY2'])
        self.assertEqual(value['server_count'], 2)

    def test_the_order_and_the_check_stop_at_their_time(self):
        many = self.mihomo([(str(n), None) for n in range(60)])
        result = self.m.order(many, self.test, self.config, Clock(), random.Random(0))
        self.assertLessEqual(result['tested'], self.m.ORDER_TIME // 5); self.assertEqual(result['working'], 0)
        # Untested relays come before the failed ones.
        self.assertEqual(self.ordered()[0], str(result['tested']))
        self.assertEqual(self.m.check(self.mihomo([('A', None), ('B', None)]), self.test, Clock()),
                         {'tests': 2, 'working': False})

    def test_a_list_is_renewed_at_six_days_and_then_ordered_again(self):
        api = self.mihomo([('A', 300)], age=6 * DAY, renewed=[('B', None), ('C', 200)])
        code, value, _ = self.run_main(api)
        self.assertEqual(code, 0)
        self.assertEqual(value['check']['renewal'], 'the list is at least 6 days old')
        self.assertEqual((value['check']['renewed'], value['check']['order']['relays']), (True, 2))
        self.assertEqual((value['selected_server'], self.ordered()), ('C', ['C', 'B']))
        api = self.mihomo([('A', 300)], age=6 * DAY - 60)
        self.assertIsNone(self.run_main(api)[1]['check']['renewal'])

    def test_failures_renew_a_list_earlier_but_not_within_an_hour_of_an_update(self):
        value = self.m.status(self.mihomo([('A', 1), ('B', 1), ('C', 1), ('D', 1)], age=2 * DAY))
        self.assertEqual(self.m.renewal(value, {'relays': 4, 'tested': 4, 'working': 2}, NOW), '2 of 4 relays failed their test')
        self.assertEqual(self.m.renewal(value, {'relays': 4, 'tested': 4, 'working': 0}, NOW), 'no relay works')
        self.assertIsNone(self.m.renewal(value, {'relays': 4, 'tested': 4, 'working': 3}, NOW))  # one dead relay is normal
        early = self.m.status(self.mihomo([('A', 1)], age=1800))
        self.assertIsNone(self.m.renewal(early, {'relays': 1, 'tested': 1, 'working': 0}, NOW))
        self.assertEqual(self.m.renewal(early, {'relays': 0, 'tested': 0, 'working': 0}, NOW), 'no list is loaded')

    def test_the_service_start_of_the_image_test_prepares_from_the_fixture_config(self):
        # The image OpenRC test boots the production init script with this configuration
        # (vm_service_test.py); its start_pre runs prepare before Mihomo starts.
        self.config = vpn.fixture_config()
        with patch.object(self.m, 'Api', side_effect=AssertionError('prepare needs no Mihomo API')):
            code, value, error = self.run_main(None, 'prepare')
        self.assertEqual((code, value, error), (0, {'prepared': True}, ''))
        self.assertEqual(self.ordered(), ['SUBSCRIPTION-UNAVAILABLE'])

    def test_the_image_test_installs_each_program_that_the_init_script_runs(self):
        import re
        script = (ROOT / 'ansible/roles/vpn-egress-runtime/templates/mihomo.openrc.j2').read_text()
        test = (ROOT / 'ansible/roles/vm-template-builder/files/vm_service_test.py').read_text()
        programs = set(re.findall(r'/usr/local/bin/[A-Za-z0-9_.-]+', script))
        self.assertEqual(programs, {'/usr/local/bin/mihomo', '/usr/local/bin/vpn-egress-relays'})
        for program in programs:
            self.assertIn("('" + program + "',", test, program + ' is missing in the image OpenRC test')

    def test_a_gateway_without_a_list_uses_the_placeholder_and_renews(self):
        api = FakeMihomo([], age=60, renewed=[('A', 300)])
        api.state, api.config = self.state, self.config
        self.assertEqual(self.m.prepare(self.config), {'prepared': True})
        self.assertEqual(self.ordered(), ['SUBSCRIPTION-UNAVAILABLE'])
        self.assertEqual(self.m.prepare(self.config), {'prepared': False})  # an existing file stays
        api.reload()
        code, value, _ = self.run_main(api)
        self.assertEqual((code, value['check']['renewal'], self.ordered(), value['selected_server']),
                         (0, 'no list is loaded', ['A'], 'A'))

    def test_a_failed_renewal_keeps_the_list_and_names_the_cause_without_the_url(self):
        api = self.mihomo([('A', None)], age=7 * DAY, renewed=None)
        code, value, err = self.run_main(api)
        self.assertEqual((code, value['check']['renewed'], value['server_count']), (1, False, 1))
        code, value, err = self.run_main(self.mihomo([('A', 1)], renewed=None), 'refresh')
        self.assertEqual((code, value), (2, None))
        self.assertIn('HTTPError: HTTP Error 503: [redacted]', err); self.assertNotIn('subscription.invalid', err)

    def test_an_invalid_configuration_names_the_line_and_not_its_text(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'config.yml'; path.write_text('secret: x\nurl: [https://subscription.invalid/token\n')
        err = io.StringIO()
        with patch.object(self.m, 'CONFIG', str(path)), contextlib.redirect_stderr(err):
            self.assertEqual(self.m.main(['status']), 2)
        self.assertIn('is invalid YAML at line 3', err.getvalue()); self.assertNotIn('subscription.invalid', err.getvalue())

    def test_refresh_renews_then_orders_and_status_only_reads(self):
        api = self.mihomo([('A', 1)], renewed=[('B', 1)])
        code, value, _ = self.run_main(api, 'refresh')
        self.assertEqual((code, value['selected_server'], value['check']['renewal']), (0, 'B', 'requested'))
        api = self.mihomo([('A', None)])
        code, value, _ = self.run_main(api, 'status')
        self.assertEqual((code, api.tests(), value['renewal_age']), (0, [], 6 * DAY))
        self.assertNotIn('check', value)
        self.assertEqual(self.m.main(['other']), 2)

    def test_list_tests_all_relays_at_once_with_the_native_group_test(self):
        api = self.mihomo([('JP', None), ('SG', 9), ('US', 9)])
        code, value, _ = self.run_main(api, 'list')
        self.assertEqual((code, api.group_tests, api.tests()), (0, 1, []))
        self.assertIn('url=https%3A%2F%2Fwww.gstatic.com%2Fgenerate_204', api.query); self.assertIn('expected=204', api.query)
        self.assertEqual([(s['name'], s['delay']) for s in value['servers']], [('JP', None), ('SG', 9), ('US', 9)])
        self.assertEqual(value['servers'][1]['id'], hashlib.sha256('SG'.encode()).hexdigest())
        # The results are Mihomo's relay state: the group leaves the dead relay.
        self.assertEqual((value['selected_server'], value['manual_choice']), ('SG', None))
        self.assertNotIn(('PUT', 'providers/proxies/relays'), api.calls)
        # When no relay passes, Mihomo answers 504: each server failed.
        code, value, _ = self.run_main(self.mihomo([('JP', None)]), 'list')
        self.assertEqual((code, [s['delay'] for s in value['servers']]), (0, [None]))
        # The placeholder of a missing list is not tested.
        api = FakeMihomo([], state=None)
        api.relays = [{'name': 'SUBSCRIPTION-UNAVAILABLE', 'alive': True, 'history': []}]
        code, value, _ = self.run_main(api, 'list')
        self.assertEqual((code, value['servers'], api.group_tests), (0, [], 0))

    def test_a_list_keeps_a_manual_choice_that_passed_its_test(self):
        api = self.mihomo([('JP', 9), ('SG', 9)]); api.fixed = 'SG'
        value = self.run_main(api, 'list')[1]
        self.assertEqual((value['selected_server'], value['manual_choice']), ('SG', 'SG'))
        api = self.mihomo([('JP', 9), ('SG', None)]); api.fixed = 'SG'
        value = self.run_main(api, 'list')[1]
        self.assertEqual((value['selected_server'], value['manual_choice']), ('JP', None))
        self.assertNotIn(('PUT', 'proxies/VPN'), api.calls)

    def test_select_uses_a_relay_until_mihomo_finds_it_dead(self):
        api = self.mihomo([('JP', 9), ('SG', 9), ('US', 9)])
        code, value, _ = self.run_main(api, 'select', self.m.relay_id('SG'))
        self.assertEqual((code, value['selected'], value['delay']), (0, True, 9))
        self.assertEqual((value['selected_server'], value['manual_choice'], api.tests()), ('SG', 'SG', ['SG']))
        # A check keeps the working choice. When the choice fails, Mihomo removes it and uses the order again.
        self.assertEqual(self.run_main(api)[1]['selected_server'], 'SG')
        api.delays['SG'] = None
        code, value, _ = self.run_main(api)
        self.assertEqual((code, api.fixed), (0, '')); self.assertIn(value['selected_server'], ('JP', 'US'))

    def test_select_refuses_a_relay_that_fails_its_test_or_left_the_list(self):
        api = self.mihomo([('JP', 9), ('SG', None)])
        code, value, _ = self.run_main(api, 'select', self.m.relay_id('SG'))
        self.assertEqual((code, value['selected'], value['delay'], value['selected_server']), (1, False, None, 'JP'))
        self.assertNotIn(('PUT', 'proxies/VPN'), api.calls)
        code, value, err = self.run_main(api, 'select', self.m.relay_id('DE'))
        self.assertEqual((code, value), (2, None)); self.assertIn('not in the current relay list', err)
        self.assertEqual(self.m.main(['select', 'SG']), 2)
        self.assertEqual(self.m.main(['list', 'x']), 2)

    def test_a_renewal_removes_a_choice_that_left_the_list(self):
        # Without the removal, Mihomo would keep the first relay of the file, also a dead one.
        api = self.mihomo([('JP', 9), ('SG', 9)], age=7 * DAY, renewed=[('US', None), ('DE', 9)])
        api.fixed = 'SG'
        code, value, _ = self.run_main(api)
        self.assertIn(('DELETE', 'proxies/VPN'), api.calls)
        self.assertEqual((code, value['selected_server'], api.fixed), (0, 'DE', ''))
        # A choice that stays in the renewed list stays.
        api = self.mihomo([('JP', 9), ('SG', 9)], age=7 * DAY, renewed=[('JP', 9), ('SG', 9)])
        api.fixed = 'SG'
        code, value, _ = self.run_main(api)
        self.assertNotIn(('DELETE', 'proxies/VPN'), api.calls)
        self.assertEqual((code, value['selected_server']), (0, 'SG'))

    def test_time_stamps_with_nanoseconds_and_offsets(self):
        self.assertEqual(self.m.parse_time(stamp(NOW)), NOW)
        self.assertEqual(self.m.parse_time('2027-01-15T16:00:00.5+08:00'), self.m.parse_time('2027-01-15T08:00:00Z'))
        self.assertIsNone(self.m.parse_time(None))


if __name__ == '__main__':
    unittest.main()
