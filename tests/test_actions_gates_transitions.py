"""The gate functions for the board transitions in ``findajob.actions`` (#1401, Task 3).

``request_apply``, ``request_reject`` and the rest run their gates in a fixed
order, do the transition and return an ``ActionResult``. These tests run the
functions directly on a migrated database, so a refusal that leaked a write (a
stage change, a folder move, a ``feedback_log`` row, an audit row) shows up here
and not only through a route.

Every refusal asserts the same four things: the stage is unchanged, the prep
folder is where it was, there is no ``feedback_log`` row and there is no audit row.
"""

from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.actions import ActionResult
from tests.conftest import init_test_db


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen_calls) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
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


def _job(
    db: sqlite3.Connection,
    stage: str,
    *,
    fp: str = "fp",
    folder: Path | None = None,
    synthetic: int = 0,
    company: str = "Acme",
    reject_reason: str = "",
) -> str:
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "Resume.md").write_text("resume")
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
        "synthetic, relevance_score, reject_reason) "
        "VALUES (?, ?, 'https://x.test', 'Sr Ops', ?, 'test', ?, ?, ?, 7, ?)",
        (f"id_{fp}", fp, company, stage, str(folder) if folder is not None else None, synthetic, reject_reason),
    )
    db.commit()
    return f"id_{fp}"


