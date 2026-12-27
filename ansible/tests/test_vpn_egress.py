"""Check the shared proxy boundary and client revocation before live deployment."""
import copy
import contextlib
import io
import json
import re
import gzip
import hashlib
from pathlib import Path
import tempfile
import yaml
import unittest
from unittest.mock import patch
from platform_resource_test_support import ResourceTestCase, REPO_ROOT, model, compiler
import platform_vpn_egress as vpn
from test_routing_profile import CN
PROFILE = dict(CN, **{"bootstrap-dns": ["1.1.1.1", "8.8.8.8"]})
from test_infrastructure_guest import load


class VPNEgressTests(ResourceTestCase):
    def test_no_vpn_client_role_remains(self):
        # The router of the box sends the traffic of every VM to the gateway; no VM has proxy settings.
        self.assertFalse((REPO_ROOT/'ansible/roles/vpn-egress-client').exists())
        self.assertFalse((REPO_ROOT/'ansible/playbooks/69-vpn-egress-clients.yml').exists())
        self.assertFalse((REPO_ROOT/'ansible/lib/platform_proxy.py').exists())

    def config(self):
        return {'access': {'enabled_capabilities': ['overlay', 'vpn-egress']},
                'vpn_egress': {}}

    def test_mihomo_accepts_only_the_router(self):
        import vpn_egress_provisioning as provisioning
        topology=model.load_topology(repo_root=REPO_ROOT)
        values=provisioning.variables('boxa',dict(self.config(),routing_profile=PROFILE),topology)
        for removed in ('vpn_egress_client_addresses','vpn_egress_ops_downloads','vpn_egress_environment','vpn_egress_redirect_ports'):
            self.assertNotIn(removed,values)
        rendered=vpn.render_config('https://subscription.example/token','192.168.200.41',
                                   [values['vpn_egress_router_address']],'x'*32,profile=PROFILE)
        self.assertEqual(rendered['lan-allowed-ips'],['192.168.200.1/32'])
        # Mihomo opens no proxy port: its only listeners are DNS and the router redirection.
        self.assertFalse({'port','socks-port','mixed-port','redir-port','tproxy-port'} & set(rendered))
        self.assertEqual(rendered['bind-address'],'192.168.200.41')

    def test_private_download_uses_stdin_and_replaces_the_url_in_errors(self):
        import subprocess
        import vpn_egress_provisioning as provisioning
        secret_url='https://subscription.example:5000/private-token'
        def run(argv, **kwargs):
            self.assertNotIn(secret_url, argv)
            self.assertIn(secret_url, kwargs['input'])
            self.assertIn('--ipv4', argv)
            self.assertIn('--max-time', argv)
            Path(argv[argv.index('--output')+1]).write_bytes(b'fixture')
            return subprocess.CompletedProcess(argv,0,stdout=secret_url,stderr='')
        with patch.object(provisioning.subprocess, 'run', side_effect=run):
            self.assertEqual(provisioning.download(secret_url, 100), b'fixture')
        with patch.object(provisioning.subprocess, 'run', side_effect=RuntimeError(secret_url)):
            with self.assertRaises(RuntimeError) as error: provisioning.download(secret_url,100,private=True)
            self.assertNotIn(secret_url,str(error.exception))
        failed=subprocess.CompletedProcess([],22,stdout='',stderr='curl: (22) The requested URL returned error: 403 for '+secret_url)
        with patch.object(provisioning.subprocess, 'run', return_value=failed):
            with self.assertRaises(RuntimeError) as error: provisioning.download(secret_url,100,private=True)
        self.assertIn('the private subscription URL failed: curl exit status 22: curl: (22) The requested URL returned '
                      'error: 403 for [redacted]',str(error.exception))
        self.assertNotIn('private-token',str(error.exception))
        # A public URL stays visible.
        with patch.object(provisioning.subprocess, 'run', return_value=failed):
            with self.assertRaises(RuntimeError) as error: provisioning.download('https://lists.example/a.yaml',100)
        self.assertIn('from lists.example failed',str(error.exception))

    def test_subscription_errors_replace_the_url_and_relay_credentials(self):
        import subprocess
        import vpn_egress_provisioning as provisioning
        url='https://subscription.example:5000/private-token'
        data=yaml.safe_dump({'proxies':[{'name':'A','type':'ss','server':'a.example','port':1,'password':'relay-secret-1'}]})
        rejected=subprocess.CompletedProcess([],1,stdout='level=error msg="proxy A: password relay-secret-1 from '+url+' is invalid"',stderr='')
        with patch.object(provisioning.subprocess,'run',return_value=rejected), \
                patch.object(provisioning.shutil,'copyfile'), patch.object(provisioning.Path,'chmod'):
            with self.assertRaises(RuntimeError) as error:
                provisioning.validate_subscription(data.encode(),Path('/nonexistent/mihomo'),vpn.relay_provider(url))
        text=str(error.exception)
        self.assertIn('native parser rejected the subscription (exit status 1: level=error msg="proxy A: password [redacted] '
                      'from [redacted] is invalid")',text)
        self.assertNotIn('relay-secret-1',text); self.assertNotIn('private-token',text)
        broken=b'proxies:\n  - {name: A, password: relay-secret-1\n'
        with self.assertRaises(RuntimeError) as error:
            provisioning.validate_subscription(broken,Path('/nonexistent/mihomo'),vpn.relay_provider(url))
        self.assertRegex(str(error.exception),r'invalid YAML at line \d+, column \d+')
        self.assertNotIn('relay-secret-1',str(error.exception))

    def test_controller_seed_downloads_have_no_workload_router_grant(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        configs = {'boxa': self.config(), 'boxb': {}}
        _, rules = vpn.compile_network({'boxes': configs}, configs, topology)
        seeds = [r for r in rules if r['resource'] == 'vpn-subscription-seed']
        self.assertEqual(seeds, [])
        self.assertFalse(any(r['source'] == topology['control_zones']['ops']['vm_ipv4_address'] for r in rules))
        configs['boxa'] = {}
        self.assertEqual(vpn.compile_network({'boxes': configs}, configs, topology)[1], [])

    def test_subscription_reference_does_not_change_network_authority(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        config = self.config()
        before = vpn.compile_network({'boxes': {'boxa': config}}, {'boxa': config}, topology)
        config['vpn_egress']['subscription_ref'] = 'family-vpn'
        self.assertEqual(vpn.compile_network({'boxes': {'boxa': config}}, {'boxa': config}, topology), before)
        for value in ('../private', '/tmp/secret', 'a.yml', '', 'https://provider/token'):
            config['vpn_egress']['subscription_ref'] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'secret reference'):
                vpn.declared(config)

    def test_subscription_references_use_separate_private_caches(self):
        import yaml
        cli = load('vpn_reference_test', REPO_ROOT / 'ansible/lib/vpn_egress_provisioning.py')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli.PRIVATE, cli.CACHE = root / 'openclaw-vpn.yml', root / 'cache'
            archive = gzip.compress(b'\x7fELFtest-binary')
            for reference in ('alpha', 'beta'):
                subscription = ('proxies: []\n# ' + reference).encode()
                value = {'schema_version': 2, 'enabled': True, 'subscription_url': 'https://private.invalid/token',
                         'controller': {'secret': 'private-test-value-0123456789'}}
                path = root / (reference + '.yml'); path.write_text(yaml.safe_dump(value)); path.chmod(0o600)
                cache = cli.CACHE / reference; cache.mkdir(parents=True)
                (cache / 'mihomo.gz').write_bytes(archive)
                (cache / 'subscription.yml').write_bytes(subscription)
                with patch.object(cli, 'download') as download, \
                        patch.dict(cli.vpn.MIHOMO, sha512=hashlib.sha512(archive).hexdigest()):
                    _, binary = cli.private_config(subscription_ref=reference)
                    download.assert_not_called()
                    self.assertEqual(binary.parent, cache)
            with self.assertRaisesRegex(RuntimeError, 'secret reference'):
                cli.private_config(subscription_ref='../escape')

    def test_the_private_record_holds_only_the_subscription_and_the_public_tree_pins_mihomo(self):
        import yaml
        cli = load('vpn_private_record_test', REPO_ROOT / 'ansible/lib/vpn_egress_provisioning.py')
        url = 'https://private.invalid/api/subscribe?token=fixture-token'
        good = {'schema_version': 2, 'enabled': True, 'subscription_url': url,
                'controller': {'secret': 'private-test-value-0123456789'}}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'openclaw-vpn.yml'
            def write(value):
                path.write_text(value if isinstance(value, str) else yaml.safe_dump(value)); path.chmod(0o600)
            write(good)
            self.assertEqual(cli.private_record(path), good)
            # The format before 2026-12-18: the record pinned the executable.
            old = dict(good, schema_version=1, mihomo={'download_url': 'https://attacker.invalid/m.gz', 'sha512': 'a' * 128})
            for value, message in ((old, 'must hold exactly schema_version: 2'),
                                   (dict(good, mihomo=old['mihomo']), "it holds \\['controller', 'enabled', 'mihomo'"),
                                   (dict(good, enabled=False), 'not enabled'),
                                   (dict(good, controller={'secret': 'short'}), '24 to 128 letters'),
                                   (dict(good, controller={'secret': 'x' * 30, 'other': 1}), 'only a secret'),
                                   (dict(good, controller={'secret': "{{ lookup('pipe', 'id') }}" + 'x' * 20}), '24 to 128 letters'),
                                   (dict(good, subscription_url='http://private.invalid/token'), 'public HTTPS URL'),
                                   (dict(good, subscription_url=url + "{{ lookup('pipe', 'id') }}"), 'without spaces or braces'),
                                   (dict(good, subscription_url=url + '{%raw%}'), 'without spaces or braces'),
                                   (dict(good, subscription_url=['x']), 'printable ASCII'),
                                   ('[1, 2]', 'it holds list'),
                                   ('subscription_url: "' + url + '\n  bad: [', 'invalid YAML at line')):
                with self.subTest(value=value):
                    write(value)
                    with self.assertRaisesRegex(RuntimeError, message) as caught:
                        cli.private_record(path)
                    self.assertNotIn('fixture-token', str(caught.exception))
            write(good); path.chmod(0o640)
            with self.assertRaisesRegex(RuntimeError, 'protected regular file'):
                cli.private_record(path)
        self.assertRegex(cli.vpn.MIHOMO['sha512'], '^[0-9a-f]{128}$')
        self.assertIn('/' + cli.vpn.MIHOMO['version'] + '/', cli.vpn.MIHOMO['download_url'])

    def test_gateway_rules_and_the_removed_clients_list(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        config = self.config()
        registry = {'boxes': {'boxa': config}}
        guests, rules = vpn.compile_network(registry, registry['boxes'], topology)
        self.assertEqual(guests[0]['hostname'], 'boxa-vpn-egress')
        self.assertFalse(any(v['ports'] == [7890] for v in rules))
        self.assertTrue(all(v['app'] == 'platform' and v['source'] == '192.168.200.41' for v in rules))
        subscription = next(v for v in rules if v['resource'] == 'vpn-egress-subscription')
        self.assertEqual(subscription['ports'], [5000])
        config['vpn_egress']['clients'] = ['boxa-bak']
        with self.assertRaisesRegex(ValueError, 'accepts only subscription_ref'):
            vpn.compile_network(registry, registry['boxes'], topology)

    def test_country_dns(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        config = self.config()
        config['bootstrap_dns'] = ['223.5.5.5', '119.29.29.29']
        registry = {'boxes': {'boxa': config}}
        _, rules = vpn.compile_network(registry, registry['boxes'], topology)
        bootstrap = [r for r in rules if r['source'] == '192.168.200.41' and r['ports'] == [53]]
        self.assertEqual({r['destination'] for r in bootstrap}, set(config['bootstrap_dns']))
        self.assertEqual([r for r in rules if r['source'] != '192.168.200.41'], [])
        for invalid in (['223.5.5.5'] * 2, ['not-an-ip', '8.8.8.8'], [[], {}], ['127.0.0.1', '8.8.8.8']):
            with self.subTest(invalid=invalid), self.assertRaises(SystemExit):
                model.bootstrap_dns({'bootstrap_dns': invalid})

    def registry(self):
        access = {'available_capabilities': ['overlay', 'vpn-egress'], 'enabled_capabilities': ['overlay', 'vpn-egress']}
        return {'schema_version': 1, 'boxes': {'boxa': {'access': access, 'vpn_egress': {},
                                                        'routing_profile': PROFILE}, 'boxb': {}},
                'airunners': ['boxa-air', 'boxb-air'], 'apps': {}}

    def compile(self, registry, installed):
        view = {'registry': registry, 'registry_path': '/instance', 'registry_sha512': '0' * 128,
                'installed_routing_profiles': installed, 'installed_air_bootstrap': {}}
        return compiler.compile_registry('/instance', [], registry_input=view, repo_root=REPO_ROOT)

    def router_lines(self, compiled, box):
        return [line for row in compiled['app_resource_effective_files']
                if row['host_role'] == 'router' and row['node'] == box
                for line in row['content'].splitlines() if not line.startswith('#')]

    def test_the_router_redirects_every_zone_only_after_the_gateway_is_installed(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        registry = self.registry()
        before = self.compile(registry, {})
        self.assertEqual(before['vpn_egress_redirect'], {})
        # Before the first deployment the box routes as a box without a gateway.
        web = [line for line in self.router_lines(before, 'boxa') if 'ip saddr 192.168.175.11' in line and 'dport { 80, 443 }' in line]
        self.assertEqual(len(web), 1)
        self.assertIn('oifname "eth0"', web[0])
        after = self.compile(registry, {'boxa': PROFILE})
        zones = [z['cidr'] for z in topology['zones'].values()] + [topology['control_zones']['ops']['cidr']]
        self.assertEqual(after['vpn_egress_redirect'], {'boxa': {
            'gateway': '192.168.200.41', 'sources': zones, 'bypass': vpn.PRIVATE4,
            'interfaces': [z['router_interface'] for z in topology['zones'].values()] + ['eth6'],
            'gateway6': 'fd09:bc4e:6b1a:200::41', 'router6': 'fd09:bc4e:6b1a:200::1/64'}})
        self.assertIn('192.168.125.0/24', zones)
        lines = self.router_lines(after, 'boxa')
        # The runner grant now allows only the gateway path to public destinations.
        web = [line for line in lines if 'ip saddr 192.168.175.11' in line and 'dport { 80, 443 }' in line]
        self.assertEqual(len(web), 1)
        self.assertIn('iifname "eth5" oifname "eth2" ip saddr 192.168.175.11 ip daddr != { 0.0.0.0/8,', web[0])
        self.assertFalse(any('ip saddr 192.168.175.11' in line and 'oifname "eth0"' in line and 'tcp' in line for line in lines))
        # The router answers DNS, so the runner has no direct resolver grant.
        self.assertFalse(any('ip saddr 192.168.175.11' in line and 'dport 53' in line and 'oifname "eth0"' in line for line in lines))
        # The gateway keeps its own direct grants, and the other box is unchanged.
        self.assertTrue(any('ip saddr 192.168.200.41' in line and 'oifname "eth0"' in line and 'tcp dport 80 ' in line for line in lines))
        self.assertEqual(self.router_lines(before, 'boxb'), self.router_lines(after, 'boxb'))

    def test_the_router_health_check_and_candidate_render_the_same_redirect(self):
        registry = self.registry()
        for installed in ({}, {'boxa': PROFILE}):
            view = {'registry': registry, 'registry_path': '/instance', 'registry_sha512': '0' * 128,
                    'installed_routing_profiles': installed, 'installed_air_bootstrap': {}}
            full = compiler.compile_registry('/instance', [], registry_input=view, repo_root=REPO_ROOT)
            box_only = compiler.compile_box_registry_plan('/instance', registry_input=view, repo_root=REPO_ROOT)
            with self.subTest(installed=list(installed)), patch.object(compiler, 'router_managed_dhcp_hosts', return_value=[]):
                self.assertEqual(compiler.box_access_router_vars(box_only, 'boxa'), compiler.box_access_router_vars(full, 'boxa'))
                self.assertEqual('router_vpn_egress_redirect' in compiler.box_access_router_vars(box_only, 'boxa'), bool(installed))
        tasks = yaml.safe_load((REPO_ROOT / 'ansible/roles/router-verification-inputs/tasks/main.yml').read_text())
        select = next(t for t in tasks if t['name'] == 'Select the approved router redirection intent')
        self.assertEqual(select['ansible.builtin.set_fact'],
                         {'router_vpn_egress_redirect': '{{ router_verification_compiled_vars.router_vpn_egress_redirect }}'})
        refuse = next(t for t in tasks if t['name'] == 'Refuse an extra-vars override of compiled router intent')
        self.assertIn("(router_vpn_egress_redirect | default(none)) == router_verification_compiled_vars.get('router_vpn_egress_redirect')",
                      refuse['ansible.builtin.assert']['that'])

    def test_only_public_tcp_grants_of_a_redirected_box_change_path(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        def rule(**values):
            return dict({'node': 'boxa', 'in_interface': 'eth3', 'out_interface': 'eth0', 'source': '192.168.100.10',
                         'destination': '', 'protocol': 'tcp', 'ports': [443], 'comment': 'app-demo-web-tcp'}, **values)
        cases = [(rule(), 'eth2', vpn.PRIVATE4),
                 (rule(destination='203.0.113.7'), 'eth2', None),
                 (rule(destination_exclusions=['10.0.0.0/8']), 'eth2', vpn.PRIVATE4),
                 (rule(destination='192.168.1.26'), 'eth0', None),  # A LAN device stays direct.
                 (rule(protocol='udp'), 'eth0', None),
                 (rule(source='192.168.200.41', in_interface='eth2'), 'eth0', None),  # The gateway itself.
                 (rule(out_interface='eth2', destination='192.168.200.41'), 'eth2', None)]
        for value, interface, exclusions in cases:
            with self.subTest(rule=value):
                self.assertIsNone(vpn.through_gateway(value, topology))
                self.assertEqual(value['out_interface'], interface)
                self.assertEqual(value.get('destination_exclusions'), exclusions)

    def test_the_gateway_gets_a_grant_for_each_other_port_of_an_application(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        rule = {'node': 'boxa', 'app': 'demo', 'resource': 'peers', 'in_interface': 'eth2', 'out_interface': 'eth0',
                'source': '192.168.200.10', 'destination': '', 'protocol': 'tcp', 'ports': [80, 443, '1024-65535'],
                'exclusive': False, 'comment': 'app-demo-peers-tcp'}
        added = vpn.through_gateway(rule, topology)
        self.assertEqual((rule['out_interface'], rule['source']), ('eth2', '192.168.200.10'))
        self.assertEqual(added, dict(rule, in_interface='eth2', out_interface='eth0', source='192.168.200.41',
                                     ports=['1024-65535'], comment='app-demo-peers-tcp-gateway'))
        line = compiler.build_resource_claim('router-forward', added)['content']
        self.assertIn('iifname "eth2" oifname "eth0" ip saddr 192.168.200.41 ip daddr != { 0.0.0.0/8,', line)
        self.assertIn(' tcp dport 1024-65535 accept ', line)

    def test_only_a_declared_and_installed_gateway_redirects(self):
        config = self.config()
        self.assertEqual(vpn.redirected_boxes({'boxa': config, 'boxb': {}}, {'boxa': PROFILE, 'boxb': PROFILE}), ['boxa'])
        self.assertEqual(vpn.redirected_boxes({'boxa': config}, {}), [])

    def test_the_role_keeps_the_rendered_order_of_the_configuration(self):
        import yaml
        tasks = yaml.safe_load((REPO_ROOT / 'ansible/roles/vpn-egress-runtime/tasks/main.yml').read_text())
        install = next(t for t in tasks if t.get('name') == 'Install validated proxy configuration')
        self.assertEqual(install['ansible.builtin.copy']['content'], '{{ vpn_egress_config | to_nice_yaml(sort_keys=False) }}')
        finalizer = (REPO_ROOT / 'ansible/roles/vm-template-builder/files/vm_vpn_reconstruct.py').read_text()
        self.assertIn('yaml.safe_dump(config, sort_keys=False,', finalizer)
        # The subscription host comes first; sorting would move the download hosts before it.
        config = vpn.render_config('https://subscription.example/token', '192.168.200.41', [], 'x' * 32, profile=PROFILE)
        policy = yaml.safe_load(yaml.safe_dump(config, sort_keys=False))['dns']['nameserver-policy']
        self.assertEqual(list(policy)[0], 'subscription.example')

    def test_dns_follows_the_traffic_split(self):
        vpn_dns = [v + '#VPN' for v in PROFILE['vpn-dns']]
        # Each name that a rule sends through the VPN resolves through the VPN.
        listed = vpn.dns_servers(PROFILE)
        self.assertEqual(set(listed['nameserver-policy']),
                         set(vpn.PLATFORM_DOWNLOAD_HOSTS) | {'rule-set:' + v for v in vpn.rule_providers(PROFILE)})
        self.assertTrue(all(v == vpn_dns for v in listed['nameserver-policy'].values()))
        self.assertEqual([r for r in vpn.routing_rules(PROFILE) if r.endswith(',VPN')],
                         ['DOMAIN,' + host + ',VPN' for host in vpn.PLATFORM_DOWNLOAD_HOSTS] + ['RULE-SET,selected,VPN'])
        self.assertEqual(listed['nameserver'], PROFILE['bootstrap-dns'])
        self.assertEqual(vpn.dns_servers(dict(PROFILE, **{'domain-list-url': None})),
                         {'nameserver': vpn_dns, 'nameserver-policy': {}})
        unlisted = vpn.render_config('https://subscription.example/token', '192.168.200.41', [], 'x' * 32,
                                     profile=dict(PROFILE, **{'domain-list-url': None}))
        self.assertEqual(unlisted['dns']['nameserver-policy'], {'subscription.example': PROFILE['bootstrap-dns']})

    def test_platform_tests_one_relay_at_a_time(self):
        # Only the manual list of an operator tests all relays at once. The provider-wide
        # test of Mihomo also tests all relays at once; the check names one relay in each test.
        text = (REPO_ROOT / 'ansible/roles/vpn-egress-runtime/templates/mihomo.openrc.j2').read_text()
        script = (REPO_ROOT / 'ansible/roles/vpn-egress-runtime/files/vpn-egress-relays').read_text()
        self.assertNotIn('healthcheck', text)
        self.assertEqual(script.count("/healthcheck?'"), 1)
        self.assertIn("'providers/proxies/' + ORDERED + '/' + urllib.parse.quote(name, safe='') + '/healthcheck?'", script)
        self.assertIn('/usr/local/bin/vpn-egress-relays prepare', text.split('start_pre() {', 1)[1].split('}', 1)[0])
        post = text.split('start_post() {', 1)[1]
        self.assertIn('/usr/local/bin/vpn-egress-relays check', post)
        # The role installs it where the service start and the provider playbook call it.
        import yaml
        tasks = yaml.safe_load((REPO_ROOT / 'ansible/roles/vpn-egress-runtime/tasks/main.yml').read_text())
        install = next(t['ansible.builtin.copy'] for t in tasks if t.get('name') == 'Install the relay check')
        playbook = yaml.safe_load((REPO_ROOT / 'ansible/playbooks/69-vpn-egress-provider.yml').read_text())
        self.assertEqual((install['dest'], install['mode']), ('/usr/local/bin/vpn-egress-relays', '0750'))
        run = next(t for t in playbook[0]['tasks'] if t['name'] == 'Read or update the native subscription')
        self.assertIn("['" + install['dest'] + "', vpn_egress_relays_action]", run['ansible.builtin.command']['argv'])
        self.assertIn('    return 0\n}', post)
        self.assertEqual(vpn.relay_health_check()['enable'], False)
        self.assertEqual(vpn.relay_group()['interval'], 0)
        self.assertEqual(vpn.relay_provider('https://subscription.example/token')['interval'], 0)

    def test_redirect_listener_sniffs_names_and_dials_only_the_tls_name(self):
        config = vpn.render_config('https://subscription.example/token', '192.168.200.41', ['192.168.125.10'], 'x' * 32, profile=PROFILE)
        self.assertEqual(config['listeners'], [{'name': 'redirect', 'type': 'redir', 'port': vpn.REDIRECT_PORT,
                                                'listen': '192.168.200.41'}])
        self.assertNotIn('redir-port', config)
        # Plain HTTP keeps the original address; TLS uses the server name (doc/vpn-egress.md#router-redirection).
        self.assertEqual(config['sniffer'], {'enable': True, 'parse-pure-ip': True, 'override-destination': False,
                                             'sniff': {'TLS': {'ports': [443], 'override-destination': True},
                                                       'HTTP': {'ports': [80]}}})
        self.assertEqual(config['bind-address'], '192.168.200.41')
        controller_only = vpn.render_config('https://subscription.example/token', '192.168.200.41', [], 'x' * 32,
                                            profile=PROFILE)
        self.assertNotIn('listeners', controller_only)
        self.assertNotIn('sniffer', controller_only)
        for profile in (PROFILE, dict(PROFILE, **{'domain-list-url': None})):
            rules = vpn.routing_rules(profile)
            direct = rules.index('AND,((IN-TYPE,REDIR),(DOMAIN-SUFFIX,tailscale.com)),TAILSCALE')
            self.assertLess(direct, rules.index('DOMAIN-SUFFIX,tailscale.com,REJECT'))
            self.assertGreater(direct, max(i for i, r in enumerate(rules) if r.startswith('IP-CIDR')))

    def router_template(self, name):
        import jinja2
        environment = jinja2.Environment(undefined=jinja2.ChainableUndefined, trim_blocks=True)
        environment.filters['bool'] = lambda value: str(value).lower() not in ('false', '0', '', 'none')
        return environment.from_string((REPO_ROOT / 'ansible/roles/router/templates' / name).read_text())

    def redirect(self):
        return vpn.router_redirect(model.load_topology(repo_root=REPO_ROOT))

    def test_router_policy_routing_sends_the_tcp_of_each_zone_to_the_gateway(self):
        template = self.router_template('interfaces.j2')
        values = dict(router_dmz_interface='eth2', router_vpn_egress_redirect_table=111,
                      router_vpn_egress_redirect_priority_base=12000)
        self.assertNotIn('post-up', template.render(**values))
        rendered = template.render(**values, router_vpn_egress_redirect=self.redirect())
        dmz = rendered[rendered.index('iface eth2'):]
        dmz = dmz[:dmz.index('\nauto ')]
        lines = [line.strip() for line in dmz.splitlines()]
        self.assertIn('post-up sysctl -w net.ipv4.conf.all.send_redirects=0 net.ipv4.conf.eth2.send_redirects=0', lines)
        self.assertIn('post-up ip -4 route replace table 111 default via 192.168.200.41 dev eth2', lines)
        rules = [line.removeprefix('post-up ip -4 rule add ') for line in lines if line.startswith('post-up ip -4 rule add')]
        self.assertEqual(rules[0], 'priority 12000 from 192.168.200.41 lookup main')
        self.assertEqual(rules[1:11], ['priority %d to %s lookup main' % (12001 + n, network)
                                       for n, network in enumerate(vpn.PRIVATE4)])
        self.assertEqual(rules[11:], ['priority %d from %s ipproto tcp lookup 111' % (12100 + n, source)
                                      for n, source in enumerate(self.redirect()['sources'])])
        self.assertEqual(sorted(int(r.split()[1]) for r in rules),
                         sorted(int(line.split()[-1]) for line in lines if line.startswith('pre-down ip -4 rule del')))
        # The gateway zone has a private IPv6 link only with a gateway (doc/architecture.md#gateway-ipv6).
        self.assertEqual(lines[lines.index('iface eth2 inet6 static') + 1], 'address fd09:bc4e:6b1a:200::1/64')
        self.assertNotIn('inet6', template.render(**values).split('iface eth2', 1)[1].split('\nauto ', 1)[0])
        verification = (REPO_ROOT / 'ansible/roles/router-verification/tasks/main.yml').read_text()
        for text in ("f\"{base}: from {redirect['gateway']} lookup main\"",
                     "f'{base + 1 + n}: from all to {network} lookup main'",
                     "f'{base + 100 + n}: from {source} ipproto tcp lookup {table}'",
                     "for name in ('all', device)"):
            self.assertIn(text, verification)

    def test_router_grants_answer_dns_and_send_public_tcp_only_to_the_gateway(self):
        template = self.router_template('nftables.nft.j2')
        values = dict(router_wan_interface='eth0', router_dmz_interface='eth2',
                      router_internal_interfaces=['eth2', 'eth3'], router_dhcp_ranges=[],
                      router_wan_web_egress_rules=[
                          {'interface': 'eth3', 'source': '192.168.100.10', 'tcp_ports': [53, 80, 443],
                           'udp_ports': [53, 123], 'comment': 'backend-vm-wan-web-egress'},
                          {'interface': 'eth9', 'source': '192.168.8.0/24', 'tcp_ports': [53, 80, 443],
                           'udp_ports': [53, 123], 'name': 'household', 'comment_suffix': '-direct-wan-web-egress'}])
        direct = template.render(**values)
        self.assertIn('ip saddr 192.168.100.10 oifname "eth0" tcp dport { 53, 80, 443 } accept', direct)
        self.assertNotIn('vm_dns', direct)
        self.assertNotIn('vm-public-tcp-to-gateway', direct)
        rendered = template.render(**values, router_vpn_egress_redirect=self.redirect())
        bypass = '{ ' + ', '.join(vpn.PRIVATE4) + ' }'
        self.assertIn('iifname "eth3" ip saddr 192.168.100.10 oifname "eth2" ip daddr != ' + bypass +
                      ' tcp dport { 80, 443 } accept comment "backend-vm-wan-web-egress-tcp"', rendered)
        self.assertIn('iifname "eth3" ip saddr 192.168.100.10 oifname "eth0" udp dport { 123 } accept', rendered)
        self.assertNotIn('ip saddr 192.168.100.10 oifname "eth0" tcp', rendered)
        # A household network is not a VM zone and keeps its direct grants.
        self.assertIn('iifname "eth9" ip saddr 192.168.8.0/24 oifname "eth0" tcp dport { 53, 80, 443 } accept', rendered)
        interfaces = '{ ' + ', '.join('"' + i + '"' for i in self.redirect()['interfaces']) + ' }'
        # The gateway's own DNS to its bootstrap resolvers is not sent back to the gateway.
        gateway = self.redirect()['gateway']
        self.assertIn('iifname ' + interfaces + ' ip saddr != ' + gateway + ' udp dport 53 redirect comment "vm-dns-udp-to-router"', rendered)
        self.assertIn('iifname ' + interfaces + ' ip saddr != ' + gateway + ' tcp dport 53 redirect comment "vm-dns-tcp-to-router"', rendered)
        self.assertIn('oifname "eth2" ip daddr != ' + bypass + ' masquerade comment "vm-public-tcp-to-gateway"', rendered)
        # The gateway sends IPv6 only to TCP 443, and only from its own address (doc/architecture.md#gateway-ipv6).
        forward = rendered[rendered.index('chain forward'):rendered.index('chain output')]
        ipv6 = [line.strip() for line in forward.splitlines() if 'iifname "eth2"' in line]
        self.assertEqual(ipv6, ['iifname "eth2" ip6 saddr fd09:bc4e:6b1a:200::41 oifname "eth0" tcp dport 443 accept '
                                'comment "vpn-egress-tailscale-ipv6-egress"',
                                'iifname "eth2" meta nfproto ipv6 reject with icmpx admin-prohibited comment "dmz-other-ipv6"'])
        nat6 = rendered[rendered.index('table ip6 nat'):]
        self.assertIn('oifname "eth0" ip6 saddr fd09:bc4e:6b1a:200::41 masquerade comment "vpn-egress-ipv6"', nat6)
        for name in ('vpn-egress-tailscale-ipv6-egress', 'dmz-other-ipv6', 'vpn-egress-ipv6', 'fd09:bc4e:6b1a:200'):
            self.assertNotIn(name, direct)
        dnsmasq = self.router_template('dnsmasq.conf.j2')
        dns = dict(router_internal_interfaces=['eth2'], router_dns_upstreams=['1.1.1.1', '8.8.8.8'], router_dhcp_ranges=[],
                   router_dhcp_hosts=[])
        self.assertIn('server=1.1.1.1\nserver=8.8.8.8\n', dnsmasq.render(**dns))
        redirected = dnsmasq.render(**dns, router_vpn_egress_redirect=self.redirect())
        self.assertEqual([line for line in redirected.splitlines() if line.startswith('server=')], ['server=192.168.200.41'])
        # dnsmasq must not add the resolvers of /etc/resolv.conf: Tailscale's resolver answers directly.
        for rendered in (dnsmasq.render(**dns), redirected):
            self.assertIn('\nno-resolv\n', rendered)
            self.assertNotIn('resolv-file', rendered)

    def test_the_gateway_ipv6_is_a_private_address_in_its_zone(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        self.assertEqual(vpn.gateway_ipv6(topology), {'gateway6': 'fd09:bc4e:6b1a:200::41',
                                                      'router6': 'fd09:bc4e:6b1a:200::1/64'})
        import vpn_egress_provisioning
        config = vpn_egress_provisioning.creation_config("boxa", topology, PROFILE)
        self.assertEqual((config['address6'], config['gateway6']), ('fd09:bc4e:6b1a:200::41/64', 'fd09:bc4e:6b1a:200::1'))
        for address in ('2001:db8::41', 'fd09:bc4e:6b1a:201::41', 'fd09:bc4e:6b1a:200::1'):
            changed = copy.deepcopy(topology); changed['vpn_egress']['ipv6_address'] = address
            with self.assertRaisesRegex(ValueError, 'unique local address'):
                vpn.gateway_ipv6(changed)
        # The gateway firewall lets the proxy use IPv6 only for public TCP 443.
        firewall = (REPO_ROOT / 'ansible/roles/vpn-egress-runtime/templates/nftables.nft.j2').read_text()
        output = firewall[firewall.index('chain output'):]
        self.assertLess(output.index('ip6 daddr != { {{ vpn_egress_private6'), output.index('meta nfproto ipv6 reject'))
        self.assertIn('vpn_egress_private6 | join', output.split('tcp dport 443 accept')[0])

    def test_router_configuration_identity_changes_only_with_redirection(self):
        compiled = {'box_configs': {'boxa': {'access': {}}, 'boxb': {'access': {}}},
                    'vpn_egress_redirect': {'boxa': {'sources': ['192.168.175.11']}}}
        with patch.object(compiler, 'router_managed_dhcp_hosts', return_value=[]):
            self.assertEqual(compiler.box_access_router_vars(compiled, 'boxa')['router_vpn_egress_redirect'],
                             {'sources': ['192.168.175.11']})
            self.assertNotIn('router_vpn_egress_redirect', compiler.box_access_router_vars(compiled, 'boxb'))
            del compiled['vpn_egress_redirect']
            self.assertNotIn('router_vpn_egress_redirect', compiler.box_access_router_vars(compiled, 'boxa'))

    def test_gateway_serves_the_router_only(self):
        import jinja2
        import vpn_egress_provisioning as provisioning
        environment = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True)
        template = environment.from_string((REPO_ROOT / 'ansible/roles/vpn-egress-runtime/templates/nftables.nft.j2').read_text())
        topology = model.load_topology(repo_root=REPO_ROOT)
        values = provisioning.variables('boxa', dict(self.config(), routing_profile=PROFILE), topology)
        self.assertEqual(values['vpn_egress_router_address'], '192.168.200.1')
        self.assertEqual(values['vpn_egress_expected_redirect'],
                         {'listeners': [vpn.redirect_listener('192.168.200.41')], 'sniffer': vpn.sniffer()})
        common = dict(platform_vpn_egress={'ipv4_address': '192.168.200.41'}, vpn_egress_router_address='192.168.200.1',
                      vpn_egress_private4=vpn.PRIVATE4, vpn_egress_private6=vpn.PRIVATE6,
                      vpn_egress_redirect_port=vpn.REDIRECT_PORT, vpn_egress_user={'uid': 101})
        rendered = template.render(**common)
        redirect = [line.strip() for line in rendered.splitlines() if 'redirect to :7892' in line]
        self.assertEqual(redirect, [
            'iifname "eth0" ip saddr 192.168.200.1 ip daddr != { ' + ', '.join(vpn.PRIVATE4) + ' } ip protocol tcp redirect to :7892'])
        for port in ('udp dport 53 redirect to :1053', 'tcp dport 53 redirect to :1053', 'udp dport 1053 accept',
                     'tcp dport 1053 accept', 'tcp dport 7892 accept'):
            self.assertIn('ip saddr 192.168.200.1 ip daddr 192.168.200.41 ' + port, rendered)
        accepted = [line.strip() for line in rendered.splitlines() if line.strip().endswith(' accept') and 'saddr' in line]
        self.assertTrue(all('ip saddr 192.168.200.1 ' in line for line in accepted), accepted)
        self.assertIn('tcp dport 7892 drop', rendered)
        self.assertNotIn('7890', rendered)
        self.assertIn('chain forward {\n        type filter hook forward priority 0; policy drop;\n    }', rendered)
        # Mihomo accepts the redirected connections of the router.
        private = {'subscription_url': 'https://subscription.example/token', 'controller': {'secret': 'x' * 32}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(provisioning, 'private_config', return_value=(private, Path(directory) / 'mihomo')), \
                patch.object(provisioning, 'subscription_seed', return_value=Path(directory)), \
                patch.object(provisioning, 'domain_list', return_value=None), \
                patch.object(provisioning, 'mirror_hosts', return_value=('mirror.example.org',)) as mirrors:
            config = provisioning.prepare_configuration('boxa', dict(self.config(), routing_profile=PROFILE),
                                                        topology, PROFILE)['vpn_egress_config']
        mirrors.assert_called_once_with(PROFILE, offline=False)
        self.assertIn('DOMAIN,mirror.example.org,VPN', config['rules'])
        self.assertEqual(config['lan-allowed-ips'], ['192.168.200.1/32'])
        self.assertEqual(config['listeners'], [vpn.redirect_listener('192.168.200.41')])

    def test_official_alpine_mirrors_use_the_vpn_where_a_list_selects_it(self):
        import vpn_egress_provisioning as provisioning
        hosts = ('dl-cdn.alpinelinux.org', 'mirror.example.org')
        rules = [r for r in vpn.routing_rules(PROFILE, hosts) if r.endswith(',VPN')]
        # dl-cdn is already a Platform download host: no duplicate rule.
        self.assertEqual(rules[:-1], ['DOMAIN,' + h + ',VPN' for h in vpn.PLATFORM_DOWNLOAD_HOSTS + ('mirror.example.org',)])
        self.assertIn('mirror.example.org', vpn.dns_servers(PROFILE, hosts)['nameserver-policy'])
        self.assertEqual(provisioning.mirror_hosts(dict(PROFILE, **{'domain-list-url': None})), ())
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(provisioning, 'CACHE', Path(directory)), \
                patch.object(provisioning, 'MIRROR_HOSTS', Path(directory) / 'alpine-mirror-hosts.json'):
            with self.assertRaisesRegex(RuntimeError, 'no validated copy.*configure'):
                provisioning.mirror_hosts(PROFILE, offline=True)
            with patch('alpine_mirrors.catalog', return_value=[
                    'https://dl-cdn.alpinelinux.org/alpine', 'https://mirror.example.org/alpine',
                    'https://mirror.example.org/alpine']):
                self.assertEqual(provisioning.mirror_hosts(PROFILE), hosts)
            self.assertEqual(provisioning.mirror_hosts(PROFILE, offline=True), hosts)
            for invalid in ('[]', '["b.example", "a.example"]', '["a.example", "Bad Host"]', '{'):
                provisioning.MIRROR_HOSTS.write_text(invalid)
                with self.subTest(copy=invalid), self.assertRaisesRegex(RuntimeError, 'invalid'):
                    provisioning.mirror_hosts(PROFILE, offline=True)

    def test_gateway_creation_has_no_bootstrap_ssh_flow_or_key(self):
        import vpn_egress_provisioning as provisioning
        topology = model.load_topology(repo_root=REPO_ROOT)
        registry = {'boxes': {'boxa': self.config()}}
        _, rules = vpn.compile_network(registry, registry['boxes'], topology)
        self.assertTrue(rules)
        self.assertFalse(any(22 in rule['ports'] or 'bootstrap' in rule['resource'] for rule in rules))
        with patch.object(provisioning.Path, 'home', side_effect=AssertionError('SSH key must not be read')):
            public = provisioning.creation_config('boxa', topology, PROFILE)
        self.assertNotIn('public_key', public); self.assertNotIn('bootstrap_source', public)
        play = (REPO_ROOT / 'ansible/playbooks/69-vpn-egress-provision.yml').read_text()
        self.assertNotIn('sshd', play); self.assertNotIn('vm-tailscale-enrollment', play)
        self.assertIn("['tag:vm', 'tag:vpn-egress']", play)

    def test_subscription_cannot_grant_routes_or_private_access(self):
        config = vpn.render_config('https://subscription.example/token', '192.168.200.41', ['192.168.125.10'], 'x' * 32, profile=PROFILE)
        self.assertFalse(config['tun']['enable'])
        self.assertTrue(config['dns']['enable'])
        self.assertEqual(config['dns']['proxy-server-nameserver'], ['1.1.1.1', '8.8.8.8'])
        self.assertEqual(config['dns']['listen'], '192.168.200.41:1053')
        # Direct names use bootstrap DNS; listed names and the package host use VPN DNS.
        self.assertEqual(config['dns']['nameserver'], ['1.1.1.1', '8.8.8.8'])
        vpn_dns = ['https://1.1.1.1/dns-query#VPN', 'https://8.8.8.8/dns-query#VPN']
        self.assertEqual(list(config['dns']['nameserver-policy'].items()),
                         [('subscription.example', ['1.1.1.1', '8.8.8.8']), ('pkgs.tailscale.com', vpn_dns),
                          ('ansible-galaxy-ng.s3.dualstack.us-east-1.amazonaws.com', vpn_dns),
                          ('alpinelinux.org', vpn_dns), ('secdb.alpinelinux.org', vpn_dns),
                          ('mirrors.alpinelinux.org', vpn_dns), ('dl-cdn.alpinelinux.org', vpn_dns),
                          ('github.com', vpn_dns), ('rule-set:selected', vpn_dns)])
        self.assertNotIn('fallback', config['dns'])
        self.assertEqual(config['rules'][-1], 'MATCH,DIRECT-IPV4')
        self.assertNotIn('MATCH,VPN', config['rules'])
        # Mihomo has IPv6 on; each outbound states its family, and only the Tailscale
        # connections of the VMs use IPv6 (doc/architecture.md#gateway-ipv6).
        self.assertIs(config['ipv6'], True)
        self.assertIs(config['dns']['ipv6'], False)
        self.assertEqual(config['proxies'], [{'name': 'TAILSCALE', 'type': 'direct', 'ip-version': 'ipv6-prefer'},
                                             {'name': 'DIRECT-IPV4', 'type': 'direct', 'ip-version': 'ipv4'}])
        relays = config['proxy-providers']['relays']
        self.assertEqual(relays['proxy'], 'DIRECT-IPV4')
        self.assertEqual(relays['override']['ip-version'], 'ipv4')
        self.assertEqual(config['proxy-providers']['ordered']['override']['ip-version'], 'ipv4')
        used = {rule.rsplit(',', 1)[1] for rule in config['rules']}
        self.assertEqual(used, {'REJECT', 'VPN', 'TAILSCALE', 'DIRECT-IPV4'})
        for name in ('TAILSCALE', 'DIRECT-IPV4', 'direct-ipv4'):
            self.assertRegex(name, relays['exclude-filter'])
        self.assertIn('RULE-SET,selected,VPN', config['rules'])
        self.assertFalse(any(rule.startswith('DOMAIN-SUFFIX,github') for rule in config['rules']))
        self.assertLess(config['rules'].index('IP-CIDR,100.64.0.0/10,REJECT'),
                        config['rules'].index('RULE-SET,selected,VPN'))
        provider = config['rule-providers']['selected']
        self.assertEqual(set(config['rule-providers']), {'selected'})
        self.assertEqual(provider['behavior'], 'domain')
        self.assertEqual(provider['proxy'], 'VPN')
        self.assertEqual(provider['interval'], 86400)
        self.assertLessEqual(provider['size-limit'], 4 * 1024 * 1024)
        self.assertTrue(provider['url'].startswith('https://raw.githubusercontent.com/Loyalsoldier/clash-rules/'))
        group = config['proxy-groups'][0]
        self.assertEqual(group['type'], 'fallback')  # url-test keeps stale relays after updates.
        self.assertEqual(group['interval'], 0)
        self.assertNotIn('proxies', group)  # Direct members silently enable a 300s timer.
        # The group reads the order that the relay check writes; see doc/vpn-egress.md#relay-order.
        self.assertEqual(group['use'], ['ordered'])
        self.assertFalse(config['profile']['store-selected'])
        # Only the two direct outbounds: no top-level relay, and no group lists them.
        self.assertEqual([p['type'] for p in config['proxies']], ['direct', 'direct'])
        self.assertFalse(any('proxies' in g for g in config['proxy-groups']))
        self.assertEqual(set(config['proxy-providers']), {'relays', 'ordered'})
        ordered = config['proxy-providers']['ordered']
        self.assertEqual((ordered['type'], ordered['path']), ('file', './proxies/ordered.yaml'))
        self.assertNotIn('url', ordered)  # only the subscription provider downloads
        for key in ('exclude-type', 'exclude-filter', 'override'):
            self.assertEqual(ordered[key], config['proxy-providers']['relays'][key])
        self.assertEqual(ordered['health-check'], vpn.relay_health_check())
        relays = config['proxy-providers']['relays']
        self.assertEqual(relays['type'], 'http')
        self.assertEqual(relays['interval'], 0)  # the relay check renews the list
        self.assertEqual(relays['header'], {'User-Agent': ['clash.meta']})
        self.assertEqual(relays['proxy'], 'DIRECT-IPV4')
        self.assertFalse(relays['override']['udp'])
        self.assertIn('direct', relays['exclude-type'].split('|'))
        # The subscription host resolves with bootstrap DNS before any list entry.
        self.assertEqual(next(iter(config['dns']['nameserver-policy'].items())),
                         ('subscription.example', PROFILE['bootstrap-dns']))
        self.assertEqual(relays['payload'][0]['server'], '127.0.0.1')
        self.assertFalse(relays['health-check']['enable'])
        self.assertEqual(relays['health-check']['interval'], 0)
        self.assertEqual(relays['health-check']['url'], group['url'])
        self.assertIn('IP-CIDR,100.64.0.0/10,REJECT', config['rules'])
        self.assertNotIn('no-resolve', str(config))
        for url in ('http://subscription.example/token', 'https://127.0.0.1/token', 'https://example.com:8443/token'):
            with self.assertRaises(ValueError):
                vpn.render_config(url, '192.168.200.41', [], 'x' * 32, profile=PROFILE)
        self.assertNotEqual(vpn.relay_provider('https://subscription.example/a')['path'],
                            vpn.relay_provider('https://subscription.example/b')['path'])

    def test_region_and_reserved_name_exclusions(self):
        pattern = vpn.relay_provider('https://subscription.example/token')['exclude-filter']
        for name in ('Hong Kong 01', 'Hong-Kong', 'hong_kong', 'HONGKONG',
                     '香港 02', '🇭🇰 relay', 'HK', 'hk01', '[HK] relay',
                     'DIRECT', 'reject', 'VPN', 'COMPATIBLE', 'GLOBAL'):
            with self.subTest(name=name):
                self.assertIsNotNone(re.search(pattern, name))
        for name in ('Tokyo', 'Singapore', 'New York', 'Shkoder',
                     'SUBSCRIPTION-UNAVAILABLE'):
            with self.subTest(name=name):
                self.assertIsNone(re.search(pattern, name))

    def test_subscription_cache_is_not_configuration_intent(self):
        import vpn_egress_provisioning as provisioning
        topology = model.load_topology(repo_root=REPO_ROOT)
        config = dict(self.config(), routing_profile=PROFILE)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / 'openclaw-vpn.yml'; private.write_text('protected source'); private.chmod(0o600)
            with patch.object(provisioning, 'PRIVATE', private), patch.object(provisioning, 'CACHE', root):
                before = provisioning.configuration_signature('boxa', config, topology, repo=REPO_ROOT)
                (root / 'subscription.yml').write_text('new dynamic subscription')
                self.assertEqual(before, provisioning.configuration_signature('boxa', config, topology, repo=REPO_ROOT))
                private.write_text('new subscription URL')
                self.assertNotEqual(before, provisioning.configuration_signature('boxa', config, topology, repo=REPO_ROOT))

    def test_refresh_only_updates_native_provider(self):
        import vpn_egress_provisioning as provisioning
        import vm_service_updates as updates
        cli = load('vpn_refresh_cli_test', REPO_ROOT / 'ansible/bin/platform-vpn-egress')
        config = dict(self.config(), routing_profile=PROFILE)
        snapshot = {'instance_sha512': 'fixture', 'rendered': {'projection': {
            'registry_sha512': 'fixture', 'registry': {'boxes': {'boxa': {'routing_profile': PROFILE}}}}}}
        with contextlib.ExitStack() as stack:
            for target, attribute, value in (
                (cli.source, 'require_controller', None), (cli.runtime, 'require_box_owner', None),
                (cli.source, 'snapshot', snapshot),
                (cli.model, 'registry_box_configs', {'boxa': config}),
                (cli.vpn_routing_runtime, 'select', (PROFILE, {'state': 'ready'})),
                (cli.vpn_routing_runtime, 'installed_profiles', {}),
                (cli.vpn_routing_runtime, 'installed_air_bootstrap', {}),
                (cli.provisioning, 'mirror_hosts', ()),
                (updates, 'step', {'pending': []})):
                stack.enter_context(patch.object(target, attribute, return_value=value))
            stack.enter_context(patch.object(cli.runtime, 'vm_update_installation_lock', return_value=contextlib.nullcontext()))
            prepare = stack.enter_context(patch.object(provisioning, 'prepare_configuration'))
            network = stack.enter_context(patch.object(provisioning, 'network'))
            call = stack.enter_context(patch.object(cli, 'ansible'))
            self.assertEqual(cli.main(['refresh', '--box', 'boxa']), 0)
            prepare.assert_not_called(); network.assert_not_called()
            self.assertEqual(call.call_count, 1)
            self.assertEqual(call.call_args.args[:2], ('69-vpn-egress-provider.yml', 'boxa-vpn-egress'))
            self.assertEqual(call.call_args.args[2]['vpn_egress_provider_action'], 'refresh')

    def test_list_and_select_print_the_gateway_result_and_pass_only_the_relay_id(self):
        import vm_service_updates as updates
        cli = load('vpn_choice_cli_test', REPO_ROOT / 'ansible/bin/platform-vpn-egress')
        config = dict(self.config(), routing_profile=PROFILE)
        snapshot = {'instance_sha512': 'fixture', 'rendered': {'projection': {
            'registry_sha512': 'fixture', 'registry': {'boxes': {'boxa': {'routing_profile': PROFILE}}}}}}
        relay = 'a' * 64
        with contextlib.ExitStack() as stack:
            for target, attribute, value in (
                (cli.source, 'require_controller', None), (cli.runtime, 'require_box_owner', None),
                (cli.source, 'snapshot', snapshot),
                (cli.model, 'registry_box_configs', {'boxa': config}),
                (cli.vpn_routing_runtime, 'select', (PROFILE, {'state': 'ready'})),
                (cli.vpn_routing_runtime, 'installed_profiles', {}),
                (cli.vpn_routing_runtime, 'installed_air_bootstrap', {}),
                (cli.provisioning, 'mirror_hosts', ()),
                (updates, 'step', {'pending': []})):
                stack.enter_context(patch.object(target, attribute, return_value=value))
            lock = stack.enter_context(patch.object(cli.runtime, 'vm_update_installation_lock', return_value=contextlib.nullcontext()))
            results = stack.enter_context(patch.object(cli.vpn_egress_health, 'ansible_results', return_value={
                'Read or update the native subscription': {'failed': True, 'rc': 1, 'stdout': '{"selected": false}'}}))
            out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(cli.main(['select', '--box', 'boxa', '--server', relay]), 0)
            self.assertEqual(json.loads(out.getvalue()), {'selected': False})
            variables = results.call_args.args[1]
            self.assertEqual((variables['vpn_egress_provider_action'], variables['vpn_egress_relay_id']), ('select', relay))
            self.assertEqual(results.call_args.kwargs['playbooks'], ('69-vpn-egress-provider.yml',))
            lock.assert_called_once()
            # An older gateway tool answers with its usage line.
            results.return_value = {'Read or update the native subscription': {
                'failed': True, 'stdout': '', 'stderr': 'usage: vpn-egress-relays status|check|refresh'}}
            err = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            self.assertEqual(cli.main(['list', '--box', 'boxa']), 1)
            self.assertIn('older than this checkout', err.getvalue())
            self.assertNotIn('vpn_egress_relay_id', results.call_args.args[1])
        for argv in (['select', '--box', 'boxa'], ['list', '--box', 'boxa', '--server', relay],
                     ['select', '--box', 'boxa', '--server', 'JP 01']):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cli.main(argv)

    def test_gateway_clone_profile_and_size(self):
        guest = load('vpn_guest_test', REPO_ROOT / 'ansible/roles/vm-template-builder/files/vm-infrastructure-finalize')
        value = {'kind': 'klokast.infrastructure-config.v1', 'box': 'boxa', 'role': 'vpn-egress',
                 'address': '192.168.200.41/24', 'gateway': '192.168.200.1', 'bridge': 'br-dmz',
                 'bootstrap_source': '192.168.100.1', 'public_key': 'ssh-ed25519 YWJj', 'agent_uid': 1004, 'agent_gid': 1004}
        value['bootstrap_dns'] = ['223.5.5.5', '119.29.29.29']
        self.assertEqual(guest.validate(value), value)
        value['bridge'] = 'br-ops'
        with self.assertRaises(RuntimeError): guest.validate(value)



class InstalledRoutingNetworkTests(ResourceTestCase):
    def test_installed_resolvers_survive_desired_edits(self):
        from test_routing_profile import CN, FR
        config={'access':{'enabled_capabilities':['overlay','vpn-egress']},
                'bootstrap_dns':FR['bootstrap-dns'],'routing_profile':FR,
                'vpn_egress':{}}
        topology=model.load_topology(repo_root=REPO_ROOT)
        _, rules = vpn.compile_network({'boxes':{'boxa':config}},{'boxa':config},topology,installed_profiles={'boxa':CN})
        self.assertEqual({r['destination'] for r in rules if r['resource']=='vpn-egress-dns'},set(CN['bootstrap-dns']))
        self.assertFalse(any(r['ports']==[7890] for r in rules))


if __name__ == '__main__': unittest.main()
