"""The shared rule for a dead or answering job board, and the map to its feed line (#1473).

Triage logs one fetch outcome per board to ``pipeline.jsonl``. This module is
the single place that reads those outcomes back, so the repair step (#1473)
and the health check can never disagree about which boards are dead:

* ``detect_dead_boards``: the boards the last search could not find (#983, #1458).
* ``run_outcomes``: ``(dead, answered)`` for one run. A board that answered
  anywhere in the run is not dead, whatever the order of the events.
* ``parse_feed_lines`` and ``first_lines``: map a ``BoardRef`` to the
  ``feed_urls.txt`` line that names it, with the adapters' first-occurrence-wins rule.

No-drift rule: the per-ATS URL patterns are the adapters' own ``_SLUG_RE``
class variables (as ``feed_probe`` reads them), never a copy. Only the URL
part of a line (the text before ``#``) is matched, as in ``feed_probe``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from findajob import audit, paths
from findajob.fetchers.adapters.ashby import AshbyAdapter
from findajob.fetchers.adapters.gem import GemAdapter
from findajob.fetchers.adapters.greenhouse import GreenhouseAdapter
from findajob.fetchers.adapters.lever import LeverAdapter
from findajob.fetchers.adapters.registry import active_sources_lock
from findajob.fetchers.adapters.workday_cxs import WorkdayCXSAdapter
from findajob.fetchers.feed_probe import is_plausible_company_name

_FETCH_SKIP_SUFFIX = "_fetch_skip"

_WORKDAY = "workday"
_WORKDAY_LIST_SKIP = "workday_cxs_list_skip"
_WORKDAY_LIST_ERROR = "workday_cxs_list_error"
_WORKDAY_INVALID_JSON = "workday_cxs_invalid_json"
_WORKDAY_FETCH = "workday_cxs_fetch"
_WORKDAY_FAILED_EVENTS = frozenset({_WORKDAY_LIST_SKIP, _WORKDAY_LIST_ERROR, _WORKDAY_INVALID_JSON})
_GEM_BOARD_NOT_FOUND = "gem_board_not_found"
# Workday answers 404 for a missing site, and 422 for a missing tenant or a
# real tenant on the wrong ``wdN`` pod. Both mean the configured URL is dead.
_WORKDAY_DEAD_STATUSES = frozenset({404, 422})

# (kind, pattern) for the boards whose slug is group 1, in the order the probe tries them.
_SLUG_KINDS = (
    ("greenhouse", GreenhouseAdapter._SLUG_RE),
    ("lever", LeverAdapter._SLUG_RE),
    ("ashby", AshbyAdapter._SLUG_RE),
    ("gem", GemAdapter._SLUG_RE),
)
_WORKDAY_RE = WorkdayCXSAdapter._SLUG_RE
# The ``<kind>_fetch`` events that mean "this board answered".
_ANSWER_KINDS = frozenset(kind for kind, _ in _SLUG_KINDS)


@dataclass(frozen=True, order=True)
class BoardRef:
    """One job board. ``kind`` is the event prefix, or ``workday`` (then ``slug`` is the tenant)."""

    kind: str
    slug: str
    site: str | None = None

    @property
    def label(self) -> str:
        if self.site is not None:
            return f"{self.kind}/{self.slug}/{self.site}"
        return f"{self.kind}/{self.slug}"


@dataclass(frozen=True)
class FeedLine:
    """One ``feed_urls.txt`` line that names a board."""

    index: int
    address: str
    comment: str | None
    company: str | None
    board: BoardRef


def feed_urls_path(base: Path | None = None) -> Path:
    """``<base or paths.BASE>/config/feed_urls.txt``, with ``BASE`` read at call time."""
    return Path(base if base is not None else paths.BASE) / "config" / "feed_urls.txt"


@contextmanager
def feed_urls_lock(path: Path | None = None) -> Iterator[None]:
    """Exclusive lock for a read-modify-write of ``feed_urls.txt`` (``config/.feed_urls.txt.lock``).

    Hold it only around the re-read and the write, never across a network call.
    """
    with active_sources_lock(path or feed_urls_path()):
        yield


def stated_company(comment: str | None) -> str | None:
    """The stripped comment when it is non-empty and reads as a company name, else ``None``."""
    if comment is None:
        return None
    text = comment.strip()
    if not text:
        return None
    return text if is_plausible_company_name(text) else None


def _split_line(raw: str) -> tuple[str, str | None] | None:
    """``(url_part, comment)`` of a line, or ``None`` for a blank or comment-only line."""
    text = raw.strip()
    url_part, sep, comment = text.partition("#")
    url_part = url_part.strip()
    if not url_part:
        return None
    return url_part, (comment.strip() or None) if sep else None


def _board_for(url_part: str) -> BoardRef | None:
    for kind, pattern in _SLUG_KINDS:
        m = pattern.search(url_part)
        if m:
            return BoardRef(kind, m.group(1))
    m = _WORKDAY_RE.search(url_part)
    if m:
        return BoardRef(_WORKDAY, m.group(1), m.group(3))
    return None


def parse_feed_lines(lines: list[str]) -> list[FeedLine]:
    """Every line that names a supported board, in file order, with its index in ``lines``."""
    found: list[FeedLine] = []
    for index, raw in enumerate(lines):
        split = _split_line(raw)
        if split is None:
            continue
        url_part, comment = split
        board = _board_for(url_part)
        if board is None:
            continue
        found.append(FeedLine(index, url_part, comment, stated_company(comment), board))
    return found


def first_lines(feed_lines: list[FeedLine]) -> dict[BoardRef, FeedLine]:
    """The first line per board, as the adapters' first-occurrence-wins rule reads them."""
    first: dict[BoardRef, FeedLine] = {}
    for fl in feed_lines:
        first.setdefault(fl.board, fl)
    return first


