"""Compile application guests and managed devices from validated declarations."""
import hashlib
import ipaddress
import re

import platform_resource_model as model


def selected_managed_iot_devices(app_name, manifest, entry, boxes, topology, box_configs=None):
    devices_config = model.registry_managed_devices(entry)
    devices = []
    for resource in model.managed_iot_device_resources(manifest):
        resource_id = resource["id"]
        zone_name, zone = model.resolve_zone(
            resource.get("zone"),
            f"{app_name}.{resource_id}.zone",
            topology,
        )
        by_box = devices_config.get(resource_id) or {}
        if not isinstance(by_box, dict):
            model.die(f"apps.{app_name}.devices.{resource_id} must be a mapping by box")
        for box in boxes:
            if not model.resource_access_allowed(resource, model.box_config_for(box_configs, box)):
                continue
            config = by_box.get(box) or {}
            if not isinstance(config, dict):
                model.die(f"apps.{app_name}.devices.{resource_id}.{box} must be a mapping")
            mac = config.get("mac")
            if not mac:
                model.die(f"apps.{app_name}.devices.{resource_id}.{box}.mac is required")
            model.validate_mac(mac, f"apps.{app_name}.devices.{resource_id}.{box}.mac")
            ipv4_address = config.get("ipv4_address")
            model.validate_ip_in_cidr(
                ipv4_address,
                zone["cidr"],
                f"apps.{app_name}.devices.{resource_id}.{box}.ipv4_address",
            )
            hostname = (
                config.get("hostname")
                or resource.get("hostname_default")
                or f"{box}-{resource.get('hostname_suffix', resource_id)}"
            )
            model.validate_hostname(hostname, f"apps.{app_name}.devices.{resource_id}.{box}.hostname")
            # A LAN device has no Tailnet identity unless its in-tree manifest declares one.
            tag = config.get("tailnet_tag") or resource.get("management_tag_default") or ""
            if tag:
                model.validate_app_tailnet_tag(tag, f"apps.{app_name}.devices.{resource_id}.{box}.tailnet_tag")
            devices.append(
                {
                    "schema_version": 1,
                    "app": app_name,
                    "resource": resource_id,
                    "node": box,
                    "zone": zone_name,
                    "role": zone["role"],
                    "hostname": hostname,
                    "mac": mac.lower(),
                    "ipv4_address": ipv4_address,
                    "tailnet_tag": tag,
                }
            )
    return devices


def app_vm_lv_fragment(value):
    return re.sub(r"[^a-z0-9_]+", "_", value.replace("-", "_")).strip("_")


def compile_alpine_app_vm_guest_spec(app_name, box, resource, config, zone, runtime_state="running", image=None, data=None):
    resource_id = resource["id"]
    guest_name = resource.get("hostname_suffix") or resource_id
    model.validate_id(guest_name, f"{app_name}.{resource_id}.guest_name")
    hostname = config["hostname"]
    vm_ip = config["vm_ipv4_address"]
    lv_name = f"lv_{app_vm_lv_fragment(app_name)}_{app_vm_lv_fragment(guest_name)}"
    digest = hashlib.sha1(f"{box}:{app_name}:{resource_id}".encode("utf-8")).hexdigest()
    mac = f"00:16:3e:{digest[0:2]}:{digest[2:4]}:{digest[4:6]}"
    network_interfaces = (
        "auto lo\n"
        "iface lo inet loopback\n\n"
        f"auto {zone['vm_interface']}\n"
        f"iface {zone['vm_interface']} inet static\n"
        f"    address {vm_ip}/{zone['router_ipv4_prefix']}\n"
        f"    gateway {zone['router_ipv4_address']}\n"
        f"iface {zone['vm_interface']} inet6 static\n"
        f"    address {config['vm_ipv6_address']}/{zone['ipv6_prefix_length']}\n"
        f"    gateway {zone['router_ipv6_address']}\n"
    )
    return {
        "guest_name": guest_name,
        "guest_os": "alpine",
        "container_runtime": "none",
        "stage": "installed",
        "config_path": f"{model.DOM0_XEN_CONFIG_DIR}/{guest_name}.cfg",
        "autostart": runtime_state == "running",
        "runtime_state": runtime_state,
        "memory_mb": int(resource.get("memory_mb", 1024)),
        "vcpus": int(resource.get("vcpus", 1)),
        "lv_size": str(resource.get("lv_size", model.IMAGE_LV_SIZE)),
        "network_interfaces": network_interfaces,
        "installed": {
            # The VM disk comes first; the data disk of a connector VM follows it.
            "required_lvs": [f"/dev/vg0/{lv_name}", *([f"/dev/vg0/{data['lv']}"] if data else [])],
            "kernel_path": f"{model.DOM0_XEN_IMAGES_PATH}/{guest_name}-kernel",
            "initramfs_path": f"{model.DOM0_XEN_IMAGES_PATH}/{guest_name}-initramfs",
            "extra": "console=hvc0 root=/dev/xvda1 ro modules=ext4",
            "required_paths": [
                f"{model.DOM0_XEN_IMAGES_PATH}/{guest_name}-kernel",
                f"{model.DOM0_XEN_IMAGES_PATH}/{guest_name}-initramfs",
            ],
            "disks": [f"phy:/dev/vg0/{lv_name},xvda,w", *([f"phy:/dev/vg0/{data['lv']},xvdb,w"] if data else [])],
        },
        "vifs": [{"bridge": zone["bridge"], "mac": mac}],
        "hostname": hostname,
        "vm_interface": zone["vm_interface"],
    }


