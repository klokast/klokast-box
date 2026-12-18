# Cryptography

This document owns the cryptographic policy of the Platform. The
[threat model](threat-model.md#future-quantum-computers) names the attacker.
Other documents link here and do not repeat the algorithm list.

Status: the human approved this policy on 2026-12-05. On 2026-12-06 the human
approved its revision after the NSA advisory "Immediate Actions to Push Toward
Post-Quantum" (PP-26-4956, December 2026): the CNSA 2.0 sizes apply now, no
signature uses Ed25519 or ECDSA P-256 alone, and the cipher is AES-256-GCM.
The code does not obey all of the policy yet. The
[migration plan](#migration-plan) lists the remaining work, and
`ansible/tests/test_cryptography_policy.py` lists each known violation.

## Rules

1. **One algorithm for each usage.** Each Platform endpoint offers and
   accepts one algorithm for each usage. When there is no second algorithm,
   an attacker cannot force a downgrade.
2. **No support for old clients.** A client that does not support the
   algorithm cannot connect. The connection fails with the native error. The
   Platform adds no fallback.
3. **CNSA 2.0 sizes now.** The Platform uses the sizes that CNSA 2.0 requires:
   ML-KEM-1024, ML-DSA-87, AES-256, and SHA-384 or SHA-512. The classical
   part of a hybrid is P-384. When no released tool has the target value for
   a usage, use the strongest released value, in this order:
   1. a post-quantum or hybrid algorithm;
   2. a CNSA 1.0 algorithm: P-384, or RSA with 3072 bits or more.

   Record each such value in the [exceptions](#exceptions) with the release
   that ends it. Do not use unreleased code.
4. **Post-quantum signatures now.** The advisory names EdDSA and the elliptic
   curves other than P-384 and P-521 as algorithms to replace. No public
   analysis gives the cause. A forged signature is useful at the time of
   use, so a weakness of these curves is a risk now, not only when a quantum
   computer exists. A signature that the Platform makes or accepts is
   therefore ML-DSA, or a composite that contains ML-DSA. Until the tools
   support it, the CNSA 1.0 value of rule 3 is the interim value.
5. **Choose on merit.** Each value comes from CNSA 2.0, then from CNSA 1.0.
   The choice of a provider, for example Tailscale or GitHub, is not a reason.
   A provider that cannot use the value goes to the [exceptions](#exceptions).
6. **Exceptions are listed here.** An algorithm outside the policy is
   permitted only in the [exceptions](#exceptions) table. Code does not add an
   exception that this document does not list.
7. **Encryption between kernels.** Each flow between two kernels uses
   encryption with the policy values: between two VMs, between a VM and dom0,
   and between boxes. A flow on one Xen bridge is between two kernels. The
   Tailscale network does not satisfy this rule: its WireGuard key exchange
   is X25519 alone. A flow inside one kernel does not need encryption, for
   example between two containers in one VM: an attacker who can read that
   flow controls the kernel that holds the plaintext. The
   [migration plan](#encryption-between-kernels) lists the known flows
   without encryption.

## Algorithms

The "Value" column is the value that the Platform uses now. When it differs
from the CNSA 2.0 target, the [exceptions](#exceptions) table gives the cause
and the release that ends it.

| Usage | Value | CNSA 2.0 target |
| --- | --- | --- |
| TLS version | `TLSv1.3` | TLS 1.3 |
| TLS key exchange between Platform hosts | `SecP384r1MLKEM1024` | ML-KEM-1024 with P-384 |
| TLS key exchange with browsers | `X25519MLKEM768` | ML-KEM-1024 with P-384 |
| TLS cipher suite | `TLS_AES_256_GCM_SHA384` | AES-256-GCM with SHA-384 |
| TLS certificate key between Platform hosts | `ML-DSA-87` | ML-DSA-87 |
| TLS certificate key for browsers | `secp384r1` | ML-DSA-87 |
| SSH key exchange | `mlkem768x25519-sha256` | ML-KEM-1024 with P-384 |
| SSH cipher | `aes256-gcm@openssh.com` | AES-256-GCM |
| SSH MAC | `hmac-sha2-512-etm@openssh.com` | Not used: AES-GCM authenticates. One value keeps the effective configuration fixed. |
| SSH host key | `rsa-sha2-512` | ML-DSA-87 with P-384 |
| SSH RSA key size | `3072` | No RSA |
| SSH user key | `ssh-ed25519` (known violation) | ML-DSA-87 with P-384 |
| Integrity digest and checksum | `sha512` | SHA-512 |
| Console and admin password hash | `$6$` | SHA-512 crypt |
| Random values | `getrandom`, `/dev/urandom` | Kernel random generator |

SSH and TLS have three settings because a connection does three different
things, and one algorithm cannot do all three:

- **Key exchange** makes a shared secret that a recording of the traffic does
  not reveal.
- **Cipher** encrypts and authenticates the data with that secret.
- **Signature** proves the identity of the server and of the user.

AES-256-GCM is the one cipher. CNSA 1.0 and CNSA 2.0 approve it, and each box
CPU has the AES instructions (measured on 2026-12-07). A 256-bit key keeps its
security against a quantum computer.

The SSH values are in one file,
[`ansible/lib/ssh-crypto-policy.conf`](../ansible/lib/ssh-crypto-policy.conf),
that each SSH server and client configuration includes.
[`ansible/lib/crypto_policy.py`](../ansible/lib/crypto_policy.py) gives the TLS
values to Platform code.

### SSH host keys

Each SSH server of the Platform is a Tailscale SSH server, except for short
periods: the router first contact, the VM bootstrap and the dom0
reinstallation. When `tailscaled` runs as root on Linux, it serves the OpenSSH
host key files in `/etc/ssh`. For a type without a file there, it makes its own
key in `/var/lib/tailscale/ssh`. Its own RSA key has 2048 bits. Thus:

- The `/etc/ssh` RSA key of a VM or router is its identity for OpenSSH and
  for Tailscale SSH. Identity, retention and update code keeps these files.
- Dom0 has no OpenSSH files. The first SSD boot and the `dom0-tailscale` role
  put a 3072-bit RSA key in `/var/lib/tailscale/ssh` before `tailscaled` makes
  a 2048-bit one.
- A client pins exactly one key for each host: the RSA key. The
  [`platform-known-hosts`](../ansible/bin/platform-known-hosts) command reads
  it from the authenticated Tailscale network map.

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
- each flow between two kernels (rule 7).

## Forbidden

These are forbidden outside the [exceptions](#exceptions):

- TLS 1.2 and older versions.
- Ed25519, ECDSA and DSA SSH keys, the `ssh-rsa` (SHA-1) and `rsa-sha2-256`
  signatures, RSA keys with fewer than 3072 bits, and the `ssh-keygen -A`
  command, which makes keys of each type.
- A key exchange without ML-KEM, for example `curve25519-sha256` alone.
- ChaCha20-Poly1305, AES-128 and CBC cipher modes in a configuration that the
  Platform writes.
- MD5, SHA-1, SHA-224 and SHA-256 for a security function that the Platform
  chooses.
- MD5 crypt (`$1$`), yescrypt (`$y$`) and bcrypt (`$2`) password hashes.
- restic. Its repository format uses AES-256-CTR with Poly1305-AES, and it
  cannot be changed. Immich and Nextcloud have no backup until a replacement
  exists.

## Exceptions

This table is the mitigation plan that the advisory asks for. Each row names
the product, the algorithm, the risk, the owner and the event that ends the
row. Review the table when a listed event occurs.

| Item | Algorithm now | Risk | Owner | Ends when |
| --- | --- | --- | --- | --- |
| SSH key exchange | `mlkem768x25519-sha256`: ML-KEM-768 with X25519 | Medium: below the CNSA 2.0 size. ML-KEM-768 still protects recorded traffic. | OpenSSH | OpenSSH releases an ML-KEM-1024 key exchange that Tailscale SSH and GitHub accept. |
| SSH host key | `rsa-sha2-512` with 3072 bits or more (CNSA 1.0) | Medium: no post-quantum signature. A forgery needs a quantum computer at the time of the connection. | Tailscale, OpenSSH | A Tailscale stable release contains commit `737e33224f` (`ssh-mldsa44-ed25519` host keys, expected in 1.108). Then the Platform uses `ssh-mldsa44-ed25519` (phase 1), and `ssh-mldsa87-p384` when OpenSSH releases it. |
| SSH user key | `ssh-ed25519` | High: a weakness of Ed25519 permits a login as the controller, for example a push to the Instance repository. | Platform | Phase 2 rotates the keys. |
| GitHub SSH host | Host key `rsa-sha2-512` (3072 bits). GitHub offers no ML-DSA host or user key. | Medium | GitHub | GitHub offers an ML-DSA key type. |
| TLS key exchange with browsers (`local-ingress`) | `X25519MLKEM768` | Medium: below the CNSA 2.0 size. | Browser vendors | The household browsers and apps support `SecP384r1MLKEM1024`. |
| WebPKI certificates for browsers | ECDSA P-384 (CNSA 1.0) | Medium: no post-quantum signature. | Certificate authorities | Public authorities issue ML-DSA certificates. |
| Tailscale: WireGuard data plane, control plane, network map | X25519, ChaCha20-Poly1305, BLAKE2s | High for recorded traffic. Rule 7 gives each flow its own layer. | Tailscale | Tailscale releases a post-quantum key exchange (planned for 2027). |
| Tailscale SSH host key files in `/etc/ssh` and `/var/lib/tailscale/ssh` | RSA, ECDSA P-256 and Ed25519 files | Low: `tailscaled` publishes each type. No Platform client accepts ECDSA or Ed25519. | Tailscale | Phase 1. |
| Cloudflare edge: the public TLS of Nextcloud and of the static site | The cipher suites and key exchanges that the Cloudflare edge offers to visitors | Medium | Cloudflare | Cloudflare permits one key exchange and one cipher suite for each zone. The zone sets minimum TLS 1.3 ([Cloudflare](cloudflare.md)). `cloudflared --post-quantum` permits only a post-quantum key exchange to the edge. |
| Upstream release signatures | Alpine APK: RSA. Claude Code APK: RSA-4096. Debian, Tailscale and Docker apt repositories: OpenPGP. Tailscale archives ([`tailscale_distsign.py`](../ansible/lib/tailscale_distsign.py)): Ed25519 over a BLAKE2s-256 digest and the length. | Medium: a forged release signature installs code. | Each upstream | The upstream signs with ML-DSA. Verification stays mandatory: without it, security decreases. |
| Connector commit signatures (planned; see [connectors](connectors.md#trust)) | `ecdsa-sha2-nistp384` SSH signature (CNSA 1.0) | Medium: no post-quantum signature. A forged signature installs connector code in the VMs of its application. | OpenSSH, connector maintainers | OpenSSH releases an ML-DSA key type that `ssh-keygen -Y sign` uses; then the connector maintainers change their keys. |
| Upstream digest formats | SHA-256 where the upstream format sets it: OCI image digests and Podman image, container and pod IDs; published release checksums, for example the Ansible Galaxy collection ([`public-tool-download.yml`](../ansible/roles/ops-controller/tasks/public-tool-download.yml), and before the first boot of a new controller root [`vm_control_toolchains.py`](../ansible/lib/vm_control_toolchains.py) and [`vm_control_personalize.py`](../ansible/roles/vm-template-builder/files/vm_control_personalize.py)) and the GitHub release asset digest of Codex ([`codex_artifact.py`](../ansible/lib/codex_artifact.py)); the SSH key fingerprints that GitHub shows | Low: the upstream sets the format. | Each upstream | The upstream publishes SHA-512. |
| Git object names | SHA-1 with collision detection | Low | Git, GitHub | GitHub hosts SHA-256 repositories. |
| Labels | SHA-1 in `ansible/bin/render-node-inventory`, `node_xen_mac_octet` in both `group_vars/vm_dom0.yml` files, `ansible/lib/platform_resource_guests.py` and `ansible/lib/klokast_instance.py`. SHA-256 on each line that carries the comment `SHA-256 label`: Xen MAC addresses, VPN relay, rule and cache file names, and a box order | None: these derive MAC addresses, addresses, file names, guest resource names and a sort order. They protect nothing. A change renames live resources. | Platform | A label becomes a security function. |
| Vendor protocols | NanoKVM password transport: AES-256-CBC, MD5 key derivation, published passphrase. NanoKVM password hash: bcrypt. | Low: the NanoKVM transport is obfuscation, not protection; the Tailnet carries it. | Vendor | The vendor changes the firmware. |
| WebSocket handshake | SHA-1 (RFC 6455) | None: a protocol constant | IETF | Never. |

## Product inventory

Measured from `k001-ops` and `k002-ops` on 2026-12-06 and 2026-12-07.

| Product | Version | Where | Cryptography that the Platform depends on |
| --- | --- | --- | --- |
| OpenSSH | 10.6p2 | Controllers and router template (Alpine 3.25) | SSH client and the first-contact server |
| OpenSSH | 10.3p1 | Runners (Alpine 3.24) | SSH client. No ML-DSA keys. |
| OpenSSH | 10.0 | Bootstrap ISO (Debian 13) | Bootstrap server. No ML-DSA keys. |
| OpenSSL | 3.5.10 (`k001-dom0`: 3.5.9) | Controllers and dom0 | TLS, key generation. Has ML-KEM-1024 and ML-DSA-87. |
| `tailscaled` | 1.106.4 | Each Platform host and the NanoKVM | WireGuard, Tailscale SSH host keys (RSA, ECDSA P-256, Ed25519) |
| nginx | Alpine package | `local-ingress` (not deployed: no controller has its certificate) | Browser TLS |
| `cloudflared` | Pinned in the `nextcloud-v2` images and the static site roles | DMZ | Post-quantum key exchange to the Cloudflare edge |
| NanoKVM firmware | `kvm-4729` | Each box | Tailscale SSH (RSA 3072), vendor password transport |
| MacBook OpenSSH | Not measured | Operator | SSH client of `kk` |
| Browsers and mobile apps | Not measured | Household | Browser TLS |

Data that must stay secret for a long time: the Nextcloud and Immich user
data. Cloudflare exposes it to the internet, and its flows between VMs have no
encryption yet (rule 7). These are the first flows to fix.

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
- Live checks read the effective configuration and the live keys:
  - The controller and runner verifications compare `ssh -G` with the policy
    file.
  - `platform-known-hosts --check` names each Tailnet peer whose Tailscale SSH
    RSA key is absent or has fewer than 3072 bits. The controller converge
    runs it before it installs the client policy. Thus the converge stops
    before the controller loses its path to that peer.
  - The dom0 health check warns when the dom0 Tailscale SSH RSA key has fewer
    than 3072 bits.
  - The `local-ingress` verification sends the policy offer, which the server
    must accept. It also sends TLS 1.2, X25519 alone, ChaCha20-Poly1305 and
    AES-128-GCM, which the server must refuse.
- An SSH client offers only one key exchange. Thus a peer without a
  post-quantum key exchange cannot connect, and the native error names it.
  The OpenSSH `WarnWeakCrypto` warning has no case to report.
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

Measured on 2026-12-05 to 2026-12-07 from `k002-ops` (OpenSSH 10.6, OpenSSL
3.5) and the runner (OpenSSH 10.3):

- Each Tailscale SSH server negotiates `mlkem768x25519-sha256`,
  `aes256-gcm@openssh.com` and `rsa-sha2-512` alone. Its RSA key has 3072
  bits, except `k001-dom0` and `k002-dom0`: 2048 bits, which `tailscaled`
  made in May 2026.
- On `k002-bak`, the network map keys are the `/etc/ssh` keys. The router has
  no `/var/lib/tailscale/ssh` directory.
- GitHub SSH (`ssh.github.com:443`) negotiates the same values with its
  3072-bit RSA key. It accepts the user key types `ecdsa-sha2-nistp384`,
  `rsa-sha2-512` and Ed25519, and no ML-DSA type.
- OpenSSH 10.6 makes `ssh-mldsa44-ed25519` keys. No OpenSSH release has an
  ML-KEM-1024 key exchange or `ssh-mldsa87-p384`.
- OpenSSL 3.5 completes TLS 1.3 with an ML-DSA-87 certificate,
  `SecP384r1MLKEM1024` and `TLS_AES_256_GCM_SHA384`, and refuses a client
  that offers only `X25519MLKEM768`.
- Each box CPU has the AES instructions.
- The pinned `cloudflared` has `--post-quantum`.

### Done

- The SSH policy file, the client policy on controllers and runners, the
  runner Git command and the static site Git client.
- The server policy in `vm-base`. It loads only the RSA host key.
- `platform-known-hosts` and the router first-contact pin return only the RSA
  key. The pinned `github.com` key is the RSA key: a controller holds it in a
  root file, and the runner convergence removes the other types from
  `known_hosts`.
- The router first contact makes its RSA key with 3072 bits. The dom0 first
  SSD boot and the `dom0-tailscale` role give dom0 a 3072-bit Tailscale SSH
  RSA key.
- `local-ingress` serves only the TLS values, with live probes, and requires
  a P-384 certificate. `cloudflared` runs with `--post-quantum`.
- Console hash checks accept only `$6$`. The dom0 health check warns on
  another hash. The unused lbu cipher setting and the Hetzner SSH file are
  removed.
- No Platform code runs `sha256sum`. The Codex archives, the bootstrap ISO
  release, the Alpine ISO check and the built OCI archives use SHA-512.
- restic is removed from Immich and Nextcloud. The installs remove the restic
  files, the backup hooks, the SFTP listener and key, and the Podman secret.
  The restic repositories stay until the human decides about them.

### Rollout

Done on 2026-12-07 for k001 and k002, in this order. Each controller can
reach a dom0 only while both agree on the host key.

1. `ansible/bin/controller-checkout-update` on each controller.
2. `ansible/bin/provision-box --box BOX --from 22 --to 22` from the owner of
   each box. The `dom0-tailscale` role replaced the 2048-bit RSA key,
   restarted `tailscaled` and committed `lbu`. The controllers still used the
   old client policy here.
3. `ansible/bin/platform-known-hosts --check` on each controller named no
   peer.
4. `ansible/bin/converge-ops-controller --box BOX` on each controller (a tool
   that was removed later; a replacement now applies such a change).
5. The images follow through the normal image process. The configuration
   identity of the `air` and `ops` roles contains the policy file, so their
   next update replaces them.

The controllers now refuse a dom0 that publishes an RSA key with fewer than
3072 bits, so SSH cannot repair it. A `Recovery:` GRUB entry can cause this:
its saved overlay from a dom0 update before 2026-12-07 has the 2048-bit key,
until the next dom0 update saves a new one. Repair from the NanoKVM console
as `neo`:

```sh
doas sh -c 'umask 077 && k=/var/lib/tailscale/ssh/ssh_host_rsa_key &&
  openssl genpkey -quiet -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$k.new" &&
  mv -f "$k.new" "$k" && rc-service tailscale restart && lbu commit -d'
```

### Remaining

1. **ML-DSA host keys.** Start when a Tailscale stable release contains commit
   `737e33224f`. That release makes `mldsa44` and `mldsa44_ed25519` key files
   in `/var/lib/tailscale/ssh`. Before the update, add these files to each
   identity contract that lists `('rsa', 'ecdsa', 'ed25519')`, for example
   `router_state.KEY_TYPES`, `vm_router_state.py`,
   `vm_guest_identity.py` and `vm_update_engine.py`. Otherwise the router and VM updates find an
   undeclared identity file. Then change the host key value to
   `ssh-mldsa44-ed25519` for Tailscale SSH and for each OpenSSH server that
   the Platform configures. GitHub keeps `rsa-sha2-512` with its own option.
   Remove the dom0 RSA key tasks.
2. **SSH user keys.** Make new GitHub keys with `ecdsa-sha2-nistp384`. The
   human registers each new public key at GitHub, then the old key is
   removed. These are the runner Git key (`air-user-bootstrap`), the
   Instance keys (`68-ops-instance-git.yml`, `ops-controller`), the static
   site and source repository keys, and the checks in `controller_setup.py`,
   `ksa-air-git` and `ksa-instance-key`. The keys for Platform OpenSSH
   servers (router first contact, VM bootstrap, out-of-band upload) change to
   `ssh-mldsa44-ed25519` with phase 1. The test lists each file as a known
   violation.
3. **MacBook.** `kk` gives the policy options on each SSH command that it
   starts, including Git fetches. Find the MacBook OpenSSH version first.
   Remove the CryptoTokenKit checks from `kk doctor`: Secure Enclave keys are
   ECDSA P-256 only.
4. **TLS clients.** For each TLS client tool (`curl`, `apk`, Git over HTTPS,
   Python), find out whether it obeys the system OpenSSL configuration. Then
   test each external destination with the policy values. Install one system
   configuration where the tools obey it. Add each destination that refuses
   to the exceptions, or remove it.
5. **Local ingress clients.** Test the browsers and the Nextcloud and Immich
   mobile apps of the household with `X25519MLKEM768`, AES-256-GCM and a
   P-384 certificate. A client that does not support them cannot connect
   (rule 2). Issue the certificate with a P-384 key on a P-384 chain.
6. **Backup replacement.** Choose a backup tool for Immich and Nextcloud that
   uses the policy algorithms.

### Digest removal

A digest stays only for a named attacker and trust boundary: an upstream
input against a signature or a pin, or a transfer check of a file just
copied. A digest of a record that the same host writes and reads stops no
attacker, because whoever can write the record can compute the digest again.
On 2026-12-09 the human approved the removal of four digest families from
the dom0 records:

- self-seals: a record that holds the digest of its own content, for example
  `receipt_sha512` of an image receipt and `release_sha512` of a release
  record;
- operation identity: `request_sha512`, `checks_sha512` and `intent_sha512`
  of the VM update engine. The operation ID and the record content replace
  them;
- the `plan_sha512` that binds an apply step to its plan;
- the Xen configuration digests. A content comparison replaces them. When a
  record must hold the expected file, it holds the file content.

The controller and each dom0 run code of different commits, and a dom0 that
returns to its previous generation runs the previous engine. Thus each family
has two phases:

1. Readers stop the check and accept a record with or without the field.
   Writers do not change.
2. When both dom0s run the phase 1 code, writers stop writing the field.

Done: phase 1 of the self-seals, of the operation identity and of the
plan binding, and phase 1 of the Xen configuration digests in the VM
update engine. The ops assignment (`boot_config`), the finalizer record,
and the retirement plans and proofs hold the boot configuration content.
The controller copies this code to dom0 for each run, thus it has no
second phase. A retirement proof from before keeps its digest, and the
readers check that digest.

Done on 2026-12-15: phase 2 of the operation identity. The VM update engine
writes no `request_sha512` in its journal, active pointer and previous
assignment, no `checks_sha512`, and no `request_sha512` or `intent_sha512` in
the runtime intent. The service step writes no `request_sha512` in its
evidence, and `reconcile-assignment` takes no digest.

Done on 2026-12-18: the provenance comment of a new Xen assignment holds no
`request_sha512` and no `source_config_sha512`. The engine accepts an
assignment with or without these two digests, so a live assignment from an
older engine stays valid until the next replacement of its role. The service
step installs this engine on the dom0 and saves it with `lbu` before its
transaction, so a dom0 return keeps a reader that accepts both forms. A new
VM update request holds no `policy_sha512`, `old_config_sha512` or
`new_config_sha512`; each engine since 2026-12-09 accepts a request without
them. The image cleanup and the generation retirement name a new plan by a
random 24-character ID, not by its digest. Their plans hold the candidate
record and the failed build request, not their digests, and the retirement
proofs hold no `record_sha512` or `request_sha512`. An interrupted plan of
the older helper completes in its directory with its digests. The
controller copies this code to dom0 for each run.

Done on 2026-12-15: the release identity. A VM update request names its
release by `image`, the 24-character build operation of the image. The VM
update engine reads `image` or the older `release_sha512` in a request and in
a previous assignment, and renders and reports the key that the record
holds, so the provenance comment of a live assignment does not change. The
release record has no self-seal `release_sha512`, the build result has no
`release_evidence_sha512`, and the image receipt that a controller exports
has no `receipt_sha512`. Since 2026-12-16 no saved image on a box has these
seals, and the readers refuse a release record or image receipt that has one.

### Encryption between kernels

Known flows without encryption (an inventory is part of this item). These
applications ran on the removed shared zone VMs and are not deployable now.
Each flow comes back only when its application moves to its own app VM:

- Immich private ingress to the Immich backend: HTTP, port 2283.
- The `nextcloud-v2` DMZ proxy to `192.168.100.10:8080`: HTTP.
- `local-ingress` to its upstreams: HTTP, ports 18082, 8080 and 2283.

Recommended mechanism: TLS 1.3 on each backend with the values for Platform
hosts: `SecP384r1MLKEM1024`, `TLS_AES_256_GCM_SHA384` and a self-signed
ML-DSA-87 certificate that the client pins. The router firewall continues to
authorize the flow. A proxy that cannot pin a certificate, for example
Tailscale Serve, sends to a local proxy that pins it. This uses only CNSA 2.0
values and adds no authority. Measure nginx and each client of these flows
first.

The other options add an authority: the Tailscale network between the VMs
makes Tailscale policy, not the router, authorize the flow, and an internal
certificate authority adds its revocation and recovery.
