"""Shared manual-ingest helper — the one place that turns a (company, title,
url, jd, ...) tuple from an operator into a row in ``jobs``.

Used by ``src/findajob/web/routes/ingest.py`` — the `/ingest/manual` web
form (#62), which fully replaced the legacy Google-Form ingestion.

Behavior:

- Cleans title/company via ``findajob.cleaning``.
- Computes strict + loose fingerprints and runs the same two-tier dedup
  ``scripts/triage.py`` uses: strict ``fingerprint`` → URL fallback →
  ``loose_fingerprint`` when either side has a coarse location (#182).
- Inserts with ``stage='scored'``, ``relevance_score=8``, ``apply_flag=0``.
  Writes ``raw_jd_text`` when provided, so ``prep_application.py`` uses
  the pasted JD directly and never re-curls the URL (#79 absorption).

The caller decides the ``source`` label — ``'web_manual'`` for the web
form, distinct from the legacy script's ``'manual_form'`` so the two
paths stay distinguishable in ``jobs.source`` post-retirement.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from findajob.actions import StageMoved, reactivate_from_ingest, refresh_active_job, un_reject_job
from findajob.audit import log_event
from findajob.cleaning import (
    clean_company,
    clean_title,
    fingerprint,
    is_coarse_location,
    loose_fingerprint,
)
from findajob.urlcheck import is_http_url


class InvalidJobUrl(ValueError):
    """The submitted job URL is not an ``http(s)`` link with a host."""


@dataclass(frozen=True)
class IngestResult:
    """Outcome of a single ``ingest_manual_job`` call.

    - ``status="ingested"``: new row inserted; ``job_id`` is the new id.
    - ``status="duplicate"``: existing row matched by an unhandled state
      (should not occur in practice after _handle_duplicate is wired up).
    - ``status="resurfaced"``: existing row was un-rejected / reactivated /
      refreshed; job is now on the Dashboard.
    - ``status="already_applied"``: existing row is post-application; no
      mutation. Link to /board/applied.
    - ``status="not_selected"``: company rejected the application; no
      mutation. Link to /board/rejected and materials folder.
    """

    status: Literal["ingested", "duplicate", "resurfaced", "already_applied", "not_selected"]
    job_id: str
    company: str
    title: str
    fingerprint: str | None = None
    existing_match: str | None = None  # "strict" / "url" / "loose"
    existing_stage: str | None = None  # stage of the row at submission time
    prep_folder_path: str | None = None  # for not_selected materials link


_APPLIED_STAGES = frozenset({"applied", "interview", "offer", "withdrawn", "withdrawn_fallback"})


_DUPLICATE_ROW_SQL = (
    "SELECT id, fingerprint, title, company, stage, relevance_score, reject_reason, prep_folder_path "
    "FROM jobs WHERE id=?"
)


def _route_duplicate(
    conn: sqlite3.Connection, row: sqlite3.Row, overwrite_fields: dict[str, str]
) -> IngestResult | None:
    """Route one read of the existing row to its resurface path; ``None`` when a stage write missed.

    The rejected and waitlisted writes need the stage read here and no running prep task
    (``expect_stage``). A miss writes nothing and returns ``None``; the result is built
    from this read only.
    """
    stage = row["stage"]
    common = {
        "job_id": row["id"],
        "fingerprint": row["fingerprint"],
        "company": row["company"],
        "title": row["title"],
        "existing_stage": stage,
    }

    if stage in _APPLIED_STAGES:
        return IngestResult(status="already_applied", **common)

    if stage == "not_selected":
        return IngestResult(
            status="not_selected",
            prep_folder_path=row["prep_folder_path"],
            **common,
        )

    try:
        if stage == "rejected":
            un_reject_job(conn, row, overwrite_fields, expect_stage=stage)
        elif stage == "waitlisted":
            reactivate_from_ingest(conn, row, overwrite_fields, expect_stage=stage)
        else:
            # scored / manual_review / prep_in_progress / materials_drafted
            refresh_active_job(conn, row, overwrite_fields)
    except StageMoved:
        return None
    return IngestResult(status="resurfaced", **common)


def _handle_duplicate(
    conn: sqlite3.Connection,
    existing_id: str,
    overwrite_fields: dict[str, str],
) -> IngestResult:
    """Fetch the existing row and route to the right resurface path.

    A stage write that misses (a prep claim or another move landed since the read) is
    retried once from a fresh read, through the same stage branches, so a row that is now
    applied, rejected or active is handled as such. A second miss writes nothing and
    answers ``duplicate``.
    """
    row = conn.execute(_DUPLICATE_ROW_SQL, (existing_id,)).fetchone()
    result = _route_duplicate(conn, row, overwrite_fields)
    if result is not None:
        return result
    row = conn.execute(_DUPLICATE_ROW_SQL, (existing_id,)).fetchone()
    result = _route_duplicate(conn, row, overwrite_fields)
    if result is not None:
        return result
    return IngestResult(
        status="duplicate",
        job_id=existing_id,
        fingerprint=row["fingerprint"],
        company=row["company"],
        title=row["title"],
        existing_stage=row["stage"],
    )


def ingest_manual_job(
    conn: sqlite3.Connection,
    *,
    company: str,
    title: str,
    url: str,
    location: str = "",
    remote_status: str = "Unknown",
    notes: str = "",
    known_contacts: str = "",
    raw_jd_text: str = "",
    source: str,
) -> IngestResult:
    """Insert one manually-submitted job into ``jobs`` (or report a dup).

    ``conn`` is committed on insert; no commit on duplicate.

    Inputs are trimmed; ``title`` and ``company`` pass through
    ``clean_title`` / ``clean_company`` so fingerprints line up with
    automated-ingest rows for the same posting.
    """
    company = clean_company(company.strip())
    title = clean_title(title.strip())
    url = url.strip()
    if not is_http_url(url):
        raise InvalidJobUrl("The job URL must start with http:// or https://.")
    location = location.strip()
    remote_status = remote_status.strip() or "Unknown"
    notes = notes.strip()
    known_contacts = known_contacts.strip()
    raw_jd_text = raw_jd_text.strip()

    fp = fingerprint(title, company, location)
    lfp = loose_fingerprint(title, company)

    existing = conn.execute("SELECT id FROM jobs WHERE fingerprint=?", (fp,)).fetchone()

    if not existing and url:
        existing = conn.execute("SELECT id FROM jobs WHERE url=?", (url,)).fetchone()

    if not existing:
        incoming_coarse = is_coarse_location(location)
        for row in conn.execute("SELECT id, location FROM jobs WHERE loose_fingerprint=?", (lfp,)).fetchall():
            if incoming_coarse or is_coarse_location(row["location"] or ""):
                existing = row
                break

    if existing:
        overwrite_fields = {
            "url": url,
            "location": location,
            "remote_status": remote_status,
            "raw_jd_text": raw_jd_text,
            "notes": notes,
            "known_contacts": known_contacts,
        }
        return _handle_duplicate(conn, existing["id"], overwrite_fields)

    now = datetime.now(UTC).isoformat()
    job_id = f"{source}-{fp}"

    conn.execute(
        """
        INSERT INTO jobs (
            id, fingerprint, loose_fingerprint, url, title, company, location,
            source, raw_jd_text, remote_status, known_contacts, ai_notes,
            relevance_score, stage, apply_flag,
            created_at, updated_at, dupe_of
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 8, 'scored', 0, ?, ?, '')
        """,
        (
            job_id,
            fp,
            lfp,
            url,
            title,
            company,
            location,
            source,
            raw_jd_text or None,
            remote_status,
            known_contacts,
            notes,
            now,
            now,
        ),
    )
    conn.commit()

    log_event(
        "manual_job_ingested",
        job_id=job_id,
        source=source,
        company=company,
        title=title,
        url=url,
        has_jd=bool(raw_jd_text),
    )

    return IngestResult(
        status="ingested",
        job_id=job_id,
        fingerprint=fp,
        company=company,
        title=title,
    )