def selected_app_vms(app_name, manifest, entry, boxes, topology, box_configs=None):
    if not bool(entry.get("enabled")):
        return []
    resources = model.app_vm_resources(manifest)
    if not resources:
        return []
    images = {resource["id"]: model.app_vm_image(app_name, entry, resource) for resource in resources}
    features = model.feature_values(manifest, entry) if "source" in entry else {}
    data_disks = {resource["id"]: model.app_vm_data_disk(app_name, manifest, resource, images[resource["id"]], features)
                  for resource in resources}
    if None in images.values():
        # The Podman template clone that built in-tree app VMs is retired; a connector image builds each app VM.
        model.die(
            f"apps.{app_name}: its Alpine app VM {resources[0]['id']} is not deployable; only the image of a "
            f"connector builds an app VM. See doc/connectors.md"
        )

    registry = model.registry_app_vms(entry)
    runtime_state = model.app_runtime_state(app_name, entry, manifest)
    specs = []
    seen_ips = set()
    for resource in resources:
        resource_id = resource["id"]
        zone_name, zone = model.resolve_zone(
            resource.get("zone"),
            f"{app_name}.{resource_id}.zone",
            topology,
        )
        reserved_ips = {
            str(ipaddress.ip_address(zone["router_ipv4_address"])),
            *zone.get("reserved_ipv4_addresses", []),
        }
        dom0_ip = zone.get("dom0_ipv4_address")
        if dom0_ip:
            model.validate_ip(dom0_ip, f"platform_zones.{zone_name}.dom0_ipv4_address")
            reserved_ips.add(str(ipaddress.ip_address(dom0_ip)))
        by_box = registry.get(resource_id) or {}
        if not isinstance(by_box, dict):
            model.die(f"apps.{app_name}.app_vms.{resource_id} must be a mapping by box")
        for box in boxes:
            if not model.resource_access_allowed(resource, model.box_config_for(box_configs, box)):
                continue
            config = by_box.get(box) or {}
            if not isinstance(config, dict):
                model.die(f"apps.{app_name}.app_vms.{resource_id}.{box} must be a mapping")
            vm_ip = config.get("vm_ipv4_address")
            model.validate_ip_in_cidr(
                vm_ip,
                zone["cidr"],
                f"apps.{app_name}.app_vms.{resource_id}.{box}.vm_ipv4_address",
            )
            if vm_ip in reserved_ips:
                model.die(f"apps.{app_name}.app_vms.{resource_id}.{box}.vm_ipv4_address is reserved: {vm_ip}")
            # Each box has its own copy of the zones, so only one box can have a conflict.
            if (box, vm_ip) in seen_ips:
                model.die(f"apps.{app_name}.app_vms duplicate vm_ipv4_address on {box}: {vm_ip}")
            seen_ips.add((box, vm_ip))
            hostname_suffix = resource.get("hostname_suffix") or resource_id
            hostname = config.get("hostname") or f"{box}-{hostname_suffix}"
            model.validate_hostname(hostname, f"apps.{app_name}.app_vms.{resource_id}.{box}.hostname")
            if hostname == f"{box}-usr" or hostname_suffix == "usr":
                model.die(f"{app_name}.{resource_id} cannot recreate the retired shared usr VM; use a dedicated VM name")
            tailnet_tag = (
                config.get("tailnet_tag")
                or resource.get("tailnet_tag_default")
                or f"tag:{app_name}"
            )
            model.validate_app_tailnet_tag(
                tailnet_tag,
                f"apps.{app_name}.app_vms.{resource_id}.{box}.tailnet_tag",
            )
            network = model.connector_vm_network(zone, vm_ip)
            normalized_config = {
                "hostname": hostname,
                "vm_ipv4_address": vm_ip,
                **network,
            }
            guest_spec = compile_alpine_app_vm_guest_spec(
                app_name,
                box,
                resource,
                normalized_config,
                zone,
                runtime_state=runtime_state,
                image=images[resource_id],
                data=data_disks[resource_id],
            )
            specs.append(
                {
                    "node": box,
                    "app": app_name,
                    "resource": resource_id,
                    "user_slug": resource_id,
                    "tailscale_login": "",
                    "site_role": "active",
                    "runtime_state": runtime_state,
                    "inventory_hostname": hostname,
                    "node_domain_role": zone["role"],
                    "node_hostname": hostname,
                    "box_scoped_hostname": hostname,
                    "tailnet_hostname": hostname,
                    "tailnet_tag": tailnet_tag,
                    "advertised_tags": [tailnet_tag],
                    "zone": zone_name,
                    "vm_ipv4_address": vm_ip,
                    **network,
                    "vm_interface": zone["vm_interface"],
                    "router_ipv4_address": zone["router_ipv4_address"],
                    "router_ipv4_prefix": zone["router_ipv4_prefix"],
                    "guest_spec": guest_spec,
                    "user": {
                        "slug": resource_id,
                        "tailscale_login": "",
                        "system_user": "",
                        "vm_ipv4_address": vm_ip,
                    },
                    # The Tailnet policy and the image build read these two facts of a connector VM.
                    "image": images[resource_id], "exit_node": False,
                    **({"data": data_disks[resource_id]} if data_disks[resource_id] else {}),
                    # The parameters of a connector reach its VMs (doc/connectors.md#parameters).
                    **({"features": features} if features and images[resource_id] is not None else {}),
                }
            )
    return specs


