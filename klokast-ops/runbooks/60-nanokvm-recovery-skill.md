# NanoKVM Recovery Skill

When to use this:
- Sipeed NanoKVM (`oob`) UI/API is unavailable and `ansible/bin/nanokvm-virtual-media` fails, or
- to work on the code of `ansible/bin/nanokvm-virtual-media`.

## Key facts

- NanoKVM service binary: `NanoKVM-Server`
- Normal service restart command:

```sh
/etc/init.d/S95nanokvm restart
```

- Server config: `/etc/kvm/server.yaml`
- App/server directory: usually `/kvmapp/server/`
- HID paste API route: `POST /api/hid/paste`
- Local API base from inside NanoKVM:
  - `http://127.0.0.1`
  - or `https://127.0.0.1`
- Auth cookie name, if auth is enabled: `nano-kvm-token`
- Paste form fields:
  - `content`: text to type through HID
  - `langue`: optional keyboard layout, e.g. `fr` or `de`
- Paste limit for each request: `1024` bytes in version 2.3.6; `833`
  characters (25 s) in later source. The helper sends pieces of at most 800
  bytes.
- Login route: `POST /api/auth/login`. It expects the password encrypted with
  the published vendor passphrase, as the web UI does it. The account is in
  `/etc/kvm/pwd`, with a bcrypt hash.
- An empty `jwt.secretKey` in `/etc/kvm/server.yaml` does not mean an empty
  secret: the server then makes a random secret in memory.
- NanoKVM helper from the deployment server:
  - `ansible/bin/nanokvm-virtual-media --status`
  - `ansible/bin/nanokvm-virtual-media --check-deps --for upload-url`
  - `ansible/bin/nanokvm-virtual-media --upload-url <url> --as <image.iso>`
  - `ansible/bin/nanokvm-virtual-media --delete <image.iso>`
  - `ansible/bin/nanokvm-virtual-media --load <image.iso>`
  - `ansible/bin/nanokvm-virtual-media --unload`
  - `ansible/bin/nanokvm-virtual-media --hid-paste <text>`
  - `ansible/bin/nanokvm-virtual-media --reset-api-password`
  - `ansible/bin/nanokvm-virtual-media --restart-service`
  - `ansible/bin/nanokvm-virtual-media --reboot`
  - `ansible/bin/nanokvm-virtual-media --usb-reset`
  It uses root SSH to NanoKVM and the same USB gadget state manipulated by the
  NanoKVM UI. Password reset uses the NanoKVM local API so the web/API password
  and the NanoKVM Linux `root` password stay synchronized.
  The part that runs on NanoKVM is `ansible/lib/nanokvm-remote.sh`. The helper
  sends it, and each parameter, through the stdin of SSH.
- An argument list is visible to each process of the machine. When the text to
  type is a secret, use `--hid-paste-file`, not `--hid-paste`.

## Recovery procedure

### 1. SSH into NanoKVM

From the `ops` deployment server (replace with the valid Tailscale MagicDNS address):
```sh
ssh root@oob.tail123456.ts.net
```

Pre-requisite: SSH to NanoKVM setting is enabled in NanoKVM web UI:

```text
Settings -> Devices -> SSH
```

### 2. Restart the NanoKVM service

From the deployment server, prefer the checked-in helper:

```sh
ansible/bin/nanokvm-virtual-media --restart-service --host oob
```

Or from a root SSH session on NanoKVM:

```sh
/etc/init.d/S95nanokvm restart
```

Verify:

```sh
ps | grep '[N]anoKVM-Server' || true
ss -lntp 2>/dev/null | grep -E ':80|:443' || \
  netstat -lntp 2>/dev/null | grep -E ':80|:443' || true
```

Expected listeners:

```text
*:80     NanoKVM-Server
*:443    NanoKVM-Server
```

If the browser page is blank or the Tailscale URL times out, separate service health from Tailnet reachability by testing locally from inside NanoKVM:

