"""Freeze verified Alpine package inputs without installing controller packages.

This module creates evidence and a build payload. It cannot activate a release
or authorize a Xen operation. All paths are controller-local staging paths.
"""

import alpine_mirrors
import command_failure
import hashlib
import json
import io
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import gzip
import tempfile

from platform_updates import UpdateError, branch_number, canonical, digest, unique_object

KIND = "klokast.vm-template-inputs.v1"
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9+_.-]*")
VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9+_.~-]*")
HASH = re.compile(r"[0-9a-f]{128}")
KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9@+_.-]*\.pub")
MAX_PACKAGE = 512 * 1024 * 1024
MAX_INPUTS = 2 * 1024 * 1024 * 1024
MAX_PACKAGES = 512
# The fixed build job runs only these packages and their dependencies. Every
# package closure contains them, so the builder does not grow with the image
# content. A profile need not name a package that another one already pulls in.
BUILDER = frozenset({"linux-virt", "python3", "e2fsprogs", "mkinitfs"})
ORIGIN = "https://dl-cdn.alpinelinux.org/alpine"


def untagged(name):
    """The package name of a world entry: an app image can tag a name for Alpine edge/testing."""
    return name.removesuffix(alpine_mirrors.TESTING) if isinstance(name, str) else name


def check_tags(world, expected_profile):
    """Return True if WORLD tags a package; only a connector image can."""
    tagged = any(isinstance(name, str) and name.endswith(alpine_mirrors.TESTING) for name in world)
    if tagged and expected_profile != 'app-alpine-v1':
        raise UpdateError('only a connector image can take a package of Alpine edge/testing')
    return tagged


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def regular(path, maximum):
    path = Path(path)
    return not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= maximum


def sha512(path):
    value = hashlib.sha512()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


class MirrorError(UpdateError):
    """A download from the selected Alpine mirror failed."""


APK_APPLETS = frozenset({'add', 'del', 'fetch', 'index', 'info', 'mkpkg', 'update', 'verify', 'version'})


def invoke(argv, *, cwd=None, timeout=900):
    downloading = str(argv[0]) == '/sbin/apk' and any(v in argv for v in ('update', 'fetch')) and '--no-network' not in argv
    failure = MirrorError if downloading else UpdateError
    try:
        environment = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"}
        if downloading and 'fetch' in argv:
            result = alpine_mirrors.fetch_packages(argv, cwd, timeout, environment)
        else:
            result = subprocess.run([str(v) for v in argv], cwd=cwd, timeout=timeout,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, env=environment)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise failure("template input command " + command_name(argv) + " failed: " +
                      command_failure.detail(error)) from error
    if result.returncode:
        # The native text names the cause. detail() replaces control characters,
        # so untrusted package text cannot change the terminal of the reader.
        raise failure("template input command " + command_name(argv) + " failed: " +
                      command_failure.detail(result))
    return result.stdout


def command_name(argv):
    """Name the program and, for APK, its applet; package lists can be long."""
    applet = next((str(v) for v in argv[1:] if str(v) in APK_APPLETS), None) if str(argv[0]) == '/sbin/apk' else None
    return str(argv[0]) + (' ' + applet if applet else '')


def package_info(path):
    """Read one bounded identity record after native APK signature verification.

    APK v3 is deliberately refused until its native manifest format is wired
    into the complete build path. No archive member is extracted by Python.
    """
    path = Path(path)
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= MAX_PACKAGE:
        raise UpdateError("package input is not a bounded regular file")
    try:
        # gzip.GzipFile follows APK's concatenated gzip members. tarfile's own
        # streaming gzip adapter stops after the first (signature) member.
        with gzip.open(path, "rb") as compressed, tarfile.open(fileobj=compressed, mode="r|", ignore_zeros=True) as archive:
            found = []
            # Streaming iteration avoids allocating an unbounded member list.
            expanded = 0
            for index, member in enumerate(archive):
                expanded += member.size
                if index > 100000 or expanded > 4 * 1024 * 1024 * 1024:
                    raise UpdateError("package archive has too many members")
                if member.name == ".PKGINFO":
                    if not member.isfile() or member.size > 128 * 1024:
                        raise UpdateError("package identity has an unsafe archive entry")
                    found.append(archive.extractfile(member).read().decode("utf-8"))
            if len(found) != 1:
                raise UpdateError("package has no unique identity record")
    except (tarfile.TarError, UnicodeError, OSError) as error:
        raise UpdateError("package format is unsupported or unreadable") from error
    return found[0]


def read_package(path):
    path = Path(path)
    fields = {}
    for line in package_info(path).splitlines():
        key, separator, value = line.partition(" = ")
        if separator and key in {"pkgname", "pkgver", "arch", "origin"}:
            if key in fields:
                raise UpdateError("package has duplicate identity fields")
            fields[key] = value
    if (not NAME.fullmatch(fields.get("pkgname", "")) or
            not VERSION.fullmatch(fields.get("pkgver", "")) or
            not NAME.fullmatch(fields.get("origin", fields.get("pkgname", ""))) or
            fields.get("arch") not in {"x86_64", "noarch"}):
        raise UpdateError("package identity or architecture is invalid")
    filename = fields["pkgname"] + "-" + fields["pkgver"] + ".apk"
    if path.name != filename:
        raise UpdateError("package filename does not match its signed identity")
    return {"name": fields["pkgname"], "version": fields["pkgver"],
            "origin": fields.get("origin", fields["pkgname"]), "architecture": fields["arch"],
            "file": "packages/" + filename, "bytes": path.stat().st_size, "sha512": sha512(path)}


