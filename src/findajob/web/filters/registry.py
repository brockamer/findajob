"""Per-tab ColumnSpec lists for the 7 board tabs.

Spec order is the default column order (#1220). Every tab follows one rule:
title, company, location, then the score columns, then the rest. The
Status/Reject action cells render before the spec columns (leading_cols).
The user's own order from the Columns dropdown arrives as the ``?cols=``
list order — see ``filters.url.ordered_specs``.

Visibility defaults are tuned to what the operator needs to *decide* on each
tab — see "Per-tab visibility defaults" in the board-filter-framework design
notes (maintainer-private). Hidden columns remain in the spec so the
?cols= URL override (and the future #277 Columns dropdown) can surface them.
"""

from __future__ import annotations

from findajob.config_loader import REJECT_REASON_ALIASES, legacy_reject_labels, load_reject_reasons
from findajob.web.filters.spec import ColumnSpec, Kind, validate_specs

# Source / stage / remote_status / reject_reason vocabularies. Single source of
# truth here; if these change, ENUM filters update without touching templates.
_SOURCE_VALUES = (
    "greenhouse_json",
    "ashby_json",
    "ashby",
    "lever_json",
    "jobsapi_linkedin",
    "jobsapi_indeed",
    "gmail_linkedin",
    "gmail_google",
    "jsearch",
    "manual",
)
_STAGE_VALUES = (
    "scored",
    "manual_review",
    "prep_in_progress",
    "materials_drafted",
    "applied",
    "interview",
    "offer",
    "waitlisted",
    "rejected",
    "not_selected",
    "withdrawn",
    "withdrawn_fallback",
)
_REMOTE_VALUES = ("Remote", "Hybrid", "On-site", "Unknown")


# Reject-reason chip values resolve per-request (lazy callable) so
# /settings/reject-reasons/ saves are reflected on the next page load
# without a container restart (#490). Same source as the board's
# reject-reason dropdown — fixes the silent-filtering drift bug from
# #301 §2.1.
#
# The old label of a renamed default (#1401) is never offered here. Stored rows
# keep it, so `_reject_reason_legacy` tells url.py to map a stale URL pick to
# the new label and query.py to match both labels.
def _reject_reason_values() -> tuple[str, ...]:
    return load_reject_reasons()[0]


def _reject_reason_legacy() -> dict[str, str]:
    """Active old-label -> new-label aliases; empty when the file lists the old label."""
    return {old: REJECT_REASON_ALIASES[old] for old in legacy_reject_labels(load_reject_reasons()[0])}


# ─── Dashboard ────────────────────────────────────────────────────────────────
DASHBOARD_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(name="title", label="Title", kind=Kind.TEXT),
    ColumnSpec(name="company", label="Company", kind=Kind.TEXT),
    ColumnSpec(name="location", label="Location", kind=Kind.TEXT),
    ColumnSpec(name="relevance_score", label="Rel", kind=Kind.SCORE),
    ColumnSpec(name="interview_likelihood", label="Likelihood", kind=Kind.SCORE),
    ColumnSpec(name="fit_score", label="Fit", kind=Kind.SCORE),
    ColumnSpec(name="probability_score", label="Prob", kind=Kind.SCORE),
    ColumnSpec(
        name="company_history",
        label="History",
        kind=Kind.COMPUTED,
        sortable=False,
        filterable=False,
    ),
    ColumnSpec(
        name="remote_status",
        label="Remote",
        kind=Kind.ENUM,
        enum_values=_REMOTE_VALUES,
    ),
    ColumnSpec(name="known_contacts", label="Contacts", kind=Kind.TEXT),
    ColumnSpec(
        name="comp_estimate",
        label="Comp",
        kind=Kind.TEXT,
        default_visible=False,
    ),
    ColumnSpec(name="ai_notes", label="AI notes", kind=Kind.TEXT),
    ColumnSpec(name="user_notes", label="Notes", kind=Kind.TEXT),
    ColumnSpec(name="created_at", label="Date", kind=Kind.DATE),
    # Stage is filterable but not visible by default — score-5/6 triage opt-in.
    ColumnSpec(
        name="stage",
        label="Stage",
        kind=Kind.ENUM,
        enum_values=_STAGE_VALUES,
        default_visible=False,
    ),
)
validate_specs(DASHBOARD_COLUMNS)