```sh
curl -kfsSI https://127.0.0.1/ || true
curl -kfsSI http://127.0.0.1/ || true
```

With the default HTTPS config, local HTTP usually returns a `307 Temporary Redirect` to HTTPS and local HTTPS should return `200 OK`.

Check the active server config and init script before changing anything:

```sh
sed -n '1,220p' /etc/kvm/server.yaml
sed -n '1,260p' /etc/init.d/S95nanokvm
```

The usual config has HTTPS enabled and these ports:

```yaml
proto: https
port:
    http: 80
    https: 443
```

### 2.1. Debug blank web UI or unreachable web ports

Use the correctly formed HTTPS URL from the operator laptop:

```text
https://oob.<tailnet>.ts.net/
```

With the default config, `http://oob.<tailnet>.ts.net/` should redirect to HTTPS.

From the `ops` deployment server, first check DNS and WireGuard reachability:

```sh
getent hosts oob.<tailnet>.ts.net
tailscale ping --timeout=5s oob.<tailnet>.ts.net
tailscale status
```

Then SSH into NanoKVM and check the device-local service:

```sh
hostname
date
ps | grep '[N]anoKVM-Server' || true
ss -lntp 2>/dev/null | grep -E ':80|:443' || \
  netstat -lntp 2>/dev/null | grep -E ':80|:443' || true
curl -kfsSI https://127.0.0.1/ || true
curl -kfsS https://127.0.0.1/ | sed -n '1,40p' || true
find /tmp/server/web -maxdepth 2 -type f | sed -n '1,80p' || true
```

Interpretation:
- `NanoKVM-Server` running, `*:80` and `*:443` listening, and local `https://127.0.0.1/` returning `200 OK` means NanoKVM itself is serving the UI.
- If the local HTML contains `<div id="root"></div>` plus JS/CSS assets under `/assets/`, the UI is the normal NanoKVM single-page app. A black or blank browser page means that the main script did not run. In the browser developer tools, open Network and reload. If `/assets/index-*.js` stays pending, the transfer is slow: run `klokast-dev/bin/macbook-tailnet-direct test` on the MacBook, which shows if the Tailscale path is a DERP relay. If the script fails or comes from an old cache, clear site data for `oob.<tailnet>.ts.net`.
- If SSH over Tailscale works but HTTP/HTTPS from `ops` time out, check the Tailscale policy before changing NanoKVM. Current policy can intentionally allow `tag:ops` to reach `tag:oob` only on SSH while allowing `group:operators` to reach `tag:oob` on TCP `80` and `443`.
- If local HTTPS fails or no `80`/`443` listener exists, restart NanoKVM and re-check `/etc/kvm/server.yaml` and `/etc/init.d/S95nanokvm`.

If the service is healthy but an operator device cannot open the MagicDNS URL,
reconcile the policy from the platform owner. Keep NanoKVM web access
limited to `group:operators`; do not add `tag:ops`, `tag:airunner`, or workload
tags to the web grant.

```sh
cd ~/src/klokast/klokast-box
git pull --ff-only
ansible/bin/render-tailscale-policy \
  --deployment-config ~/private/klokast/deployment.yml \
  --output ~/private/klokast/tailscale-policy.hujson
doas -n /usr/local/sbin/ts-policy-validate \
  /home/smith/private/klokast/tailscale-policy.hujson
```

Stop after validation. The infra account has no direct policy-mutation
privilege. The current authorized Apply executor accepts only the three
private Tailnet identity inputs and cannot apply a public-template change.
Do not bypass this boundary during NanoKVM recovery. Use the local console
path, or complete a separate architecture decision for topology mutation.

