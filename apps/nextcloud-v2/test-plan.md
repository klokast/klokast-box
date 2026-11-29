# Nextcloud v2 Resource/Reconciler Test Plan

This plan validates Nextcloud v2 as a Platform resource state machine and a
target-local reconciler. It tests resource ownership transitions
before app runtime behavior.

This is a manual development test plan. Automatic application installation
from Instance, dependency validation, and production application delivery
are not implemented. See [Platform lifecycle](../../doc/platform-lifecycle.md#application-installation).

All Platform-changing commands run as `smith` on the owner of the
active-master box, `boxa-ops`. If starting from a runner, enter the
controller first:

```sh
tailscale ssh smith@boxa-ops
cd ~/src/klokast/klokast-box
```

The runner installer runs as `smith`. App runtime commands consume only the
exported grant; use an account with the required app-scoped target access.

## Safety Baseline

Before mutating resources:

1. Confirm the repo is clean, pushed, and at the intended commit.
2. Refresh current Platform state:

   ```sh
   ansible/bin/platform-map refresh \
     --boxes boxa,boxb \
     --resources-registry ~/private/klokast/platform-resources.yml \
     --remote-scope full
   ansible/bin/platform-map validate
   ```

3. Snapshot router, backend, and DMZ resource state on both boxes:
   - `/etc/nftables.nft`
   - `/etc/klokast/app-resources/`
   - `/etc/klokast/platform-resources/`
   - `nft list ruleset`
   - Podman pod/container state on `bak` and `dmz`

4. Verify management access is present before and after every apply:
   - controller can SSH to `boxa-router`, `boxa-bak`, `boxa-dmz`,
     `boxb-router`, `boxb-bak`, and `boxb-dmz`;
   - `tailscale-management-input` remains in persisted and live nftables state.

Do not run `nextcloud` and `nextcloud-v2` active ingress at the same time:
both use the stable `next` private hostname and `tag:nextcloud`.

## Instance State Sequence

Change desired state in the private Instance repository. Validate, commit,
push, and synchronize each test state before reconciliation. See
[Instance desired state](../../doc/klokast-instance-specification.md).
For absent applications, remove placement and feature fields and declare
the retained data. `$REGISTRY` below is the
compatibility selector `~/private/klokast/platform-resources.yml`; the tools
read the validated Instance view. Edit desired state in Instance.
Set `NEXTCLOUD_V2_MAGICDNS_SUFFIX` to the Instance Tailnet DNS name for all
application commands.

### S0: Remove Nextcloud Resource Claims

Set `desired-state: absent` for `nextcloud` and `nextcloud-v2` in the Instance.
Remove their placement and feature fields. Keep their retained data declared.

Run:

```sh
ansible/bin/platform-resources --registry "$REGISTRY" lint
ansible/bin/platform-resources --registry "$REGISTRY" --app nextcloud diff
ansible/bin/platform-resources \
  --registry "$REGISTRY" \
  --app nextcloud \
  --approved-commit "$(git rev-parse HEAD)" \
  apply
ansible/bin/platform-resources --registry "$REGISTRY" --app nextcloud verify
```

Expected:

- `app-nextcloud-` live rules and keyed snippets are gone;
- aggregate include files are empty compatibility anchors;
- controller SSH remains working.

Repeat for `nextcloud-v2` if any previous v2 test state exists.

### S1: All Applications Absent

Set all applications to absent. Remove their placement and feature fields,
and declare their retained data.

Run a full apply:

```sh
ansible/bin/platform-resources \
  --registry "$REGISTRY" \
  --approved-commit "$(git rev-parse HEAD)" \
  apply
ansible/bin/platform-resources --registry "$REGISTRY" verify
```

Expected:

- target metadata exists under `/etc/klokast/platform-resources/`;
- `app_resource_effective_files` is empty;
- keyed include directories contain only sentinel files;
- no non-management app path is reachable.

### S2: Enable Nextcloud v2 Only

Set `nextcloud-v2` to present in the Instance, with `boxa` as active master
and `boxb` as passive backup. Disable optional public ingress. Use only fields
accepted by the [Instance schema](../../schemas/klokast-instance-v1.schema.json).

Run:

```sh
ansible/bin/platform-resources --registry "$REGISTRY" --app nextcloud-v2 show
ansible/bin/platform-resources --registry "$REGISTRY" --app nextcloud-v2 diff
ansible/bin/platform-resources \
  --registry "$REGISTRY" \
  --app nextcloud-v2 \
  --approved-commit "$(git rev-parse HEAD)" \
  apply
ansible/bin/platform-resources --registry "$REGISTRY" --app nextcloud-v2 verify
```

Expected resources on both boxes:

- router forward from `dmz` to `bak` on TCP `8080`;
- backend VM input from `dmz` to `bak` on TCP `8080`;
- effective keyed snippets owned only by `nextcloud-v2`.

Then prepare app execution:

```sh
apps/nextcloud-v2/bin/nextcloud-v2ctl infra-prepare \
  --active-master boxa \
  --passive-backup boxb \
  --resources-registry "$REGISTRY"

apps/nextcloud-v2/bin/nextcloud-v2ctl resource-grant-check \
  --active-master boxa \
  --passive-backup boxb \
  --resource-grant /var/lib/klokast/approved-state/apps/nextcloud-v2/grant.json
```

Install `klokast-node` on selected Podman VMs if not already installed:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg ansible-playbook -vv \
  -i ansible/execution-inventory/hosts \
  apps/nextcloud-v2/ansible/playbooks/82-klokast-node.yml \
  --limit boxa-bak,boxa-dmz,boxb-bak,boxb-dmz
```

Build and load digest-pinned OCI archives before runtime install. Then run:

```sh
apps/nextcloud-v2/bin/nextcloud-v2ctl install \
  --active-master boxa \
  --passive-backup boxb \
  --resource-grant /var/lib/klokast/approved-state/apps/nextcloud-v2/grant.json

apps/nextcloud-v2/bin/nextcloud-v2ctl verify \
  --active-master boxa \
  --passive-backup boxb \
  --resource-grant /var/lib/klokast/approved-state/apps/nextcloud-v2/grant.json
```

Expected:

- active backend pod is running on `boxa-bak`;
- passive backend pod is stopped on `boxb-bak`;
- active DMZ ingress/proxy is running on `boxa-dmz`;
- passive DMZ ingress/proxy is stopped on `boxb-dmz`;
- `/var/lib/klokast/status/nextcloud-v2.json` reports success;
- `https://next.<tailnet>/status.php` reaches the active site.

### S3: Add an Independent App

Enable `immich` on `boxa/boxb` and apply only that app:

```sh
ansible/bin/platform-resources \
  --registry "$REGISTRY" \
  --app immich \
  --approved-commit "$(git rev-parse HEAD)" \
  apply
ansible/bin/platform-resources --registry "$REGISTRY" --app immich verify
ansible/bin/platform-resources --registry "$REGISTRY" --app nextcloud-v2 verify
```

Expected:

- Immich adds distinct TCP `2283` resources;
- existing Nextcloud v2 keyed snippets are unchanged;
- both app resource verifications pass;
- if Immich runtime is installed, `https://photos.<tailnet>` is reachable.

### S4: Add Static Site Egress Resources

Enable `static-site` on `boxa` and apply only that app:

```sh
ansible/bin/platform-resources \
  --registry "$REGISTRY" \
  --app static-site \
  --approved-commit "$(git rev-parse HEAD)" \
  apply
ansible/bin/platform-resources --registry "$REGISTRY" --app static-site verify
```

Expected:

- `static-site` adds GitHub SSH-over-HTTPS egress on TCP `443`;
- Cloudflare egress snippets for TCP/UDP `7844` are added;
- Nextcloud v2 backend HTTP snippets are unchanged;
- static-site is reachable if runtime secrets/images are configured.

### S5: Remove Nextcloud v2 Without Wiping Data

Remove app runtime while its grant and placement are still available. Then
set Nextcloud v2 to absent in the Instance, keep placement explicit, and
reconcile its resources. Keep `static-site` present.

Run:

```sh
apps/nextcloud-v2/bin/nextcloud-v2ctl remove \
  --box boxa \
  --resource-grant /var/lib/klokast/approved-state/apps/nextcloud-v2/grant.json
apps/nextcloud-v2/bin/nextcloud-v2ctl remove \
  --box boxb \
  --resource-grant /var/lib/klokast/approved-state/apps/nextcloud-v2/grant.json
```

After setting Nextcloud v2 to absent, run:

```sh
ansible/bin/platform-resources --registry "$REGISTRY" --app nextcloud-v2 apply
ansible/bin/platform-resources --registry "$REGISTRY" --app nextcloud-v2 verify
```

Expected:

- Nextcloud v2 runtime, timer, desired JSON, status JSON, rendered kube files,
  containers, and local config are removed;
- named Podman volumes are preserved;
- Nextcloud v2 TCP `8080` resources are removed because `static-site` no
  longer consumes the Nextcloud backend WebDAV endpoint;
- `next.<tailnet>` no longer serves v2.

### S6: Remove Static Site Resources

Disable `static-site` and apply only that app:

```sh
ansible/bin/platform-resources \
  --registry "$REGISTRY" \
  --app static-site \
  --approved-commit "$(git rev-parse HEAD)" \
  apply
ansible/bin/platform-resources --registry "$REGISTRY" --app static-site verify
```

Expected:

- static-site TCP `443` GitHub egress is removed;
- static-site Cloudflare egress snippets are removed;
- controller SSH still works to all selected hosts.

### S7: Destructive Wipe Test

Run only on a test box or after explicit backup confirmation:

```sh
apps/nextcloud-v2/bin/nextcloud-v2ctl remove \
  --box BOX \
  --wipe-data \
  --resource-grant /var/lib/klokast/approved-state/apps/nextcloud-v2/grant.json
```

Expected:

- named Podman volumes are deleted;
- no v2 runtime state remains.

## Acceptance Criteria

- App-scoped apply mutates only resource keys owned by the selected app.
- Full apply and repeated app-scoped applies converge to equivalent effective
  snippets.
- Duplicate shareable claims produce one keyed nft file with multiple owners.
- Removing one owner preserves shared resources.
- Removing the last owner deletes the effective keyed snippet.
- Disabled app resources disappear from persisted snippets and live nftables.
- `klokast-node verify` updates status only and does not restart or repair pods.
- Active/passive behavior is enforced: active reachable, passive stopped.
- Tailscale SSH management remains available after every apply.

## Assumptions

- Test boxes are `boxa` active and `boxb` passive.
- The owner of the active-master box is `boxa-ops`.
- Static-site is the shared-ownership test app because it reuses Nextcloud
  backend TCP `8080`.
- Immich is the independent coexistence test app because it uses backend TCP
  `2283`.
- Runtime cutover to `next.<tailnet>` happens in a maintenance window if
  `nextcloud` is in production.
