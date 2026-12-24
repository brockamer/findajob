"""The question before "Hide jobs like this" saves a rule that reaches too far (#1420).

A title rule skips the scorer, so good new jobs a broad rule hides are never seen by anyone. Both routes
that let the user add a title rule (the job page's and deck's "Hide jobs like this", the classic board's
Exclude) ask :func:`question` first. They save only when it gives ``None`` or the user confirmed.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from findajob import config_loader, filter_proposals, user_rules

MOST_JOBS_MIN = 20  # with fewer jobs found, "most of them" says nothing about a rule

HIDE_ANYWAY = "Hide them anyway"
CANCEL = "Cancel"
_GOOD_ONE = "This would also hide jobs like 1 good or strong match on your list"
_GOOD = "This would also hide jobs like {n} good or strong matches on your list"
_GOOD_TEXT = "These jobs stay on your list. New jobs with titles like these would be hidden, and you wouldn't see them."
_MOST = "This would hide most new jobs"
_MOST_TEXT = (
    "It matches more than half of the jobs findajob has found so far. Use more words from the title to hide fewer."
)
_MOST_ALSO = "It also matches these good or strong matches:"


@dataclass(frozen=True)
class Question:
    """What to ask. ``text`` comes before the job titles in ``jobs`` and ``after`` comes after them."""

    heading: str
    text: str = ""
    jobs: tuple[str, ...] = ()
    after: str = ""


def question(conn: sqlite3.Connection, pattern: str, *, job_id: str) -> Question | None:
    """What to ask before the title rule ``pattern`` is saved from the job ``job_id``, or ``None`` to save it.

    A rule that is already there is not asked about, unless it was narrowed: saving it again makes it hide
    every match again (#1537). Raises ``PatternError`` for a pattern the writer refuses, so nobody is asked
    to confirm a rule that cannot be saved. Reads only.
    """
    value = config_loader.check_title_pattern(pattern)
    if config_loader.prefilter_title_pattern_present(value) and not (
        config_loader.load_rule_exceptions().get((user_rules.CATEGORY, value))
    ):
        return None
    reach = filter_proposals.rule_reach(conn, value, except_job=job_id)
    jobs = tuple(", ".join(part for part in (j["title"], j["company"]) if part) for j in reach.good_sample)
    if reach.found >= MOST_JOBS_MIN and reach.matched * 2 > reach.found:
        return Question(_MOST, f"{_MOST_TEXT} {_MOST_ALSO}" if jobs else _MOST_TEXT, jobs)
    if reach.good:
        heading = _GOOD_ONE if reach.good == 1 else _GOOD.format(n=reach.good)
        return Question(heading, jobs=jobs, after=_GOOD_TEXT)
    return None