# ─── Applied ──────────────────────────────────────────────────────────────────
APPLIED_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(name="title", label="Title", kind=Kind.TEXT, db_expr="j.title"),
    ColumnSpec(name="company", label="Company", kind=Kind.TEXT, db_expr="j.company"),
    ColumnSpec(name="location", label="Location", kind=Kind.TEXT, db_expr="j.location"),
    ColumnSpec(
        name="applied_date",
        label="Applied",
        kind=Kind.DATE,
        db_expr="al.applied_date",
    ),
    ColumnSpec(
        name="days_since_applied",
        label="Days",
        kind=Kind.INTEGER,
        db_expr="CAST((julianday('now') - julianday(al.applied_date)) AS INTEGER)",
    ),
    ColumnSpec(
        name="stage",
        label="Stage",
        kind=Kind.ENUM,
        enum_values=("applied", "interview", "offer"),
        db_expr="j.stage",
    ),
    ColumnSpec(name="user_notes", label="Notes", kind=Kind.TEXT, db_expr="j.user_notes"),
    ColumnSpec(
        name="known_contacts",
        label="Contacts",
        kind=Kind.TEXT,
        db_expr="j.known_contacts",
    ),
    ColumnSpec(
        name="remote_status",
        label="Remote",
        kind=Kind.ENUM,
        enum_values=_REMOTE_VALUES,
        db_expr="j.remote_status",
    ),
    ColumnSpec(
        name="cost",
        label="Cost",
        kind=Kind.COMPUTED,
        sortable=True,
        filterable=False,
        db_expr=("(SELECT SUM(cl.cost_usd) FROM cost_log cl WHERE cl.job_id = j.id AND cl.cost_usd IS NOT NULL)"),
    ),
    ColumnSpec(
        name="comp_estimate",
        label="Comp",
        kind=Kind.TEXT,
        db_expr="j.comp_estimate",
        default_visible=False,
    ),
    ColumnSpec(
        name="ai_notes",
        label="AI notes",
        kind=Kind.TEXT,
        db_expr="j.ai_notes",
        default_visible=False,
    ),
)
validate_specs(APPLIED_COLUMNS)

# ─── Review ───────────────────────────────────────────────────────────────────
REVIEW_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(name="title", label="Title", kind=Kind.TEXT),
    ColumnSpec(name="company", label="Company", kind=Kind.TEXT),
    ColumnSpec(name="score_flag_reason", label="Flag reason", kind=Kind.TEXT),
    ColumnSpec(
        name="source",
        label="Source",
        kind=Kind.ENUM,
        enum_values=_SOURCE_VALUES,
    ),
    ColumnSpec(name="user_notes", label="Notes", kind=Kind.TEXT),
    ColumnSpec(name="created_at", label="Date", kind=Kind.DATE),
)
validate_specs(REVIEW_COLUMNS)

# ─── Waitlist ─────────────────────────────────────────────────────────────────
WAITLIST_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(name="title", label="Title", kind=Kind.TEXT, db_expr="w.title"),
    ColumnSpec(name="company", label="Company", kind=Kind.TEXT, db_expr="w.company"),
    ColumnSpec(name="location", label="Location", kind=Kind.TEXT, db_expr="w.location"),
    ColumnSpec(
        name="relevance_score",
        label="Rel",
        kind=Kind.SCORE,
        db_expr="w.relevance_score",
    ),
    ColumnSpec(
        name="interview_likelihood",
        label="Likelihood",
        kind=Kind.SCORE,
        db_expr="w.interview_likelihood",
    ),
    ColumnSpec(name="fit_score", label="Fit", kind=Kind.SCORE, db_expr="w.fit_score"),
    ColumnSpec(
        name="probability_score",
        label="Prob",
        kind=Kind.SCORE,
        db_expr="w.probability_score",
    ),
    ColumnSpec(
        name="company_history",
        label="History",
        kind=Kind.COMPUTED,
        sortable=False,
        filterable=False,
    ),
    ColumnSpec(
        name="remote_status",
        label="Remote",
        kind=Kind.ENUM,
        enum_values=_REMOTE_VALUES,
        db_expr="w.remote_status",
    ),
    ColumnSpec(
        name="ai_notes",
        label="AI notes",
        kind=Kind.TEXT,
        db_expr="w.ai_notes",
        default_visible=False,
    ),
    ColumnSpec(name="user_notes", label="Notes", kind=Kind.TEXT, db_expr="w.user_notes"),
    ColumnSpec(name="created_at", label="Date", kind=Kind.DATE, db_expr="w.created_at"),
    ColumnSpec(
        name="blocking_app",
        label="Blocking app",
        kind=Kind.COMPUTED,
        sortable=False,
        filterable=False,
    ),
)
validate_specs(WAITLIST_COLUMNS)

