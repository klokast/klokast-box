"""Platform map summary: compare collected facts with the declared Platform.

`ansible/bin/platform-map` collects facts and owns the command line. This
module has no I/O. It parses the collected facts, derives the expected
machines and guests from compiled resource plans, and reports findings.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

from vm_lifecycle_roles import is_runner


ROLE_SUFFIXES = ("bootstrap", "dom0", "router", "ops", "air")
MANAGED_SUFFIXES = ("dom0", "router")
OPTIONAL_MANAGED_SUFFIXES = ("ops",)
EXPECTED_GUEST_BY_SUFFIX = {
    "router": "router",
}
OPTIONAL_GUEST_BY_SUFFIX = {
    "ops": "ops",
}


def die(message: str) -> None:
    print(f"platform-map: {message}", file=sys.stderr)
    raise SystemExit(1)


def parse_os_release(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        result[key] = value
    return result


def parse_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    match = re.search(r"-?\d+", str(value).replace(",", ""))
    if not match:
        return None
    return int(match.group(0))


def parse_json_text(text: str, default: Any) -> Any:
    if isinstance(text, (dict, list)):
        return text
    if text is None:
        return default
    if not isinstance(text, str):
        text = str(text)
    stripped = (text or "").strip()
    if not stripped:
        return default
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        values = []
        for line in stripped.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                values.append(json.loads(line))
            except json.JSONDecodeError:
                return default
        return values


def parse_xl_info(text: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    for raw_line in text.splitlines():
        if ":" not in raw_line:
            continue
        key, value = raw_line.split(":", 1)
        key = key.strip().replace(" ", "_")
        value = value.strip()
        number = parse_int(value)
        info[key] = number if number is not None and re.fullmatch(r"-?\d+", value) else value
    return info


def parse_xl_list(text: str) -> list[dict[str, Any]]:
    domains: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("name "):
            continue
        parts = line.split()
        if len(parts) < 6:
            continue
        domains.append(
            {
                "name": parts[0],
                "id": parse_int(parts[1]),
                "memory_mib": parse_int(parts[2]),
                "vcpus": parse_int(parts[3]),
                "state": parts[4],
                "time_s": parts[5],
            }
        )
    return domains


def peer_index(tailnet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for peer in tailnet.get("peers") or []:
        for name in peer.get("names") or []:
            index[str(name).lower()] = peer
    return index


def peer_for_hostname(index: dict[str, dict[str, Any]], hostname: str) -> dict[str, Any] | None:
    key = hostname.rstrip(".").lower()
    return index.get(key) or index.get(key.split(".", 1)[0])


def expected_guests_from_fact(fact: dict[str, Any]) -> dict[str, dict[str, Any]]:
    expected: dict[str, dict[str, Any]] = {}
    specs = ((fact.get("xen") or {}).get("expected_guests") or {})
    if not isinstance(specs, dict):
        return expected
    for role, spec in specs.items():
        if not isinstance(spec, dict):
            continue
        guest_name = str(spec.get("guest_name") or "")
        if not guest_name:
            continue
        expected[guest_name] = {
            "role": role,
            "guest_name": guest_name,
            "memory_mb": parse_int(spec.get("memory_mb")) or 0,
            "vcpus": parse_int(spec.get("vcpus")) or 0,
            "autostart": bool(spec.get("autostart")),
            "runtime_state": str(spec.get("runtime_state") or "running"),
        }
    return expected


def platform_map_app_vms_from_plan(plan: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(plan, dict):
        return []

    app_vms = ((plan.get("platform_map") or {}).get("app_vms") or [])
    if isinstance(app_vms, list) and app_vms:
        normalized = []
        for item in app_vms:
            if not isinstance(item, dict):
                continue
            node = str(item.get("node") or "")
            hostname = str(item.get("hostname") or item.get("tailnet_hostname") or "")
            guest_name = str(item.get("guest_name") or "")
            if not node or not hostname or not guest_name:
                continue
            normalized.append(
                {
                    "node": node,
                    "app": str(item.get("app") or ""),
                    "resource": str(item.get("resource") or ""),
                    "hostname": hostname,
                    "tailnet_hostname": str(item.get("tailnet_hostname") or hostname),
                    "inventory_hostname": str(item.get("inventory_hostname") or hostname),
                    "guest_name": guest_name,
                    "user_slug": str(item.get("user_slug") or ""),
                    "tailscale_login": str(item.get("tailscale_login") or ""),
                    "site_role": str(item.get("site_role") or ""),
                    "zone": str(item.get("zone") or ""),
                    "vm_ipv4_address": str(item.get("vm_ipv4_address") or ""),
                    "expected_tags": sorted(str(tag) for tag in (item.get("expected_tags") or [])),
                    "tailnet_tag": str(item.get("tailnet_tag") or ""),
                    "runtime_state": str(item.get("runtime_state") or "running"),
                    "memory_mb": parse_int(item.get("memory_mb")) or 0,
                    "vcpus": parse_int(item.get("vcpus")) or 0,
                    "autostart": bool(item.get("autostart")),
                }
            )
        return normalized

    normalized = []
    for spec in plan.get("app_vm_specs") or []:
        if not isinstance(spec, dict):
            continue
        guest_spec = spec.get("guest_spec") or {}
        node = str(spec.get("node") or "")
        hostname = str(spec.get("node_hostname") or spec.get("tailnet_hostname") or "")
        guest_name = str(guest_spec.get("guest_name") or "")
        if not node or not hostname or not guest_name:
            continue
        normalized.append(
            {
                "node": node,
                "app": str(spec.get("app") or ""),
                "resource": str(spec.get("resource") or ""),
                "hostname": hostname,
                "tailnet_hostname": str(spec.get("tailnet_hostname") or hostname),
                "inventory_hostname": str(spec.get("inventory_hostname") or hostname),
                "guest_name": guest_name,
                "user_slug": str(spec.get("user_slug") or ""),
                "tailscale_login": str(spec.get("tailscale_login") or ""),
                "site_role": str(spec.get("site_role") or ""),
                "zone": str(spec.get("zone") or ""),
                "vm_ipv4_address": str(spec.get("vm_ipv4_address") or ""),
                "expected_tags": sorted(str(tag) for tag in (spec.get("advertised_tags") or [])),
                "tailnet_tag": str(spec.get("tailnet_tag") or ""),
                "runtime_state": str(spec.get("runtime_state") or "running"),
                "memory_mb": parse_int(guest_spec.get("memory_mb")) or 0,
                "vcpus": parse_int(guest_spec.get("vcpus")) or 0,
                "autostart": bool(guest_spec.get("autostart")),
            }
        )
    return normalized


def desired_platform_resources_from_fact(fact: dict[str, Any]) -> dict[str, Any]:
    platform_resources = fact.get("platform_resources") or {}
    desired = parse_json_text(platform_resources.get("desired_json_stdout", ""), {})
    return desired if isinstance(desired, dict) else {}


def expected_app_vms_by_box_from_plans(plans: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    by_box: dict[str, dict[str, dict[str, Any]]] = {}
    for plan in plans:
        for app_vm in platform_map_app_vms_from_plan(plan):
            box = app_vm["node"]
            hostname = app_vm["hostname"]
            by_box.setdefault(box, {})[hostname] = app_vm
    return by_box


def expected_tailnet_hostnames_by_box_from_plans(plans: list[dict[str, Any]]) -> dict[str, set[str]]:
    by_box: dict[str, set[str]] = {}
    for plan in plans:
        platform_map = plan.get("platform_map") if isinstance(plan.get("platform_map"), dict) else {}
        managed_devices = platform_map.get("managed_iot_devices") or plan.get("managed_iot_devices") or []
        for device in managed_devices:
            if not isinstance(device, dict):
                continue
            box = str(device.get("node") or "")
            hostname = str(device.get("hostname") or "")
            if box and hostname:
                by_box.setdefault(box, set()).add(hostname)
        for resource in plan.get("tailnet_resources") or []:
            if not isinstance(resource, dict):
                continue
            box = str(resource.get("node") or "")
            hostname = str(resource.get("hostname") or "")
            if box and hostname and "{" not in hostname and "}" not in hostname:
                by_box.setdefault(box, set()).add(hostname)
    return by_box


def expected_air_by_box_from_plans(plans):
    """The declared runners of each box: {box: {guest name: guest}}."""
    by_box = {}
    for plan in plans:
        # The controller-private plan is last and can remove old declarations.
        for box in plan.get('box_configs') or {}:
            by_box.pop(box, None)
        for guest in (plan.get('platform_map') or {}).get('airunners', []):
            by_box.setdefault(guest['node'], {})[guest['guest_name']] = guest
    return by_box


def summarize_storage(storage: dict[str, Any], findings: list[dict[str, Any]], scope: str) -> dict[str, Any]:
    managed_layout = storage.get("managed_layout") or {}
    vg_size = parse_int(managed_layout.get("volume_group_size_bytes"))
    vg_free = parse_int(managed_layout.get("volume_group_free_bytes"))
    if vg_size and vg_free is not None:
        free_ratio = vg_free / vg_size
        if free_ratio < 0.05:
            findings.append(finding("critical", "low_vg_free_space", scope, "managed volume group free space is below 5%"))
        elif free_ratio < 0.10:
            findings.append(finding("warning", "low_vg_free_space", scope, "managed volume group free space is below 10%"))
    return {
        "managed_layout": managed_layout,
        "disks": storage.get("disks") or [],
        "partitions": storage.get("partitions") or [],
        "volume_groups": storage.get("volume_groups") or [],
        "logical_volumes": storage.get("logical_volumes") or [],
    }


def finding(severity: str, code: str, scope: str, message: str, **details: Any) -> dict[str, Any]:
    item = {"severity": severity, "code": code, "scope": scope, "message": message}
    item.update(details)
    return item


def summarize_memory(
    *,
    xl_info: dict[str, Any],
    domains: list[dict[str, Any]],
    expected_guests: dict[str, dict[str, Any]],
    findings: list[dict[str, Any]],
    scope: str,
) -> dict[str, Any]:
    total_mib = parse_int(xl_info.get("total_memory"))
    free_mib = parse_int(xl_info.get("free_memory"))
    live_domain_memory_mib = sum(domain.get("memory_mib") or 0 for domain in domains)
    live_guest_memory_mib = sum(
        domain.get("memory_mib") or 0 for domain in domains if domain.get("name") != "Domain-0"
    )
    dom0_memory_mib = next((domain.get("memory_mib") or 0 for domain in domains if domain.get("name") == "Domain-0"), 0)
    # The update system sets the size of a guest that has no declared size,
    # so that guest counts at its live size.
    live_memory_mib = {domain.get("name"): domain.get("memory_mib") or 0 for domain in domains}
    expected_guest_memory_mib = sum(
        spec.get("memory_mb") or live_memory_mib.get(name, 0)
        for name, spec in expected_guests.items()
        if spec.get("runtime_state", "running") == "running"
    )
    pressure = "unknown"
    if total_mib:
        pressure = "ok"
        if free_mib is not None:
            free_ratio = free_mib / total_mib
            if free_mib < 256 or free_ratio < 0.03:
                pressure = "critical"
                findings.append(finding("critical", "xen_memory_pressure", scope, "Xen free memory is critically low"))
            elif free_mib < 1024 or free_ratio < 0.08:
                pressure = "warning"
                findings.append(finding("warning", "xen_memory_pressure", scope, "Xen free memory is low"))
        if expected_guest_memory_mib + dom0_memory_mib > total_mib:
            pressure = "critical"
            findings.append(
                finding(
                    "critical",
                    "xen_expected_memory_overcommit",
                    scope,
                    "expected VM memory plus dom0 memory exceeds host memory",
                )
            )
    return {
        "host_total_mib": total_mib,
        "xen_free_mib": free_mib,
        "dom0_live_memory_mib": dom0_memory_mib,
        "live_domain_memory_mib": live_domain_memory_mib,
        "live_guest_memory_mib": live_guest_memory_mib,
        "expected_guest_memory_mib": expected_guest_memory_mib,
        "pressure": pressure,
    }


def box_override(overrides: dict[str, Any], box: str) -> dict[str, Any]:
    boxes = overrides.get("boxes") if isinstance(overrides.get("boxes"), dict) else {}
    value = boxes.get(box)
    return value if isinstance(value, dict) else {}


def default_expected_guest(role: str, guest_name: str) -> dict[str, Any]:
    return {"role": role, "guest_name": guest_name, "memory_mb": 0, "vcpus": 0, "autostart": True}


def expected_guests_for_box(
    dom0_fact: dict[str, Any],
    expected_air: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    expected_guests = expected_guests_from_fact(dom0_fact)
    if not expected_guests:
        expected_guests = {
            guest: default_expected_guest(suffix, guest)
            for suffix, guest in EXPECTED_GUEST_BY_SUFFIX.items()
        }
    expected_guests.pop("air", None)
    for name, guest in (expected_air or {}).items():
        expected_guests[name] = {**guest, 'role': 'air', 'autostart': True, 'runtime_state': 'running'}
    return expected_guests


def select_optional_suffixes(
    box: str,
    tailnet_index: dict[str, dict[str, Any]],
    live_guest_names: set[str],
    override: dict[str, Any],
    expected_guests: dict[str, dict[str, Any]],
) -> list[str]:
    """Return the optional roles that the box has, and update expected guests."""
    optional_suffixes: list[str] = []
    for suffix in OPTIONAL_MANAGED_SUFFIXES:
        hostname = f"{box}-{suffix}"
        guest_name = OPTIONAL_GUEST_BY_SUFFIX.get(suffix, suffix)
        if (
            peer_for_hostname(tailnet_index, hostname) is not None
            or guest_name in live_guest_names
            or bool(override.get(f"expect_{suffix}"))
        ):
            optional_suffixes.append(suffix)
        else:
            expected_guests.pop(guest_name, None)

    for suffix in optional_suffixes:
        guest_name = OPTIONAL_GUEST_BY_SUFFIX.get(suffix, suffix)
        expected_guests.setdefault(guest_name, default_expected_guest(suffix, guest_name))
    return optional_suffixes


def summarize_machines(
    box: str,
    machine_suffixes: list[str],
    tailnet_index: dict[str, dict[str, Any]],
    expected_guests: dict[str, dict[str, Any]],
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    machines: dict[str, Any] = {}
    for suffix in machine_suffixes:
        hostname = f"{box}-{suffix}"
        peer = peer_for_hostname(tailnet_index, hostname)
        guest_name = EXPECTED_GUEST_BY_SUFFIX.get(suffix, suffix)
        runtime_state = (
            (expected_guests.get(guest_name) or {}).get("runtime_state", "running")
            if suffix in EXPECTED_GUEST_BY_SUFFIX
            else "running"
        )
        machines[suffix] = {
            "hostname": hostname,
            "runtime_state": runtime_state,
            "tailscale": {
                "present": peer is not None,
                "online": bool(peer.get("online")) if peer else False,
                "dns_name": peer.get("dns_name", "") if peer else "",
                "tags": peer.get("tags", []) if peer else [],
            },
        }
        if runtime_state == "running" and peer is None:
            findings.append(finding("warning", "missing_tailscale_machine", hostname, "expected machine is absent from Tailscale"))
        elif runtime_state == "running" and not peer.get("online"):
            findings.append(finding("warning", "offline_tailscale_machine", hostname, "expected machine is offline in Tailscale"))
        if is_runner(suffix) and peer and peer.get('tags') != ['tag:airunner']:
            findings.append(finding('critical', 'airunner_tags', hostname, 'runner must have exactly tag:airunner'))
    return machines


def check_unexpected_machines(
    box: str,
    device_index: dict[str, dict[str, Any]],
    expected_app_hostnames: set[str],
    expected_tailnet_hostnames: set[str],
    expected_air: dict[str, Any] | None,
    findings: list[dict[str, Any]],
) -> None:
    seen_peers: set[str] = set()
    for peer_name, peer in sorted(device_index.items()):
        identity = peer.get("dns_name") or peer.get("name") or peer_name
        if identity in seen_peers:
            continue
        seen_peers.add(identity)
        if not peer_name.startswith(f"{box}-"):
            continue
        short = peer_name.split(".", 1)[0]
        suffix = short.removeprefix(f"{box}-")
        if suffix == "bootstrap" and peer.get("online"):
            findings.append(finding("warning", "bootstrap_identity_online", short, "bootstrap Tailscale identity is still online"))
        elif short in expected_app_hostnames:
            continue
        elif short in expected_tailnet_hostnames:
            continue
        elif suffix in (expected_air or {}):
            continue
        elif suffix not in ROLE_SUFFIXES:
            findings.append(finding("warning", "unexpected_tailscale_machine", short, "Tailscale machine uses the box prefix but is not an expected role"))


def expected_app_guests(expected_app_vms: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    guests: dict[str, dict[str, Any]] = {}
    for app_vm in expected_app_vms.values():
        guests[app_vm["guest_name"]] = {
            "role": "app_vm",
            "app": app_vm.get("app", ""),
            "user_slug": app_vm.get("user_slug", ""),
            "hostname": app_vm["hostname"],
            "guest_name": app_vm["guest_name"],
            "memory_mb": (parse_int(app_vm.get("memory_mb")) or 0) if app_vm.get("runtime_state", "running") == "running" else 0,
            "vcpus": parse_int(app_vm.get("vcpus")) or 0,
            "autostart": bool(app_vm.get("autostart")),
            "runtime_state": app_vm.get("runtime_state", "running"),
        }
    return guests


def summarize_app_vms(
    expected_app_vms: dict[str, dict[str, Any]],
    device_index: dict[str, dict[str, Any]] | None,
    xen_domains: list[dict[str, Any]],
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare the app VMs with Xen and with the Tailnet devices; None is an unknown Tailscale state."""
    domain_by_name = {domain["name"]: domain for domain in xen_domains if domain.get("name")}
    app_vms: dict[str, Any] = {}
    for hostname, app_vm in sorted(expected_app_vms.items()):
        peer = peer_for_hostname(device_index or {}, app_vm.get("tailnet_hostname") or hostname)
        expected_tags = sorted(str(tag) for tag in (app_vm.get("expected_tags") or []))
        actual_tags = sorted(peer.get("tags", []) if peer else [])
        missing_tags = sorted(set(expected_tags) - set(actual_tags))
        guest_name = app_vm["guest_name"]
        live_domain = domain_by_name.get(guest_name)
        app_vms[hostname] = {
            "hostname": hostname,
            "app": app_vm.get("app", ""),
            "resource": app_vm.get("resource", ""),
            "user_slug": app_vm.get("user_slug", ""),
            "tailscale_login": app_vm.get("tailscale_login", ""),
            "site_role": app_vm.get("site_role", ""),
            "runtime_state": app_vm.get("runtime_state", "running"),
            "zone": app_vm.get("zone", ""),
            "vm_ipv4_address": app_vm.get("vm_ipv4_address", ""),
            "guest_name": guest_name,
            "expected_tags": expected_tags,
            "tailscale": {
                "present": peer is not None,
                "online": bool(peer.get("online")) if peer else False,
                "dns_name": peer.get("dns_name", "") if peer else "",
                "tags": actual_tags,
                "missing_tags": missing_tags,
                "tags_ok": not missing_tags,
            } if device_index is not None else {"present": None, "online": None, "tags_ok": None},
            "xen": {
                "running": live_domain is not None,
                "memory_mib": live_domain.get("memory_mib") if live_domain else None,
                "vcpus": live_domain.get("vcpus") if live_domain else None,
                "state": live_domain.get("state") if live_domain else "",
            },
        }
        runtime_state = app_vm.get("runtime_state", "running")
        if runtime_state == "stopped" and live_domain is not None:
            findings.append(finding("warning", "app_vm_running_while_stopped", hostname, "app VM is running but desired runtime_state is stopped"))
        if device_index is None:
            continue
        if runtime_state == "running" and peer is None:
            findings.append(finding("warning", "missing_tailscale_machine", hostname, "expected app VM machine is absent from Tailscale"))
        elif runtime_state == "running" and not peer.get("online"):
            findings.append(finding("warning", "offline_tailscale_machine", hostname, "expected app VM machine is offline in Tailscale"))
        if runtime_state == "running" and peer is not None and missing_tags:
            findings.append(
                finding(
                    "critical",
                    "app_vm_tailnet_tags_mismatch",
                    hostname,
                    "app VM Tailscale tags do not match compiled expectations",
                    expected_tags=expected_tags,
                    actual_tags=actual_tags,
                    missing_tags=missing_tags,
                )
            )
    return app_vms


