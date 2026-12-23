"""JobSourceAdapter Protocol + result dataclasses (#408).

Every job-source adapter implements this Protocol. The framework is
source-agnostic by design — RapidAPI-flavored adapters (jobs-api14, and
jsearch until it was retired in #1095) shipped in #408; future direct adapters (Workday CXS #248,
Gem GraphQL #249) implement the same contract.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, Protocol, runtime_checkable

from findajob.urlcheck import is_http_url

LiveTestBucket = Literal[
    "success",  # all queries returned 200 + ≥1 row
    "mixed",  # some queries returned rows, some empty (no errors)
    "zero_rows",  # all queries returned 200 but 0 rows
    "auth",  # call 1 hit 401/403 — bad key or inactive subscription
    "rate_limit",  # call 1 succeeded, later call hit 429
    "server",  # 5xx response from the API
    "network",  # DNS/TCP/TLS failure or timeout
    "paused",  # the RapidAPI quota guard refused the test's request (#1094): ok, but the connection was not tested
]


@dataclass(frozen=True)
class QueryResult:
    """Per-query result from a live test.

    `count` is the number of jobs returned for `query`. `error` is None
    on success, or a short human-language string on per-query failure
    (rare — usually the whole live test fails together).
    """

    query: str
    count: int
    error: str | None = None


@dataclass(frozen=True)
class LiveTestResult:
    """Structured result of `JobSourceAdapter.live_test()`.

    The form renders different cards based on `bucket`. `ok` is True
    if the connection works (success / mixed / zero_rows) or the test was
    paused by the quota guard (paused: ok, but the connection was not tested);
    False if a failure prevented completion (auth / rate_limit / server / network).
    ``paused_until`` is the day searches open again, and is set only for bucket ``paused``.
    """

    ok: bool
    bucket: LiveTestBucket
    per_query: list[QueryResult] = field(default_factory=list)
    auth_error: str | None = None
    paused_until: date | None = None


@runtime_checkable
class JobSourceAdapter(Protocol):
    """Source-agnostic adapter contract.

    Adapters declare their identity (name, display_name, source_label)
    and required env vars as class attributes. Three methods drive
    runtime behavior: is_configured (env var presence check), fetch
    (production call, returns raw row dicts), live_test (onboarding-time
    connection check, returns structured LiveTestResult).
    """

    name: str
    display_name: str
    source_label: str
    required_env_vars: tuple[str, ...]

    def is_configured(self) -> bool: ...
    def fetch(self, queries: list[str]) -> list[dict]: ...
    def live_test(self, queries: list[str]) -> LiveTestResult: ...


@dataclass(frozen=True)
class BoardReport:
    """What one company board listed in one ``fetch()`` (#1485). A board that failed makes none."""

    board: str  # "<source_label>/<slug>"
    urls: frozenset[str]  # every posting address received, before any cap, filter or detail call
    complete: bool  # only a complete list can show that a posting is gone


@runtime_checkable
class BoardReporter(Protocol):
    """An adapter that also says what each company board listed.

    Separate from :class:`JobSourceAdapter`: a query-search source has no board list.
    ``board_reports`` holds the reports of the latest ``fetch()``.
    """

    board_reports: list[BoardReport]


def was_redirected(response: object) -> bool:
    """True unless the answer shows that it came without a redirect."""
    history = getattr(response, "history", None)
    return not (isinstance(history, list) and not history)


def build_board_report(board: str, urls: Sequence[object], *, whole: bool = True) -> BoardReport:
    """``urls`` holds one entry per posting received, blank or None when it had no address."""
    usable = [u for u in urls if isinstance(u, str) and is_http_url(u)]
    distinct = frozenset(usable)
    return BoardReport(board, distinct, whole and bool(distinct) and len(distinct) == len(urls))
