"""#985: /settings/feed-urls/ — verify configured ATS feeds are live.

Verify-only view (editing stays in the raw /config/ editor). GET lists the
operator's configured feeds; POST /verify probes them all via the shared
`findajob.fetchers.feed_probe` helper (#1023, also used by #984) and
HTMX-swaps in per-row live/dead/unreachable/unsupported badges with reasons.
Dead company boards (#1473): `findajob.fetchers.board_health` reads the logged
fetch outcomes; `findajob.fetchers.board_repair` looks up new addresses with its
own public GETs through `board_resolver` (never `probe_feed_urls`); the daily
health check reports to the operator. GET shows one plain line per down board
that has a stated company, is not repaired and is still listed
(`_down_companies`).

The shared helper couples parse + probe (every call hits the network), so the
pre-Verify GET listing does its own display-only split — it shows each raw feed
line with the inline ``# comment`` as a label where present. ATS classification,
company name, and status come from the probe on Verify, not from this listing.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from findajob.db import connect
from findajob.fetchers import board_health, dead_boards_store, feed_probe

router = APIRouter(prefix="/settings/feed-urls", tags=["settings"])


def _feed_lines(request: Request) -> tuple[list[str], bool]:
    """Read the operator's runtime feed_urls.txt via app.state.base_root.
    Returns (lines, file_present); ([], False) when the file is absent. A file that
    cannot be read (for example, permission denied) gives ([], True): the page still
    renders, with no rows and no down line."""
    base_root = Path(request.app.state.base_root)
    path = base_root / "config" / "feed_urls.txt"
    if not path.exists():
        return [], False
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines(), True
    except OSError:
        return [], True


def _display_rows(lines: list[str]) -> list[dict[str, str]]:
    """Pre-Verify display rows (no probing): skip blank/comment lines, surface
    the URL plus the inline ``# comment`` as a label where present. Pure display
    formatting — no ATS classification, no network."""
    rows: list[dict[str, str]] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        url_part, _, comment = line.partition("#")
        rows.append({"url": url_part.strip(), "label": comment.strip()})
    return rows


def _down_companies(request: Request, lines: list[str]) -> list[str]:
    """Companies of the boards that are down now (#1473): an unrepaired row with a stated
    company whose line is still listed and that a search found dead in the last two days (#1535),
    once each, in order. Empty on any database trouble, since the line is only a courtesy."""
    try:
        with closing(connect(request.app.state.db_path, ro=True, timeout=5)) as conn:
            rows = dead_boards_store.all_rows(conn)
    except sqlite3.Error:
        return []
    listed = board_health.listed_addresses(lines)
    names: list[str] = []
    for row in rows:
        if row.repaired_to is not None or row.address not in listed or not dead_boards_store.recently_confirmed(row):
            continue
        if row.company and row.company not in names:
            names.append(row.company)
    return names


@router.get("/", response_class=HTMLResponse)
def get_feed_urls_page(request: Request) -> HTMLResponse:
    lines, file_present = _feed_lines(request)
    rows = _display_rows(lines)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="settings/feed_urls.html",
        context={"rows": rows, "file_present": file_present, "down_companies": _down_companies(request, lines)},
    )


@router.post("/verify", response_class=HTMLResponse)
def post_verify_feed_urls(request: Request) -> HTMLResponse:
    lines, _ = _feed_lines(request)
    results = feed_probe.probe_feed_urls(lines)
    all_unreachable = bool(results) and all(r.status == "unreachable" for r in results)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="settings/_feed_urls_verify_result.html",
        context={"results": results, "all_unreachable": all_unreachable},
    )
