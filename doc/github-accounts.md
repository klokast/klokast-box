# GitHub accounts and Apps

Account inventory confirmed by the human administrator on 2026-12-28.
This inventory does not define an authorization model.

## Accounts and organizations

| Account | Role | Registered and installed GitHub Apps |
| --- | --- | --- |
| `xiaoju` | Human GitHub account; also the MacBook login name | None |
| `klokast` | Organization that owns `klokast/klokast-box` | None |
| `jfm-home` | Instance organization | None |

App registration and App installation are separate settings. Check both before
creating an App. `klokast-mac` is the development agent account, not the human
`xiaoju` account. It holds the Instance write key of each controller. No runner
has a login of this account.

## Public source deploy keys

`klokast/klokast-box` has two write-enabled deploy keys:

| Runner | SHA-256 fingerprint |
| --- | --- |
| `k002-air` | `gtU07rd5dl/ZOCOVqLOe2haygYYnu7po/5F9ljS8NwY` |
| `k001-air` | `s+lHWe59SOgEeWqi3nwgrDnp3LbvUfKKKycqYBOnSE4` |

Both runners can push with their existing keys. No new App is needed for
these pushes. Each private key stays on its runner.

Automatic runner key management is not configured. Its separate App setup is
in [Runner Git provisioning](../klokast-dev/runbooks/26-air-github-app.md).
The [runner credential model](airunner.md#git-credentials) owns the authority and
credential rules.

## Connector repository deploy keys

A connector repository that a runner develops, for example
`klokast/klokast-print`, has one write-enabled deploy key for that runner,
titled `klokast runner NAME`. `kk connector repo create`, `grant` and
`revoke` manage it, and `kk connector repo list` shows the grants; see
[runner Git credentials](airunner.md#git-credentials).
