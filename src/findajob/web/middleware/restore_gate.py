"""ASGI middleware that holds the web app still while a restore runs.

A restore swaps the instance's state directories.  Any other request that
lands mid-swap can read half-moved files, open ``pipeline.db`` while it is
missing (which creates an empty one), or write ``data/.env``.  So:

* **Gate.**  While ``RestoreGate.active`` is set, every request except
  ``/healthz`` gets ``503`` with ``Retry-After``, before routing.  The restore
  handler raises the gate, then waits for the requests already in flight to
  finish (``RestoreGate.drain``) before it touches anything, and refuses the
  restore when they do not finish in time.
* **Upload bounds.**  ``POST /onboarding/restore/upload`` is refused with
  ``413`` when its ``Content-Length`` is over the limit, and its body is
  counted as it is received, so a chunked body over the limit is cut off
  instead of being spooled to disk whole.  Only one upload request runs at a
  time; a second one gets ``409`` before any of its body is read.  An upload
  that stalls, or arrives too slowly to finish in reasonable time, is cut off
  with ``408`` so it cannot hold that one slot.
* **Who may upload.**  An upload that is neither signed in nor carrying a
  setup-token proof (``findajob.web.restore_proof``) gets ``401`` before any
  of its body is read and before it can take the upload slot.  With a proof,
  a browser must also send it from this address, port included (``403``).
* **Addresses.**  A path with a control character gets ``404``, unread.
* **Token form.**  ``POST /onboarding/restore/token`` must be a urlencoded form
  of at most 4 KiB with a declared length (``411`` / ``413`` / ``415``,
  refused unread).

The gate path writes nothing to ``logs/``: the restore is swapping it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from findajob.web import restore_proof
from findajob.web.auth import _link_body_refusal
from findajob.web.log_redaction import redact_link_path

logger = logging.getLogger(__name__)

UPLOAD_PATH = "/onboarding/restore/upload"
TOKEN_PATH = "/onboarding/restore/token"
TOKEN_FORM_MAX_BODY = 4096
_PROOF_NEEDED = (
    b"Enter your setup token first. Open /onboarding/restore/ and enter it there; "
    b"it is in the container logs, after FINDAJOB_SETUP_TOKEN."
)
_TOKEN_FORM_REFUSALS = {
    411: b"This form must be sent with its length.",
    413: b"This form is too large.",
    415: b"This form must be sent as application/x-www-form-urlencoded.",
}
_UNGATED_PATHS: frozenset[str] = frozenset({"/healthz"})
# Room for the multipart boundaries and the small form fields beside the file.
_MULTIPART_OVERHEAD_BYTES = 1024 * 1024
_RETRY_AFTER_SECONDS = 30
_CONNECTION_CLOSE = (b"connection", b"close")
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")
_DRAIN_POLL_SECONDS = 0.05
# An upload that sends nothing for this long is cut off.
UPLOAD_IDLE_SECONDS = 30.0
# After the grace period, an upload averaging less than this rate is cut off.
# Low enough for a slow uplink (about 128 kbit/s); it only stops a client
# that trickles bytes to hold the single upload slot.
UPLOAD_MIN_BYTES_PER_SECOND = 16 * 1024
UPLOAD_RATE_GRACE_SECONDS = 60.0


class RestoreGate:
    """Shared state between the middleware and the restore handler.

    Every field is read and written on the event loop only, so a check and the
    set that follows it, with no ``await`` between, cannot interleave.
    """

    def __init__(self, max_upload_bytes: int) -> None:
        self.max_body_bytes = max_upload_bytes + _MULTIPART_OVERHEAD_BYTES
        self.upload_idle_seconds = UPLOAD_IDLE_SECONDS
        self.upload_min_bytes_per_second = UPLOAD_MIN_BYTES_PER_SECOND
        self.upload_rate_grace_seconds = UPLOAD_RATE_GRACE_SECONDS
        self.active = False
        self.inflight = 0
        self.upload_busy = False

    async def drain(self, timeout: float) -> bool:
        """Wait until the caller's own request is the only one in flight.

        Returns False on timeout.  Call only from inside a counted request,
        after setting ``active``.
        """
        deadline = time.monotonic() + timeout
        while self.inflight > 1:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(_DRAIN_POLL_SECONDS)
        return True


class _BodyTooLarge(Exception):
    pass


class _UploadTooSlow(Exception):
    pass


class RestoreGateMiddleware:
    """Gate requests during a restore and bound the restore upload."""

    def __init__(self, app: ASGIApp, gate: RestoreGate) -> None:
        self.app = app
        self.gate = gate

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in _UNGATED_PATHS:
            await self.app(scope, receive, send)
            return

        # No page has a control character in its address, so such a request ends
        # here, unread.
        if _CONTROL_CHARACTER.search(scope.get("path", "")):
            await _send_plain(send, 404, b"Not found.", [_CONNECTION_CLOSE])
            return

        gate = self.gate
        if gate.active:
            logger.warning(
                "request refused during restore: %s %r", scope["method"], redact_link_path(scope.get("path", ""))
            )
            await _send_plain(
                send,
                503,
                b"A restore from backup is in progress. Try again in a minute.",
                [(b"retry-after", str(_RETRY_AFTER_SECONDS).encode("ascii"))],
            )
            return

        if scope["method"] == "POST" and scope.get("path") == TOKEN_PATH:
            refused = _link_body_refusal(Headers(scope=scope), max_body=TOKEN_FORM_MAX_BODY)
            if refused:
                await _send_plain(send, refused, _TOKEN_FORM_REFUSALS[refused], [_CONNECTION_CLOSE])
                return

        is_upload = scope["method"] == "POST" and scope.get("path") == UPLOAD_PATH
        if is_upload:
            headers = Headers(scope=scope)
            if scope.get(restore_proof.SIGNED_IN_KEY) is not True and _from_another_address(headers):
                logger.warning(
                    "restore upload refused: sent from another address (origin=%r host=%r)",
                    headers.get("origin"),
                    headers.get("host"),
                )
                await _send_plain(send, 403, b"Cross-site request rejected.", [_CONNECTION_CLOSE])
                return
            if not self._may_upload(scope):
                await _send_plain(send, 401, _PROOF_NEEDED, [_CONNECTION_CLOSE])
                return
            declared = _content_length(scope)
            if declared is not None and declared > gate.max_body_bytes:
                await _send_too_large(send, gate)
                return
            if gate.upload_busy:
                await _send_plain(send, 409, b"A restore upload is already in progress.")
                return
            gate.upload_busy = True
            scope[restore_proof.ADMITTED_KEY] = True

        gate.inflight += 1
        try:
            if is_upload:
                await self._bounded_upload(scope, receive, send)
            else:
                await self.app(scope, receive, send)
        finally:
            gate.inflight -= 1
            if is_upload:
                gate.upload_busy = False

    def _may_upload(self, scope: Scope) -> bool:
        """Signed in, or carrying a proof of the current setup token."""
        if scope.get(restore_proof.SIGNED_IN_KEY) is True:
            return True
        state = getattr(scope.get("app"), "state", None)
        token = getattr(state, "setup_token", "")
        return restore_proof.has_proof(scope.get("headers", []), token)

    async def _bounded_upload(self, scope: Scope, receive: Receive, send: Send) -> None:
        gate = self.gate
        received = 0
        body_done = False
        cut_off: int | None = None  # the status that replaces the app's response
        started = False
        began = time.monotonic()

        async def counting_receive() -> Message:
            nonlocal received, body_done, cut_off
            if body_done:
                # After the body, receive() only waits for a disconnect.
                return await receive()
            try:
                message = await asyncio.wait_for(receive(), timeout=gate.upload_idle_seconds)
            except TimeoutError:
                cut_off = 408
                raise _UploadTooSlow from None
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                body_done = not message.get("more_body", False)
                if received > gate.max_body_bytes:
                    cut_off = 413
                    raise _BodyTooLarge
                elapsed = time.monotonic() - began
                if (
                    not body_done
                    and elapsed > gate.upload_rate_grace_seconds
                    and received / elapsed < gate.upload_min_bytes_per_second
                ):
                    cut_off = 408
                    raise _UploadTooSlow
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            # Once the body is cut off, the app's own response (a parse
            # error) is replaced by the 413 or 408 below.
            if cut_off is not None:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            if cut_off is None:
                raise
        if cut_off is not None and not started:
            if cut_off == 413:
                await _send_too_large(send, gate)
            else:
                await _send_plain(
                    send, 408, b"Upload stalled or too slow; it was stopped. Try again.", [_CONNECTION_CLOSE]
                )


def _from_another_address(headers: Headers) -> bool:
    """Whether a browser sent this from a page at another host or port.

    The proof is a cookie, and cookies are shared by every port of a host, so
    here the port counts too.  ``Sec-Fetch-Site`` decides when present; a browser
    leaves it out on plain http, and then ``Origin`` must match ``Host`` or the
    first ``X-Forwarded-Host``.  A script sends neither header and passes.
    """
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site.strip().lower() not in ("same-origin", "none")
    origin = headers.get("origin")
    if origin is None:
        return False
    try:
        parts = urlsplit(origin)
        default = 443 if parts.scheme == "https" else 80
        sender = (parts.hostname, parts.port or default)
        for name in ("host", "x-forwarded-host"):
            here = urlsplit("//" + headers.get(name, "").split(",")[0].strip())
            if here.hostname and (here.hostname, here.port or default) == sender:
                return False
    except ValueError:  # not a valid address
        return True
    return True


def _content_length(scope: Scope) -> int | None:
    for key, value in scope.get("headers", []):
        if key.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _send_too_large(send: Send, gate: RestoreGate) -> None:
    limit_mb = (gate.max_body_bytes - _MULTIPART_OVERHEAD_BYTES) // (1024 * 1024)
    # The rest of the body is not read, so close the connection.
    await _send_plain(send, 413, f"Upload too large. Maximum is {limit_mb} MB.".encode(), [_CONNECTION_CLOSE])


async def _send_plain(send: Send, status: int, body: bytes, extra: list[tuple[bytes, bytes]] | None = None) -> None:
    headers = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        *(extra or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
