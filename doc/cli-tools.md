# CLI Tools And Wrappers

This is an index of checked-in operator-facing CLI tools and wrappers. It
excludes tests, generated `.run/` artifacts, ordinary service entrypoints, and
third-party toolchains.

Locus terms:

- `controller`: active `<box>-ops` as `smith`, from `~/src/klokast/klokast-box`.
- `laptop`: the operator MacBook.
- `runner`: `<box>-air` as `agent`; use only for repo work and remote
  dispatch to the controller.
- `target`: the managed host, VM, container, or NanoKVM where the command is
  installed by Ansible.
- `root wrapper`: installed root-owned copy under `/usr/local/sbin`; do not run
  the source copy with `sudo` directly from the repo.

## Klokast Instance Specification CLI

Source: [`ansible/bin/klokast`](../ansible/bin/klokast) and
[`ansible/lib/klokast_instance.py`](../ansible/lib/klokast_instance.py).
Development controller setup installs root-owned copies: the command at
`/usr/local/bin/klokast` and the module in `/usr/local/lib/klokast`. The
command reads the schema, the application manifests and the Instance template
from the public checkout `/home/smith/src/klokast/klokast-box`. It runs as
`smith` and refuses to run as `root`. It needs the Alpine package
`py3-jsonschema`.
See [Development controller operations](platform-syscalls.md) for setup and
supported commands. Execution authority follows
[Platform lifecycle](platform-lifecycle.md).

| Tool | Locus | What it does |
| --- | --- | --- |
| `klokast version --json` | trusted local host | Reports engine repository, ref, and commit identifiers. The development command reports an unverified repository and ref, and a zero commit. |
| `klokast init` | trusted local host | Creates and stages a new offline Instance Specification v1 repository from one complete strict JSON instance file. It does not create a commit or remote. |
| `klokast check` | trusted local host | Performs an offline, non-mutating validation of a standalone Instance Specification v1 repository. |
| `klokast plan` | trusted local host | Validates Instance desired state and shows an advisory preview. Optional observations check runtime health. The preview does not apply changes or create execution authority. See [Instance desired state](klokast-instance-specification.md). |
| `klokast doctor` | trusted local host | Compares the Instance with one Observation v1 document and reports health findings. It changes no state. |
| `klokast inventory` | controller | Prints, as JSON, the Ansible host graph that the Instance declares. `platform-inventory` and controller replacement read it. |
| `klokast registry` | controller | Prints, as JSON, the resource registry that the Instance declares, with its SHA-256 and scopes. `platform-source` and `platform-registry` read it. |

## VM inspection and template tests

| Tool | Locus | What it does |
| --- | --- | --- |
| `ansible/bin/platform-update` | controller | Explicit VM inspection, accepted-generation verification, and latest-stable golden images with version-based reuse and checked retention. |
| `ansible/bin/provision-router` | controller | First router installation through `provision-box`; `status` reads protected installation and boot assignment state. |
| `ansible/bin/platform-update-config-audit` | controller | Compare shared-VM configuration with checked-in recipes. |

See [VM images and replacement](platform-updates.md) for commands and recovery dependencies.

## Platform And Controller Wrappers

Source: `ansible/bin/`.

