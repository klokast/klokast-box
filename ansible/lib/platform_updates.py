"""VM update evidence and safety rules. Observations never grant authority."""

import datetime as dt
import hashlib
import json
import re

ROLES = ("bak", "dmz", "iot")
BRANCH = re.compile(r"v([0-9]+)\.([0-9]+)")
DIGEST = re.compile(r"[0-9a-f]{128}")
REPORT_KIND = "klokast.vm-update-report.v1"
VERIFY_AGE = dt.timedelta(hours=2)
METADATA_AGE = dt.timedelta(hours=24)


class UpdateError(Exception):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha512(canonical(value).encode()).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise UpdateError("JSON contains duplicate fields")
        result[key] = value
    return result


def utc(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise UpdateError("evidence time must use UTC with whole seconds")
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError as error:
        raise UpdateError("evidence time is invalid") from error


def timestamp(value):
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fresh(value, now, limit):
    try:
        age = now - utc(value)
        return dt.timedelta(0) <= age <= limit
    except (UpdateError, TypeError):
        return False


def branch_number(value):
    found = BRANCH.fullmatch(value or "")
    if not found:
        raise UpdateError("an explicit stable Alpine branch is required")
    return tuple(int(v) for v in found.groups())


def next_branch(current, available):
    """Never skip an intermediate stable branch or use latest-stable."""
    major, minor = branch_number(current)
    successor = f"v{major}.{minor + 1}"
    return successor if successor in available else current


def repository_support(releases, branch, now):
    """Community has its own EOL. Never inherit main's EOL for community."""
    result = {"main": "unknown", "community": "unknown"}
    for entry in releases.get("release_branches", []):
        if entry.get("rel_branch") != branch:
            continue
        for repository in entry.get("repos", []):
            name = repository.get("name")
            if name not in result:
                continue
            expiry = repository.get("eol_date")
            if name == "main":
                expiry = expiry or entry.get("eol_date")
            try:
                end = dt.date.fromisoformat(expiry)
                result[name] = "supported" if now.date() < end else "unsupported"
            except (ValueError, TypeError):
                pass
    return result


def parse_apk_database(content, compare=None):
    """Read APK v2 installed/index records; never execute or extract them."""
    packages = {}
    for block in content.strip().split("\n\n"):
        fields = {}
        for line in block.splitlines():
            if len(line) >= 2 and line[1] == ":" and line[0] in "PV oA".replace(" ", ""):
                key = line[0]
                if key in fields:
                    raise UpdateError("package record has duplicate identity fields")
                fields[key] = line[2:]
        if not fields:
            continue
        if not fields.get("P") or not fields.get("V"):
            raise UpdateError("package record has no name or version")
        name = fields["P"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.-]*", name) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.~-]*", fields["V"]):
            raise UpdateError("package identity uses an unsupported format")
        item = {"version": fields["V"], "origin": fields.get("o", name), "architecture": fields.get("A", "")}
        if name in packages:
            if compare is None:
                raise UpdateError("package index contains multiple versions; native resolution is required")
            order = compare(packages[name]["version"], item["version"])
            if order not in ("<", "=", ">") or (order == "=" and packages[name] != item):
                raise UpdateError("package index contains conflicting package identities")
            if order != "<":
                continue
        packages[name] = item
    if not packages:
        raise UpdateError("package database is empty or uses an unsupported format")
    return packages


def findings(code, message, severity="warning", scope="installation"):
    return {"code": code, "message": message, "severity": severity, "scope": scope}


