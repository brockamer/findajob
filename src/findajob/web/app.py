"""FastAPI app factory for the materials viewer."""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from collections.abc import AsyncIterator, Generator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from findajob import prep_queue_worker
from findajob.audit import log_event
from findajob.db import connect
from findajob.paths import IMAGE_ROOT
from findajob.prep.briefing import briefing_age_days
from findajob.urlcheck import is_http_url
from findajob.version import findajob_version
from findajob.web.auth import install_basic_auth
from findajob.web.constants import FOLDER_STAGES
from findajob.web.helpers import (
    applied_age_bucket,
    filter_qs_with,
    remote_cell_class,
    stage_row_class,
)
from findajob.web.live_zone import LiveZone
from findajob.web.log_redaction import install_access_log_redaction, redact_link_path
from findajob.web.middleware import (
    CrossSiteRequestMiddleware,
    DisconnectStateMiddleware,
    LiveZoneMiddleware,
    RestoreGate,
    RestoreGateMiddleware,
    SecurityHeadersMiddleware,
)
from findajob.web.nav import NAV_ITEMS, SETUP_ITEMS, active_href
from findajob.web.onboarding_guard import onboarding_complete
from findajob.web.restore import MAX_UPLOAD_BYTES
from findajob.web.routes import materials as _materials_routes
from findajob.web.routes import router as _aggregated_router
from findajob.web.switch_over import MovedToNewPage, NeedsFullPage


