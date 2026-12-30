"""The manifests of the exit-node and print-server connectors, as their repositories hold them.

The Platform has no in-tree exit node or print server; tests that need a real connector manifest read these copies.
"""
EXIT_COMMIT = '7993ee07168875902d55278ccad350c21ae4463e'
EXIT_MANIFEST = """# Klokast connector manifest v1. The Platform reads it as data; see doc/connectors.md in klokast/klokast-box.
schema_version: 1
app: exit-node
placement_mode: multi_box
resources:
  compute:
    - id: exit
      type: app_vm
      zone: dmz
      memory_mb: 512
      vcpus: 2
      rationale: Disposable web exit for Tailnet members; no login, data or package manager.
      image:
        packages: [nftables]
        files:
          - {source: vm/exit-node.openrc, target: /etc/init.d/exit-node, mode: "0755"}
          - {source: vm/exit-start, target: /usr/local/libexec/exit-node/start, mode: "0755"}
          - {source: vm/operation, target: /usr/local/libexec/exit-node/operation, mode: "0755"}
          - {source: vm/exit.nft, target: /etc/exit-node.nft, mode: "0644"}
        service: exit-node
        operations:
          - {id: health, input: none, rationale: Show if the VM forwards traffic and reaches the Internet.}
        operation_program: {path: /usr/local/libexec/exit-node/operation, user: nobody}
  network:
    - id: exit-egress
      type: wan_egress
      tcp_ports: [80, 443]
      udp_ports: [443]
      rationale: >-
        The web traffic of the clients (HTTP, HTTPS, QUIC). The Platform
        restricts it to public destinations.
    - id: exit-approval
      type: tailnet_exit_node
      tailnet: exit-route
      rationale: Tailnet members select this VM as their exit node.
  tailnet:
    - id: exit-route
"""


# github.com/klokast/klokast-print at e1aa99d8.
PRINT_COMMIT = 'e1aa99d819d95b5d18b549e563c39afc282c2790'
PRINT_MANIFEST = """# Klokast connector manifest v1. The Platform reads it as data; see doc/connectors.md in klokast/klokast-box.
schema_version: 1
app: print-server
placement_mode: multi_box
features:
  - id: lan-printing
    type: boolean
    resource_bindings:
      "true": [lan-printing]
resources:
  compute:
    - id: cups
      type: app_vm
      zone: bak
      hostname_suffix: print
      memory_mb: 2048
      vcpus: 2
      rationale: Disposable native print server; no login, stored data or package manager.
      image:
        packages: [cups, cups-filters]
        files:
          - {source: vm/print.openrc, target: /etc/init.d/print, mode: "0755"}
          - {source: vm/print-start, target: /usr/local/libexec/print-start, mode: "0755"}
          - {source: vm/cupsd.conf, target: /usr/local/share/print/cupsd.conf, mode: "0644"}
          - {source: vm/epson.ppd, target: /usr/local/share/print/epson.ppd, mode: "0644"}
          - {source: vm/operation, target: /usr/local/libexec/print/operation, mode: "0755"}
        service: print
        operations:
          - {id: health, input: none, rationale: Show the state of the queue and the number of its jobs.}
        operation_program: {path: /usr/local/libexec/print/operation, user: nobody}
    - id: printer
      type: managed_iot_device
      zone: iot
      hostname_suffix: iot-printer
      rationale: >-
        Reserves the Ethernet printer on the router-controlled IoT segment.
  network:
    - id: lan-printing
      type: rg_lan_ipp
      requires_capability: rg-lan
      queue: epson
      service_name: Epson XP-55
      model: Epson XP-55 Series
      formats: [application/pdf, image/urf]
      urf: V1.4,CP1,W8,PQ3-4-5,SRGB24,RS360,DM1,FN3
      rationale: The box router announces the queue to the home LAN and forwards IPP to the VM.
    - id: printer-ipp
      type: zone_to_device_tcp
      device: printer
      ports: [631]
      rationale: Only the print VM sends IPP jobs to the printer.
  tailnet:
    - id: print-ingress
      grants:
        - src: group:family
          ports: [631]
"""
MANIFESTS = {'exit-node': EXIT_MANIFEST, 'print-server': PRINT_MANIFEST}


def source(app):
    """The Instance source of APP at its fixture commit, which the registry projection keeps."""
    name, commit = {'exit-node': ('klokast-exit', EXIT_COMMIT), 'print-server': ('klokast-print', PRINT_COMMIT)}[app]
    return {'repository': 'https://github.com/klokast/' + name, 'commit': commit}


def copy_text(app, source):
    """A stand-in for connector_source.copy_text: the fixture manifest of APP."""
    return MANIFESTS[app]
