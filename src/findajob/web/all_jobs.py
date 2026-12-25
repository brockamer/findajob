"""The All jobs chips: one stored condition per chip, and the counts behind them (#1403, D1).

``VIEWS`` is an ordered tuple of :class:`View`. Each view has a stable ``id`` (the URL contract,
``/jobs/?view=<id>``; see :func:`view_url`), a ``label`` and a ``where(kept)`` that returns a SQL
condition on ``jobs`` and its bound params. ``kept`` is
``new_matches.kept_briefing_fingerprints(db)``: the scored jobs that keep a briefing.

The rules (D1):

- Every condition also carries the duplicate rule: a row with ``dupe_of`` set is in no chip and
  is not counted in ``all``. It carries the archived rule too (#1465): a job with ``archived_at``
  set keeps its stage but is in no chip but ``archived`` and is not counted in ``all``
  (``new_matches.NOT_ARCHIVED_SQL``). ``archived`` is the one chip that selects the flag; its
  count is outside ``all``.
- A job waiting in the prep queue (#1523, a ``prep_queue`` row) is in ``researching`` and in no
  other status chip.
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

The rows (D5): :func:`row_view` turns one ``list_query`` row into a :class:`RowView`, the words
the page shows (the status pill, the match mark, the two-line story and the chosen extras).
The row choices saved per chip (D4): :func:`load_display`, :func:`save_display` and
:func:`reset_display` keep one ``view_prefs`` row, ``tab='jobs'``, of ``<view>.show`` / ``<view>.rows`` pairs.
Stored timestamps are naive UTC. The date filters compare the UTC date, while a row's
"N days ago" counts in the stack's local zone (``job_story.days_ago``), so the two can disagree
for a few hours around midnight.
"""

from __future__ import annotations

import dataclasses
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal
from urllib.parse import parse_qsl, quote, urlencode

from findajob import places
from findajob.actions import CLOSED_JOBS_SQL, DASHBOARD_SCORE_MIN, OFFER_ACCEPTED_SQL
from findajob.audit import log_event
from findajob.background_tasks import running_prep_sql
from findajob.prep_queue import order_sql, queued_sql
from findajob.score_basis import is_lowered
from findajob.web import decide, job_actions, job_story, posting_state, queue_words, view_prefs
from findajob.web.filters.query import build_filter_clauses
from findajob.web.filters.registry import ALL_JOBS_FILTERS, APPLIED_AT_SQL
from findajob.web.filters.url import ParsedFilters, parse_filter_params
from findajob.web.job_actions import SET_ASIDE_SQL
from findajob.web.new_matches import (
    MATCH_WHERE,
    NOT_ARCHIVED_SQL,
    NOT_DUPLICATE_SQL,
    REVIEW_BASE_WHERE,
    kept_briefing_fingerprints,
)
from findajob.web.return_to import (
    DECIDE,
    FROM_ALL_JOBS,
    NEXT,
    NEXT_ORIGIN,
    Origin,
    job_page_url,
    parse_n,
    parse_skips,
)

Where = tuple[str, tuple[object, ...]]

# The stages that make a waitlisted job's company "busy": the Waitlist tab's blocking rule, and
# the Later row's "You have an application open at this company." The board query uses it too.
BLOCKING_APP_STAGES_SQL = "('applied','interview','offer','materials_drafted','prep_in_progress')"

_DUPE_SQL = NOT_DUPLICATE_SQL
_QUEUED_SQL = queued_sql("jobs.id")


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
    return f"({sql}) AND {_DUPE_SQL} AND {NOT_ARCHIVED_SQL} AND NOT {_QUEUED_SQL}", params


def _stage(*stages: str) -> Callable[[frozenset[str]], Where]:
    names = ", ".join(f"'{s}'" for s in stages)
    cond = f"jobs.stage IN ({names})" if len(stages) > 1 else f"jobs.stage = '{stages[0]}'"
    return lambda kept: _with_dupe_rule(cond)


def _researching(kept: frozenset[str]) -> Where:
    """Running research, and every job that waits for it (#1523). Not through ``_with_dupe_rule``,
    which leaves the queued jobs out."""
    return f"(jobs.stage = 'prep_in_progress' OR {_QUEUED_SQL}) AND {_DUPE_SQL} AND {NOT_ARCHIVED_SQL}", ()


def _archived(kept: frozenset[str]) -> Where:
    """The Archived chip: every archived job that is not a duplicate, whatever its stage (#1465)."""
    return f"{_DUPE_SQL} AND jobs.archived_at IS NOT NULL", ()


