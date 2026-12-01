"""The All jobs chips: one stored condition per chip, and the counts behind them (#1403, D1).

``VIEWS`` is an ordered tuple of :class:`View`. Each view has a stable ``id`` (the URL contract,
``/jobs/?view=<id>``; see :func:`view_url`), a ``label`` and a ``where(kept)`` that returns a SQL
condition on ``jobs`` and its bound params. ``kept`` is
``new_matches.kept_briefing_fingerprints(db)``: the scored jobs that keep a briefing.

The rules (D1):

- Every condition also carries the duplicate rule: a row with ``dupe_of`` set is in no chip and
  is not counted in ``all``.
- The status chips (every view but ``all``) are mutually exclusive by construction. A job is in
  at most one, so the first-match ``CASE`` used by :func:`counts` equals each chip's own WHERE.
- ``new`` and ``check`` are decide's two groups, built from the same ``new_matches`` pieces
  (``DASHBOARD_BASE_WHERE``, ``REVIEW_BASE_WHERE``, the kept briefings). ``new_matches`` is the
  shared rule: change membership there, not here.
- ``applied`` holds ``applied`` and ``response_received`` only. Interviewing and Offer are their
  own chips.
- A set-aside job (triage closed it itself), a job not yet judged (``discovered``, ``enriched``),
  and a 7+ match hidden by the sibling rule or by a running prep task are in no status chip.
  They appear in ``all`` only.

The view ids are frozen: renaming one breaks saved links and #1404.

The list state (D2, D6): :class:`ListState` is the URL's params as a frozen value, ``parse`` and
``url`` are inverse (``url`` is canonical: fixed order, names only when set). :func:`list_query`
runs one chip's condition plus the search and filters; :func:`counts` takes the same state but not
its view, so the chips show where the matches are. Every user value is a bound parameter.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from urllib.parse import quote

from findajob.actions import DASHBOARD_SCORE_MIN
from findajob.web.filters.query import build_filter_clauses
from findajob.web.filters.registry import ALL_JOBS_FILTERS, APPLIED_AT_SQL
from findajob.web.filters.url import ParsedFilters, parse_filter_params
from findajob.web.job_actions import SET_ASIDE_SQL
from findajob.web.new_matches import (
    MATCH_WHERE,
    NOT_DUPLICATE_SQL,
    REVIEW_BASE_WHERE,
    kept_briefing_fingerprints,
)

Where = tuple[str, tuple[object, ...]]

_DUPE_SQL = NOT_DUPLICATE_SQL


@dataclass(frozen=True)
class View:
    """One chip: a stable id, its label and the condition behind it."""

    id: str
    label: str
    where: Callable[[frozenset[str]], Where]


def _in_kept(kept: frozenset[str], *, negate: bool) -> Where:
    """``fingerprint [NOT] IN (kept)``. An empty set renders as a constant, never ``IN ()``."""
    if not kept:
        return ("1" if negate else "0"), ()
    marks = ", ".join("?" for _ in kept)
    return f"jobs.fingerprint {'NOT ' if negate else ''}IN ({marks})", tuple(sorted(kept))


def _with_dupe_rule(sql: str, params: tuple[object, ...] = ()) -> Where:
    return f"({sql}) AND {_DUPE_SQL}", params


def _stage(*stages: str) -> Callable[[frozenset[str]], Where]:
    names = ", ".join(f"'{s}'" for s in stages)
    cond = f"jobs.stage IN ({names})" if len(stages) > 1 else f"jobs.stage = '{stages[0]}'"
    return lambda kept: _with_dupe_rule(cond)


def _all(kept: frozenset[str]) -> Where:
    return _DUPE_SQL, ()


def _new(kept: frozenset[str]) -> Where:
    """Decide's match group: ``MATCH_WHERE`` (it carries the duplicate rule) minus the kept briefings."""
    not_kept, kept_params = _in_kept(kept, negate=True)
    return f"{MATCH_WHERE} AND {not_kept}", (DASHBOARD_SCORE_MIN, *kept_params)


def _ready(kept: frozenset[str]) -> Where:
    is_kept, kept_params = _in_kept(kept, negate=False)
    sql = f"jobs.stage IN ('briefing_ready','materials_drafted') OR (jobs.stage = 'scored' AND {is_kept})"
    return _with_dupe_rule(sql, kept_params)


