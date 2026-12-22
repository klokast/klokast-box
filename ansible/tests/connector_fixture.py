"""The manifest of the exit-node connector, github.com/klokast/klokast-exit at b1c11b02.

The Platform no longer has an in-tree exit node; tests that need a real connector manifest read this copy.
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