def _all(kept: frozenset[str]) -> Where:
    return f"{_DUPE_SQL} AND {NOT_ARCHIVED_SQL}", ()


def _new(kept: frozenset[str]) -> Where:
    """Decide's match group: ``MATCH_WHERE`` (it carries the duplicate rule) minus the kept briefings."""
    not_kept, kept_params = _in_kept(kept, negate=True)
    return f"{MATCH_WHERE} AND {not_kept}", (DASHBOARD_SCORE_MIN, *kept_params)


def _ready(kept: frozenset[str]) -> Where:
    sql = "jobs.stage IN ('briefing_ready','materials_drafted')"
    if not kept:
        # An OR branch that can never match still makes SQLite scan every job (#1593).
        return _with_dupe_rule(sql)
    is_kept, kept_params = _in_kept(kept, negate=False)
    # The + keeps SQLite off the stage index here: with three or more kept briefings it chose that
    # index and read every scored job, instead of looking the few fingerprints up (#1593).
    return _with_dupe_rule(f"{sql} OR (+jobs.stage = 'scored' AND {is_kept})", kept_params)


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
    View("researching", "Researching", _researching),
    View("applied", "Applied", _stage("applied", "response_received")),
    View("interviewing", "Interviewing", _stage("interview")),
    View("offer", "Offer", _stage("offer")),
    View("later", "Later", _stage("waitlisted")),
    View("backup", "Backup", _stage("withdrawn_fallback")),
    View("check", job_story.CHECK_LABEL, _check),
    View("you-passed", "You passed", _you_passed),
    View("they-passed", "They passed", _stage("not_selected")),
    View("withdrew", "Withdrew", _stage("withdrawn")),
    View("fair", "Fair matches", _fair),
    View("weak", "Weak matches", _weak),
    View("archived", job_story.ARCHIVED_LABEL, _archived),
)

_IDS = frozenset(v.id for v in VIEWS)
VIEW_IDS = _IDS  # the chip ids, public for the route that must refuse an unknown one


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
            "posted",
            "Newest posted first",
            "jobs.posted_at IS NULL, jobs.posted_at DESC, datetime(jobs.created_at) DESC, jobs.id DESC",
        ),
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
    **dict.fromkeys(("check", "all", "archived"), "found"),
    **dict.fromkeys(("ready", "researching", "later", "backup", "you-passed", "they-passed", "withdrew"), "changed"),
    **dict.fromkeys(("applied", "interviewing", "offer"), "applied"),
}

# Researching with no sort named: running, then in line, then held, and "changed" among the running.
# Not a ``SORTS`` entry, because every entry shows in the Sort menu.
_QUEUE_ORDER_BY = f"{order_sql('jobs.id')}, {SORTS['changed'].order_by}"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_KEYS = ("found_from", "found_to", "applied_from", "applied_to")
_ENUM_ORDER = {s.name: s.resolved_enum_values for s in ALL_JOBS_FILTERS if s.resolved_enum_values}
_BY_ID = {v.id: v for v in VIEWS}


def view_where(view_id: str, kept: frozenset[str]) -> Where:
    """One chip's stored condition and its params, for a caller that counts by the chip's rule (#1404).

    Raises ``KeyError`` on an unknown id.
    """
    return _BY_ID[view_id].where(kept)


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
    closed: bool = False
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
            closed=params.get("closed") == "1",
            show=show,
            rows="compact" if params.get("rows") == "compact" else "",
        )

    @property
    def effective_sort(self) -> str:
        """The sort in use: the one the URL names, else the view's default (D2). Researching with no
        sort named is the exception: it is in queue order (:attr:`queue_order`), not in this one."""
        return self.sort or _DEFAULT_SORT[self.view]

    @property
    def queue_order(self) -> bool:
        """True when the list is in queue order (#1523), so no sort in the menu is the one in use."""
        return self.sort is None and self.view == "researching"

    @property
    def order_by(self) -> str:
        return _QUEUE_ORDER_BY if self.queue_order else SORTS[self.effective_sort].order_by

    def pairs(self) -> list[tuple[str, str]]:
        """The params in canonical order: ``view`` always, then each set one. :meth:`url` joins them."""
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
        if self.closed:
            pairs.append(("closed", "1"))
        if self.show is not None:
            pairs.append(("show", ",".join(self.show)))
        if self.rows:
            pairs.append(("rows", self.rows))
        return pairs

    def url(self) -> str:
        """The canonical link: ``view`` always, then each set param in a fixed order."""
        return "/jobs/?" + "&".join(f"{k}={quote(v, safe=',')}" for k, v in self.pairs())

    def with_(self, **changes: object) -> ListState:
        """A copy with the named fields changed (the state is frozen)."""
        return dataclasses.replace(self, **changes)  # type: ignore[arg-type]

    def without(self, key: str, value: str | None = None) -> ListState:
        """A copy lacking one filter: ``key`` back to its empty value.

        For ``match`` and ``remote`` a ``value`` drops that one pick and keeps the others.
        """
        current = getattr(self, key)
        if value is not None and isinstance(current, tuple):
            return self.with_(**{key: tuple(v for v in current if v != value)})
        return self.with_(**{key: type(current)() if current is not None else None})

    def cleared(self) -> ListState:
        """The same view and row choices with the search and every filter removed (Clear all)."""
        return ListState(view=self.view, show=self.show, rows=self.rows)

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