def compare_packages(installed, indexes, secdb, compare):
    """compare must call native apk version -t; no custom version algorithm."""
    if set(indexes) != {"main", "community"}:
        raise UpdateError("both signed repository indexes are required")
    available = {}
    for repository in ("main", "community"):
        for name, package in indexes[repository].items():
            if name in available:
                order = compare(available[name]["version"], package["version"])
                if order not in ("<", "=", ">"):
                    raise UpdateError("native APK comparison failed")
                if order != "<":
                    continue
            available[name] = {**package, "repository": repository}
    updates, missing, security = [], [], []
    fixes = {}
    # Vulnerability data is advisory and cannot control package eligibility.
    try:
        for repository, document in secdb.items():
            for entry in document["packages"]:
                package = entry["pkg"]
                if not isinstance(package["secfixes"], dict):
                    raise ValueError()
                for version, issues in package["secfixes"].items():
                    if (not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.~-]*", version) or
                            not isinstance(issues, list) or any(not isinstance(issue, str) for issue in issues)):
                        raise ValueError()
                fixes[(repository, package["name"])] = package["secfixes"]
    except (KeyError, TypeError, ValueError, AttributeError):
        fixes = {}
    for name, old in sorted(installed.items()):
        new = available.get(name)
        if new is None:
            missing.append(name)
            continue
        order = compare(old["version"], new["version"])
        if order not in ("<", "=", ">"):
            raise UpdateError("native APK comparison failed")
        if order == "<":
            updates.append({"name": name, "installed": old["version"], "available": new["version"], "repository": new["repository"]})
        for version, issues in fixes.get((new["repository"], old["origin"]), {}).items():
            try:
                if compare(old["version"], version) == "<":
                    security.append({"name": name, "fixed_version": version, "issues": sorted(issues),
                                     "available": compare(new["version"], version) in ("=", ">")})
            except UpdateError:
                # A bad advisory version cannot suppress signed package updates.
                continue
    return updates, missing, security


def assess_host(host, fact, metadata, required_packages, compare, now):
    result = {"host": host, "profile": "unsupported", "update_status": "unknown",
              "replacement_ready": False, "findings": [], "facts": fact or {},
              "updates": [], "missing_packages": [], "security_fixes": []}
    def add(code, message, severity="warning"):
        result["findings"].append(findings(code, message, severity, host))
    if not fact or not fresh(fact.get("observed_at"), now, VERIFY_AGE):
        add("inventory.unknown", "Fresh VM facts are not available.", "critical")
        return result
    role = fact.get("role")
    if role not in ROLES or fact.get("os", {}).get("id") != "alpine" or fact.get("architecture") != "x86_64":
        add("replacement.unsupported", "Replacement supports only shared Alpine x86_64 bak, dmz, and iot VMs.")
        return result
    result["profile"] = "shared-alpine-v1"
    if fact.get("kernel") not in fact.get("module_releases", []):
        add("kernel.modules-mismatch", "The running kernel has no matching installed module directory.", "critical")
    if not fact.get("tailscale", {}).get("running_version"):
        add("tailscale.unknown", "The running Tailscale daemon version is unknown.")
    branch = fact.get("branch", "")
    result["branch"] = branch
    try:
        branch_number(branch)
    except UpdateError:
        add("branch.unknown", "The installed stable Alpine branch is unknown.")
        return result
    # A fact or a file on the guest cannot establish accepted update authority.
    add("replacement.not-adopted", "A verified retained-data adoption and controller release assignment are required.")
    if fact.get("configuration", {}).get("status") != "verified":
        add("configuration.unknown", "Configuration hashes have no verified approved baseline.")
    evidence = metadata.get(branch, {})
    if not fresh(evidence.get("observed_at"), now, METADATA_AGE) or evidence.get("signature_verified") is not True or evidence.get("error"):
        add("metadata.unknown", "Fresh official metadata and native APK signature verification are required.", "critical")
        if evidence.get("error"):
            result["metadata_error"] = evidence["error"]
        return result
    support = repository_support(evidence.get("releases", {}), branch, now)
    result["support"] = support
    for repository, state in support.items():
        if state != "supported":
            add("branch." + state, repository + " support is " + state + ".", "critical")
    try:
        installed = fact["packages"]
        if not installed:
            raise UpdateError("installed package inventory is empty")
        updates, missing, security = compare_packages(installed, evidence["indexes"], evidence.get("security", {}), compare)
        result.update(updates=updates, missing_packages=missing, security_fixes=security)
        missing_required = sorted(set(required_packages) - set(installed))
        if missing_required:
            add("profile.incomplete", "Required base packages are absent: " + ", ".join(missing_required))
        if missing:
            add("packages.missing", "Installed packages are absent from the approved repositories.", "critical")
        if security:
            add("security.available", "Vulnerability fixes are reported as advisory package information.", "warning")
        if missing or missing_required:
            result["update_status"] = "blocked"
        else:
            result["update_status"] = "updates-available" if updates else "packages-current"
        result["next_branch"] = next_branch(branch, [entry.get("rel_branch") for entry in evidence["releases"].get("release_branches", [])])
        if result["next_branch"] != branch:
            add("branch.advance", "The next stable branch requires a complete build and compatibility tests.")
    except (KeyError, TypeError, ValueError, UpdateError):
        result["update_status"] = "unknown"
        add("packages.unknown", "Package or security comparison failed; no current-version claim is available.")
    return result


