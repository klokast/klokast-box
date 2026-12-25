# Threat model

Human-approved Platform code defines privileged mechanisms.
Authorized policy defines their permitted scope.
Schedules, Platform checks and human commands invoke them.
No AI agent has authority in a production deployment.

Klokast separates **Platform infrastructure** from **user workloads**.

The Platform infrastructure includes the components that enforce isolation, networking, identity, storage, updates, and orchestration.
User workloads include applications, containers, and user-agents running inside the environments provided by the Platform.

The primary security goal is:

> Compromise or malfunction of a user workload, external dependency, or AI agent must not silently redefine the Platform's security boundaries.

Klokast favors a small number of strong trust boundaries over approval ceremonies for routine operations.

## Integrity-TCB

The **integrity Trusted Computing Base (integrity-TCB)** is the minimum set of components whose compromise can redefine or bypass Platform security policy.

It includes the infrastructure enforcement layer and the approved privileged automation that controls it.

Typical members include:

- `<box>-dom0`;
- `<box>-router`;
- the privileged parts of `<box>-ops`;
- infrastructure credentials and authorization mechanisms;
- Platform policy, validation, compiler, and executor code;
- approved Ansible playbooks and other privileged automation;
- the mechanism that admits Platform software into production.

The integrity-TCB protects the integrity of Platform boundaries.
It is not intended to guarantee uninterrupted availability.

The integrity-TCB should remain as small and deterministic as practical.

## AI agents

