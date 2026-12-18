"""Controller checks and execution of compiled resource plans."""
import atexit
import shutil
from contextlib import contextmanager
import fcntl
import json
import os
import stat
import subprocess
import tempfile
import time
from pathlib import Path
import yaml

import platform_resource_model as model
import platform_resource_compiler as compiler


RUN_ROOT = Path('/run/klokast/platform-resources')


VM_UPDATE_INSTALL_LOCK = Path('/var/lib/klokast/updates/operation.lock')


def require_box_owner(*boxes):
    """Require that this controller owns each box; see doc/architecture.md#controller."""
    guard = os.environ.get("KLOKAST_CONTROLLER_GUARD", "/usr/local/sbin/klokast-controller-guard")
    if not os.path.exists(guard) or not os.access(guard, os.X_OK):
        model.die("the controller authority guard is missing: " + guard)
    if not boxes:
        model.die("the operation selects no box, so no controller owns it")
    for box in sorted(set(boxes)):
        result = subprocess.run([guard, "--require-box", box], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            model.die(f"this controller cannot change box {box}: {detail}")


def authority_boxes(compiled, scope_apps=None):
    """Return the boxes whose owner must run an apply of the selected apps.

    The owner of the active master box applies a multi-box app, until the app
    has one half per box; see doc/architecture.md#controller.
    """
    if not scope_apps:
        return compiler.boxes_for_scope(compiled)
    compiler.boxes_for_scope(compiled, scope_apps)
    boxes = set()
    for name in sorted(set(scope_apps)):
        app = compiled["apps"][name]
        master = (app.get("placement") or {}).get("active_master")
        boxes.update([master] if master else app.get("boxes") or [])
    return sorted(boxes)


def lock_holder(info, locks=Path('/proc/locks'), proc=Path('/proc')):
    """Name the process that holds an flock on the file of INFO, from /proc/locks."""
    try:
        for line in locks.read_text().splitlines():
            fields = line.split()
            if len(fields) < 6 or fields[1] != 'FLOCK':
                continue
            device, inode = fields[5].rsplit(':', 1)
            major, minor = (int(v, 16) for v in device.split(':'))
            if int(inode) == info.st_ino and os.makedev(major, minor) == info.st_dev:
                command = (proc / fields[4] / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace')
                return 'process ' + fields[4] + ' (' + ' '.join(command.split())[:300] + ')'
    except (OSError, ValueError) as error:
        return 'cannot name the holder from ' + str(locks) + ': ' + str(error)
    return 'no holder is listed in ' + str(locks)


@contextmanager
def vm_update_installation_lock(*, wait=False, waiting=None):
    """Hold the same fixed lock as signed updates through shared VM Apply.

    With WAIT, a busy lock is waited for. WAITING then runs about once each
    second until the lock is free; it can stop the wait with an exception.
    """
    try:
        parent = VM_UPDATE_INSTALL_LOCK.parent.lstat()
        descriptor = os.open(VM_UPDATE_INSTALL_LOCK, os.O_RDWR | os.O_NOFOLLOW)
    except OSError as error:
        model.die(f"shared VM update operation lock is unavailable: {error}")
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or
                parent.st_mode & 0o022 or not stat.S_ISREG(info.st_mode) or
                info.st_uid != 0 or info.st_gid != os.getgid() or info.st_nlink != 1 or
                stat.S_IMODE(info.st_mode) != 0o660):
            model.die('shared VM update operation lock has unsafe ownership or mode')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not wait:
                model.die('another VM update or provisioning operation holds the installation lock: ' +
                          lock_holder(info))
            if waiting is None:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            else:
                while True:
                    waiting()
                    time.sleep(1)
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        pass
        yield
    finally:
        os.close(descriptor)


def render_inventory(box, output_path, magicdns_suffix, box_configs=None, *, repo_root):
    extra_args = []
    config = (box_configs or {}).get(box) or {}
    dom0_bridge_ports = config.get("dom0_bridge_ports") or {}
    for bridge in sorted(dom0_bridge_ports):
        ports = dom0_bridge_ports[bridge]
        if ports:
            extra_args.extend(["--dom0-bridge-port", f"{bridge}={','.join(ports)}"])
    subprocess.run(
        [
            str(repo_root / "ansible" / "bin" / "render-node-inventory"),
            "--node",
            box,
            "--magicdns-suffix",
            magicdns_suffix,
            "--output",
            str(output_path),
            *extra_args,
        ],
        cwd=repo_root,
        check=True,
    )


def write_platform_resources_vars(vars_path, vars_payload, desired_json):
    vars_path.write_text(yaml.safe_dump(vars_payload, sort_keys=True), encoding="utf-8")
    with vars_path.open("a", encoding="utf-8") as handle:
        handle.write("platform_resources_desired_json: !unsafe |-\n")
        for line in desired_json.splitlines():
            handle.write(f"  {line}\n")


def _ansible_environment(*, repo_root):
    # The inventory sets the SSH host key options; see group_vars/all.yml.
    environment = os.environ.copy()
    environment["ANSIBLE_CONFIG"] = str(repo_root / "ansible" / "ansible.cfg")
    environment["ANSIBLE_ROLES_PATH"] = str(repo_root / "ansible" / "roles")
    return environment


def run_box_access(
    command, compiled, box, magicdns_suffix, approved_commit="", check_mode=False,
    *,
    repo_root,
):
    if command not in {"apply", "verify"}:
        model.die("box access operation must be apply or verify")
    selected = compiler.selected_box_access_box(compiled, [box])
    run_root = RUN_ROOT
    run_root.mkdir(parents=True, exist_ok=True)
    temporary = Path(
        tempfile.mkdtemp(prefix=f"box-access-{command}-", dir=run_root)
    )
    atexit.register(shutil.rmtree, temporary, ignore_errors=True)
    inventory_path = temporary / f"{selected}.yml"
    vars_path = temporary / "extra-vars.yml"
    render_inventory(
        selected,
        inventory_path,
        magicdns_suffix,
        compiled.get("box_configs"),
        repo_root=repo_root,
    )
    vars_payload = compiler.box_access_router_vars(compiled, selected)
    vars_payload["platform_box_access_operation"] = command
    vars_payload["platform_resources_approved_commit"] = approved_commit
    vars_payload["platform_resources_registry_sha512"] = compiled["registry_sha512"]
    vars_payload["platform_resources_compiler_version"] = compiled["compiler_version"]
    vars_path.write_text(
        yaml.safe_dump(vars_payload, sort_keys=True), encoding="utf-8"
    )
    environment = _ansible_environment(repo_root=repo_root)
    command_line = [
            "ansible-playbook",
            "-vv",
            "-i",
            str(repo_root / "ansible" / "execution-inventory" / "hosts"),
            "-i",
            str(inventory_path),
            str(repo_root / "ansible" / "playbooks" / "32-platform-box-access.yml"),
            "--limit",
            f"{selected}-router",
            "-e",
            f"@{vars_path}",
        ]
    if check_mode:
        command_line.append("--check")
    subprocess.run(
        command_line,
        cwd=repo_root,
        env=environment,
        check=True,
    )


def git_output(args, *, repo_root):
    try:
        return subprocess.check_output(
            ["git", *args], cwd=repo_root, text=True, stderr=subprocess.STDOUT
        ).strip()
    except subprocess.CalledProcessError as error:
        output = (error.output or "").strip()
        suffix = f": {output}" if output else ""
        model.die(f"git {' '.join(args)} failed{suffix}")


def assert_approved_commit(approved_commit, *, repo_root):
    # In development, source identity is audit metadata, not code admission.
    from platform_source import require_development
    require_development()
    if approved_commit and approved_commit != git_output(["rev-parse", "HEAD"], repo_root=repo_root):
        model.die("requested source identity differs from the development checkout")


def run_ansible(command, compiled, magicdns_suffix, approved_commit="", scope_apps=None, *, repo_root):
    scope_apps = sorted(set(scope_apps or []))
    compiled = compiler.attach_approved_commit(compiled, approved_commit)
    boxes = compiler.boxes_for_scope(compiled, scope_apps)
    if not boxes:
        print("platform-resources: no selected boxes; nothing to do")
        return
    if (
        not scope_apps
        and not compiled["app_vm_specs"]
        and not compiled.get("app_resource_effective_files")
        and not compiled.get("app_resource_cleanup_scopes")
        and not compiled.get("box_configs")
    ):
        print("platform-resources: no managed platform resources; nothing to apply")
        return

    run_root = RUN_ROOT
    run_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f"{command}-", dir=run_root))
    atexit.register(shutil.rmtree, tmp, ignore_errors=True)
    vars_path = tmp / "extra-vars.yml"
    desired_json = json.dumps(compiled, indent=2, sort_keys=True)
    vars_payload = {
        "app_resource_claims": compiled.get("app_resource_claims") or [],
        "app_resource_effective_files": compiled.get("app_resource_effective_files") or [],
        "app_resource_cleanup_scopes": compiled.get("app_resource_cleanup_scopes") or [],
        "platform_managed_iot_devices": compiled.get("managed_iot_devices") or [],
        "platform_resources_box_access": {
            box: (config.get("access") or model.default_box_access())
            for box, config in (compiled.get("box_configs") or {}).items()
        },
        "router_managed_dhcp_hosts": compiler.router_managed_dhcp_hosts(compiled),
        "platform_resources_approved_commit": approved_commit,
        "platform_resources_registry_sha512": compiled["registry_sha512"],
        "platform_resources_compiler_version": model.COMPILER_VERSION,
        "platform_resources_apply_scope_apps": scope_apps,
    }
    write_platform_resources_vars(vars_path, vars_payload, desired_json)

    inventory_args = ["-i", str(repo_root / "ansible" / "execution-inventory" / "hosts")]
    for box in boxes:
        inventory_path = tmp / f"{box}.yml"
        render_inventory(
            box,
            inventory_path,
            magicdns_suffix,
            compiled.get("box_configs"),
            repo_root=repo_root,
        )
        inventory_args.extend(["-i", str(inventory_path)])

    env = _ansible_environment(repo_root=repo_root)

    resource_playbook = (
        repo_root
        / "ansible"
        / "playbooks"
        / ("80-platform-resources.yml" if command == "apply" else "81-platform-resources-verify.yml")
    )
    router_topology_playbook = repo_root / "ansible" / "playbooks" / "31-vm-router.yml"

    def run_router_topology_playbook():
        subprocess.run(
            [
                "ansible-playbook",
                "-vv",
                *inventory_args,
                str(router_topology_playbook),
                "--limit",
                ",".join(boxes),
                "-e",
                f"@{vars_path}",
            ],
            cwd=repo_root,
            env=env,
            check=True,
        )

    def run_resource_playbook():
        resource_hosts = compiler.resource_hosts_for_scope(compiled, scope_apps)
        resource_limit = ",".join(resource_hosts)
        if not resource_limit:
            print("platform-resources: no selected Ansible resource hosts; nothing to do")
            return
        subprocess.run(
            [
                "ansible-playbook",
                "-vv",
                *inventory_args,
                str(resource_playbook),
                "--limit",
                resource_limit,
                "-e",
                f"@{vars_path}",
            ],
            cwd=repo_root,
            env=env,
            check=True,
        )


    if command == "apply":
        box_config_boxes = set((compiled.get("box_configs") or {}).keys())
        if compiler.router_resource_hosts(compiled, scope_apps) or (set(boxes) & box_config_boxes):
            run_router_topology_playbook()

    run_resource_playbook()