def health(report, verification, now, selected_hosts=None, report_max_age_hours=30):
    """Keep full discovery evidence while scoring only the selected release scope."""
    output = []
    limit = dt.timedelta(hours=report_max_age_hours)
    if not report or report.get("kind") != REPORT_KIND or not fresh(report.get("generated_at"), now, limit):
        output.append(findings("discovery.overdue", "Update discovery exceeds the Instance report age limit.", "critical"))
    if report and report.get("complete") is not True:
        output.append(findings("discovery.incomplete", "The latest discovery did not complete.", "critical"))
    if not verification or not fresh(verification.get("generated_at"), now, limit):
        output.append(findings("verification.overdue", "Release verification exceeds the Instance report age limit.", "critical"))
    if report:
        output.extend(report.get("findings", []))
        for host in report.get("hosts", []):
            if selected_hosts is None or host.get("host") in selected_hosts:
                output.extend(host.get("findings", []))
    if verification:
        output.extend(verification.get("findings", []))
    return output


def validate_release(release, engine, profile, artifact_hashes):
    """Reject incomplete or mismatched immutable artifact evidence."""
    expected = {"kind", "engine_commit", "profile", "branch", "architecture", "packages", "artifacts",
                "kernel_release", "modules_release", "inputs_sha512", "tests", "release_sha512"}
    if not isinstance(release, dict) or set(release) != expected or release.get("kind") != "klokast.vm-release.v1":
        raise UpdateError("release has an unknown or incomplete contract")
    if release["engine_commit"] != engine or release["profile"] != profile or release["architecture"] != "x86_64":
        raise UpdateError("release is not bound to this approved engine and profile")
    branch_number(release["branch"])
    if not release["kernel_release"] or release["kernel_release"] != release["modules_release"]:
        raise UpdateError("kernel and root filesystem modules differ")
    if set(release["artifacts"]) != {"root", "kernel", "initramfs"} or release["artifacts"] != artifact_hashes:
        raise UpdateError("release artifact checksums differ")
    if any(not isinstance(v, str) or not DIGEST.fullmatch(v) for v in artifact_hashes.values()):
        raise UpdateError("release artifact checksum is invalid")
    if not isinstance(release["inputs_sha512"], str) or not DIGEST.fullmatch(release["inputs_sha512"]):
        raise UpdateError("release has no build input identity")
    if not isinstance(release["packages"], dict) or not {"linux-virt", "podman"} <= set(release["packages"]):
        raise UpdateError("release lacks its complete package manifest")
    tests = {"boot", "kernel_modules", "tailscale", "rootless_podman", "firewall", "application_compatibility", "no_machine_identity"}
    if not isinstance(release["tests"], dict) or set(release["tests"]) != tests or any(v is not True for v in release["tests"].values()):
        raise UpdateError("release compatibility tests are incomplete or failed")
    if release["release_sha512"] != digest({k: v for k, v in release.items() if k != "release_sha512"}):
        raise UpdateError("release manifest checksum differs")


BASE_BUILD_TESTS = frozenset(("package_closure", "no_machine_identity"))
BASE_BOOT_TESTS = frozenset((
    "boot", "kernel_modules",
    "tailscale_offline", "rootless_podman", "nftables_kernel",
    "retained_data_copy", "retained_data_stage", "retained_identity",
    "retained_partition", "personalization",
))
OPENRC_TESTS = frozenset((
    "openrc_boot", "cgroup_v2", "kernel_modules", "tailscale_offline",
    "default_rootless_podman",
))
PERSONALIZED_TESTS = frozenset((
    "personalized_boot", "configuration",
    "retained_mount", "runtime_identity", "tailscale_retained_state",
    "firewall", "default_rootless_podman", "packages_unchanged",
))
NO_APPLICATION_TESTS = (BASE_BUILD_TESTS | BASE_BOOT_TESTS | OPENRC_TESTS |
                        PERSONALIZED_TESTS)
