Platform lifecycle determines which privileged implementation is allowed to run.

The Platform lifecycle modes are:

1. **development**: easy, may change the Platform freely, Platform code is allowed to perform privileged operations.
2. **production**: restricted, may execute only an admitted Platform release.

## Development and production are deployment properties

Development and production describe the trust model of a running Klokast deployment. They are not stages that a deployment transitions between during normal operation.

A **development deployment** runs mutable Platform code under developer authority. Privileged code may be edited, rebuilt, and redeployed directly.

A **production deployment** runs only an admitted Platform release. Its privileged Platform implementation is protected from modification by autonomous agents and ordinary runtime processes.

Code moves from development into production through a release boundary:

development work -> testing -> Platform release -> human admission -> production deployment

This is not a transition of the development deployment itself into production. The release produced and tested during development is admitted into a separate production trust environment.

Likewise, a production deployment must not expose a normal operation that turns it into an unrestricted development deployment. Disabling production code protections is a recovery or reprovisioning action outside the normal Platform lifecycle.

The essential distinction is:

> Development determines which code may become a Platform release.
> Production determines which released code is allowed to execute with privileged authority.

## Development

Development mode is optimized for rapid Platform iteration:
- there is no Integrity-TCB guarantee
- code can be tested and iterated freely without code-admission authorizations

The developer and the [development agent](threat-model.md#development-agent) are the root authority. They can:

- inspect the Platform
- diagnose missing functionality
- propose or write new Platform automation
- introduce arbitrary Platform code changes
- modify Platform source code
- edit, validate, commit and push private Instance desired state through ordinary Git on the platform owner
- add or change privileged automation
- modify Ansible playbooks, compilers, executors, schemas, and syscalls
- deploy directly from a mutable working tree
- repeatedly rebuild and restart Platform components

The focus of development is to gradually convert operational intelligence into deterministic automation.

Only a development deployment has the AI runner `<box>-air`, its Git write
access, and the Tailnet grants that let `agent` reach `smith` on the
controllers. These components do not select the lifecycle: the deployment
property selects it at provisioning. A production deployment must refuse to
create a runner or to render its grants. The
[AI runner](airunner.md#development-only) names the checks that refuse them.

## Production

Production is optimized for controlled Platform integrity.
Production can identify which Platform implementation was admitted
and prevent unauthorized replacement of it.

Production has no AI administrator and no AI runner. Deterministic automation
of the admitted release operates it; see
[No AI agent in production](threat-model.md#no-ai-agent-in-production).

The production Platform implementation is not writable by:

- user-agents
- application workloads
- ordinary unprivileged Platform processes
- operator commands other than release admission

In production mode, code has no privileged authority until it is included in a Platform release that passes the production admission boundary.

The human operates production with `kk`, through named Platform operations
only. In production, `kk` must not open a general `smith` shell, run arbitrary
Ansible, or run code outside the admitted release. Otherwise the operator's
computer, and each AI on it, gets the authority that production removes from
AI agents.

## Application installation

Applications must be installable from authorized Instance declarations in both
development and production. Installation must not require development mode.
The Instance selects applications, placement, and permitted capabilities; see
[Instance desired state](klokast-instance-specification.md). Each application
comes from a [connector](connectors.md) that the family admin selects. In
production, the Platform uses a connector only after it verifies the
maintainer signature; see [trust](connectors.md#trust).

In production, admitted Platform mechanisms supply resources and app-scoped
inputs. Application-owned code configures and runs the application within its
granted environment. Adding an application that uses existing supported
resource types does not by itself require a new Platform release. Capability
expansion follows [the threat model](threat-model.md#capability-admission).

A new privileged host hook, resource type, broker action, or other Platform
mechanism requires Platform release admission. Moving code into `apps/` does
not change its execution authority. Application code must not receive a
general controller shell or infrastructure credentials to install itself.

The current controller application tools still use development-only resource
interfaces. Automatic installation from Instance, production application
delivery, and dependency validation remain implementation work. This contract
does not permit bypassing their current lifecycle guards.

## Platform release

A Platform release is the unit of production code admission.

It contains the coherent Platform implementation required by the deployment, including:
- privileged executors
- compilers
- schemas
- playbooks
- automation

It specifies:
- version
- source identity
- artifact identity
- privileged Platform code
- approved automation

A production deployment runs a specific approved Platform release.

A release for production must provide the operations of the full deployment
lifecycle: install, update, backup, restore, replace and recover. Without one
of them, a task would need a development agent, which production does not have.

Test a release as built, on a test deployment with the production lifecycle,
no runner and no manual step. In development, the agent can fill a gap by hand,
so the gap stays hidden until this test.

Compromise of a development environment should not provide the ability to push a production release.

## Production upgrade

A production Platform upgrade changes the Integrity-TCB.
It requires human authorization.
The human can only authorize the new Platform release as a whole.

- In development: development and testing produce a release artifact, which may then be admitted into a production deployment.
- In production: a scheduled job finds a new release in the Klokast upstream
  repository and notifies the human. The human approves the whole release with
  `kk`. A deterministic job applies it; each replaced root is
  [accepted or fenced](architecture.md#complete-before-boot-accepted-or-fenced).
