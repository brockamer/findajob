"""Spending: the figures, the budget state and the per-job groups behind /spending/ (#1405, D7).

Plain Python over a connection, with no request and no templates. The one route-module import is
``format_cost`` from ``routes.settings_models``, which loads FastAPI with it. :func:`build` reads
the cost log through ``findajob.cost_rollups`` and returns frozen values whose
every visible string is a constant or a format below. Every one is in the plan's
string table (2026-12-02, strings 48 to 63, 54a, 55 and 56). Money goes through
``format_cost``, so no raw float reaches a page.

The credit lookup is a live HTTP call with a cache, so the route reads it before
the database snapshot and passes it in; :func:`build` never reaches the network.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from findajob import cost_rollups
from findajob.llm.model_resolver import default_config_dir, role_info
from findajob.openrouter_credits import CreditLookup
from findajob.spend_ceiling import _WARNING_THRESHOLD
from findajob.timeutil import day_window_start_utc
from findajob.web.job_story import display_title
from findajob.web.return_to import job_page_url
from findajob.web.routes.settings_models import format_cost

# ── words (plan strings 48 to 63) ─────────────────────────────────────────────

TITLE = "Spending - findajob"
HEADING = "Spending"
SUBLINE = "What findajob's AI work has cost. Each figure is what your AI provider charged."

LABEL_WEEK = "This week"
LABEL_MONTH = "This month so far"
LABEL_LIKELY = "Likely this month"
LABEL_CREDIT = "Credit left"

WEEK_SUB = "Since Sunday."
NO_BUDGET_SUB = "No monthly budget."
LIKELY_SUB = "If the last seven days' pace keeps up."
CREDIT_PILL = "Running low."
CREDIT_UNKNOWN = "Not available for your account right now."
CREDIT_NO_LIMIT = "No limit set on your AI key."

NOTICE_USED_UP = (
    "Your monthly budget is used up. findajob has paused its AI work until next month, or until you raise the budget."
)
NOTICE_NEARLY = "Your monthly budget is nearly used."
BUTTON_CHANGE_BUDGET = "Change budget"
BUTTON_SET_BUDGET = "Set a budget"
BUDGET_URL = "/settings/spend-ceiling/"

JOBS_HEADING = "Cost per job"
JOBS_DISCLOSURE = "What it paid for"
JOBS_NOTE = "Checking each new job costs a little too. That is in the totals above, not in this list."
JOBS_CAP = "The 20 most recent jobs."
JOBS_EMPTY = "Nothing yet. Costs show here once findajob researches a job for you."

# The rule check is not a role group of ``model_resolver.GROUPS``: it has no role of its own.
RULES_GROUP = "rules"

# String 63, keyed by the role groups of ``model_resolver.GROUPS`` and the rule check.
GROUP_WORDS: dict[str, str] = {
    "scoring": "Checking the match",
    "rules": "Checking your rules",
    "research": "Researching the company",
    "application": "Writing the application",
    "interview": "Interview prep",
    "other": "Other",
}

# The order of the per-job lines.
LINE_ORDER = ("scoring", RULES_GROUP, "research", "application", "interview", "other")

# The per-job list shows this many jobs; the note under it says so when it is full.
JOBS_LIMIT = 20
# "Usually costs about" looks at jobs with spend in this many days.
TYPICAL_DAYS = 90

BudgetState = Literal["none", "ok", "nearly", "used_up"]


def typical_sentence(usd: float) -> str:
    """String 58."""
    return f"Researching a job and writing its application usually costs about {format_cost(usd)}."


def budget_sub(ceiling: float) -> str:
    """String 51, with a budget."""
    return f"Of your {format_cost(ceiling)} monthly budget."


# ── values ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Tile:
    """One figure. An empty ``figure`` means there is none, and ``sub`` says why."""

    label: str
    figure: str
    sub: str
    pill: str = ""
    button_label: str = ""  # a small button under the figure, when both fields are set
    button_url: str = ""


@dataclass(frozen=True)
class GroupLine:
    label: str
    cost: str


@dataclass(frozen=True)
class JobRow:
    title: str
    company: str
    name: str  # "{Title} at {Company}"
    url: str  # the job page
    cost: str
    groups: tuple[GroupLine, ...]


@dataclass(frozen=True)
class Spending:
    tiles: tuple[Tile, Tile, Tile, Tile]  # week, month, likely, credit
    budget_state: BudgetState
    notice: str  # "" unless the budget is nearly or fully used
    budget_button: str  # "Set a budget" with no budget, "Change budget" with a notice, else ""
    jobs: tuple[JobRow, ...]
    jobs_cap_note: str  # "" unless the list is full
    typical: str  # "" when no job has spend in the window


# ── budget state ──────────────────────────────────────────────────────────────


def budget_state(spent: float, ceiling: float | None) -> BudgetState:
    """``none`` with no budget, then ``used_up`` at the budget, ``nearly`` at the alert's share of it, else ``ok``."""
    if ceiling is None or ceiling <= 0:
        return "none"
    if spent >= ceiling:
        return "used_up"
    if spent >= ceiling * _WARNING_THRESHOLD:
        return "nearly"
    return "ok"


# ── operation to group ────────────────────────────────────────────────────────