CONTAINER_TESTS = frozenset(("rootless_podman", "default_rootless_podman"))
RELEASE_KIND = "klokast.vm-release.v3"
# A v2 record also binds the removed full-disk backup restore test and its
# maintenance boot. Recompute it only for images that were qualified before
# that removal, until v3 images replace them on every box.
LEGACY_RELEASE_KIND = "klokast.vm-release.v2"
LEGACY_TESTS = frozenset(("backup_restore",))


def image_tests(tests, packages):
    """Return the qualification tests of an image with these package names."""
    return frozenset(tests) if 'podman' in packages else frozenset(tests) - CONTAINER_TESTS


def verify_vpn_service_qualification(candidate, normal):
    boot = candidate.get('boot_test', {})
    reboot = boot.get('service_reboot_test', {})
    first, second = normal.get('service_replacement', {}), reboot.get('service_replacement', {})
    checks = dict.fromkeys(('numeric_identity', 'file_access', 'openrc_service', 'state_copy'), True)
    prepared = boot.get('service_replacement')
    legacy = {'finalized': True, 'invalid_groups_refused': True, 'production_data_used': False}
    if (prepared not in (legacy, dict(legacy, clean_root=True)) or
            reboot.get('success') is not True or reboot.get('operation_id') != boot.get('operation_id') or
            reboot.get('inputs_sha512') != candidate.get('inputs_sha512') or
            any(proof.get('tests') != checks or proof.get('production_data_used') is not False
                for proof in (first, second)) or
            any(not isinstance(proof.get('boot_id'), str) or not re.fullmatch(r'[0-9a-f-]{36}', proof['boot_id'])
                for proof in (first, second)) or first['boot_id'] == second['boot_id']):
        raise UpdateError('VPN image lacks complete native finalization and reboot qualification')


ROUTER_TESTS = set(('boot', 'kernel_modules', 'native_services', 'retained_migration',
    'retained_reattachment', 'exclusive_attachment', 'openrc_boot', 'reboot',
    'missing_data_refused', 'substituted_data_refused', 'identity', 'leases', 'numeric_ownership'))


def verify_router_qualification(inputs, candidate):
    boot = candidate.get('boot_test', {})
    proofs = boot.get('router_qualification', {})
    stages = {'seed','migrate','first','reboot-first','missing','substitute','attach','second','reboot-second'}
    if (boot.get('kind') != 'klokast.vm-template-test-result.v1' or boot.get('success') is not True or
            boot.get('operation_id') != candidate.get('operation_id') or
            boot.get('inputs_sha512') != inputs['inputs_sha512'] or
            set(proofs) != stages or boot.get('tests') != dict.fromkeys(ROUTER_TESTS, True) or
            boot.get('tested_root_sha512') != candidate.get('artifacts', {}).get('root', {}).get('sha512') or
            boot.get('kernel_release') != candidate.get('kernel_release') or
            any(proof.get('kind') != 'klokast.router-image-fixture.v1' or proof.get('stage') != stage or
                proof.get('success') is not True or proof.get('production_data_used') is not False or
                proof.get('kernel_release') != candidate.get('kernel_release') or proof.get('kernel_modules') is not True or
                proof.get('inputs_sha512') != inputs['inputs_sha512'] or
                proof.get('operation_id') != candidate.get('operation_id') for stage, proof in proofs.items())):
        raise UpdateError('router image lacks complete native retained-state qualification')
    seed = proofs['seed'].get('seed', {})
    identity = seed.get('identity')
    storage = seed.get('contract', {}).get('filesystem_uuid')
    boots = [proofs[k] for k in ('first','reboot-first','second','reboot-second')]
    native = {'wan_dhcp_identity','wan_lease','lan_lease','lan_dns','offline_tailscale_state',
              'latest_preferences_after_restart','native_machine_key_after_restart','synthetic_profile',
              'upstream_daemon_version'}
    if any(p.get('name') == 'avahi' for p in inputs.get('packages', [])):
        native.add('lan_bonjour')
    if (not identity or not storage or proofs['seed'].get('native_services') != dict.fromkeys(native, True) or
            any(p.get('identity') != identity or p.get('filesystem_uuid') != storage or
                any(p.get(k) is not True for k in ('storage','services','leases')) or
                not isinstance(p.get('boot_id'), str) or not re.fullmatch('[0-9a-f-]{36}',p['boot_id']) for p in boots) or
            len({p['boot_id'] for p in boots}) != 4 or
            any(proofs[k].get('copy_verified') is not True or proofs[k].get('contract') != seed['contract']
                for k in ('migrate','attach')) or
            any(proofs[k].get('refused') is not True or proofs[k].get('root_state_absent') is not True
                for k in ('missing','substitute'))):
        raise UpdateError('router image identity, reboot, or storage refusal evidence differs')


