"""Chained undos unwind the stage history instead of looping (#1481, #1362).

Every undo restores the stage the job held before it *first* entered its current
stage in its current run. A row written by an earlier undo is a step back, not a
new entry, so a chain of undos walks back one step at a time.

The tests run the gate functions the board, the job page and the materials page
call, on a migrated database.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from tests.conftest import init_test_db


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))

    class _FakePopen:
        pid = 99999

        def __init__(self, *_a, **_kw):
            pass

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    (tmp_path / "companies").mkdir()
    return tmp_path


@pytest.fixture()
def db(root: Path) -> sqlite3.Connection:
    path = root / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _job(db: sqlite3.Connection, stage: str, *, folder: Path | None = None) -> str:
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, relevance_score) "
        "VALUES ('id_fp', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, 7)",
        (stage, str(folder) if folder is not None else None),
    )
    db.commit()
    return "id_fp"


def _history(db: sqlite3.Connection, job_id: str, stages: list[str], *, oldest_age: int = 3600) -> None:
    """Seed one stage row per step, oldest first, each a minute apart."""
    for i, (old, new) in enumerate(zip(stages, stages[1:], strict=False)):
        db.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
            "VALUES (?, 'stage', ?, ?, datetime('now', ?))",
            (job_id, old, new, f"-{oldest_age - 60 * i} seconds"),
        )
    db.commit()


def _stage(db: sqlite3.Connection) -> str:
    return db.execute("SELECT stage FROM jobs WHERE id='id_fp'").fetchone()[0]


# ── the chains in the issue ──────────────────────────────────────────────────


def test_un_withdraw_then_un_interview_ends_at_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "withdrawn")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "withdrawn"])

    assert actions.request_un_withdraw(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"
    assert _stage(db) == "applied"


def test_un_not_selected_then_un_interview_ends_at_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "not_selected")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "not_selected"])

    assert actions.request_un_not_selected(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"
    assert _stage(db) == "applied"


def test_promote_from_fallback_then_un_interview_ends_at_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "withdrawn_fallback")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "withdrawn_fallback"])

    assert actions.request_promote_from_fallback(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"
    assert _stage(db) == "applied"


def test_promote_from_fallback_after_mark_as_fallback_skips_withdrawn_then_unwinds(db: sqlite3.Connection) -> None:
    job_id = _job(db, "withdrawn_fallback")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "withdrawn", "withdrawn_fallback"])

    assert actions.request_promote_from_fallback(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"


# ── histories that are already looping in a live database ──────────────────────


def test_a_job_that_already_looped_unwinds_on_the_next_undo(db: sqlite3.Connection) -> None:
    """Rows the old lookup wrote: withdrawn → interview → withdrawn → interview."""
    job_id = _job(db, "interview")
    _history(
        db,
        job_id,
        ["materials_drafted", "applied", "interview", "withdrawn", "interview", "withdrawn", "interview"],
    )

    assert actions.request_un_interview(db, "fp").stage == "applied"


# ── re-entry and plain histories keep today's answer ─────────────────────────


def test_plain_un_interview_restores_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "interview")
    _history(db, job_id, ["materials_drafted", "applied", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_interview_reached_again_after_an_undo_restores_the_stage_before_it(db: sqlite3.Connection) -> None:
    job_id = _job(db, "interview")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "applied", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_un_interview_from_response_received(db: sqlite3.Connection) -> None:
    job_id = _job(db, "interview")
    _history(db, job_id, ["applied", "response_received", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "response_received"


def test_no_history_falls_back_to_applied(db: sqlite3.Connection) -> None:
    _job(db, "interview")

    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_a_broken_chain_still_answers(db: sqlite3.Connection) -> None:
    """A row whose old value does not match the stage before it (a data fix, a lost row)."""
    job_id = _job(db, "withdrawn")
    _history(db, job_id, ["materials_drafted", "applied"], oldest_age=3600)
    _history(db, job_id, ["interview", "withdrawn"], oldest_age=1800)

    assert actions.request_un_withdraw(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_a_history_whose_first_row_has_no_old_value(db: sqlite3.Connection) -> None:
    job_id = _job(db, "interview")
    db.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
        "VALUES (?, 'stage', NULL, 'applied', datetime('now', '-3600 seconds'))",
        (job_id,),
    )
    db.commit()
    _history(db, job_id, ["applied", "interview"], oldest_age=1800)

    assert actions.request_un_interview(db, "fp").stage == "applied"


# ── Undo Applied: the 30-second window and the sent-materials snapshots ──────


def test_un_interview_back_to_applied_does_not_reopen_the_undo_apply_window(db: sqlite3.Connection, root: Path) -> None:
    """The window keys on the row that entered applied, not on the row an undo wrote."""
    folder = root / "companies" / "_applied" / "Acme_Sr_Ops_2026-05-13_120000"
    folder.mkdir(parents=True)
    snapshot = folder / "Resume.applied-2026-05-13.md"
    snapshot.write_text("sent")
    job_id = _job(db, "interview", folder=folder)
    _history(db, job_id, ["materials_drafted", "applied", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "applied"
    assert actions.undo_apply_open(db, job_id) is False
    assert actions.request_un_apply(db, "fp").outcome == "undo_expired"

    assert _stage(db) == "applied"
    assert snapshot.read_text() == "sent"
    assert folder.is_dir()


def test_undo_apply_window_is_open_right_after_apply(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["materials_drafted", "applied"], oldest_age=5)

    assert actions.undo_apply_open(db, job_id) is True


def test_undo_apply_window_is_open_after_apply_un_apply_apply(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    db.executemany(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
        "VALUES (?, 'stage', ?, ?, datetime('now', ?))",
        [
            (job_id, "materials_drafted", "applied", "-20 seconds"),
            (job_id, "applied", "materials_drafted", "-15 seconds"),
            (job_id, "materials_drafted", "applied", "-5 seconds"),
        ],
    )
    db.commit()

    assert actions.undo_apply_open(db, job_id) is True
    assert actions.request_un_apply(db, "fp").stage == "materials_drafted"


def test_undo_apply_window_is_closed_after_40_seconds(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["materials_drafted", "applied"], oldest_age=40)

    assert actions.undo_apply_open(db, job_id) is False


def test_un_apply_restores_the_stage_before_the_entry_into_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["scored", "briefing_ready"], oldest_age=600)
    _history(db, job_id, ["briefing_ready", "applied"], oldest_age=10)

    assert actions.request_un_apply(db, "fp").stage == "briefing_ready"


def test_un_interview_after_a_click_on_interview_from_offer_returns_to_offer(db: sqlite3.Connection) -> None:
    """offer → interview is a new interview, not an undo: Offer has no Undo."""
    job_id = _job(db, "interview")
    _history(db, job_id, ["applied", "interview", "offer", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "offer"


def test_a_prep_reset_keeps_the_stage_before_apply(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["scored", "prep_in_progress", "scored", "prep_in_progress", "briefing_ready"], oldest_age=600)
    _history(db, job_id, ["briefing_ready", "applied"], oldest_age=5)

    assert actions.undo_apply_open(db, job_id) is True
    assert actions.request_un_apply(db, "fp").stage == "briefing_ready"


@pytest.mark.parametrize(
    ("start", "undo"),
    [
        ("interview", actions.request_un_interview),
        ("withdrawn", actions.request_un_withdraw),
        ("not_selected", actions.request_un_not_selected),
        ("withdrawn_fallback", actions.request_promote_from_fallback),
    ],
)
def test_an_undo_that_falls_back_to_applied_does_not_open_the_undo_apply_window(
    db: sqlite3.Connection, root: Path, start: str, undo
) -> None:
    """No apply row at all: the undo writes the first ``applied`` itself, and Undo Applied stays shut."""
    folder = root / "companies" / "_applied" / "Acme_Sr_Ops_2026-05-13_120000"
    folder.mkdir(parents=True)
    snapshot = folder / "Resume.applied-2026-05-13.md"
    snapshot.write_text("sent")
    job_id = _job(db, start, folder=folder)

    assert undo(db, "fp").stage == "applied"
    assert actions.undo_apply_open(db, job_id) is False
    assert actions.request_un_apply(db, "fp").outcome == "undo_expired"
    assert snapshot.read_text() == "sent"


def test_the_undoable_stages_are_the_stages_an_undo_leaves() -> None:
    """A new undo must join ``_UNDOABLE_STAGES``, or its rows would read as new runs."""
    assert actions._UNDOABLE_STAGES == frozenset(
        {"applied", "interview", "not_selected", "withdrawn", "withdrawn_fallback"}
    )


# ── the board routes (#1362) ─────────────────────────────────────────────────


@pytest.fixture()
def client(root: Path):
    from fastapi.testclient import TestClient

    from findajob.db.migrate import apply_pending
    from findajob.onboarding import mark_complete
    from findajob.web.app import create_app

    # ``root`` already replaced ``subprocess.Popen``, which the board routes share.
    db_path = root / "pipeline.db"
    c = sqlite3.connect(db_path)
    try:
        apply_pending(c)
        c.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
            "VALUES ('id_fp', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', 'applied', 8)"
        )
        c.commit()
    finally:
        c.close()
    mark_complete(root)
    app = create_app(companies_root=root / "companies", db_path=db_path, base_root=root)
    tc = TestClient(app, headers={"HX-Request": "true"})
    tc.db_path = db_path  # type: ignore[attr-defined]
    return tc


def _route_stage(client) -> str:
    c = sqlite3.connect(client.db_path)
    try:
        return c.execute("SELECT stage FROM jobs WHERE id='id_fp'").fetchone()[0]
    finally:
        c.close()


@pytest.mark.parametrize(
    ("leave", "back"),
    [
        (None, None),
        ("not-selected", "un-not-selected"),
        ("withdraw", "un-withdraw"),
        ("withdraw-as-fallback", "promote-from-fallback"),
    ],
    ids=["plain", "not_selected", "withdrawn", "withdrawn_fallback"],
)
def test_route_chain_ends_at_applied(client, leave, back) -> None:
    steps = ["interview"] + ([leave, back] if leave else []) + ["un-interview"]
    for step in steps:
        resp = client.post(f"/board/jobs/fp/{step}")
        assert resp.status_code == 200, (step, resp.status_code, resp.text[:200])
    assert _route_stage(client) == "applied"


# ── a second application after Reject and Un-reject ────────────────────────────


@pytest.mark.parametrize(
    ("first_run", "act", "undo", "expected"),
    [
        (
            ["applied", "interview", "offer", "withdrawn", "withdrawn_fallback"],
            actions.request_withdraw,
            actions.request_un_withdraw,
            "applied",
        ),
        (
            ["applied", "interview", "withdrawn_fallback"],
            actions.request_withdraw_as_fallback,
            actions.request_promote_from_fallback,
            "applied",
        ),
        (
            ["applied", "response_received", "interview", "withdrawn_fallback"],
            actions.request_interview,
            actions.request_un_interview,
            "applied",
        ),
    ],
    ids=["withdraw", "fallback", "interview"],
)
def test_an_undo_in_a_second_application_stays_in_that_application(
    db: sqlite3.Connection, first_run: list[str], act, undo, expected: str
) -> None:
    """The first application's stages are not a step back for the second one."""
    job_id = _job(db, "applied")
    _history(db, job_id, ["materials_drafted", *first_run, "rejected", "scored", "applied"])

    assert act(db, "fp").outcome == "done"
    assert undo(db, "fp").stage == expected