def _check(kept: frozenset[str]) -> Where:
    return _with_dupe_rule(REVIEW_BASE_WHERE)


def _you_passed(kept: frozenset[str]) -> Where:
    return _with_dupe_rule(f"jobs.stage = 'rejected' AND NOT {SET_ASIDE_SQL}")


def _fair(kept: frozenset[str]) -> Where:
    not_kept, kept_params = _in_kept(kept, negate=True)
    sql = f"jobs.stage = 'scored' AND jobs.relevance_score BETWEEN 5 AND 6 AND {not_kept}"
    return _with_dupe_rule(sql, kept_params)


def _weak(kept: frozenset[str]) -> Where:
    not_kept, kept_params = _in_kept(kept, negate=True)
    sql = f"jobs.stage = 'scored' AND (jobs.relevance_score < 5 OR jobs.relevance_score IS NULL) AND {not_kept}"
    return _with_dupe_rule(sql, kept_params)


VIEWS: tuple[View, ...] = (
    View("all", "All", _all),
    View("new", "New", _new),
    View("ready", "Ready for you", _ready),
    View("researching", "Researching", _stage("prep_in_progress")),
    View("applied", "Applied", _stage("applied", "response_received")),
    View("interviewing", "Interviewing", _stage("interview")),
    View("offer", "Offer", _stage("offer")),
    View("later", "Later", _stage("waitlisted")),
    View("backup", "Backup", _stage("withdrawn_fallback")),
    View("check", "Check this one", _check),
    View("you-passed", "You passed", _you_passed),
    View("they-passed", "They passed", _stage("not_selected")),
    View("withdrew", "Withdrew", _stage("withdrawn")),
    View("fair", "Fair matches", _fair),
    View("weak", "Weak matches", _weak),
)

_IDS = frozenset(v.id for v in VIEWS)


def view_url(view_id: str) -> str:
    """The stable link to one chip. Raises ``KeyError`` on an unknown id."""
    if view_id not in _IDS:
        raise KeyError(view_id)
    return f"/jobs/?view={view_id}"


DEFAULT_VIEW = "all"

PAGE_SIZE = 50
Q_MAX = 200

# The "Show on each row" names (D5), in the order the extras render.
SHOW_CHOICES = ("place", "pay", "people", "found", "history", "notes")


@dataclass(frozen=True)
class Sort:
    """One sort: its key, its label (D2) and its ORDER BY. Every one ends on ``jobs.id``, so it is total."""

    id: str
    label: str
    order_by: str


SORTS: dict[str, Sort] = {
    s.id: s
    for s in (
        Sort(
            "best",
            "Best match first",
            "jobs.relevance_score IS NULL, jobs.relevance_score DESC, datetime(jobs.created_at) DESC, jobs.id DESC",
        ),
        Sort("found", "Newest found first", "datetime(jobs.created_at) DESC, jobs.id DESC"),
        Sort(
            "company", "Company A to Z", "LOWER(TRIM(jobs.company)) ASC, datetime(jobs.created_at) DESC, jobs.id DESC"
        ),
        Sort(
            "changed",
            "Recently changed",
            "COALESCE(datetime(jobs.stage_updated), datetime(jobs.created_at)) DESC, jobs.id DESC",
        ),
        Sort("applied", "Newest applied first", "applied_at IS NULL, applied_at DESC, jobs.id DESC"),
    )
}