| Tool | Locus | What it does |
| --- | --- | --- |
| `archive-codex-sessions` | controller | Archives selected Codex session state from a retiring runner into controller private state. |
| `bootstrap-dom0` | controller | Compatibility entrypoint for the dom0 phases of `provision-box`; see [provisioning entrypoints](platform-deploy.md#dom0-provisioning-entrypoints). |
| `bootstrap-live-iso` | controller | Converges the bootstrap ISO builder, builds the generic Debian live ISO, transfers it to NanoKVM, and cleans up. |
| `bootstrap-live-iso-release` | controller/laptop | Validates and publishes a secret-free bootstrap ISO and Alpine seed bundle as GitHub Release assets. |
| `controller-checkout-update` | controller | Fast-forwards the public checkout of this controller. A declared VPN client fetches through its same-box gateway only. See [checkout update](../apps/ops/README.md#update-the-public-checkout). |
| `converge-ops-airunner` | controller | Converges the canonical or blue-green candidate AI runner on an existing `<box>-ops`. |
| `airunner` | owner of the box | Provisions, verifies, migrates and retires declared native Alpine runners; `health` reports their [health](airunner.md#health-report) read-only. Select `--box BOX`; use `--dry-run-plan` to preview. See [runner operations](../klokast-ops/runbooks/07-codex-on-ops.md). |
| `converge-ops-controller` | controller | Reapplies the baseline to an existing `<box>-ops`. Unauthorized APK world entries fail closed unless reviewed pruning is explicit. |
| `decommission-box` | controller | Stops guests, deletes stale Tailnet identities, wipes dom0 SSD state, and powers off or reboots one box. |
| `nanokvm-virtual-media` | controller/deployment server | Operates NanoKVM media, HID paste, token/password recovery, reboot, service restart, and USB reset over root SSH/API. |
| `controller-credentials` | controller | `status` reports the presence and the provider acceptance of the independent credentials of this controller as JSON, with the public keys and no secret. Exit status `3` means that a required item is missing. The MacBook [`kk setup --controller`](../klokast-dev/README.md#controller-credentials) command calls it. |
| `boot-history` | controller | `show [MACHINE...]` prints the recorded and current boots as JSON and changes no state. `check` records the current boot of each running machine on the dom0 of its box, as the nightly run does. The MacBook [`kk boots`](../klokast-dev/README.md#runner-and-maintenance-commands) command calls `show`. See [boot history](platform-updates.md#boot-history). |
| `machine-status` | controller | Reads the last update time, the Alpine release and the installed packages of each declared machine as JSON: `list`, or `show --target BOX-ROLE` with each package version, the [update history](platform-updates.md#update-history) and, for a role in its `HEALTH` table, the health checks of that role's tool. It changes no state, except the [health stop](platform-updates.md#health-stop) of an unusable appliance; `restart --target BOX-ROLE` starts such an appliance again. It does not contact a machine that is declared stopped. The MacBook [`kk status`](../klokast-dev/README.md#runner-and-maintenance-commands) and `kk restart` commands call it. |
| `platform-guest` | owner of the box | Lists, inspects, applies, and verifies declared shared Xen guests. Edit Instance to change desired state. |
| `platform-check` | controller | Runs read-only Platform health checks for dom0, router, Podman VMs, ops, map, resources, and Tailnet paths. |
| `platform-tailnet-paths` | controller | `--box BOX [--json]` pings each Tailnet machine of the box and reports a path that uses a DERP relay where the [path rule](architecture.md#overlay-management-plane) requires a direct path. Exit status `1` means a relayed or failed path. `platform-check --target paths` calls it. |
| `platform-known-hosts` | controller | OpenSSH `KnownHostsCommand`: prints the SSH host keys that one Tailnet peer publishes in the Tailscale network map. It refuses this machine and a name that does not select exactly one peer. Installed as `/usr/local/bin/platform-known-hosts`. |
| `platform-check-remote` | runner/laptop | Dispatches `platform-check` to the controller of the selected box over Tailscale SSH. It keeps the installed controller checkout by default; `--pull` updates it first. |
| `platform-image-build` | owner of the box | Builds, loads, verifies, and cleans app OCI image archives from the controller. |
| `platform-ansible` | controller | Runs a caller-selected playbook or ping with private temporary inventories and variables. See the [shared helper interface](../ansible/lib/app_support/README.md#ansible-invocation). |
| `platform-instance` | controller; platform owner for `update-time` | Validates, initializes, and synchronizes development Instance desired state with ordinary Git. |
| `platform-apply` | owner of the box; platform owner for the Tailnet policy and `nightly` | Reconciles development Instance network and shared guests and installs the nightly schedules; accepts dry-run previews. |
| `platform-map` | controller | Discovers Platform state and stores private observations under `/var/lib/klokast/platform-map`. |
| `platform-plan` | controller | Shows a read-only preview of validated Instance desired state and optional observations. |
| `platform-resources` | controller | Compiles, lints, shows, diffs, applies, verifies, inventories, and grants Platform resource intent. |
| `platform-tailscale-ssh` | controller as `smith` | Adapts Ansible SSH arguments to Tailscale SSH; see the [shared helper interface](../ansible/lib/app_support/README.md#tailscale-ssh-transport). |
| `provision-box` | controller | Common runner from bootstrap ISO through dom0, Xen, router, and Podman VMs; see [provisioning entrypoints](platform-deploy.md#dom0-provisioning-entrypoints). |
| `provision-ops-vm` | guardian of the box | Creates an in-Platform `<box>-ops` controller VM, and resumes historical controller replacements. |
| `reinstall-box` | controller | Loads a bootstrap ISO, decommissions the current box, waits for bootstrap enrollment, then runs `provision-box`. |
| `render-node-inventory` | local helper | Renders temporary per-box Ansible inventory for wrappers and playbooks. |
| `retire-ops-airunner-candidate` | owner of the box | Removes an offline candidate after canonical Mosh acceptance. |
| `secret-authority` | controller | Invokes installed credential brokers on a controller. |

## Tailscale Root Wrappers

Source: `klokast-ops/tailscale/bin/`; installed as root wrappers under
`/usr/local/sbin/` on the controller/deployment server.

| Tool | Locus | What it does |
| --- | --- | --- |
| `ts-authkey-mint` | root wrapper | Validates purpose, hostname, and tags, then mints a short-lived one-use Tailscale auth key via OAuth. |
| `ts-authkey-bootstrap` | root wrapper | Calls `ts-authkey-mint --purpose bootstrap` for bootstrap live hosts. |
| `ts-authkey-dom0` | root wrapper | Calls `ts-authkey-mint --purpose dom0` for steady-state dom0 identities. |
| `ts-authkey-vm` | root wrapper | Calls `ts-authkey-mint --purpose vm` for router, shared-zone, app, and per-user VMs. |
| `ts-authkey-ops` | root wrapper | Calls `ts-authkey-mint --purpose ops` for `<box>-ops` controller identities. |
| `ts-authkey-infra` | root wrapper | Calls `ts-authkey-mint --purpose infra` for standalone infra-agent hosts. |
| `ts-authkey-infra-agent` | root wrapper | Mints a one-use infra-agent enrollment key with `--purpose infra-agent`. |
| `ts-authkey-back` | root wrapper | Calls `ts-authkey-mint --purpose back` for backend builder/container identities. |
| `ts-authkey-dmz` | root wrapper | Calls `ts-authkey-mint --purpose dmz` for DMZ container identities. |
| `ts-authkey-iot` | root wrapper | Calls `ts-authkey-mint --purpose iot` for IoT container identities. |
| `ts-authkey-usr` | root wrapper | Calls `ts-authkey-mint --purpose usr` for user-zone container identities. |
| `ts-authkey-nextcloud` | root wrapper | Calls `ts-authkey-mint --purpose nextcloud` for Nextcloud private ingress. |
| `ts-authkey-immich` | root wrapper | Calls `ts-authkey-mint --purpose immich` for Immich private ingress. |
| `ts-authkey-music` | root wrapper | Calls `ts-authkey-mint --purpose music` for music private ingress. |
| `ts-authkey-music-upload` | root wrapper | Calls `ts-authkey-mint --purpose music-upload` for music upload ingress. |
| `ts-authkey-print` | root wrapper | Calls `ts-authkey-mint --purpose print` for print ingress. |
| `ts-authkey-exit` | root wrapper | Calls `ts-authkey-mint --purpose exit` for the `<box>-exit` web exit identity. |
| `ts-authkey-streamer` | root wrapper | Calls `ts-authkey-mint --purpose streamer` for Raspberry Pi streamer identities. |
| `ts-policy-pull` | root wrapper | Downloads the live Tailscale policy to the approved repo policy path. |
| `ts-policy-validate` | root wrapper | Validates the repo Tailnet policy file through the Tailscale API. |
| `ts-policy-mutate-internal` | Apply root boundary only | Performs fixed GET, validate, and conditional POST operations for one root-owned Apply work directory. It is not installed in sudoers. |
| `ts-devices-list` | root wrapper | Lists Tailnet devices through the scoped devices OAuth client. |
| `ts-device-delete-stale` | controller root wrapper | Deletes one stale offline Tailnet device only after re-fetching and matching id, hostname, tag, and offline status. |

## Secret Authority Wrappers

| Tool | Source | Locus | What it does |
| --- | --- | --- | --- |
| `ksa-static-site` | `klokast-ops/secret-authority/bin/` | root wrapper | Validates Instance placement and brokers GitHub App and Cloudflare token operations. |
| `ksa-air-git` | `klokast-ops/secret-authority/bin/` | controller root wrapper | Configures the dedicated GitHub App and registers or revokes runner deploy keys for the public source repository. See [runner Git setup](../klokast-dev/runbooks/26-air-github-app.md). |
| `klokast-controller-guard` | `ansible/roles/ops-controller/files/` | controller target | Calculates the owner, guardian and platform-owner authority from the local Instance checkout. Its `--require-*` flags exit with status 78 unless this controller has the authority; `--status --json` prints it. See [controller authority](architecture.md#authority). |

## Laptop And Developer Convenience Tools

Source: `klokast-dev/bin/`.

| Tool | Locus | What it does |
| --- | --- | --- |
| `kk` | laptop | Dispatches Instance-selected application client commands through `app APPLICATION COMMAND`, configures the MacBook through `setup [--instance REPOSITORY_URL]`, installs the missing credentials of one controller through `setup --controller BOX-ops`, checks prerequisites through `doctor [--install]`, requests image updates through `update`, shows a read-only summary through `status`, and reserves the help-only `platform` interface for human Platform commands. See the [MacBook interface](../klokast-dev/README.md). |
| `install-tailscale-oauth` | laptop | Installs each controller's own Tailscale OAuth env files as root-owned `/etc/klokast/` files. |
| `install-static-site-github-app` | laptop | Installs static-site GitHub App id, installation id, and private key into controller root Secret Authority storage. |
| `install-air-github-app` | laptop | Sends the dedicated runner GitHub App credential over stdin to the broker of the selected controller for validation and root-only storage. |
| `prepare-private-instance-worktree` | laptop | Clones a private Instance repository with ordinary Git and the operator's credentials. |
| `publish-private-instance` | laptop | Validates Instance edits and commits and pushes them with ordinary Git when requested. |
| `show-huawei-tailscale-pinhole` | controller | Reads the peer router's current global IPv6 address and prints the exact manual Huawei UDP `41641` pinhole change. It does not change the Huawei gateway. |
| `check-huawei-tailscale-pinhole` | controller | Compares the peer router's current `/64` and exact `/128` with a private recorded Huawei-rule baseline, checks the direct Tailscale path, and checks DERP reachability from both routers. |
| `install-freebox-application` | controller of a box in France | Starts one physical Freebox application authorization and stores its root-only app token. It does not print the token. |
| `freebox-ipv6-broker` | controller root boundary | Inspects, configures, verifies, or restores only the selected ops IPv6 delegation. It rejects generic API requests and keeps exact delegation preimages root-only. |
| `ingest-static-site-cloudflare-token` | laptop | Prompts for a Cloudflare Tunnel token and sends it over stdin to the broker of the selected controller. |
| `macbook-tailnet-direct` | laptop | Checks or applies macOS proxy bypass rules for Tailnet traffic and prints Clash DIRECT rules. |

## Retired Cloud Infra-Agent Provisioning

Source: `klokast-ops/bin/`. The `vultr-ops` and `hetzner-ops` hosts are
decommissioned. Do not use these tools for the current Platform.

| Tool | Locus | What it does |
| --- | --- | --- |
| `provision-vultr-ops` | laptop/infra-admin workstation | Creates or updates the `vultr-ops` infra-agent host with Terraform, Ansible, Tailnet enrollment, GitHub deploy key, and repo checkout. |
| `provision-vultr-coder-guest` | laptop/infra-admin workstation | Creates a locked guest coding account on `vultr-ops`, creates a private GitHub repo, registers its deploy key, and clones it. |

## App Lifecycle Wrappers

Source: `apps/*/bin/`.

| Tool | Locus | What it does |
| --- | --- | --- |
| `household-vpnctl` | controller | Deploys, installs, verifies, and checks status for the household VPN gateway app VM. |
| `local-ingressctl` | controller | Deploys, installs, verifies, and checks status for local HTTPS ingress. |
| `torrentctl` | controller | Deploys, installs, verifies, and checks status for the torrent app VM. |
| `musicctl` | controller | Runs Music preflight, backend install, Pi endpoint install, full install, verification, and guarded removal. |
| `print-serverctl` | controller | Runs print-server preflight, install, verify and the read-only `health` of `kk status BOX-print`. |
| `nextcloudctl` | controller | Nextcloud active/passive preflight, install, verify, backup-check, promote/failback, and remove wrapper. |
| `nextcloud-v2ctl` | controller | Grant-based Nextcloud v2 image build, infra-prepare, install/start/stop/verify/backup/promote/remove wrapper. |
| `immichctl` | controller | Immich active/passive preflight, image checks, private ingress identity, install, verify, backup, promote/failback, and remove wrapper. |
| `static-sitectl` | controller | Static-site bootstrap-repo, preflight, install, verify, and remove wrapper. |

## Application Client Tools

Source: the owning application's `bin/` directory. Run these from an authorized
MacBook or client machine.

| Tool | Locus | What it does |
| --- | --- | --- |
| `music-client` | client | Uploads a library through the Music ingress and refreshes MPD, or powers off the Raspberry Pi streamer through its restricted account. |
| `torrent-client` | client | Prints or opens the Torrent UI URL. Its `status` command does not check runtime health. |

## Bootstrap ISO Direct Builders

Source: `apps/bootstrap-iso-debian/`.

| Tool | Locus | What it does |
| --- | --- | --- |
| `build-alpine-seed.sh` | local builder | Extracts a versioned Alpine diskless seed tarball from an Alpine standard ISO. |
| `build-bootstrap-iso.sh` | local builder | Builds the generic Debian live bootstrap ISO with the onboarding portal. |

## Installed Target Helpers

These are installed by Ansible roles or rendered from templates. They are
normally invoked by OpenRC, Ansible, or higher-level wrappers, not manually.

| Tool | Locus | What it does |
| --- | --- | --- |
| `klokast-node` | target Podman VM | Nextcloud v2 application runner. Applies, verifies, or removes `nextcloud-v2` only. Source and installer are under `apps/nextcloud-v2/`. |
| `reconcile-app-resources.py` | target router/VM, staged for each run | Applies or verifies keyed nftables snippets produced by `platform-resources`. Each apply or verification copies it to a root-owned directory under `/run` and removes it after the run. It is not installed, so a replaced VM root does not need it. Earlier releases installed it as `/usr/local/libexec/klokast-app-resources-reconcile`; no step runs that copy. |
| `klokast-docker-user-firewall` | target Debian app VM | Installs a Docker `DOCKER-USER` baseline to avoid broad published-port ingress. |
| `debian-app-vm-image-builder-build` | builder target | Builds a Debian app-VM image from a rendered spec and authorized keys. |
| `debian-app-vm-image-builder-build-inside` | builder target | Inner rootfs/image construction helper for the Debian app-VM image builder. |
| `bootstrap-live-builder-build` | builder target | Builds the bootstrap live ISO and optional Alpine seed inside the builder workload. |
| `bootstrap-live-builder-deploy` | builder target | Deploys or refreshes the bootstrap-live-builder runtime service/container. |
| `airunner-shell` | ops target | Enters the optional AI runner container as the `agent` user. |
| `airunner-candidate-shell` | ops target | Enters the temporary blue-green candidate as the `agent` user. |
| `household-vpn-render` | household-vpn target | Renders Mihomo config from private VPN config and subscription data. |
| `household-vpn-refresh` | household-vpn target | Refreshes VPN subscription/config and restarts Mihomo when needed. |
| `torrent-vpn-render` | torrent target | Renders Mihomo config for the torrent VPN isolation path. |
| `torrent-vpn-refresh` | torrent target | Refreshes torrent VPN subscription/config and restarts Mihomo when needed. |
| `torrent-local` | torrent target | Local qBittorrent helper for status, pause-all, resume-all, and data paths. |
| `static-site-web-deploy` | static-site target | Starts or refreshes the static web server container. |
| `static-site-publisher` | static-site target | Polls the private Git repo and atomically publishes the configured static source tree. |
| `static-site-cloudflared-check` | static-site target | Verifies the static-site Cloudflare tunnel connector. |
| `nextcloud-backend-deploy` | Nextcloud target | Starts or refreshes Nextcloud backend containers. |
| `nextcloud-cloudflared-deploy` | Nextcloud target | Starts or refreshes Nextcloud Cloudflare tunnel connector. |
| `nextcloud-private-ingress-converge` | Nextcloud target | Converges Nextcloud private Tailnet ingress. |
| `nextcloud-occ` | Nextcloud target | Runs Nextcloud `occ` inside the backend container context. |
| `nextcloud-backup-run` | Nextcloud target | Runs the Nextcloud restic backup flow. |
| `nextcloud-image-source-preflight` | Nextcloud target | Checks Nextcloud image source/pin expectations before install. |
| `immich-backend-deploy` | Immich target | Starts or refreshes Immich backend containers. |
| `immich-private-ingress-converge` | Immich target | Converges Immich private Tailnet ingress. |
| `immich-backup-run` | Immich target | Runs the Immich backup flow. |
| `immich-image-source-preflight` | Immich target | Checks Immich image source/pin expectations before install. |
| `music-backend-deploy` | music target | Starts or refreshes the music backend container service. |
| `print-server-deploy` | print-server target | Starts or refreshes the print server container service. |

See [Development controller operations](platform-syscalls.md) for the current Apply, source, maintenance, and credential broker interfaces.

## Print appliance

`ansible/bin/platform-print-appliance preflight|build|health|stop|start --box BOX` runs on the
active, owning controller as `smith`. It builds and replaces the fixed native
print appliance without guest shell access. `health` is read-only and needs any
controller. `stop` (reason as JSON on stdin) and `start` are the
[health stop](platform-updates.md#health-stop) actions; `machine-status` runs them. See [printing](../apps/print-server/README.md).

## Exit appliance

`ansible/bin/platform-exit-appliance preflight|build|verify|health|stop|start|retire --box BOX`
runs on the active, owning controller as `smith`. It builds, replaces, checks
or removes the fixed Tailscale web exit appliance without guest shell access.
`health` is read-only and needs any controller.
See [the exit appliance](../apps/exit-node/README.md).
