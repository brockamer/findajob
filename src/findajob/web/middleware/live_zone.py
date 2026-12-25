"""ASGI middleware that applies a changed ``data/timezone`` before the request is answered (#1134).

Every writer of the file is covered: setup, Settings and an edit by hand. The usual cost is one ``stat``. A
change is applied in a worker thread, because it starts a short program. ``/healthz`` is left alone.
"""

from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from findajob.web.live_zone import LiveZone


class LiveZoneMiddleware:
    def __init__(self, app: ASGIApp, zone: LiveZone) -> None:
        self.app = app
        self.zone = zone

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") != "/healthz" and self.zone.changed():
            await run_in_threadpool(self.zone.sync)
        await self.app(scope, receive, send)