def create_app(
    *,
    companies_root: Path,
    db_path: Path,
    base_root: Path | None = None,
    image_root: Path | None = None,
) -> FastAPI:
    app = FastAPI(title="findajob materials viewer", docs_url=None, redoc_url=None)

    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    templates.env.globals["folder_stages"] = set(FOLDER_STAGES)
    templates.env.globals["applied_age_bucket"] = applied_age_bucket
    templates.env.globals["remote_cell_class"] = remote_cell_class
    templates.env.globals["stage_row_class"] = stage_row_class
    templates.env.globals["filter_qs_with"] = filter_qs_with
    templates.env.globals["briefing_age_days"] = briefing_age_days
    templates.env.globals["is_http_url"] = is_http_url
    # The top bar, one list for both layouts (#1406).
    templates.env.globals["nav_items"] = NAV_ITEMS
    templates.env.globals["setup_items"] = SETUP_ITEMS
    templates.env.globals["active_nav_href"] = active_href
    # The version line: the About page and the classic layout's footer (#1061). Read once: it is fixed
    # for the process.
    # It reads the image's CHANGELOG.md at findajob.paths.IMAGE_ROOT; the image_root
    # argument is a test hook for docs and script paths and does not apply here.
    templates.env.globals["app_version"] = findajob_version()

    def _reject_reason_options() -> tuple[str, ...]:
        from findajob.config_loader import load_reject_reasons
        from findajob.web.reject_reason_order import order_reject_reasons, reject_reason_counts

        reasons, _title_signal = load_reject_reasons()
        # Most-used fit reasons first, bookkeeping reasons last (#1220).
        return order_reject_reasons(reasons, reject_reason_counts(db_path))

    templates.env.globals["reject_reason_options"] = _reject_reason_options

    # Nav chip — current calendar-month spend with ceiling-awareness (#671).
    # Returns a dict so the template can render 3 states: normal / warn / crossed.
    # When ceiling is None ("no_ceiling") the chip renders identically to the old
    # single-state slate chip — no visible change for operators who haven't set one.
    def spend_chip_context_for_template() -> dict:
        try:
            conn = connect(db_path, timeout=5)
            conn.row_factory = sqlite3.Row
        except sqlite3.Error:
            return {"spent": 0.0, "ceiling": None, "ratio": 0.0, "state": "no_ceiling"}
        try:
            from findajob.config_loader import load_spend_ceiling
            from findajob.cost_rollups import spend_this_month
            from findajob.timeutil import local_tz

            spent = spend_this_month(conn, tz=local_tz())
            ceiling = load_spend_ceiling()
        except sqlite3.Error:
            return {"spent": 0.0, "ceiling": None, "ratio": 0.0, "state": "no_ceiling"}
        finally:
            conn.close()

        if ceiling is None:
            return {"spent": spent, "ceiling": None, "ratio": 0.0, "state": "no_ceiling"}

        ratio = spent / ceiling if ceiling > 0 else 0.0
        if ratio >= 1.0:
            state = "crossed"
        elif ratio >= 0.9:
            state = "warn"
        else:
            state = "normal"
        return {"spent": spent, "ceiling": ceiling, "ratio": ratio, "state": state}

    templates.env.globals["spend_chip_context_for_template"] = spend_chip_context_for_template

    # Nav chip — OpenRouter remaining credit (#665). Sibling to the spend chip;
    # answers "when will I run out of credit?" rather than "am I spending too
    # fast." Failure-open: helper returns None on any error → template hides.
    # Deferred-import wrapper (mirroring the spend-chip pattern above) so tests
    # can patch openrouter_credits.credit_remaining at module level and have
    # the change visible to the template.
    def openrouter_credit_remaining_for_template():
        from findajob.openrouter_credits import credit_remaining

        return credit_remaining()

    templates.env.globals["openrouter_credit_remaining"] = openrouter_credit_remaining_for_template

    # Banner — the free daily limit has paused work (#1355). Returns the cap
    # sentence while free mode is on AND a pause is in force, else None. With free
    # mode off the pause came from an operator's own :free override, which the
    # banner's button cannot remove, so its promise would be false. Deferred import (as the
    # chips above) so tests can patch findajob.llm.free_mode at module level.
    # It reads the pause under app.state.base_root, the base /settings/free-mode/off
    # clears. message_for's tz=None reads the stack's TZ, so the resume time is local.
    def free_mode_banner_for_template() -> str | None:
        from findajob.llm import free_mode
        from findajob.llm.model_resolver import free_mode_enabled

        try:
            if not free_mode_enabled(Path(app.state.base_root) / "config"):
                return None
            pause = free_mode.active_pause(base=app.state.base_root)
            return free_mode.message_for(pause) if pause is not None else None
        except Exception as exc:  # a banner must never fail the page
            log_event("free_mode_banner_failed", error=type(exc).__name__)
            return None

    templates.env.globals["free_mode_banner"] = free_mode_banner_for_template
    templates.env.globals["onboarding_complete"] = onboarding_complete

    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Browsers default-request /favicon.ico at the document root regardless
    # of <link rel="icon">, producing a 404 on every page load (#138). Serve
    # the existing SVG from that path; modern browsers accept SVG in the
    # .ico slot.
    favicon_path = static_dir / "favicon.svg"

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(favicon_path, media_type="image/svg+xml")

    # #628: surface route-raised HTTPException(>=500) in pipeline.jsonl.
    # Without this, uvicorn's access log shows only "500 Internal Server
    # Error" and the detail string is buried in the response body.
    @app.exception_handler(HTTPException)
    async def _log_5xx_then_default(request: Request, exc: HTTPException) -> Response:
        if exc.status_code >= 500:
            log_event(
                "http_5xx",
                path=redact_link_path(request.url.path),
                status=exc.status_code,
                detail=str(exc.detail),
            )
        return await http_exception_handler(request, exc)

    # #1406: an old board or materials page answers a GET with a 302 to its new page (see switch_over).
    @app.exception_handler(MovedToNewPage)
    async def _moved_to_new_page(request: Request, exc: MovedToNewPage) -> Response:
        return RedirectResponse(exc.location, status_code=302)

    # #1406: a boosted click from a classic page into a redesigned page reloads it in full: htmx follows
    # HX-Redirect with a plain page load, so the new page keeps its own head.
    @app.exception_handler(NeedsFullPage)
    async def _needs_full_page(request: Request, exc: NeedsFullPage) -> Response:
        return Response(status_code=200, headers={"HX-Redirect": exc.location, "Cache-Control": "no-store"})

    app.state.companies_root = companies_root
    app.state.db_path = db_path
    app.state.base_root = base_root if base_root is not None else Path(os.environ.get("JSP_BASE", "/app"))
    # image_root resolves code-bound paths (scripts/, docs/, src/) — never the
    # volume root. On Fly, base_root=/app/state but image_root=/app. See #771.
    app.state.image_root = image_root if image_root is not None else Path(IMAGE_ROOT)
    app.state.templates = templates

    # Schema migrations run from scripts/init_db.py at container start
    # (ops/entrypoint.sh) via findajob.db.migrate.apply_pending. By the
    # time create_app runs the DB is already at the head migration
    # version, so app.py does no schema work — single migration entry
    # point per M5.

    def get_db() -> Generator[sqlite3.Connection, None, None]:
        # check_same_thread=False is required because BaseHTTPMiddleware (used by
        # findajob.web.auth) wraps the inner app in a separate anyio task — so
        # FastAPI's Depends resolution and the route handler can land on
        # different threadpool workers under concurrent load. Per-request
        # connection + serialized SQLite mode = safe to disable the thread guard.
        # See #486.
        conn = connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    app.dependency_overrides.setdefault(_materials_routes.get_db, get_db)
    app.include_router(_aggregated_router)
    # In-app onboarding interview routes (#336 + #339): registered
    # unconditionally. The runtime gate is per-request via
    # ``_resolved_chat_key`` — the user must have collected their own
    # OpenRouter key at /onboarding/ Step 1 (#339). When no key is on
    # file the routes surface a 503 with a pointer back to /onboarding/.
    # The previous import-time gate (which 404'd on stacks with no
    # key) made self-deploy impossible.
    from findajob.web.routes import onboarding_interview

    app.include_router(onboarding_interview.router)
    # A time zone picked later applies without a restart (#1134). Innermost: only a request that passed
    # the sign-in, the cross-site check and the restore gate looks at the file.
    app.state.live_zone = LiveZone(app.state.base_root)
    app.add_middleware(LiveZoneMiddleware, zone=app.state.live_zone)
    # Restore gate (innermost of the four, around the time zone check): while an in-app restore swaps the
    # state directories, every request but /healthz gets 503, and the restore
    # upload's body is bounded before multipart parsing. Inside the auth gate
    # and the cross-site check, so an anonymous or cross-site request is
    # refused by those first.
    app.state.restore_gate = RestoreGate(max_upload_bytes=MAX_UPLOAD_BYTES)
    app.add_middleware(RestoreGateMiddleware, gate=app.state.restore_gate)
    # Cross-site request check sits INSIDE the auth gate (registered before
    # install_basic_auth, so auth wraps it): an anonymous probe still meets
    # the 401 challenge first, and a browser that replays Basic Auth on a
    # cross-site post is stopped here. Always on, regardless of auth state.
    app.add_middleware(CrossSiteRequestMiddleware)
    # The setup-link token is a credential: keep it out of uvicorn's access line (#1077).
    install_access_log_redaction()
    install_basic_auth(app, base_root=app.state.base_root)
    # Content-Security-Policy on every response, including the auth gate's
    # 401 challenge: registered after install_basic_auth so it wraps the gate,
    # and before DisconnectStateMiddleware so #743's outermost position holds.
    app.add_middleware(SecurityHeadersMiddleware)
    # #743: register AFTER install_basic_auth so it lands outermost in the
    # middleware stack, ensuring every http.disconnect is recorded into
    # scope before any inner consumer (e.g. Starlette's listen_for_disconnect)
    # gets a chance to consume it.
    app.add_middleware(DisconnectStateMiddleware)
    return app