# ─── Rejected ─────────────────────────────────────────────────────────────────
REJECTED_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(name="title", label="Title", kind=Kind.TEXT, db_expr="j.title"),
    ColumnSpec(name="company", label="Company", kind=Kind.TEXT, db_expr="j.company"),
    ColumnSpec(name="location", label="Location", kind=Kind.TEXT, db_expr="j.location"),
    ColumnSpec(
        name="relevance_score",
        label="Rel",
        kind=Kind.SCORE,
        db_expr="j.relevance_score",
    ),
    ColumnSpec(
        name="reject_reason",
        label="Reason",
        kind=Kind.ENUM,
        enum_values=_reject_reason_values,
        enum_legacy=_reject_reason_legacy,
        db_expr="j.reject_reason",
    ),
    ColumnSpec(
        name="remote_status",
        label="Remote",
        kind=Kind.ENUM,
        enum_values=_REMOTE_VALUES,
        db_expr="j.remote_status",
    ),
    ColumnSpec(
        name="ai_notes",
        label="AI notes",
        kind=Kind.TEXT,
        db_expr="j.ai_notes",
        default_visible=False,
    ),
    ColumnSpec(
        name="user_notes",
        label="Notes",
        kind=Kind.TEXT,
        db_expr="j.user_notes",
        default_visible=False,
    ),
    ColumnSpec(
        name="rejected_date",
        label="Rejected",
        kind=Kind.DATE,
        db_expr="al.rejected_date",
    ),
    ColumnSpec(
        name="rejection_source",
        label="Source",
        kind=Kind.ENUM,
        enum_values=("user", "company"),
        db_expr="CASE j.stage WHEN 'not_selected' THEN 'company' ELSE 'user' END",
    ),
)
validate_specs(REJECTED_COLUMNS)

# ─── Not Selected ─────────────────────────────────────────────────────────────
NOT_SELECTED_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(name="title", label="Title", kind=Kind.TEXT, db_expr="j.title"),
    ColumnSpec(name="company", label="Company", kind=Kind.TEXT, db_expr="j.company"),
    ColumnSpec(name="location", label="Location", kind=Kind.TEXT, db_expr="j.location"),
    ColumnSpec(
        name="relevance_score",
        label="Rel",
        kind=Kind.SCORE,
        db_expr="j.relevance_score",
    ),
    ColumnSpec(
        name="reject_reason",
        label="Reason",
        kind=Kind.ENUM,
        enum_values=_reject_reason_values,
        enum_legacy=_reject_reason_legacy,
        db_expr="j.reject_reason",
    ),
    ColumnSpec(
        name="not_selected_date",
        label="Not selected",
        kind=Kind.DATE,
        db_expr="al.not_selected_date",
    ),
    ColumnSpec(
        name="remote_status",
        label="Remote",
        kind=Kind.ENUM,
        enum_values=_REMOTE_VALUES,
        db_expr="j.remote_status",
    ),
    ColumnSpec(
        name="ai_notes",
        label="AI notes",
        kind=Kind.TEXT,
        db_expr="j.ai_notes",
        default_visible=False,
    ),
    ColumnSpec(
        name="user_notes",
        label="Notes",
        kind=Kind.TEXT,
        db_expr="j.user_notes",
        default_visible=False,
    ),
)
validate_specs(NOT_SELECTED_COLUMNS)

# ─── Fallback ─────────────────────────────────────────────────────────────
FALLBACK_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(name="title", label="Title", kind=Kind.TEXT, db_expr="j.title"),
    ColumnSpec(name="company", label="Company", kind=Kind.TEXT, db_expr="j.company"),
    ColumnSpec(name="location", label="Location", kind=Kind.TEXT, db_expr="j.location"),
    ColumnSpec(
        name="relevance_score",
        label="Rel",
        kind=Kind.SCORE,
        db_expr="j.relevance_score",
    ),
    ColumnSpec(
        name="reject_reason",
        label="Reason",
        kind=Kind.TEXT,
        db_expr="j.reject_reason",
    ),
    ColumnSpec(
        name="withdrawn_date",
        label="Withdrawn",
        kind=Kind.DATE,
        db_expr="al.withdrawn_date",
    ),
    ColumnSpec(
        name="remote_status",
        label="Remote",
        kind=Kind.ENUM,
        enum_values=_REMOTE_VALUES,
        db_expr="j.remote_status",
    ),
    ColumnSpec(name="user_notes", label="Notes", kind=Kind.TEXT, db_expr="j.user_notes"),
)
validate_specs(FALLBACK_COLUMNS)