def listed_addresses(lines: list[str]) -> set[str]:
    """The URL part of every line that is neither blank nor a ``#`` comment."""
    out: set[str] = set()
    for raw in lines:
        split = _split_line(raw)
        if split is not None:
            out.add(split[0])
    return out


def detect_dead_boards(events: list[dict]) -> list[BoardRef]:
    """Return the sorted, deduped job boards the last search could not find.

    Three kinds of event name a dead board (#983, #1458):

    - ``<ats>_fetch_skip`` with ``slug`` and a literal ``status == 404``, from
      the direct-fetcher adapters (Greenhouse / Lever / Ashby). The ATS name is
      the event-name prefix, so a future direct fetcher emitting the same shape
      is covered without a code edit. API sources (remote_ok / remotive /
      jobicy / himalayas / algora) emit ``*_fetch_skip`` *without* a ``slug``
      and are excluded by construction.
    - ``workday_cxs_list_skip`` with a non-empty string ``tenant`` and ``site``
      and status 404 or 422 (a gone site, a gone tenant, or a tenant that
      moved pods), reported as ``BoardRef("workday", tenant, site)``. A 429 or
      5xx is transient and ignored.
    - ``gem_board_not_found`` with a non-empty string ``slug``. Gem answers
      HTTP 200 for a missing board, so the adapter writes this event itself.
      ``gem_graphql_skip`` is never counted: it describes Gem's shared
      endpoint, not one board.

    A live board that returns 200 with zero postings is never reported. A
    single stale board is invisible to the source-level dead-feed check
    (#637), because its source keeps returning jobs from the other boards.
    Lever's ``status='unexpected_format'`` is a parse failure, not a dead
    board. Deduped so a board failing across several runs in the window
    counts once.
    """
    dead: set[BoardRef] = set()
    for e in events:
        name = e.get("event")
        # Type-guard: a corrupt jsonl line with a non-string ``event`` must not
        # raise: the health check has no try/except around this, so a crash
        # here would sink the entire daily health report.
        if not isinstance(name, str):
            continue
        if name == _WORKDAY_LIST_SKIP:
            tenant = e.get("tenant")
            site = e.get("site")
            status = e.get("status")
            if (
                isinstance(tenant, str)
                and tenant
                and isinstance(site, str)
                and site
                and isinstance(status, int)
                and status in _WORKDAY_DEAD_STATUSES
            ):
                dead.add(BoardRef(_WORKDAY, tenant, site))
            continue
        if name == _GEM_BOARD_NOT_FOUND:
            slug = e.get("slug")
            if isinstance(slug, str) and slug:
                dead.add(BoardRef("gem", slug))
            continue
        if not name.endswith(_FETCH_SKIP_SUFFIX):
            continue
        if e.get("status") != 404:
            continue
        slug = e.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        ats = name[: -len(_FETCH_SKIP_SUFFIX)]
        if not ats:
            continue
        dead.add(BoardRef(ats, slug))
    # ``site`` is None for a generic ``<ats>_fetch_skip``, so sort on "" for it: a corrupt
    # line must never make the comparison raise.
    return sorted(dead, key=lambda b: (b.kind, b.slug, b.site or ""))


def _answered_boards(events: list[dict]) -> set[BoardRef]:
    """Boards that answered at least once in ``events``.

    ``<k>_fetch`` with a string slug answers ``BoardRef(k, slug)``. Workday
    logs ``workday_cxs_fetch`` (count 0) right after a list skip in the same
    attempt, so a fetch counts as an answer only when it has postings or no
    failure was logged for that (tenant, site) since the last fetch.
    """
    answered: set[BoardRef] = set()
    failed: set[tuple[str, str]] = set()
    for e in events:
        name = e.get("event")
        if not isinstance(name, str):
            continue
        if name in _WORKDAY_FAILED_EVENTS or name == _WORKDAY_FETCH:
            tenant, site = e.get("tenant"), e.get("site")
            if not (isinstance(tenant, str) and tenant and isinstance(site, str) and site):
                continue
            key = (tenant, site)
            if name in _WORKDAY_FAILED_EVENTS:
                failed.add(key)
                continue
            count = e.get("count")
            has_rows = isinstance(count, int) and not isinstance(count, bool) and count > 0
            if has_rows or key not in failed:
                answered.add(BoardRef(_WORKDAY, tenant, site))
            failed.discard(key)
            continue
        kind = name[: -len("_fetch")] if name.endswith("_fetch") else None
        if kind in _ANSWER_KINDS:
            slug = e.get("slug")
            if isinstance(slug, str) and slug:
                answered.add(BoardRef(kind, slug))
    return answered


def run_outcomes(events: list[dict]) -> tuple[set[BoardRef], set[BoardRef]]:
    """``(dead, answered)`` for the events; ``dead`` already excludes anything answered.

    A board that answered anywhere in the run wins, whatever the order. A
    transient outcome (429, 5xx, ``*_fetch_error``, Lever ``unexpected_format``,
    ``gem_graphql_*``) is neither dead nor answered.
    """
    answered = _answered_boards(events)
    dead = set(detect_dead_boards(events)) - answered
    return dead, answered


def events_since(since: str, path: str | None = None) -> list[dict]:
    """Events in ``path`` (default ``audit.LOG_PATH``, read at call time) with ``ts >= since``.

    A missing file gives ``[]``; a line that is not valid JSON, or not an
    object, is skipped.
    """
    events: list[dict] = []
    try:
        with open(path or audit.LOG_PATH, errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(e, dict) and isinstance(e.get("ts"), str) and e["ts"] >= since:
                    events.append(e)
    except FileNotFoundError:
        pass
    return events
