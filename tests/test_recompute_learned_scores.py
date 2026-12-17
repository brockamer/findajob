"""recompute() and scripts/recompute_learned_scores.py (#1391 Task 4)."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob import audit
from findajob.scoring_loop import recompute, run_shadow_pass
from tests.conftest import init_test_db

SCOPES = {"Skills Mismatch": "role"}
PROFILE = "## Target Role(s)\n\nGrant Writer\n"


def _seed(db: Path, lowered: bool = True) -> None:
    conn = sqlite3.connect(db)
    cols = (
        "(id, fingerprint, url, title, company, source, stage, score_status, scored_by, "
        "relevance_score, llm_relevance_score, reject_reason)"
    )
    conn.execute(
        f"INSERT INTO jobs {cols} VALUES ('j1', 'fp-j1', 'https://e.com/j1', 'Grant Writer', 'Northwind', "
        f"'manual', 'scored', 'scored', 'llm', {5 if lowered else 8}, 8, '')"
    )
    conn.commit()
    conn.close()


@pytest.fixture
def db(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    _seed(path)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    return path


def _log(tmp_path: Path) -> list[dict]:
    return [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines() if x.strip()]


def test_off_restores_and_logs_at_and_restored(db, tmp_path) -> None:
    conn = sqlite3.connect(db)
    s = recompute(conn, mode="off", profile_text=PROFILE, scopes=SCOPES, now=datetime.now(UTC), at="web")
    assert (s.restored, s.lowered) == (1, 0)
    assert conn.execute("SELECT relevance_score FROM jobs").fetchone()[0] == 8
    ev = [e for e in _log(tmp_path) if e["event"] == "learned_recompute_complete"][0]
    assert ev["at"] == "web" and ev["restored"] == 1 and ev["mode"] == "off"


def test_shadow_restores_then_writes_evidence_with_at(db, tmp_path) -> None:
    conn = sqlite3.connect(db)
    recompute(conn, mode="shadow", profile_text=PROFILE, scopes=SCOPES, now=datetime.now(UTC), at="command")
    assert conn.execute("SELECT relevance_score, shadow_evidence FROM jobs").fetchone()[0] == 8
    done = [e for e in _log(tmp_path) if e["event"] == "shadow_pass_complete"]
    assert done and done[0]["at"] == "command"


def test_shadow_restores_before_it_reads_the_history(db, monkeypatch) -> None:
    from findajob import scoring_loop

    order: list[str] = []
    real_load, real_restore = scoring_loop.load_history, scoring_loop.restore_llm_scores
    monkeypatch.setattr(scoring_loop, "load_history", lambda *a, **k: (order.append("load"), real_load(*a, **k))[1])
    monkeypatch.setattr(scoring_loop, "restore_llm_scores", lambda c: (order.append("restore"), real_restore(c))[1])
    recompute(sqlite3.connect(db), mode="shadow", profile_text=PROFILE, scopes=SCOPES, now=datetime.now(UTC), at="end")
    # A failing history read or a bad profile can stop the evidence pass, never the restore.
    assert order == ["restore", "load"]


def _unreadable_scopes() -> dict[str, str]:
    raise ValueError("scorer_scope: 'Skills Mismatch' has an unknown scope")


def _missing_profile() -> str:
    raise FileNotFoundError("profile.md")


def test_off_restores_without_reading_the_profile_or_the_scopes(db) -> None:
    conn = sqlite3.connect(db)
    s = recompute(
        conn, mode="off", profile_text=_missing_profile, scopes=_unreadable_scopes, now=datetime.now(UTC), at="start"
    )
    assert s.restored == 1
    assert conn.execute("SELECT relevance_score FROM jobs").fetchone()[0] == 8


def test_shadow_restores_even_when_the_scopes_cannot_be_read(db) -> None:
    conn = sqlite3.connect(db)
    with pytest.raises(ValueError):
        recompute(conn, mode="shadow", profile_text=PROFILE, scopes=_unreadable_scopes, now=datetime.now(UTC), at="end")
    assert sqlite3.connect(db).execute("SELECT relevance_score FROM jobs").fetchone()[0] == 8


def test_run_shadow_pass_rejects_off(db) -> None:
    conn = sqlite3.connect(db)
    with pytest.raises(ValueError):
        run_shadow_pass(conn, None, mode="off")  # type: ignore[arg-type]


def test_recompute_does_not_swallow(db, monkeypatch) -> None:
    from findajob import scoring_loop

    def boom(*a, **k):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(scoring_loop, "load_history", boom)
    with pytest.raises(sqlite3.OperationalError):
        recompute(sqlite3.connect(db), mode="on", profile_text=PROFILE, scopes=SCOPES, now=datetime.now(UTC), at="web")


def _script(tmp_path, monkeypatch, db):
    spec = importlib.util.spec_from_file_location(
        "recompute_learned_scores", Path(__file__).parent.parent / "scripts" / "recompute_learned_scores.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE)
    monkeypatch.setattr(mod, "DB_PATH", str(db))
    monkeypatch.setattr(mod, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(mod, "load_env", lambda: None)
    monkeypatch.setattr(mod, "load_scorer_scopes", lambda: SCOPES)
    return mod


def test_script_off_restores_and_prints(db, tmp_path, monkeypatch, capsys) -> None:
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "off")
    assert mod.main([]) == 0
    out = capsys.readouterr().out
    assert "Put back: 1" in out and "Still ranked lower: 0" in out
    assert sqlite3.connect(db).execute("SELECT relevance_score FROM jobs").fetchone()[0] == 8


def test_script_dry_run_writes_nothing(db, tmp_path, monkeypatch, capsys) -> None:
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "off")
    assert mod.main(["--dry-run"]) == 0
    assert "Put back: 1" in capsys.readouterr().out
    assert sqlite3.connect(db).execute("SELECT relevance_score FROM jobs").fetchone()[0] == 5


def test_script_error_exits_1(db, tmp_path, monkeypatch, capsys) -> None:
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    monkeypatch.setattr(mod, "PROFILE_PATH", str(tmp_path / "missing.md"))
    assert mod.main([]) == 1


@pytest.mark.parametrize("broken", ["profile", "scopes"])
def test_script_off_restores_with_a_missing_profile_or_bad_scopes(db, tmp_path, monkeypatch, capsys, broken) -> None:
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "off")
    if broken == "profile":
        monkeypatch.setattr(mod, "PROFILE_PATH", str(tmp_path / "missing.md"))
    else:
        monkeypatch.setattr(mod, "load_scorer_scopes", _unreadable_scopes)
    assert mod.main([]) == 0
    assert "Put back: 1" in capsys.readouterr().out
    assert _rel(db) == 8


def test_script_shadow_restores_before_a_bad_scope_stops_it(db, tmp_path, monkeypatch, capsys) -> None:
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "shadow")
    monkeypatch.setattr(mod, "load_scorer_scopes", _unreadable_scopes)
    assert mod.main([]) == 1
    assert _rel(db) == 8


def _rel(db):
    return sqlite3.connect(db).execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()[0]


def _add_rejects(db):
    c = sqlite3.connect(db)
    cols = (
        "(id, fingerprint, url, title, company, source, stage, score_status, scored_by, "
        "relevance_score, llm_relevance_score, reject_reason)"
    )
    for jid, co in (("r1", "Riverbend"), ("r2", "Copperline"), ("r3", "Maple")):
        c.execute(
            f"INSERT INTO jobs {cols} VALUES (?, ?, ?, 'Grant Writer', ?, 'manual', 'rejected', 'scored', 'llm', 3, 3, "
            "'Skills Mismatch')",
            (jid, f"fp-{jid}", f"https://e.com/{jid}", co),
        )
        c.execute(
            "INSERT INTO feedback_log (job_id, title, company, reject_reason, created_at) "
            "VALUES (?, 'Grant Writer', ?, 'Skills Mismatch', datetime('now', '-5 days'))",
            (jid, co),
        )
    c.execute("UPDATE jobs SET relevance_score = 8 WHERE id='j1'")
    c.commit()
    c.close()


def test_script_on_counts_lowered_and_raised_separately(db, tmp_path, monkeypatch, capsys) -> None:
    _add_rejects(db)
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    assert mod.main([]) == 0
    assert "Ranked lower: 1. Put back: 0. Still ranked lower: 1." in capsys.readouterr().out
    assert _rel(db) == 6
    # The evidence goes away: the reject rows are removed, so the job is raised back.
    c = sqlite3.connect(db)
    c.execute("DELETE FROM feedback_log")
    c.commit()
    c.close()
    assert mod.main([]) == 0
    assert "Ranked lower: 0. Put back: 1. Still ranked lower: 0." in capsys.readouterr().out
    assert _rel(db) == 8


def test_script_dry_run_in_on_writes_nothing(db, tmp_path, monkeypatch, capsys) -> None:
    _add_rejects(db)
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    assert mod.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Dry run, nothing saved. Ranked lower: 1. Put back: 0. Still ranked lower: 1." in out
    assert _rel(db) == 8
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_script_shadow_counts_put_back_only(db, tmp_path, monkeypatch, capsys) -> None:
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "shadow")
    assert mod.main([]) == 0
    assert "Ranked lower: 0. Put back: 1. Still ranked lower: 0." in capsys.readouterr().out


def test_dry_run_logs_no_event_and_opens_read_only(db, tmp_path, monkeypatch, capsys) -> None:
    mod = _script(tmp_path, monkeypatch, db)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "shadow")
    seen: dict = {}
    real = mod.connect
    monkeypatch.setattr(mod, "connect", lambda *a, **k: (seen.update(k), real(*a, **k))[1])
    assert mod.main(["--dry-run"]) == 0
    assert seen["ro"] is True
    assert not (tmp_path / "events.jsonl").exists() or _log(tmp_path) == []
    assert _rel(db) == 5
