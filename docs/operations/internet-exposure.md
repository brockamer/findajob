# Exposing findajob to the public internet

By default findajob has no authentication. That is fine when access is restricted by the network perimeter (the perimeter VPN, loopback, lab network). To expose an instance to the public internet — for example at `https://findajob-{handle}.example.com` — turn on HTTP Basic Auth via two env vars, `FINDAJOB_AUTH_USER` and `FINDAJOB_AUTH_PASS`.

The pair can be set in two places. You can put it in `compose.yaml` and restart (see [Setup](#setup)), or enter it at `/onboarding/` in the browser (see [Setting the pair at `/onboarding/`](#setting-the-pair-at-onboarding)). The second way writes it to `state/data/.env`. Rotation and Disabling must change the place the pair actually lives.

The web process reads the pair when it starts. A complete pair in `state/data/.env` is used first; otherwise a complete pair in the container environment is used. Each place is read whole, so a username from one place is never paired with a password from the other. `python -m findajob.web.verify_auth` reads the pair the same way.

## Threat model

This is **shared-secret authentication**, not an identity system. It defends against:

- Drive-by scanning of the open internet
- Indexing by search engines and archive crawlers
- Casual probing by anyone who happens to learn the URL
- A page on another site driving the UI with the credential your browser replays (see [Cross-site request protection](#cross-site-request-protection))

It does **not** defend against:

- A determined attacker who learns the credential
- A compromised endpoint. The password is stored in plaintext: in `compose.yaml` if you set it there, and in `state/data/.env` if you set it at `/onboarding/`.
- Anyone who is signed in. One pair is shared by everyone who signs in, and a signed-in request to `POST /onboarding/auth` replaces it at once.
- Anything your reverse proxy + TLS layer don't already handle

For real per-user identity (RBAC, 2FA, OIDC), a dedicated auth layer is needed. Per-user identity is out of scope for findajob (see [`../status.md`](../status.md)).

## Topology

```
https://findajob-{handle}.example.com
        ↓
   Geo-IP filter (e.g. a network firewall, restrict to expected regions)
        ↓
   Reverse proxy (TLS termination — e.g. the reverse-proxy admin UI)
        ↓
   <host>:<port>
        ↓
   FastAPI BasicAuthMiddleware  ← this layer
        ↓
   FastAPI CrossSiteRequestMiddleware  ← always on, see below
        ↓
   FastAPI RestoreGateMiddleware  ← 503 while a restore runs; admits and bounds the restore upload
        ↓
   findajob route handlers
```

The middleware sits inside the findajob FastAPI app. There is no separate auth LXC — auth ships with the app, gated on env vars.

One reverse proxy and one perimeter can front several instances. Give each instance its own hostname and its own `FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS` pair, so that a leaked credential opens one instance and no other.

## Setup

1. **Generate a strong password** (≥24 chars):

       openssl rand -base64 32

2. **Set the env vars in `compose.yaml`**:

       services:
         scheduler:
           environment:
             FINDAJOB_AUTH_USER: youruser
             FINDAJOB_AUTH_PASS: <long-random-string>

3. **Apply**, then run the check in [Verify after every start](#verify-after-every-start):

       docker compose up -d

4. **Verify the gate is on from outside**:

       curl -I https://findajob.example.com/

   Expected: `401 Unauthorized` with `WWW-Authenticate: Basic realm="findajob"`.

5. **Verify the credential works**:

       curl -I -u youruser:<password> https://findajob.example.com/

   Expected: `200 OK`.

6. **Wire the reverse proxy**: in your reverse-proxy UI point your domain at `<host>:<port>`.

   The onboarding interview streams its replies, and one reply can run for several minutes. While a reply streams, findajob sends a keepalive line every 15 seconds, so a proxy read timeout of 30 seconds or more keeps the connection open (nginx's `proxy_read_timeout` and many proxy UIs default to 60 seconds). The proxy must also pass the stream through as it arrives: findajob sends `X-Accel-Buffering: no` and `Cache-Control: no-cache`, and a proxy that buffers the whole response anyway shows nothing until the reply ends. If a reply is cut off, the files it completed before the cut are kept; send "continue" to get the rest.

   Finalize, the last step of the interview, does not stream: it answers only when your setup is saved, and when writing samples were pasted that can take several minutes (#1146). Set the proxy read timeout for `/onboarding/interview/<session>/finalize` (or the whole site) to at least 10 minutes, or the browser gets a timeout error while the save goes on. A second Finalize for the same session while one runs gets a "still being saved" page, and one after it finished goes straight on, so reloading never saves twice.

### Setting the pair at `/onboarding/`

While no pair is set, `/onboarding/` shows a form for a username and a password. It also asks for a one-time setup token, which the container writes to its log at start-up (`docker logs <container-name> 2>&1 | grep FINDAJOB_SETUP_TOKEN`). The token stops anyone who finds the URL first from setting the password.

On save, findajob writes both values to `state/data/.env` and turns the gate on at once. Then do steps 4–6 above, and run the check in [Verify after every start](#verify-after-every-start). The form is not shown again once a pair is set. A username or password cannot start or end with a quote mark, because readers of `state/data/.env` strip surrounding quotes.

If `state/data/.env` exists but cannot be read, and the container environment holds no pair, every request except the [allowlisted paths](#allowlist) gets `503`. The container log names the file. Make it readable, then restart the container. In that state the Gmail setup link page also answers `503`, because a link must never open an instance whose sign-in cannot be read.

## Verify after every start

After every `docker compose up -d` (a first start, a rotation, an image upgrade, a rollback), wait until the app answers a request, whatever the answer is. That can take over a minute on a slow machine; if there is no answer after two minutes, take the stack down. Then run the built-in check once inside the container:

    docker compose exec -u 1000 scheduler python -m findajob.web.verify_auth   # your PUID for 1000

It reads the pair the way the web process does and requests the About page (`/about/`) on the app's internal port, once without a credential and once with it. Exit `0` means the gate is on and the credential works. Any other exit means the gate is not what it should be, so take the stack down (`docker compose down`) until it is fixed:

- `2`: no complete `FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS` pair is set.
- `3`: an anonymous request did not get `401` with `WWW-Authenticate: Basic`.
- `4`: a request with the credential did not get `200`, or the username contains `:`, which Basic Auth cannot carry.
- `5`: the check got no usable answer, so the gate was not verified. Usually the app could not be reached, or it took longer than 10 seconds; the message then says "too slow".

An instance that intentionally has no app-level auth exits `2`: configure auth, or record that exception for the instance.

## Allowlist

Three paths bypass the auth gate even when the env vars are set:

- `/healthz` — health checks; no PII; needed by the reverse proxy and any monitoring.
- `/static/*` — CSS/JS the browser must fetch *before* it can render the auth-prompt page. Contains no PII.
- `/favicon.ico` — same rationale as `/static/`.

Every other path requires the credential, with one conditional exception: `/gmail-link/<token>`, the page where a mailbox owner enters their own Gmail app password through a single-use link the operator created (see [Setting up Gmail for someone else](../getting-started/gmail.md#setting-up-gmail-for-someone-else)). The rules are narrow:

- It is open only while a complete `FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS` pair is in force and readable. With no pair, half a pair, or an unreadable `state/data/.env` and no pair in the container environment, the path answers a bare `503` and passes nothing on, so a link cannot open an instance that is not behind a login. A POST there is refused before its body is read unless it declares a `Content-Length` of at most 16 KiB and is urlencoded form data (`411`, `413` or `415`).
- It is one path segment of letters, digits, `-` and `_` (up to 64 characters), on `GET` and `POST`. Any other path under `/gmail-link/` needs the credential.
- It can only write the Gmail configuration, once, and only with a link the operator created: an unknown, used, expired or cancelled link gets the same `404` page. A link allows at most 20 tries in total, and it is cancelled once 5 rejected passwords are recorded.
- It refuses to open over plain http. findajob reads the scheme from `X-Forwarded-Proto`, which the proxy must send exactly once, as `https`. A missing header, or the header sent twice, reads as http, and the page refuses. Check this with a real link before you send it.
- A geo-IP filter in front of the instance must admit the person who opens the link, wherever they are.

findajob's own access log shows the link as `/gmail-link/<redacted>`. Your reverse proxy's access log does not: it holds the live link, which is a credential until it is used or expires. Keep that log private, or exclude `/gmail-link/` from it.

## Rotation

To rotate the credential:

1. Change `FINDAJOB_AUTH_PASS` where the pair lives: under `environment:` in `compose.yaml`, or in `state/data/.env` if it was set at `/onboarding/`. If it is in both, change both. The web process uses the pair in `state/data/.env` when that file holds both values, even if `environment:` sets a different pair.
2. `docker compose up -d --force-recreate` — the container restarts with the new credential. A plain `up -d` does not restart it when only `state/data/.env` changed, because Compose does not read that file. Then run the check in [Verify after every start](#verify-after-every-start).
3. Share the new credential out-of-band with anyone who needs access.

## Disabling

Remove `FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS` everywhere they are set — under `environment:` in `compose.yaml` and in `state/data/.env` — then `docker compose up -d --force-recreate` (a plain `up -d` does not restart the container when only `state/data/.env` changed). A pair set at `/onboarding/` lives only in `state/data/.env`, so clearing `compose.yaml` alone leaves the gate on. With both gone the middleware becomes a no-op and all requests pass through.

## Cross-site request protection

Browsers replay HTTP Basic Auth on cross-site form posts and `fetch` calls. Without a request-origin check, a page on any other site could drive every state-changing route in the UI as you — trigger an update, upload a restore tarball, change stages, edit config. `findajob.web.middleware.CrossSiteRequestMiddleware` is that check. It is **always on**, whether or not the auth env vars are set: a LAN-only instance is just as reachable from a hostile page open in your browser.

Every `POST`, `PUT`, `PATCH` and `DELETE` is checked before routing:

1. If the browser sends `Sec-Fetch-Site` (every current browser does), its verdict is final: `cross-site` and `same-site` get `403`; `same-origin` and `none` (a typed URL or bookmark) pass.
2. Otherwise, if the browser sends `Origin`, its hostname must match the request's `Host` hostname, or the first hostname in `X-Forwarded-Host` when your proxy forwards one. `Origin: null` is rejected.
3. Requests with neither header pass. Scripts, `curl` and the test client send neither, and they are not a browser replaying a credential.

`GET` is never affected, so links and bookmarks work as before. A rejected request gets a plain-text `403 Cross-site request rejected.` and one `WARNING` line in the container log naming the method, path, `Origin` and `Host`.

**If you see that 403 on your own instance**, your reverse proxy is almost certainly rewriting `Host` to its upstream name and your browser is old enough to omit `Sec-Fetch-Site` (Safari before 16.4). Fix it at the proxy: pass the original host through (`proxy_set_header Host $host;` in nginx) or forward it in `X-Forwarded-Host`. Caddy and Traefik pass `Host` through by default. Current browsers are unaffected either way, because rule 1 never consults `Host`.

There is no switch to disable this check.

**Second line: the `HX-Request` header.** Most state-changing routes in the UI are only ever called by HTMX, which sends `HX-Request: true` on every request it makes. Those routes also require that header (`findajob.web.htmx_guard.require_htmx`). A cross-site HTML form cannot set a custom header at all, and cross-site JavaScript can only send one after a CORS preflight the app never approves — so these routes stay closed even to a browser too old to send `Sec-Fetch-Site` or `Origin`. Routes reached by a plain `<form method="post">` or a `fetch` call do not carry the gate; `tests/test_web_htmx_guard.py` holds the inventory and fails when a route is added without being classified. A request to a gated route without the header gets `403` with a short JSON `detail`.

## Rendered content and the Content-Security-Policy

Job descriptions, emails, generated materials, research briefings and interview replies are rendered from Markdown into the page. None of that text is trusted: a job posting or an email is written by whoever sent it. `findajob.web.markdown` therefore passes every rendered page through an allowlist sanitizer (`nh3`) as its last step. Script elements and their contents, event-handler attributes (`onerror`, `onload`, …), `iframe` / `svg` / `object` / `form` / `style` elements, and any link or image whose URL is not `http`, `https`, `mailto` or relative are removed. Formatting survives: headings, lists, tables with column alignment, code blocks, quotes, `<details>` and links. Generated documents and the setup chat are shown without images; the docs pages keep theirs. Links open external sites in a new tab with `rel="noopener noreferrer"`.

Every response also carries a `Content-Security-Policy` header (`findajob.web.middleware.SecurityHeadersMiddleware`), including the auth gate's `401`:

```
default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' https: http:; object-src 'none'; base-uri 'self'; form-action 'self' https://openrouter.ai; frame-ancestors 'none'
```

It stops the UI from being framed by another site, stops forms and `fetch` calls from sending data to another origin (the one exception is `https://openrouter.ai` in `form-action`, so the Connect OpenRouter sign-in redirect is not blocked), and allows scripts only from this instance. The UI's third-party code (htmx, Alpine.js, Tailwind) is served from the image itself (`src/findajob/web/static/vendor/`, versions and hashes in its `VERSIONS.md`), so pages make no request to a CDN and work on a LAN with no internet access. It is a second line, not the main one: the templates still use inline scripts and handlers, so `script-src` keeps `'unsafe-inline'` and `'unsafe-eval'` for now. Images may load from any `http` or `https` origin, because job descriptions and these docs carry remote images.

**The UI cannot be embedded in an iframe** on another site, such as a homelab dashboard tile (`frame-ancestors 'none'`). Open it in its own tab instead.

**If you put a reverse proxy in front** that sets its own `Content-Security-Policy`, the browser enforces both policies, and a request must pass each of them. A proxy policy stricter than the one above will break the UI. There is no switch to disable the header.

## What this does not change

- **the perimeter VPN access still works** for deployments that don't set the env vars. The middleware is opt-in.
- **`/config/` is still un-rate-limited and trusts whoever the gate let in.** This is per-instance auth, not per-user authorization. Anyone holding the credential can edit pipeline config.
