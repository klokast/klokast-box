"""Controller checks and execution of compiled resource plans."""
import atexit
import shutil
from contextlib import contextmanager
import fcntl
import json
import os
import shlex
import stat
import subprocess
import sys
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
                model.die('another VM update or provisioning operation holds the installation lock')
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


def run_shared_guests(
    command,
    compiled,
    magicdns_suffix,
    approved_commit="",
    requested_boxes=None,
    requested_roles=None,
    *,
    repo_root,
):
    boxes = compiler.selected_shared_guest_boxes(compiled, requested_boxes or [])
    roles = list(dict.fromkeys(requested_roles or model.SHARED_GUEST_ROLES))
    if not boxes:
        print("platform-resources: no configured shared guests; nothing to do")
        return

    run_root = RUN_ROOT
    run_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f"shared-guests-{command}-", dir=run_root))
    atexit.register(shutil.rmtree, tmp, ignore_errors=True)
    desired_json = json.dumps(
        compiler.attach_approved_commit(compiled, approved_commit), indent=2, sort_keys=True
    )
    vars_path = tmp / "extra-vars.yml"
    vars_payload = {
        "platform_shared_guest_operation": command,
        "platform_shared_guest_roles": roles,
        "platform_shared_guest_runtime_states": {
            box: (compiled["box_configs"][box].get("shared_guests") or {})
            for box in boxes
        },
        "platform_resources_approved_commit": approved_commit,
        "platform_resources_registry_sha512": compiled["registry_sha512"],
        "platform_resources_compiler_version": compiled["compiler_version"],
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
    subprocess.run(
        [
            "ansible-playbook",
            "-vv",
            *inventory_args,
            str(repo_root / "ansible" / "playbooks" / "44-vm-podman-guests-runtime.yml"),
            "--limit",
            ",".join(f"{box}-dom0" for box in boxes),
            "-e",
            f"@{vars_path}",
        ],
        cwd=repo_root,
        env=env,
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


def run_tailscale_ssh(host, remote_args, input_text=None, timeout=180, *, repo_root):
    remote_command = " ".join(shlex.quote(str(arg)) for arg in remote_args)
    subprocess.run(
        ["tailscale", "ssh", f"neo@{host}", remote_command],
        cwd=repo_root,
        input=input_text,
        text=True,
        timeout=timeout,
        check=True,
    )


def upload_tailscale_ssh_text(host, remote_path, content, timeout=120, *, repo_root):
    quoted_dir = shlex.quote(str(Path(remote_path).parent))
    quoted_path = shlex.quote(remote_path)
    run_tailscale_ssh(
        host,
        [
            "sh",
            "-c",
            f"umask 077 && mkdir -p {quoted_dir} && cat > {quoted_path}",
        ],
        input_text=content,
        timeout=timeout,
        repo_root=repo_root,
    )


def podman_resource_remote_script():
    return r"""set -eu
staging_dir="$1"
desired_path="$2"
helper_path="$3"
last_applied_path="$4"
mode="$5"
node_name="$6"
node_role="$7"
shift 7
case "$mode" in
  apply|verify|cleanup) ;;
  *) echo "invalid Platform resource staging action" >&2; exit 64 ;;
esac

# The controller uploads only these three files. Remove them on every exit,
# including a failed verification, without removing unexpected guest data.
stage_name=${staging_dir##*/}
case "$stage_name" in
  apply-*|verify-*) ;;
  *) echo "invalid Platform resource staging name" >&2; exit 64 ;;
esac
case "$stage_name" in
  *[!a-zA-Z0-9_-]*|'') echo "invalid Platform resource staging name" >&2; exit 64 ;;
esac
if [ "$staging_dir" != "/home/neo/.cache/klokast-platform-resources/$stage_name" ] ||
   [ "$desired_path" != "$staging_dir/desired.json" ] ||
   [ "$helper_path" != "$staging_dir/klokast-app-resources-reconcile" ] ||
   [ "$last_applied_path" != "$staging_dir/last-applied.json" ]; then
  echo "Platform resource staging paths differ" >&2
  exit 64
fi
for stage_parent in /home/neo/.cache /home/neo/.cache/klokast-platform-resources "$staging_dir"; do
  if [ -L "$stage_parent" ] || [ ! -d "$stage_parent" ]; then
    echo "Platform resource staging directory is unsafe" >&2
    exit 64
  fi
done
# Root runs only its own copy of the helper in root_dir; nothing is installed.
root_dir=
cleanup_stage() {
  rm -f -- "$desired_path" "$helper_path" "$last_applied_path"
  if ! rmdir -- "$staging_dir" 2>/dev/null; then
    echo "Platform resource staging directory has unexpected content; review its exact files" >&2
  fi
  if [ -n "$root_dir" ]; then
    doas -n rm -f -- "$root_dir/reconcile.py"
    doas -n rmdir -- "$root_dir" ||
      echo "Platform resource helper directory $root_dir has unexpected content; review its exact files" >&2
  fi
}
trap cleanup_stage 0
if [ "$mode" = "cleanup" ]; then
  exit 0
fi

if [ ! -x /usr/sbin/nft ] || [ ! -f /etc/nftables.nft ]; then
  echo "missing Podman VM firewall baseline on $(hostname); run the Podman host convergence workflow before platform-resources" >&2
  exit 42
fi

root_dir="$(doas -n mktemp -d /run/klokast-platform-resources-XXXXXX)"
doas -n install -o root -g root -m 0600 "$helper_path" "$root_dir/reconcile.py"
helper="$root_dir/reconcile.py"
doas -n install -d -o root -g root -m 0755 /etc/klokast/platform-resources

if [ "$mode" = "apply" ]; then
  apply_output="$(
    doas -n /usr/bin/python3 "$helper" \
      apply \
      --desired "$desired_path" \
      --node-name "$node_name" \
      --node-role "$node_role" \
      "$@"
  )"
  printf '%s\n' "$apply_output"
  changed="$(
    printf '%s\n' "$apply_output" |
    /usr/bin/python3 -c 'import json, sys; print("1" if json.load(sys.stdin).get("changed") else "0")'
  )"
  doas -n /usr/sbin/nft -c -f /etc/nftables.nft
  if [ "$changed" = "1" ]; then
    doas -n /usr/sbin/nft -f /etc/nftables.nft
  fi
  doas -n install -o root -g root -m 0644 "$desired_path" /etc/klokast/platform-resources/desired.json
  doas -n install -o root -g root -m 0644 "$last_applied_path" /etc/klokast/platform-resources/last-applied.json
  doas -n /usr/bin/python3 "$helper" \
    verify \
    --desired "$desired_path" \
    --node-name "$node_name" \
    --node-role "$node_role" \
    "$@"
else
  doas -n /usr/bin/python3 "$helper" \
    verify \
    --desired "$desired_path" \
    --node-name "$node_name" \
    --node-role "$node_role" \
    "$@"
fi

"""


def run_podman_resource_host(
    command,
    host,
    compiled,
    desired_json,
    approved_commit,
    scope_apps,
    run_id,
    *,
    repo_root,
):
    node_name, node_role = compiler.podman_host_node_role(host)
    staging_dir = f"/home/neo/.cache/klokast-platform-resources/{run_id}"
    desired_path = f"{staging_dir}/desired.json"
    helper_path = f"{staging_dir}/klokast-app-resources-reconcile"
    last_applied_path = f"{staging_dir}/last-applied.json"
    scope_args = [f"--scope-app={app}" for app in sorted(set(scope_apps or []))]

    try:
        upload_tailscale_ssh_text(host, desired_path, f"{desired_json}\n", repo_root=repo_root)
        upload_tailscale_ssh_text(
            host,
            helper_path,
            (repo_root / 'ansible/roles/app-resources/files/reconcile-app-resources.py').read_text(encoding="utf-8"),
            repo_root=repo_root,
        )
        if command == "apply":
            last_applied = {
                "approved_commit": approved_commit,
                "registry_sha512": compiled["registry_sha512"],
                "compiler": "platform-resources",
                "compiler_version": model.COMPILER_VERSION,
                "inventory_hostname": host,
            }
            upload_tailscale_ssh_text(
                host,
                last_applied_path,
                json.dumps(last_applied, indent=4, sort_keys=True) + "\n",
                repo_root=repo_root,
            )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        # No verifier has started yet. A failed upload can still leave a
        # partial file; retry only this exact staging directory if reachable.
        try:
            run_tailscale_ssh(
                host,
                ["sh", "-s", "--", staging_dir, desired_path, helper_path,
                 last_applied_path, "cleanup", node_name, node_role],
                input_text=podman_resource_remote_script(), timeout=30,
                repo_root=repo_root,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            print(f"platform-resources: staged upload cleanup could not reach {host}; review {staging_dir}", file=sys.stderr)
        raise

    run_tailscale_ssh(
        host,
        [
            "sh",
            "-s",
            "--",
            staging_dir,
            desired_path,
            helper_path,
            last_applied_path,
            command,
            node_name,
            node_role,
            *scope_args,
        ],
        input_text=podman_resource_remote_script(),
        timeout=240,
        repo_root=repo_root,
    )


def run_podman_resource_hosts(
    command,
    compiled,
    desired_json,
    approved_commit,
    scope_apps,
    run_id,
    *,
    repo_root,
):
    hosts = compiler.podman_resource_hosts(compiled, scope_apps)
    if not hosts:
        return
    for host in hosts:
        run_podman_resource_host(
            command,
            host,
            compiled,
            desired_json,
            approved_commit,
            scope_apps,
            run_id,
            repo_root=repo_root,
        )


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

    run_id = tmp.name

    def run_resource_playbook():
        resource_hosts = compiler.ansible_resource_hosts(compiled, scope_apps)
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

    def run_resource_targets():
        run_resource_playbook()
        run_podman_resource_hosts(
            command,
            compiled,
            desired_json,
            approved_commit,
            scope_apps,
            run_id,
            repo_root=repo_root,
        )

    if command == "apply":
        box_config_boxes = set((compiled.get("box_configs") or {}).keys())
        if compiler.router_resource_hosts(compiled, scope_apps) or (set(boxes) & box_config_boxes):
            run_router_topology_playbook()

    run_resource_targets()


