"""Compile resource plans, ownership ledgers, and application grants."""
import platform_vpn_egress
import copy
import hashlib
import ipaddress
import json

import platform_resource_model as model
import platform_resource_guests as guests
import vm_lifecycle_roles as vm_roles

# A WAN grant carries public traffic only: the WAN side of the router is the household LAN.
NON_PUBLIC_DESTINATIONS = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
                           "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/4", "240.0.0.0/4")


def _router_rule(box, app_name, resource, in_interface, out_interface, source, destination,
                 protocol, ports, comment_suffix):
    return {
        "node": box,
        "app": app_name,
        "resource": resource["id"],
        "in_interface": in_interface,
        "out_interface": out_interface,
        "source": source,
        "destination": destination,
        "protocol": protocol,
        "ports": ports,
        "exclusive": bool(resource.get("exclusive", False)),
        "comment": model.resource_comment(app_name, resource["id"], comment_suffix),
    }


def _public_only(rule):
    """A compromised VM, or a client that it serves, must not reach household services."""
    rule["destination_exclusions"] = list(NON_PUBLIC_DESTINATIONS)
    return rule


def _resource_zone(app_name, resource, field, topology):
    _, zone = model.resolve_zone(resource.get(field), f"{app_name}.{resource['id']}.{field}", topology)
    return zone


def _resource_device(app_name, resource, devices, topology):
    """Return the declared device and its zone."""
    device = devices.get(resource.get("device"))
    if not device:
        model.die(f"{app_name}.{resource['id']} references unknown device {resource.get('device')}")
    _, zone = model.resolve_zone(device["zone"], f"{app_name}.{resource['id']}.device.zone", topology)
    return device, zone


def _resource_ports(app_name, resource):
    return model.validate_ports(
        resource.get("ports", [resource.get("port")]),
        f"{app_name}.{resource['id']}.ports",
    )


def _zone_sources(app_name, resource, sources):
    """Return the dedicated VM sources; a zone has no shared VM."""
    if not sources:
        model.die(f"{app_name}.{resource['id']} has no dedicated VM source; the shared zone VMs are removed")
    return sources


def _compile_wan_egress(app_name, box, resource, router_rules, topology, sources, devices):
    from_zone = _resource_zone(app_name, resource, "from_zone", topology)
    wan_interface = topology["realms"]["wan"]["router_interface"]
    sources = _zone_sources(app_name, resource, sources)
    for protocol, key in (("tcp", "tcp_ports"), ("udp", "udp_ports")):
        ports = resource.get(key, [])
        if not ports:
            continue
        for user in sources:
            suffix = f"{user['slug']}-{protocol}" if user.get("slug") else protocol
            router_rules.append(_public_only(_router_rule(
                box, app_name, resource, from_zone["router_interface"], wan_interface,
                user["vm_ipv4_address"], "", protocol,
                model.validate_port_ranges(ports, f"{app_name}.{resource['id']}.{key}"), suffix)))


def _compile_zone_to_device_tcp(app_name, box, resource, router_rules, topology, sources, devices):
    from_zone = _resource_zone(app_name, resource, "from_zone", topology)
    device, to_zone = _resource_device(app_name, resource, devices, topology)
    ports = _resource_ports(app_name, resource)
    for user in _zone_sources(app_name, resource, sources):
        suffix = f"{user['slug']}-" if user.get("slug") else ""
        router_rules.append(_router_rule(
            box, app_name, resource, from_zone["router_interface"], to_zone["router_interface"],
            user["vm_ipv4_address"], device["ipv4_address"], "tcp", ports, f"{suffix}router"))


def _compile_device_wan_egress(app_name, box, resource, router_rules, topology, sources, devices):
    device, from_zone = _resource_device(app_name, resource, devices, topology)
    wan_interface = topology["realms"]["wan"]["router_interface"]
    for protocol, key in (("tcp", "tcp_ports"), ("udp", "udp_ports")):
        ports = resource.get(key, [])
        if not ports:
            continue
        router_rules.append(_public_only(_router_rule(
            box, app_name, resource, from_zone["router_interface"], wan_interface,
            device["ipv4_address"], "", protocol,
            model.validate_ports(ports, f"{app_name}.{resource['id']}.{key}"), protocol)))


def _compile_exit_node(app_name, manifest, resource, vm_specs):
    """Mark the VM as an exit node; the Tailnet policy owns who can use it and approves its route."""
    tailnet = (manifest.get("resources") or {}).get("tailnet") or []
    if resource.get("tailnet") not in [entry.get("id") for entry in tailnet]:
        model.die(f"{app_name}.{resource['id']} references unknown Tailnet resource {resource.get('tailnet')}")
    if len(vm_specs) != 1 or "image" not in vm_specs[0]:
        model.die(f"{app_name}.{resource['id']} requires exactly one connector VM on the box")
    vm_specs[0]["exit_node"] = True


NETWORK_RESOURCE_COMPILERS = {
    "wan_egress": _compile_wan_egress,
    "zone_to_device_tcp": _compile_zone_to_device_tcp,
    "device_wan_egress": _compile_device_wan_egress,
}

