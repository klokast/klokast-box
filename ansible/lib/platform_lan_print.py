"""Platform-owned RG LAN print ingress; no app-supplied router code or ports."""
import ipaddress

INPUT = 'etc/klokast/app-resources/lan-print-input.nft'
NAT = 'etc/klokast/app-resources/lan-print-nat.nft'
CONFIG = 'etc/avahi/avahi-daemon.conf'
SERVICE = 'etc/avahi/services/klokast-printer.service'


def compile_service(box, config, topology, appliance, resource):
    """The LAN print service of APPLIANCE, the one VM of an application; RESOURCE is its rg_lan_ipp entry."""
    subnet = ipaddress.ip_network(config.get('rg_lan', {}).get('ipv4_cidr', ''))
    if subnet.version != 4 or not subnet.is_private or not 16 <= subnet.prefixlen <= 30:
        raise ValueError('LAN printing requires a declared private RG LAN IPv4 subnet')
    for zone in [*topology['zones'].values(), *topology.get('control_zones', {}).values()]:
        if subnet.overlaps(ipaddress.ip_network(zone['cidr'])):
            raise ValueError('RG LAN subnet overlaps a Platform workload zone')
    backend = topology['zones']['bak']
    if appliance['zone'] != 'bak':
        raise ValueError('LAN printing requires the VM of the application in the backend zone')
    app = appliance['app']
    address = appliance['vm_ipv4_address']
    interface = topology['realms']['wan']['router_interface']
    service = dict(node=box, app=app, hostname=appliance['node_hostname'], queue=resource['queue'],
                   name=resource['service_name'], model=resource['model'], formats=resource['formats'], urf=resource['urf'],
                   subnet=str(subnet), interface=interface, backend=address, port=631)
    common = dict(node=box, app=app, resource=resource['id'], source=str(subnet),
                  destination=address, ports=[631], comment=app + '-' + resource['id'])
    router = dict(common, in_interface=interface, out_interface=backend['router_interface'])
    vm = dict(common, target_role=backend['role'], interface=backend['vm_interface'])
    return service, router, vm


def router_files(compiled, box):
    services = [s for s in compiled.get('lan_print_services', []) if s['node'] == box]
    if len(services) > 1:
        raise ValueError('only one LAN print service per box is supported')
    files = {INPUT: '# LAN print discovery disabled.\n', NAT: '# LAN print forwarding disabled.\n'}
    if not services:
        return files
    s = services[0]
    files[INPUT] = (f'iifname "{s["interface"]}" ip saddr {s["subnet"]} '
                    'udp dport 5353 ip ttl 255 accept comment "klokast-lan-print-mdns"\n')
    files[NAT] = ('chain lan_print_prerouting {\n'
                  ' type nat hook prerouting priority dstnat; policy accept;\n'
                  f' iifname "{s["interface"]}" ip saddr {s["subnet"]} fib daddr type local '
                  f'tcp dport 631 dnat to {s["backend"]}:{s["port"]} comment "klokast-lan-print-ipp"\n'
                  '}\n')
    files[CONFIG] = f'''[server]
host-name={s['hostname']}
use-ipv4=yes
use-ipv6=no
allow-interfaces={s['interface']}
enable-dbus=no
allow-point-to-point=no
[publish]
publish-addresses=yes
publish-hinfo=no
publish-workstation=no
publish-domain=no
[wide-area]
enable-wide-area=no
[reflector]
enable-reflector=no
'''
    # The application gives the formats and URF capabilities that its queue reports over IPP.
    # _cups makes macOS choose legacy shared drivers.
    files[SERVICE] = f'''<?xml version="1.0" standalone="no"?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
 <name>{s['name']} ({box})</name>
 <service protocol="ipv4">
  <type>_ipp._tcp</type><subtype>_universal._sub._ipp._tcp</subtype><port>631</port>
  <txt-record>txtvers=1</txt-record><txt-record>qtotal=1</txt-record>
  <txt-record>rp=printers/{s['queue']}</txt-record><txt-record>ty={s['model']}</txt-record>
  <txt-record>pdl={','.join(s['formats'])}</txt-record>
  <txt-record>URF={s['urf']}</txt-record>
 </service>
</service-group>
'''
    return files