# D2: the sort a chip uses when the URL names none.
_DEFAULT_SORT: dict[str, str] = {
    **dict.fromkeys(("new", "fair", "weak"), "best"),
    **dict.fromkeys(("check", "all"), "found"),
    **dict.fromkeys(("ready", "researching", "later", "backup", "you-passed", "they-passed", "withdrew"), "changed"),
    **dict.fromkeys(("applied", "interviewing", "offer"), "applied"),
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_KEYS = ("found_from", "found_to", "applied_from", "applied_to")
_ENUM_ORDER = {s.name: s.resolved_enum_values for s in ALL_JOBS_FILTERS if s.resolved_enum_values}
_BY_ID = {v.id: v for v in VIEWS}


def _valid_date(raw: str | None) -> str:
    """``raw`` when it is a real ``YYYY-MM-DD`` day, else ``""``."""
    value = (raw or "").strip()
    if not _DATE_RE.match(value):
        return ""
    try:
        date.fromisoformat(value)
    except ValueError:
        return ""
    return value


@dataclass(frozen=True)
class ListState:
    """The All jobs URL as a value (D2). ``show`` is ``None`` when the URL names none (the saved
    choice applies) and ``()`` when it names an empty one ("none"). ``sort`` is ``None`` for the
    view's default. ``rows`` is ``"compact"`` or ``""``.
    """

    view: str = DEFAULT_VIEW
    q: str = ""
    sort: str | None = None
    match: tuple[str, ...] = ()
    remote: tuple[str, ...] = ()
    found_from: str = ""
    found_to: str = ""
    applied_from: str = ""
    applied_to: str = ""
    people: bool = False
    docs: bool = False
    show: tuple[str, ...] | None = None
    rows: str = ""

    @classmethod
    def parse(cls, params: Mapping[str, str]) -> ListState:
        """Read a query string. Whatever is unknown or malformed is dropped, never an error."""
        view = params.get("view") or ""
        q = (params.get("q") or "").strip()
        sort = (params.get("sort") or "").strip()
        clean = {k: v for k, v in params.items() if k not in _DATE_KEYS}
        clean.update({k: d for k in _DATE_KEYS if (d := _valid_date(params.get(k)))})
        parsed = parse_filter_params(ALL_JOBS_FILTERS, clean)
        found_from, found_to = parsed.date_range.get("found", (None, None))
        applied_from, applied_to = parsed.date_range.get("applied", (None, None))
        raw_show = params.get("show")
        show: tuple[str, ...] | None = None
        if raw_show is not None:
            picked = {s.strip() for s in raw_show.split(",")}
            show = tuple(name for name in SHOW_CHOICES if name in picked)
        return cls(
            view=view if view in _IDS else DEFAULT_VIEW,
            q=q if len(q) <= Q_MAX else "",
            sort=sort if sort in SORTS else None,
            match=_in_enum_order("match", parsed.enum.get("match", ())),
            remote=_in_enum_order("remote", parsed.enum.get("remote", ())),
            found_from=found_from or "",
            found_to=found_to or "",
            applied_from=applied_from or "",
            applied_to=applied_to or "",
            people=params.get("people") == "1",
            docs=params.get("docs") == "1",
            show=show,
            rows="compact" if params.get("rows") == "compact" else "",
        )

    @property
    def effective_sort(self) -> str:
        """The sort in use: the one the URL names, else the view's default (D2)."""
        return self.sort or _DEFAULT_SORT[self.view]

    def url(self) -> str:
        """The canonical link: ``view`` always, then each set param in a fixed order."""
        pairs: list[tuple[str, str]] = [("view", self.view)]
        if self.q:
            pairs.append(("q", self.q))
        if self.sort:
            pairs.append(("sort", self.sort))
        if self.match:
            pairs.append(("match", ",".join(self.match)))
        if self.remote:
            pairs.append(("remote", ",".join(self.remote)))
        pairs.extend((k, getattr(self, k)) for k in _DATE_KEYS if getattr(self, k))
        if self.people:
            pairs.append(("people", "1"))
        if self.docs:
            pairs.append(("docs", "1"))
        if self.show is not None:
            pairs.append(("show", ",".join(self.show)))
        if self.rows:
            pairs.append(("rows", self.rows))
        return "/jobs/?" + "&".join(f"{k}={quote(v, safe=',')}" for k, v in pairs)

    def filters(self) -> ParsedFilters:
        """The four framework filters as ``ParsedFilters``, for ``build_filter_clauses``."""
        enum = {k: v for k, v in (("match", self.match), ("remote", self.remote)) if v}
        ranges = {
            name: (d_from or None, d_to or None)
            for name, d_from, d_to in (
                ("found", self.found_from, self.found_to),
                ("applied", self.applied_from, self.applied_to),
            )
            if d_from or d_to
        }
        return ParsedFilters(enum=enum, date_range=ranges)


def _in_enum_order(name: str, picks: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(v for v in _ENUM_ORDER[name] if v in picks)


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _state_clauses(state: ListState) -> Where:
    """The search, the four framework filters, People and Documents, as `` AND ...`` and its params.

    Not the view: the list adds the chip's own condition, and the counts add every chip's.
    """
    sql, params = build_filter_clauses(ALL_JOBS_FILTERS, state.filters())
    out_params: list[object] = list(params)
    if state.q:
        pattern = f"%{_like_escape(state.q)}%"
        cols = ("title", "company", "location", "user_notes")
        sql += " AND (" + " OR ".join(f"LOWER(jobs.{c}) LIKE LOWER(?) ESCAPE '\\'" for c in cols) + ")"
        out_params.extend([pattern] * len(cols))
    if state.people:
        sql += " AND COALESCE(jobs.known_contacts, '') <> ''"
    if state.docs:
        sql += (
            " AND (COALESCE(jobs.prep_folder_path, '') <> '' OR COALESCE(jobs.speculative_briefing_folder, '') <> '')"
        )
    return sql, tuple(out_params)


# What a row needs, and not the posting itself (``raw_jd_text`` is large): ``jd_len`` is enough for
# ``check_reason``. ``applied_at`` and ``set_aside`` are computed per row.
_LIST_COLUMNS = (
    "jobs.id, jobs.fingerprint, jobs.title, jobs.company, jobs.location, jobs.remote_status, "
    "jobs.relevance_score, jobs.stage, jobs.stage_updated, jobs.created_at, jobs.synthetic, jobs.dupe_of, "
    "jobs.comp_estimate, jobs.known_contacts, jobs.user_notes, jobs.strengths_alignment, jobs.ai_notes, "
    "jobs.score_flag_reason, jobs.reject_reason, jobs.prep_folder_path, jobs.speculative_briefing_folder, "
    "length(jobs.raw_jd_text) AS jd_len"
)


def list_query(
    db: sqlite3.Connection, state: ListState, kept: frozenset[str], offset: int
) -> tuple[list[sqlite3.Row], bool]:
    """One page of the chip's jobs, in the state's sort, and whether another page follows.

    Fetches ``PAGE_SIZE + 1`` rows: a 51st row means "Show more". ``offset`` is trusted: the route
    checks it.
    """
    view_sql, view_params = _BY_ID[state.view].where(kept)
    extra_sql, extra_params = _state_clauses(state)
    query = (
        f"SELECT {_LIST_COLUMNS}, {APPLIED_AT_SQL} AS applied_at, {SET_ASIDE_SQL} AS set_aside "
        f"FROM jobs WHERE ({view_sql}){extra_sql} "
        f"ORDER BY {SORTS[state.effective_sort].order_by} LIMIT ? OFFSET ?"
    )
    rows = db.execute(query, (*view_params, *extra_params, PAGE_SIZE + 1, offset)).fetchall()
    return rows[:PAGE_SIZE], len(rows) > PAGE_SIZE


def counts(db: sqlite3.Connection, state: ListState | None = None) -> dict[str, int]:
    """How many jobs each chip holds, in one query. Every id is present, 0 when empty.

    One first-match ``CASE`` over the status chips (``VIEWS[1:]``). They are exclusive, so the
    first match is the only match. ``all`` is the sum of every group, including the rows that
    match no chip. With a ``state``, only the jobs its search and filters keep are counted; its
    view is ignored, so each chip shows how many matches it holds.
    """
    kept = kept_briefing_fingerprints(db)
    whens: list[str] = []
    params: list[object] = []
    for view in VIEWS[1:]:
        sql, view_params = view.where(kept)
        whens.append(f"WHEN {sql} THEN '{view.id}'")
        params.extend(view_params)
    extra_sql, extra_params = _state_clauses(state) if state is not None else ("", ())
    params.extend(extra_params)
    query = (
        f"SELECT CASE {' '.join(whens)} ELSE 'other' END AS v, COUNT(*) "
        f"FROM jobs WHERE {_DUPE_SQL}{extra_sql} GROUP BY v"
    )
    result = {v.id: 0 for v in VIEWS}
    total = 0
    for group, n in db.execute(query, params).fetchall():
        total += n
        if group in result:
            result[group] = n
    result["all"] = total
    return result