The **development agent** is the AI agent that develops the Platform. It runs
as `agent` on the [AI runner](architecture.md#box-air), and only in a
development deployment.

### No AI agent in production

A production deployment has no AI administrator, no AI runner and no AI agent
with Platform authority. Deterministic automation of the admitted release
operates it: Ansible playbooks, Python wrappers and the other Platform code.
This automation keeps what development learned, as code with fixed rules.

An operation in production starts in one of these ways only:

- a schedule of the admitted release, for example the nightly update window;
- a Platform check that starts a declared action, for example the list
  renewal of the [VPN relay check](vpn-egress.md#relay-check);
- a human command through a named Platform operation.

The attacker in scope is a prompt injection. Logs, application data, web
content and release notes can contain text from an attacker. In production,
this text goes only to parsers with fixed rules. No AI model reads it with
Platform authority.

Deterministic means fixed decision rules and recorded inputs. It does not mean
fixed package versions: image builds select current upstream packages, and the
[qualification gates](architecture.md#complete-before-boot-accepted-or-fenced)
accept or fence each result.

If the automation cannot do an operation, the job stops and reports the cause.
The human then runs an existing operation, or reproduces the failure in a
development deployment. A fix goes to production only in a new admitted
release. The human can ask an AI for advice outside the Platform. That AI has
no Platform credentials, and the human decides each command.

### Development agent

In development, the development agent may modify, deploy, and execute Platform
code and privileged automation as part of normal development. A development
deployment therefore does not provide the production code-integrity guarantee.

The runner, its controller access and its Git write access exist only in a
development deployment. They do not select the lifecycle; see
[Platform lifecycle](platform-lifecycle.md#development).

## User workloads

Applications, application containers, user-agents, and application-specific automation are outside the integrity-TCB.

They may request capabilities but must not directly control:

- Xen or `dom0`;
- router or infrastructure firewall policy;
- Platform identities or infrastructure credentials;
- infrastructure networking;
- privileged Platform code.

Compromise of one user workload should be contained to the capabilities explicitly granted to that workload.

A user-agent is an AI agent inside an application. It is a user workload in
development and in production: it has only the grants of its application and
no Platform authority.

## Human authority

The human is the root authority for durable changes to Platform trust or deployment authority.

There are two distinct admission decisions.

### Code admission

Code admission decides which privileged Platform implementation is trusted.

In production, admitting a new Platform release is a human-authorized change to the integrity-TCB.

Once admitted, the schedules and checks of that release use its mechanisms without further human approval for each execution.

### Capability admission

Capability admission decides what a deployment, application, workload, or identity is allowed to do.

Human authorization is required when a change expands durable authority beyond what is already authorized.

Examples include installing an application with new capabilities, adding infrastructure identity, or granting access across an existing security boundary.

The human should authorize semantic capabilities that can be understood, not generated implementation details such as nftables rules or Ansible tasks.

## Autonomous operation

Operations within already-approved code and already-authorized policy may execute autonomously.

Examples include:

- applying an approved firewall policy;
- restarting or replacing a failed service;
- A/B updating a container;
- renewing certificates;
- running backups;
- replacing a VM image to apply routine OS and package updates;
- restoring desired state after drift.

Automation should not require human approval merely because its implementation performs privileged actions.

## Desired state and observation

The private Instance repository describes durable **desired state** for one Platform deployment.

Observed runtime state describes what currently exists.

Observation is evidence, not authority.
It must not silently become desired state.

The Platform reconciles observed state toward authorized desired state.

### No drift

The Platform is designed to avoid drift. Drift is a difference between the
runtime state and the declared desired state that comes from a change outside
an approved process. The approved processes are the provisioning playbooks,
the image builds and replacements, and the controller jobs.

- The declaration is the Platform code and the Instance repository. The
  Instance declares which applications are present and on which boxes. The
  manifest of each application lists its VMs and its containers. An application that the Instance does not declare is thus only
  a set of VMs or containers that are not declared.
- Automation moves runtime state toward the declaration. It does not adopt or
  keep a change that it observes. For example, after a dom0 reboot, the
  [reboot job](dom0-updates.md#activation) starts only the
  declared VMs, and then shuts down the VMs that run but are not declared. It
  does not start a VM again because it ran before the reboot: that VM can come
  from a start outside an approved process.
- Remove the tools that make changes outside the approved processes possible,
  when the role does not need them. For example, `<box>-air` and the other VM
  images, except the controller image, contain
  [no runtime `apk`](architecture.md#guest-image-and-enrollment). Thus
  nobody can add a package outside the provisioning playbooks and the image
  builds. An update replaces the image.
- Retained storage keeps only declared state. For example, each `<box>-air`
  boot removes the home files that are not
  [retained runner state](airunner.md#retained-home),
  such as an edited `~/.bashrc`.
- A check that finds drift reports it. It does not make the drift the new
  desired state. `kk status` names the VMs and the containers that run but are
  not declared, and the reboot job names the autostart links that differ from
  the declaration. To keep a change, declare it in the Platform code or the
  Instance repository, then apply it through an approved process.

## Public Platform code and private Instance state

The public `klokast/klokast-box` repository contains reusable Platform implementation.

Each deployment has a private Instance repository containing deployment-specific desired state.

Code in the public repository does not gain production authority merely because it exists on a branch.
Production authority comes from Platform code admission.

A modification to the private Instance repository does not by itself authorize an expansion of deployment authority.
Authority-expanding changes must enter through the applicable human authorization path.

## External software and services

Klokast necessarily trusts external software and service providers within the scope where their software or service has authority.

Examples include:

- operating-system repositories;
- application developers;
- container registries;
- Git hosting;
- Tailscale;
- other integrated infrastructure providers.

Human confirmation of every upstream update does not materially improve security when the human cannot audit the update.

Protection should instead come from authenticated release channels, isolation, least privilege, small TCBs, backups, rollback, and recovery procedures.

### Application connectors

Applications are outside the scope of the Klokast project. The family admin
selects each application [connector](connectors.md) and decides to trust its
maintainer. The Klokast project does not vet connectors.

The attacker in scope is a malicious or compromised connector, or a leaked
maintainer key. It can misuse the capabilities that the family admin approved
for its application, and it can read and change the data of that application.
It must not reach dom0, the router, a controller, the family admin's computer,
another application, or a flow that the family admin did not approve. The base
enforces this containment; the security of the base does not depend on the
quality of a connector.

The input of an [operation](connectors.md#operations), for example the token of
a tunnel, goes from the family admin to the VM of its application. The platform
owner keeps it only in memory, and sends it only to the Tailnet machine with
the name and the only tag of that VM. A compromised connector can read the
secrets of its own application, not those of another application. Only the
controllers reach the operation port of a VM.

<a id="network-censorship"></a>
## Network censorship (Great Firewall of China)

The Great Firewall of China (GFW) filters each path between mainland China and
the rest of the Internet. A box in China and every peer of that box use such
paths. The GFW is a main cause of unavailability of the Platform. Its effects
are often hidden: they look like a slow network, a bad mirror or a defect of a
tool, and they change with the time of day, the date, the address family and
the destination.

The GFW is an attacker on availability. It can block, slow or cut a flow, and
it can give false DNS answers. It must not change what the Platform installs
or runs: each flow is encrypted and authenticated (TLS, WireGuard, SSH), and
each download has a signature or a digest. A false answer thus makes an
operation fail; it does not change the operation.

Techniques that the Platform saw:

- false DNS answers for blocked names;
- resets or a TLS end-of-file on a direct connection, for example to
  `github.com`;
- packets lost without a signal to some addresses, for example to Tailscale
  DERP and control servers in Europe on 2026-12-17;
- loss and low speed at the evening peak of China, about 12:00 to 16:00 UTC;
- VPN sessions that stop without a signal, and relays that become blocked;
  many relay tests at the same time are a pattern that can identify them
  ([relay check](vpn-egress.md#relay-check));
- different results for IPv4 and IPv6: on 2026-12-17, IPv4 to the Tailscale
  servers in Europe failed while IPv6 to the same servers worked.

Rules:

- A cut of some minutes on a cross-border path is normal operation. Each
  operation that needs the path fails with a clear error; it does not hide the
  cut with a retry ([root causes](../AGENTS.md#root-causes-not-retries)).
- The gateway of the box sends a domain through the VPN relays or directly,
  from a list ([vpn-egress](vpn-egress.md)). The Tailnet does not depend on the
  VPN provider: its connections use the direct path, over IPv6 first where the
  ISP gives IPv6 ([gateway IPv6](architecture.md#gateway-ipv6)).
- The integrity of an input never depends on its path.
- A failure on a cross-border path is not proof of the GFW. Record each
  suspected case, with its evidence, in the operations journal case `gfw` of
  the platform owner, and mark it as confirmed, suspected or ruled out. These
  records show which techniques recur and which design changes they need.

## Controller compromise

The attacker in scope runs code as root on one `<box>-ops`. Examples are a
malicious upstream package in the controller image, a defect in a parser of
downloaded content, and, in development, a prompt injection in a runner agent.
The runner has the `smith` account on its controller.

This section gives two goals of the target design. They are not implemented;
see [current gaps](#current-gaps).

### Goals

- Eviction: a replacement of the ops root removes the attacker, when the
  attacker did not get access outside that root. Only the retained data LV
  crosses a replacement.
- Containment: a compromised box does not give the attacker access to another
  box. The [guardian](architecture.md#authority) ring must not move a
  compromise from one box to the next box.

### Rules of the target design

1. Retained data is data. The retained data LV keeps only the listed files.
   Each reader checks the format of each value. No program reads a retained
   file as code, or as a configuration that can start a command. Examples of
   such configurations are a Git configuration, an SSH client configuration
   and an Ansible variables file: Ansible runs the templates in it.
2. The old root is not a source of trust for the new root. The trust anchors
   of a new root come only from the admitted Platform release, the Instance
   and the signatures of the upstream suppliers.
3. A box is not a source of trust for another box. A peer controller, also
   the guardian, supplies availability: it schedules, transports and
   restarts. It does not supply integrity.
4. The target box does the verification. A component that the sender cannot
   change verifies each input against the anchors of rule 2. This component
   is the dom0 of the target box, or a networkless build guest that this dom0
   starts. The sender is the controller of the box or its guardian. It is a
   transport that is not trusted.
5. Access stays in one box. A controller has no shell on a machine of
   another box. It sends requests to a narrow interface, and the dom0 that
   receives them validates them. Each credential of a controller has the
   scope of its own box.

A Platform-scope credential, for example the Tailnet policy or write access
to the Instance, gives access to all boxes. Containment does not apply to the
box that holds such a credential. A compromised guardian can also stop or
delay the work on the box that it guards. This is a loss of availability
only.

### Current gaps

Today, a compromise of one controller gives the attacker access to all boxes,
and a replacement of the ops root does not remove the attacker:

- The Tailnet policy lets each `tag:ops` log in as `neo` on each dom0, and
  `neo` gets root through `doas`. Each `tag:ops` can also log in as `smith`
  on each other controller, and as `root` on each NanoKVM.
- Each controller holds the Tailnet credentials. In development, each
  controller also has write access to the Instance.
- The guardian ring moves a compromise from box to box. The guardian sends
  the source, the rendered files and the commands that configure the
  controller of the box that it guards. That controller guards the next box.
- The ops VM keeps whole directories on its retained data LV, so a file that
  the old root writes there stays. The Instance checkout and the frozen inputs
  of an operation are not such code: the finalizer makes the Instance checkout
  again ([controller source](controller.md#controller-source)), and a resume
  makes the trees of the frozen inputs again from the recorded commits
  ([frozen inputs](controller.md#frozen-inputs-and-recovery-repair)).
- The controller of a box builds and qualifies the images of its box, also
  its own next image. It uses the signing keys and the tools of its own root.
  The guardian accepts the receipt of that build.

### Response to a suspected compromise

Until the rules above are implemented, a suspected compromise of one
controller is a compromise of the Platform. The human does these steps from
the MacBook:

1. Revoke the provider credentials of all controllers: the Tailscale OAuth
   clients, the GitHub App keys and SSH keys, the GitHub metadata tokens and
   the Cloudflare tunnel tokens. Replace the VPN subscription URLs.
2. Examine the Tailnet device list, the Tailnet policy, and the history of
   Instance `main` and of public `main`.
3. Install the vendor firmware on each NanoKVM again.
4. Deploy each box again as in the
   [initial Platform deployment](architecture.md#initial-platform-deployment),
   because no current controller is trusted. A replacement of a VM is not
   sufficient: the attacker can have root on each dom0.
5. An application data LV can contain changes of the attacker. Examine it,
   or restore it from a backup that was made before the compromise.

## Future quantum computers

An attacker can record encrypted traffic now and decrypt it later with a quantum computer.
This attack applies to key exchange.

A forged signature is useful only at the time of use.
But the NSA advisory of December 2026 names EdDSA and the elliptic curves other than P-384 and P-521 as algorithms to replace now, and no public analysis gives the cause.
An attacker who can forge such a signature now can impersonate a host or a user now.

The [cryptography policy](cryptography.md) therefore uses the CNSA 2.0 sizes now: a hybrid post-quantum key exchange, AES-256, SHA-512, and no Ed25519 or ECDSA P-256 signature alone.
Where the tools do not support ML-DSA yet, it uses the CNSA 1.0 values as interim values.
Each usage permits one algorithm, so an attacker cannot force a downgrade.

A VM that an attacker controls, or the router, can see the traffic of other VMs on its network.
The cryptography policy therefore encrypts each flow between two kernels (rule 7).
This encryption does not protect against dom0: dom0 can read the memory of each guest.

## Accepted residual risks

The model does not claim to survive compromise of every integrity-TCB component.

In particular:

- compromise of `dom0` may compromise its guests;
- compromise of privileged Platform executors may bypass Platform policy:
  today in all boxes, and in the target design only in their own box; see
  [controller compromise](#controller-compromise);
- a malicious update from a trusted software supplier may compromise the scope in which that software runs;
- compromise of the human authorization mechanism may authorize malicious changes;
- while the [GFW](#network-censorship) blocks every cross-border path of a box in China, the work that needs these paths stops (updates, remote management, downloads);
- until Tailscale releases a post-quantum key exchange, an attacker that records Tailnet traffic may decrypt it later with a quantum computer, unless the traffic has its own [hybrid layer](cryptography.md#algorithms);
- until the [interim values](cryptography.md#exceptions) end, a weakness of Ed25519 permits a login with a Platform SSH user key, and a quantum computer at the time of a connection permits a forged RSA host key.

These risks are mitigated primarily by reducing the integrity-TCB, isolating roles, controlling code and capability admission, and maintaining recovery paths.

## Design principle

> Human-approved code defines privileged mechanisms; authorized policy defines their permitted scope; schedules, Platform checks and human commands invoke them. AI agents work only in development, where they turn operational knowledge into that code.

Klokast should add security complexity only when it preserves a concrete trust boundary.