def test_real_apply_opens_the_window_and_un_apply_removes_the_snapshot(db: sqlite3.Connection, root: Path) -> None:
    folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
    folder.mkdir(parents=True)
    (folder / "Resume.md").write_text("resume")
    job_id = _job(db, "materials_drafted", folder=folder)

    assert actions.request_apply(db, "fp").stage == "applied"
    applied = root / "companies" / "_applied" / folder.name
    assert list(applied.glob("*.applied-*.md"))
    assert actions.undo_apply_open(db, job_id) is True
    assert actions.request_un_apply(db, "fp").stage == "materials_drafted"
    back = root / "companies" / folder.name
    assert back.is_dir() and not applied.exists()
    assert (back / "Resume.md").read_text() == "resume"
    assert not list(back.glob("*.applied-*.md"))


def test_apply_un_apply_apply_in_the_same_second_opens_the_window(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    db.executemany(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
        "VALUES (?, 'stage', ?, ?, datetime('now', '-2 seconds'))",
        [
            (job_id, "materials_drafted", "applied"),
            (job_id, "applied", "materials_drafted"),
            (job_id, "materials_drafted", "applied"),
        ],
    )
    db.commit()

    assert actions.undo_apply_open(db, job_id) is True


# ── incomplete histories (Codex review) ──────────────────────────────────────


@pytest.mark.parametrize(
    ("start", "undo", "leave", "back"),
    [
        ("withdrawn", actions.request_un_withdraw, actions.request_withdraw, actions.request_un_withdraw),
        (
            "not_selected",
            actions.request_un_not_selected,
            lambda db, fp: actions.request_not_selected(db, fp, "Company passed"),
            actions.request_un_not_selected,
        ),
        (
            "withdrawn_fallback",
            actions.request_promote_from_fallback,
            actions.request_withdraw_as_fallback,
            actions.request_promote_from_fallback,
        ),
    ],
    ids=["withdrawn", "not_selected", "withdrawn_fallback"],
)
def test_after_an_undo_falls_back_to_applied_the_next_chain_unwinds_to_interview(
    db: sqlite3.Connection, start: str, undo, leave, back
) -> None:
    """No history: the fallback to applied starts a new path, so the old stage is not a step back."""
    _job(db, start)

    assert undo(db, "fp").stage == "applied"
    assert actions.request_interview(db, "fp").outcome == "done"
    assert leave(db, "fp").outcome == "done"
    assert back(db, "fp").stage == "interview"


def test_a_row_with_no_old_stage_starts_a_new_path(db: sqlite3.Connection) -> None:
    """Nothing before the unknown step counts: Un-interview falls back to applied, not to scored."""
    job_id = _job(db, "interview")
    _history(db, job_id, ["enriched", "scored"], oldest_age=3600)
    db.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
        "VALUES (?, 'stage', NULL, 'interview', datetime('now', '-60 seconds'))",
        (job_id,),
    )
    db.commit()

    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_a_no_old_stage_row_into_applied_does_not_open_the_window(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["enriched", "scored"], oldest_age=3600)
    db.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
        "VALUES (?, 'stage', NULL, 'applied', datetime('now', '-5 seconds'))",
        (job_id,),
    )
    db.commit()

    assert actions.undo_apply_open(db, job_id) is False