def _stage(db: sqlite3.Connection, fp: str = "fp") -> str:
    return db.execute("SELECT stage FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0]


def _reason(db: sqlite3.Connection, fp: str = "fp") -> str:
    return db.execute("SELECT reject_reason FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0] or ""


def _folder_path(db: sqlite3.Connection, fp: str = "fp") -> str | None:
    return db.execute("SELECT prep_folder_path FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0]


def _feedback_rows(db: sqlite3.Connection, fp: str = "fp") -> int:
    return db.execute(
        "SELECT COUNT(*) FROM feedback_log WHERE job_id=(SELECT id FROM jobs WHERE fingerprint=?)", (fp,)
    ).fetchone()[0]


def _audit_rows(db: sqlite3.Connection, job_id: str = "id_fp") -> int:
    return db.execute("SELECT COUNT(*) FROM audit_log WHERE job_id=?", (job_id,)).fetchone()[0]


def _seed_audit(db: sqlite3.Connection, job_id: str, old: str, new: str, age_seconds: int = 0) -> None:
    db.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
        "VALUES (?, 'stage', ?, ?, datetime('now', ?), 'user')",
        (job_id, old, new, f"-{age_seconds} seconds"),
    )
    db.commit()


def _seed_running_phase_b(db: sqlite3.Connection, job_id: str) -> None:
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'prep_phase_b', 'running')", (job_id,))
    db.commit()


def _assert_untouched(
    db: sqlite3.Connection, *, stage: str, folder: Path | None = None, audit_rows: int = 0, fp: str = "fp"
) -> None:
    """A refusal changes nothing: same stage, same folder, no feedback_log row, no new audit row."""
    assert _stage(db, fp) == stage
    assert _feedback_rows(db, fp) == 0
    assert _audit_rows(db, f"id_{fp}") == audit_rows
    if folder is not None:
        assert folder.is_dir()
        assert (folder / "Resume.md").read_text() == "resume"
        assert _folder_path(db, fp) == str(folder)


def test_action_result_carries_which_job_is_missing() -> None:
    r = ActionResult("not_found", missing="target")
    assert r.missing == "target"
    assert ActionResult("not_found").missing is None


# ── the folder-moving functions ───────────────────────────────────────────────


class TestFolderMovingGates:
    """apply, un-apply, waitlist and reject move the prep folder (#1141, #1409)."""

    # not_found

    @pytest.mark.parametrize(
        "call",
        [
            lambda db: actions.request_apply(db, "nope"),
            lambda db: actions.request_un_apply(db, "nope"),
            lambda db: actions.request_waitlist(db, "nope"),
            lambda db: actions.request_reject(db, "nope", "Other"),
        ],
    )
    def test_unknown_fingerprint_is_not_found(self, db: sqlite3.Connection, call) -> None:
        assert call(db) == ActionResult("not_found")

    # prep_running

    @pytest.mark.parametrize(
        ("name", "call"),
        [
            ("apply", lambda db: actions.request_apply(db, "fp")),
            ("waitlist", lambda db: actions.request_waitlist(db, "fp")),
            ("reject", lambda db: actions.request_reject(db, "fp", "Not relevant")),
        ],
    )
    def test_a_running_phase_b_at_briefing_ready_leaves_the_folder_in_place(
        self, db: sqlite3.Connection, root: Path, name: str, call
    ) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        job_id = _job(db, "briefing_ready", folder=folder)
        _seed_running_phase_b(db, job_id)

        assert call(db) == ActionResult("prep_running", stage="briefing_ready")

        _assert_untouched(db, stage="briefing_ready", folder=folder)

    @pytest.mark.parametrize(
        "call",
        [
            lambda db: actions.request_apply(db, "fp"),
            lambda db: actions.request_waitlist(db, "fp"),
            lambda db: actions.request_reject(db, "fp", "Not relevant"),
        ],
    )
    def test_prep_in_progress_refuses_by_stage(self, db: sqlite3.Connection, root: Path, call) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "prep_in_progress", folder=folder)

        assert call(db).outcome == "prep_running"

        _assert_untouched(db, stage="prep_in_progress", folder=folder)

    # a prep run or another move lands between the check and the write

    _RACE_CALLS = [
        ("apply", "applied", lambda db: actions.request_apply(db, "fp")),
        ("waitlist", "waitlisted", lambda db: actions.request_waitlist(db, "fp")),
        ("reject", "rejected", lambda db: actions.request_reject(db, "fp", "Not relevant")),
    ]

    @pytest.mark.parametrize(("name", "target", "call"), _RACE_CALLS)
    def test_a_prep_run_that_starts_after_the_check_wins(
        self, db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch, name: str, target: str, call
    ) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        job_id = _job(db, "briefing_ready", folder=folder)
        real = actions.prep_is_running

        def racing(conn: sqlite3.Connection, jid: str, stage: str) -> bool:
            answer = real(conn, jid, stage)
            _seed_running_phase_b(conn, job_id)
            return answer

        monkeypatch.setattr(actions, "prep_is_running", racing)

        assert call(db) == ActionResult("prep_running", stage="briefing_ready")

        _assert_untouched(db, stage="briefing_ready", folder=folder)

    @pytest.mark.parametrize(("name", "target", "call"), _RACE_CALLS)
    def test_a_claim_that_lands_after_the_check_wins(
        self, db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch, name: str, target: str, call
    ) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "scored", folder=folder)
        real = actions.prep_is_running

        def racing(conn: sqlite3.Connection, jid: str, stage: str) -> bool:
            answer = real(conn, jid, stage)
            conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (jid,))
            conn.commit()
            return answer

        monkeypatch.setattr(actions, "prep_is_running", racing)

        result = call(db)

        assert result.outcome == "prep_running"
        _assert_untouched(db, stage="prep_in_progress", folder=folder)

    @pytest.mark.parametrize(("name", "target", "call"), _RACE_CALLS)
    def test_a_concurrent_same_action_is_already(
        self, db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch, name: str, target: str, call
    ) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "scored", folder=folder)
        real = actions.prep_is_running

        def racing(conn: sqlite3.Connection, jid: str, stage: str) -> bool:
            answer = real(conn, jid, stage)
            conn.execute("UPDATE jobs SET stage=? WHERE id=?", (target, jid))
            conn.commit()
            return answer

        monkeypatch.setattr(actions, "prep_is_running", racing)

        assert call(db) == ActionResult("already", stage=target)

        _assert_untouched(db, stage=target, folder=folder)

    @pytest.mark.parametrize(("name", "target", "call"), _RACE_CALLS)
    def test_a_concurrent_other_move_is_wrong_stage(
        self, db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch, name: str, target: str, call
    ) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "scored", folder=folder)
        real = actions.prep_is_running

        def racing(conn: sqlite3.Connection, jid: str, stage: str) -> bool:
            answer = real(conn, jid, stage)
            conn.execute("UPDATE jobs SET stage='withdrawn_fallback' WHERE id=?", (jid,))
            conn.commit()
            return answer

        monkeypatch.setattr(actions, "prep_is_running", racing)

        assert call(db) == ActionResult("wrong_stage", stage="withdrawn_fallback")

        _assert_untouched(db, stage="withdrawn_fallback", folder=folder)

    # already

    @pytest.mark.parametrize(
        ("stage", "call"),
        [
            ("applied", lambda db: actions.request_apply(db, "fp")),
            ("waitlisted", lambda db: actions.request_waitlist(db, "fp")),
            ("rejected", lambda db: actions.request_reject(db, "fp", "Not relevant")),
        ],
    )
    def test_already_there_is_a_no_op(self, db: sqlite3.Connection, root: Path, stage: str, call) -> None:
        folder = root / "companies" / "_x" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, stage, folder=folder)

        result = call(db)

        assert result.outcome == "already"
        _assert_untouched(db, stage=stage, folder=folder)

    def test_already_comes_before_the_running_prep_gate(self, db: sqlite3.Connection) -> None:
        """The board's order: an applied row with a stray running task is a no-op, not a 409."""
        job_id = _job(db, "applied")
        _seed_running_phase_b(db, job_id)
        assert actions.request_apply(db, "fp").outcome == "already"

    # done

    def test_apply_moves_the_folder_and_snapshots_it(self, db: sqlite3.Connection, root: Path) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "materials_drafted", folder=folder)

        result = actions.request_apply(db, "fp")

        assert result == ActionResult("done", stage="applied")
        assert _stage(db) == "applied"
        dest = root / "companies" / "_applied" / folder.name
        assert dest.is_dir() and not folder.exists()
        assert _folder_path(db) == str(dest)
        assert list(dest.glob("Resume.applied-*.md"))
        assert db.execute("SELECT changed_by FROM audit_log WHERE new_value='applied'").fetchone()[0] == "user"

    def test_apply_tags_a_synthetic_job_as_the_outreach_button(self, db: sqlite3.Connection) -> None:
        _job(db, "materials_drafted", synthetic=1)

        assert actions.request_apply(db, "fp").outcome == "done"

        assert db.execute("SELECT changed_by FROM audit_log WHERE new_value='applied'").fetchone()[0] == (
            "outreach_button"
        )

    def test_waitlist_moves_the_folder_without_touching_feedback(self, db: sqlite3.Connection, root: Path) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "scored", folder=folder)

        result = actions.request_waitlist(db, "fp")

        assert result == ActionResult("done", stage="waitlisted")
        assert _stage(db) == "waitlisted"
        dest = root / "companies" / "_waitlisted" / folder.name
        assert dest.is_dir() and not folder.exists()
        assert _feedback_rows(db) == 0

    def test_reject_moves_the_folder_and_writes_feedback_log_for_a_real_job(
        self, db: sqlite3.Connection, root: Path
    ) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "scored", folder=folder)

        result = actions.request_reject(db, "fp", "Not relevant")

        assert result == ActionResult("done", stage="rejected")
        assert _stage(db) == "rejected"
        assert _reason(db) == "Not relevant"
        assert not folder.exists()
        assert (root / "companies" / "_rejected" / folder.name).is_dir()
        assert _feedback_rows(db) == 1

    def test_reject_writes_no_feedback_log_for_a_synthetic_job(self, db: sqlite3.Connection) -> None:
        """handle_rejection reads ``synthetic`` from its own row; the function must not bypass that."""
        _job(db, "scored", synthetic=1)

        assert actions.request_reject(db, "fp", "Not relevant").outcome == "done"

        assert _stage(db) == "rejected"
        assert _feedback_rows(db) == 0

    @pytest.mark.parametrize("raw", ["", "   ", None])
    def test_reject_defaults_a_blank_reason_to_other(self, db: sqlite3.Connection, raw) -> None:
        _job(db, "scored")
        assert actions.request_reject(db, "fp", raw).outcome == "done"
        assert _reason(db) == "Other"

    def test_reject_strips_the_reason(self, db: sqlite3.Connection) -> None:
        _job(db, "scored")
        actions.request_reject(db, "fp", "  Too junior  ")
        assert _reason(db) == "Too junior"

    def test_reject_notifies_waitlisted_jobs_at_the_same_company(
        self, db: sqlite3.Connection, popen_calls: list[list[str]]
    ) -> None:
        _job(db, "scored")
        _job(db, "waitlisted", fp="other")

        actions.request_reject(db, "fp", "Other")

        assert [c for c in popen_calls if any("notify.py" in a for a in c)]

    # un-apply

    def test_un_apply_inside_the_window_restores_the_stage_and_the_folder(
        self, db: sqlite3.Connection, root: Path
    ) -> None:
        folder = root / "companies" / "_applied" / "Acme_Sr_Ops_2026-05-13_120000"
        job_id = _job(db, "applied", folder=folder)
        _seed_audit(db, job_id, "materials_drafted", "applied", age_seconds=10)

        result = actions.request_un_apply(db, "fp")

        assert result == ActionResult("done", stage="materials_drafted")
        assert _stage(db) == "materials_drafted"
        assert (root / "companies" / folder.name).is_dir() and not folder.exists()

    def test_un_apply_returns_undo_expired_for_a_40_second_old_row(self, db: sqlite3.Connection, root: Path) -> None:
        folder = root / "companies" / "_applied" / "Acme_Sr_Ops_2026-05-13_120000"
        job_id = _job(db, "applied", folder=folder)
        _seed_audit(db, job_id, "materials_drafted", "applied", age_seconds=40)

        assert actions.request_un_apply(db, "fp") == ActionResult("undo_expired")

        _assert_untouched(db, stage="applied", folder=folder, audit_rows=1)

    def test_un_apply_on_a_job_that_is_not_applied_is_wrong_stage(self, db: sqlite3.Connection, root: Path) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        job_id = _job(db, "scored", folder=folder)
        _seed_audit(db, job_id, "briefing_ready", "applied", age_seconds=5)

        assert actions.request_un_apply(db, "fp") == ActionResult("wrong_stage", stage="scored")

        _assert_untouched(db, stage="scored", folder=folder, audit_rows=1)

    def test_un_apply_checks_the_stage_before_the_window(self, db: sqlite3.Connection) -> None:
        """No audit row at all and the wrong stage: the stage answer wins, as on the board."""
        _job(db, "scored")
        assert actions.request_un_apply(db, "fp").outcome == "wrong_stage"
        _assert_untouched(db, stage="scored")


