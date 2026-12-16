import copy
import contextlib
import io
import unittest

from platform_resource_test_support import ResourceTestCase, REPO_ROOT, model, compiler
import platform_resource_guests as guests


class RunnerResourcesTests(ResourceTestCase):
    def test_only_the_router_holds_app_resource_rules(self):
        # The compiler emits only router-forward rules, so no other host gets app-resource files.
        import yaml
        play = yaml.safe_load((REPO_ROOT / 'ansible/playbooks/69-air-network.yml').read_text())[0]
        self.assertEqual(play['hosts'], 'router')
        for role in ('app-resources', 'app-resources-verification'):
            text = (REPO_ROOT / 'ansible/roles' / role / 'tasks/main.yml').read_text()
            self.assertIn("when: node_domain_role == 'router'", text)
            self.assertNotIn('vm-input', text)
        for path in ('ansible/roles/podman-vm-firewall/templates/nftables.nft.j2',
                     'ansible/roles/podman-vm-firewall/tasks/main.yml',
                     'ansible/roles/vm-template-builder/files/vm_infrastructure_personalize.py',
                     'ansible/roles/app-resources/files/reconcile-app-resources.py'):
            self.assertNotIn('vm-input', (REPO_ROOT / path).read_text(), path)
        # Phase 1 of the legacy aggregate removal: router images accept a list without it.
        import router_personalize
        self.assertNotIn('etc/klokast/app-resources/router-forward.nft', router_personalize.FILES)
        self.assertIn('etc/klokast/app-resources/router-forward.nft', router_personalize.OPTIONAL_FILES)

    def test_permanent_router_rules_track_runner_placement(self):
        for runners in (['boxa-air'], []):
            path = self.write_registry({'schema_version':1, 'boxes':{'boxa':{}},
                                        'airunners':runners, 'apps':{}})
            result = compiler.compile_registry(path, [], repo_root=REPO_ROOT)
            self.assertFalse(any(v['host_role']=='ops' for v in result['app_resource_effective_files']))
            rules = [v for v in result['app_resource_effective_files'] if v['host_role']=='router']
            self.assertEqual(bool(rules), bool(runners))
            if rules:
                self.assertTrue(all(v['owners']==['platform'] for v in rules))
                content='\n'.join(v['content'] for v in rules)
                self.assertIn('udp dport { 3478, 41641 }', content)
                self.assertIn('192.168.175.11', content)
                self.assertNotIn('tcp dport 22', content)

    def test_placement_and_exclusive_network_rules(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        registry = {'boxes': {'boxa': {}, 'boxb': {}},
                    'airunners': ['boxb-air', 'boxa-ops-airunner', 'vultr-ops']}
        guests, rules = compiler.compile_airunners(registry, topology)
        self.assertEqual([v['hostname'] for v in guests], ['boxb-air'])
        self.assertTrue(all(v['app'] == 'platform' and v['exclusive'] for v in rules))
        self.assertFalse(any(v['ports'] == [22] for v in rules))
        self.assertEqual(guests[0]['vm_ipv4_address'], '192.168.175.11')
        ledger = compiler.build_app_resource_ledger(rules)
        self.assertTrue(all(v['owners'] == ['platform'] for v in ledger['effective_files']))
        self.assertTrue(all(v['ports'] != [22] for v in rules))

    def test_redirected_runner_keeps_its_web_grant_and_uses_router_dns(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        registry = {'boxes': {'boxa': {}, 'boxb': {}}, 'airunners': ['boxa-air', 'boxb-air']}
        _, rules = compiler.compile_airunners(registry, topology, redirected={'boxa'})
        web = [(v['node'], v['ports']) for v in rules if v['resource'] == 'web']
        # The compiler later makes the web grant of a redirected box allow only the gateway path.
        self.assertEqual(web, [('boxa', [80, 443]), ('boxb', [80, 443])])
        self.assertTrue(any(v['node'] == 'boxa' and v['resource'] == 'tailscale' for v in rules))
        # The router answers the DNS of a redirected box.
        self.assertEqual({v['node'] for v in rules if v['resource'] == 'dns'}, {'boxb'})

    def test_unknown_and_duplicate_runners_refused(self):
        topology = model.load_topology(repo_root=REPO_ROOT)
        for runners in (['missing-air'], ['boxa-air', 'boxa-air']):
            with self.subTest(runners=runners), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                compiler.compile_airunners({'boxes': {'boxa': {}}, 'airunners': runners}, topology)

    def test_reserved_runner_address_cannot_be_an_app_vm(self):
        manifest = {'resources': {'compute': [{'id': 'runtime', 'type': 'app_vm', 'zone': 'usr', 'guest_os': 'alpine'}]}}
        entry = {'enabled': True, 'app_vms': {'runtime': {'boxa': {'vm_ipv4_address': '192.168.175.11'}}}}
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            guests.selected_app_vms('exit-node', manifest, entry, ['boxa'], model.load_topology(repo_root=REPO_ROOT))
        self.assertIn('is reserved: 192.168.175.11', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
