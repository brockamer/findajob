import sqlite3

import pytest

from findajob import analyze_feedback, filter_proposals
from findajob.db.migrate import apply_pending


@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = sqlite3.connect(tmp_path / "p.db")
    c.row_factory = sqlite3.Row
    apply_pending(c)
    c.commit()
    # Title-signal reasons that drive the miner.
    monkeypatch.setattr(
        analyze_feedback,
        "load_reject_reasons",
        lambda: (("Skills Mismatch",), frozenset({"Skills Mismatch"})),
    )
    yield c
    c.close()


def _seed_rejection(c, title, reason="Skills Mismatch", score=9):
    c.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
        "VALUES (?, ?, 'https://example.test/x', ?, 'Acme', 'test', 'rejected', ?)",
        (f"id-{title}", f"fp-{title}", title, score),
    )
    c.execute(
        "INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason) VALUES (?, ?, ?, ?, ?)",
        (f"id-{title}", title, "Acme", score, reason),
    )


def test_generate_inserts_pending_proposals(conn):
    for t in ("Fleet Readiness Manager", "Fleet Readiness Lead", "SFBA Fleet Readiness"):
        _seed_rejection(conn, t)
    conn.commit()

    n = filter_proposals.generate_proposals(conn)
    assert n >= 1
    rows = conn.execute("SELECT pattern, pattern_norm, status FROM filter_proposals").fetchall()
    assert any(r["pattern_norm"] == r["pattern"] for r in rows)
    assert all(r["status"] == "pending" for r in rows)
    assert any("fleet" in r["pattern"] for r in rows)


def test_generate_is_idempotent(conn):
    for t in ("Fleet Readiness Manager", "Fleet Readiness Lead", "SFBA Fleet Readiness"):
        _seed_rejection(conn, t)
    conn.commit()
    filter_proposals.generate_proposals(conn)
    before = conn.execute("SELECT COUNT(*) FROM filter_proposals").fetchone()[0]
    filter_proposals.generate_proposals(conn)
    after = conn.execute("SELECT COUNT(*) FROM filter_proposals").fetchone()[0]
    assert before == after  # INSERT OR IGNORE on pattern_norm


def test_preview_counts_active_matches_and_danger(conn):
    for t in ("Fleet Readiness Manager", "Fleet Readiness Lead", "SFBA Fleet Readiness"):
        _seed_rejection(conn, t)
    # An active, unactioned, high-score job the rule WOULD reject → danger.
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, source, title, company, relevance_score, stage) "
        "VALUES ('j1', 'fp-j1', 'https://example.com/j1', 'test', "
        "'Senior Fleet Readiness Director', 'Beta', 8, 'scored')"
    )
    conn.commit()
    filter_proposals.generate_proposals(conn)
    row = conn.execute(
        "SELECT preview_count, preview_danger_count FROM filter_proposals WHERE pattern LIKE '%fleet%readiness%'"
    ).fetchone()
    assert row["preview_count"] >= 1
    assert row["preview_danger_count"] >= 1


# ── lifecycle (#1559) ────────────────────────────────────────────────────────

_REGEX = r"\bfleet\s+readiness\b"


def _status(c, regex=_REGEX):
    return c.execute("SELECT status FROM filter_proposals WHERE pattern_norm=?", (regex,)).fetchone()["status"]


def _seed_three(c, extra=()):
    for t in ("Fleet Readiness Manager", "Fleet Readiness Lead", "SFBA Fleet Readiness", *extra):
        _seed_rejection(c, t)
    c.commit()


def _count(c):
    return c.execute("SELECT support_count FROM filter_proposals WHERE pattern_norm=?", (_REGEX,)).fetchone()[0]


def test_pending_row_is_refreshed_with_the_new_count(conn):
    _seed_three(conn)
    filter_proposals.generate_proposals(conn, profile_text="")
    before = _count(conn)
    _seed_rejection(conn, "Fleet Readiness Director")
    conn.commit()
    assert filter_proposals.generate_proposals(conn, profile_text="") == 0
    assert _count(conn) == before + 1 and _status(conn) == "pending"


def test_pending_row_that_is_no_longer_a_candidate_is_retired(conn):
    _seed_three(conn)
    filter_proposals.generate_proposals(conn, profile_text="")
    conn.execute("DELETE FROM feedback_log")  # empty candidates case
    conn.commit()
    filter_proposals.generate_proposals(conn, profile_text="")
    assert _status(conn) == "retired"