After apply, test `https://oob.<tailnet>.ts.net/` from an operator-owned
device. If `tailscale ssh root@oob` works from the MacBook but the browser
does not, the fault is on the MacBook: run
`klokast-dev/bin/macbook-tailnet-direct test` from the
[MacBook proxy runbook](../../klokast-dev/runbooks/15-macbook-vpn-proxy-bypass.md#2-quick-repair). A request from `tag:ops` or `tag:airunner` is not an equivalent test
because those machine identities intentionally have no NanoKVM web access.

If TCP 443 connects and `curl -k` returns the NanoKVM page, but the browser
still refuses the page, inspect the certificate:

```sh
curl -vk https://oob.<tailnet>.ts.net/
```

The NanoKVM default certificate uses the Common Name `localhost` and is self-signed. It is
not valid for the MagicDNS name. Configure Tailscale Serve on NanoKVM to
terminate TLS with an automatically managed certificate and proxy to the
device-local HTTPS listener:

```sh
tailscale ssh root@oob tailscale serve \
  --bg --yes --https=443 https+insecure://localhost:443
tailscale ssh root@oob tailscale serve status
```

Expected status:

```text
https://oob.<tailnet>.ts.net (tailnet only)
|-- / proxy https+insecure://localhost:443
```

Use the full MagicDNS URL. Serve also answers on port 443 of the Tailscale
IP, but a request to an IP sends no TLS server name. The handshake then
fails, for example with Chrome `ERR_SSL_PROTOCOL_ERROR`.

Verify from an operator-owned device without `-k`:

```sh
curl -v https://oob.<tailnet>.ts.net/
```

To roll back the proxy:

```sh
tailscale ssh root@oob tailscale serve --https=443 off
```

Tailscale stores the Serve configuration in its existing state. This does not
add a daemon. Recheck `tailscale serve status` after a NanoKVM firmware update,
factory reset, or Tailscale state replacement.

If the NanoKVM menu works but the target display is blank:

```sh
cat /proc/cvitek/vi_dbg
cat /kvmapp/kvm/state
printf '%s x %s\n' "$(cat /kvmapp/kvm/width)" "$(cat /kvmapp/kvm/height)"
```

- `VIDevFPS=0` means NanoKVM is not seeing HDMI input.
- `VIDevFPS!=0` and `VIFPS=0` means HDMI parameters were detected incorrectly; for Cube/Lite, unplug/replug HDMI, or reboot NanoKVM.
- If the menu works but H.264 video is blank in the browser, try Chrome or switch the image format to `MJPEG`.

For UEFI or text-console recovery, reduce stream load. This does not change the target's HDMI mode; it only changes what NanoKVM transmits to the browser:

```sh
printf 600 > /kvmapp/kvm/res    # 800x600 stream
printf 24 > /kvmapp/kvm/fps     # 24 fps cap
printf 2000 > /kvmapp/kvm/qlty  # medium H.264 bitrate
```

Useful stream files:

```sh
cat /kvmapp/kvm/res      # 0 auto, 480, 600, 720, 1080
cat /kvmapp/kvm/fps      # maximum transmitted fps
cat /kvmapp/kvm/now_fps  # current transmitted fps
cat /kvmapp/kvm/type     # h264 or mjpeg
```

`/kvmapp/kvm/width` and `/kvmapp/kvm/height` are read-only HDMI input resolution. To really lower capture load, lower the target UEFI/OS display mode itself, for example to `800x600` or `640x480`.

### 3. Type into the target host

The target machine must be at the prompt that must receive the text: a shell,
login prompt, rescue console, installer shell, GRUB or initramfs prompt.

Use the helper on the controller, as `smith`. It logs in through the local API
of NanoKVM. Do not write the login or paste requests by hand: the helper needs
the same SSH access and the same API, and it keeps the password, the token and
the text of `--hid-paste-file` out of the argument lists.

```sh
cd ~/src/klokast/klokast-box
ansible/bin/nanokvm-virtual-media --hid-paste 'echo NANOKVM_HID_OK' \
  --api-password-file /home/smith/private/klokast/nanokvm/oob.password
```

`--hid-enter` adds a final Enter. `--hid-layout fr` types for a French
keyboard layout.

To make or change the password file, see
[NanoKVM credentials](61-nanokvm-credentials-into-ops.md).

### 3.1. When the API password does not work

If root SSH to NanoKVM still works, make a token. This replaces
`/etc/kvm/pwd` for one login, then restores it. Authentication stays on.

```sh
ansible/bin/nanokvm-virtual-media --mint-token \
  --token-out /run/klokast/nanokvm-oob.token
ansible/bin/nanokvm-virtual-media --hid-paste 'echo NANOKVM_HID_OK' \
  --token-file /run/klokast/nanokvm-oob.token
rm /run/klokast/nanokvm-oob.token
```

In the examples below, `--token-file` can replace `--api-password-file`.

### 4. Type more than one line

`--hid-paste-file -` types its stdin. Each end of line is an Enter, also the
last one. For example, at a GRUB prompt:

```sh
ansible/bin/nanokvm-virtual-media --hid-paste-file - \
  --api-password-file /home/smith/private/klokast/nanokvm/oob.password <<'EOF'
search --no-floppy --label ALPINE_EFI --set=root
linux ($root)/boot/vmlinuz-lts modules=loop,squashfs,sd-mod,usb-storage,nvme quiet modloop=/boot/modloop-lts alpine_dev=LABEL=ALPINE_EFI
initrd ($root)/boot/initramfs-lts
boot
EOF
```

To write and run a recovery script on the target, type a here-document at its
shell prompt:

```sh
ansible/bin/nanokvm-virtual-media --hid-paste-file - \
  --api-password-file /home/smith/private/klokast/nanokvm/oob.password <<'EOF'
cat >/tmp/nanokvm-recovery.sh <<'SCRIPT_EOF'
#!/bin/sh
set -eu

echo "Recovery started on $(date)"
ip addr
ip route
SCRIPT_EOF
sh /tmp/nanokvm-recovery.sh
EOF
```

## Important constraints

- NanoKVM Cube currently runs Buildroot and has no package manager such as
  `apt`, `apk`, or `opkg`. Use `--check-deps` or `--ensure-tools` to verify
  required tools; do not model NanoKVM as a general managed Linux host.
- If `NanoKVM-Server` is dead, `/api/hid/paste` is also dead. Restart the service first.
- HID paste only types into the currently focused target console.
- Prefer ASCII shell scripts; keyboard layout issues can break symbols.
- The PC-USB/HID cable must be connected from NanoKVM to the target host.
- Do not disable NanoKVM authentication except as a short emergency measure on a trusted network.

## Source anchors

- Official NanoKVM server README: service binary, config path, `/kvmapp/server/`, restart command.
  https://github.com/sipeed/NanoKVM/tree/main/server

- Official NanoKVM FAQ: SSH, logs, restart command.
  https://wiki.sipeed.com/hardware/en/kvm/NanoKVM/faq.html

- Official NanoKVM user guide: stream resolution, frame rate, image quality,
  and browser/video troubleshooting.
  https://wiki.sipeed.com/hardware/en/kvm/NanoKVM/user_guide.html

- Official NanoKVM development guide: `/kvmapp/kvm` stream files.
  https://wiki.sipeed.com/hardware/en/kvm/NanoKVM/development.html

- Official NanoKVM quick start: PC-USB/HID connection simulates keyboard/mouse.
  https://wiki.sipeed.com/hardware/en/kvm/NanoKVM/quick_start.html

- Source route for HID paste:
  https://github.com/sipeed/NanoKVM/blob/main/server/router/hid.go

- Source implementation for paste fields, layout handling, and 1024-char limit:
  https://github.com/sipeed/NanoKVM/blob/main/server/service/hid/paste.go

- Source routes for NanoKVM image download/storage operations:
  https://github.com/sipeed/NanoKVM/blob/main/server/router/download.go
  https://github.com/sipeed/NanoKVM/blob/main/server/router/storage.go

- Source auth middleware for `nano-kvm-token` cookie:
  https://github.com/sipeed/NanoKVM/blob/main/server/middleware/jwt.go
