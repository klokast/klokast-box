"""VM discovery, assignment inspection and verification."""
import fcntl
import functools
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from platform_updates import LEGACY_RELEASE_KIND, REPORT_KIND, UpdateError, assess_host, digest, no_application_release, findings, fresh, parse_apk_database, timestamp, unique_object, VERIFY_AGE
from platform_update_metadata import collect_branch, compare_versions
import vm_storage_inventory
import vm_retention
import vm_supervised_probe
import platform_source
from platform_update_runtime import REPO, APPROVED_REPO, STATE, CACHE, MAP, PROFILE, RETENTION_CATALOGS, HOST, now, load, optional, write, command, require_controller

def selected_targets():
    return tuple((box, role) for box in sorted(platform_source.snapshot()['instance']['boxes'])
                 for role in ('bak', 'dmz', 'iot'))


def targets_from_map(mapping):
    """Inventory every configured or observed Xen VM; never start a stopped VM."""
    targets = {}
    for box, data in sorted(mapping["boxes"].items()):
        if not HOST.fullmatch(box):
            raise UpdateError("mapper contains an invalid box name")
        for role in ("router", "bak", "dmz", "iot", "ops"):
            machine = data.get("machines", {}).get(role)
            if machine is not None or role != "ops":
                targets[box + "-" + role] = {"box": box, "role": role}
        for host, entry in data.get("app_vms", {}).items():
            targets[host] = {"box": box, "role": "dedicated", "app": entry.get("app")}
        xen = data.get("dom0", {}).get("xen", {})
        for entry in xen.get("domains", []):
            guest = entry.get("name", "")
            if guest == "Domain-0":
                continue
            host = box + "-" + guest
            targets.setdefault(host, {"box": box, "role": "unknown"})
        for name in xen.get("config_files", []):
            guest = Path(name).stem
            targets.setdefault(box + "-" + guest, {"box": box, "role": "unknown"})
        for host, target in targets.items():
            if target["box"] != box:
                continue
            guest = host[len(box) + 1:]
            target["runtime"] = "unknown"
            if xen.get("available") is True:
                target["runtime"] = "running" if any(v.get("name") == guest for v in xen.get("domains", [])) else "stopped"
    if not targets or any(not HOST.fullmatch(host) for host in targets):
        raise UpdateError("mapper VM inventory is empty or contains invalid names")
    return targets


# Keep these SSH settings equal to ansible/inventory-policy/group_vars/all.yml.
HOST_KEY_ARGS = ("-o StrictHostKeyChecking=yes -o UpdateHostKeys=no -o UserKnownHostsFile=/dev/null "
                 "-o GlobalKnownHostsFile=/dev/null -o 'KnownHostsCommand=/usr/local/bin/platform-known-hosts %H'")
SAME_BOX_HOP_GUESTS = ("air", "bak", "dmz", "iot", "vpn-egress")


def ssh_args(host, target, targets, suffix):
    """Check host keys from the Tailnet map; reach a remote guest through its same-box ops."""
    args = HOST_KEY_ARGS + " -o ConnectTimeout=8 -o ConnectionAttempts=1 -o ServerAliveInterval=5 -o ServerAliveCountMax=2"
    box = target.get("box")
    hop = str(box) + "-ops"
    if (box and host[len(box) + 1:] in SAME_BOX_HOP_GUESTS
            and targets.get(hop, {}).get("runtime") == "running"
            and socket.gethostname().split(".")[0] != hop):
        args += (' -o ProxyCommand="ssh ' + HOST_KEY_ARGS.replace("%H", "%%H") +
                 ' -o BatchMode=yes -l smith -W [%h]:%p ' + hop + "." + suffix + '"')
    return args


def collect_facts(targets, directory, log, suffix):
    if not isinstance(suffix, str) or not re.fullmatch(r"[a-z0-9.-]+\.ts\.net", suffix):
        raise UpdateError("the verified Platform map has no valid Tailnet DNS suffix")
    hosts = {}
    for host, target in targets.items():
        if target["runtime"] != "running":
            continue
        hosts[host] = {"ansible_host": host + "." + suffix, "ansible_user": "smith" if target["role"] == "ops" else "neo",
                       "vm_update_shared_storage": target['role'] in ('bak', 'dmz', 'iot'),
                       "ansible_become_method": "doas", "ansible_become_flags": "-n",
                       "ansible_python_interpreter": "/usr/bin/python3",
                       "ansible_ssh_common_args": ssh_args(host, target, targets, suffix),
                       "ansible_timeout": 15}
        if host == socket.gethostname().split(".")[0]:
            hosts[host]["ansible_connection"] = "local"
    if not hosts:
        return
    inventory = directory / "inventory.json"
    write(inventory, {"all": {"hosts": hosts}})
    arguments = directory / "arguments.json"
    write(arguments, {"vm_update_fact_dir": str(directory)})
    command(["ansible-playbook", "-vv", "-i", inventory,
             REPO / "ansible/playbooks/74-platform-update-scan.yml", "-e", "@" + str(arguments)], timeout=600, log=log)


