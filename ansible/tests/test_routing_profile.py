"""Routing choices are data, and installed choices change only at replacement."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import routing_profile as profile
import vpn_routing_runtime as runtime

CN = {'domain-list-url':'https://raw.githubusercontent.com/Loyalsoldier/clash-rules/release/gfw.txt',
      'bootstrap-dns':['223.5.5.5','119.29.29.29'],
      'vpn-dns':['https://1.1.1.1/dns-query','https://8.8.8.8/dns-query']}
FR = dict(CN, **{'domain-list-url':None, 'bootstrap-dns':['1.1.1.1','8.8.8.8']})


class RoutingProfiles(unittest.TestCase):
    def test_urls_remain_replaceable_without_provider_allowlist(self):
        value=copy.deepcopy(CN)
        value['domain-list-url']='https://lists.example.org/france.yaml'
        self.assertEqual(profile.validate(value),value)
        self.assertNotEqual(profile.providers(value)['selected']['path'],profile.providers(CN)['selected']['path'])
        self.assertEqual(profile.providers(FR),{})

    def test_invalid_inputs_cannot_select_another_transport_or_private_endpoint(self):
        for key, value in [('bootstrap-dns',['127.0.0.1','8.8.8.8']), ('bootstrap-dns',['8.8.8.8']*2),
                           ('bootstrap-dns',[{},[]]), ('vpn-dns',['8.8.8.8','1.1.1.1']),
                           ('vpn-dns',['https://1.1.1.1/dns-query#DIRECT','https://8.8.8.8/dns-query']),
                           ('domain-list-url','http://example.org/list'), ('domain-list-url','https://100.64.0.1/list'),
                           ('domain-list-url','https://user:password@example.org/list')]:
            with self.subTest(key=key,value=value),self.assertRaises(ValueError): profile.validate(dict(CN,**{key:value}))

    def test_existing_vm_ignores_desired_edits_during_maintenance_and_verification(self):
        for readonly in (True,False):
            with patch.object(runtime,'remote',return_value={'state':'complete','profile':CN,'uuid':'guest'}),patch.object(runtime,'guest_profile') as guest:
                selected,_=runtime.select('boxa',FR,adopt=True,readonly=readonly)
                self.assertEqual(selected,CN)
                guest.assert_not_called()

    def test_new_vm_uses_desired_profile(self):
        with patch.object(runtime,'remote',return_value={'state':'absent','profile':None}):
            self.assertEqual(runtime.select('boxa',FR)[0],FR)

    def test_incomplete_replacement_blocks_maintenance_but_health_uses_recorded_inputs(self):
        with patch.object(runtime,'remote',return_value={'state':'booted','profile':CN}):
            with self.assertRaisesRegex(RuntimeError,'incomplete'): runtime.select('boxa',FR,adopt=True)
            self.assertEqual(runtime.select('boxa',FR,readonly=True)[0],CN)

    def test_legacy_adoption_requires_live_values_to_match_instance(self):
        with patch.object(runtime,'remote',return_value={'state':'ready','profile':None,'uuid':'guest'}) as remote,patch.object(runtime,'guest_profile',return_value=(CN,'guest')):
            with self.assertRaisesRegex(RuntimeError,'differs from Instance'): runtime.select('boxa',FR,adopt=True)
            self.assertEqual(remote.call_count,1)

    def test_disabled_gateway_does_not_read_old_assignment(self):
        with patch.object(runtime,'remote') as remote:
            self.assertEqual(runtime.installed_profiles({'boxes':{'boxa':{'routing_profile':CN}}}),{})
            remote.assert_not_called()

    def test_secret_free_profile_extraction_requires_vpn_dns(self):
        config={'rule-providers':profile.providers(CN),'dns':{'nameserver':[v+'#VPN' for v in CN['vpn-dns']], 'proxy-server-nameserver':CN['bootstrap-dns']}}
        self.assertEqual(profile.from_config(config),CN)
        config['dns']['nameserver'][0]='https://1.1.1.1/dns-query'
        with self.assertRaisesRegex(ValueError,'VPN transport'): profile.from_config(config)

    def test_split_dns_layout_reads_the_same_profile(self):
        import platform_vpn_egress as vpn
        for selected in (CN, FR):
            with self.subTest(selected=selected['domain-list-url']):
                rendered=vpn.render_config('https://subscription.example/token','192.168.200.41',[],'x'*32,
                                           profile=selected)
                self.assertEqual(profile.from_config(rendered),selected)
        rendered=vpn.render_config('https://subscription.example/token','192.168.200.41',[],'x'*32,
                                   profile=CN)
        for key in ('rule-set:selected','pkgs.tailscale.com'):
            del rendered['dns']['nameserver-policy'][key]
            if key == 'rule-set:selected':
                with self.assertRaisesRegex(ValueError,'VPN transport'): profile.from_config(rendered)
        rendered['dns']['nameserver-policy']['rule-set:selected']=['https://1.1.1.1/dns-query']
        with self.assertRaisesRegex(ValueError,'VPN transport'): profile.from_config(rendered)
        rendered['dns']['nameserver']=['1.1.1.1','8.8.8.8']
        with self.assertRaisesRegex(ValueError,'VPN transport'): profile.from_config(rendered)


class GatewayRules(unittest.TestCase):
    def test_only_the_platform_download_hosts_follow_the_vpn_list(self):
        import platform_vpn_egress as vpn
        rules = vpn.routing_rules(CN)
        self.assertEqual(vpn.PLATFORM_DOWNLOAD_HOSTS, ('pkgs.tailscale.com',
                         'ansible-galaxy-ng.s3.dualstack.us-east-1.amazonaws.com', 'alpinelinux.org',
                         'secdb.alpinelinux.org', 'mirrors.alpinelinux.org', 'dl-cdn.alpinelinux.org',
                         'github.com'))
        for host in vpn.PLATFORM_DOWNLOAD_HOSTS:
            with self.subTest(host=host):
                index = rules.index('DOMAIN,' + host + ',VPN')
                # A private DNS answer for a download host is still refused first.
                self.assertLess(max(i for i, rule in enumerate(rules) if rule.startswith(('IP-CIDR,', 'IP-CIDR6,'))), index)
                self.assertLess(index, rules.index('DOMAIN-SUFFIX,tailscale.com,REJECT'))
        # Only the package host is a tailscale.com name; control and relay names stay rejected.
        self.assertEqual([h for h in vpn.PLATFORM_DOWNLOAD_HOSTS if h.endswith('tailscale.com')], ['pkgs.tailscale.com'])
        self.assertLess(rules.index('DOMAIN-SUFFIX,tailscale.com,REJECT'), rules.index('RULE-SET,selected,VPN'))
        direct = vpn.routing_rules(dict(CN, **{'domain-list-url': None}))
        self.assertFalse(any(rule.startswith('DOMAIN,') and rule.endswith(',VPN') for rule in direct))
        self.assertIn('DOMAIN-SUFFIX,tailscale.com,REJECT', direct)


    def test_redirected_tailscale_control_and_relays_stay_direct(self):
        # The owner controller reaches the Tailnet through the gateway of its box; see
        # doc/vpn-egress.md#router-redirection. Its control and DERP connections must not use a relay.
        import platform_vpn_egress as vpn
        for profile in (CN, dict(CN, **{'domain-list-url': None})):
            rules = vpn.routing_rules(profile)
            direct = rules.index('AND,((IN-TYPE,REDIR),(DOMAIN-SUFFIX,tailscale.com)),TAILSCALE')
            self.assertEqual(rules[direct + 1], 'DOMAIN-SUFFIX,tailscale.com,REJECT')
            self.assertFalse(any(rule.endswith(',VPN') and 'tailscale.com' in rule and rule != 'DOMAIN,pkgs.tailscale.com,VPN'
                                 for rule in rules))
            later = [r for r in rules[direct:] if r.startswith(('RULE-SET,', 'MATCH,'))]
            self.assertEqual(later, rules[len(rules) - len(later):])
        # Redirected connections carry only an address: the names come from TLS and HTTP.
        # The gateway dials the TLS name, so that the Tailscale outbound can use IPv6.
        self.assertEqual(vpn.sniffer()['sniff'], {'TLS': {'ports': [443], 'override-destination': True},
                                                  'HTTP': {'ports': [80]}})


class RoutingAssignmentSelection(unittest.TestCase):
    def test_pending_resume_uses_frozen_profile_only_after_old_guest_stops(self):
        import hashlib, json
        import vpn_routing_assignment as assignment
        op='a'*24
        request={'box':'boxa','role':'vpn-egress'}
        digest=hashlib.sha512(json.dumps(request,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        base=assignment.BASE/'assignment.json'
        work=assignment.TRANSACTIONS/'operations'/op
        documents={base:{'kind':'klokast.infrastructure-assignment.v1','box':'boxa','role':'vpn-egress','stage':'ready','uuid':'old','routing_profile':CN},
                   assignment.TRANSACTIONS/'active/vpn-egress.json':{'operation_id':op,'request_sha512':digest},
                   work/'request.json':request,
                   work/'service.json':{'kind':'klokast.vm-service-update.v1','operation_id':op,'box':'boxa','role':'vpn-egress','old_uuid':'old','new_uuid':'new','requested_configuration':{'routing_profile':FR,'before':{'routing_profile':CN}}}}
        for stage, expected in [('armed',CN),('stopped',FR),('booted',FR),('complete',FR),('recovered',CN)]:
            documents[work/'journal.json']={'stage':stage}
            with self.subTest(stage=stage),patch.object(assignment,'read',side_effect=lambda path:copy.deepcopy(documents[path])),patch.object(Path,'exists',autospec=True,side_effect=lambda path:path in documents):
                self.assertEqual(assignment.selection('boxa')[2]['profile'],expected)


if __name__ == '__main__':
    unittest.main()