def no_application_release(inputs, candidate, normal, personalized, *, legacy=False,
                           require_vpn_service=False, require_infrastructure_storage=False):
    """Create non-authoritative release evidence from one checked template build.

    legacy=True recomputes the v2 record of an image qualified before v3."""
    maintenance = candidate.get('boot_test', {}).get('maintenance_restore', {}) if legacy else None
    extra = LEGACY_TESTS if legacy else frozenset()
    if inputs.get('profile') == 'vpn-egress-alpine-v1' and (
            require_vpn_service or 'service_replacement' in candidate.get('boot_test', {})):
        verify_vpn_service_qualification(candidate, normal)
    if inputs.get('profile') == 'air-alpine-v1':
        codex = inputs.get('codex', {})
        claude = inputs.get('claude')
        expected = {'codex_version': codex.get('version'), 'codex_sha256': codex.get('sha256'),
                    'sandbox': True, 'native_tools': True}
        if claude is not None:
            expected.update(claude_version=claude.get('version'), claude_sha512=claude.get('sha512'))
        if (not codex.get('version') or not codex.get('sha256') or
                claude is not None and (not claude.get('version') or not claude.get('sha512')) or
                candidate.get('boot_test', {}).get('native_tools') != expected):
            raise UpdateError('runner image lacks matching native Codex, Claude Code and sandbox qualification')
    if inputs.get('profile') in ('ops-alpine-v1','air-alpine-v1') and (require_infrastructure_storage or 'infrastructure_storage' in candidate.get('boot_test', {})) and candidate.get('boot_test', {}).get('infrastructure_storage') != dict.fromkeys(
            ('copy_verified','numeric_ownership','sqlite','symlinks','hardlinks','resume','no_reseed','wrong_volume_refused'),True):
        raise UpdateError('infrastructure image lacks retained-state migration qualification')
    router = inputs.get('profile') == 'router-alpine-v3'
    if router:
        verify_router_qualification(inputs, candidate)
    if not router and (candidate.get("boot_test", {}).get("success") is not True or
            normal.get("success") is not True or personalized.get("success") is not True or
            legacy and maintenance.get("success") is not True):
        raise UpdateError("no-application release needs complete successful component evidence")
    packages = {row["name"] for row in inputs["packages"]}
    components = ((candidate.get('tests'), BASE_BUILD_TESTS),
                  (candidate['boot_test'].get('tests'), ROUTER_TESTS)) if router else ((candidate.get("tests"), BASE_BUILD_TESTS),
                             (candidate["boot_test"].get("tests"), image_tests(BASE_BOOT_TESTS | extra, packages)),
                             (normal.get("tests"), image_tests(OPENRC_TESTS, packages)),
                             (personalized.get("tests"), image_tests(PERSONALIZED_TESTS, packages)))
    for source, required in components:
        if (not isinstance(source, dict) or set(source) != required or
                any(value is not True for value in source.values())):
            raise UpdateError("no-application release has incomplete base tests")
    tests = dict(candidate["tests"])
    tests.update(candidate["boot_test"]["tests"])
    tests.update(normal.get("tests", {}))
    tests.update(personalized.get("tests", {}))
    if set(tests) != (BASE_BUILD_TESTS | ROUTER_TESTS if router else image_tests(NO_APPLICATION_TESTS | extra, packages)) or any(value is not True for value in tests.values()):
        raise UpdateError("no-application release has incomplete base tests")
    value = {
        "kind": LEGACY_RELEASE_KIND if legacy else RELEASE_KIND,
        "engine_commit": inputs["engine_commit"],
        "profile": inputs["profile"],
        "qualification_profile": inputs['profile'].replace('-v1', '-no-application-v1'),
        "branch": inputs["branch"],
        "architecture": inputs["architecture"],
        "inputs_sha512": inputs["inputs_sha512"],
        "package_manifest": inputs["packages"],
        "packages": {row["name"]: row["version"] for row in inputs["packages"]},
        "artifacts": candidate["artifacts"],
        "kernel_release": candidate["kernel_release"],
        "modules_release": candidate["modules_release"],
        "tests": tests,
        "application_tests": {"status": "not-run", "executed": False},
        "component_sha512": component_digests(candidate, normal, personalized, maintenance),
    }
    value["release_sha512"] = digest(value)
    validate_no_application_release(value, inputs, candidate, normal, personalized, maintenance)
    return value


