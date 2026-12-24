# Static Site

Small public static website for `https://www.klokast.ai`, served through one
Cloudflare Tunnel from the active DMZ VM.

## Status

Not deployable. The shared `bak`, `dmz` and `iot` VMs that ran its containers
are removed, and the resource compiler refuses an Instance that declares the
application. A deployment needs its own VMs, as a
[connector](../../doc/connectors.md). The code below is kept for that work.

## Publishing Model

Use the private GitHub repository `klokast/klokast-site` as the website source.
The DMZ publisher polls the repository over SSH and publishes the `www/`
subdirectory within about one minute.

Use standard static hosting directory indexes:

```text
www/index.html                         -> https://www.klokast.ai/
www/pollen/index.html                  -> https://www.klokast.ai/pollen/
www/nvidia-codesign/index.html         -> https://www.klokast.ai/nvidia-codesign/
www/nvidia-cyber/index.html            -> https://www.klokast.ai/nvidia-cyber/
www/assets/...                         -> shared assets
```

Slashless page URLs such as `/pollen` are handled by the web server's normal
directory redirect to `/pollen/`. The public web container does not mount the
Git checkout.

## Install

There is no install path. The controller broker that held the GitHub App key
and the Cloudflare Tunnel token of this application is removed: a connector
gets its secrets through its own operations, in its own VM. The connector
must make a new tunnel token; do not reuse the old one.

## Cloudflare

Create one Cloudflare Tunnel named `klokast-static-boxa`. Add a published
application route:

- hostname: `www.klokast.ai`
- path: leave empty
- service type: HTTP
- service URL: `http://127.0.0.1:18081`

Keep exactly one proxied CNAME for `www` pointing to the tunnel UUID target.
Do not add WAN port forwarding.

## Verify

```sh
apps/static-site/bin/static-sitectl verify \
  --box boxa \
  --domain www.klokast.ai \
  --resources-registry ~/private/klokast/platform-resources.yml

curl -I https://www.klokast.ai/pollen
curl -I https://www.klokast.ai/nvidia-codesign
curl -I https://www.klokast.ai/nvidia-cyber
curl -I https://www.klokast.ai/
```

Slashless page URLs should redirect to the trailing-slash directory URL, and
the trailing-slash URL should return `200` after the uploaded file is
available. The root path returns `200` only when `www/index.html` exists.

## VM template compatibility

The Platform can test this app's unchanged pinned web image on synthetic data
inside a disposable networkless VM. See the
[VM update component test](../../doc/platform-updates.md#golden-image-builds-and-isolated-tests).
This test does not run the publisher or Cloudflare Tunnel and does not qualify
a production VM for replacement.
