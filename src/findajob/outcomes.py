"""Interview, offer and employer-rejection outcomes, read from ``audit_log`` (#1338).

The one source of these outcomes. The shadow scoring loop (``scoring_loop``)
uses them to weight the advance a job already has; the calibration report
(``findajob.calibration``) joins them by ``job_id``. Nothing here writes to the database, and
nothing here adds a reject: a company's answer is never an operator's reject,
so it never reaches ``feedback_log``.

``job_outcomes`` replays each job's ``stage`` audit rows in ``(changed_at, id)``
order and returns what still stands once the operator's reversals are applied
(spec section 11.4, rules 9 to 15 of the #1337 spec). ``changed_by`` is never
read: an undo is told by its target stage, not by who wrote it, and every writer
of ``not_selected`` is a route an operator clicks (the rejection detector only
writes ``rejection_suggestions``).

This is the lower layer: it imports only ``findajob.timeutil``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import Any

from findajob.timeutil import parse_utc

__all__ = [
    "PRE_INTERVIEW",
    "UNDO_TARGETS",
    "REAL_JOB_SQL",
    "OutcomeRecord",
    "job_outcomes",
]

# WHERE body for the jobs any history may read (alias ``j``): no synthetic row
# and no duplicate. The shadow loop's other history reads share it.
REAL_JOB_SQL = "j.synthetic = 0 AND (j.dupe_of = '' OR j.dupe_of IS NULL)"

# Stages a job holds before an interview.
PRE_INTERVIEW = frozenset(
    {
        "discovered",
        "enriched",
        "scored",
        "manual_review",
        "prep_in_progress",
        "briefing_ready",
        "materials_drafted",
        "applied",
        "response_received",
    }
)

# Where Undo Interview or an offer correction may land (spec 11.4 rules 9 and 11).
# ``prep_in_progress`` is left out: Materials Regenerate claims a job from any
# stage, so ``interview -> prep_in_progress`` rebuilds the materials and undoes
# nothing.
UNDO_TARGETS = PRE_INTERVIEW - {"prep_in_progress"}

_OUTCOME_STAGES_SQL = "'interview', 'offer', 'not_selected'"

_OUTCOMES_SQL = f"""
    SELECT j.id, j.title, j.company, j.stage,
           a.old_value, a.new_value, a.changed_at
    FROM jobs j
    LEFT JOIN audit_log a ON a.job_id = j.id AND a.field_changed = 'stage'
    WHERE {REAL_JOB_SQL}
      AND (j.stage IN ({_OUTCOME_STAGES_SQL})
           OR EXISTS (SELECT 1 FROM audit_log x
                       WHERE x.job_id = j.id AND x.field_changed = 'stage'
                         AND (x.new_value IN ({_OUTCOME_STAGES_SQL}) OR x.old_value IN ({_OUTCOME_STAGES_SQL}))))
    ORDER BY j.id, a.changed_at, a.id
"""


@dataclass(frozen=True)
class OutcomeRecord:
    """One standing outcome of one job.

    ``kind`` is ``"interview"``, ``"offer"`` or ``"employer_rejection"``.
    ``at`` is the aware UTC time of the stage row that made it stand, or
    ``None`` when the job has no audit history for it. ``after_interview`` is
    only meaningful for an employer rejection: an interview or offer stood when
    the employer said no.
    """

    job_id: str
    title: str
    company: str
    kind: str
    at: datetime | None
    after_interview: bool = False


class _State:
    """What stands for one job while its stage rows are replayed."""

    __slots__ = ("interview", "interview_at", "offer", "offer_at", "reject", "reject_after", "reject_at")

    def __init__(self) -> None:
        self.interview = False
        self.interview_at: datetime | None = None
        self.offer = False
        self.offer_at: datetime | None = None
        self.reject = False
        self.reject_at: datetime | None = None
        self.reject_after = False

    def apply(self, old: str | None, new: str | None, at: datetime | None) -> None:
        old = old or ""
        new = new or ""
        # Rule 9: leaving interview for a pre-interview stage cancels the
        # interview. ``changed_by`` is not read: after an offer correction, Undo
        # Interview lands on offer (and rows written before #1481 may land on
        # withdrawn or not_selected), and that reverses the correction, not the
        # employer's interview. The
        # row's ``new`` side still goes through the rules below.
        if old == "interview" and new in UNDO_TARGETS:
            self.interview = False
            self.interview_at = None
        # Rule 10: leaving not_selected cancels the standing employer rejection.
        if old == "not_selected":
            self.reject = False
            self.reject_at = None
            self.reject_after = False
        # Rule 11: an offer taken back to interview or earlier is cancelled.
        # ``offer -> prep_in_progress`` (Regenerate) cancels nothing.
        if old == "offer" and (new in UNDO_TARGETS or new == "interview"):
            self.offer = False
            self.offer_at = None
        # Rule 12: an entry sets its outcome only when none stands, so a restore
        # (un-not-selected, un-withdraw, promote-from-fallback) never re-dates.
        if new == "interview":
            if not self.interview:
                self.interview = True
                self.interview_at = at
        elif new == "offer":
            if not self.offer:
                self.offer = True
                self.offer_at = at
        elif new == "not_selected":
            # Rule 13: an employer rejection replaces any standing one.
            self.reject = True
            self.reject_at = at
            self.reject_after = self.interview or self.offer
        # Rule 15: withdrawn and withdrawn_fallback cancel nothing.


def _records_for(job_id: str, title: str, company: str, stage: str, rows: list[tuple[Any, ...]]) -> list[OutcomeRecord]:
    state = _State()
    for _id, _title, _company, _stage, old, new, changed_at in rows:
        if old is None and new is None and changed_at is None:
            continue  # the LEFT JOIN's empty side: a job with no stage audit rows
        state.apply(old, new, parse_utc(changed_at))
    # Rule 14: a stage with no audit history behind it still counts, undated.
    if stage == "interview" and not state.interview:
        state.interview = True
    if stage == "offer" and not state.offer:
        state.offer = True
    if stage == "not_selected" and not state.reject:
        state.reject = True
        state.reject_after = state.interview or state.offer
    out: list[OutcomeRecord] = []
    if state.interview:
        out.append(OutcomeRecord(job_id, title, company, "interview", state.interview_at))
    if state.offer:
        out.append(OutcomeRecord(job_id, title, company, "offer", state.offer_at))
    if state.reject:
        out.append(OutcomeRecord(job_id, title, company, "employer_rejection", state.reject_at, state.reject_after))
    return out


def job_outcomes(conn: sqlite3.Connection) -> tuple[OutcomeRecord, ...]:
    """Standing interviews, offers and employer rejections of real jobs.

    At most one record per ``(job_id, kind)``, sorted by ``(job_id, kind)``.
    Only jobs with at least one standing outcome appear. Synthetic jobs and
    duplicates are never read. A database error propagates to the caller.
    """
    rows = conn.execute(_OUTCOMES_SQL).fetchall()
    records: list[OutcomeRecord] = []
    for _job_id, group in groupby((tuple(r) for r in rows), key=lambda r: r[0]):
        job_rows = list(group)
        first = job_rows[0]
        records.extend(_records_for(first[0], first[1] or "", first[2] or "", first[3] or "", job_rows))
    records.sort(key=lambda r: (r.job_id, r.kind))
    return tuple(records)