def builder_packages(directory, manifest, tools):
    """Select the frozen packages that the named tools need to run.

    The frozen set is one complete solver result, so each dependency name has
    a provider in it. Version constraints were already resolved by native APK.
    """
    depends, providers = {}, {}
    for record in manifest["packages"]:
        depends[record["name"]], provided = [], [record["name"]]
        for line in package_info(Path(directory) / record["file"]).splitlines():
            key, separator, value = line.partition(" = ")
            # "busybox>=1.37", "so:libz.so.1=1.4": the name precedes the operator.
            name = re.split("[<>=~]", value, maxsplit=1)[0]
            if separator and key == "depend" and not name.startswith("!"):
                depends[record["name"]].append(name)
            elif separator and key == "provides":
                provided.append(name)
        for name in provided:
            providers.setdefault(name, set()).add(record["name"])
    if not set(tools) <= set(depends):
        raise UpdateError("frozen package set lacks a builder tool")
    selected, pending = set(), sorted(tools)
    while pending:
        package = pending.pop()
        if package in selected:
            continue
        selected.add(package)
        for name in depends[package]:
            if name not in providers:
                # Dependency text is untrusted. Name only the verified package.
                raise UpdateError("frozen package set lacks a dependency of " + package)
            pending.extend(sorted(providers[name]))
    return [record for record in manifest["packages"] if record["name"] in selected]


def reuse_local_packages(resolver, keys, indexes, packages, world, cache_root):
    """Let native APK check old local bytes against today's signed indexes.

    Only complete, verified native fetch outputs enter packages. Missing or
    damaged cache files are fetched normally afterwards. No old index is used.
    """
    if cache_root is None:
        return 0
    candidates = {}
    for previous in sorted([*Path(cache_root).glob('packages/*'), *Path(cache_root).glob('build-*/inputs/packages')]):
        if previous == packages or previous.is_symlink():
            continue
        for path in previous.glob('*.apk'):
            if regular(path, MAX_PACKAGE) and NAME.fullmatch(path.name):
                candidates.setdefault(path.name, path)
    if not candidates:
        return 0
    with tempfile.TemporaryDirectory(prefix='local-apk-', dir=resolver.parent) as temporary:
        root = Path(temporary)
        repositories = []
        for index, archive in enumerate(indexes):
            repository = root / str(index)
            architecture = repository / 'x86_64'
            architecture.mkdir(parents=True)
            # These bytes were just authenticated by APK from the upstream origin.
            shutil.copyfile(archive, architecture / 'APKINDEX.tar.gz')
            for name, path in candidates.items():
                (architecture / name).symlink_to(path.resolve())
            repositories.append(str(repository))
        config = root / 'repositories'
        config.write_text('\n'.join(repositories) + '\n')
        cache = root / 'cache'; cache.mkdir()
        before = len(list(packages.glob('*.apk')))
        try:
            # Do not use --link: native fetch must verify the package identity
            # against the current index before it publishes a complete file.
            invoke(['/sbin/apk', '--root', resolver, '--arch', 'x86_64',
                    '--keys-dir', keys, '--repositories-file', config,
                    '--cache-dir', cache, '--no-network', '--no-progress',
                    'fetch', '--recursive', '--output', packages, *sorted(world)], timeout=180)
        except UpdateError:
            # A partial cache is normal. The mandatory upstream fetch below
            # fills every missing dependency and all archives are verified again.
            pass
        return len(list(packages.glob('*.apk'))) - before


def retain_packages(cache_root, directory, records):
    """Keep one copy of each frozen package for later builds on this controller.

    A copy stays until a build freezes another version of the same package.
    A later build uses a copy only through reuse_local_packages, thus native
    APK checks it against the signed index of that build.
    """
    store = Path(cache_root) / 'packages'
    try:
        for record in records:
            source = Path(directory) / record['file']
            target = store / record['name'] / source.name
            if store.is_symlink() or target.parent.is_symlink():
                raise UpdateError('retained package directory is a symlink')
            target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            for other in target.parent.iterdir():
                if other.name != target.name:
                    other.unlink()
            if not regular(target, MAX_PACKAGE) or target.stat().st_size != record['bytes']:
                partial = target.with_name(target.name + '.partial')
                shutil.copyfile(source, partial)
                os.replace(partial, target)
    except OSError as error:
        raise UpdateError('cannot keep packages for later builds under ' + str(store) + ': ' +
                          (error.strerror or type(error).__name__)) from error


