# Cryptography

This document owns the cryptographic policy of the Platform. The
[threat model](threat-model.md#future-quantum-computers) names the attacker.
Other documents link here and do not repeat the algorithm list.

Status: the human approved this policy on 2026-12-05. On 2026-12-06 the cipher
changed from AES-256-GCM to ChaCha20-Poly1305, so that TLS, SSH and the
Tailscale data plane use one cipher. The code does not obey all of the policy
yet. The [migration plan](#migration-plan) lists the remaining work, and
`ansible/tests/test_cryptography_policy.py` lists each known violation.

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
6. **Encryption between kernels.** Each flow between two kernels uses
   encryption with the policy algorithms: between two VMs, between a VM and
   dom0, and between boxes. A flow on one Xen bridge is between two kernels.
   The Tailscale network obeys this rule under its exception. A flow inside
   one kernel does not need encryption, for example between two containers in
   one VM: an attacker who can read that flow controls the kernel that holds
   the plaintext. The [migration plan](#encryption-between-kernels) lists the
   known flows without encryption.

## Algorithms

| Usage | Algorithm | Configuration value |
| --- | --- | --- |
| TLS version | TLS 1.3 | `TLSv1.3` |
| TLS key exchange | ML-KEM-768 with X25519 | `X25519MLKEM768` |
| TLS cipher suite | ChaCha20-Poly1305 with SHA-256 | `TLS_CHACHA20_POLY1305_SHA256` |
| TLS certificate key | ECDSA P-256 ([exception](#exceptions)) | `prime256v1` |
| SSH key exchange | ML-KEM-768 with X25519, SHA-256 | `mlkem768x25519-sha256` |
| SSH cipher | ChaCha20-Poly1305 | `chacha20-poly1305@openssh.com` |
| SSH MAC | Not used: ChaCha20-Poly1305 authenticates. One value keeps the effective configuration fixed. | `hmac-sha2-256-etm@openssh.com` |
| SSH host key and user key | Ed25519 | `ssh-ed25519` |
| Integrity digest and checksum | SHA-256 | `sha256` |
| Console and admin password hash | SHA-512 crypt | `$6$` |
| Random values | Kernel random generator | `getrandom`, `/dev/urandom` |

The Platform has one cipher: ChaCha20-Poly1305. WireGuard, and thus the
Tailscale data plane, also uses it. A 256-bit symmetric key keeps its
security against a quantum computer.

SSH and TLS have three settings because a connection does three different
things, and one algorithm cannot do all three:

- **Key exchange** (`mlkem768x25519-sha256`) makes a shared secret that a
  recording of the traffic does not reveal.
- **Cipher** (`chacha20-poly1305@openssh.com`) encrypts and authenticates the
  data with that secret.
- **Signature** (`ssh-ed25519`) proves the identity of the server and of the
  user.

Each function has one value. Thus the Platform has one key exchange, one
cipher, one signature and one hash. The SSH values are in one file,
[`ansible/lib/ssh-crypto-policy.conf`](../ansible/lib/ssh-crypto-policy.conf),
that each SSH server and client configuration includes.
[`ansible/lib/crypto_policy.py`](../ansible/lib/crypto_policy.py) gives the TLS
values to Platform code.

## Scope

The rules apply to:

- each TLS server that the Platform configures;
- each OpenSSH server that the Platform configures;
- each OpenSSH client that Platform code starts, on a Platform host or on the
  operator MacBook. An image installs the client policy in
  `/etc/ssh/ssh_config.d/10-klokast-crypto.conf`. A command that ignores the
  system configuration, for example `ssh -F /dev/null`, gives the same options
  on its command line;
- each TLS client that Platform code starts, when the tool can be configured;
- each flow between two kernels (rule 6).

## Forbidden

These are forbidden outside the [exceptions](#exceptions):

- TLS 1.2 and older versions.
- RSA, ECDSA and DSA SSH keys, and the `ssh-keygen -A` command, which makes
  them.
- A key exchange without ML-KEM, for example `curve25519-sha256` alone.
- CBC cipher modes.
- MD5, SHA-1 and SHA-512 for a security function. `$6$` (SHA-512 crypt) is
  the one permitted use of SHA-512.
- MD5 crypt (`$1$`), yescrypt (`$y$`) and bcrypt (`$2`) password hashes.
- restic. Its repository format uses AES-256-CTR with Poly1305-AES, and it
  cannot be changed. Immich and Nextcloud have no backup until a replacement
  exists.

## Exceptions

| Item | Algorithms | Owner | Reason | Review when |
| --- | --- | --- | --- | --- |
| Tailscale: WireGuard data plane, control plane, network map, Tailscale SSH server, `tailscaled` host key files | X25519, ChaCha20-Poly1305, BLAKE2s. Host key files: RSA, ECDSA and Ed25519. | Tailscale | The human accepts Tailscale as a trusted provider (2026-12-05). Platform SSH clients accept only the Ed25519 host key. | Tailscale releases post-quantum key exchange (planned for 2027). |
| Cloudflare edge: the public TLS of Nextcloud and of the static site | The cipher suites and key exchanges that the Cloudflare edge offers to visitors | Cloudflare | The human accepts Cloudflare as a trusted provider (2026-12-06). The zone sets minimum TLS 1.3 ([Cloudflare](cloudflare.md)). `cloudflared --post-quantum` permits only a post-quantum key exchange to the edge. | Cloudflare permits one key exchange and one cipher suite for each zone. |
| Upstream release signatures | Alpine APK: RSA. Claude Code APK: RSA-4096. Debian, Tailscale and Docker apt repositories: OpenPGP. Tailscale archives ([`tailscale_distsign.py`](../ansible/lib/tailscale_distsign.py)): Ed25519 over a BLAKE2s-256 digest and the length. | Each upstream | Verification stays mandatory. Without it, security decreases. Platform code verifies with library primitives and implements no primitive. | The upstream changes its signing algorithm. |
| WebPKI certificates | ECDSA P-256 with SHA-256 | Certificate authorities | Public certificate authorities do not issue Ed25519 or ML-DSA certificates. | Public authorities issue ML-DSA certificates. |
| Git object names | SHA-1 with collision detection | Git, GitHub | GitHub does not host SHA-256 repositories. | GitHub supports SHA-256 repositories. |
| Labels | SHA-1 in `ansible/bin/render-node-inventory`, `node_xen_mac_octet` in both `group_vars/vm_dom0.yml` files, `ansible/lib/platform_resource_guests.py` and `ansible/lib/klokast_instance.py` | Platform | These derive MAC address octets and guest resource names. They protect nothing, and an attacker gains nothing from a collision. A change renames live resources. | Never, unless a label becomes a security function. |
| Vendor protocols | NanoKVM password transport: AES-256-CBC, MD5 key derivation, published passphrase. NanoKVM password hash: bcrypt. Freebox login: HMAC-SHA1. | Vendor | The vendor sets the protocol. The NanoKVM transport is obfuscation, not protection; the Tailnet carries it. | The vendor changes the firmware. |
| WebSocket handshake | SHA-1 (RFC 6455) | IETF | It is a protocol constant, not a security function. | Never. |

## Enforcement

- The repository test
  [`ansible/tests/test_cryptography_policy.py`](../ansible/tests/test_cryptography_policy.py)
  reads the [Algorithms](#algorithms) table. It fails when the SSH policy
  file, `crypto_policy.py` or the `local-ingress` configuration has another
  value, and when a Platform SSH server configuration does not include the
  policy file.
- The same test reads the tracked files. It fails when a file names a
  forbidden algorithm outside the exceptions. During the migration, the test
  also holds a list of known violations. The test fails when a listed
  violation no longer exists, so the list can only become shorter.
- Live checks read the effective configuration. The controller and runner
  verifications compare `ssh -G` with the policy file. The `local-ingress`
  verification sends the policy offer, which the server must accept. It also
  sends TLS 1.2, X25519 alone and AES-256-GCM, which the server must refuse.
- A live check that a converge or a new image satisfies runs only after that
  converge or image. A check that fails on the old state would block the
  update that removes the old state.

## Migration plan

This section is not normative. Delete it when all the items are complete.
Record measurements and rollout progress in the platform owner's
[operations journal](operations-journal.md), case `pq-crypto`, not here.

A destination, client or tool that cannot obey the policy goes to the human
for a decision: replace it, remove it, or add an exception. Do not add a
fallback.

### Measured

Measured on 2026-12-05 and 2026-12-06 from `k002-ops` (OpenSSH 10.6, OpenSSL
3.5) and the runner (OpenSSH 10.3):

- The Tailscale SSH server of each probed role, and of the NanoKVM, accepts
  `mlkem768x25519-sha256`, `chacha20-poly1305@openssh.com` and `ssh-ed25519`
  alone.
- GitHub SSH (`ssh.github.com:443`) accepts the same values alone.
- The pinned `cloudflared` has `--post-quantum`.

### Done

- The SSH policy file, the client policy on controllers and runners, the
  runner Git command and the static site Git client.
- The server policy in `vm-base`, `debian-vm-base`, `podman-template-rootfs`,
  `podman-guest-clone` and `debian-app-vm-image-builder`. These load only the
  Ed25519 host key. The Debian builder makes only that key.
- A Debian application VM must use Debian 13: Debian 12 has OpenSSH 9.2,
  which does not have `mlkem768x25519-sha256`.
- `platform-known-hosts` and the router first-contact pin return only Ed25519
  keys. The pinned `github.com` keys are Ed25519 only, and converges remove
  the other types from `known_hosts`. User key checks accept only Ed25519.
- `local-ingress` serves only the TLS values, with live probes.
  `cloudflared` runs with `--post-quantum`.
- Console hash checks accept only `$6$`. The dom0 health check warns on
  another hash. The unused lbu cipher setting and the Hetzner SSH file are
  removed.
- restic is removed from Immich and Nextcloud. The installs remove the restic
  files, the backup hooks, the SFTP listener and key, and the Podman secret.
  The restic repositories stay until the human decides about them.

### Remaining

1. **Rollout.** Rebuild and replace each image through the normal image
   process, then converge the controllers and the runners. Do not change a
   host at runtime.
2. **SSH host key files.** Remove RSA and ECDSA from the `/etc/ssh` key
   handling in identity, personalization, retention, audit, update and
   recovery code, and from the router seed in
   `ansible/lib/router_initial_contact.py`. Each image must stop making those
   keys before the code stops carrying them. Keep the `tailscaled` key files
   in `/var/lib/tailscale/ssh` as Tailscale state.
3. **Legacy runner container.** `ops-airunner` uses Debian 12 (OpenSSH 9.2)
   and cannot apply the client policy. Retire it.
4. **MacBook.** `kk` gives the policy options on each SSH command that it
   starts, including Git fetches. Find the MacBook OpenSSH version first.
   Remove the CryptoTokenKit checks from `kk doctor`: Secure Enclave keys are
   ECDSA P-256 only.
5. **TLS clients.** For each TLS client tool (`curl`, `apk`, Git over HTTPS,
   Python), find out whether it obeys the system OpenSSL configuration. Then
   test each external destination with the policy values. Install one system
   configuration where the tools obey it. Add each destination that refuses
   to the exceptions, or remove it.
6. **Local ingress clients.** Test the browsers and the Nextcloud and Immich
   mobile apps of the household with `X25519MLKEM768` and ChaCha20-Poly1305.
   A client that does not support them cannot connect (rule 2).
7. **Bootstrap ISO checksums.** Change the `.sha512` sidecars to SHA-256 in
   the builder, `bootstrap-live-iso`, `bootstrap-live-iso-release`,
   `nanokvm-virtual-media`, `reinstall-box` and the `require_sha512` resource
   field. Transfer each ISO again with its new sidecar before the change
   reaches `reinstall-box`. Otherwise the break-glass path fails.
8. **Backup replacement.** Choose a backup tool for Immich and Nextcloud that
   uses the policy algorithms.

### Encryption between kernels

Known flows without encryption (an inventory is part of this item):

- Immich private ingress (DMZ VM) to the Immich backend: HTTP, port 2283.
- Nextcloud private ingress and the Cloudflare connector (DMZ VM) to the
  Nextcloud backend: HTTP, port 8080.
- The `nextcloud-v2` DMZ proxy to `192.168.100.10:8080`: HTTP.
- `local-ingress` to its upstreams: HTTP, ports 18082, 8080 and 2283.

Open decision: the mechanism. The options are:

1. TLS 1.3 with the policy values on each backend, with a self-signed Ed25519
   certificate that the client pins. The router firewall continues to
   authorize the flow. A proxy that cannot pin a certificate, for example
   Tailscale Serve, sends to a local proxy that pins it.
2. The Tailscale network between the VMs. This changes the authority model:
   Tailscale policy, not the router, authorizes the flow.
3. An internal certificate authority. This adds a new authority, and its
   revocation and recovery.