def _log_to_stdout() -> None:
    """Send ``findajob`` INFO+ log lines to stdout, where ``docker logs`` sees them.

    uvicorn's ``--log-level`` configures only uvicorn's own loggers, so without
    this the auth status and the one-time ``FINDAJOB_SETUP_TOKEN`` line were
    dropped (#1049). Does nothing when logging is already configured — by an
    operator's ``--log-config`` or by an earlier call in this process.
    """
    pkg_logger = logging.getLogger("findajob")
    if pkg_logger.handlers or logging.getLogger().handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
    pkg_logger.addHandler(handler)
    pkg_logger.setLevel(logging.INFO)


def default_app() -> FastAPI:
    """Factory used by uvicorn at container start.

    Reads COMPANIES_ROOT and DB_PATH from env. Defaults are derived from
    JSP_BASE so single-volume deploys (Fly, k8s) with JSP_BASE=/app/state
    resolve to /app/state/companies and /app/state/data/pipeline.db
    without needing per-stack env overrides.
    """
    _log_to_stdout()
    jsp_base = os.environ.get("JSP_BASE", "/app")
    companies_root = Path(os.environ.get("COMPANIES_ROOT", f"{jsp_base}/companies"))
    db_path = Path(os.environ.get("DB_PATH", f"{jsp_base}/data/pipeline.db"))
    base_root = Path(jsp_base)
    app = create_app(companies_root=companies_root, db_path=db_path, base_root=base_root)
    _run_prep_queue(app, db_path, base_root)
    return app


def _run_prep_queue(app: FastAPI, db_path: Path, base_root: Path) -> None:
    """Start the prep queue's worker for ``app``, and stop it when ``app`` shuts down (#1523).

    Only :func:`default_app` calls this, so an app built with ``create_app`` starts no paid work.
    """
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(running: Any) -> AsyncIterator[Any]:
        try:
            async with inner(running) as state:
                yield state
        finally:
            # ``stop`` waits for a pass that is under way, so it must not block the event loop.
            await run_in_threadpool(prep_queue_worker.stop)

    app.router.lifespan_context = lifespan
    prep_queue_worker.start(db_path, base_root)