def check_xen_domains(
    box: str,
    expected_guests: dict[str, dict[str, Any]],
    live_guest_names: set[str],
    machine_suffixes: list[str],
    machines: dict[str, Any],
    app_vms: dict[str, Any],
    findings: list[dict[str, Any]],
) -> None:
    expected_guest_names = set(expected_guests)
    scope = f"{box}-dom0"
    for live_name in sorted(live_guest_names - expected_guest_names):
        findings.append(finding("critical", "unmanaged_xen_domain", scope, f"unexpected Xen domain is running: {live_name}"))
    for missing_name in sorted(expected_guest_names - live_guest_names):
        if (expected_guests.get(missing_name) or {}).get("runtime_state", "running") == "stopped":
            continue
        findings.append(finding("warning", "missing_xen_domain", scope, f"expected Xen domain is not running: {missing_name}"))
    for running_name in sorted(expected_guest_names & live_guest_names):
        if (expected_guests.get(running_name) or {}).get("runtime_state") == "stopped":
            findings.append(
                finding(
                    "warning",
                    "guest_running_while_stopped",
                    scope,
                    f"Xen guest is running while desired runtime_state is stopped: {running_name}",
                )
            )
    guest_by_machine_suffix = {**EXPECTED_GUEST_BY_SUFFIX, **OPTIONAL_GUEST_BY_SUFFIX}
    for suffix in machine_suffixes:
        guest_name = guest_by_machine_suffix.get(suffix, suffix)
        hostname = f"{box}-{suffix}"
        if guest_name in live_guest_names and not machines[suffix]["tailscale"]["present"]:
            findings.append(
                finding(
                    "critical",
                    "vm_not_enrolled_to_tailscale",
                    hostname,
                    "Xen VM is running but no matching Tailscale machine was found",
                )
            )
    for hostname, app_vm in app_vms.items():
        if app_vm["guest_name"] in live_guest_names and app_vm["tailscale"]["present"] is False:
            findings.append(
                finding(
                    "critical",
                    "vm_not_enrolled_to_tailscale",
                    hostname,
                    "Xen app VM is running but no matching Tailscale machine was found",
                )
            )