def test_pending_row_is_retired_by_the_target_role_guard(conn):
    _seed_three(conn)
    filter_proposals.generate_proposals(conn, profile_text="")
    filter_proposals.generate_proposals(conn, profile_text="## Target Roles\n- Fleet Readiness Manager\n")
    assert _status(conn) == "retired"


def test_retired_row_returns_when_it_qualifies_again(conn):
    _seed_three(conn)
    filter_proposals.generate_proposals(conn, profile_text="")
    filter_proposals.generate_proposals(conn, profile_text="## Target Roles\n- Fleet Readiness Manager\n")
    assert filter_proposals.generate_proposals(conn, profile_text="") >= 1
    assert _status(conn) == "pending"


def test_skipped_row_stays_skipped_on_an_equal_count(conn):
    _seed_three(conn)
    filter_proposals.generate_proposals(conn, profile_text="")
    pid = conn.execute("SELECT id FROM filter_proposals WHERE pattern_norm=?", (_REGEX,)).fetchone()[0]
    assert filter_proposals.skip_proposal(conn, pid)
    assert filter_proposals.generate_proposals(conn, profile_text="") == 0
    assert _status(conn) == "skipped"


def test_skipped_row_returns_only_on_a_higher_count(conn):
    _seed_three(conn)
    filter_proposals.generate_proposals(conn, profile_text="")
    pid = conn.execute("SELECT id FROM filter_proposals WHERE pattern_norm=?", (_REGEX,)).fetchone()[0]
    filter_proposals.skip_proposal(conn, pid)
    skipped_at = _count(conn)
    _seed_rejection(conn, "Fleet Readiness Director")
    conn.commit()
    assert filter_proposals.generate_proposals(conn, profile_text="") == 1
    assert _status(conn) == "pending" and _count(conn) == skipped_at + 1


@pytest.mark.parametrize("final", ["applied", "reverted"])
def test_applied_and_reverted_rows_are_never_touched(conn, final):
    _seed_three(conn)
    filter_proposals.generate_proposals(conn, profile_text="")
    conn.execute("UPDATE filter_proposals SET status=? WHERE pattern_norm=?", (final, _REGEX))
    conn.commit()
    before = tuple(conn.execute("SELECT * FROM filter_proposals WHERE pattern_norm=?", (_REGEX,)).fetchone())
    _seed_rejection(conn, "Fleet Readiness Director")
    conn.commit()
    filter_proposals.generate_proposals(conn, profile_text="")
    assert tuple(conn.execute("SELECT * FROM filter_proposals WHERE pattern_norm=?", (_REGEX,)).fetchone()) == before
    conn.execute("DELETE FROM feedback_log")
    conn.commit()
    filter_proposals.generate_proposals(conn, profile_text="")
    assert _status(conn) == final


def test_generate_holds_the_write_lock_while_it_reads_and_writes_the_queue(conn, tmp_path, monkeypatch):
    """#1559: an Apply from the web cannot land between the queue read and its write (it would be undone)."""
    for t in ("Fleet Readiness Manager", "Fleet Readiness Lead", "SFBA Fleet Readiness"):
        _seed_rejection(conn, t)
    conn.commit()
    real_preview = filter_proposals._preview
    seen: list[str] = []

    def preview_while_another_writer_tries(regex, jobs):
        other = sqlite3.connect(tmp_path / "p.db", timeout=0)
        try:
            other.execute("UPDATE filter_proposals SET status = status")
            other.commit()
            seen.append("wrote")
        except sqlite3.OperationalError as exc:
            seen.append(str(exc))
        finally:
            other.close()
        return real_preview(regex, jobs)

    monkeypatch.setattr(filter_proposals, "_preview", preview_while_another_writer_tries)
    filter_proposals.generate_proposals(conn)
    assert seen and all(s == "database is locked" for s in seen)
    assert not conn.in_transaction


def test_generate_rolls_back_and_logs_nothing_when_the_sync_fails(conn, monkeypatch):
    for t in ("Fleet Readiness Manager", "Fleet Readiness Lead", "SFBA Fleet Readiness"):
        _seed_rejection(conn, t)
    conn.commit()
    logged: list[str] = []
    monkeypatch.setattr(filter_proposals, "log_event", lambda name, **_: logged.append(name))

    def boom(regex, jobs):
        raise RuntimeError("boom")

    monkeypatch.setattr(filter_proposals, "_preview", boom)
    with pytest.raises(RuntimeError):
        filter_proposals.generate_proposals(conn)
    assert conn.execute("SELECT COUNT(*) FROM filter_proposals").fetchone()[0] == 0
    assert logged == []
    assert not conn.in_transaction
