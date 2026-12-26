"""kk connector public NAME HOSTNAME: make the Cloudflare setup of a public connector (doc/cloudflare.md).

The family admin makes a short-lived API token and pastes it without echo. This process holds it in
memory only: it is in no file, argument list or message, and it goes only to api.cloudflare.com. The
token of the tunnel goes from Cloudflare to the VM through the operation `tunnel-token`; nobody sees it.

The command reads the state first and asks one time. It adds what is missing. It replaces the old
address records of the hostname, and gives another value to the two zone settings in SETTINGS. It
never changes or deletes a tunnel, a route, a redirect rule or another DNS record: one that is in the
way stops the command before the first change.
"""
import datetime
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

import app_operation
import controller_setup as prompts
import platform_client as client

API = 'https://api.cloudflare.com/client/v4'
# The operation that takes the tunnel token, and the address of the web server in the VM (doc/connectors.md#public-ingress).
OPERATION = 'tunnel-token'
SERVICE = 'http://127.0.0.1:8080'
LOOPBACK = re.compile(r'http://127\.0\.0\.1:[1-9][0-9]{0,4}')
HOSTNAME = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}[a-z][a-z0-9-]*[a-z0-9]')
# The records that only say where a name goes. Each other type has another use, for example the mail.
ADDRESS = ('A', 'AAAA', 'CNAME')
TUNNEL_NAME = re.compile(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.cfargotunnel\.com')
API_TOKEN = re.compile(r'cfat_[A-Za-z0-9_-]{20,300}')
MAX_LIFETIME = datetime.timedelta(days=8)
PHASE = 'http_request_dynamic_redirect'
# Only a rule for one other host is certainly not in the way: `http.host eq "NAME"`, alone or with more conditions.
OTHER_HOST = re.compile(r'\(*http\.host eq "([^"]+)"\)*(?: and (?!.*(?:\bx?or\b|\|\||\^\^)).*)?')
# doc/cloudflare.md#zone-setup and doc/cryptography.md: no HTTP and no TLS 1.2 for the visitors.
SETTINGS = (('always_use_https', 'on', 'Always Use HTTPS'), ('min_tls_version', '1.3', 'Minimum TLS Version'))

TUNNEL, ZONE, DNS, REDIRECT, ZONE_SETTINGS = (
    'Entire Account: Cloudflare One Connector: cloudflared, Edit', 'Specified Domains: Zone, Read', 'Specified Domains: DNS, Edit',
    'Specified Domains: Dynamic URL Redirects, Edit', 'Specified Domains: Zone Settings, Edit')
# The dashboard pre-selects only the permissions with a documented key.
PREFILLED = [{'key': 'zone', 'type': 'read'}, {'key': 'dns', 'type': 'edit'}, {'key': 'zone_settings', 'type': 'edit'}]
TOKENS_PAGE = 'https://dash.cloudflare.com/?to=/:account/api-tokens'
NEW_TOKEN_PAGE = TOKENS_PAGE + '&' + urllib.parse.urlencode(
    {'permissionGroupKeys': json.dumps(PREFILLED, separators=(',', ':')), 'name': 'kk connector public'},
    quote_via=urllib.parse.quote)


class CloudflareError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the API token to another address."""
    def redirect_request(self, request, response, code, message, headers, url):
        return None


class Cloudflare:
    def __init__(self, token):
        self.token = token
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), NoRedirect())

    def call(self, method, path, permission, body=None, absent=False):
        """The `result` of one request. ABSENT: return None for HTTP 404."""
        request = urllib.request.Request(
            API + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json', 'User-Agent': 'kk'})
        where = 'Cloudflare %s %s' % (method, path)
        try:
            with self.opener.open(request, timeout=60) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        except (OSError, ValueError) as error:
            raise CloudflareError('%s failed: %s' % (where, self.safe(error))) from None
        if absent and status == 404:
            return None
        try:
            value = json.loads(raw)
            if status < 300 and value['success'] is True:
                return value['result']
            detail = '; '.join('%s (code %s)' % (item.get('message'), item.get('code')) for item in value['errors'])
        except (ValueError, KeyError, TypeError, AttributeError):
            detail = 'not a Cloudflare API answer: ' + raw[:300].decode(errors='replace')
        hint = '. The API token needs the permission "%s"' % permission if permission and status in (401, 403) else ''
        raise CloudflareError('%s failed with HTTP %d: %s%s' % (where, status, self.safe(detail), hint))

    def safe(self, text):
        return str(text).replace(self.token, '[the API token]')


def query(**fields):
    return '?' + urllib.parse.urlencode(fields)


def record_text(record):
    return '%s %s to %s (%s)' % (record['type'], record['name'], record.get('content'),
                                 'proxied' if record.get('proxied') else 'DNS only')


def routes(configuration):
    """The routes of a tunnel, each as (hostname, path, service, other settings)."""
    ingress = ((configuration or {}).get('config') or {}).get('ingress') or []
    return [(rule.get('hostname') or '', rule.get('path') or '', rule.get('service'), rule.get('originRequest') or {})
            for rule in ingress]


def expression(text):
    """A rule expression without the outer parentheses that the dashboard adds, and with single spaces."""
    text = ' '.join((text or '').split())
    if text.startswith('(') and text.endswith(')') and not re.search(r'[()]', text[1:-1]):
        text = text[1:-1].strip()
    return text


class Setup:
    """The difference between Cloudflare and the declaration, as steps: (text, function)."""

    def __init__(self, api, *, app, box, hostname, service, redirect, send):
        self.api, self.app, self.box, self.hostname, self.service = api, app, box, hostname, service
        self.redirect, self.send = redirect, send
        self.name = 'klokast-%s-%s' % (app, box)
        self.right, self.steps = [], []
        self.tunnel, self.old = None, []

    def read(self):
        self.read_zone()
        self.read_tunnel()
        self.read_redirect()
        self.read_settings()

    def read_zone(self):
        zones = self.api.call('GET', '/zones' + query(per_page=50), ZONE)
        if len(zones) != 1:
            raise CloudflareError('the API token reads %d domains (%s), not 1. Make a token for the one domain of %s' % (
                len(zones), ', '.join(sorted(zone['name'] for zone in zones)) or 'none', self.hostname))
        zone = zones[0]
        self.zone, self.apex = '/zones/' + zone['id'], zone['name']
        self.account, self.account_name = '/accounts/' + zone['account']['id'], zone['account'].get('name', '')
        label, _, parent = self.hostname.partition('.')
        if parent != self.apex:
            # Also the policy for the apex, and the certificate of Cloudflare: it covers one level of names.
            raise CloudflareError('the hostname must be NAME.%s, with one NAME before the domain of the API token, not %s'
                                  % (self.apex, self.hostname))
        if zone.get('status') != 'active':
            raise CloudflareError('the domain %s is %s in Cloudflare, not active: its registrar must use the name servers '
                                  'of Cloudflare (doc/cloudflare.md#zone-setup)' % (self.apex, zone.get('status')))
        self.check_lifetime()

    def check_lifetime(self):
        expires = self.api.call('GET', self.account + '/tokens/verify', None).get('expires_on')
        limit = datetime.datetime.now(datetime.timezone.utc) + MAX_LIFETIME
        if not expires or datetime.datetime.strptime(expires[:19], '%Y-%m-%dT%H:%M:%S').replace(
                tzinfo=datetime.timezone.utc) > limit:
            raise CloudflareError('the API token %s. Delete it and make one that expires in 7 days or less' % (
                'expires on ' + expires[:10] if expires else 'does not expire'))

    def records(self, name):
        return self.api.call('GET', self.zone + '/dns_records' + query(name=name, per_page=100), DNS)

    def read_tunnel(self):
        records = self.records(self.hostname)
        wanted = [(self.hostname, '', self.service, {}), ('', '', 'http_status:404', {})]
        other = [record for record in records if record['type'] not in ADDRESS]
        if other:
            raise CloudflareError('%s has DNS records that are in the way: %s. A name that goes to a tunnel can have no other '
                                  'record. Use another hostname, or delete them' % (self.hostname, '; '.join(map(record_text, other))))
        if len(records) == 1 and records[0]['type'] == 'CNAME' and records[0].get('proxied'):
            match = TUNNEL_NAME.fullmatch((records[0].get('content') or '').lower())
            self.tunnel = self.api.call('GET', self.account + '/cfd_tunnel/' + match[1], TUNNEL, absent=True) if match else None
            if self.tunnel and self.tunnel.get('deleted_at'):
                self.tunnel = None
        if not self.tunnel:
            self.old, records = records, []
            found = self.api.call('GET', self.account + '/cfd_tunnel' + query(name=self.name, is_deleted='false'), TUNNEL)
            self.tunnel = next((tunnel for tunnel in found if tunnel['name'] == self.name), None)
        current = routes(self.api.call('GET', self.configuration(), TUNNEL)) if self.tunnel else []
        if current and current != wanted or records and not current:
            raise CloudflareError('the tunnel %s has other routes: %s. This command makes only the route %s to %s, and it '
                                  'does not change a tunnel. Correct the tunnel in the dashboard' % (
                                      self.tunnel['name'], ', '.join('%s%s to %s%s' % (
                                          host or 'all other names', '/' + path if path else '', service,
                                          ' with ' + json.dumps(other, sort_keys=True) if other else '')
                                          for host, path, service, other in current) or 'none',
                                      self.hostname, self.service))
        route = 'the route %s to %s' % (self.hostname, self.service)
        if self.tunnel:
            self.right.append('The tunnel ' + self.tunnel['name'])
        else:
            self.steps.append(('Make the tunnel ' + self.name, self.make_tunnel))
        if current:
            self.right.append('T' + route[1:])
        else:
            self.steps.append(('Make ' + route, self.make_route))
        if self.tunnel and self.tunnel.get('status') in ('healthy', 'degraded'):
            self.right.append('A connection of the tunnel to Cloudflare')
        else:
            self.steps.append(('Send the token of the tunnel to the VM of %s on %s. The VM stops the tunnel that it uses '
                               'now, if it has one' % (self.app, self.box), self.send_token))
        # The record comes last: the name never points to a tunnel without a connection.
        if records:
            self.right.append('The DNS record of ' + self.hostname)
        elif self.old:
            self.steps.append(('Replace the DNS record of %s by one to the tunnel. This deletes: %s' % (
                self.hostname, '; '.join(map(record_text, self.old))), self.make_record))
        else:
            self.steps.append(('Make the DNS record of %s, to the tunnel' % self.hostname, self.make_record))

    def configuration(self):
        return '%s/cfd_tunnel/%s/configurations' % (self.account, self.tunnel['id'])

    def make_tunnel(self):
        self.tunnel = self.api.call('POST', self.account + '/cfd_tunnel', TUNNEL,
                                    {'name': self.name, 'config_src': 'cloudflare'})

    def make_route(self):
        self.api.call('PUT', self.configuration(), TUNNEL, {'config': {'ingress': [
            {'hostname': self.hostname, 'service': self.service}, {'service': 'http_status:404'}]}})

    def send_token(self):
        self.send(self.api.call('GET', '%s/cfd_tunnel/%s/token' % (self.account, self.tunnel['id']), TUNNEL).encode())

    def add_record(self, kind, name, content, old=()):
        record = {'type': kind, 'name': name, 'content': content, 'proxied': True, 'ttl': 1, 'comment': 'kk connector public ' + self.app}
        if old:
            # One transaction: when a part fails, Cloudflare keeps the old records.
            self.api.call('POST', self.zone + '/dns_records/batch', DNS, {
                'deletes': [{'id': entry['id']} for entry in old], 'posts': [record]})
        else:
            self.api.call('POST', self.zone + '/dns_records', DNS, record)

    def make_record(self):
        self.add_record('CNAME', self.hostname, self.tunnel['id'] + '.cfargotunnel.com', self.old)

    def read_redirect(self):
        ruleset = self.api.call('GET', '%s/rulesets/phases/%s/entrypoint' % (self.zone, PHASE), REDIRECT, absent=True)
        target = 'concat("https://%s", http.request.uri.path)' % self.hostname
        ours = {'expression': 'http.host eq "%s"' % self.apex, 'action': 'redirect',
                'action_parameters': {'from_value': {'target_url': {'expression': target}, 'status_code': 301,
                                                     'preserve_query_string': True}}}
        names = {self.hostname} | ({self.apex} if self.redirect else set())
        present = False
        for rule in (ruleset or {}).get('rules') or []:
            if rule.get('enabled') is False:
                continue
            value = (rule.get('action_parameters') or {}).get('from_value') or {}
            condition = expression(rule.get('expression'))
            if (condition == ours['expression'] and value.get('status_code') in (301, 308) and value.get('preserve_query_string')
                    and expression((value.get('target_url') or {}).get('expression')) == target):
                present = True
                continue
            other = OTHER_HOST.fullmatch(condition)
            if not other or other[1] in names:
                raise CloudflareError('the redirect rule "%s" of %s can send the visitors of %s to another place: %s. Disable '
                                      'or delete it in the dashboard, in Rules' % (
                                          rule.get('description') or rule.get('id'), self.apex, ' or '.join(sorted(names)), condition))
        if not self.redirect:
            return
        records = [record for record in self.records(self.apex) if record['type'] in ADDRESS]
        open_records = [record for record in records if not record.get('proxied')]
        if open_records:
            raise CloudflareError('Cloudflare cannot redirect %s, because these records are not proxied: %s. Set them to '
                                  'Proxied, or delete them' % (self.apex, '; '.join(map(record_text, open_records))))
        if records:
            self.right.append('The DNS record of ' + self.apex)
        else:
            # 100::/64 discards the traffic (RFC 6666): Cloudflare answers with the redirect and contacts no server.
            self.steps.append(('Make a DNS record of %s without a server, for the redirect' % self.apex,
                               lambda: self.add_record('AAAA', self.apex, '100::')))
        text = 'redirect of %s to %s' % (self.apex, self.hostname)
        if present:
            self.right.append('The ' + text)
            return
        rule = dict(ours, description='Klokast: %s to %s' % (self.apex, self.hostname), enabled=True)

        def make():
            if ruleset:
                self.api.call('POST', '%s/rulesets/%s/rules' % (self.zone, ruleset['id']), REDIRECT, rule)
            else:
                self.api.call('POST', self.zone + '/rulesets', REDIRECT, {
                    'name': 'Redirect rules', 'kind': 'zone', 'phase': PHASE, 'rules': [rule]})
        self.steps.append(('Make the %s%s' % (text, '. Now %s serves %s' % (
            self.apex, '; '.join(map(record_text, records))) if records else ''), make))

    def read_settings(self):
        for name, wanted, title in SETTINGS:
            path = '%s/settings/%s' % (self.zone, name)
            current = self.api.call('GET', path, ZONE_SETTINGS)['value']
            if current == wanted:
                self.right.append('%s: %s' % (title, wanted))
            else:
                self.steps.append(('Set "%s" from %s to %s, for all the names of %s' % (title, current, wanted, self.apex),
                                   lambda path=path, wanted=wanted: self.api.call('PATCH', path, ZONE_SETTINGS, {'value': wanted})))

    def apply(self):
        for number, (text, step) in enumerate(self.steps):
            try:
                step()
            except Exception as error:
                raise CloudflareError('the setup stopped at the step "%s": %s. Done before it: %s. Not done: %s' % (
                    text, error, '; '.join(done for done, _ in self.steps[:number]) or 'nothing',
                    '; '.join(left for left, _ in self.steps[number:]))) from error
            client.bullet('Done: ' + text)


def select_operation(operations, app, box):
    """The operation that takes the tunnel token, and the box of its VM."""
    found = next((entry for entry in operations if entry['id'] == OPERATION and entry['input'] == 'secret'), None)
    if not found:
        raise ValueError('%s has no operation %s with a secret input, so no Cloudflare Tunnel can publish it '
                         '(doc/connectors.md#public-ingress)' % (app, OPERATION))
    if box is None and len(found['boxes']) > 1:
        raise ValueError('%s runs on the boxes %s: select one with --box' % (app, ', '.join(found['boxes'])))
    box = box or found['boxes'][0]
    if box not in found['boxes']:
        raise ValueError('%s runs on %s, not on %s' % (app, ', '.join(found['boxes']), box))
    return found, box


def ask_token(hostname):
    domain = hostname.partition('.')[2]
    print('This needs a new Cloudflare API token. kk uses it now and stores it nowhere.')
    client.bullet('Two policies, with exactly these permissions; the page selects a part of them:')
    for permission in (TUNNEL, ZONE, DNS, REDIRECT, ZONE_SETTINGS):
        print('    ' + permission)
    client.bullet('Specified Domains: only ' + domain)
    client.bullet('Token expiration: 7 days')
    prompts.offer(NEW_TOKEN_PAGE)
    token = prompts.ask('Paste the API token (it does not show): ', secret=True)
    if not API_TOKEN.fullmatch(token):
        raise ValueError('this is not an account API token of Cloudflare: it starts with cfat_')
    return token


def main(args, confirm):
    """Run the command for the parsed ARGS of kk connector public."""
    if sys.platform != 'darwin' or not sys.stdin.isatty():
        raise ValueError('run this command in a terminal of the MacBook: a Cloudflare API token passes through this computer')
    hostname = args.hostname.lower()
    if not HOSTNAME.fullmatch(hostname):
        raise ValueError('the hostname must be a full name, for example www.example.com, not ' + repr(args.hostname)[:120])
    if not LOOPBACK.fullmatch(args.service):
        raise ValueError('--service must be http://127.0.0.1:PORT: the web server in the VM of the connector')
    owner = client.authority(args.instance)['platform_owner'] + '-ops'
    operation, box = select_operation(app_operation.declared(owner, args.name), args.name, args.box)

    def send(token):
        if len(token) > operation['max_bytes']:
            raise ValueError('the tunnel token is larger than %d bytes' % operation['max_bytes'])
        app_operation.run(owner, args.name, OPERATION, box, token)
    token = ask_token(hostname)
    try:
        setup = Setup(Cloudflare(token), app=args.name, box=box, hostname=hostname, service=args.service,
                      redirect=args.redirect_apex, send=send)
        setup.read()
        print('\nPublish %s on %s as https://%s (Cloudflare account: %s)' % (args.name, box, hostname, setup.account_name))
        if setup.right:
            print('Correct now:')
            for text in setup.right:
                client.bullet(text)
        if not setup.steps:
            print('Nothing to change.')
            return 0
        print('Changes:')
        for text, _ in setup.steps:
            client.bullet(text)
        if not confirm('Make these changes?'):
            print('Nothing was changed.')
            return 1
        setup.apply()
        print('https://%s is set up. A new name can take some minutes to work everywhere.' % hostname)
        return 0
    finally:
        print('Delete the API token now, on this page: ' + TOKENS_PAGE)