def freeze(directory, profile, branch, engine_commit, *, key_root=Path("/etc/apk/keys"),
           expected_profile, apk_network_timeout=None,
           component_resolver=None, cache_root=None, mirror=ORIGIN):
    """Use a new empty resolver root and native solver; never reuse stale indexes."""
    branch_number(branch)
    if not re.fullmatch(r"[0-9a-f]{40}", engine_commit or ""):
        raise UpdateError("template inputs require the exact engine commit")
    if apk_network_timeout is not None and (type(apk_network_timeout) is not int or
                                            not 1 <= apk_network_timeout <= 30):
        raise UpdateError("template APK network timeout is invalid")
    if (not isinstance(profile, dict) or profile.get("kind") != "klokast.vm-template-profile.v1" or
            expected_profile not in {"dom0-alpine-v1", "router-alpine-v2", "router-alpine-v3", "air-alpine-v1", "ops-alpine-v1", "vpn-egress-alpine-v1", "app-alpine-v1"} or
            profile.get("profile") != expected_profile or
            profile.get("architecture") != "x86_64" or profile.get("repository_origin") != ORIGIN or
            profile.get("repositories") != ["main", "community"]):
        raise UpdateError("template profile has unsupported repositories or architecture")
    world = profile.get("packages")
    required = set(BUILDER)
    required |= ({"linux-lts", "linux-firmware-none", "squashfs-tools", "kmod", "alpine-conf"}
                 if expected_profile == 'dom0-alpine-v1' else
                 # The router needs the full ip command of iproute2-minimal, for
                 # example for `ip rule ... ipproto tcp dport`.
                 {"dhcpcd", "dnsmasq", "nftables", "iproute2-minimal", "openssh" if expected_profile=='router-alpine-v2' else 'openssh-keygen'}
                 if expected_profile in ("router-alpine-v2", "router-alpine-v3") else
                 {"ca-certificates"} if expected_profile == 'app-alpine-v1' else
                 # The runner uses Git over SSH. The Claude Code binary is
                 # extracted outside APK and links libgcc and libstdc++.
                 {"openresolv", "git", "openssh-client-default", "openssh-keygen", "libgcc", "libstdc++"}
                 if expected_profile == 'air-alpine-v1' else
                 {"openresolv"} if expected_profile == 'vpn-egress-alpine-v1' else
                 # ops_network_guest.py reads `ip -j` JSON, which BusyBox ip does not give.
                 {"podman", "openresolv", "iproute2-minimal"} if expected_profile == 'ops-alpine-v1' else
                 {"podman", "openresolv"})
    if (not isinstance(world, list) or not world or
            any(not matches(NAME, untagged(v)) for v in world) or len(world) != len(set(world)) or
            len(world) != len({untagged(v) for v in world})):
        raise UpdateError("template profile package set is invalid")
    testing = check_tags(world, expected_profile)
    if {'tailscale', 'tailscale-openrc'} & set(world):
        raise UpdateError('upstream Tailscale must not be requested from Alpine APK')
    if not callable(component_resolver):
        raise UpdateError('VM template requires the upstream Tailscale resolver')
    if expected_profile == 'air-alpine-v1' and 'podman' in world:
        raise UpdateError('runner profile must not include a container runtime')
    directory = Path(directory)
    # A caller must allocate a fresh directory. Failed work is never published.
    if directory.exists() or directory.is_symlink():
        raise UpdateError("refusing to reuse an existing template input directory")
    directory.mkdir(mode=0o700)
    resolver = directory / "resolver"
    keys = directory / "keys"
    packages = directory / "packages"
    for path in (resolver / "etc/apk", resolver / "lib/apk/db", resolver / "var/cache/apk", keys, packages):
        path.mkdir(parents=True, mode=0o700)
    (resolver / "lib/apk/db/installed").touch()
    (resolver / "etc/apk/world").touch()
    repositories = alpine_mirrors.repositories(mirror, branch, testing)
    repo_file = resolver / "etc/apk/repositories"
    repo_file.write_text("\n".join(repositories) + "\n")
    key_hashes = {}
    for key in sorted(Path(key_root).glob("*.pub")):
        if key.is_symlink() or not key.is_file() or key.stat().st_size > 16384:
            raise UpdateError("installed APK signing key is unsafe")
        shutil.copyfile(key, keys / key.name)
        key_hashes[key.name] = sha512(keys / key.name)
    if not key_hashes:
        raise UpdateError("installed Alpine signing keys are missing")
    options = ["/sbin/apk", "--root", resolver, "--arch", "x86_64", "--keys-dir", keys,
               "--repositories-file", repo_file, "--cache-dir", resolver / "var/cache/apk", "--no-progress"]
    if apk_network_timeout is not None:
        options.extend(["--timeout", str(apk_network_timeout)])
    invoke([*options, "update"], timeout=180)
    indexes = sorted((resolver / "var/cache/apk").glob("APKINDEX.*.tar.gz"))
    if len(indexes) != len(repositories):
        raise UpdateError("%d authenticated APK v2 indexes are required" % len(repositories))
    index_hashes = {path.name: sha512(path) for path in indexes}
    # The local copies of the indexes have no tag: there, a package of edge/testing could
    # satisfy a name that the profile does not tag. Such a build fetches all its packages.
    if not testing:
        reuse_local_packages(resolver, keys, indexes, packages, world, cache_root)
    # Prevent a refresh during dependency solving. The downloaded package set
    # must be resolved by exactly the index hashes recorded above.
    # A China WAN can remain healthy while a complete package closure takes
    # longer than 15 minutes. APK still enforces the short per-request timeout.
    invoke([*options, "--cache-max-age", "1440", "fetch", "--recursive", "--output", packages, *sorted(world)], timeout=3600)
    if index_hashes != {path.name: sha512(path) for path in indexes}:
        raise UpdateError("repository indexes changed while resolving template inputs")
    archives = sorted(packages.glob("*.apk"))
    if not 1 <= len(archives) <= MAX_PACKAGES or sum(v.stat().st_size for v in archives) > MAX_INPUTS:
        raise UpdateError("template package closure exceeds its limits")
    invoke(["/sbin/apk", "--keys-dir", keys, "verify", *archives])
    records = [read_package(path) for path in archives]
    names = [record["name"] for record in records]
    missing = sorted({untagged(v) for v in world} - set(names))
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if missing or duplicated:
        raise UpdateError("template solver package closure differs: missing=" + ",".join(missing) +
                          "; duplicated=" + ",".join(duplicated))
    # A required package can come in as a dependency; only the closure counts.
    lacking = sorted(required - set(names))
    if lacking:
        raise UpdateError("template package closure lacks required packages: " + ",".join(lacking))
    tailscale = component_resolver(directory)
    if expected_profile == 'air-alpine-v1':
        if profile.get('codex') != {'channel': 'stable', 'target': 'x86_64-unknown-linux-musl'}:
            raise UpdateError('runner profile must select current stable native Codex')
        if profile.get('claude') != {'channel': 'stable'}:
            raise UpdateError('runner profile must select current stable Claude Code')
        import codex_artifact
        import claude_artifact
        codex = codex_artifact.resolve(directory)
        claude = claude_artifact.resolve(directory)
    manifest = {"kind": KIND, "engine_commit": engine_commit, "profile": profile["profile"],
                "profile_sha512": digest(profile), "branch": branch, "architecture": "x86_64",
                "world": sorted(world), "repositories": repositories, "keys": key_hashes,
                "indexes": index_hashes, "packages": sorted(records, key=lambda v: v["name"])}
    if expected_profile == 'dom0-alpine-v1':
        manifest['dom0_world'] = profile.get('dom0_world')
        manifest['dom0_linux_args'] = profile.get('dom0_linux_args')
    manifest['tailscale'] = tailscale
    if expected_profile == 'air-alpine-v1':
        manifest['codex'] = codex
        manifest['claude'] = claude
        # The root files are inputs too: frozen with the commit that the profile names.
        if 'airunner_source' not in profile:
            raise UpdateError('the runner profile names no runner commit (airunner-source)')
        root_files = canonical(air_root_files(Path(__file__).resolve().parents[2], profile['airunner_source'])) + '\n'
        (directory / 'air-root.json').write_text(root_files)
        manifest['air_root'] = {'source': profile['airunner_source'],
                                'sha512': hashlib.sha512(root_files.encode()).hexdigest()}
    manifest["inputs_sha512"] = digest(manifest)
    verify_inputs(directory, manifest, expected_profile=expected_profile)
    (directory / "inputs.json").write_text(canonical(manifest) + "\n")
    if cache_root is not None:
        retain_packages(cache_root, directory, manifest["packages"])
    return manifest


