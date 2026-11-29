Before intentionally powering off every box, check that each controller is ready. See [controller recovery](platform-deploy.md#controller-recovery). On each controller, record the boxes that it owns and guards:

```sh
/usr/local/sbin/klokast-controller-guard --status
```

Durable public automation lives in Git. Each controller keeps its own
provider/API credentials. Do not copy these credentials to a cloud runner or
a general off-platform backup. After power returns, start one box and wait
for its dom0 and `<box>-ops` Tailscale identities. Then use:

```sh
ansible/bin/platform-check-remote --controller auto --box <box> --target dom0
```

Authority comes from Instance, so no controller needs a handoff after power returns. If a controller does not come back, its guardian can replace its ops VM; see [controller recovery](platform-deploy.md#controller-recovery).
