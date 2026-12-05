# Cryptography

This document owns the cryptographic policy of the Platform. The
[threat model](threat-model.md#future-quantum-computers) names the attacker.
Other documents link here and do not repeat the algorithm list.

Status: the human approved this policy on 2026-12-05. The code does not obey
it yet. The [migration plan](#migration-plan) lists the remaining work. Until
a phase is complete, the code that the phase names can contradict this policy.

## Rules

1. **One algorithm for each usage.** Each Platform endpoint offers and
   accepts one algorithm for each usage. When there is no second algorithm,
   an attacker cannot force a downgrade.
2. **No support for old clients.** A client that does not support the
   algorithm cannot connect. The connection fails with the native error. The
   Platform adds no fallback.
3. **Hybrid key exchange.** Key exchange combines ML-KEM-768 with X25519.
   X25519 is permitted only inside this hybrid. If one of the two is broken,
   the other one continues to protect the session.
4. **Ed25519 signatures until ML-DSA is available.** OpenSSH, GitHub and
   Tailscale do not support ML-DSA keys yet. When they support ML-DSA, or
   ML-DSA combined with Ed25519, replace Ed25519 in one change. Recorded
   traffic does not help an attacker against a signature: a forged signature
   is useful only at the time of use.
5. **Exceptions are listed here.** An algorithm outside the policy is
   permitted only in the [exceptions](#exceptions) table. Code does not add an
   exception that this document does not list.

## Algorithms

| Usage | Algorithm | Configuration value |
| --- | --- | --- |
| TLS version | TLS 1.3 | `TLSv1.3` |
| TLS key exchange | ML-KEM-768 with X25519 | `X25519MLKEM768` |
| TLS cipher suite | AES-256-GCM with SHA-384 | `TLS_AES_256_GCM_SHA384` |
| TLS certificate key | ECDSA P-256 ([exception](#exceptions)) | `prime256v1` |
| SSH key exchange | ML-KEM-768 with X25519, SHA-256 | `mlkem768x25519-sha256` |
| SSH cipher | AES-256-GCM | `aes256-gcm@openssh.com` |
| SSH MAC | Not used: AES-256-GCM authenticates. One value keeps the effective configuration fixed. | `hmac-sha2-256-etm@openssh.com` |
| SSH host key and user key | Ed25519 | `ssh-ed25519` |
| Integrity digest and checksum | SHA-256 | `sha256` |
| Console and admin password hash | SHA-512 crypt | `$6$` |
| Random values | Kernel random generator | `getrandom`, `/dev/urandom` |

TLS and SSH use the same cipher, so the Platform has one symmetric cipher.
All current TLS 1.3 and SSH implementations support AES-256-GCM, and x86
CPUs with AES instructions make it fast.

## Scope

The rules apply to:

- each TLS server that the Platform configures;
- each OpenSSH server that the Platform configures;
- each OpenSSH client that Platform code starts, on a Platform host or on the
  operator MacBook. An image installs the client policy in
  `/etc/ssh/ssh_config.d/`. A command that ignores the system configuration,
  for example `ssh -F /dev/null`, gives the same options on its command line;
- each TLS client that Platform code starts, when the tool can be configured.

## Exceptions

| Item | Algorithms | Owner | Reason | Review when |
| --- | --- | --- | --- | --- |
| Tailscale: WireGuard data plane, control plane, network map, Tailscale SSH server, `tailscaled` host key files | X25519, ChaCha20-Poly1305, BLAKE2s. Host key files: RSA, ECDSA and Ed25519. | Tailscale | The human accepts Tailscale as a trusted provider (2026-12-05). Platform SSH clients accept only the Ed25519 host key. | Tailscale releases post-quantum key exchange (planned for 2027). |
| Upstream release signatures | Alpine APK: RSA. Claude Code APK: RSA-4096. Debian, Tailscale and Docker apt repositories: OpenPGP. Tailscale archives ([`tailscale_distsign.py`](../ansible/lib/tailscale_distsign.py)): Ed25519 over a BLAKE2s-256 digest and the length. | Each upstream | Verification stays mandatory. Without it, security decreases. Platform code verifies with library primitives and implements no primitive. | The upstream changes its signing algorithm. |
| WebPKI certificates | ECDSA P-256 with SHA-256 | Certificate authorities | Public certificate authorities do not issue Ed25519 or ML-DSA certificates. | Public authorities issue ML-DSA certificates. |
| Git object names | SHA-1 with collision detection | Git, GitHub | GitHub does not host SHA-256 repositories. | GitHub supports SHA-256 repositories. |
| Vendor protocols | NanoKVM password transport: AES-256-CBC, MD5 key derivation, published passphrase. NanoKVM password hash: bcrypt. Freebox login: HMAC-SHA1. | Vendor | The vendor sets the protocol. The NanoKVM transport is obfuscation, not protection; the Tailnet carries it. | The vendor changes the firmware. |
| WebSocket handshake | SHA-1 (RFC 6455) | IETF | It is a protocol constant, not a security function. | Never. |

## Enforcement

- The repository test `ansible/tests/test_cryptography_policy.py` reads the
  tracked files. It fails when a file names a forbidden algorithm, protocol
  version or key type outside the exceptions. Examples: `TLSv1.2`, `ssh-rsa`,
  `ecdsa-sha2-`, `aes-256-cbc`, `sha512sum`, and `curve25519-sha256` without
  ML-KEM.
- During the migration, the test also holds a list of known violations. Each
  phase removes its entries. The test fails when a listed violation no longer
  exists, so the list can only become shorter.
- Live checks read the effective configuration: `sshd -T`, `ssh -G` and
  `nginx -T`. They also send forbidden offers to each TLS server: TLS 1.2,
  X25519 alone, and AES-128-GCM. The server must refuse each offer.
- A live check reports an image that was built before the policy as a
  warning. The warning names the replacement that the image needs. On a newer
  image, the check reports a failure. A check that fails on the old state
  would block the update that removes the old state.

## Migration plan

This section is not normative. Delete it when all the phases are complete.
Record Phase 0 results and rollout progress in the platform owner's
[operations journal](operations-journal.md), case `pq-crypto`, not here.

A destination, client or tool that cannot obey the policy goes to the human
for a decision: replace it, remove it, or add an exception. Do not add a
fallback.

### Open decisions

1. **Cloudflare edge.** Cloudflare terminates the public TLS of Nextcloud.
   Phase 0 finds out whether the visitor side can be limited to one key
   exchange and one cipher suite. Options: accept Cloudflare as a trusted
   provider, as for Tailscale, with minimum TLS 1.3; or remove the Cloudflare
   public ingress.
2. **restic backups.** The restic format uses AES-256-CTR with Poly1305-AES,
   and it cannot be changed. Options: add an upstream exception (256-bit key,
   authenticated encryption); or replace restic.
3. **SHA-1 labels.** `ansible/bin/render-node-inventory`,
   `node_xen_mac_octet` in both `group_vars/vm_dom0.yml` files,
   `ansible/lib/platform_resource_guests.py` and
   `ansible/lib/klokast_instance.py` derive a MAC octet and guest resource
   names with SHA-1. These are not security functions. A change to SHA-256
   changes live MAC addresses and guest names. Options: add an exception for
   non-security labels; or migrate with a rename procedure.

### Phase 0: measure

Run on the controller that owns each box. These steps read state only.

1. Find the OpenSSH and OpenSSL versions in each image and in the dom0
   bundle. The policy needs OpenSSH 9.9 or later and OpenSSL 3.5 or later.
2. Find the Debian release of the Debian application VM image. Debian 12 has
   OpenSSH 9.2, which does not have `mlkem768x25519-sha256`.
3. For Tailscale SSH to each role (dom0, router, ops and each guest role),
   connect with the policy client options. Record the key exchange, cipher
   and host key algorithm that `tailscaled` accepts. If `tailscaled` refuses
   the policy values, record the single best value that it accepts as a
   Tailscale exception.
4. For each external HTTPS destination of a declared egress flow, test TLS
   1.3 with `X25519MLKEM768` and `TLS_AES_256_GCM_SHA384` only.
5. For each TLS client tool (`curl`, `apk`, Git over HTTPS, Python), find out
   whether it obeys the system OpenSSL configuration. Use a configuration
   that forbids TLS 1.2, and connect to a local `openssl s_server -tls1_2`.
6. Test the clients of local ingress with the policy values: the browsers
   and the Nextcloud and Immich mobile apps that the household uses.
7. Find the OpenSSH version on the operator MacBook.
8. Find the `aes` CPU flag on each box.
9. Find the `cloudflared` option that refuses a classical key exchange in the
   pinned version. Find the TLS settings that the Cloudflare zone permits.
10. Confirm that each Platform flow through the VPN egress relay has its own
    TLS or SSH layer. The relay cipher comes from the provider subscription.

Already measured on 2026-12-05: GitHub SSH (`ssh.github.com:443`) accepts the
policy values `mlkem768x25519-sha256`, `ssh-ed25519` and
`aes256-gcm@openssh.com`.

### Phase 1: policy test and unused material

1. Add `ansible/tests/test_cryptography_policy.py` with the current
   violations as its known list.
2. Remove `DEFAULT_CIPHER=aes-256-cbc` from the lbu configuration in
   `ansible/roles/diskless-apkovl/tasks/apkovl-base.yml`. No path encrypts
   with lbu.
3. Delete `ops/sshd-ubuntu-hetzner.txt`. That host is decommissioned, and no
   file refers to it.

### Phase 2: SSH

1. Client policy: install one file in `/etc/ssh/ssh_config.d/` in each image
   that contains an OpenSSH client, with the values from
   [Algorithms](#algorithms). Add the same options to the runner Git command
   (`core.sshCommand` in `ansible/roles/air-user-bootstrap/tasks/main.yml`),
   because it uses `-F /dev/null`.
2. Server policy: add the same values to each OpenSSH server configuration
   that the Platform writes. These are the router first contact
   (`first_contact_sshd_config` and `verify_effective_sshd_config` in
   `ansible/lib/router_initial_contact.py`), `debian-vm-base`, `vm-base`,
   `debian-app-vm-image-builder`, `podman-template-rootfs` and
   `podman-guest-clone`.
3. Host keys: create only Ed25519 host keys (`ssh-keygen -t ed25519`, not
   `ssh-keygen -A`). Remove RSA and ECDSA from the `/etc/ssh` key handling in
   identity, personalization, retention, audit, update and recovery code.
   These are the files that list `('rsa', 'ecdsa', 'ed25519')`, for example
   `ansible/lib/router_state.py`,
   `ansible/roles/vm-personalize/files/vm_personalize.py`,
   `ansible/roles/vm-template-builder/files/vm_guest_identity.py`,
   `ansible/roles/vm-retained-data/files/retained_data.py` and
   `ansible/roles/vm-update-recovery/files/vm_update_engine.py`, and their
   tests. Keep the `tailscaled` key files in `/var/lib/tailscale/ssh` as
   Tailscale state.
4. `ansible/bin/platform-known-hosts`: return only `ssh-ed25519` keys.
5. Pinned `github.com` keys: keep only the Ed25519 key in both
   `group_vars/ops.yml` files, in
   `apps/static-site/ansible/roles/static-site-runtime/defaults/main.yml`,
   and in the runner `known_hosts`.
6. MacBook: `kk` gives the policy options on each SSH command that it starts,
   including Git fetches. It does not change the user's SSH configuration.
   Update [MacBook preparation](../klokast-dev/runbooks/10-macbook-preparation.md).
   Remove the CryptoTokenKit checks from `kk doctor`: Secure Enclave keys are
   ECDSA P-256 only, and no Platform path uses them. A future hardware-backed
   human key, for example `sk-ssh-ed25519@openssh.com`, needs a change to this
   policy first.

### Phase 3: TLS servers

1. `local-ingress` (`apps/local-ingress/ansible/roles/local-ingress/templates/nginx.conf.j2`):
   set `ssl_protocols TLSv1.3`, `ssl_ecdh_curve X25519MLKEM768` and
   `ssl_conf_command Ciphersuites TLS_AES_256_GCM_SHA384`.
   `apps/local-ingress/bin/local-ingressctl` refuses a certificate whose key
   is not ECDSA P-256.
2. `cloudflared`: turn on the post-quantum mode that Phase 0 found.
3. Cloudflare edge: apply open decision 1.
4. Add the live TLS probes from [Enforcement](#enforcement).

### Phase 4: TLS clients

Use the Phase 0 results. For each tool that obeys the system OpenSSL
configuration, install one system configuration in each image: minimum TLS
1.3, `X25519MLKEM768` and `TLS_AES_256_GCM_SHA384`. Where Platform Python
code sets its own minimum TLS version, set TLS 1.3 in that code. Add each tool
that cannot be configured to the exceptions.

### Phase 5: digests and password hashes

1. Change the bootstrap ISO checksums from SHA-512 to SHA-256 in
   `ansible/bin/bootstrap-live-iso` and
   `ansible/bin/bootstrap-live-iso-release`. For Alpine artifacts, use the
   `.sha256` file that Alpine publishes.
2. Accept only `$6$` console hashes: the `neo` check in
   `ansible/roles/ops-replacement/tasks/main.yml` and the check in
   `dom0-base-verification`.
3. SHA-1 labels: apply open decision 3.

### Phase 6: rollout

1. Use this order: Phase 0 confirms that each server accepts the policy
   values; then deploy the client policy; then restrict the servers. This
   order keeps the connections open during the rollout.
2. Rebuild and replace each image through the normal image process. Do not
   change a host at runtime.
3. After the last replacement, the live checks report failures instead of
   warnings.
4. Update `doc/architecture.md`, `doc/airunner.md` and the application
   documents where they name algorithms. Delete the known-violation list of
   the test and this migration plan.
