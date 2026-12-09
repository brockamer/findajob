"""Config-change detector for hybrid-windowing causal attribution.

Hashes each tracked lever's content and writes a ``config_changes`` row
when the hash differs from the most recent row for that lever.

Called from three surfaces:
- ``src/findajob/triage/orchestrator.py`` — pre-scoring
- ``src/findajob/web/routes/config.py`` — after /config/ POST
- ``src/findajob/onboarding/injector.py`` — after paste-back

A page that saves one lever itself calls :func:`record_lever` instead, so the
row names who saved it and why; the next scan then sees the same hash.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import findajob.paths as _paths

_LEVERS: dict[str, str] = {
    "profile": "candidate_context/profile.md",
    "master_resume": "candidate_context/master_resume.md",
    "scorer_prompt": "config/roles/job_scorer.md",
    "resume_tailor_prompt": "config/roles/resume_tailor.md",
    "cover_letter_prompt": "config/roles/cover_letter_writer.md",
    "briefing_writer_prompt": "config/roles/briefing_writer.md",
    "outreach_drafter_prompt": "config/roles/outreach_drafter.md",
    "company_researcher_prompt": "config/roles/company_researcher.md",
    "queries": "config/jsearch_queries.txt",
    "excluded_employers": "config/excluded_employers.yaml",
    "feed_urls": "config/feed_urls.txt",
    "prefilter_rules": "config/prefilter_rules.yaml",
    "in_domain_patterns": "config/in_domain_patterns.yaml",
    "target_companies": "config/target_companies.md",
    "model_overrides": "config/model_overrides.yaml",
    "free_mode": "config/free_mode.yaml",
    "search_settings": "config/search_settings.yaml",
    "active_sources": "config/active_sources.txt",
}


def _hash_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (FileNotFoundError, OSError):
        return None


def _latest_hash(conn: sqlite3.Connection, lever: str) -> str | None:
    row = conn.execute(
        "SELECT content_hash FROM config_changes WHERE lever=? ORDER BY id DESC LIMIT 1",
        (lever,),
    ).fetchone()
    return row[0] if row else None


def detect_and_record(
    conn: sqlite3.Connection,
    *,
    changed_by: str = "manual",
    change_summary: str | None = None,
) -> list[str]:
    """Scan tracked levers and insert rows for any with changed hashes.

    Returns list of lever names that were recorded (empty if nothing changed).
    """
    recorded: list[str] = []
    base = Path(_paths.BASE)
    for lever, relpath in _LEVERS.items():
        current = _hash_file(base / relpath)
        if current is None:
            continue
        if current == _latest_hash(conn, lever):
            continue
        conn.execute(
            "INSERT INTO config_changes (lever, changed_by, change_summary, content_hash) VALUES (?, ?, ?, ?)",
            (lever, changed_by, change_summary, current),
        )
        conn.commit()
        recorded.append(lever)
    return recorded


def record_lever(
    conn: sqlite3.Connection,
    lever: str,
    *,
    changed_by: str,
    change_summary: str,
    base: Path | None = None,
    diff_summary: str | None = None,
) -> None:
    """Insert one ``config_changes`` row for ``lever`` with the hash of the file on disk now.

    For a save that knows exactly what it changed (the Models page): the row
    carries the saver and a summary, and its ``content_hash`` is the one
    :func:`detect_and_record` computes, so the next scan adds nothing for the
    lever. A missing or unreadable file records nothing, as in the scan.
    ``base`` defaults to ``findajob.paths.BASE``, read at call time. A
    ``diff_summary`` is stored in that column (the feed-board repair, #1473,
    stores its old and new address there as JSON); without it the row is
    written exactly as before. Raises ``ValueError`` for a lever that is not
    tracked.
    """
    if lever not in _LEVERS:
        raise ValueError(f"unknown config lever: {lever!r}")
    current = _hash_file((Path(_paths.BASE) if base is None else base) / _LEVERS[lever])
    if current is None:
        return
    if diff_summary is None:
        conn.execute(
            "INSERT INTO config_changes (lever, changed_by, change_summary, content_hash) VALUES (?, ?, ?, ?)",
            (lever, changed_by, change_summary, current),
        )
    else:
        conn.execute(
            "INSERT INTO config_changes (lever, changed_by, change_summary, content_hash, diff_summary)"
            " VALUES (?, ?, ?, ?, ?)",
            (lever, changed_by, change_summary, current, diff_summary),
        )
    conn.commit()