def verify_inputs(directory, manifest, *, expected_profile):
    directory = Path(directory)
    fields = {"kind", "engine_commit", "profile", "profile_sha512", "branch", "architecture", "world",
              "repositories", "keys", "indexes", "packages", "inputs_sha512"}
    if expected_profile == 'dom0-alpine-v1':
        fields |= {'dom0_world', 'dom0_linux_args'}
    # Images frozen with the Alpine Tailscale package remain verifiable. Their
    # version tuple differs, so they are never reused for a new image.
    if expected_profile in ("router-alpine-v2", "router-alpine-v3") or isinstance(manifest, dict) and 'tailscale' in manifest:
        fields.add("tailscale")
    if expected_profile == 'air-alpine-v1':
        fields.add('codex')
        # Images frozen before Claude Code remain verifiable. Their version
        # tuple differs, so they are never reused for a new runner image.
        if isinstance(manifest, dict) and 'claude' in manifest:
            fields.add('claude')
        # Images frozen before the runner setup moved (AIR-1c) remain verifiable;
        # their profile digest differs, so they are never reused.
        if isinstance(manifest, dict) and 'air_root' in manifest:
            fields.add('air_root')
    if (not isinstance(manifest, dict) or set(manifest) != fields or manifest["kind"] != KIND or
            manifest["inputs_sha512"] != digest({k: v for k, v in manifest.items() if k != "inputs_sha512"})):
        raise UpdateError("template input manifest has an invalid contract or checksum")
    if (not isinstance(manifest["branch"], str) or
            not isinstance(manifest["engine_commit"], str) or
            not re.fullmatch(r"[0-9a-f]{40}", manifest["engine_commit"]) or
            expected_profile not in {"dom0-alpine-v1", "router-alpine-v2", "router-alpine-v3", "air-alpine-v1", "ops-alpine-v1", "vpn-egress-alpine-v1", "app-alpine-v1"} or
            manifest["profile"] != expected_profile or not matches(HASH, manifest["profile_sha512"])):
        raise UpdateError("template source or profile identity is invalid")
    branch_number(manifest["branch"])
    if (manifest["architecture"] != "x86_64" or
            not alpine_mirrors.valid_repositories(manifest["repositories"], manifest['branch'])):
        raise UpdateError("template input repositories or architecture differ")
    if directory.is_symlink() or any((directory / name).is_symlink() or not (directory / name).is_dir() for name in ("keys", "packages")):
        raise UpdateError("template input directories are unsafe")
    names, files, total = set(), set(), 0
    if not isinstance(manifest["packages"], list) or not 1 <= len(manifest["packages"]) <= MAX_PACKAGES:
        raise UpdateError("template input package set is invalid")
    for record in manifest["packages"]:
        if (not isinstance(record, dict) or set(record) != {"name", "version", "origin", "architecture", "file", "bytes", "sha512"} or
                not matches(NAME, record["name"]) or not matches(VERSION, record["version"]) or
                not matches(NAME, record["origin"]) or not matches(HASH, record["sha512"]) or
                record["architecture"] not in ("x86_64", "noarch") or
                record["file"] != f"packages/{record['name']}-{record['version']}.apk" or
                record["name"] in names or type(record["bytes"]) is not int or not 0 < record["bytes"] <= MAX_PACKAGE):
            raise UpdateError("template input package record is unsafe or duplicated")
        path = directory / record["file"]
        if path.is_symlink() or not path.is_file() or path.stat().st_size != record["bytes"] or sha512(path) != record["sha512"]:
            raise UpdateError("frozen package bytes changed: " + record["name"])
        names.add(record["name"])
        files.add(path.name)
        total += record["bytes"]
    if total > MAX_INPUTS or files != {path.name for path in (directory / "packages").iterdir()}:
        raise UpdateError("frozen package set changed or exceeds its limit")
    if 'tailscale' in manifest:
        import router_tailscale
        router_tailscale.verify(directory, manifest['tailscale'])
        if {'tailscale', 'tailscale-openrc'} & names:
            raise UpdateError('image package closure must not contain the Alpine Tailscale package')
    if expected_profile == 'air-alpine-v1':
        import codex_artifact
        codex_artifact.verify(directory, manifest['codex'])
        if 'air_root' in manifest:
            frozen = directory / 'air-root.json'
            if (frozen.is_symlink() or not frozen.is_file() or
                    hashlib.sha512(frozen.read_bytes()).hexdigest() != manifest['air_root'].get('sha512')):
                raise UpdateError('frozen runner root files differ from the input manifest')
        if 'claude' in manifest:
            import claude_artifact
            claude_artifact.verify(directory, manifest['claude'])
    # Only the legacy first-contact router image has a server; its finalizer removes it.
    if expected_profile != 'router-alpine-v2' and {'openssh', 'openssh-server', 'openssh-openrc'} & names:
        raise UpdateError('image package closure must not contain an OpenSSH server')
    world = manifest["world"]
    if expected_profile == 'dom0-alpine-v1':
        runtime = manifest['dom0_world']
        if (not isinstance(runtime, list) or not runtime or
                any(not matches(NAME, name) for name in runtime) or
                runtime != sorted(set(runtime)) or not set(runtime) <= names):
            raise UpdateError('dom0 runtime world is invalid or absent from the frozen packages')
        # dom0_update.py validates the arguments where it writes the boot entry.
        if not isinstance(manifest['dom0_linux_args'], str) or not manifest['dom0_linux_args'].strip():
            raise UpdateError('dom0 Linux boot arguments are absent')
    if (not isinstance(world, list) or not world or any(not matches(NAME, untagged(name)) for name in world) or
            world != sorted(set(world)) or not {untagged(name) for name in world} <= names or
            check_tags(world, expected_profile) != (len(manifest["repositories"]) == 3)):
        raise UpdateError("frozen package set does not satisfy the declared world")
    if (not isinstance(manifest["keys"], dict) or not 1 <= len(manifest["keys"]) <= 64 or
            set(manifest["keys"]) != {p.name for p in (directory / "keys").iterdir()}):
        raise UpdateError("frozen APK signing key set changed")
    for name, expected in manifest["keys"].items():
        path = directory / "keys" / name
        if (not matches(KEY, name) or not matches(HASH, expected) or
                not regular(path, 16384) or sha512(path) != expected):
            raise UpdateError("frozen APK signing key changed")
    if (not isinstance(manifest["indexes"], dict) or len(manifest["indexes"]) != len(manifest["repositories"]) or
            any(not re.fullmatch(r"APKINDEX\.[a-zA-Z0-9]+\.tar\.gz", name) or not matches(HASH, value)
                for name, value in manifest["indexes"].items())):
        raise UpdateError("frozen APK index identity is invalid")


