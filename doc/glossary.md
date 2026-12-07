- *Klokast* is a homelab platform: multi-sites but small (1 to 5 sites).

- Placeholders:
  - <box> : name of the box, for example `boxa` or `site-b`.
  - <cloud> : name of the cloud service provider for a VPC, for example `hetzner` or `vultr`. The `<cloud>-ops` hosts are decommissioned; the Platform uses `<box>-ops` and `<box>-air`.
  - <family> : name of a specific Platform deployment.

- *Platform* (with capital "P"): the private cloud solution described in this repository, including:
  - *box*: the unit of hardware of the Platform: one mini-pc, including its optional external peripherals: fan, SSD drives, etc. The box runs the Platform standard software stack: software stack: host OS, VMs, containers.
  - networking resources: overlay network, ISP router, network cables, etc.
  - external services that are tightly integrated to the other components of the Platform: deployment server, remote KVM, Cloudflare reverse proxy, AWS Glacier instance, etc.

- *site* : a location where boxes are deployed. By default, 1 site got 1 box only.

- *platform deployment*: a specific instance of the Platform, for example 2 boxes over 2 sites.

- *instance*: the private desired state of one Klokast deployment, stored in `klokast-instance.json`. It selects and configures capabilities provided by the Platform for that deployment. It contains deployment policy and topology, not Platform implementation, secrets, observed runtime state, generated configuration, or user data. Its machine-readable format is defined by the Platform's Instance schema.

- *machine*: the machines as seen by the Tailscale coordination server, and listed in the Tailscale admin console: onboarded host OS, VMs, containers, deployment server, NanoKVM devices, and endpoints (laptops and smartphones of admin and users).

- *internal users*: the "trusted" human users of the Platform, for example spouses and their children. Typically, they belong to the `group:owner`, `group:admin`, `group:operators` and `group:family` Tailscale groups.

- *external users*: don't belong to the trusted entity of the admins, for example anonymous users who visit a website hosted on the Platform. Typically, they belong to the `group:family` Tailscale group.

- *development agent*: the AI agent that develops the Platform, as user `agent` on `<box>-air`. It exists only in a development deployment. A production deployment has no AI agent with Platform authority; see [AI agents](threat-model.md#ai-agents). The retired cloud runner hosts used the role name *infra-agent* (`tag:infra-agent`).

- *user-agent*: an AI agent inside one application service, for example a few related containers or a VM. It is a user workload in development and production: it has only the grants of its application and no Platform authority.

- *manufacturer*: the company that sells and ships the box, typically the OEM of the box, or the company that markets the Platform.

- *developer*: the humans that maintain the `klokast` upstream codebase.

- *family admin*: the human who owns and operates one Platform deployment. The family admin selects the applications and decides which connector maintainers to trust.

- *connector*: a public repository that integrates one application with the Platform: its manifest, entry point, image recipes and operations. Connectors are outside the Klokast project. See [Application connectors](connectors.md).

- *maintainer*: the person or project that owns a connector and signs its releases.
