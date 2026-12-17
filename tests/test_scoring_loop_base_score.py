"""Base-score and lowered helpers: the Python and SQL forms must agree."""

import sqlite3

import pytest

from findajob.scoring_loop import BASE_SCORE_SQL, LOWERED_SQL, base_score, is_lowered

CASES = [
    # (relevance, llm, scored_by, base, lowered)
    (7, None, "llm", 7, False),  # NULL llm gives relevance
    (None, None, "llm", None, False),  # both NULL gives None
    (None, None, "operator", None, False),
    (6, 8, "llm", 8, True),  # lowered 6/8 gives 8
    (8, 6, "llm", 8, False),  # raised, not lowered
    (7, 7, "llm", 7, False),
    (1, 8, "prefilter_stage1", 1, False),  # stale llm ignored
    (8, 5, "operator", 8, False),
    (None, 5, "llm", 5, False),  # relevance NULL: llm only
    (6, None, "llm", 6, False),
]


@pytest.mark.parametrize("rel,llm,by,base,lowered", CASES)
def test_python_forms(rel, llm, by, base, lowered):
    assert base_score(rel, llm, by) == base
    assert is_lowered(rel, llm, by) is lowered


def test_sql_matches_python():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE j (id INTEGER, relevance_score INT, llm_relevance_score INT, scored_by TEXT)")
    for i, (rel, llm, by, _b, _l) in enumerate(CASES):
        db.execute("INSERT INTO j VALUES (?,?,?,?)", (i, rel, llm, by))
    rows = db.execute(f"SELECT id, {BASE_SCORE_SQL('j')}, {LOWERED_SQL('j')} FROM j ORDER BY id").fetchall()
    assert len(rows) == len(CASES)
    for (i, b, lw), (_r, _l, _by, base, lowered) in zip(rows, CASES, strict=True):
        assert b == base, i
        assert bool(lw) is lowered, i


def test_lowered_sql_is_never_null():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE j (relevance_score INT, llm_relevance_score INT, scored_by TEXT)")
    db.execute("INSERT INTO j VALUES (NULL, 8, 'llm')")
    db.execute("INSERT INTO j VALUES (6, 8, NULL)")
    assert [r[0] for r in db.execute(f"SELECT {LOWERED_SQL('j')} FROM j")] == [0, 0]
    assert db.execute(f"SELECT count(*) FROM j WHERE NOT {LOWERED_SQL('j')}").fetchone()[0] == 2
