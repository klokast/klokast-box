"""VPN artifacts, approved runtime variables and network orchestration."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import shutil
from datetime import datetime, timezone
import subprocess
import tempfile
from urllib.parse import urlsplit
import yaml
import command_failure
import platform_resource_compiler as compiler
import platform_vpn_egress as vpn
import routing_profile
REGISTRY = Path('/home/smith/private/klokast/platform-resources.yml')
PRIVATE = Path('/home/smith/private/klokast/openclaw-vpn.yml')
CACHE = Path('/home/smith/private/klokast/vpn-egress')


def command(argv, capture=True, *, repo):
    result = subprocess.run([str(a) for a in argv], cwd=repo, text=True,
                            stdout=subprocess.PIPE if capture else None, timeout=7200,
                            env=dict(os.environ,ANSIBLE_CONFIG=str(repo/'ansible/ansible.cfg')))
    if result.returncode:
        raise RuntimeError('command failed: ' + str(argv[0]) + '; inspect the controller log')
    return result.stdout


def ansible(name, hosts, variables, *, repo, inventory=None):
    with tempfile.TemporaryDirectory(prefix='vpn-egress-') as directory:
        path = Path(directory) / 'vars.json'
        path.write_text(json.dumps(variables)); path.chmod(0o600)
        command(['ansible-playbook', '-vv', '-i', inventory or repo / 'ansible/execution-inventory/hosts',
                 repo / 'ansible/playbooks' / name, '--limit', hosts, '-e', '@' + str(path)], capture=False, repo=repo)


def network(box, view, *, repo, inventory=None):
    compiled = compiler.compile_registry(REGISTRY, [], registry_input=view, repo_root=repo)
    controller_box = socket.gethostname().split('.')[0].removesuffix('-ops')
    boxes = {box, controller_box} & set(view['registry']['boxes'])
    # Only routers hold app-resource rules; see the app-resources role.
    hosts = ','.join(name + '-router' for name in sorted(boxes))
    ansible('69-air-network.yml', hosts, {
        'platform_resources_desired_json': json.dumps(compiled),
        'platform_resources_registry_sha512': compiled['registry_sha512'],
        'platform_resources_compiler_version': compiled['compiler_version']}, repo=repo, inventory=inventory)


# A replacement never downloads. It uses the Mihomo archive and the last copies
# that deploy or configure validated; see doc/vpn-egress.md#recovery-without-downloads.
OFFLINE_HINT = ('a gateway replacement does not download; run platform-vpn-egress configure '
                'on the owner of the box while the gateway works')


PRIVATE_KEYS = {'schema_version', 'enabled', 'subscription_url', 'controller'}


def private_record(path):
    """Read a private subscription record and check each value before use.

    The record is retained data of the controller: it holds only the
    subscription URL and the controller secret of Mihomo. The public tree pins
    the executable (platform_vpn_egress.MIHOMO). See doc/vpn-egress.md#private-record.
    """
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise RuntimeError('VPN subscription record must be a protected regular file: ' + str(path))
    try:
        value = yaml.safe_load(path.read_text())
    except yaml.YAMLError as error:
        raise RuntimeError('VPN subscription record ' + str(path) + ': ' + yaml_problem(error)) from None
    if not isinstance(value, dict) or value.get('schema_version') != 2 or set(value) != PRIVATE_KEYS:
        found = sorted(value) if isinstance(value, dict) else type(value).__name__
        raise RuntimeError('VPN subscription record ' + str(path) + ' must hold exactly schema_version: 2, enabled, '
                           'subscription_url and controller.secret; it holds ' + str(found) +
                           '. The public tree pins Mihomo; see doc/vpn-egress.md#private-record')
    if value['enabled'] is not True:
        raise RuntimeError('existing VPN subscription is not enabled: ' + str(path))
    # Both values go to Ansible variables, and Ansible renders a template in
    # them: no value may hold a brace (doc/vpn-egress.md#private-record).
    controller = value['controller']
    if (not isinstance(controller, dict) or set(controller) != {'secret'} or not isinstance(controller['secret'], str)
            or not re.fullmatch('[A-Za-z0-9_-]{24,128}', controller['secret'])):
        raise RuntimeError('VPN subscription record ' + str(path) + ': controller must hold only a secret of 24 to 128 '
                           'letters, digits, - or _')
    if not isinstance(value['subscription_url'], str) or not re.fullmatch('[\x21-\x7a|~]+', value['subscription_url']):
        raise RuntimeError('VPN subscription record ' + str(path) + ': subscription_url must be printable ASCII text '
                           'without spaces or braces')
    try:
        vpn.relay_provider(value['subscription_url'])
    except ValueError as error:
        raise RuntimeError('VPN subscription record ' + str(path) + ': ' + str(error)) from None
    return value


def private_config(subscription_ref='openclaw-vpn', *, offline=False):
    """Read reconstruction credentials and prepare the pinned executable only."""
    if not vpn.valid_subscription_ref(subscription_ref):
        raise RuntimeError('invalid VPN subscription secret reference')
    private = PRIVATE.with_name(subscription_ref + '.yml')
    cache = CACHE if subscription_ref == 'openclaw-vpn' else CACHE / subscription_ref
    value = private_record(private)
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = cache / 'mihomo.gz'
    if not archive.exists() and offline:
        raise RuntimeError('the pinned Mihomo archive is not cached in ' + str(archive) + '; ' + OFFLINE_HINT)
    if not archive.exists():
        data = download(vpn.MIHOMO['download_url'], 64 * 1024 * 1024)
        if hashlib.sha512(data).hexdigest() != vpn.MIHOMO['sha512']:
            raise RuntimeError('the downloaded Mihomo ' + vpn.MIHOMO['version'] + ' archive differs from its pinned SHA-512')
        atomic_artifact(archive, data)
    if hashlib.sha512(archive.read_bytes()).hexdigest() != vpn.MIHOMO['sha512']:
        raise RuntimeError('the cached Mihomo archive ' + str(archive) + ' differs from the pinned ' + vpn.MIHOMO['version'])
    with gzip.open(archive, 'rb') as stream:
        binary = stream.read(128 * 1024 * 1024 + 1)
    if len(binary) > 128 * 1024 * 1024 or not binary.startswith(b'\x7fELF'):
        raise RuntimeError('VPN binary archive is not a bounded ELF executable')
    path = cache / 'mihomo'
    if not path.exists() or path.read_bytes() != binary:
        atomic_artifact(path, binary)
    return value, path


# Relay fields that hold credentials. An error shows the rest of its text.
CREDENTIAL_FIELDS = frozenset(('password', 'uuid', 'private-key', 'pre-shared-key', 'psk', 'auth', 'auth-str',
                               'token', 'obfs-password', 'username'))


def private_url_values(url):
    """The values of a private URL that an error must not show: the URL and its path and query."""
    split = urlsplit(url)
    part = split.path + ('?' + split.query if split.query else '')
    return [url] + ([part] if len(part) >= 8 else [])


def credential_values(value, found=None):
    """The credential values in a relay list, so that an error can replace them."""
    found = [] if found is None else found
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in CREDENTIAL_FIELDS and isinstance(item, (str, int)) and len(str(item)) >= 4:
                found.append(str(item))
            else:
                credential_values(item, found)
    elif isinstance(value, list):
        for item in value:
            credential_values(item, found)
    return found


def yaml_problem(error):
    """Name the position and kind of a YAML error without its source snippet, which can hold a secret."""
    mark = getattr(error, 'problem_mark', None)
    where = ' at line %d, column %d' % (mark.line + 1, mark.column + 1) if mark else ''
    return 'invalid YAML' + where + ': ' + (getattr(error, 'problem', None) or type(error).__name__)


def download(url, limit, *, headers=None, public_redirects=False, private=False):
    """Use the controller's IPv4 web path with a total deadline and private stdin.

    A private URL and the header values never appear in the error; the rest of
    the curl error does.
    """
    secrets = list((headers or {}).values()) + (private_url_values(url) if private else [])
    try:
        if not url.startswith('https://'):
            raise ValueError('HTTPS required')
        settings = 'url = ' + json.dumps(url, ensure_ascii=False) + '\n'
        for name, value in (headers or {}).items():
            settings += 'header = ' + json.dumps(name + ': ' + value, ensure_ascii=False) + '\n'
        with tempfile.TemporaryDirectory(prefix='vpn-download-') as directory:
            path = Path(directory) / 'response'
            result = subprocess.run(['curl', '--disable', '--ipv4', '--globoff', '--fail', '--silent',
                '--show-error', '--location', '--proto', '=https', '--proto-redir', '=https',
                '--connect-timeout', '15', '--max-time', '90', '--max-filesize', str(limit),
                '--output', str(path), '--write-out', '%{url_effective}', '--config', '-'],
                input=settings, text=True, capture_output=True, timeout=95)
            if result.returncode:
                raise ValueError('curl ' + command_failure.detail(result, secrets))
            if public_redirects and not routing_profile.public_https(result.stdout):
                raise ValueError('the download redirected to an unsupported URL: ' + command_failure.redact(result.stdout, secrets))
            with path.open('rb') as stream:
                data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError('size limit exceeded')
        return data
    except Exception as error:
        source = 'the private subscription URL' if private else urlsplit(url).hostname or 'an invalid URL'
        raise RuntimeError('VPN download from ' + source + ' failed: ' +
                           command_failure.detail(error, secrets)) from None


def atomic_artifact(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.vpn-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data); stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def validate_subscription(data, binary, provider):
    """Use the pinned native parser and the runtime filters, without network tests.

    The error names the cause; the subscription URL and relay credentials are replaced.
    """
    secrets = private_url_values(provider.get('url', ''))
    try:
        if len(data) > vpn.SUBSCRIPTION_SIZE_LIMIT:
            raise ValueError('subscription too large')
        try:
            subscription = yaml.safe_load(data)
        except yaml.YAMLError as error:
            raise ValueError(yaml_problem(error)) from None
        secrets += credential_values(subscription)
        payload = subscription['proxies']
        if not isinstance(payload, list) or not payload:
            raise ValueError('missing proxies')
        inline = {key: provider[key] for key in ('exclude-type', 'exclude-filter', 'override', 'health-check')}
        inline.update(type='inline', payload=payload)
        # -t parses inline providers but does not initialize network providers.
        config = {'mode': 'rule', 'rules': ['MATCH,REJECT'], 'dns': {'enable': False},
                  # The VPN group reads the ordered provider; it has the same filters.
                  'proxy-providers': {vpn.ORDERED_PROVIDER: inline},
                  'proxy-groups': [vpn.relay_group()]}
        with tempfile.TemporaryDirectory(prefix='vpn-validate-') as directory:
            root = Path(directory)
            executable = root / 'mihomo'
            shutil.copyfile(binary, executable); executable.chmod(0o700)
            path = root / 'config.yml'; path.write_text(yaml.safe_dump(config)); path.chmod(0o600)
            result = subprocess.run([str(executable), '-t', '-d', directory, '-f', str(path)],
                                    capture_output=True, text=True, timeout=30)
            if result.returncode:
                raise ValueError('native parser rejected the subscription (' + command_failure.detail(result, secrets) + ')')
    except Exception as error:
        raise RuntimeError('VPN subscription failed pinned Mihomo validation: ' +
                           command_failure.detail(error, secrets)) from None


def subscription_seed(private, binary, *, offline=False):
    """Return the last validated subscription copy; download a new one unless offline."""
    path = binary.parent / 'subscription-validated.yaml'
    provider = vpn.relay_provider(private['subscription_url'])
    if offline:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError('no validated subscription copy in ' + str(path) + '; ' + OFFLINE_HINT)
        validate_subscription(path.read_bytes(), binary, provider)
        return path
    data = download(private['subscription_url'], vpn.SUBSCRIPTION_SIZE_LIMIT,
                    headers={'User-Agent': vpn.SUBSCRIPTION_USER_AGENT}, private=True)
    validate_subscription(data, binary, provider)
    atomic_artifact(path, data)
    return path


def variables(box, config, topology, profile=None, mirrors=()):
    profile = routing_profile.validate(profile or config["routing_profile"])
    allocation = topology['vpn_egress']
    servers = vpn.dns_servers(profile, mirrors)
    return {'infrastructure_box': box,
            'vpn_egress_bootstrap_dns': profile['bootstrap-dns'],
            # Mihomo reads nameserver-policy in order. The frozen operation inputs
            # sort the keys of a mapping, so the order travels as a list of pairs.
            'vpn_egress_expected_dns': {'nameserver': servers['nameserver'],
                                        'nameserver-policy': [[k, v] for k, v in servers['nameserver-policy'].items()]},
            'vpn_egress_dns_address': allocation['ipv4_address'],
            # The router forwards VM DNS and redirected public TCP from this address.
            'vpn_egress_router_address': topology['zones'][allocation['zone']]['router_ipv4_address'],
            'vpn_egress_private4': vpn.PRIVATE4,
            'vpn_egress_private6': vpn.PRIVATE6,
            'vpn_egress_redirect_port': vpn.REDIRECT_PORT,
            'vpn_egress_expected_outbounds': vpn.outbounds(),
            'vpn_egress_expected_redirect': {'listeners': [vpn.redirect_listener(allocation['ipv4_address'])], 'sniffer': vpn.sniffer()},
            'vpn_egress_expected_rules': vpn.routing_rules(profile, mirrors),
            'vpn_egress_expected_rule_providers': vpn.rule_providers(profile),
            'vpn_egress_expected_relay_payload': vpn.relay_provider('https://fixture.invalid/subscription')['payload'],
            'vpn_egress_expected_relay_excluded_types': vpn.RELAY_EXCLUDED_TYPES,
            'vpn_egress_expected_relay_override': vpn.relay_provider('https://fixture.invalid/subscription')['override'],
            'vpn_egress_expected_relay_exclude_filter': vpn.relay_provider('https://fixture.invalid/subscription')['exclude-filter'],
            'vpn_egress_expected_relay_group': vpn.relay_group(),
            'vpn_egress_expected_ordered_provider': vpn.ordered_provider(),
            'vpn_egress_expected_relay_health_check': vpn.relay_health_check()}


def creation_config(box, topology, profile):
    """The public personalization request used for creation and reconstruction."""
    zone = topology['zones']['dmz']
    ipv6 = vpn.gateway_ipv6(topology)
    return {'kind': 'klokast.infrastructure-config.v1', 'box': box, 'role': 'vpn-egress',
            'bridge': zone['bridge'], 'address': topology['vpn_egress']['ipv4_address'] + '/' + str(zone['router_ipv4_prefix']),
            'gateway': zone['router_ipv4_address'],
            'address6': ipv6['gateway6'] + '/' + ipv6['router6'].split('/')[1],
            'gateway6': ipv6['router6'].split('/')[0], 'routing_profile': profile,
            'bootstrap_dns': profile['bootstrap-dns'],
            'agent_uid': 1004, 'agent_gid': 1004}


def domain_list(profile, *, offline=False):
    """Return the last validated copy of the selected domain list; download it unless offline."""
    url = routing_profile.validate(profile)['domain-list-url']
    if url is None:
        return None
    path = CACHE / ('domain-list-' + hashlib.sha256(url.encode()).hexdigest() + '.yaml')  # SHA-256 label
    if offline:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError('no validated copy of the selected domain list in ' + str(path) + '; ' + OFFLINE_HINT)
        try:
            validate_domain_list(path.read_bytes())
        except (ValueError, yaml.YAMLError) as error:
            raise RuntimeError('the domain list copy ' + str(path) + ' is invalid (' + str(error) + '); ' + OFFLINE_HINT) from None
        return path
    # download() keeps the curl error; the list URL is public.
    data = download(url, 4 * 1024 * 1024, public_redirects=True)
    try:
        validate_domain_list(data)
    except (ValueError, yaml.YAMLError) as error:
        mark = getattr(error, 'problem_mark', None)
        reason = ('line %d, column %d: %s' % (mark.line + 1, mark.column + 1, error.problem)
                  if mark is not None else str(error))
        raise RuntimeError('the VPN domain list from ' + url + ' is invalid: it must be a nonempty '
                           'domain-only YAML list (' + reason + ')') from None
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_artifact(path, data)
    return path


MIRROR_HOSTS = CACHE / 'alpine-mirror-hosts.json'
HOST = re.compile(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+')


def mirror_hosts(profile, *, offline=False):
    """Return the official Alpine mirror hosts that the gateway sends through the VPN.

    Only a domain list selects the VPN, so without one the result is empty.
    Online, the hosts come from the official mirror list; a replacement and
    the read-only actions use the last validated copy.
    """
    if routing_profile.validate(profile)['domain-list-url'] is None:
        return ()
    if offline:
        if MIRROR_HOSTS.is_symlink() or not MIRROR_HOSTS.is_file():
            raise RuntimeError('no validated copy of the Alpine mirror hosts in ' + str(MIRROR_HOSTS) + '; ' + OFFLINE_HINT)
        try:
            return validate_mirror_hosts(json.loads(MIRROR_HOSTS.read_text()))
        except ValueError as error:
            raise RuntimeError('the Alpine mirror host copy ' + str(MIRROR_HOSTS) + ' is invalid (' + str(error) +
                               '); ' + OFFLINE_HINT) from None
    import alpine_mirrors
    hosts = validate_mirror_hosts(sorted({urlsplit(url).hostname for url in alpine_mirrors.catalog()}))
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_artifact(MIRROR_HOSTS, (json.dumps(list(hosts)) + '\n').encode())
    return hosts


def validate_mirror_hosts(value):
    if (not isinstance(value, list) or not 2 <= len(value) <= 512 or value != sorted(set(value)) or
            any(not isinstance(host, str) or len(host) > 253 or not HOST.fullmatch(host) for host in value)):
        raise ValueError('it must be a sorted list of 2 to 512 distinct host names')
    return tuple(value)


def validate_domain_list(data):
    import re
    if len(data) > 4 * 1024 * 1024:
        raise ValueError('domain list exceeds its size limit')
    value = yaml.safe_load(data)
    if not isinstance(value, dict) or set(value) != {'payload'} or not isinstance(value['payload'], list) or not value['payload']:
        raise ValueError('domain list requires a nonempty payload')
    for item in value['payload']:
        if not isinstance(item, str) or len(item) > 255 or not re.fullmatch(r'(?:\+\.|\*\.|\.)?[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*', item):
            raise ValueError('domain provider contains an unsupported domain entry')
    return value


def prepare_configuration(box, config, topology, profile, *, offline=False, mirrors=None):
    try:
        private, binary = private_config(config['vpn_egress'].get('subscription_ref', 'openclaw-vpn'), offline=offline)
    except yaml.YAMLError as error:
        raise RuntimeError('private VPN inputs are invalid: ' + yaml_problem(error)) from None
    if mirrors is None:
        mirrors = mirror_hosts(profile, offline=offline)
    values = variables(box, config, topology, profile, mirrors)
    values.update(vpn_egress_binary=str(binary), vpn_egress_config=vpn.render_config(
        private['subscription_url'], topology['vpn_egress']['ipv4_address'],
        [values['vpn_egress_router_address']], private['controller']['secret'], profile=profile, mirrors=mirrors))
    values['vpn_egress_record'] = vpn.record_bytes(private['subscription_url'], private['controller']['secret']).decode()
    seed = subscription_seed(private, binary, offline=offline)
    values.update(vpn_egress_subscription_seed=str(seed),
                  vpn_egress_subscription_mtime=datetime.fromtimestamp(seed.stat().st_mtime, timezone.utc).strftime('%Y%m%d%H%M.%S'))
    selected = domain_list(profile, offline=offline)
    if selected:
        values['vpn_egress_domain_list'] = str(selected)
        values['vpn_egress_domain_path'] = next(iter(routing_profile.providers(profile).values()))['path'].removeprefix('./')
    return values


def replacement_service(values, *, repo):
    """The public inputs that make a new gateway root complete before its first boot.

    The record values stay out: the finalizer reads them on the data LV of the
    gateway and proves the result with the checksum of the full configuration.
    See doc/vpn-egress.md#gateway-replacement.
    """
    import jinja2
    import shlex
    roles = Path(repo) / 'ansible/roles'
    role = roles / 'vpn-egress-runtime'
    # The settings of the Ansible template module; its quote filter is shlex.quote.
    environment = jinja2.Environment(trim_blocks=True, keep_trailing_newline=True, undefined=jinja2.StrictUndefined)
    environment.filters['quote'] = shlex.quote
    # The variables of the runtime role and of its vm-dns role, which does not preserve an old bootstrap.
    context = dict(values, platform_vpn_egress={'ipv4_address': values['vpn_egress_dns_address']},
                   vpn_egress_user={'uid': values['vpn_egress_uid']},
                   vm_dns_installed_bootstrap=values['vpn_egress_bootstrap_dns'],
                   vm_dns_effective_resolvers=values['vpn_egress_bootstrap_dns'])
    render = lambda path: environment.from_string((roles / path).read_text()).render(**context)
    config = values['vpn_egress_config']
    return {'config': json.dumps(vpn.public_config(config), ensure_ascii=False),
            'config_sha512': vpn.config_digest(config),
            'mihomo_sha512': hashlib.sha512(Path(values['vpn_egress_binary']).read_bytes()).hexdigest(),
            'files': {'etc/init.d/vpn-egress': render('vpn-egress-runtime/templates/mihomo.openrc.j2'),
                      'etc/nftables.nft': render('vpn-egress-runtime/templates/nftables.nft.j2'),
                      'etc/klokast/dns-filter.nft': render('vm-dns/templates/dns-filter.nft.j2'),
                      'etc/network/if-up.d/10-klokast-dns': render('vm-dns/templates/dns-hook.sh.j2'),
                      'usr/local/bin/vpn-egress-relays': (role / 'files/vpn-egress-relays').read_text()}}


def ordered(values):
    """Return the values with the rendered order of the DNS policy.

    Frozen operation inputs sort the keys of a mapping, but Mihomo reads
    nameserver-policy in order: the subscription host first, then the pairs
    of vpn_egress_expected_dns.
    """
    config = values['vpn_egress_config']
    policy = config['dns']['nameserver-policy']
    host = urlsplit(config['proxy-providers']['relays']['url']).hostname
    order = {host: policy[host], **{key: policy[key] for key, _ in values['vpn_egress_expected_dns']['nameserver-policy']}}
    if order != policy:
        raise RuntimeError('the gateway DNS policy differs from the Platform split')
    return dict(values, vpn_egress_config=dict(config, dns=dict(config['dns'], **{'nameserver-policy': order})))


def configure(box, values, *, repo, inventory=None):
    return ansible('69-vpn-egress-runtime.yml', box+'-vpn-egress', ordered(values), repo=repo, inventory=inventory)


def freeze_creation(box, image, values, view, public, *, repo):
    import ops_replacement_inputs as inputs
    import vm_service_updates as updates
    meta={'box':box,'role':'vpn-egress','image':image,
          'engine_commit':inputs.revision(repo,True),'instance_commit':inputs.revision(inputs.INSTANCE,True)}
    variables={'service_configuration':meta,'service_image':image,'vpn_runtime':values,
               'vpn_network':view,'infrastructure_config':public}
    work,checksum=inputs.freeze(repo,variables,configuration_key='service_configuration',root=updates.ROOT)
    return work,dict(public,vpn_inputs={'input_snapshot':meta['input_snapshot'],'inputs_sha512':checksum})


def recover_creation(public, *, image=None, source=None):
    # SOURCE: see ops_replacement_inputs.recover.
    import ops_replacement_inputs as inputs
    import vm_service_updates as updates
    import re
    pointer=public.get('vpn_inputs',{})
    token=pointer.get('input_snapshot','');checksum=pointer.get('inputs_sha512','')
    if set(pointer)!={'input_snapshot','inputs_sha512'} or not re.fullmatch('[0-9a-f]{24}',token) or not re.fullmatch('[0-9a-f]{128}',checksum):
        raise RuntimeError('VPN creation has no verified frozen input assignment')
    work=updates.ROOT/token
    if work.is_symlink() or not work.is_dir() or work.stat().st_mode & 0o077:
        raise RuntimeError('VPN creation snapshot is absent or not private')
    manifest=json.loads((work/'manifest.json').read_text())
    if inputs.checksum(manifest)!=checksum:
        raise RuntimeError('VPN creation manifest checksum differs from its protected assignment')
    variables=manifest['variables']
    if image is not None and variables['service_image'] != image:
        raise RuntimeError('VPN creation image differs from its protected assignment')
    if variables['infrastructure_config']!={k:v for k,v in public.items() if k!='vpn_inputs'}:
        raise RuntimeError('VPN creation configuration differs from its frozen inputs')
    record={'requested_configuration':variables['service_configuration'],'image':variables['service_image'],'inputs_sha512':checksum}
    return inputs.recover(record,configuration_key='service_configuration',image_key='service_image',root=updates.ROOT,source=source)


def create_frozen(box, work, public):
    import sys
    result=subprocess.run([sys.executable,'-I',str(work/'public/ansible/bin/vm-vpn-create-resume')],
        input=json.dumps({'box':box,'configuration':public}),text=True,capture_output=True,cwd=work/'public',timeout=10800)
    with (work/'creation.log').open('a') as log:
        os.chmod(log.name,0o600);log.write(result.stdout);log.write(result.stderr)
    if result.returncode:
        raise RuntimeError('frozen VPN creation failed; inspect '+str(work/'creation.log')+
                           '; resume with: ansible/bin/platform-vpn-egress deploy --box '+box)
    return json.loads(result.stdout.strip().splitlines()[-1])


def require_network_authority(view):
    import platform_source
    current=platform_source.snapshot()['rendered']['projection']['registry']
    if current!=view['registry']:
        raise RuntimeError('Instance network declarations changed; inspect the frozen operation before applying its network inputs')


def finish_creation(box, work, variables, public):
    import platform_source
    import platform_resource_model as model
    declaration=platform_source.snapshot()['instance']['boxes'].get(box,{})
    if not declaration.get('vpn-egress'):
        raise RuntimeError('VPN creation target is no longer declared')
    values=variables['vpn_runtime'];repo=work/'public';inventory=work/'inventory/hosts.json'
    view=variables['vpn_network']
    require_network_authority(view)
    # The gateway needs its router flows for the enrollment boot.
    network(box,view,repo=repo,inventory=inventory)
    selected=dict(values,infrastructure_role='vpn-egress',infrastructure_box=box,
                  infrastructure_image=variables['service_image'],infrastructure_config=public)
    ansible('69-vpn-egress-provision.yml',box,selected,repo=repo,inventory=inventory)
    configure(box,values,repo=repo,inventory=inventory)
    require_network_authority(view)
    network(box,view,repo=repo,inventory=inventory)
    ansible('69-vpn-egress-verify.yml',box,values,repo=repo,inventory=inventory)
    return {'state':'converged','box':box,'declared':True}


def configuration_signature(box, config, topology, *, repo):
    """Read desired input fingerprints without downloads or convergence."""
    from platform_updates import digest
    reference=config['vpn_egress'].get('subscription_ref','openclaw-vpn')
    if not vpn.valid_subscription_ref(reference):raise RuntimeError('invalid VPN subscription secret reference')
    private=PRIVATE.with_name(reference+'.yml')
    def protected_hash(path):
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:return None
        return hashlib.sha512(path.read_bytes()).hexdigest()
    files=('ansible/lib/platform_vpn_egress.py','ansible/lib/routing_profile.py','ansible/lib/vpn_egress_provisioning.py',
           'ansible/roles/vpn-egress-runtime/tasks/main.yml','ansible/roles/vpn-egress-runtime/templates/mihomo.openrc.j2',
           'ansible/roles/vpn-egress-runtime/files/vpn-egress-relays',
           'ansible/roles/vpn-egress-runtime/templates/nftables.nft.j2','ansible/roles/vm-dns/tasks/main.yml',
           'ansible/roles/vm-dns/templates/dns-hook.sh.j2','ansible/roles/vm-dns/templates/dns-filter.nft.j2')
    return digest({'profile':config['routing_profile'],
        'allocation':topology['vpn_egress'],'reference':reference,
        'private_record':protected_hash(private),
        'recipe':{name:hashlib.sha512((repo/name).read_bytes()).hexdigest() for name in files}})
