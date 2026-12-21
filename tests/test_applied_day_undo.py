"""An undo back to ``applied`` keeps the day the job entered it; a real re-apply moves it (#1544).

Drives the real gate functions in ``findajob.actions`` on a migrated database; the original
apply row is seeded 15 days back so the undo (written "now") would show as a different day.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.web import decide, new_matches, next_steps
from tests.job_page_seed import add_stage, make_base, seed_job

NOW = datetime.now(UTC)
TODAY = NOW.date()
APPLY_DAY = TODAY - timedelta(days=15)


def _at(days_ago: int) -> str:
    return f"{(TODAY - timedelta(days=days_ago)).isoformat()} 12:00:00"


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = make_base(tmp_path, monkeypatch)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))

    class _FakePopen:
        pid = 99999

        def __init__(self, *_a, **_kw):
            pass

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return path


@pytest.fixture()
def db(base: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _seed(base: Path, fp: str, stage: str, history: list[tuple[str, str, int]], **cols: object) -> str:
    """A job at ``stage`` with stage rows ``(old, new, days_ago)``."""
    job_id = seed_job(base, fingerprint=fp, stage=stage, stage_updated=_at(1), **cols)
    for old, new, days in history:
        add_stage(base, job_id, new, at=_at(days), old=old)
    return job_id


def _assert_day(db: sqlite3.Connection, fp: str, day) -> None:
    assert decide.applied_days(db)[fp] == day
    assert decide._applied_day(db, fp, None) == day


# (stage the job sits at, history after the apply row, gate that undoes it, stage after)
UNDOS: list[tuple[str, list[tuple[str, str, int]], Callable[[sqlite3.Connection, str], actions.ActionResult]]] = [
    ("interview", [("applied", "interview", 5)], actions.request_un_interview),
    ("withdrawn", [("applied", "withdrawn", 5)], actions.request_un_withdraw),
    ("not_selected", [("applied", "not_selected", 5)], actions.request_un_not_selected),
    ("withdrawn_fallback", [("applied", "withdrawn_fallback", 5)], actions.request_promote_from_fallback),
]


@pytest.mark.parametrize(("stage", "extra", "gate"), UNDOS, ids=["interview", "withdrawn", "not_selected", "fallback"])
def test_undo_back_to_applied_keeps_the_original_day(
    base: Path, db: sqlite3.Connection, stage: str, extra: list, gate: Callable
) -> None:
    _seed(base, "u1", stage, [("materials_drafted", "applied", 15), *extra])
    result = gate(db, "u1")
    assert result.stage == "applied"
    _assert_day(db, "u1", APPLY_DAY)


def test_interview_then_un_interview_through_the_real_gates_keeps_the_no_reply_clock(
    base: Path, db: sqlite3.Connection
) -> None:
    _seed(base, "gate", "applied", [("materials_drafted", "applied", 15)])
    _seed(base, "other", "scored", [], company="Lakeside Supply")
    assert actions.request_interview(db, "gate").stage == "interview"
    assert actions.request_un_interview(db, "gate").stage == "applied"
    _assert_day(db, "gate", APPLY_DAY)
    cards = next_steps.no_reply_steps(db, new_matches.kept_briefing_fingerprints(db), TODAY)
    (card,) = [c for c in cards if c.key == "gate"]
    assert "15 days" in card.title


def test_applied_before_line_uses_the_original_day(base: Path, db: sqlite3.Connection) -> None:
    _seed(base, "old", "interview", [("materials_drafted", "applied", 15), ("applied", "interview", 5)])
    assert actions.request_un_interview(db, "old").stage == "applied"
    _seed(base, "new", "scored", [])
    row = db.execute("SELECT * FROM jobs WHERE fingerprint='new'").fetchone()
    assert decide.applied_before_line(db, row, today=TODAY).endswith("15 days ago.")


def test_apply_unapply_apply_moves_the_day_to_the_second_apply(base: Path, db: sqlite3.Connection) -> None:
    _seed(base, "re", "scored", [])
    assert actions.request_apply(db, "re").stage == "applied"
    assert actions.request_un_apply(db, "re").outcome == "done"
    # Age the first apply past the undo window; the second apply is a real re-apply.
    db.execute("UPDATE audit_log SET changed_at=? WHERE field_changed='stage' AND new_value='applied'", (_at(15),))
    db.commit()
    assert actions.request_apply(db, "re").stage == "applied"
    _assert_day(db, "re", datetime.now(UTC).date())  # the re-apply is written "now"


def test_reject_unreject_apply_restarts_the_day(base: Path, db: sqlite3.Connection) -> None:
    # Un-reject lands on ``scored`` (not ``applied``), so the next Apply is a real re-apply.
    _seed(base, "rj", "rejected", [("materials_drafted", "applied", 15), ("applied", "rejected", 10)])
    assert actions.request_un_reject(db, "rj").stage == "scored"
    assert actions.request_apply(db, "rj").stage == "applied"
    _assert_day(db, "rj", datetime.now(UTC).date())  # the re-apply is written "now"


def test_bulk_equals_per_job_across_a_mixed_set(base: Path, db: sqlite3.Connection) -> None:
    _seed(base, "m1", "applied", [("materials_drafted", "applied", 20)])
    _seed(base, "m2", "interview", [("materials_drafted", "applied", 18), ("applied", "interview", 9)])
    _seed(
        base,
        "m3",
        "applied",
        [
            ("materials_drafted", "applied", 30),
            ("applied", "withdrawn", 20),
            ("withdrawn", "scored", 15),
            ("scored", "applied", 3),
        ],
    )
    _seed(base, "m4", "scored", [])
    assert actions.request_un_interview(db, "m2").stage == "applied"
    bulk = decide.applied_days(db)
    assert set(bulk) == {"m1", "m2", "m3"}
    for fp in ("m1", "m2", "m3", "m4"):
        assert decide._applied_day(db, fp, None) == bulk.get(fp)
    assert bulk["m3"] == TODAY - timedelta(days=3)


def test_a_job_with_an_applied_row_but_an_odd_path_still_gets_a_day(base: Path, db: sqlite3.Connection) -> None:
    # The path ends before applied (an undo cut it): falls back to the newest row into applied.
    job_id = _seed(base, "odd", "scored", [("scored", "applied", 12), ("applied", "scored", 11)])
    assert decide.applied_days(db)["odd"] == TODAY - timedelta(days=12)
    assert actions.applied_entry_times(db, [job_id]) == {job_id: _at(12)}


def test_an_applied_step_with_no_time_falls_back_to_the_newest_row_into_applied(
    base: Path, db: sqlite3.Connection
) -> None:
    # No row into applied before the interview (an old import): the path starts at applied with
    # no time, so the day is the newest row into applied, here the undo's. No better date exists.
    job_id = _seed(base, "legacy", "applied", [("applied", "interview", 20), ("interview", "applied", 3)])
    assert actions.applied_entry_times(db, [job_id]) == {job_id: _at(3)}
    assert actions.applied_entry_times(db, []) == {}


def test_applied_days_runs_a_bounded_number_of_statements(base: Path, db: sqlite3.Connection) -> None:
    def count() -> int:
        seen: list[str] = []
        db.set_trace_callback(seen.append)
        decide.applied_days(db)
        db.set_trace_callback(None)
        return len(seen)

    _seed(base, "q0", "applied", [("materials_drafted", "applied", 15)])
    one = count()
    for i in range(1, 50):
        _seed(base, f"q{i}", "applied", [("materials_drafted", "applied", 15)])
    assert count() == one
    assert one <= 2