def origin_from(params: Mapping[str, str]) -> Origin | None:
    """The list a job page was opened from (#1461): ``from=next``, ``from=jobs``, ``from=decide``, or ``None``.

    Only the exact names are read. For ``jobs`` the list's own state comes through ``ListState.parse``
    (its allow-list) and is rebuilt by ``pairs()``, so no raw request value is carried on. Anything else
    (absent, empty, a URL) is ``None``: the caller chooses the default.
    """
    name = params.get("from")
    if name == NEXT:
        return NEXT_ORIGIN
    if name == DECIDE:
        # The deck's place: ``n`` and each ``skip`` pass the deck's own checks, and nothing else is read.
        # ``collapse_params`` joins a repeated ``skip`` with commas, which no fingerprint contains.
        pairs: list[tuple[str, str]] = []
        if (n := parse_n(params.get("n"))) is not None:
            pairs.append(("n", str(n)))
        pairs.extend(("skip", s) for s in parse_skips(params.get("skip", "").split(",")))
        return Origin(DECIDE, tuple(pairs))
    if name == FROM_ALL_JOBS:
        return Origin(FROM_ALL_JOBS, tuple(ListState.parse(params).pairs()))
    return None


MATCH_LABELS = {"strong": "Strong match", "good": "Good match", "fair": "Fair match", "weak": "Weak match"}
# The "Show on each row" choices and their words in the sheet (D5), in the order the extras render.
SHOW_LABELS = {
    "place": "Location",
    "pay": "Pay",
    "people": "People you know",
    "found": "Found date",
    "history": "Applied here before",
    "notes": "Your notes",
}
REMOTE_CHOICES = tuple(_ENUM_ORDER["remote"])
_DATE_LABELS = (
    ("found_from", "Found from"),
    ("found_to", "Found until"),
    ("applied_from", "Applied from"),
    ("applied_to", "Applied until"),
)


def active_filters(state: ListState, *, today: date) -> list[tuple[str, ListState]]:
    """Each filter the state holds as ``(words, state without just that filter)`` (D2).

    The words are the chip's label; the state is where its ✕ link goes. A match or remote pick
    is its own chip, and removing it keeps the other picks. Sort, row choices and view stay.
    """
    out: list[tuple[str, ListState]] = []
    if state.q:
        out.append((f"Search: {state.q}", state.without("q")))
    out.extend((MATCH_LABELS[m], state.without("match", m)) for m in state.match)
    out.extend((r, state.without("remote", r)) for r in state.remote)
    for key, prefix in _DATE_LABELS:
        value = getattr(state, key)
        if value:
            day = job_story.format_day(date.fromisoformat(value), today=today)
            out.append((f"{prefix} {day}", state.without(key)))
    if state.people:
        out.append((decide.PEOPLE_YOU_KNOW, state.without("people")))
    if state.docs:
        out.append(("Has documents", state.without("docs")))
    if state.closed:
        out.append(("Posting closed", state.without("closed")))
    return out


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _state_clauses(state: ListState) -> Where:
    """The search, the four framework filters, People, Documents and Posting closed, as `` AND ...`` and its params.

    Not the view: the list adds the chip's own condition, and the counts add every chip's.
    """
    sql, params = build_filter_clauses(ALL_JOBS_FILTERS, state.filters())
    out_params: list[object] = list(params)
    if state.q:
        pattern = f"%{_like_escape(state.q)}%"
        cols = ("title", "company", "location", "other_locations", "user_notes")
        sql += " AND (" + " OR ".join(f"LOWER(jobs.{c}) LIKE LOWER(?) ESCAPE '\\'" for c in cols) + ")"
        out_params.extend([pattern] * len(cols))
    if state.people:
        sql += " AND COALESCE(jobs.known_contacts, '') <> ''"
    if state.docs:
        sql += (
            " AND (COALESCE(jobs.prep_folder_path, '') <> '' OR COALESCE(jobs.speculative_briefing_folder, '') <> '')"
        )
    if state.closed:
        sql += f" AND ({CLOSED_JOBS_SQL})"
    return sql, tuple(out_params)