def freeze_local(directory, profile, branch, engine_commit, **options):
    """Resolve on the selected mirror of this box.

    Nothing is published until the complete signed input set is frozen. A
    resumed build consumes those local bytes without further downloads. When a
    download from the selected mirror fails, the mirrors of the box are measured
    again. A new primary resolves the inputs again, and the log names the failed
    mirror and its native error. If the measurement keeps the same primary or
    fails, the build fails with both causes. See doc/platform-updates.md#alpine-mirror-selection.
    """
    directory = Path(directory)
    if directory.exists() or directory.is_symlink():
        raise UpdateError('refusing to overwrite frozen template inputs')

    def resolve(mirror):
        with tempfile.TemporaryDirectory(prefix='alpine-inputs-', dir=directory.parent) as temporary:
            attempt = Path(temporary) / 'inputs'
            value = freeze(attempt, profile, branch, engine_commit, mirror=mirror, **options)
            attempt.rename(directory)
        return value

    mirror = alpine_mirrors.read()['primary']
    try:
        return resolve(mirror)
    except MirrorError as failure:
        box = socket.gethostname().split('.')[0].removesuffix('-ops')
        try:
            selected = alpine_mirrors.select(box, refresh=True)['primary']
        except (OSError, RuntimeError) as error:
            raise UpdateError(str(failure) + '. The new measurement of the Alpine mirrors of ' + box + ' failed: ' +
                              command_failure.detail(error)) from failure
        if selected == mirror:
            raise UpdateError(str(failure) + '. The new measurement of the Alpine mirrors of ' + box +
                              ' selected ' + mirror + ' again') from failure
        print('alpine-mirrors: ' + box + ' primary ' + mirror + ' failed: ' + str(failure)[-500:] +
              '; the inputs are resolved again from the new primary ' + selected, file=sys.stderr, flush=True)
        return resolve(selected)