# ─── Archive ──────────────────────────────────────────────────────────────────
ARCHIVE_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(name="title", label="Title", kind=Kind.TEXT),
    ColumnSpec(name="company", label="Company", kind=Kind.TEXT),
    ColumnSpec(name="location", label="Location", kind=Kind.TEXT),
    ColumnSpec(name="relevance_score", label="Rel", kind=Kind.SCORE),
    ColumnSpec(
        name="stage",
        label="Stage",
        kind=Kind.ENUM,
        enum_values=_STAGE_VALUES,
    ),
    ColumnSpec(
        name="remote_status",
        label="Remote",
        kind=Kind.ENUM,
        enum_values=_REMOTE_VALUES,
    ),
    ColumnSpec(name="created_at", label="Date", kind=Kind.DATE),
    ColumnSpec(
        name="source",
        label="Source",
        kind=Kind.ENUM,
        enum_values=_SOURCE_VALUES,
    ),
    ColumnSpec(name="url", label="URL", kind=Kind.TEXT, default_visible=False),
    ColumnSpec(
        name="user_notes",
        label="Notes",
        kind=Kind.TEXT,
        default_visible=False,
    ),
)
validate_specs(ARCHIVE_COLUMNS)

# ─── All jobs (#1403) ─────────────────────────────────────────────────────────
# The applied date is the Applied tab's rule as a correlated scalar: the first audit row into
# ``applied``, ``interview`` or ``offer``. It lives here, not in ``web/all_jobs.py``, because
# ``ALL_JOBS_FILTERS`` needs it and ``all_jobs`` imports this module. ``all_jobs`` re-exports it.
APPLIED_AT_SQL = (
    "(SELECT MIN(datetime(a.changed_at)) FROM audit_log a"
    " WHERE a.job_id = jobs.id AND a.field_changed = 'stage'"
    " AND a.new_value IN ('applied','interview','offer'))"
)

# The match bands the Filters sheet offers, as a CASE on the score. ``weak`` takes everything
# below 5, a null score included, as the Weak matches chip does.
MATCH_BAND_SQL = (
    "CASE WHEN jobs.relevance_score >= 8 THEN 'strong' WHEN jobs.relevance_score >= 7 THEN 'good'"
    " WHEN jobs.relevance_score >= 5 THEN 'fair' ELSE 'weak' END"
)

# The four filters the All jobs list takes from the shared framework. ``q``, ``people`` and
# ``docs`` are hand-built in ``web/all_jobs.py`` (the framework has no multi-column or boolean
# kind). Not a board tab: it is not in ``STORAGE_TAB_COLUMNS``, and the list sorts by its own keys.
# The DATE specs compare ``date(...)``, not the raw timestamp, so ``found_to`` keeps that whole day.
ALL_JOBS_FILTERS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        name="match",
        label="Match",
        kind=Kind.ENUM,
        sortable=False,
        enum_values=("strong", "good", "fair", "weak"),
        db_expr=MATCH_BAND_SQL,
    ),
    ColumnSpec(
        name="remote",
        label="Remote",
        kind=Kind.ENUM,
        sortable=False,
        enum_values=("Remote", "Hybrid", "On-site"),
        db_expr="jobs.remote_status",
    ),
    ColumnSpec(
        name="found",
        label="Found",
        kind=Kind.DATE,
        sortable=False,
        db_expr="date(jobs.created_at)",
    ),
    ColumnSpec(
        name="applied",
        label="Applied",
        kind=Kind.DATE,
        sortable=False,
        db_expr=f"date({APPLIED_AT_SQL})",
    ),
)
validate_specs(ALL_JOBS_FILTERS)

# Spec list per view_prefs storage tab (the ``view_prefs.tab`` values).
STORAGE_TAB_COLUMNS: dict[str, tuple[ColumnSpec, ...]] = {
    "dashboard": DASHBOARD_COLUMNS,
    "applied": APPLIED_COLUMNS,
    "review": REVIEW_COLUMNS,
    "waitlist": WAITLIST_COLUMNS,
    "fallback": FALLBACK_COLUMNS,
    "rejected": REJECTED_COLUMNS,
    "not_selected": NOT_SELECTED_COLUMNS,
    "archive": ARCHIVE_COLUMNS,
}


__all__ = [
    "DASHBOARD_COLUMNS",
    "APPLIED_COLUMNS",
    "REVIEW_COLUMNS",
    "WAITLIST_COLUMNS",
    "FALLBACK_COLUMNS",
    "REJECTED_COLUMNS",
    "NOT_SELECTED_COLUMNS",
    "ARCHIVE_COLUMNS",
    "ALL_JOBS_FILTERS",
    "APPLIED_AT_SQL",
]