# The Platform gives each connector VM its Tailnet identity, and thus also the flow of Tailscale: its
# control server and relays (TCP 443), STUN and the paths to its peers.
TAILSCALE_FLOW = {"tcp_ports": [443], "udp_ports": [3478, 41641]}
# Over IPv6 no NAT changes the port of a peer, so the router can name each one: STUN, the default port of
# Tailscale, and the router ports of ops and of the runners (doc/architecture.md#connector-ipv6).
TAILSCALE_IPV6_PORTS = [3478, "41641-41651"]
PUBLIC_IPV6 = "2000::/3"


def _compile_tailscale(app_name, box, spec, app_vms, router_rules, topology):
    """The Tailscale flow of the connector VM SPEC. APP_VMS are all VMs of the application, on each box."""
    resource = {"id": "tailscale", "from_zone": spec["zone"]}
    _compile_wan_egress(app_name, box, {**resource, **TAILSCALE_FLOW}, router_rules, topology,
                        guests.app_vm_sources_for_box([spec], box), {})
    # The VM of the same application on another box, for example for a copy of its data.
    others = sorted({vm["tailscale_port"] for vm in app_vms if vm["node"] != box})
    router_rules.append({**_router_rule(
        box, app_name, resource, _resource_zone(app_name, resource, "from_zone", topology)["router_interface"],
        topology["realms"]["wan"]["router_interface"], spec["vm_ipv6_address"], PUBLIC_IPV6, "udp",
        [*TAILSCALE_IPV6_PORTS, *others], f"{spec['resource']}-ipv6"), "source_port": spec["tailscale_port"]})


def compile_resource_for_box(
    app_name,
    box,
    resource,
    router_rules,
    topology,
    sources=None,
    devices=None,
):
    resource_id = resource["id"]
    resource_type = resource.get("type")
    devices = devices or {}
    compiler = NETWORK_RESOURCE_COMPILERS.get(resource_type)
    if compiler is None:
        model.die(f"unsupported network resource type for {app_name}.{resource_id}: {resource_type}")
    compiler(app_name, box, resource, router_rules, topology, sources, devices)


def nft_port_expr(ports):
    values = model.validate_port_ranges(ports, "nft ports")
    if len(values) == 1:
        return str(values[0])
    return "{ " + ", ".join(str(port) for port in values) + " }"


def normalized_router_rule(rule):
    normalized = {
        "kind": "router-forward",
        "node": rule["node"],
        "in_interface": rule["in_interface"],
        "out_interface": rule["out_interface"],
        "source": rule["source"],
        "destination": rule.get("destination") or "",
        "protocol": rule.get("protocol") or "tcp",
        "ports": model.validate_port_ranges(rule["ports"], f"{rule.get('comment', 'router')}.ports"),
    }
    if rule.get("destination_exclusions"):
        normalized["destination_exclusions"] = rule["destination_exclusions"]
    if rule.get("source_port"):
        normalized["source_port"] = rule["source_port"]
    return normalized


