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
  time; a second one gets ``409`` before any of its body is read.  These run
  ahead of multipart parsing, which is also ahead of the setup-token check.

The gate path writes nothing to ``logs/``: the restore is swapping it.
"""

from __future__ import annotations

import asyncio
import logging
import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

UPLOAD_PATH = "/onboarding/restore/upload"
_UNGATED_PATHS: frozenset[str] = frozenset({"/healthz"})
# Room for the multipart boundaries and the small form fields beside the file.
_MULTIPART_OVERHEAD_BYTES = 1024 * 1024
_RETRY_AFTER_SECONDS = 30
_DRAIN_POLL_SECONDS = 0.05


class RestoreGate:
    """Shared state between the middleware and the restore handler.

    Every field is read and written on the event loop only, so a check and the
    set that follows it, with no ``await`` between, cannot interleave.
    """

    def __init__(self, max_upload_bytes: int) -> None:
        self.max_body_bytes = max_upload_bytes + _MULTIPART_OVERHEAD_BYTES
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


class RestoreGateMiddleware:
    """Gate requests during a restore and bound the restore upload."""

    def __init__(self, app: ASGIApp, gate: RestoreGate) -> None:
        self.app = app
        self.gate = gate

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in _UNGATED_PATHS:
            await self.app(scope, receive, send)
            return

        gate = self.gate
        if gate.active:
            logger.warning("request refused during restore: %s %s", scope["method"], scope.get("path", ""))
            await _send_plain(
                send,
                503,
                b"A restore from backup is in progress. Try again in a minute.",
                [(b"retry-after", str(_RETRY_AFTER_SECONDS).encode("ascii"))],
            )
            return

        is_upload = scope["method"] == "POST" and scope.get("path") == UPLOAD_PATH
        if is_upload:
            declared = _content_length(scope)
            if declared is not None and declared > gate.max_body_bytes:
                await _send_too_large(send, gate)
                return
            if gate.upload_busy:
                await _send_plain(send, 409, b"A restore upload is already in progress.")
                return
            gate.upload_busy = True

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

    async def _bounded_upload(self, scope: Scope, receive: Receive, send: Send) -> None:
        gate = self.gate
        received = 0
        exceeded = False
        started = False

        async def counting_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > gate.max_body_bytes:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            # Once the body is over the limit, the app's own response (a
            # parse error) is replaced by the 413 below.
            if exceeded:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded and not started:
            await _send_too_large(send, gate)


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
    await _send_plain(send, 413, f"Upload too large. Maximum is {limit_mb} MB.".encode())


async def _send_plain(send: Send, status: int, body: bytes, extra: list[tuple[bytes, bytes]] | None = None) -> None:
    headers = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        *(extra or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