def operation_groups(config_dir: Path | None = None) -> dict[str, str]:
    """``cost_log.operation`` to role group, from the frontmatter of ``<config_dir>/roles/*.md``.

    A role's ``cost_operations`` (default: its own name) take its ``group``. The
    scoring operations and ``podcast_tts`` are known without a role file. Use
    :func:`group_of` for a lookup that also handles a name this dict lacks.
    """
    cfg = config_dir if config_dir is not None else default_config_dir()
    groups: dict[str, str] = {}
    roles = cfg / "roles"
    if roles.is_dir():
        for path in sorted(roles.glob("*.md")):
            info = role_info(path.stem, config_dir=cfg)
            for operation in info.cost_operations:
                groups[operation] = info.group
    groups.setdefault("score", "scoring")
    groups.setdefault("rescore", "scoring")
    groups.setdefault("title_rule_audit", RULES_GROUP)
    groups.setdefault("podcast_tts", "interview")
    return groups


def group_of(groups: Mapping[str, str], operation: str) -> str:
    """The group of ``operation``: a ``podcast_tts_<format>`` name is interview prep, an unknown one is ``other``."""
    known = groups.get(operation)
    if known is not None:
        return known
    return "interview" if operation.startswith("podcast_tts") else "other"


# ── build ─────────────────────────────────────────────────────────────────────


def _credit_tile(credit: CreditLookup) -> Tile:
    if credit.status == "ok" and credit.info is not None:
        figure = format_cost(max(credit.info.remaining_usd, 0.0))
        return Tile(LABEL_CREDIT, figure, "", CREDIT_PILL if credit.info.state != "normal" else "")
    if credit.status == "no_limit":
        return Tile(LABEL_CREDIT, "", CREDIT_NO_LIMIT)
    return Tile(LABEL_CREDIT, "", CREDIT_UNKNOWN)


def _job_rows(db: sqlite3.Connection, groups: Mapping[str, str]) -> tuple[tuple[JobRow, ...], int]:
    """The per-job rows and how many jobs had spend (before dropping a job that is gone)."""
    costs = cost_rollups.recent_job_costs(db, limit=JOBS_LIMIT)
    if not costs:
        return (), 0
    ids = [c.job_id for c in costs]
    marks = ", ".join("?" for _ in ids)
    found = {
        row[0]: row
        for row in db.execute(
            f"SELECT id, fingerprint, title, company, synthetic FROM jobs WHERE id IN ({marks})",  # noqa: S608 — marks are ?s
            tuple(ids),
        ).fetchall()
    }
    breakdowns = cost_rollups.job_breakdowns(db, ids)
    rows: list[JobRow] = []
    for cost in costs:
        job = found.get(cost.job_id)
        if job is None:
            continue  # the job is gone; its cost stays in the totals
        title = display_title(job[2], bool(job[4]))
        company = (job[3] or "").strip()
        per_group: dict[str, float] = {}
        for op in breakdowns.get(cost.job_id, []):
            group = group_of(groups, op.operation)
            per_group[group] = per_group.get(group, 0.0) + op.cost_usd
        lines = tuple(GroupLine(GROUP_WORDS[g], format_cost(per_group[g])) for g in LINE_ORDER if g in per_group)
        rows.append(
            JobRow(
                title=title,
                company=company,
                name=f"{title} at {company}" if company else title,
                url=job_page_url(job[1]),
                cost=format_cost(cost.total_usd),
                groups=lines,
            )
        )
    return tuple(rows), len(costs)


def build(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    ceiling: float | None,
    credit: CreditLookup,
    groups: Mapping[str, str],
) -> Spending:
    """Everything /spending/ shows. ``now`` is tz-aware; ``ceiling`` is the monthly budget or ``None``."""
    week = cost_rollups.weekly_spend(db, weeks=1, tz=tz, now=now)[-1]
    so_far = cost_rollups.spend_this_month(db, tz, now=now)
    likely = cost_rollups.likely_this_month(db, tz, now=now, so_far=so_far)
    state = budget_state(so_far, ceiling)
    notice = {"used_up": NOTICE_USED_UP, "nearly": NOTICE_NEARLY}.get(state, "")
    button = {"none": BUTTON_SET_BUDGET, "nearly": BUTTON_CHANGE_BUDGET, "used_up": BUTTON_CHANGE_BUDGET}.get(state, "")

    tiles = (
        Tile(LABEL_WEEK, format_cost(week.prep_usd + week.scoring_usd), WEEK_SUB),
        Tile(
            LABEL_MONTH,
            format_cost(so_far),
            budget_sub(ceiling) if ceiling is not None and ceiling > 0 else NO_BUDGET_SUB,
            button_label=BUTTON_SET_BUDGET if state == "none" else "",
            button_url=BUDGET_URL if state == "none" else "",
        ),
        Tile(LABEL_LIKELY, f"about {format_cost(likely)}", LIKELY_SUB),
        _credit_tile(credit),
    )

    jobs, counted = _job_rows(db, groups)
    typical_usd = cost_rollups.typical_job_cost(db, since_utc=day_window_start_utc(TYPICAL_DAYS, tz, now))
    return Spending(
        tiles=tiles,
        budget_state=state,
        notice=notice,
        budget_button=button,
        jobs=jobs,
        jobs_cap_note=JOBS_CAP if counted >= JOBS_LIMIT else "",
        typical=typical_sentence(typical_usd) if typical_usd is not None else "",
    )