# ── the plain transitions ─────────────────────────────────────────────────────

# (function, kwargs-free call, stage that is refused, stage that works, expected stage after "done")
_PLAIN = [
    pytest.param(lambda db: actions.request_offer(db, "fp"), None, "applied", "offer", id="offer"),
    pytest.param(
        lambda db: actions.request_un_interview(db, "fp"), "applied", "interview", "applied", id="un_interview"
    ),
    pytest.param(lambda db: actions.request_withdraw(db, "fp"), None, "applied", "withdrawn", id="withdraw"),
    pytest.param(
        lambda db: actions.request_withdraw_as_fallback(db, "fp"),
        "scored",
        "applied",
        "withdrawn_fallback",
        id="withdraw_as_fallback",
    ),
    pytest.param(
        lambda db: actions.request_not_selected(db, "fp", "Company passed"),
        "scored",
        "applied",
        "not_selected",
        id="not_selected",
    ),
    pytest.param(
        lambda db: actions.request_un_not_selected(db, "fp"), "applied", "not_selected", "applied", id="un_not_selected"
    ),
    pytest.param(
        lambda db: actions.request_change_not_selected_reason(db, "fp", "x"),
        "applied",
        "not_selected",
        "not_selected",
        id="change_not_selected_reason",
    ),
    pytest.param(lambda db: actions.request_un_withdraw(db, "fp"), "applied", "withdrawn", "applied", id="un_withdraw"),
    pytest.param(
        lambda db: actions.request_mark_as_fallback(db, "fp"),
        "applied",
        "withdrawn",
        "withdrawn_fallback",
        id="mark_as_fallback",
    ),
    pytest.param(
        lambda db: actions.request_promote_from_fallback(db, "fp"),
        "applied",
        "withdrawn_fallback",
        "applied",
        id="promote_from_fallback",
    ),
    pytest.param(lambda db: actions.request_reactivate(db, "fp"), "scored", "waitlisted", "scored", id="reactivate"),
    pytest.param(lambda db: actions.request_un_reject(db, "fp"), "scored", "rejected", "scored", id="un_reject"),
    pytest.param(
        lambda db: actions.request_change_reject_reason(db, "fp", "x"),
        "scored",
        "rejected",
        "rejected",
        id="change_reject_reason",
    ),
    pytest.param(lambda db: actions.request_promote(db, "fp"), "applied", "manual_review", "scored", id="promote"),
]


