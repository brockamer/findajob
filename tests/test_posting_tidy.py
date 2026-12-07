"""#1512: the cache of one tidied copy per posting text, and the call that fills it."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import posting_format, posting_tidy
from tests.conftest import init_test_db

RAW = "About the role\n\nWe plan the weekly stock levels for four warehouses.\n"
MD = "## About the role\n\nWe plan the weekly stock levels for four warehouses.\n"


@pytest.fixture
def conn(tmp_path: Path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(str(db))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _job(conn: sqlite3.Connection, raw: str = RAW, *, job_id: str = "j1", synthetic: int = 0) -> str:
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, title, company, location, source, url, stage, raw_jd_text, synthetic)"
        " VALUES (?, ?, 'T', 'C', 'L', 's', '', 'scored', ?, ?)",
        (job_id, f"fp-{job_id}", raw, synthetic),
    )
    conn.commit()
    return job_id


def _row(conn: sqlite3.Connection, job_id: str = "j1") -> sqlite3.Row:
    return conn.execute(
        "SELECT raw_jd_text, jd_clean_md, jd_clean_key, synthetic FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()


# --------------------------------------------------------------------------- B6: the cache


def test_cache_key_names_the_version_and_the_stripped_text() -> None:
    key = posting_format.cache_key(RAW)
    assert key.startswith(f"{posting_format.FORMAT_VERSION}:")
    assert key == posting_format.cache_key("\n  " + RAW + "  \n")
    assert key != posting_format.cache_key(RAW + "More.")
    assert posting_format.cache_key(None) == posting_format.cache_key("")


def test_a_second_claim_for_the_same_key_fails(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    assert posting_tidy.claim(conn, "j1", key) is True
    assert posting_tidy.claim(conn, "j1", key) is False


def test_claim_is_committed_before_the_call(conn: sqlite3.Connection, tmp_path: Path) -> None:
    _job(conn)
    assert posting_tidy.claim(conn, "j1", posting_format.cache_key(RAW))
    other = sqlite3.connect(str(tmp_path / "pipeline.db"))
    try:
        assert other.execute("SELECT jd_clean_key FROM jobs WHERE id = 'j1'").fetchone()[0] == (
            posting_format.cache_key(RAW)
        )
    finally:
        other.close()


def test_store_then_cached_md_returns_the_copy(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    assert posting_tidy.claim(conn, "j1", key)
    assert posting_tidy.cached_md(_row(conn)) is None  # claimed, nothing stored yet
    assert posting_tidy.store(conn, "j1", key, MD) is True
    assert posting_tidy.cached_md(_row(conn)) == MD


def test_a_changed_posting_misses_the_cache_and_can_be_claimed_again(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    posting_tidy.claim(conn, "j1", key)
    posting_tidy.store(conn, "j1", key, MD)
    conn.execute("UPDATE jobs SET raw_jd_text = ? WHERE id = 'j1'", (RAW + "A new paragraph.\n",))
    conn.commit()
    row = _row(conn)
    assert posting_tidy.cached_md(row) is None
    assert posting_tidy.has_attempt(row) is False
    new_key = posting_format.cache_key(row["raw_jd_text"])
    assert posting_tidy.claim(conn, "j1", new_key) is True


def test_a_new_format_version_invalidates(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    posting_tidy.claim(conn, "j1", key)
    posting_tidy.store(conn, "j1", key, MD)
    assert posting_tidy.cached_md(_row(conn)) == MD
    monkeypatch.setattr(posting_format, "FORMAT_VERSION", posting_format.FORMAT_VERSION + 1)
    assert posting_tidy.cached_md(_row(conn)) is None
    assert posting_tidy.has_attempt(_row(conn)) is False
    assert posting_tidy.claim(conn, "j1", posting_format.cache_key(RAW)) is True


def test_has_attempt_is_true_for_a_claim_with_no_copy(conn: sqlite3.Connection) -> None:
    _job(conn)
    assert posting_tidy.has_attempt(_row(conn)) is False
    posting_tidy.claim(conn, "j1", posting_format.cache_key(RAW))
    assert posting_tidy.has_attempt(_row(conn)) is True


def test_release_frees_only_an_unfinished_claim_with_the_same_key(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    posting_tidy.claim(conn, "j1", key)
    assert posting_tidy.release(conn, "j1", "1:someotherkey") is False
    assert _row(conn)["jd_clean_key"] == key
    assert posting_tidy.release(conn, "j1", key) is True
    assert _row(conn)["jd_clean_key"] is None
    assert posting_tidy.claim(conn, "j1", key) is True


def test_release_never_frees_a_finished_copy(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    posting_tidy.claim(conn, "j1", key)
    posting_tidy.store(conn, "j1", key, MD)
    assert posting_tidy.release(conn, "j1", key) is False
    assert posting_tidy.cached_md(_row(conn)) == MD


def test_store_writes_only_while_the_key_is_still_ours(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    assert posting_tidy.store(conn, "j1", key, MD) is False  # never claimed
    posting_tidy.claim(conn, "j1", key)
    assert posting_tidy.store(conn, "j1", "1:someotherkey", MD) is False
    assert _row(conn)["jd_clean_md"] is None
    assert posting_tidy.store(conn, "j1", key, MD) is True