def air_firewall(repo):
    """Use the same public firewall recipe as normal Ansible convergence."""
    import yaml
    from jinja2 import Environment, StrictUndefined
    root = Path(repo) / 'ansible'
    variables = yaml.safe_load((root / 'inventory-policy/group_vars/air.yml').read_text())
    template = (root / 'roles/podman-vm-firewall/templates/nftables.nft.j2').read_text()
    return Environment(undefined=StrictUndefined, keep_trailing_newline=True).from_string(template).render(variables)


# The base keeps these runner root files: the SSH client policy of doc/cryptography.md
# and the update command that the controller calls. infrastructure_images.qualify_profile
# binds them to image reuse.
AIR_BASE_FILES = {
    'etc/ssh/ssh_config.d/10-klokast-crypto.conf': ('lib/ssh-crypto-policy.conf', 0o644),
    'usr/local/bin/air-update': ('bin/air-update', 0o755),
}
# The other runner root files come from the pinned runner setup (the Instance field
# airunner-source; doc/airunner.md#runner-source). Its air.json can name only these
# targets and modes.
AIR_RUNNER_TARGETS = ('etc/motd', 'etc/bash/', 'etc/tmux.conf', 'etc/codex/', 'usr/local/bin/klokast-air-',
                      'usr/local/lib/klokast-air/')
AIR_RUNNER_MODES = {'0644': 0o644, '0755': 0o755}
AIR_RUNNER_JSON = 'air.json'
AIR_RUNNER_JSON_MAX = 64 * 1024
AIR_TARGET = re.compile(r'[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*')


def air_runner_files(source):
    """Return {target: (source path, mode)} of air.json of the controller copy of the runner commit."""
    import connector_source
    commit = connector_source.validate(source)['commit']
    copy = connector_source.runner_copy_path(source)
    if not copy.is_dir():
        raise UpdateError('this controller has no copy of runner commit ' + commit + ' at ' + str(copy) +
                          '; platform-instance sync fetches it')
    connector_source.verify(copy, source)
    where = AIR_RUNNER_JSON + ' of runner commit ' + commit
    raw = connector_source.file_bytes(copy, source, AIR_RUNNER_JSON)
    if len(raw) > AIR_RUNNER_JSON_MAX:
        raise UpdateError(where + ' is larger than 64 KiB')
    try:
        value = json.loads(raw.decode(), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, UpdateError) as error:
        raise UpdateError(where + ' is not valid JSON: ' + str(error)) from error
    if not isinstance(value, dict) or set(value) != {'schema_version', 'files'} or value['schema_version'] != 1 \
            or not isinstance(value['files'], dict):
        raise UpdateError(where + ' must be {"schema_version": 1, "files": {TARGET: {"source": PATH, "mode": MODE}}}')
    files = {}
    for target, item in value['files'].items():
        if (not isinstance(target, str) or not AIR_TARGET.fullmatch(target) or '..' in target.split('/') or
                not target.startswith(AIR_RUNNER_TARGETS) or target in AIR_BASE_FILES):
            raise UpdateError(where + ': the target ' + repr(target)[:120] + ' is not allowed; a runner file goes to ' +
                              ', '.join(AIR_RUNNER_TARGETS))
        if (not isinstance(item, dict) or set(item) != {'source', 'mode'} or not isinstance(item['source'], str) or
                item['mode'] not in AIR_RUNNER_MODES):
            raise UpdateError(where + ': ' + target + ' must have a source path and the mode 0644 or 0755')
        files[target] = (item['source'], AIR_RUNNER_MODES[item['mode']])
    if not files:
        raise UpdateError(where + ' names no file')
    return files


def air_root_files(repo, source):
    """Return the runner root files of the image: {path: {'content': text, 'mode': int}}.

    The base files come from REPO, the others from the controller copy of the runner commit SOURCE."""
    import connector_source
    root = Path(repo) / 'ansible'
    files = {target: {'content': (root / path).read_text(), 'mode': mode} for target, (path, mode) in AIR_BASE_FILES.items()}
    runner = sorted(air_runner_files(source).items())
    copy = connector_source.runner_copy_path(source)
    for (target, (path, mode)), content in zip(runner, connector_source.recipe_files(copy, source, [v[0] for _t, v in runner])):
        try:
            files[target] = {'content': content.decode(), 'mode': mode}
        except UnicodeDecodeError as error:
            raise UpdateError(path + ' of runner commit ' + source['commit'] + ' is not UTF-8: ' + str(error)) from error
    return dict(sorted(files.items()))