def scan(refresh=True):
    require_controller()
    if not STATE.is_dir() or not CACHE.is_dir():
        raise UpdateError("install the platform-update-discovery Ansible role before scanning")
    with (STATE / "scan.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise UpdateError("another discovery operation holds the installation lock") from error
        started = now()
        report = {"kind": REPORT_KIND, "generated_at": timestamp(started), "hosts": [], "findings": [],
                  "source_controller": socket.gethostname(), "profile_sha512": digest(load(PROFILE)),
                  "implementation_commit": command(["git", "-C", REPO, "rev-parse", "HEAD"]).strip(),
                  "complete": False}
        # Invalidate the prior report before any remote or metadata work starts.
        write(STATE / "current.json", {**report, "findings": [findings("discovery.incomplete", "Discovery has started but has not completed.", "critical")]})
        with (STATE / "scan.log").open("w") as log:
            try:
                # The mapper can emit a partial report after an Ansible source
                # failure. Check the authoritative reader independently first.
                command(["/usr/local/sbin/platform-inventory", "--list"])
                if refresh:
                    command([APPROVED_REPO / "ansible/bin/platform-map", "refresh", "--remote-scope", "dom0"], timeout=600, log=log)
                mapping = load(MAP)
                if not fresh(mapping.get("generated_at"), now(), VERIFY_AGE):
                    raise UpdateError("the Platform map is stale; refresh it on the platform owner")
                targets = targets_from_map(mapping)
                if any(v["runtime"] == "unknown" for v in targets.values()):
                    report["findings"].append(findings("inventory.runtime-unknown", "Xen inventory is incomplete; configured or running VMs may be missing.", "critical"))
                profile = load(PROFILE)
                retention_catalogs = [load(path) for path in RETENTION_CATALOGS]
                facts = {}
                with tempfile.TemporaryDirectory(prefix="facts-", dir=STATE) as work:
                    directory = Path(work)
                    try:
                        collect_facts(targets, directory, log, mapping.get("tailnet", {}).get("magicdns_suffix"))
                    except UpdateError:
                        report["findings"].append(findings("inventory.partial", "VM collection failed for one or more targets.", "critical"))
                    for host, target in targets.items():
                        fact = optional(directory / (host + ".json"))
                        if fact:
                            fact.update(target)
                            # Controller time bounds the collection. Guest clock drift
                            # stays visible without granting freshness to old files.
                            fact["guest_observed_at"] = fact["observed_at"]
                            fact["observed_at"] = timestamp(now())
                            release = fact.get("os", {}).get("version_id", "").split(".")
                            fact["branch"] = "v" + ".".join(release[:2]) if len(release) >= 2 else ""
                            try:
                                fact["packages"] = parse_apk_database(fact.pop("apk_database", ""))
                            except UpdateError:
                                fact["packages"] = {}
                        facts[host] = fact
                metadata = {}
                branches = sorted({v["branch"] for v in facts.values() if v and v.get("os", {}).get("id") == "alpine" and re.fullmatch(r"v[0-9]+\.[0-9]+", v.get("branch", ""))})
                for branch in branches:
                    print("platform-update: verify official repository metadata for " + branch, file=sys.stderr)
                    metadata[branch] = collect_branch(branch, CACHE, profile, now())
                compare = functools.lru_cache(maxsize=16384)(compare_versions)
                for host, target in sorted(targets.items()):
                    result = assess_host(host, facts[host], metadata, profile["packages"], compare, now())
                    if result['profile'] == 'shared-alpine-v1':
                        result['storage_assessment'] = vm_storage_inventory.assess(facts[host], retention_catalogs, host)
                        result['findings'].extend(result['storage_assessment']['findings'])
                        result['host_assessment'] = vm_storage_inventory.assess_host_data(facts[host], host)
                        result['findings'].extend(result['host_assessment']['findings'])
                    result["target"] = target
                    if target["runtime"] == "stopped":
                        result["findings"] = [v for v in result["findings"] if v["code"] != "inventory.unknown"]
                        result["findings"].append(findings("replacement.stopped", "VM is stopped; replacement is deferred until an approved start.", scope=host))
                    report["hosts"].append(result)
                # Keep raw official evidence separate from the concise report.
                write(STATE / "metadata.json", metadata)
                report["metadata_sha512"] = digest(metadata)
                report["complete"] = True
            except (UpdateError, KeyError, ValueError, TypeError) as error:
                report["findings"].append(findings("discovery.failed", str(error), "critical"))
            report["generated_at"] = timestamp(now())
            write(STATE / "current.json", report)
    return report


def retention_report():
    require_controller()
    commit = command(['git', '-C', REPO, 'rev-parse', 'HEAD']).strip()
    helper = ['/usr/local/sbin/platform-source', 'retention']

    def read_source():
        try:
            return json.loads(command(helper, timeout=900), object_pairs_hook=unique_object)
        except UpdateError as error:
            raise UpdateError('retention source verification failed; inspect platform-source retention on this controller; the installed reader must validate Instance') from error

    source = read_source()
    report = vm_retention.report(source, optional(STATE / 'current.json'),
                                 [load(path) for path in RETENTION_CATALOGS], commit, now())
    if read_source() != source or command(['git', '-C', REPO, 'rev-parse', 'HEAD']).strip() != commit:
        raise UpdateError('retention authority or public source changed during reporting')
    return report


def dom0_assignment_status(box, role):
    """Read the protected dom0 selection through its installed validator."""
    if (box, role) not in selected_targets():
        raise UpdateError('assignment inspection is limited to selected shared VMs')
    script = 'doas /usr/local/sbin/vm-update-transaction assignment-status --role ' + role + '\n'
    try:
        response = subprocess.run(['tailscale', 'ssh', 'neo@' + box + '-dom0', 'sh', '-s'],
                                  input=script, text=True, capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise UpdateError('protected dom0 assignment reader on ' + box + '-dom0 could not run: ' + str(error)) from error
    if response.returncode or not 0 < len(response.stdout) <= 65536:
        import command_failure
        raise UpdateError('protected dom0 assignment reader on ' + box + '-dom0 failed or returned no output or more than 64 KiB ('
                          + command_failure.detail(response) + ')')
    try:
        result = json.loads(response.stdout, object_pairs_hook=unique_object)
    except (ValueError, TypeError) as error:
        raise UpdateError('protected dom0 assignment reader returned invalid JSON') from error
    basic = {'kind', 'role', 'managed'}
    common = {'operation_id', 'request_sha512', 'stage', 'selection',
              'release_sha512', 'engine_commit', 'profile'}
    selected = {'vm_uuid', 'boot_configuration', 'disks', 'artifacts', 'autostart',
                'runtime', 'configuration_sha512', 'configuration_drift',
                'autostart_drift'}
    if (not isinstance(result, dict) or result.get('kind') != 'klokast.vm-boot-assignment.v1' or
            result.get('role') != role or type(result.get('managed')) is not bool):
        raise UpdateError('protected dom0 assignment has an invalid contract')
    if result['managed'] is False:
        if set(result) != basic:
            raise UpdateError('unmanaged dom0 assignment contains unexpected fields')
        return result
    stage, choice = result.get('stage'), result.get('selection')
    if not isinstance(stage, str):
        raise UpdateError('protected dom0 assignment has an invalid stage')
    expected_choice = ('accepted' if stage in {'accepted', 'complete'} else
                       'recorded-previous' if stage in {'adopted', 'recovered'} else 'pending')
    if (stage not in {'adopted', 'armed', 'stopping', 'stopped', 'starting', 'booted', 'tested',
                      'recovering', 'accepted', 'complete', 'recovered', 'recovery-failed'} or
            choice != expected_choice or
            set(result) != basic | common | (selected if choice != 'pending' else set()) or
            not isinstance(result.get('operation_id'), str) or
            not re.fullmatch(r'[0-9a-f]{24}', result['operation_id']) or
            not isinstance(result.get('request_sha512'), str) or
            not re.fullmatch(r'[0-9a-f]{128}', result['request_sha512']) or
            not isinstance(result.get('engine_commit'), str) or
            not re.fullmatch(r'[0-9a-f]{40}', result['engine_commit']) or
            (result.get('release_sha512') is not None and
             (not isinstance(result['release_sha512'], str) or
              not re.fullmatch(r'[0-9a-f]{128}', result['release_sha512']))) or
            (result.get('profile') is None) != (result.get('release_sha512') is None) or
            (result.get('profile') is not None and result.get('profile') != 'shared-alpine-v1')):
        raise UpdateError('protected dom0 assignment has an invalid contract')
    if choice != 'pending':
        if (type(result['autostart']) is not bool or
                (not isinstance(result['runtime'], str) or
                 result['runtime'] not in {'running', 'stopped'}) or
                type(result['configuration_drift']) is not bool or
                type(result['autostart_drift']) is not bool or
                not isinstance(result['configuration_sha512'], str) or
                not re.fullmatch(r'[0-9a-f]{128}', result['configuration_sha512']) or
                not isinstance(result['disks'], dict) or
                not isinstance(result['artifacts'], dict) or
                not isinstance(result['boot_configuration'], dict)):
            raise UpdateError('protected dom0 assignment has incomplete selected disk evidence')
    return result


def assignment_summary():
    """Report only selected targets; absent and drifting assignments stay critical."""
    entries, problems = [], []
    for box, role in selected_targets():
        host = box + '-' + role
        try:
            entry = dom0_assignment_status(box, role)
        except UpdateError as error:
            entries.append({'host': host, 'status': 'reader-unavailable'})
            problems.append(findings('assignment.reader-unavailable', str(error), 'critical', host))
            continue
        entries.append({'host': host, 'status': 'managed' if entry['managed'] else 'unmanaged',
                        'assignment': entry})
        if not entry['managed']:
            problems.append(findings('assignment.unmanaged', 'Selected VM has no accepted disk assignment.',
                                     'critical', host))
        elif entry['stage'] != 'complete' or entry['release_sha512'] is None:
            problems.append(findings('assignment.incomplete', 'Selected VM has no completed accepted release.',
                                     'critical', host))
        elif (entry['configuration_drift'] or entry['autostart_drift'] or
              entry['runtime'] != 'running'):
            problems.append(findings('assignment.drift', 'Selected VM differs from its accepted boot assignment.',
                                     'critical', host))
    return entries, problems


def accepted_release(assignment):
    """A protected dom0 assignment supplies the digest, never discovery state."""
    wanted = assignment['release_sha512']
    if not isinstance(wanted, str) or not re.fullmatch(r'[0-9a-f]{128}', wanted):
        raise UpdateError('accepted assignment has no release identity')
    for path in sorted((STATE / 'builds').glob('*/release-evidence.json')):
        release = load(path)
        if release.get('release_sha512') != wanted:
            continue
        if digest({k: v for k, v in release.items() if k != 'release_sha512'}) != wanted:
            raise UpdateError('accepted release evidence checksum differs')
        inputs = load(path.with_name('inputs.json'))
        candidate = load(path.with_name('candidate.json'))
        boot = candidate.get('boot_test', {})
        if release != no_application_release(inputs, candidate, boot.get('openrc_test', {}),
                                               boot.get('personalized_test', {}),
                                               legacy=release.get('kind') == LEGACY_RELEASE_KIND):
            raise UpdateError('accepted release differs from its package and test evidence')
        return release
    raise UpdateError('accepted release evidence is missing from the controller')


def verify_accepted():
    """Read fresh boot assignments, packages, running kernel and required services."""
    require_controller()
    write(STATE / 'verification.json', {
        'kind': 'klokast.vm-update-verification.v1', 'generated_at': timestamp(now()),
        'verified': False, 'assignments': [],
        'findings': [findings('release.incomplete', 'Accepted release verification has not completed.', 'critical')]})
    entries, problems = assignment_summary()
    for item in entries:
        host = item['host']
        assignment = item.get('assignment', {})
        if (assignment.get('stage') != 'complete' or assignment.get('runtime') != 'running' or
                assignment.get('configuration_drift') or assignment.get('autostart_drift')):
            continue
        try:
            release = accepted_release(assignment)
            box, role = host.rsplit('-', 1)
            import vm_service_updates
            import vm_service_probe
            service = vm_service_updates.step(box,role,'status')['installed']
            if service:
                if service['requested_configuration']['image_evidence'] != {'kernel_release':release['kernel_release'],'packages_sha512':digest(release['packages'])}:
                    raise UpdateError('service image evidence differs from its accepted release')
                actual = vm_service_probe.probe(box,role)
                checks = vm_service_probe.verify(service['requested_configuration']['before'],actual,service,unfinished=False)
            else:
                actual = vm_supervised_probe.probe(host)
                checks = {
                    'packages': actual['packages_sha512'] == digest(release['packages']),
                    'kernel': actual['kernel'] == release['kernel_release'] and actual['modules_present'] is True,
                    'boot_assignment': actual['xen_uuid'] == assignment['vm_uuid'],
                    'management': actual['hostname'] == host and actual['tailscale_online'] is True,
                    'services': actual['rootless_podman'] is True and actual['firewall_valid'] is True,
                    'retained_data': actual['retained_mounted'] is True and actual['retained_state_private'] is True,
                    'no_application': all(actual[key] == [] for key in ('containers', 'images', 'volumes')),
                }
            if dom0_assignment_status(box, role) != assignment:
                raise UpdateError('boot assignment changed during verification')
            item['checks'] = checks
            for key, passed in checks.items():
                if not passed:
                    problems.append(findings('release.' + key, 'Accepted VM failed ' + key + ' verification.', 'critical', host))
        except (UpdateError, RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            problems.append(findings('release.unverified', str(error), 'critical', host))
    result = {'kind': 'klokast.vm-update-verification.v1', 'generated_at': timestamp(now()),
              'verified': not problems, 'assignments': entries, 'findings': problems}
    write(STATE / 'verification.json', result)
    return result
