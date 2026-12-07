# Application connectors

Klokast is the base Platform: the boxes, dom0, the router, the controllers, the
Tailnet and their automation. Applications are outside the scope of the
Klokast project. A family admin who wants an application selects a
**connector** from a maintainer that they trust, and declares it in the
Instance. The Klokast project does not vet connectors. The base contains each
connector to the capabilities that the family admin approved; see
[application connectors](threat-model.md#application-connectors).

This document is the target design. The declaration, verification and
isolation mechanisms are not implemented. The current applications are in the
[`apps/`](../apps/README.md) directory of this repository; see
[transition](#transition).

## Connector

A connector is a public Git repository that integrates one application with
the Platform. Its maintainer owns it: for example the upstream project of the
application, the Klokast developer, or another person. A connector contains:

- the **manifest**: the resources, flows and capabilities that the application
  requests; see [app manifests](architecture.md#app-manifests). The manifest
  declares the manifest interface version that it uses.
- the **entry point**: one fixed program that the Platform starts in each VM
  of the application. It configures, starts, verifies, backs up and stops the
  application inside that VM. It is the
  [target-local application runner](architecture.md#target-local-application-runner).
- the **image recipes**: the inputs of the application images.
- the **operations**: named commands, for example `upload` or `promote`. The
  manifest declares each operation and its arguments. The family admin runs
  one with `kk app NAME OPERATION`, and the entry point runs it inside the VM.

A connector contains no code for dom0, the router, a controller or the family
admin's computer.

## Trust

The family admin decides which maintainers to trust, as for other open-source
software. The Instance records this decision for each application:

- the **maintainer key**: the public key that signs the connector releases;
- the **commit**: the exact connector revision to use.

The maintainer signs each release commit with an SSH signature (Git
`gpg.format=ssh`) and a P-384 key, `ecdsa-sha2-nistp384`. This is the interim
value of [cryptography rule 4](cryptography.md#rules), listed in the
[exceptions](cryptography.md#exceptions) until OpenSSH has an ML-DSA key type.
The Platform accepts no other signature algorithm for connectors.

The pin stops later changes: a new push to the repository does not change what
the Platform runs. The signature proves that the maintainer made the commit.
Without it, the family admin would trust each account that can push to the
repository, and the Git host.

In production, the Platform uses a connector only after it verifies the
signature of the pinned commit with the declared key. A development deployment
can omit the key; it then uses the pinned commit without a signature check.

A new maintainer key is a trust change that the family admin makes explicitly.
The Platform cannot detect a leaked maintainer key: the family admin replaces
or removes the key.

## What runs where

| Connector part | Where it runs | Account |
| --- | --- | --- |
| Manifest | Read as data by the [resource compiler](architecture.md#resource-compiler) on the controller | None: it is not executed |
| Entry point and operations | Only in the VMs of the application | An unprivileged account |
| Image recipes | An isolated build VM | The build VM account |

No connector code runs on dom0, the router, a controller or the family admin's
computer. Thus a compromised connector reaches only its own VMs, its own data
and its approved flows.

Each connector has its own VMs. Two connectors never share a VM, because the
family admin trusts their maintainers separately. See
[workload placement](architecture.md#workload-placement) and
[flow control inside a zone](architecture.md#flow-control-inside-a-zone).

The base contains no application name. The resource compiler derives the
Tailnet tag `tag:app-<name>` of each application, and its grants, from the
Instance name and the compiled manifest. See
[overlay management plane](architecture.md#overlay-management-plane).

## Declaration and lifecycle

The family admin uses these planned `kk` commands. They do not use the
`kk app` form, because `kk` reserves no application name.

`kk connector add NAME --repository URL --commit ID --key KEY`:

1. Fetch the connector at the commit and verify the signature with the key.
2. Validate the manifest with the schema of the installed Platform release.
   Refuse another manifest interface version.
3. Show the requested capabilities in plain words, and the key fingerprint:
   zones, public ingress, Tailnet identity, devices, storage, dependencies and
   operations. The family admin confirms.
4. Refuse a missing dependency. `kk` does not add a dependency itself; see
   [application dependencies](klokast-instance-specification.md#application-dependencies).
5. In production, refuse a manifest that needs a resource type that the
   installed release does not have. That needs a new Platform release.
6. Write the [application source](klokast-instance-specification.md#application-source),
   commit and push the Instance, and request the apply from the owner of each
   selected box.

`kk connector update NAME --commit ID [--key KEY]` does the same checks. It
shows only what changes. A new capability or a new key needs a new
confirmation.

`kk connector remove NAME` sets `desired-state` to `absent`. The retained data
of the application stays; see
[application presence and retained data](architecture.md#application-presence-and-retained-data).

## Interface version

A Platform release accepts one manifest interface version. It refuses a
connector that declares another version. When the base changes the interface,
each connector moves to the new version.

## Reconstruction

The controller keeps a copy of each pinned connector revision with its
verified signature, and backups include it. VM replacement and recovery use
this copy, not the Git host. The controller fetches a new revision as a
[public download](vpn-egress.md#controller-public-downloads).

## Transition

The applications in `apps/` are the current implementation. Each moves to its
own connector repository with its own maintainer key. The Klokast developer
maintains these connectors as a maintainer like any other, with no privilege
in the base.

Before a move, classify each entry. An entry that the base itself uses, or that
needs a resource that only the base can grant, is a base function and stays in
this repository: for example `bootstrap-iso-debian` and `ops`.

These changes come before the first connector from another repository:

- Image builds in an isolated build VM. Today `platform-image-build` builds the
  application images on the controller.
- No application name in the base. Today the Tailnet policy template, the
  purposes of `ts-authkey-mint` and the resource compiler name applications.
- Operations through `kk app NAME OPERATION` instead of the MacBook clients of
  the [current client contract](../klokast-dev/README.md#application-client-contract).
- [Flow control inside a zone](architecture.md#flow-control-inside-a-zone).
- The Instance [application source](klokast-instance-specification.md#application-source)
  fields and their verification.
