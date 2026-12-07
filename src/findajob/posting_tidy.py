"""Tidy a job posting once, with a small model, the first time someone opens it (#1512).

``jobs.jd_clean_md`` holds the Markdown a model laid out from ``jobs.raw_jd_text`` and
``jobs.jd_clean_key`` the :func:`findajob.posting_format.cache_key` of the text it was made from.
A row whose key is current and whose copy is NULL means a tidy was tried and gave no usable
result: it is never tried again for that text. The key is checked when the copy is read, so no
writer of ``raw_jd_text`` has to change.

"At most once" is one conditional UPDATE, :func:`claim`, committed before the model is called.
Only the caller whose UPDATE changed a row makes the call, so two tabs cannot both pay.

No event or log line in this module carries posting text.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from findajob import posting_format


def _field(row: sqlite3.Row | Mapping[str, object], name: str) -> object:
    return row[name]


def cached_md(row: sqlite3.Row | Mapping[str, object]) -> str | None:
    """The tidied Markdown for this row's current text, or ``None`` (no copy, or the text changed)."""
    md = _field(row, "jd_clean_md")
    if not isinstance(md, str) or not md.strip():
        return None
    raw = _field(row, "raw_jd_text")
    if _field(row, "jd_clean_key") != posting_format.cache_key(raw if isinstance(raw, str) else None):
        return None
    return md


def has_attempt(row: sqlite3.Row | Mapping[str, object]) -> bool:
    """True when a tidy was claimed for this row's current text, whether or not it gave a copy."""
    raw = _field(row, "raw_jd_text")
    return _field(row, "jd_clean_key") == posting_format.cache_key(raw if isinstance(raw, str) else None)


def claim(conn: sqlite3.Connection, job_id: str, key: str) -> bool:
    """Take the one attempt for ``key``. True for exactly one caller; committed before it returns."""
    cur = conn.execute(
        "UPDATE jobs SET jd_clean_key = ?, jd_clean_md = NULL"
        " WHERE id = ? AND (jd_clean_key IS NULL OR jd_clean_key != ?)",
        (key, job_id, key),
    )
    conn.commit()
    return cur.rowcount == 1


def store(conn: sqlite3.Connection, job_id: str, key: str, md: str) -> bool:
    """Save the tidied copy, only while ``key`` is still the row's claim and no copy is stored."""
    cur = conn.execute(
        "UPDATE jobs SET jd_clean_md = ? WHERE id = ? AND jd_clean_key = ? AND jd_clean_md IS NULL",
        (md, job_id, key),
    )
    conn.commit()
    return cur.rowcount == 1


def release(conn: sqlite3.Connection, job_id: str, key: str) -> bool:
    """Give the attempt back so a later open tries again. Frees only an unfinished claim with this key."""
    cur = conn.execute(
        "UPDATE jobs SET jd_clean_key = NULL WHERE id = ? AND jd_clean_key = ? AND jd_clean_md IS NULL",
        (job_id, key),
    )
    conn.commit()
    return cur.rowcount == 1