def component_digests(candidate, normal, personalized, maintenance):
    """Bind each qualification component; only a v2 record has maintenance evidence."""
    value = {"candidate": digest(candidate), "openrc": digest(normal), "personalized": digest(personalized)}
    if maintenance is not None:
        value["maintenance_restore"] = digest(maintenance)
    return value


def validate_no_application_release(release, inputs, candidate, normal, personalized, maintenance):
    """Validate the closed no-application record and its frozen build inputs.

    maintenance is None for a v3 record and the old restore evidence for a v2 record."""
    extra = frozenset() if maintenance is None else LEGACY_TESTS
    fields = {"kind", "engine_commit", "profile", "qualification_profile", "branch",
              "architecture", "inputs_sha512", "package_manifest", "packages",
              "artifacts", "kernel_release", "modules_release", "tests",
              "application_tests", "component_sha512", "release_sha512"}
    if (not isinstance(release, dict) or set(release) != fields or
            release.get("kind") != (RELEASE_KIND if maintenance is None else LEGACY_RELEASE_KIND) or
            release.get("profile") not in {'shared-alpine-v1', 'air-alpine-v1', 'ops-alpine-v1', 'vpn-egress-alpine-v1', 'router-alpine-v3'} or
            release.get("qualification_profile") != release['profile'].replace('-v1', '-no-application-v1') or
            release.get("architecture") != "x86_64" or
            release.get("application_tests") != {"status": "not-run", "executed": False}):
        raise UpdateError("no-application release contract is incomplete or unsupported")
    branch_number(release["branch"])
    if (not isinstance(inputs, dict) or not isinstance(candidate, dict) or
            inputs.get("kind") != "klokast.vm-template-inputs.v1" or
            inputs.get("inputs_sha512") != digest({k: v for k, v in inputs.items()
                                                    if k != "inputs_sha512"}) or
            any(release[key] != inputs.get(key) for key in
                ("engine_commit", "profile", "branch", "architecture", "inputs_sha512")) or
            not isinstance(release["engine_commit"], str) or
            not re.fullmatch(r"[0-9a-f]{40}", release["engine_commit"]) or
            not isinstance(release["inputs_sha512"], str) or
            not DIGEST.fullmatch(release["inputs_sha512"])):
        raise UpdateError("no-application release differs from frozen source inputs")
    manifest = release["package_manifest"]
    if (not isinstance(manifest, list) or not 3 <= len(manifest) <= 512 or
            manifest != inputs.get("packages") or
            any(not isinstance(row, dict) or set(row) !=
                {"name", "version", "origin", "architecture", "file", "bytes", "sha512"} or
                not isinstance(row["name"], str) or
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.-]*", row["name"]) or
                not isinstance(row["version"], str) or
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.~-]*", row["version"]) or
                not isinstance(row["origin"], str) or
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.-]*", row["origin"]) or
                row["architecture"] not in {"x86_64", "noarch"} or
                row["file"] != "packages/" + row["name"] + "-" + row["version"] + ".apk" or
                type(row["bytes"]) is not int or not 0 < row["bytes"] <= 512 * 1024 * 1024 or
                not isinstance(row["sha512"], str) or not DIGEST.fullmatch(row["sha512"])
                for row in manifest)):
        raise UpdateError("no-application release lacks the exact package manifest")
    router = release['profile'] == 'router-alpine-v3'
    if router:
        verify_router_qualification(inputs, candidate)
    names = [row["name"] for row in manifest]
    # Only the shared guest and controller images host containers.
    required_packages = ({'linux-virt','dhcpcd','dnsmasq','nftables'} if router else
                         {'linux-virt','podman'} if release['profile'] in ('shared-alpine-v1', 'ops-alpine-v1') else
                         {'linux-virt'})
    if (len(names) != len(set(names)) or
            not required_packages <= set(names) or
            release["packages"] != {row["name"]: row["version"] for row in manifest}):
        raise UpdateError("no-application release package identities differ")
    artifacts = release["artifacts"]
    if (not isinstance(artifacts, dict) or set(artifacts) != {"root", "kernel", "initramfs"} or
            artifacts != candidate.get("artifacts") or
            candidate.get("accepted") is not False or candidate.get("success") is not True or
            candidate.get("inputs_sha512") != release["inputs_sha512"] or
            any(not isinstance(row, dict) or set(row) != {"sha512", "bytes"} or
                not isinstance(row["sha512"], str) or not DIGEST.fullmatch(row["sha512"]) or
                type(row["bytes"]) is not int or row["bytes"] <= 0
                for row in artifacts.values()) or
            release["kernel_release"] != candidate.get("kernel_release") or
            release["modules_release"] != candidate.get("modules_release") or
            not isinstance(release["kernel_release"], str) or
            not re.fullmatch(r"[A-Za-z0-9_.+-]+", release["kernel_release"]) or
            release["kernel_release"] != release["modules_release"]):
        raise UpdateError("no-application release artifact or kernel identity differs")
    if (not isinstance(release["tests"], dict) or
            set(release["tests"]) != (BASE_BUILD_TESTS | ROUTER_TESTS if router else image_tests(NO_APPLICATION_TESTS | extra, names)) or
            any(value is not True for value in release["tests"].values()) or
            release["component_sha512"] != component_digests(candidate, normal, personalized, maintenance)):
        raise UpdateError("no-application release test evidence is incomplete")
    if (not isinstance(release["release_sha512"], str) or
            release["release_sha512"] != digest({k: v for k, v in release.items()
                                                if k != "release_sha512"})):
        raise UpdateError("no-application release checksum differs")