def capsule(directory, output, guest_job, smoke_job, *, expected_profile):
    """Produce a flat, bounded input tar disk; dom0 never mounts this disk."""
    directory, output = Path(directory), Path(output)
    manifest = json.loads((directory / "inputs.json").read_text(), object_pairs_hook=unique_object)
    verify_inputs(directory, manifest, expected_profile=expected_profile)
    if output.exists() or output.is_symlink():
        raise UpdateError("build input capsule already exists")
    with tarfile.open(output, "x", format=tarfile.USTAR_FORMAT) as archive:
        for relative in ["inputs.json", *["keys/" + k for k in sorted(manifest["keys"])],
                         *[p["file"] for p in manifest["packages"]]]:
            archive.add(directory / relative, arcname=relative, recursive=False)
        if 'tailscale' in manifest:
            for name in ('file', 'openrc_file'):
                archive.add(directory/manifest['tailscale'][name], arcname=manifest['tailscale'][name], recursive=False)
        if expected_profile == 'router-alpine-v3':
            repo = Path(guest_job).parents[4]
            for name in ('vm_router_state.py', 'vm_router_image_test.py'):
                archive.add(Path(guest_job).with_name(name), arcname=name, recursive=False)
            for name in ('router_personalize.py', 'router_service_probe.py'):
                archive.add(repo/'ansible/lib'/name, arcname=name, recursive=False)
            archive.add(repo/'ansible/roles/router-alpine-rootfs/files/router-template-guest',
                        arcname='router_template_guest.py', recursive=False)
            import router_template_inputs
            payload = canonical(router_template_inputs.personalization_fixture(repo, manifest)).encode()
            item = tarfile.TarInfo('router-fixture.json'); item.size = len(payload); item.mode = 0o600
            archive.addfile(item, io.BytesIO(payload))
        if expected_profile in ('air-alpine-v1', 'ops-alpine-v1', 'vpn-egress-alpine-v1'):
            for name in ('guest_enrollment.py', 'guest-enrollment.openrc'):
                archive.add(Path(guest_job).with_name(name), arcname=name, recursive=False)
        if expected_profile == 'air-alpine-v1':
            payload = air_firewall(Path(guest_job).parents[4]).encode()
            entry = tarfile.TarInfo('air-firewall.nft'); entry.size = len(payload); entry.mode = 0o600
            archive.addfile(entry, io.BytesIO(payload))
            if 'air_root' not in manifest:
                raise UpdateError('runner inputs have no frozen root files; freeze the inputs again')
            archive.add(directory / 'air-root.json', arcname='air-root.json', recursive=False)
            archive.add(directory / manifest['codex']['file'], arcname=manifest['codex']['file'], recursive=False)
            if 'claude' in manifest:
                import claude_artifact
                for relative in claude_artifact.files(manifest['claude']):
                    archive.add(directory / relative, arcname=relative, recursive=False)
        archive.add(guest_job, arcname="build.py", recursive=False)
        if expected_profile in ('air-alpine-v1', 'ops-alpine-v1', 'vpn-egress-alpine-v1'):
            archive.add(Path(guest_job).with_name('vm-infrastructure-finalize'), arcname='infrastructure-finalize.py', recursive=False)
            archive.add(Path(guest_job).with_name('vm_infrastructure_personalize.py'), arcname='vm_infrastructure_personalize.py', recursive=False)
            archive.add(Path(guest_job).with_name('ops_network.py'), arcname='ops_network.py', recursive=False)
            archive.add(Path(guest_job).with_name('vm_ops_data.py'), arcname='vm_ops_data.py', recursive=False)
            archive.add(Path(guest_job).with_name('vm_controller_state.py'), arcname='vm_controller_state.py', recursive=False)
        if expected_profile in ('vpn-egress-alpine-v1', 'router-alpine-v3', 'ops-alpine-v1', 'air-alpine-v1'):
            archive.add(Path(guest_job).with_name('vm-service-finalize'), arcname='service-finalize.py', recursive=False)
        if expected_profile in ('vpn-egress-alpine-v1','ops-alpine-v1','air-alpine-v1'):
            archive.add(Path(guest_job).with_name('vm_guest_identity.py'), arcname='vm_guest_identity.py', recursive=False)
        if expected_profile in ('ops-alpine-v1', 'air-alpine-v1'):
            for name in ('vm_infrastructure_storage.py', 'vm_control_personalize.py', 'vm_control_storage_test.py'):
                archive.add(Path(guest_job).with_name(name), arcname=name, recursive=False)
        if expected_profile == 'vpn-egress-alpine-v1':
            archive.add(Path(guest_job).with_name('vm_vpn_reconstruct.py'), arcname='vm_vpn_reconstruct.py', recursive=False)
            archive.add(Path(guest_job).with_name('vm_service_test.py'), arcname='vm_service_test.py', recursive=False)
            archive.add(Path(guest_job).parents[2] / 'vpn-egress-runtime/templates/mihomo.openrc.j2',
                        arcname='vpn-fixture.openrc', recursive=False)
            archive.add(Path(guest_job).parents[2] / 'vpn-egress-runtime/files/vpn-egress-relays',
                        arcname='vpn-fixture-relays', recursive=False)
            import platform_vpn_egress
            payload = canonical(platform_vpn_egress.fixture_config()).encode()
            entry = tarfile.TarInfo('vpn-fixture-config.json'); entry.size = len(payload); entry.mode = 0o600
            archive.addfile(entry, io.BytesIO(payload))
        archive.add(smoke_job, arcname="smoke.py", recursive=False)
    return {"sha512": sha512(output), "bytes": output.stat().st_size}


