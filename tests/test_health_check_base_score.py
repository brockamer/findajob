"""The target-company mis-score check reads the AI's base score (#1391)."""

from __future__ import annotations

import sqlite3

from findajob.db.migrate import apply_pending
from findajob.notifications.health_check import _low_scoring_rows


def _conn(tmp_path):
    c = sqlite3.connect(tmp_path / "p.db")
    c.row_factory = sqlite3.Row
    apply_pending(c)
    return c


def _job(c, jid, live, llm, scored_by="llm"):
    c.execute(
        "INSERT INTO jobs (id, fingerprint, url, source, title, company, stage, relevance_score, "
        "llm_relevance_score, scored_by) VALUES (?, ?, ?, 'test', 'Ops Lead', 'Northwind Co', 'scored', ?, ?, ?)",
        (jid, f"fp-{jid}", f"http://x/{jid}", live, llm, scored_by),
    )
    c.commit()


def test_lowered_row_is_not_listed_but_real_low_score_is(tmp_path):
    c = _conn(tmp_path)
    _job(c, "lowered", 6, 8)  # AI said 8, trial lowered to 6: not a mis-score
    _job(c, "real_low", 5, 5)
    rows = _low_scoring_rows(c, "2000-01-01")
    assert [(r["relevance_score"]) for r in rows] == [5]
