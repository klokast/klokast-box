"""Router include selection from the resource compiler output."""
import re

from platform_updates import UpdateError

HASH = re.compile(r'[0-9a-f]{128}')


def match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def rendered_includes(compiled, box):
    """Select reconstructable files from compiler output, never a running router."""
    if (not isinstance(compiled, dict) or compiled.get('compiler') != 'platform-resources' or
            not match(HASH, compiled.get('registry_sha512')) or
            not isinstance(compiled.get('box_configs'), dict) or box not in compiled['box_configs'] or
            not isinstance(compiled.get('app_resource_effective_files'), list)):
        raise UpdateError('router include inspection requires complete current resource compiler output')
    files = {
        '/etc/klokast/app-resources/router-forward.nft':
            '# Legacy aggregate include retired by keyed platform-resources.\n',
        '/etc/klokast/app-resources/router-forward.d/000-empty.nft':
            '# Empty placeholder so nft include globs always match.\n',
    }
    for row in compiled['app_resource_effective_files']:
        if not isinstance(row, dict):
            raise UpdateError('resource compiler has an invalid effective file')
        if row.get('node') != box or row.get('host_role') != 'router':
            continue
        name, content = row.get('filename'), row.get('content')
        if (row.get('kind') != 'router-forward' or not isinstance(name, str) or
                not re.fullmatch(r'[a-zA-Z0-9_-]+\.nft', name) or
                not isinstance(content, str) or not 0 < len(content.encode()) <= 128 * 1024):
            raise UpdateError('resource compiler has an unsupported router include')
        path = '/etc/klokast/app-resources/router-forward.d/' + name
        if path in files:
            raise UpdateError('resource compiler has duplicate router includes')
        files[path] = content
    from platform_lan_print import router_files
    files.update({'/' + k: v for k, v in router_files(compiled, box).items()})
    from platform_resource_compiler import router_managed_dhcp_hosts
    hosts = [h for h in router_managed_dhcp_hosts(compiled) if h['node'] == box and h.get('app')]
    for app in sorted({h['app'] for h in hosts}):
        # Same bytes as roles/app-resources/templates/managed-dhcp-hosts.conf.j2, so a
        # later apply does not rewrite the file of a replaced router.
        files['/etc/dnsmasq.d/klokast-' + app + '-devices.conf'] = (
            '# Managed by Platform app-resources from Instance. Do not edit.\n' + ''.join(
                'dhcp-host=' + h['mac'] + ',' + h['address'] + ',' + h['name'] + '\n'
                for h in hosts if h['app'] == app))
    if len(files) > 1024 or sum(len(content.encode()) for content in files.values()) > 512 * 1024:
        raise UpdateError('compiled router includes exceed the bounded personalization contract')
    return files
