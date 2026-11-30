"""ASGI middleware that adds a Content-Security-Policy to every response.

The policy is a second layer behind the Markdown sanitizer
(``findajob.web.markdown``), not a replacement for it. The templates today
rely on inline ``<script>`` blocks, inline ``on*=`` handlers, ``hx-on``
attributes and Alpine.js expressions, and the Tailwind Play runtime compiles
CSS in the browser and injects it as an inline ``<style>``. So ``script-src`` keeps
``'unsafe-inline'`` and ``'unsafe-eval'`` and ``style-src`` keeps
``'unsafe-inline'``; tightening those needs the templates moved off inline
script first.

What the policy does enforce today:

- Scripts load only from this origin. Third-party code (htmx, Alpine.js,
  Tailwind) is vendored under ``static/vendor/`` at recorded versions and
  hashes, so no CDN host is allowed. An injected ``<script src>`` pointing at
  another origin is refused.
- ``connect-src`` falls back to ``'self'``: ``fetch``/XHR/EventSource cannot
  send page data to another origin.
- ``object-src 'none'``, ``base-uri 'self'``, ``form-action 'self'`` plus
  OpenRouter's origin: no plugins, no ``<base>`` hijack of relative URLs, no
  form that posts the operator's input to another site. OpenRouter is the one
  exception, for the Connect OpenRouter sign-in redirect (see below).
- ``frame-ancestors 'none'``: no other site can frame the UI (clickjacking).

Images may load from any http or https origin because scraped job
descriptions and the docs carry remote images, and plain-HTTP LAN instances
exist (an https page already blocks http images as mixed content).

``frame-ancestors 'none'`` means the UI cannot be shown inside another site's
iframe, including a homelab dashboard that embeds it.

A route that sets its own ``Content-Security-Policy`` keeps it: the
middleware only adds the header when the response has none, so a page can
opt into a stricter policy.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from findajob.onboarding.openrouter_connect import OPENROUTER_ORIGIN

# ``form-action`` also names OpenRouter's origin. Chrome enforces ``form-action``
# on the redirect that follows a form submit, so without it the 303 from
# ``POST /onboarding/openrouter/start`` to OpenRouter's sign-in page is blocked
# and the Connect button does nothing (#1355). It is global, not per route,
# because the body uses ``hx-boost`` and a boosted navigation keeps the first
# document's policy. It lets a form submit or redirect reach that one origin; it
# does not widen ``connect-src`` or ``script-src``.
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' https: http:",
        "object-src 'none'",
        "base-uri 'self'",
        f"form-action 'self' {OPENROUTER_ORIGIN}",
        "frame-ancestors 'none'",
    )
)

_CSP_HEADER = b"content-security-policy"
_CSP_VALUE = CONTENT_SECURITY_POLICY.encode("latin-1")


class SecurityHeadersMiddleware:
    """Add ``Content-Security-Policy`` to each HTTP response that lacks one.

    Pure ASGI: it rewrites only the ``http.response.start`` message and
    passes body messages and ``receive`` through untouched, so streaming
    responses (the onboarding interview's SSE stream) and disconnect handling
    behave exactly as without it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                _add_csp(message)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _add_csp(message: MutableMapping[str, Any]) -> None:
    headers = list(message.get("headers", []))
    if any(name.lower() == _CSP_HEADER for name, _ in headers):
        return
    headers.append((_CSP_HEADER, _CSP_VALUE))
    message["headers"] = headers