class TestPlainTransitions:
    @pytest.mark.parametrize(
        "call",
        [p.values[0] for p in _PLAIN],
        ids=[p.id for p in _PLAIN],
    )
    def test_unknown_fingerprint_is_not_found(self, db: sqlite3.Connection, call) -> None:
        assert call(db) == ActionResult("not_found")

    @pytest.mark.parametrize(
        ("call", "wrong", "ok", "after"),
        [p.values for p in _PLAIN if p.values[1]],
        ids=[p.id for p in _PLAIN if p.values[1]],
    )
    def test_wrong_stage_changes_nothing(self, db: sqlite3.Connection, root: Path, call, wrong, ok, after) -> None:
        folder = root / "companies" / "_applied" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, wrong, folder=folder)

        result = call(db)

        assert result == ActionResult("wrong_stage", stage=wrong)
        _assert_untouched(db, stage=wrong, folder=folder)

    @pytest.mark.parametrize(("call", "wrong", "ok", "after"), [p.values for p in _PLAIN], ids=[p.id for p in _PLAIN])
    def test_done_moves_to_the_expected_stage(self, db: sqlite3.Connection, root: Path, call, wrong, ok, after) -> None:
        job_id = _job(db, ok, reject_reason="Company passed" if ok in ("rejected", "not_selected") else "")
        if ok in ("interview", "not_selected", "withdrawn", "withdrawn_fallback"):
            _seed_audit(db, job_id, "applied", ok)

        result = call(db)

        assert result.outcome == "done", result
        assert result.stage == after
        assert _stage(db) == after

    # already

    @pytest.mark.parametrize(
        ("call", "stage"),
        [
            (lambda db: actions.request_withdraw(db, "fp"), "withdrawn"),
            (lambda db: actions.request_withdraw_as_fallback(db, "fp"), "withdrawn_fallback"),
            (lambda db: actions.request_not_selected(db, "fp", "Company passed"), "not_selected"),
            (lambda db: actions.request_mark_as_fallback(db, "fp"), "withdrawn_fallback"),
        ],
        ids=["withdraw", "withdraw_as_fallback", "not_selected", "mark_as_fallback"],
    )
    def test_already_there_is_a_no_op(self, db: sqlite3.Connection, call, stage: str) -> None:
        _job(db, stage)

        assert call(db).outcome == "already"

        _assert_untouched(db, stage=stage)

    def test_offer_on_an_offer_is_done_without_a_second_audit_row(self, db: sqlite3.Connection) -> None:
        """The board re-renders the row for a repeat click, so offer answers ``done`` and writes nothing."""
        _job(db, "offer")
        assert actions.request_offer(db, "fp") == ActionResult("done", stage="offer")
        assert _audit_rows(db) == 0

    def test_withdraw_refuses_a_job_never_applied_to(self, db: sqlite3.Connection) -> None:
        _job(db, "scored")
        assert actions.request_withdraw(db, "fp") == ActionResult("wrong_stage", stage="scored")
        _assert_untouched(db, stage="scored")

    def test_promote_accepts_a_scored_row(self, db: sqlite3.Connection) -> None:
        _job(db, "scored")
        db.execute("UPDATE jobs SET relevance_score=4 WHERE fingerprint='fp'")
        db.commit()
        assert actions.request_promote(db, "fp") == ActionResult("done", stage="scored")
        assert db.execute("SELECT relevance_score FROM jobs WHERE fingerprint='fp'").fetchone()[0] == 7

    # reasons

    def test_not_selected_never_writes_feedback_log(self, db: sqlite3.Connection, root: Path) -> None:
        folder = root / "companies" / "_applied" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "interview", folder=folder)

        result = actions.request_not_selected(db, "fp", "They went with someone else")

        assert result == ActionResult("done", stage="not_selected")
        assert _reason(db) == "They went with someone else"
        assert _feedback_rows(db) == 0
        assert list(folder.glob("NOT_SELECTED_*.txt"))

    def test_not_selected_defaults_a_blank_reason(self, db: sqlite3.Connection) -> None:
        _job(db, "applied")
        actions.request_not_selected(db, "fp", "  ")
        assert _reason(db) == "Company passed"

    def test_not_selected_is_refused_for_response_received(self, db: sqlite3.Connection) -> None:
        _job(db, "response_received")
        assert actions.request_not_selected(db, "fp", "x") == ActionResult("wrong_stage", stage="response_received")
        _assert_untouched(db, stage="response_received")

    def test_not_selected_logs_the_board_event(self, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
        events: list[tuple[str, dict]] = []
        monkeypatch.setattr(actions, "log_event", lambda name, **kw: events.append((name, kw)))
        _job(db, "offer")

        actions.request_not_selected(db, "fp", "Company passed")

        board = [kw for name, kw in events if name == "board_not_selected"]
        assert board == [{"fingerprint": "fp", "reason": "Company passed", "prior_stage": "offer"}]

    def test_change_not_selected_reason_writes_one_audit_row_when_it_changes(self, db: sqlite3.Connection) -> None:
        _job(db, "not_selected", reject_reason="Company passed")

        assert actions.request_change_not_selected_reason(db, "fp", " Ghosted ").outcome == "done"

        assert _reason(db) == "Ghosted"
        row = db.execute("SELECT old_value, new_value, changed_by FROM audit_log WHERE field_changed='reject_reason'")
        assert [tuple(r) for r in row] == [("Company passed", "Ghosted", "user")]

    def test_change_not_selected_reason_to_the_same_reason_writes_nothing(self, db: sqlite3.Connection) -> None:
        _job(db, "not_selected", reject_reason="Ghosted")
        assert actions.request_change_not_selected_reason(db, "fp", "Ghosted").outcome == "done"
        assert _audit_rows(db) == 0

    def test_change_not_selected_reason_blank_means_other(self, db: sqlite3.Connection) -> None:
        _job(db, "not_selected", reject_reason="Ghosted")
        actions.request_change_not_selected_reason(db, "fp", "")
        assert _reason(db) == "Other"

    def test_change_reject_reason_keeps_feedback_log_in_step(self, db: sqlite3.Connection) -> None:
        _job(db, "scored")
        actions.request_reject(db, "fp", "Too junior")

        assert actions.request_change_reject_reason(db, "fp", "Not relevant").outcome == "done"

        assert _reason(db) == "Not relevant"
        assert db.execute("SELECT reject_reason FROM feedback_log").fetchone()[0] == "Not relevant"

    def test_un_reject_deletes_the_feedback_log_row_and_brings_the_folder_back(
        self, db: sqlite3.Connection, root: Path
    ) -> None:
        folder = root / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "scored", folder=folder)
        actions.request_reject(db, "fp", "Too junior")
        assert _feedback_rows(db) == 1

        result = actions.request_un_reject(db, "fp")

        assert result == ActionResult("done", stage="scored")
        assert _feedback_rows(db) == 0
        assert folder.is_dir()

    def test_withdraw_as_fallback_uses_the_fixed_reason(self, db: sqlite3.Connection) -> None:
        _job(db, "applied")
        actions.request_withdraw_as_fallback(db, "fp")
        assert _reason(db) == "Better opportunity"

    def test_reactivate_restores_the_stage_by_folder(self, db: sqlite3.Connection, root: Path) -> None:
        folder = root / "companies" / "_waitlisted" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "waitlisted", folder=folder)

        result = actions.request_reactivate(db, "fp")

        assert result == ActionResult("done", stage="materials_drafted")
        assert (root / "companies" / folder.name).is_dir()

    def test_reactivate_loses_to_a_claim_that_lands_after_the_read(
        self, db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        folder = root / "companies" / "_waitlisted" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, "waitlisted", folder=folder)
        real = actions._transition_job

        def racing(conn: sqlite3.Connection, fingerprint: str):
            row = real(conn, fingerprint)
            conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE fingerprint=?", (fingerprint,))
            conn.commit()
            return row

        monkeypatch.setattr(actions, "_transition_job", racing)

        assert actions.request_reactivate(db, "fp") == ActionResult("wrong_stage", stage="prep_in_progress")

        _assert_untouched(db, stage="prep_in_progress", folder=folder)

    def test_withdraw_and_not_selected_notify_waitlisted_jobs_at_the_company(
        self, db: sqlite3.Connection, popen_calls: list[list[str]]
    ) -> None:
        _job(db, "applied")
        _job(db, "waitlisted", fp="other")

        actions.request_withdraw(db, "fp")

        assert [c for c in popen_calls if any("notify.py" in a for a in c)]