def check_dependencies(target, dependencies):
    """The required controller, DNS, dom0 and artifact graph must be closed."""
    roots = ("controller", "dom0", "dns", "artifacts", "recovery")
    visited, visiting = set(), set()
    def visit(node):
        if node == target or node in visiting or node not in dependencies:
            raise UpdateError("update dependencies are cyclic, unknown, or depend on the target")
        if node in visited:
            return
        visiting.add(node)
        edges = dependencies[node]
        if not isinstance(edges, list) or any(not isinstance(edge, str) for edge in edges):
            raise UpdateError("dependency graph is invalid")
        for edge in edges:
            visit(edge)
        visiting.remove(node)
        visited.add(node)
    for root in roots:
        visit(root)


# This state machine is shared safety logic, not a privileged executor.
# Recovery is monotonic: after acceptance, old data must never be restored.
STAGES = ("staged", "armed", "fenced", "stopped", "checkpointed", "booted", "tested", "accepted", "opened", "complete")


def transition(journal, stage, now):
    current = journal["stage"]
    if current not in STAGES or stage not in STAGES or STAGES.index(stage) != STAGES.index(current) + 1:
        raise UpdateError("operation stage cannot be skipped, repeated, or reversed")
    if utc(journal["deadline"]) <= now and STAGES.index(current) < STAGES.index("accepted"):
        raise UpdateError("replacement exceeded its recorded deadline; recover the recorded old release")
    if stage == "accepted" and (journal.get("checks_passed") is not True or journal.get("checkpoint_healthy") is not True):
        raise UpdateError("acceptance requires healthy services and a usable retained-data checkpoint")
    return {**journal, "stage": stage, "updated_at": timestamp(now)}


def recovery_action(journal):
    stage = journal.get("stage")
    if stage not in STAGES:
        raise UpdateError("unknown journal stage; keep production fenced")
    if STAGES.index(stage) >= STAGES.index("accepted"):
        return "preserve-production-data"
    if STAGES.index(stage) < STAGES.index("stopped"):
        return "verify-old-release"
    if stage == "stopped":
        return "restart-recorded-old-release"
    return "restore-recorded-checkpoint-and-old-release"