# The posting's length as ``is_short_posting`` judges it: the trimmed text's length, or 0 for a
# fetch stand-in line (#1517). The stand-in test is ``classification.is_fetch_placeholder`` in SQL
# (SQLite has no regex): one of the two exact lines, or an ``[ERROR fetching JD:`` or
# ``[LinkedIn JD unavailable`` start with a closing ``]``. ``=`` and ``substr`` are case-sensitive,
# as the regex is. ``tests/test_all_jobs.py`` holds the two to the same answers. ``trim`` strips only
# ASCII whitespace where ``str.strip`` strips all of it; no fetcher pads a stand-in, so the two agree.
_TRIMMED_JD = "trim(jobs.raw_jd_text, ' ' || char(9, 10, 11, 12, 13))"
JD_LEN_SQL = (
    f"CASE WHEN {_TRIMMED_JD} IN ('[No description available]', '[No URL available]') "
    f"OR ((substr({_TRIMMED_JD}, 1, 19) = '[ERROR fetching JD:' "
    f"OR substr({_TRIMMED_JD}, 1, 24) = '[LinkedIn JD unavailable') "
    f"AND substr({_TRIMMED_JD}, -1) = ']') "
    f"THEN 0 ELSE length({_TRIMMED_JD}) END"
)

# What a row needs, and not the posting itself (``raw_jd_text`` is large): ``jd_len`` is enough for
# ``check_reason`` (D6).
# ``applied_at``, ``set_aside`` and ``blocked`` are computed per row, ``blocked`` only for a
# waitlisted one.
_LIST_COLUMNS = (
    "jobs.id, jobs.fingerprint, jobs.title, jobs.company, jobs.location, jobs.other_locations, "
    "jobs.remote_status, "
    "jobs.relevance_score, jobs.llm_relevance_score, jobs.scored_by, "
    "jobs.stage, jobs.stage_updated, jobs.created_at, jobs.posted_at, jobs.synthetic, jobs.dupe_of, "
    "jobs.comp_estimate, jobs.known_contacts, jobs.user_notes, jobs.strengths_alignment, jobs.ai_notes, "
    "jobs.score_flag_reason, jobs.reject_reason, jobs.prep_folder_path, jobs.speculative_briefing_folder, "
    f"{JD_LEN_SQL} AS jd_len"
)

_BLOCKED_SQL = (
    "CASE WHEN jobs.stage = 'waitlisted' THEN EXISTS (SELECT 1 FROM jobs j2 "
    "WHERE j2.company = jobs.company AND j2.fingerprint != jobs.fingerprint "
    f"AND j2.stage IN {BLOCKING_APP_STAGES_SQL}) ELSE 0 END"
)


def _match_group_sql(kept: frozenset[str]) -> Where:
    """A ``CASE`` naming the chip a row's pill follows: "archived", "new", "check" or "other".

    It is built from the New and Check chips' own conditions (``_new``, ``_check``), so the pill
    and the chip cannot disagree. An archived row is named first, so a ``manual_review`` row that is
    archived never reads "Check this one" or "New".
    """
    new_sql, new_params = _new(kept)
    check_sql, check_params = _check(kept)
    return (
        f"CASE WHEN jobs.archived_at IS NOT NULL THEN 'archived' "
        f"WHEN {new_sql} THEN 'new' WHEN {check_sql} THEN 'check' ELSE 'other' END"
    ), (
        *new_params,
        *check_params,
    )


def _row_select(kept: frozenset[str]) -> Where:
    """``SELECT ... FROM jobs`` with every column :func:`row_view` reads, and its params."""
    group_sql, group_params = _match_group_sql(kept)
    return (
        f"SELECT {_LIST_COLUMNS}, {APPLIED_AT_SQL} AS applied_at, {SET_ASIDE_SQL} AS set_aside, "
        f"{_BLOCKED_SQL} AS blocked, {OFFER_ACCEPTED_SQL} AS accepted, {group_sql} AS match_group, "
        "(SELECT pc.closed_at FROM posting_checks pc WHERE pc.job_id = jobs.id) AS posting_closed_at, "
        "(SELECT pc.posted_again_at FROM posting_checks pc WHERE pc.job_id = jobs.id) AS posting_posted_again_at, "
        f"(jobs.archived_at IS NOT NULL) AS is_archived, {running_prep_sql('jobs.id')} AS prep_running FROM jobs"
    ), group_params