def app_vm_sources_for_box(app_vm_specs, box):
    return [
        {"slug": spec["resource"], "vm_ipv4_address": spec["vm_ipv4_address"]}
        for spec in app_vm_specs
        if spec["node"] == box
    ]


def compile_platform_map_app_vms(app_vm_specs):
    app_vms = []
    for spec in app_vm_specs:
        guest_spec = spec.get("guest_spec") or {}
        app_vms.append(
            {
                "node": spec["node"],
                "app": spec["app"],
                "resource": spec["resource"],
                "hostname": spec["node_hostname"],
                "tailnet_hostname": spec["tailnet_hostname"],
                "inventory_hostname": spec["inventory_hostname"],
                "guest_name": guest_spec["guest_name"],
                "user_slug": spec["user_slug"],
                "tailscale_login": spec["tailscale_login"],
                "site_role": spec["site_role"],
                "runtime_state": spec.get("runtime_state", "running"),
                "zone": spec["zone"],
                "vm_ipv4_address": spec["vm_ipv4_address"],
                "expected_tags": spec["advertised_tags"],
                "tailnet_tag": spec["tailnet_tag"],
                "memory_mb": int(guest_spec.get("memory_mb", 0)),
                "vcpus": int(guest_spec.get("vcpus", 0)),
                "autostart": bool(guest_spec.get("autostart")),
            }
        )
    return app_vms
