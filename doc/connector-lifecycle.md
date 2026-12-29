# Connector lifecycle

How the controllers add, update, build and remove a [connector](connectors.md)
of the Instance. A maintainer does not need this document: the interface
between a connector and the Platform is in
[application connectors](connectors.md).

## Declaration and lifecycle

The family admin uses these `kk` commands. They do not use the
`kk app` form, because `kk` reserves no application name. The platform owner
does the work with `ansible/bin/platform-connector`; the MacBook only shows
the report and asks for the confirmation.

`kk connector add NAME --repository URL --commit ID --key KEY --box BOX [--set ID=VALUE]...`:

1. Fetch the connector at the commit and verify the signature with the key.
   `KEY` is the public key or its `.pub` file. An unconfirmed connector stays
   in a temporary directory.
2. Validate the manifest with the schema of the installed Platform release.
   Refuse another manifest interface version.
3. Show the requested capabilities in plain words, and the key fingerprint:
   zones, public ingress, Tailnet identity, devices, storage, dependencies and
   operations. The family admin confirms. `add` stops here while the Tailnet has
   a machine with the tag of the application: a removal on some box did not
   end, and two active VMs would each accept data. The error gives the command
   that completes the removal.
4. Refuse a missing dependency (planned: manifest version 1 has no dependency
   field). `kk` does not add a dependency itself; see
   [application dependencies](klokast-instance-specification.md#application-dependencies).
5. In production, refuse a manifest that needs a resource type that the
   installed release does not have. That needs a new Platform release.
6. Run `platform-instance sync` on each controller. It takes the operation
   lock of the controller, so a controller that updates or does not answer
   stops the change here, before the publication.
7. Write the [application source](klokast-instance-specification.md#application-source),
   the placement and the
   [VM addresses](klokast-instance-specification.md) in a private clone of the Instance, check and compile it
   there, and push it. The live checkout never holds an unchecked change. A
   publication stops if the Instance or the connector changed after the
   confirmation.
8. Run `platform-instance sync` on each other controller. If a sync fails,
   stop: that controller would apply the previous declaration.
9. Apply: `platform-apply network` on the platform owner, then an apply job on
   the owner of each box with a VM of the application. The job applies the
   router rules of that box
   (`platform-resources --app NAME --box BOX apply`), then builds the VM
   (`platform-connector-vm build`). `kk` follows the steps of the job and
   shows the end of its log when it fails.

The apply job runs detached on the owner of the box, so a closed MacBook
connection does not stop it; `platform-connector-vm status --operation ID`
shows it. A job starts only when the owner runs the implementation commit that
checked the change on the platform owner; else it names both commits. One job
of an application on a box runs at a time. The jobs are in
`/var/lib/klokast/connector-jobs` on that controller. The apply also runs when
the Instance did not change, so the same command completes an apply that
failed. A repeated removal runs on each box, because the Instance no longer
names the placement.

Repeat `--box` for more boxes; for an active-passive application, the first box
is the active one. An application that has a declaration without a source, or
that is absent, can keep its declared placement or data.

`update` does not change the placement. To move an application, or to exchange
its active and its passive box, use `kk connector remove NAME`, then
`kk connector add` with the new boxes. The removal stops each VM first, so two
active VMs never run at the same time, and the data disks stay.

`kk connector update NAME --commit ID [--key KEY] [--set ID=VALUE]...` does
the same checks. It shows only what changes. A new capability, a new key or a
changed [parameter](connectors.md#parameters) needs a new confirmation.

`kk connector remove NAME` sets `desired-state` to `absent`. The retained data
of the application stays; see
[application presence and retained data](architecture.md#application-presence-and-retained-data).
The Instance has no absent state for an application without data: the command
removes its declaration.

After the publication and the sync, `kk connector remove` starts a removal
job on the owner of each box of the previous placement, then applies
`platform-apply network` on the platform owner. Keep this order: the
controller sees a connector VM, and can revoke its identity, only while the
Tailnet policy declares its tag. The job retires the VMs that the
[build records](#vm-build-and-retirement) name, then removes the router rules of the
application on that box:
`platform-resources --app NAME --box BOX apply-removal` removes each router
rule that names the application as its owner. It does the same for a removed
declaration and for an absent application that keeps data. A removal job refuses an
application that the Instance declares present.

## VM build and retirement

On the controller that owns the box, `ansible/bin/platform-connector-vm build`
downloads all inputs, stops the previous VM, then builds, qualifies and starts
the new one. A failed download leaves the previous VM as it is. The build
reports success only when the Tailscale API shows the one new identity of the
VM, with its tag, connected to the control server. It waits for that up to 5
minutes, then fails with the state that it saw; the VM stays installed and
recorded, so `retire` can remove it. There is no rollback. If an update renamed
the VM, the build first removes the VM of the old name. `health` is what `kk status BOX-NAME` shows. `retire` removes the VM
and its identity; its data disk stays.

Each build records the VM that it installed in
`/home/smith/private/klokast/connector-vms/VM.json` on that controller, which
keeps it across [restarts and replacements](platform-updates.md#retained-controller-and-runner-state).
`retire` reads only these records, not the Instance, so it also removes a VM
that the Instance no longer declares. The build logs in
`/var/lib/klokast/connector-vms` last until the controller restarts. A removal
job that finds no record fails if the Tailnet still has a machine of the
application on the box.

## Reconstruction

Each controller keeps a copy of each pinned connector revision, the bare Git
repository `~/private/klokast/apps/NAME/connector/COMMIT.git`. A controller
replacement retains it. VM replacement and recovery use this copy, not the Git
host. Each read of the manifest verifies the signature again with the key in
the Instance (`ansible/lib/connector_source.py`). An application with a source
never uses a manifest of `apps/`.

`platform-instance sync` fetches the missing revisions as a
[public download](vpn-egress.md#controller-public-downloads) before it moves
the Instance checkout. If a download fails, the
controller stays on its previous Instance. After a change without
`kk connector`, or for a new controller, run it on each controller:
`ansible/bin/platform-instance sync`. A computer without the copy cannot check
an Instance that declares a connector.