BOOT_INIT = """#!/bin/busybox sh
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
/bin/busybox --install -s /bin
trap 'echo "Builder bootstrap failed"; poweroff -f' EXIT
set -eu
mkdir -p /proc /sys /dev /run /tmp
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
exec >/dev/console 2>&1
mount -t tmpfs -o mode=0755,nosuid,nodev tmpfs /run
depmod -a
modprobe xen-blkfront
modprobe ext4
modprobe tun
python3 /klokast-build.py
result=$?
echo "VM template build ended with status $result"
sync
trap - EXIT
poweroff -f
"""


def stage_job_files(root, job_files):
    # Public helper modules can accompany the fixed job. They must not
    # replace package files or escape the newly extracted boot root.
    extra = {} if job_files is None else job_files
    if not isinstance(extra, dict) or len(extra) > 16:
        raise UpdateError("bootstrap job file set exceeds its bound")
    for relative, source in extra.items():
        if (not isinstance(relative, str) or
                not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", relative) or
                any(part in ('.', '..') for part in Path(relative).parts) or
                not regular(source, 1024 * 1024)):
            raise UpdateError("bootstrap job file has an unsafe path or source")
        target = root / relative
        if any(parent.is_symlink() for parent in target.parents if parent != root.parent):
            raise UpdateError("bootstrap job file parent is a symlink")
        if target.exists() or target.is_symlink():
            raise UpdateError("bootstrap job file overlaps package or job content")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o600)


def bootstrap(directory, output, guest_job, *, expected_profile, job_files=None, tools=None):
    """Assemble an initramfs as smith. Native extract never executes scripts.

    This is a one-operation boot environment, not a persistent builder VM.
    Package installation, mkfs, chroot, and mkinitfs run only inside Xen.
    The environment holds the complete frozen package set, or only the named
    tools and their dependencies when the job needs nothing else.
    """
    directory, output = Path(directory), Path(output)
    if os.geteuid() == 0:
        raise UpdateError("assemble the disposable boot environment as non-root smith")
    manifest = json.loads((directory / "inputs.json").read_text(), object_pairs_hook=unique_object)
    verify_inputs(directory, manifest, expected_profile=expected_profile)
    if output.exists() or output.is_symlink():
        raise UpdateError("bootstrap output already exists")
    output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="unpack-", dir=output) as temporary:
        root = Path(temporary)
        for record in manifest["packages"] if tools is None else builder_packages(directory, manifest, tools):
            invoke(["/sbin/apk", "--keys-dir", directory / "keys", "extract", "--no-chown",
                    "--destination", root, directory / record["file"]])
        kernel = root / "boot/vmlinuz-virt"
        if kernel.is_symlink() or not kernel.is_file():
            raise UpdateError("linux-virt package has no regular boot kernel")
        shutil.copyfile(kernel, output / "kernel")
        for relative in ("init", "klokast-build.py"):
            path = root / relative
            if path.exists() or path.is_symlink():
                raise UpdateError("package closure overlaps the fixed bootstrap job")
        (root / "init").write_text(BOOT_INIT)
        (root / "init").chmod(0o755)
        shutil.copyfile(guest_job, root / "klokast-build.py")
        stage_job_files(root, job_files)
        # Names are generated by the package extractor, never shell-expanded.
        paths = []
        for parent, directories, files in os.walk(root, followlinks=False):
            for name in sorted(directories + files):
                path = Path(parent) / name
                # Some signed packages contain execute-only files (bbsuid).
                # smith owns these scriptlessly extracted files, so grant the
                # builder read access and remove set-ID bits in the transient
                # boot archive. The real guest installation restores package
                # ownership and modes from verified archives.
                if not path.is_symlink():
                    path.chmod((path.stat().st_mode & 0o777) | (0o500 if path.is_dir() else 0o400))
                paths.append(str(path.relative_to(root)))
        raw = output / "bootstrap.cpio"
        with raw.open("xb") as stream:
            process = subprocess.run(["/usr/bin/cpio", "-0", "-o", "-H", "newc", "-R", "0:0"], cwd=root,
                                     input=b"".join(os.fsencode(name) + b"\0" for name in paths),
                                     stdout=stream, stderr=subprocess.PIPE, timeout=300)
        if process.returncode:
            (output / "cpio.log").write_bytes(process.stderr[:65536])
            raise UpdateError("native cpio failed; inspect " + str(output / "cpio.log"))
        if raw.stat().st_size > 1024 * 1024 * 1024:
            raise UpdateError("bootstrap archive exceeds one GiB: its packages expand to " +
                              str(raw.stat().st_size >> 20) + " MiB")
        with raw.open("rb") as source, (output / "initramfs").open("xb") as target:
            with gzip.GzipFile(fileobj=target, mode="wb", compresslevel=3, mtime=0) as zipped:
                shutil.copyfileobj(source, zipped)
        raw.unlink()
    return {name: {"sha512": sha512(output / name), "bytes": (output / name).stat().st_size}
            for name in ("kernel", "initramfs")}