def list_query(
    db: sqlite3.Connection, state: ListState, kept: frozenset[str], offset: int
) -> tuple[list[sqlite3.Row], bool]:
    """One page of the chip's jobs, in the state's sort, and whether another page follows.

    Fetches ``PAGE_SIZE + 1`` rows: a 51st row means "Show more". ``offset`` is trusted: the route
    checks it.
    """
    view_sql, view_params = _BY_ID[state.view].where(kept)
    extra_sql, extra_params = _state_clauses(state)
    select, select_params = _row_select(kept)
    query = f"{select} WHERE ({view_sql}){extra_sql} ORDER BY {state.order_by} LIMIT ? OFFSET ?"
    rows = db.execute(query, (*select_params, *view_params, *extra_params, PAGE_SIZE + 1, offset)).fetchall()
    return rows[:PAGE_SIZE], len(rows) > PAGE_SIZE


def rows_by_fingerprint(db: sqlite3.Connection, kept: frozenset[str], fps: Sequence[str]) -> list[sqlite3.Row]:
    """The same row as :func:`list_query` gives, for these jobs whatever chip they are in now (#1138)."""
    if not fps:
        return []
    select, params = _row_select(kept)
    marks = ", ".join("?" for _ in fps)
    return db.execute(f"{select} WHERE jobs.fingerprint IN ({marks})", (*params, *fps)).fetchall()


def view_fingerprints(
    db: sqlite3.Connection,
    state: ListState,
    kept: frozenset[str],
    *,
    limit: int,
    only: Sequence[str] | None = None,
) -> list[str]:
    """The fingerprints of the view's jobs, in the state's sort, with no paging, up to ``limit``.

    It uses the same condition, search, filters and sort as :func:`list_query`, so it equals the
    list the user pages through. It is the select-all and intersection source for ``POST
    /jobs/bulk``: the caller passes ``limit=BULK_CAP + 1`` to detect an over-cap view. With
    ``only``, it keeps only those fingerprints the view holds, in view order; ``only=[]`` returns
    ``[]`` with no query.
    """
    if only is not None and not only:
        return []
    view_sql, view_params = _BY_ID[state.view].where(kept)
    extra_sql, extra_params = _state_clauses(state)
    params: list[object] = [*view_params, *extra_params]
    only_sql = ""
    if only is not None:
        only_sql = f" AND jobs.fingerprint IN ({', '.join('?' for _ in only)})"
        params.extend(only)
    query = (
        f"SELECT jobs.fingerprint, {APPLIED_AT_SQL} AS applied_at "
        f"FROM jobs WHERE ({view_sql}){extra_sql}{only_sql} "
        f"ORDER BY {state.order_by} LIMIT ?"
    )
    params.append(limit)
    return [row[0] for row in db.execute(query, params).fetchall()]


def counts(
    db: sqlite3.Connection, state: ListState | None = None, kept: frozenset[str] | None = None
) -> dict[str, int]:
    """How many jobs each chip holds, in one query. Every id is present, 0 when empty.

    One first-match ``CASE`` over the status chips (``VIEWS[1:]``). They are exclusive, so the
    first match is the only match. ``all`` is the sum of every group but ``archived`` (#1465),
    including the rows that match no chip. With a ``state``, only the jobs its search and filters
    keep are counted; its view is ignored, so each chip shows how many matches it holds. A caller
    that already has ``kept`` (``new_matches.kept_briefing_fingerprints``) passes it, so the
    folders are read once.
    """
    if kept is None:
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
    result["all"] = total - result["archived"]
    return result


# ── Rows (D5) ─────────────────────────────────────────────────────────────────

# The stages where the match mark shows. It never shows on ``manual_review`` (a null score would
# read "Weak match"), nor on applied or closed rows.
_MARK_STAGES = frozenset({"scored", "waitlisted", "prep_in_progress", "briefing_ready", "materials_drafted"})
_FOUND_STAGES = frozenset({"discovered", "enriched", "scored", "manual_review"})
_APPLIED_STAGES = frozenset({"applied", "response_received", "interview", "offer"})
_STEP_WORDS = {
    "prep_in_progress": "Research started",
    "briefing_ready": "Researched",
    "materials_drafted": "Drafts written",
    "waitlisted": "Saved for later",
    "withdrawn_fallback": "Withdrew",
    "withdrawn": "Withdrew",
    "not_selected": "They passed",
}
# The step and the detail come from the row; these stages show the stored reason as their detail.
_REASON_STAGES = frozenset({"withdrawn_fallback", "withdrawn", "rejected", "not_selected"})
OPEN_APPLICATION = "You have an application open at this company."


