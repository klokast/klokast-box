"""The manifests of the exit-node and print-server connectors, as their repositories hold them.

The Platform has no in-tree exit node or print server; tests that need a real connector manifest read these copies.
"""
EXIT_COMMIT = 'b1c11b0267ed2d33894b47e629ae7705c408207b'
EXIT_MANIFEST = """# Klokast connector manifest v1. The Platform reads it as data; see doc/connectors.md in klokast/klokast-box.
schema_version: 1
app: exit-node
risk_class: tailnet_web_exit
default_isolation: dedicated_disposable_alpine_vm
placement_mode: multi_box
resources:
  compute:
    - id: exit
      type: app_vm
      zone: dmz
      privilege: kernel_forwarding_only
      lifecycle: disposable
      isolation: dedicated_pvh_vm
      hostname_suffix: exit
      guest_os: alpine
      container_runtime: none
      memory_mb: 512
      vcpus: 2
      lv_size: 4G
      rationale: Disposable web exit for Tailnet members; no login, data or package manager.
      image:
        packages: [nftables]
        files:
          - {source: vm/exit-node.openrc, target: /etc/init.d/exit-node, mode: "0755"}
          - {source: vm/exit-start, target: /usr/local/libexec/exit-start, mode: "0755"}
          - {source: vm/exit.nft, target: /etc/exit-node.nft, mode: "0644"}
        service: exit-node
  network:
    - id: exit-egress
      type: wan_egress
      required: true
      from_zone: dmz
      tcp_ports: [80, 443]
      udp_ports: [443, 3478, 41641]
      rationale: >-
        Forwarded client web traffic (HTTP, HTTPS, QUIC) and Tailscale control,
        relay and peer transport. The Platform restricts it to public destinations.
    - id: exit-approval
      type: tailnet_exit_node
      required: true
      tailnet: exit-route
      rationale: Tailnet members select this VM as their exit node.
  tailnet:
    - id: exit-route
      required: true
      hostname_pattern: "{box}-exit"
"""


# github.com/klokast/klokast-print at b47473cc.
PRINT_COMMIT = 'b47473cc4cb7fe84e5d0273adff238dd9fdda484'
PRINT_MANIFEST = """# Klokast connector manifest v1. The Platform reads it as data; see doc/connectors.md in klokast/klokast-box.
schema_version: 1
app: print-server
risk_class: private_local_printing
default_isolation: dedicated_disposable_alpine_vm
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
      privilege: native_cups_service
      lifecycle: disposable
      isolation: dedicated_pvh_vm
      hostname_suffix: print
      guest_os: alpine
      container_runtime: none
      memory_mb: 2048
      vcpus: 2
      lv_size: 4G
      rationale: Disposable native print server; no login, stored data or package manager.
      image:
        packages: [cups, cups-filters, nftables]
        files:
          - {source: vm/print.openrc, target: /etc/init.d/print, mode: "0755"}
          - {source: vm/print-start, target: /usr/local/libexec/print-start, mode: "0755"}
          - {source: vm/print.nft, target: /etc/print.nft, mode: "0644"}
          - {source: vm/cupsd.conf, target: /usr/local/share/print/cupsd.conf, mode: "0644"}
          - {source: vm/epson.ppd, target: /usr/local/share/print/epson.ppd, mode: "0644"}
        service: print
    - id: printer
      type: managed_iot_device
      zone: iot
      privilege: external_low_trust
      lifecycle: steady
      hostname_suffix: iot-printer
      rationale: >-
        Reserves the Ethernet printer on the router-controlled IoT segment.
  network:
    - id: print-transport
      type: wan_egress
      required: true
      from_zone: bak
      tcp_ports: [443]
      udp_ports: [3478, 41641]
      rationale: Tailscale control, relay and peer transport of the print VM.
    - id: lan-printing
      type: rg_lan_ipp
      requires_capability: rg-lan
      required: false
      enabled_by_default: false
      queue: epson
      service_name: Epson XP-55
      model: Epson XP-55 Series
      formats: [application/pdf, image/urf]
      urf: V1.4,CP1,W8,PQ3-4-5,SRGB24,RS360,DM1,FN3
      rationale: The box router announces the queue to the home LAN and forwards IPP to the VM.
    - id: printer-ipp
      type: zone_to_device_tcp
      required: true
      from_zone: bak
      device: printer
      ports: [631]
      rationale: Only the print VM sends IPP jobs to the printer.
  tailnet:
    - id: print-ingress
      required: true
      hostname_pattern: "{box}-print"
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