def resource_key(normalized):
    # The key names live firewall rules; it protects nothing.
    digest = hashlib.sha256(  # SHA-256 label
        json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"{normalized['kind']}-{digest[:24]}"


def rendered_rule_identity(key):
    return f"klokast-{key[:32]}"


def render_router_resource_rule(normalized, identity):
    destination = ""
    family = "ip6" if ":" in normalized["source"] else "ip"
    source_port = f"{normalized['protocol']} sport {normalized['source_port']} " if normalized.get("source_port") else ""
    if normalized.get("destination_exclusions"):
        destination = " ip daddr != { " + ", ".join(normalized["destination_exclusions"]) + " }"
    elif normalized["destination"]:
        destination = f" {family} daddr {normalized['destination']}"
    return (
        f"iifname \"{normalized['in_interface']}\" "
        f"oifname \"{normalized['out_interface']}\" "
        f"{family} saddr {normalized['source']}{destination} "
        f"{source_port}{normalized['protocol']} dport {nft_port_expr(normalized['ports'])} "
        f"accept comment \"{identity}\""
    )


def build_resource_claim(kind, rule):
    if kind != "router-forward":
        model.die(f"unsupported app-resource kind: {kind}")
    normalized = normalized_router_rule(rule)
    host_role = "router"
    key = resource_key(normalized)
    identity = rendered_rule_identity(key)
    content = render_router_resource_rule(normalized, identity) + "\n"
    return {
        "schema_version": 1,
        "kind": kind,
        "key": key,
        "app": rule["app"],
        "resource": rule["resource"],
        "node": rule["node"],
        "host_role": host_role,
        "exclusive": bool(rule.get("exclusive", False)),
        "claim_comment": rule.get("comment", ""),
        "rendered_rule_identity": identity,
        "normalized": normalized,
        "content": content,
        "content_sha512": hashlib.sha512(content.encode("utf-8")).hexdigest(),
        "approved_commit": "",
    }


def build_effective_resource_file(claims):
    first = claims[0]
    owners = sorted({claim["app"] for claim in claims})
    exclusive_owners = sorted({claim["app"] for claim in claims if claim.get("exclusive")})
    if exclusive_owners and len(owners) > 1:
        model.die(
            "exclusive platform-resource conflict for "
            f"{first['key']}: {', '.join(owners)}"
        )
    content_hashes = {claim["content_sha512"] for claim in claims}
    if len(content_hashes) != 1:
        model.die(
            "platform-resource claims normalized to the same key but render "
            f"different snippets: {first['key']}"
        )
    header = (
        "# Managed by Klokast platform-resources. Do not edit.\n"
        f"# klokast-resource-kind: {first['kind']}\n"
        f"# klokast-resource-key: {first['key']}\n"
        f"# klokast-resource-owners: {','.join(owners)}\n"
        f"# klokast-resource-rendered-identity: {first['rendered_rule_identity']}\n"
        f"# klokast-resource-exclusive: {'true' if exclusive_owners else 'false'}\n"
    )
    content = header + first["content"]
    return {
        "schema_version": 1,
        "kind": first["kind"],
        "key": first["key"],
        "filename": f"{first['key']}.nft",
        "node": first["node"],
        "host_role": first["host_role"],
        "owners": owners,
        "resources": sorted({f"{claim['app']}:{claim['resource']}" for claim in claims}),
        "exclusive": bool(exclusive_owners),
        "rendered_rule_identity": first["rendered_rule_identity"],
        "content": content,
        "content_sha512": hashlib.sha512(content.encode("utf-8")).hexdigest(),
        "claim_keys": sorted({claim["claim_comment"] for claim in claims if claim.get("claim_comment")}),
        "approved_commit": "",
    }


def build_app_resource_ledger(router_rules):
    claims = [build_resource_claim("router-forward", rule) for rule in router_rules]

    grouped = {}
    for claim in claims:
        grouped.setdefault(
            (claim["node"], claim["host_role"], claim["kind"], claim["key"]),
            [],
        ).append(claim)

    effective = [
        build_effective_resource_file(items)
        for _, items in sorted(grouped.items(), key=lambda item: item[0])
    ]
    return {
        "claims": sorted(
            claims,
            key=lambda item: (
                item["node"],
                item["host_role"],
                item["kind"],
                item["key"],
                item["app"],
                item["resource"],
            ),
        ),
        "effective_files": effective,
    }


def build_app_resource_cleanup_scope(app_name, node, reason):
    return {
        "schema_version": 1,
        "app": app_name,
        "node": node,
        "host_roles": ["router"],
        "reason": reason,
    }


def _plan_metadata(registry_path, registry_input):
    return {
        "schema_version": 1,
        "compiler": "platform-resources",
        "compiler_version": model.COMPILER_VERSION,
        "installed_air_bootstrap": (registry_input or {}).get("installed_air_bootstrap", {}),
        "installed_routing_profiles": (registry_input or {}).get("installed_routing_profiles", {}),
        "registry_path": str(registry_path) if registry_input is None else registry_input["registry_path"],
        "registry_sha512": model.sha512_file(registry_path) if registry_input is None else registry_input["registry_sha512"],
    }


def compile_airunners(registry, topology, *, installed_bootstrap=None, redirected=frozenset()):
    """Compile runner VMs and their router grants from the declared runner names.

    On a box in `redirected`, the router answers the runner's DNS, and the
    compiler makes the web grant allow only the gateway path.
    """
    runners = registry.get('airunners', [])
    if not isinstance(runners, list) or any(not isinstance(v, str) for v in runners) or len(set(runners)) != len(runners):
        model.die('airunners must be a list of unique runtime names')
    rules, guests = [], []
    for runner in runners:
        box, role = vm_roles.runner(runner) or (None, None)
        if box is None:
            model.die('airunners has a name that is not a runner: ' + runner)
        if box not in registry.get('boxes', {}):
            model.die('airunner references an unknown box: ' + box)
        allocation = topology['air']
        zone = topology['zones'][allocation['zone']]
        address = model.runner_network(topology, runner_number(registry, runner))['ipv4']
        guests.append({'node': box, 'hostname': runner, 'guest_name': role,
                       'zone': allocation['zone'], 'vm_ipv4_address': address,
                       'memory_mb': allocation['memory_mb'], 'vcpus': allocation['vcpus'],
                       'expected_tags': ['tag:airunner']})
        def add(resource, incoming, outgoing, source, destination, protocol, ports):
            rules.append({'node': box, 'app': 'platform', 'resource': resource,
                          'in_interface': incoming, 'out_interface': outgoing,
                          'source': source, 'destination': destination,
                          'protocol': protocol, 'ports': ports, 'exclusive': True,
                          'comment': 'platform-' + role + '-' + resource})
        wan = topology['realms']['wan']['router_interface']
        add('web', zone['router_interface'], wan, address, '', 'tcp', [80, 443])
        for protocol in ('tcp', 'udp') if box not in redirected else ():
            for resolver in ((installed_bootstrap or {}).get(runner) or model.bootstrap_dns(registry['boxes'][box])):
                add('dns', zone['router_interface'], wan, address, resolver, protocol, [53])
        add('tailscale', zone['router_interface'], wan, address, '', 'udp', [3478, 41641])
    return guests, rules


def _app_manifest(app_name, app_enabled, repo_root, manifest_paths, source=None):
    manifest_path = repo_root / "apps" / app_name / "platform-resources.yml"
    if source is None and not app_enabled and not manifest_path.is_file():
        return {
            "schema_version": 1,
            "app": app_name,
            "resources": {},
            "_manifest_path": f"compatibility-only://apps/{app_name}",
        }
    manifest = model.app_manifest(app_name, repo_root=repo_root, source=source)
    manifest_paths[app_name] = manifest["_manifest_path"]
    return manifest


def _compile_app_network(app_name, manifest, entry, app_enabled, app_boxes, app_box_vms,
                         app_managed_devices, box_configs, topology, plan):
    """Compile the router and VM rules of one app on each of its boxes.

    Return the IDs of the network resources that the app selected.
    """
    app_network_resource_ids = []
    for box in app_boxes:
        plan["boxes"].add(box)
        box_config = model.box_config_for(box_configs, box)
        box_app_vm_specs = [
            spec for spec in app_box_vms if spec["node"] == box
        ]
        plan["app_vm_specs"].extend(box_app_vm_specs)
        network_sources = guests.app_vm_sources_for_box(box_app_vm_specs, box)
        for spec in box_app_vm_specs:
            if spec["image"]:
                _compile_tailscale(app_name, box, spec, app_box_vms, plan["router_rules"], topology)
        network_resources = (
            model.selected_network_resources(manifest, entry, box_config) if app_enabled else []
        )
        for resource in network_resources:
            if resource["id"] not in app_network_resource_ids:
                app_network_resource_ids.append(resource["id"])
            box_devices = {
                device["resource"]: device
                for device in app_managed_devices
                if device["node"] == box
            }
            if resource["type"] == "rg_lan_ipp":
                from platform_lan_print import compile_service
                if len(box_app_vm_specs) != 1:
                    model.die(f"apps.{app_name}: LAN printing requires exactly one VM of the application on {box}")
                try:
                    service, router_rule, vm_rule = compile_service(box, box_config, topology, box_app_vm_specs[0], resource)
                except ValueError as error:
                    model.die(f"apps.{app_name}.{resource['id']} on {box}: {error}")
                plan["lan_print_services"].append(service)
                plan["router_rules"].append(router_rule)
                # Guest policy is sealed in the headless appliance image.
                continue
            if resource["type"] == "rg_lan_tcp":
                from platform_lan_print import compile_tcp
                connector_vms = [spec for spec in box_app_vm_specs if "image" in spec]
                if len(connector_vms) != 1:
                    model.die(f"apps.{app_name}: a home LAN port requires exactly one connector VM of the application on {box}")
                try:
                    service, router_rule = compile_tcp(box, box_config, topology, connector_vms[0], resource)
                except ValueError as error:
                    model.die(f"apps.{app_name}.{resource['id']} on {box}: {error}")
                plan["lan_tcp_services"].append(service)
                plan["router_rules"].append(router_rule)
                continue
            if resource["type"] == "tailnet_exit_node":
                _compile_exit_node(app_name, manifest, resource, box_app_vm_specs)
                continue
            compile_resource_for_box(
                app_name,
                box,
                resource,
                plan["router_rules"],
                topology,
                sources=network_sources,
                devices=box_devices,
            )
    return app_network_resource_ids


def _compile_app_tailnet(app_name, tailnet_candidates, app_boxes, box_configs, tailnet_resources):
    """Compile the Tailnet resources of one app and return their IDs."""
    app_tailnet_resource_ids = []
    for resource in tailnet_candidates:
        hostname_value = model.tailnet_resource_value(
            resource,
            "hostname_default",
            "hostname",
            "hostname_pattern",
        )
        tag_value = model.tailnet_resource_value(
            resource,
            "tag_default",
            "tag",
            "tag_pattern",
        )
        scope_boxes = app_boxes if "{box}" in hostname_value or "{box}" in tag_value else [""]
        for box in scope_boxes:
            if box:
                if not model.resource_access_allowed(resource, model.box_config_for(box_configs, box)):
                    continue
            elif not model.resource_access_allowed_for_any_box(resource, box_configs, app_boxes):
                continue
            hostname = model.render_tailnet_resource_value(hostname_value, box)
            tag = model.render_tailnet_resource_value(tag_value, box)
            if hostname and "{" not in hostname:
                model.validate_hostname(hostname, f"{app_name}.{resource['id']}.hostname")
            if tag and "{" not in tag:
                model.validate_app_tailnet_tag(tag, f"{app_name}.{resource['id']}.tag")
            tailnet_resources.append(
                {
                    "app": app_name,
                    "id": resource["id"],
                    "node": box,
                    "hostname": hostname,
                    "tag": tag,
                    "grants": resource.get("grants") or [],
                }
            )
            if resource["id"] not in app_tailnet_resource_ids:
                app_tailnet_resource_ids.append(resource["id"])
    return app_tailnet_resource_ids


def _compile_app(app_name, entry, *, repo_root, box_configs, topology, plan):
    """Validate and compile one registry app; return its compiled app record."""
    app_enabled = bool(entry.get("enabled"))
    manifest = _app_manifest(app_name, app_enabled, repo_root, plan["manifest_paths"], entry.get("source"))
    model.validate_manifest_resources(app_name, manifest, topology)
    model.validate_privileged_runtime(app_name, manifest, entry)
    app_boxes = model.selected_boxes(app_name, manifest, entry)
    model.validate_selected_resource_capabilities(
        app_name, manifest, entry, app_boxes, box_configs
    )
    if app_enabled:
        model.refuse_shared_vm_compute(app_name, manifest)
        model.validate_manifest_schema(app_name, manifest)
    app_box_vms = (
        guests.selected_app_vms(app_name, manifest, entry, app_boxes, topology, box_configs)
        if app_enabled
        else []
    )
    app_managed_devices = (
        guests.selected_managed_iot_devices(
            app_name,
            manifest,
            entry,
            app_boxes,
            topology,
            box_configs,
        )
        if app_enabled
        else []
    )
    tailnet_candidates = model.selected_tailnet_resources(manifest, entry) if app_enabled else []
    if "source" in entry:
        for resource in tailnet_candidates:
            for grant in resource.get("grants") or []:
                model.validate_connector_grant(app_name, resource["id"], grant)
    plan["managed_devices"].extend(app_managed_devices)

    if not app_enabled:
        for box in app_boxes:
            plan["cleanup_scopes"].append(
                build_app_resource_cleanup_scope(app_name, box, "disabled-app")
            )

    app_network_resource_ids = _compile_app_network(
        app_name, manifest, entry, app_enabled, app_boxes, app_box_vms,
        app_managed_devices, box_configs, topology, plan)
    app_tailnet_resource_ids = _compile_app_tailnet(
        app_name, tailnet_candidates, app_boxes, box_configs, plan["tailnet_resources"])
    placement = model.entry_placement(entry)
    return {
        "enabled": app_enabled,
        "runtime_state": model.app_runtime_state(app_name, entry, manifest) if app_enabled else "stopped",
        "boxes": app_boxes,
        "placement": placement,
        "resources": app_network_resource_ids,
        "tailnet_resources": app_tailnet_resource_ids,
        "isolation": entry.get("isolation", manifest.get("default_isolation", "")),
        "resource_flags": entry.get("resources") or {},
        "controls": entry.get("controls") or entry.get("ephemeral") or {},
        "app_vms": sorted({spec["resource"] for spec in app_box_vms}),
        "managed_iot_devices": sorted({device["resource"] for device in app_managed_devices}),
    }


def _lan_services(apps, requested, plan, repo_root, box_configs, topology):
    """The home LAN services of all applications, in registry order.

    The LAN files of a box router serve all its applications, so a plan for selected applications also
    builds them from the others: without them, an apply of one application would remove the LAN
    services of another one.
    """
    if not requested:
        return plan["lan_print_services"], plan["lan_tcp_services"]
    printing, tcp = [], []
    for app_name, entry in sorted(apps.items()):
        found = plan
        if app_name not in requested:
            if not isinstance(entry, dict):
                model.die(f"apps.{app_name} must be a mapping")
            found = {key: set() if isinstance(value, set) else {} if isinstance(value, dict) else []
                     for key, value in plan.items()}
            _compile_app(app_name, entry, repo_root=repo_root, box_configs=box_configs, topology=topology, plan=found)
        printing += [service for service in found["lan_print_services"] if service["app"] == app_name]
        tcp += [service for service in found["lan_tcp_services"] if service["app"] == app_name]
    return printing, tcp


def compile_registry(registry_path, app_filter, *, registry_input=None, repo_root):
    topology = model.load_topology(repo_root=repo_root)
    registry = model.load_yaml(registry_path) if registry_input is None else registry_input["registry"]
    if registry.get("schema_version") != 1:
        model.die(f"{registry_path} must use schema_version: 1")
    apps = registry.get("apps") or {}
    if not isinstance(apps, dict):
        model.die(f"{registry_path} apps must be a mapping")
    box_configs = model.registry_box_configs(registry, topology)

    try:
        vpn_guests, vpn_rules = platform_vpn_egress.compile_network(
            registry, box_configs, topology,
            installed_profiles=(registry_input or {}).get("installed_routing_profiles", {}))
    except ValueError as error:
        model.die(str(error))
    requested = set(app_filter)
    # The app compilers append to these lists in registry order.
    plan = {
        "router_rules": list(vpn_rules),
        "tailnet_resources": [],
        "app_vm_specs": [],
        "managed_devices": [],
        "lan_print_services": [],
        "lan_tcp_services": [],
        "cleanup_scopes": [],
        "boxes": {g["node"] for g in vpn_guests},
        "manifest_paths": {},
    }
    compiled_apps = {}
    redirected = sorted(vpn_egress_redirect(box_configs, registry_input, topology))
    air_guests, air_rules = compile_airunners(registry, topology,
                                           installed_bootstrap=(registry_input or {}).get("installed_air_bootstrap", {}),
                                           redirected=set(redirected))
    plan["router_rules"].extend(air_rules)
    plan["boxes"].update(guest['node'] for guest in air_guests)
    for app_name, entry in sorted(apps.items()):
        model.validate_app_id(app_name)
        if requested and app_name not in requested:
            continue
        if not isinstance(entry, dict):
            model.die(f"apps.{app_name} must be a mapping")
        compiled_apps[app_name] = _compile_app(
            app_name, entry, repo_root=repo_root, box_configs=box_configs, topology=topology, plan=plan)

    if requested:
        missing = sorted(requested - set(compiled_apps))
        if missing:
            model.die(f"registry has no app entry for: {', '.join(missing)}")

    router_rules = plan["router_rules"]
    app_vm_specs = plan["app_vm_specs"]
    guest_names = [(spec["node"], spec["guest_spec"]["guest_name"]) for spec in app_vm_specs]
    for box, name in sorted({item for item in guest_names if guest_names.count(item) > 1}):
        model.die(f"two applications declare the VM {name} on {box}")
    managed_devices = plan["managed_devices"]
    lan_print_services, lan_tcp_services = _lan_services(apps, requested, plan, repo_root, box_configs, topology)
    for rule in list(router_rules):
        if rule["node"] in redirected:
            gateway_rule = platform_vpn_egress.through_gateway(rule, topology)
            if gateway_rule:
                router_rules.append(gateway_rule)

    app_resource_ledger = build_app_resource_ledger(router_rules)
    effective_box_configs = {
        box: model.box_config_for(box_configs, box)
        for box in sorted(set(plan["boxes"]) | set(box_configs))
    }
    from platform_lan_print import router_files
    try:
        lan_print_router_files = {box: router_files({'lan_print_services': lan_print_services, 'lan_tcp_services': lan_tcp_services}, box)
                                  for box in sorted(effective_box_configs)}
    except ValueError as error:
        model.die(f"home LAN ingress: {error}")

    return {
        **_plan_metadata(registry_path, registry_input),
        "apps": compiled_apps,
        "box_configs": effective_box_configs,
        "boxes": sorted(plan["boxes"]),
        "manifest_paths": plan["manifest_paths"],
        "lan_print_services": lan_print_services,
        **({"lan_tcp_services": lan_tcp_services} if lan_tcp_services else {}),
        "lan_print_router_files": lan_print_router_files,
        "tailnet_resources": plan["tailnet_resources"],
        "app_vm_specs": app_vm_specs,
        "managed_iot_devices": sorted(
            managed_devices,
            key=lambda item: (item["node"], item["app"], item["resource"]),
        ),
        "platform_map": {
            "airunners": air_guests,
            "app_vms": guests.compile_platform_map_app_vms(app_vm_specs) + vpn_guests,
            "managed_iot_devices": sorted(
                managed_devices,
                key=lambda item: (item["node"], item["app"], item["resource"]),
            ),
        },
        "app_resource_claims": app_resource_ledger["claims"],
        "app_resource_effective_files": app_resource_ledger["effective_files"],
        "app_resource_cleanup_scopes": plan["cleanup_scopes"],
        "vpn_egress_redirect": vpn_egress_redirect(box_configs, registry_input, topology),
        "air_ipv6": air_ipv6(registry, topology),
    }


def vpn_egress_redirect(box_configs, registry_input, topology):
    """Router policy routing input of each redirected box, for every compile path.

    The router candidate and the router health check must render the same
    templates; see doc/vpn-egress.md#router-redirection.
    """
    installed = (registry_input or {}).get("installed_routing_profiles", {})
    return {box: platform_vpn_egress.router_redirect(topology)
            for box in platform_vpn_egress.redirected_boxes(box_configs, installed)}


def runner_number(registry, runner):
    """The number of a runner in its box: 1 for BOX-air, else the declared number."""
    return (registry.get('airunner_numbers') or {}).get(runner, 1)


def air_ipv6(registry, topology):
    """Router input of the runner IPv6 for each box that declares a runner.

    The runner uses IPv6 only for Tailscale UDP; see doc/architecture.md#runner-ipv6.
    """
    declared = {}
    for name in registry.get('airunners') or []:
        box, _ = vm_roles.runner(name) or (None, None)
        if box in (registry.get('boxes') or {}):
            declared.setdefault(box, []).append(model.runner_network(topology, runner_number(registry, name)))
    if not declared:
        return {}
    allocation = topology['air']
    zone = topology['zones'][allocation['zone']]
    try:
        router6 = ipaddress.IPv6Interface(zone['router_ipv6_address'] + '/' + str(zone['ipv6_prefix_length']))
    except (KeyError, TypeError, ValueError) as error:
        model.die('the runner IPv6 allocation is invalid: ' + str(error))
    for value in (value for rows in declared.values() for value in rows):
        runner6, port = ipaddress.IPv6Address(value['ipv6']), value['nat_port']
        if (not router6.network.subnet_of(ipaddress.ip_network('fc00::/7')) or runner6 not in router6.network
                or runner6 == router6.ip or type(port) is not int or not 1024 <= port <= 65535
                or port in (41641, topology['control_zones']['ops'].get('tailscale_nat_port'))):
            model.die('the runner IPv6 must be a unique local address in the subnet of its router, '
                      'with its own router port')
    return {box: {'runners': sorted(rows, key=lambda row: row['nat_port'])}
            for box, rows in sorted(declared.items())}


def compile_box_registry_plan(registry_path, *, registry_input=None, repo_root):
    topology = model.load_topology(repo_root=repo_root)
    registry = model.load_yaml(registry_path) if registry_input is None else registry_input["registry"]
    if registry.get("schema_version") != 1:
        model.die(f"{registry_path} must use schema_version: 1")
    apps = registry.get("apps") or {}
    if not isinstance(apps, dict):
        model.die(f"{registry_path} apps must be a mapping")
    box_configs = model.registry_box_configs(registry, topology)
    for app_name, entry in sorted(apps.items()):
        model.validate_app_id(app_name)
        if not isinstance(entry, dict):
            model.die(f"apps.{app_name} must be a mapping")
        if not entry.get("enabled") or entry.get("runtime_state", "running") == "stopped":
            continue
        manifest = model.app_manifest(app_name, repo_root=repo_root, source=entry.get("source"))
        model.validate_manifest_resources(app_name, manifest, topology)
        model.selected_boxes(app_name, manifest, entry)
        model.refuse_shared_vm_compute(app_name, manifest)
        model.validate_manifest_schema(app_name, manifest)
    return {
        **_plan_metadata(registry_path, registry_input),
        "apps": {},
        "box_configs": box_configs,
        "boxes": sorted(box_configs),
        "app_vm_specs": [],
        "managed_iot_devices": [],
        "tailnet_resources": [],
        "app_resource_claims": [],
        "app_resource_effective_files": [],
        "app_resource_cleanup_scopes": [],
        "vpn_egress_redirect": vpn_egress_redirect(box_configs, registry_input, topology),
        "air_ipv6": air_ipv6(registry, topology),
        "platform_map": {
            "app_vms": [],
            "managed_iot_devices": [],
        },
    }


def build_app_grant(compiled, app_name, approved_commit):
    apps = compiled.get("apps") or {}
    if app_name not in apps:
        model.die(f"compiled resources do not include app: {app_name}")
    app = apps[app_name]
    effective_files = []
    for item in compiled.get("app_resource_effective_files") or []:
        if app_name not in (item.get("owners") or []):
            continue
        sanitized = {
            key: item[key]
            for key in (
                "schema_version",
                "kind",
                "key",
                "filename",
                "node",
                "host_role",
                "exclusive",
                "rendered_rule_identity",
                "content_sha512",
                "approved_commit",
            )
            if key in item
        }
        sanitized["owned_by_app"] = True
        sanitized["approved_commit"] = approved_commit
        effective_files.append(sanitized)

    app_vms = []
    for spec in compiled.get("app_vm_specs") or []:
        if spec.get("app") != app_name:
            continue
        guest_spec = spec.get("guest_spec") or {}
        user = spec.get("user") or {}
        app_vms.append(
            {
                "schema_version": 1,
                "app": app_name,
                "resource": spec["resource"],
                "node": spec["node"],
                "site_role": spec["site_role"],
                "runtime_state": spec.get("runtime_state", "running"),
                "inventory_hostname": spec["inventory_hostname"],
                "node_domain_role": spec["node_domain_role"],
                "node_hostname": spec["node_hostname"],
                "tailnet_hostname": spec["tailnet_hostname"],
                "tailnet_tag": spec["tailnet_tag"],
                "advertised_tags": spec["advertised_tags"],
                "zone": spec["zone"],
                "vm_ipv4_address": spec["vm_ipv4_address"],
                "user_slug": spec["user_slug"],
                "system_user": user.get("system_user", spec["user_slug"]),
                "guest_name": guest_spec.get("guest_name", ""),
                "guest_os": guest_spec.get("guest_os", ""),
                "container_runtime": guest_spec.get("container_runtime", ""),
            }
        )

    return {
        "schema_version": 1,
        "kind": "platform-resource-grant",
        "app": app_name,
        "enabled": app["enabled"],
        "runtime_state": app.get("runtime_state", "stopped"),
        "approved_commit": approved_commit,
        "compiler": compiled["compiler"],
        "compiler_version": compiled["compiler_version"],
        "registry_sha512": compiled["registry_sha512"],
        "boxes": app["boxes"],
        "placement": app["placement"],
        "resources": app["resources"],
        "tailnet_resources": [
            item for item in compiled["tailnet_resources"] if item.get("app") == app_name
        ],
        "managed_iot_devices": [
            item for item in compiled.get("managed_iot_devices", []) if item.get("app") == app_name
        ],
        "app_vms": app_vms,
        "app_resource_effective_files": effective_files,
    }


def resource_host_for_node_role(node, host_role):
    if host_role != "router":
        model.die(f"unknown app-resource host_role: {host_role}")
    return f"{node}-router"


def resource_host_for_effective_file(resource):
    if resource["kind"] == "router-forward":
        return resource_host_for_node_role(resource["node"], "router")
    model.die(f"unsupported app-resource kind: {resource['kind']}")


def add_host(hosts, seen, host):
    if host not in seen:
        seen.add(host)
        hosts.append(host)


def resource_hosts_for_scope(compiled, scope_apps=None):
    scope = set(scope_apps or [])
    hosts = []
    seen = set()
    for resource in compiled.get("app_resource_effective_files") or []:
        if scope and not (scope & set(resource.get("owners") or [])):
            continue
        add_host(hosts, seen, resource_host_for_effective_file(resource))
    for cleanup in compiled.get("app_resource_cleanup_scopes") or []:
        if scope and cleanup.get("app") not in scope:
            continue
        for host_role in cleanup.get("host_roles") or []:
            add_host(hosts, seen, resource_host_for_node_role(cleanup["node"], host_role))
    if scope:
        for app_name in sorted(scope):
            app = (compiled.get("apps") or {}).get(app_name)
            if not app:
                # An undeclared application in scope has only its cleanup hosts, added above.
                removal_boxes(compiled, app_name)
                continue
            for box in app.get("boxes") or []:
                add_host(hosts, seen, f"{box}-router")
    for spec in compiled["app_vm_specs"]:
        if scope and spec.get("app") not in scope:
            continue
        add_host(hosts, seen, spec["inventory_hostname"])
    return hosts


def router_resource_hosts(compiled, scope_apps=None):
    return [
        host
        for host in resource_hosts_for_scope(compiled, scope_apps)
        if host.endswith("-router")
    ]


def boxes_for_scope(compiled, scope_apps=None):
    scope = sorted(set(scope_apps or []))
    if not scope:
        return sorted(set(compiled["boxes"]) | set(compiled.get("box_configs") or {}))
    boxes = set()
    for app_name in scope:
        app = (compiled.get("apps") or {}).get(app_name)
        boxes.update(app.get("boxes") or [] if app else removal_boxes(compiled, app_name))
    return sorted(boxes)


def removal_boxes(compiled, app_name):
    """The boxes of the undeclared-app cleanup scopes of APP_NAME; an app in scope must have a plan or these."""
    boxes = sorted({cleanup["node"] for cleanup in compiled.get("app_resource_cleanup_scopes") or []
                    if cleanup["app"] == app_name and cleanup["reason"] == "undeclared-app"})
    if not boxes:
        model.die(f"compiled resources do not include app: {app_name}")
    return boxes


def app_removal(compiled, app_name, box):
    """Return the plan that removes the router resources of an application that no longer runs.

    kk connector remove deletes the declaration of an application without data. An application with data
    stays declared, disabled and without a box. In both cases no plan names a box for it, so BOX comes from the caller;
    the router reconcile removes each resource that names it as an owner and that the plan does not keep.
    """
    model.validate_app_id(app_name)
    if ((compiled.get("apps") or {}).get(app_name) or {}).get("enabled"):
        model.die(f"apps.{app_name} is enabled; apply-removal is only for an application that is absent or disabled")
    if box not in set(compiled["boxes"]) | set(compiled.get("box_configs") or {}):
        model.die(f"registry has no box {box}")
    result = copy.deepcopy(compiled)
    result["apps"].pop(app_name, None)
    result["app_resource_cleanup_scopes"] = [*(compiled.get("app_resource_cleanup_scopes") or []),
                                             build_app_resource_cleanup_scope(app_name, box, "undeclared-app")]
    return result


def selected_box_access_box(compiled, requested_boxes):
    if len(requested_boxes) != 1:
        model.die("box access operations require exactly one --box")
    box = requested_boxes[0]
    model.validate_box(box, "--box")
    if box not in (compiled.get("box_configs") or {}):
        model.die(f"registry has no boxes.{box} configuration")
    return box


def box_access_router_vars(compiled, box):
    selected = selected_box_access_box(compiled, [box])
    return {
        "platform_resources_box_access": {
            selected: (
                compiled["box_configs"][selected].get("access")
                or model.default_box_access()
            )
        },
        "router_managed_dhcp_hosts": [
            item
            for item in router_managed_dhcp_hosts(compiled)
            if item.get("node") == selected
        ],
        # Present only on a redirected box, so other boxes keep their router
        # configuration identity.
        **({"router_vpn_egress_redirect": redirect}
           if (redirect := (compiled.get("vpn_egress_redirect") or {}).get(selected)) else {}),
        # Present only on a box that declares a runner.
        **({"router_air_ipv6": runner}
           if (runner := (compiled.get("air_ipv6") or {}).get(selected)) else {}),
    }


def router_managed_dhcp_hosts(compiled):
    hosts = [
        {
            "node": device["node"],
            "name": device["hostname"],
            "mac": device["mac"],
            "address": device["ipv4_address"],
            "app": device["app"],
            "resource": device["resource"],
        }
        for device in compiled.get("managed_iot_devices", [])
    ]
    for node, config in sorted((compiled.get("box_configs") or {}).items()):
        for reservation in config.get("dhcp_reservations") or []:
            hosts.append(
                {
                    "node": node,
                    "name": reservation["hostname"],
                    "mac": reservation["mac"],
                    "address": reservation["ipv4_address"],
                    "app": "",
                    "resource": "box-dhcp-reservation",
                }
            )
    return hosts


def attach_approved_commit(compiled, approved_commit):
    if not approved_commit:
        return compiled
    encoded = json.loads(json.dumps(compiled))
    encoded["approved_commit"] = approved_commit
    for key in ("app_resource_claims", "app_resource_effective_files"):
        for item in encoded.get(key) or []:
            item["approved_commit"] = approved_commit
    return encoded