def live_mark(stage: str, *, archived: bool, drafting: bool, waiting: queue_words.Waiting | None) -> str:
    """What a row in flight shows now, or "" for a row that does not poll (#1138).

    "research" or "drafts" while findajob works on the job, "line-<n>" with ``n`` jobs before it in the
    queue. The page sends it back and the server compares, so a row is built again only when it changed.
    A held job waits for the user, so it is not in flight. ``drafting`` can be true at ``briefing_ready`` too: a
    run that does both parts writes the drafts there.
    """
    if archived:
        return ""
    if drafting:
        return "drafts"
    if stage == "prep_in_progress":
        return "research"
    if waiting is not None and waiting.hold_reason is None:
        return f"line-{waiting.ahead}"
    return ""


@dataclass(frozen=True)
class RowView:
    """One list row as the page shows it.

    ``story`` is ``"<step> <ago>"``, then ``" · Posted <day>"`` on a found row whose source gave a date
    (#1135), then ``" · <detail>"``; ``ago`` is its date part alone (the
    compact row shows only that). ``score_for_mark`` is ``None`` when the row shows no match mark.
    ``posting_pill`` is ``posting_state.row_pill``'s words or "".
    ``extras`` are the chosen "Show on each row" pills, in the D5 order.
    ``live`` is :func:`live_mark`.
    """

    fp: str
    href: str
    title: str
    company: str
    pill: str
    tone: str
    score_for_mark: int | float | None
    lowered: bool
    story: str
    ago: str
    extras: tuple[str, ...]
    queue_line: str = ""  # where a waiting job stands (#1523); "" when it does not wait
    take_out: str = ""  # the "Take out of the queue" button's words; "" for no button
    posting_pill: str = ""
    live: str = ""

    @property
    def stacked(self) -> bool:
        """On a phone, a compact row puts its status under the title: side by side these leave no room for it."""
        return bool(self.queue_line or self.posting_pill)


def _step_and_when(row: sqlite3.Row, stage: str, synthetic: bool, pill: str) -> tuple[str, str | None]:
    """The story's step words and the stored stamp they are dated by (D5)."""
    if stage in _FOUND_STAGES:
        return "Found", row["created_at"]
    if stage in _APPLIED_STAGES:
        return ("Sent" if synthetic else "Applied"), row["applied_at"] or row["stage_updated"]
    if stage == "rejected":
        return pill, row["stage_updated"]  # "You passed", "findajob set this one aside" or "Already listed"
    return _STEP_WORDS.get(stage, "Found"), row["stage_updated"]


def _detail(
    row: sqlite3.Row, stage: str, *, kept_briefing: bool, dupe: bool, set_aside: bool, reasons: Sequence[str]
) -> str:
    if stage == "scored":
        if kept_briefing:
            return ""
        return job_story.why_it_matched(row["strengths_alignment"], row["ai_notes"], synthetic=bool(row["synthetic"]))
    if stage == "manual_review":
        return decide.check_reason(row["score_flag_reason"], None, row["relevance_score"], jd_len=row["jd_len"] or 0)
    if stage == "waitlisted":
        return OPEN_APPLICATION if row["blocked"] else ""
    if stage in _REASON_STAGES:
        # A duplicate and a job findajob set aside itself show no reason: triage stores "Other" on
        # the second, and the first was never the user's choice.
        return "" if dupe or set_aside else job_actions.display_reason(row["reject_reason"], reasons)
    return ""