def summarize_box(
    box: str,
    *,
    tailnet_index: dict[str, dict[str, Any]],
    device_index: dict[str, dict[str, Any]] | None = None,
    remote_facts: dict[str, dict[str, Any]],
    overrides: dict[str, Any],
    expected_app_vms: dict[str, dict[str, Any]] | None = None,
    expected_tailnet_hostnames: set[str] | None = None,
    expected_air: dict[str, Any] | None = None,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    expected_app_vms = {name: value for name, value in (expected_app_vms or {}).items()
                        if name != f"{box}-usr" and value.get("guest_name") != "usr"}
    expected_app_hostnames = set(expected_app_vms)
    expected_tailnet_hostnames = (expected_tailnet_hostnames or set()) - {f"{box}-usr"}
    dom0_fact = remote_facts.get(f"{box}-dom0") or {}
    xen_fact = dom0_fact.get("xen") or {}
    expected_guests = expected_guests_for_box(dom0_fact, expected_air)
    xen_info = parse_xl_info(xen_fact.get("xl_info_stdout") or "")
    xen_domains = parse_xl_list(xen_fact.get("xl_list_stdout") or "")
    live_guest_names = {domain["name"] for domain in xen_domains if domain.get("name") != "Domain-0"}

    override = box_override(overrides, box)
    if "expect_usr" in override:
        die(f"boxes.{box}.expect_usr is retired; remove it from Platform map overrides")
    optional_suffixes = select_optional_suffixes(box, tailnet_index, live_guest_names, override, expected_guests)

    machine_suffixes = [*MANAGED_SUFFIXES, *optional_suffixes, *sorted(expected_air or {})]
    expected_hosts = [f"{box}-{suffix}" for suffix in machine_suffixes]
    expected_hosts.extend(sorted(expected_app_hostnames))
    expected_hosts.extend(sorted(expected_tailnet_hostnames - expected_app_hostnames))
    machines = summarize_machines(box, machine_suffixes, tailnet_index, expected_guests, findings)
    if device_index is not None:
        check_unexpected_machines(
            box, device_index, expected_app_hostnames, expected_tailnet_hostnames, expected_air, findings
        )
    expected_guests.update(expected_app_guests(expected_app_vms))
    app_vms = summarize_app_vms(expected_app_vms, device_index, xen_domains, findings)

    if dom0_fact:
        check_xen_domains(box, expected_guests, live_guest_names, machine_suffixes, machines, app_vms, findings)
    else:
        findings.append(finding("warning", "missing_dom0_remote_facts", f"{box}-dom0", "dom0 remote facts were not collected"))

    storage = summarize_storage(dom0_fact.get("storage") or {}, findings, f"{box}-dom0") if dom0_fact else {}
    memory = summarize_memory(
        xl_info=xen_info,
        domains=xen_domains,
        expected_guests=expected_guests,
        findings=findings,
        scope=f"{box}-dom0",
    )

    return {
        "name": box,
        "overrides": override,
        "expected_hosts": expected_hosts,
        "machines": machines,
        "app_vms": app_vms,
        "dom0": {
            "reachable": bool(dom0_fact),
            "os": parse_os_release(dom0_fact.get("os_release_stdout", "")) if dom0_fact else {},
            "storage": storage,
            "xen": {
                "available": bool(dom0_fact and xen_fact.get("xl_info_rc") in ("0", 0)),
                "info": xen_info,
                "domains": xen_domains,
                "expected_guests": expected_guests,
                "config_files": (xen_fact.get("config_files_stdout") or "").splitlines(),
                "autostart_files": (xen_fact.get("autostart_files_stdout") or "").splitlines(),
            },
        },
        "capacity": {
            "memory": memory,
        },
        "findings": findings,
    }