# ── source stages (#1413) ─────────────────────────────────────────────────────

_SOURCE_CALLS = {
    "apply": (lambda db: actions.request_apply(db, "fp"), actions.APPLY_FROM, "applied", "waitlisted"),
    "waitlist": (lambda db: actions.request_waitlist(db, "fp"), actions.WAITLIST_FROM, "waitlisted", "applied"),
    "reject": (lambda db: actions.request_reject(db, "fp", "Not relevant"), actions.REJECT_FROM, "rejected", "applied"),
    "offer": (lambda db: actions.request_offer(db, "fp"), actions.OFFER_FROM, "offer", "scored"),
    "withdraw": (lambda db: actions.request_withdraw(db, "fp"), actions.WITHDRAW_FROM, "withdrawn", "scored"),
    "interview": (lambda db: actions.request_interview(db, "fp"), actions.INTERVIEW_FROM, "interview", "scored"),
}
_SOURCE_DONE_CASES = [
    pytest.param(name, stage, id=f"{name}-{stage}")
    for name, (_call, stages, _target, _bad) in _SOURCE_CALLS.items()
    for stage in stages
]


class TestSourceStages:
    """Each action accepts the stages where a page shows its button, and no others."""

    def test_the_constants_are_exactly_the_documented_stages(self) -> None:
        assert set(actions.PREP_FROM) == {"scored", "manual_review"}
        assert set(actions.APPLY_FROM) == {"scored", "briefing_ready", "materials_drafted"}
        assert set(actions.WAITLIST_FROM) == {"scored", "manual_review", "briefing_ready", "materials_drafted"}
        assert set(actions.REJECT_FROM) == {
            "scored",
            "manual_review",
            "briefing_ready",
            "materials_drafted",
            "waitlisted",
            "withdrawn_fallback",
        }
        assert set(actions.INTERVIEW_FROM) == {"applied", "response_received", "interview", "offer"}
        assert set(actions.OFFER_FROM) == {"applied", "response_received", "interview"}
        assert set(actions.WITHDRAW_FROM) == {"applied", "response_received", "interview", "offer"}

    @pytest.mark.parametrize(("name", "stage"), _SOURCE_DONE_CASES)
    def test_every_allowed_stage_is_done(self, db: sqlite3.Connection, root: Path, name: str, stage: str) -> None:
        call, _stages, target, _bad = _SOURCE_CALLS[name]
        _job(db, stage)

        result = call(db)

        assert result.outcome == "done", result
        assert db.execute("SELECT stage FROM jobs WHERE fingerprint='fp'").fetchone()[0] == target

    @pytest.mark.parametrize("name", list(_SOURCE_CALLS))
    def test_a_stage_no_page_offers_it_from_is_wrong_stage_before_any_write(
        self, db: sqlite3.Connection, root: Path, popen_calls: list[list[str]], name: str
    ) -> None:
        call, _stages, _target, bad = _SOURCE_CALLS[name]
        folder = root / "companies" / "_x" / "Acme_Sr_Ops_2026-05-13_120000"
        _job(db, bad, folder=folder)

        result = call(db)

        assert result == ActionResult("wrong_stage", stage=bad)
        _assert_untouched(db, stage=bad, folder=folder)
        assert popen_calls == []

    def test_reject_at_applied_writes_no_feedback_row(self, db: sqlite3.Connection) -> None:
        _job(db, "applied")
        assert actions.request_reject(db, "fp", "Not relevant") == ActionResult("wrong_stage", stage="applied")
        assert _feedback_rows(db) == 0

    @pytest.mark.parametrize(
        ("name", "target"),
        [("offer", "offer"), ("withdraw", "withdrawn"), ("interview", "interview")],
    )
    @pytest.mark.parametrize(("moved_to", "expected"), [("target", "already"), ("rejected", "wrong_stage")])
    def test_a_stage_that_moves_after_the_read_is_not_written_over(
        self,
        db: sqlite3.Connection,
        monkeypatch: pytest.MonkeyPatch,
        popen_calls: list[list[str]],
        name: str,
        target: str,
        moved_to: str,
        expected: str,
    ) -> None:
        call = _SOURCE_CALLS[name][0]
        _job(db, "applied")
        new_stage = target if moved_to == "target" else moved_to

        def move() -> None:
            db.execute("UPDATE jobs SET stage=? WHERE fingerprint='fp'", (new_stage,))
            db.commit()

        if name == "interview":
            # request_interview reads its own row; the job moves between that read and the write.
            real_write = actions._transition_stage

            def racing_write(*args, **kwargs):
                move()
                return real_write(*args, **kwargs)

            monkeypatch.setattr(actions, "_transition_stage", racing_write)
        else:
            real = actions._transition_job

            def racing(conn: sqlite3.Connection, fingerprint: str):
                row = real(conn, fingerprint)
                move()
                return row

            monkeypatch.setattr(actions, "_transition_job", racing)

        result = call(db)

        assert result == ActionResult(expected, stage=new_stage)
        assert _stage(db) == new_stage
        assert _audit_rows(db) == 0
        assert popen_calls == []