def row_view(
    row: sqlite3.Row,
    *,
    db: sqlite3.Connection,
    kept: frozenset[str],
    today: date,
    show: Sequence[str],
    company_history: dict[str, dict] | None,
    drafting: bool,
    applied_days: Mapping[str, date] | None = None,
    reasons: Sequence[str] = (),
    tz: str | None = None,
    waiting: queue_words.Waiting | None = None,
) -> RowView:
    """Turn one ``list_query`` row into what the page shows (D5).

    ``kept`` is ``new_matches.kept_briefing_fingerprints``; ``drafting`` says the job's drafts
    are being written now (the route's ``_drafting``);
    ``show`` names the chosen extras; ``company_history`` is one ``fetch_company_history`` for the
    request and ``applied_days`` is one ``decide.applied_days`` (``db`` is read only for the "Applied here before"
    extra, and not at all when both are passed); ``reasons`` is the current
    reject-reason list, so a renamed reason shows in its new words. No score, stage code or money
    reaches the story: the only numbers are days.

    ``waiting`` is the job's entry of ``queue_words.waiting_rows`` (#1523). It changes the pill, not
    the story, and adds the queue line and the take-out button. An archived row and a row already at
    ``prep_in_progress`` ignore it.
    """
    fp = row["fingerprint"]
    stage = row["stage"] or ""
    synthetic = bool(row["synthetic"])
    dupe = bool(row["dupe_of"])
    kept_briefing = stage == "scored" and fp in kept

    def status(queue: Literal["in_line", "held"] | None) -> tuple[str, str]:
        return job_story.status_pill(
            stage,
            synthetic=synthetic,
            dupe=dupe,
            has_briefing=kept_briefing,
            drafting=drafting,
            set_aside=bool(row["set_aside"]),
            accepted=bool(row["accepted"]),
            match_group=row["match_group"],
            queue=queue,
        )

    pill, tone = status(None)
    step, when = _step_and_when(row, stage, synthetic, pill)  # a passed job's story keeps its own words
    queue_line = take_out = ""
    # A started job can still have been in the queue when it was read: its stage wins.
    if waiting is not None and row["match_group"] != "archived" and stage != "prep_in_progress":
        pill, tone = status("held" if waiting.hold_reason else "in_line")
        queue_line, take_out = queue_words.row_line(waiting), queue_words.TAKE_OUT
    ago = job_story.days_ago(when, today=today, tz=tz)
    story = f"{step} {ago}" if ago else step
    if step == "Found" and (posted := job_story.posted_on(row["posted_at"], today=today, tz=tz)):
        story = f"{story} · {posted}"
    detail = _detail(
        row, stage, kept_briefing=kept_briefing, dupe=dupe, set_aside=bool(row["set_aside"]), reasons=reasons
    )
    if detail:
        story = f"{story} · {detail}"

    chosen = set(show)
    extras: list[str] = []
    for name in SHOW_CHOICES:
        if name not in chosen:
            continue
        text = _extra(
            db, row, name, today=today, tz=tz, found=step == "Found", history=company_history, applied_days=applied_days
        )
        if text:
            extras.append(text)

    score = row["relevance_score"]
    return RowView(
        fp=fp,
        href=job_page_url(fp),
        title=job_story.display_title(row["title"], synthetic),
        company=row["company"] or "",
        pill=pill,
        tone=tone,
        score_for_mark=score if stage in _MARK_STAGES and score is not None else None,
        lowered=is_lowered(score, row["llm_relevance_score"], row["scored_by"]),
        story=story,
        ago=ago,
        extras=tuple(extras),
        queue_line=queue_line,
        take_out=take_out,
        posting_pill=posting_state.row_pill(
            stage,
            synthetic=synthetic,
            dupe=dupe,
            archived=bool(row["is_archived"]),
            closed_at=row["posting_closed_at"],
            posted_again_at=row["posting_posted_again_at"],
            today=today,
            tz=tz,
        ),
        live=live_mark(stage, archived=bool(row["is_archived"]), drafting=drafting, waiting=waiting),
    )


def _extra(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    name: str,
    *,
    today: date,
    tz: str | None,
    found: bool,
    history: dict[str, dict] | None,
    applied_days: Mapping[str, date] | None = None,
) -> str:
    if name == "place":
        place = places.summary(row["location"], row["other_locations"])
        mode = job_story.work_mode(row["remote_status"], row["location"])
        return " · ".join(p for p in (place, mode) if p)
    if name == "pay":
        return (row["comp_estimate"] or "").strip()
    if name == "people":
        return decide.PEOPLE_YOU_KNOW if (row["known_contacts"] or "").strip() else ""
    if name == "found":
        return "" if found else job_story.found_ago(row["created_at"], today=today, tz=tz)
    if name == "history":
        return decide.applied_before_line(
            db, row, today=today, tz=tz, company_history=history, applied_days=applied_days
        )
    return (row["user_notes"] or "").strip()  # notes


# --- Row choices saved per chip (D4) -----------------------------------------------------
#
# One ``view_prefs`` row, ``tab='jobs'``. Its ``query_string`` is ``<view>.show`` / ``<view>.rows``
# pairs and nothing else: search, filters and sort are never stored (#1404's strip links carry
# only ``view``, so a saved hidden filter would make a chip disagree with its count). A chip with
# no extras and no compact rows is the default and has no pairs; the last chip's reset deletes the row.