# ── reattribute ───────────────────────────────────────────────────────────────


class TestReattribute:
    def _pair(self, db: sqlite3.Connection, root: Path) -> tuple[Path, Path]:
        src_folder = root / "companies" / "_applied" / "Acme_Src_2026-05-13_120000"
        tgt_folder = root / "companies" / "_applied" / "Acme_Tgt_2026-05-13_120000"
        src_id = _job(db, "not_selected", fp="src", folder=src_folder, reject_reason="Company passed")
        (src_folder / "NOT_SELECTED_Company_passed_2026-05-18.txt").touch()
        _seed_audit(db, src_id, "applied", "not_selected")
        _job(db, "applied", fp="tgt", folder=tgt_folder)
        return src_folder, tgt_folder

    def test_done_restores_the_source_and_marks_the_target(self, db: sqlite3.Connection, root: Path) -> None:
        src_folder, tgt_folder = self._pair(db, root)

        result = actions.request_reattribute(db, "src", "tgt", "Mis-matched")

        assert result == ActionResult("done", stage="applied")
        assert _stage(db, "src") == "applied"
        assert _stage(db, "tgt") == "not_selected"
        assert _reason(db, "tgt") == "Mis-matched"
        assert not list(src_folder.glob("NOT_SELECTED_*.txt"))
        assert list(tgt_folder.glob("NOT_SELECTED_*.txt"))
        assert (
            db.execute(
                "SELECT changed_by FROM audit_log WHERE job_id='id_tgt' AND new_value='not_selected'"
            ).fetchone()[0]
            == "archive_reattribute"
        )
        assert _feedback_rows(db, "src") == 0 and _feedback_rows(db, "tgt") == 0

    def test_a_blank_reason_defaults_to_reattributed(self, db: sqlite3.Connection, root: Path) -> None:
        self._pair(db, root)
        actions.request_reattribute(db, "src", "tgt", "  ")
        assert _reason(db, "tgt") == "Reattributed"

    def test_a_blank_target_is_bad_target_and_comes_first(self, db: sqlite3.Connection, root: Path) -> None:
        """Even for an unknown source: the board answered 409 before it looked anything up."""
        assert actions.request_reattribute(db, "nope", "", "x") == ActionResult("bad_target")
        src_folder, _ = self._pair(db, root)
        assert actions.request_reattribute(db, "src", "", "x") == ActionResult("bad_target")
        _assert_untouched(db, stage="not_selected", folder=src_folder, audit_rows=1, fp="src")

    def test_unknown_source_is_not_found_for_the_source(self, db: sqlite3.Connection, root: Path) -> None:
        self._pair(db, root)
        assert actions.request_reattribute(db, "nope", "tgt", "x") == ActionResult("not_found", missing="source")
        _assert_untouched(db, stage="applied", fp="tgt")
        assert _stage(db, "src") == "not_selected"

    def test_a_source_that_is_not_not_selected_is_wrong_stage(self, db: sqlite3.Connection, root: Path) -> None:
        _job(db, "applied", fp="src")
        _job(db, "applied", fp="tgt")

        result = actions.request_reattribute(db, "src", "tgt", "x")

        assert result == ActionResult("wrong_stage", stage="applied")
        _assert_untouched(db, stage="applied", fp="src")
        _assert_untouched(db, stage="applied", fp="tgt")

    def test_a_missing_target_writes_nothing(self, db: sqlite3.Connection, root: Path) -> None:
        src_folder, _ = self._pair(db, root)

        result = actions.request_reattribute(db, "src", "no-such-target", "x")

        assert result == ActionResult("not_found", missing="target")
        # Source untouched: still not_selected, marker still there, only the seed audit row.
        _assert_untouched(db, stage="not_selected", folder=src_folder, audit_rows=1, fp="src")
        assert list(src_folder.glob("NOT_SELECTED_*.txt"))
        assert _reason(db, "src") == "Company passed"
        assert _stage(db, "tgt") == "applied"
        assert _audit_rows(db, "id_tgt") == 0

    def test_a_failure_mid_call_rolls_back_the_database_and_runs_no_file_op(
        self, db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src_folder, tgt_folder = self._pair(db, root)

        def _boom(*a, **k):
            raise RuntimeError("simulated handle_not_selected failure")

        monkeypatch.setattr(actions, "handle_not_selected", _boom)

        with pytest.raises(RuntimeError, match="simulated"):
            actions.request_reattribute(db, "src", "tgt", "x")

        assert _stage(db, "src") == "not_selected"
        assert _reason(db, "src") == "Company passed"
        assert _stage(db, "tgt") == "applied"
        assert _audit_rows(db, "id_src") == 1
        assert _audit_rows(db, "id_tgt") == 0
        assert list(src_folder.glob("NOT_SELECTED_*.txt")), "the queued marker delete must not run"
        assert not list(tgt_folder.glob("NOT_SELECTED_*.txt"))


class TestReattributeCandidates:
    def _seed(self, db: sqlite3.Connection) -> None:
        for fp, stage, title in [
            ("a", "applied", "Ops Lead"),
            ("b", "not_selected", "Ops Manager"),
            ("c", "scored", "Ops Analyst"),  # a stage re-attribution does not offer
            ("d", "withdrawn", "Facilities"),
        ]:
            _job(db, stage, fp=fp)
            db.execute("UPDATE jobs SET title=? WHERE fingerprint=?", (title, fp))
        db.commit()

    def test_blank_query_returns_nothing(self, db: sqlite3.Connection) -> None:
        self._seed(db)
        assert actions.reattribute_candidates(db, "", "") == []
        assert actions.reattribute_candidates(db, "   ", "") == []

    def test_matches_title_or_company_in_the_listed_stages_and_excludes_one(self, db: sqlite3.Connection) -> None:
        self._seed(db)
        found = {r["fingerprint"] for r in actions.reattribute_candidates(db, "Ops", "b")}
        assert found == {"a"}
        assert {r["fingerprint"] for r in actions.reattribute_candidates(db, "acme", "")} == {"a", "b", "d"}

    def test_caps_at_ten_rows(self, db: sqlite3.Connection) -> None:
        for n in range(12):
            _job(db, "applied", fp=f"fp{n}")
        assert len(actions.reattribute_candidates(db, "Acme", "")) == 10


def test_reject_and_withdraw_take_a_keyword_only_notify_that_defaults_to_true() -> None:
    for gate in (actions.request_reject, actions.request_withdraw):
        p = inspect.signature(gate).parameters["notify"]
        assert p.kind is inspect.Parameter.KEYWORD_ONLY and p.default is True


def _notices(calls):
    return [c for c in calls if any("notify.py" in a for a in c)]


def test_reject_with_notify_false_rejects_writes_feedback_and_sends_nothing(db, popen_calls):
    _job(db, "scored")
    _job(db, "waitlisted", fp="other")
    assert actions.request_reject(db, "fp", "Not relevant", notify=False) == ActionResult("done", stage="rejected")
    assert _feedback_rows(db) == 1 and _notices(popen_calls) == []


def test_withdraw_with_notify_false_sends_nothing(db, popen_calls):
    _job(db, "applied")
    _job(db, "waitlisted", fp="other")
    assert actions.request_withdraw(db, "fp", notify=False) == ActionResult("done", stage="withdrawn")
    assert _notices(popen_calls) == []


def test_reject_by_default_still_sends_the_notice(db, popen_calls):
    _job(db, "scored")
    _job(db, "waitlisted", fp="other")
    actions.request_reject(db, "fp", "Not relevant")
    assert len(_notices(popen_calls)) == 1