PREFS_TAB = "jobs"
_PREFS_FIELDS = ("show", "rows")
Prefs = dict[str, dict[str, str]]  # view id -> {"show": "pay,people", "rows": "compact"}


def _parse_prefs(query_string: str) -> Prefs:
    """The stored pairs, value by value allow-listed. Anything else in the row is ignored, never an error."""
    prefs: Prefs = {}
    for key, value in parse_qsl(query_string, keep_blank_values=True):
        view, _, field = key.rpartition(".")
        if view not in _IDS or field not in _PREFS_FIELDS:
            continue
        if field == "rows":
            if value == "compact":
                prefs.setdefault(view, {})["rows"] = value
            continue
        picked = {name.strip() for name in value.split(",")}
        names = [name for name in SHOW_CHOICES if name in picked]
        if names or not value:  # a stored empty choice is "none"; a value of only unknown names is damage
            prefs.setdefault(view, {})["show"] = ",".join(names)
    return prefs


def _serialize_prefs(prefs: Prefs) -> str:
    """Canonical text: chips in ``VIEWS`` order, ``show`` before ``rows``. Commas stay readable."""
    pairs = [
        (f"{v.id}.{field}", prefs[v.id][field])
        for v in VIEWS
        if v.id in prefs
        for field in _PREFS_FIELDS
        if field in prefs[v.id]
    ]
    return urlencode(pairs, safe=",")


def load_display(db: sqlite3.Connection, view: str) -> tuple[tuple[str, ...] | None, str]:
    """The chip's saved ``(show, rows)``. ``show`` is ``None`` when none is saved, ``()`` for a saved "none"."""
    saved = _parse_prefs(view_prefs.load(db, PREFS_TAB) or "").get(view, {})
    show: tuple[str, ...] | None = None
    if "show" in saved:
        show = tuple(n for n in saved["show"].split(",") if n)
    return show, saved.get("rows", "")


def _update_prefs(db: sqlite3.Connection, view: str, change: Callable[[Prefs], None]) -> bool:
    """Read the row, apply ``change`` and write it back, as one transaction. ``False`` when the writer was busy.

    ``BEGIN IMMEDIATE`` takes SQLite's write lock before the row is read and the commit releases it, so a
    second save waits (the connection's busy timeout) and then reads what the first committed: two saves
    for different chips cannot drop each other's pairs. A busy writer (triage) is handled as #1236's
    ``_persist_view``: roll back, log, and let the caller carry on, so the choice applies now and is not
    remembered. Any other ``OperationalError`` is a real fault and is raised.
    """
    if view not in _IDS:
        raise ValueError(f"unknown view: {view!r}")
    if db.in_transaction:
        # Not ours to join: the read would sit outside our lock and the commit below would end the caller's work.
        raise RuntimeError("_update_prefs needs a connection with no open transaction")
    try:
        db.execute("BEGIN IMMEDIATE")
        prefs = _parse_prefs(view_prefs.load(db, PREFS_TAB) or "")
        change(prefs)
        if prefs:
            view_prefs.save(db, PREFS_TAB, _serialize_prefs(prefs))
        else:
            view_prefs.reset(db, PREFS_TAB)
        db.commit()  # explicit: no path (an empty string in ``save``, say) may leave the write lock held
        return True
    except sqlite3.OperationalError as exc:
        db.rollback()
        if "locked" not in str(exc):
            raise
        log_event("all_jobs_prefs_save_skipped", view=view, error=str(exc))
        return False
    except Exception:
        db.rollback()
        raise


def save_display(db: sqlite3.Connection, view: str, show: Sequence[str], rows: str) -> bool:
    """Remember the chip's extras and compact rows, keeping every other chip's. ``False`` when skipped (busy)."""
    names = [name for name in SHOW_CHOICES if name in set(show)]

    def change(prefs: Prefs) -> None:
        mine: dict[str, str] = {}
        if names:
            mine["show"] = ",".join(names)
        if rows == "compact":
            mine["rows"] = "compact"
        if mine:
            prefs[view] = mine
        else:
            prefs.pop(view, None)

    return _update_prefs(db, view, change)


def reset_display(db: sqlite3.Connection, view: str) -> bool:
    """Forget the chip's saved choices, keeping every other chip's. ``False`` when skipped (busy)."""

    def change(prefs: Prefs) -> None:
        prefs.pop(view, None)

    return _update_prefs(db, view, change)
