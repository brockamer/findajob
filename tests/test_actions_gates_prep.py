"""The six prep-launching gate functions in ``findajob.actions`` (#1401, Task 2).

``request_prep``, ``request_continue_prep``, ``request_regenerate``,
``request_reactivate_and_prep``, ``request_interview`` and
``request_interview_research`` run every gate in a fixed order, do the
transition and return an ``ActionResult``. The board, the materials page and
the job page turn that result into their own responses. These tests run the
functions directly on a migrated database with ``subprocess.Popen`` faked, so a
refusal that leaked a write or a launch shows up here and not only through a route.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from findajob import actions, audit, prep_queue
from findajob.actions import ActionResult
from findajob.spend_ceiling import LaunchGateRefusal
from tests.conftest import init_test_db
from tests.fetch_stand_ins import FETCH_STAND_INS

SPEND = LaunchGateRefusal(ceiling_usd=50.0, current_sum_usd=51.23)
FREE_SENTENCE = "The free limit is used up for today."
REAL_POSTING = "Coordinate weekly deliveries across two warehouses and lead the operations team."
DRAFT = "Tester Resume - Acme - Sr Ops - 20260513-120000.md"
GUIDE = "Tester Study Guide - Acme - Sr Ops - 20260513-120000.md"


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
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen_calls) -> sqlite3.Connection:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    (tmp_path / "companies").mkdir()
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


@pytest.fixture()
def spend_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: SPEND)


@pytest.fixture()
def free_refuses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def _refusal(kind: str, **_kw: object) -> str:
        asked.append(kind)
        return FREE_SENTENCE

    monkeypatch.setattr("findajob.llm.free_mode.launch_refusal", _refusal)
    return asked


# (apply_flag, prep_folder_path) as ``_job`` left each row, keyed by (connection, fingerprint).
_AS_INSERTED: dict[tuple[int, str], tuple[int | None, str | None]] = {}


def _job(
    db: sqlite3.Connection,
    stage: str,
    *,
    fp: str = "fp",
    folder: Path | None = None,
    briefing: bool = False,
    jd: str | None = REAL_POSTING,
    synthetic: int = 0,
) -> str:
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
        if briefing:
            (folder / "Tester Briefing - Acme - Sr Ops - 20260513-120000.md").write_text("# Briefing\n\nBody.")
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
        "raw_jd_text, synthetic) VALUES (?, ?, 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, ?, ?)",
        (f"id_{fp}", fp, stage, str(folder) if folder is not None else None, jd, synthetic),
    )
    db.commit()
    _AS_INSERTED[(id(db), fp)] = _flag_and_folder(db, fp)
    return f"id_{fp}"


def _fill_queue(db: sqlite3.Connection) -> None:
    for n in range(actions.MAX_CONCURRENT_PREPS):
        db.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) "
            "VALUES (?, ?, 'u', 'T', 'C', 'test', 'prep_in_progress')",
            (f"busy-{n}", f"fp_busy_{n}"),
        )
    db.commit()


def _stage(db: sqlite3.Connection, fp: str = "fp") -> str:
    return db.execute("SELECT stage FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0]


def _tasks(db: sqlite3.Connection, fp: str = "fp") -> list[tuple[str, str]]:
    return [
        (r["kind"], r["status"])
        for r in db.execute(
            "SELECT kind, status FROM background_tasks WHERE job_id=(SELECT id FROM jobs WHERE fingerprint=?)", (fp,)
        )
    ]


def _audit_rows(db: sqlite3.Connection, job_id: str) -> int:
    return db.execute("SELECT COUNT(*) FROM audit_log WHERE job_id=?", (job_id,)).fetchone()[0]


def _flag_and_folder(db: sqlite3.Connection, fp: str = "fp") -> tuple[int | None, str | None]:
    row = db.execute("SELECT apply_flag, prep_folder_path FROM jobs WHERE fingerprint=?", (fp,)).fetchone()
    return row["apply_flag"], row["prep_folder_path"]


def _assert_untouched(db: sqlite3.Connection, popen_calls: list, *, stage: str, fp: str = "fp") -> None:
    """A refusal changes nothing: same stage, apply_flag and prep_folder_path, no task row, no process, no audit row."""
    assert _stage(db, fp) == stage
    assert _flag_and_folder(db, fp) == _AS_INSERTED[(id(db), fp)]
    assert _tasks(db, fp) == []
    assert popen_calls == []
    assert _audit_rows(db, f"id_{fp}") == 0


def _queue(db: sqlite3.Connection) -> list[tuple[str, str, str | None]]:
    """``(job id, action, hold reason)`` of every waiting job, in order."""
    return [(r.job_id, r.action, r.hold_reason) for r in prep_queue.rows(db)]


def _prep_popens(popen_calls: list[list[str]]) -> list[list[str]]:
    return [c for c in popen_calls if "prep_application.py" in c[1]]


# ── ActionResult ──────────────────────────────────────────────────────────────


def test_action_result_defaults_and_is_frozen() -> None:
    r = ActionResult("done")
    assert (r.stage, r.spend, r.sentence, r.stage_changed, r.launch_note) == (None, None, None, False, None)
    with pytest.raises(AttributeError):
        r.outcome = "already"  # type: ignore[misc]


# ── request_prep ──────────────────────────────────────────────────────────────


class TestRequestPrep:
    def test_unknown_fingerprint(self, db, popen_calls):
        assert actions.request_prep(db, "nope").outcome == "not_found"
        assert popen_calls == []

    @pytest.mark.parametrize("stage", ["prep_in_progress", "briefing_ready", "materials_drafted"])
    def test_already(self, db, popen_calls, stage):
        _job(db, stage)
        assert actions.request_prep(db, "fp") == ActionResult("already", stage=stage)
        _assert_untouched(db, popen_calls, stage=stage)

    def test_a_stage_research_is_not_offered_from_is_wrong_stage(self, db, popen_calls):
        _job(db, "waitlisted")
        assert actions.request_prep(db, "fp") == ActionResult("wrong_stage", stage="waitlisted")
        _assert_untouched(db, popen_calls, stage="waitlisted")

    @pytest.mark.parametrize("stage", ["scored", "manual_review"])
    def test_the_stages_research_is_offered_from_are_done(self, db, popen_calls, stage):
        _job(db, stage)
        assert actions.request_prep(db, "fp") == ActionResult("done", stage="prep_in_progress")
        assert len(_prep_popens(popen_calls)) == 1

    def test_already_is_answered_before_any_refusal(self, db, popen_calls, spend_refuses, free_refuses):
        _job(db, "materials_drafted")
        assert actions.request_prep(db, "fp").outcome == "already"
        assert free_refuses == []

    def test_done_claims_launches_phase_a_and_flags(self, db, popen_calls):
        _job(db, "scored")
        r = actions.request_prep(db, "fp")
        assert (r.outcome, r.stage) == ("done", "prep_in_progress")
        assert _stage(db) == "prep_in_progress"
        assert _tasks(db) == [("prep", "running")]
        assert len(_prep_popens(popen_calls)) == 1
        assert "--phase=a" in popen_calls[0]
        assert db.execute("SELECT apply_flag FROM jobs WHERE fingerprint='fp'").fetchone()[0] == 1

    def test_source_event_names_the_log_line(self, db, popen_calls):
        _job(db, "scored")
        actions.request_prep(db, "fp", source_event="web_prep_dispatched_elsewhere")
        assert "web_prep_dispatched_elsewhere" in Path(audit.LOG_PATH).read_text()

    def test_kept_briefing_resurfaces_without_spend_or_launch(
        self, db, popen_calls, tmp_path, spend_refuses, free_refuses
    ):
        """#1222: Phase A's work is on disk, so no spend gate, no free gate, no process."""
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=True)
        r = actions.request_prep(db, "fp")
        assert (r.outcome, r.stage) == ("done", "briefing_ready")
        assert _stage(db) == "briefing_ready"
        assert _tasks(db) == []
        assert popen_calls == []
        assert free_refuses == []
        assert db.execute("SELECT apply_flag FROM jobs WHERE fingerprint='fp'").fetchone()[0] == 1

    def test_spend_refusal_carries_the_amounts(self, db, popen_calls, spend_refuses):
        _job(db, "scored")
        r = actions.request_prep(db, "fp")
        assert r.outcome == "spend_ceiling"
        assert r.spend == SPEND
        _assert_untouched(db, popen_calls, stage="scored")

    def test_free_refusal_carries_the_sentence_and_asks_for_prep(self, db, popen_calls, free_refuses):
        _job(db, "scored")
        r = actions.request_prep(db, "fp")
        assert (r.outcome, r.sentence) == ("free_refused", FREE_SENTENCE)
        assert free_refuses == ["prep"]
        _assert_untouched(db, popen_calls, stage="scored")

    def test_spend_is_checked_before_free(self, db, popen_calls, spend_refuses, free_refuses):
        _job(db, "scored")
        assert actions.request_prep(db, "fp").outcome == "spend_ceiling"
        assert free_refuses == []

    def test_queue_full_waits_in_line(self, db, popen_calls):
        _fill_queue(db)
        _job(db, "scored")
        assert actions.request_prep(db, "fp") == ActionResult("queued", stage="scored")
        assert _queue(db) == [("id_fp", "research", None)]
        _assert_untouched(db, popen_calls, stage="scored")

    def test_lost_race(self, db, popen_calls, monkeypatch):
        _job(db, "scored")
        monkeypatch.setattr(actions, "claim_prep_slot", lambda *a, **k: "invalid_stage")
        assert actions.request_prep(db, "fp").outcome == "lost_race"
        _assert_untouched(db, popen_calls, stage="scored")


# ── request_continue_prep ─────────────────────────────────────────────────────


class TestRequestContinuePrep:
    def test_unknown_fingerprint(self, db):
        assert actions.request_continue_prep(db, "nope").outcome == "not_found"

    @pytest.mark.parametrize("stage", ["prep_in_progress", "materials_drafted"])
    def test_already(self, db, popen_calls, stage):
        _job(db, stage)
        assert actions.request_continue_prep(db, "fp").outcome == "already"
        _assert_untouched(db, popen_calls, stage=stage)

    @pytest.mark.parametrize("stage", ["scored", "waitlisted", "applied"])
    def test_wrong_stage(self, db, popen_calls, stage):
        _job(db, stage)
        r = actions.request_continue_prep(db, "fp")
        assert (r.outcome, r.stage) == ("wrong_stage", stage)
        _assert_untouched(db, popen_calls, stage=stage)

    def test_done_launches_phase_b(self, db, popen_calls):
        _job(db, "briefing_ready")
        r = actions.request_continue_prep(db, "fp")
        assert (r.outcome, r.stage) == ("done", "prep_in_progress")
        assert _stage(db) == "prep_in_progress"
        assert _tasks(db) == [("prep_phase_b", "running")]
        assert "--phase=b" in popen_calls[0]

    def test_default_source_event_is_the_board_one(self, db, popen_calls):
        _job(db, "briefing_ready")
        actions.request_continue_prep(db, "fp")
        assert '"web_continue_prep_dispatched"' in Path(audit.LOG_PATH).read_text()

    def test_source_event_keyword(self, db, popen_calls):
        _job(db, "briefing_ready")
        actions.request_continue_prep(db, "fp", source_event="web_continue_prep_dispatched_from_materials")
        assert "web_continue_prep_dispatched_from_materials" in Path(audit.LOG_PATH).read_text()

    def test_scored_with_kept_briefing_resurfaces_then_claims(self, db, popen_calls, tmp_path):
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=True)
        r = actions.request_continue_prep(db, "fp", resurface_kept_briefing=True)
        assert (r.outcome, r.stage) == ("done", "prep_in_progress")
        assert _stage(db) == "prep_in_progress"
        assert "--phase=b" in popen_calls[0]
        stages = [
            (a["old_value"], a["new_value"])
            for a in db.execute("SELECT old_value, new_value FROM audit_log WHERE field_changed='stage' ORDER BY id")
        ]
        assert stages == [("scored", "briefing_ready"), ("briefing_ready", "prep_in_progress")]

    def test_scored_with_kept_briefing_without_the_flag_is_wrong_stage(self, db, popen_calls, tmp_path):
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=True)
        r = actions.request_continue_prep(db, "fp", resurface_kept_briefing=False)
        assert (r.outcome, r.stage) == ("wrong_stage", "scored")
        _assert_untouched(db, popen_calls, stage="scored")

    def test_scored_without_a_briefing_is_wrong_stage_even_with_the_flag(self, db, popen_calls, tmp_path):
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=False)
        assert actions.request_continue_prep(db, "fp", resurface_kept_briefing=True).outcome == "wrong_stage"
        _assert_untouched(db, popen_calls, stage="scored")

    def test_spend_refusal(self, db, popen_calls, spend_refuses):
        _job(db, "briefing_ready")
        r = actions.request_continue_prep(db, "fp")
        assert (r.outcome, r.spend) == ("spend_ceiling", SPEND)
        _assert_untouched(db, popen_calls, stage="briefing_ready")

    def test_free_refusal_asks_for_prep_phase_b(self, db, popen_calls, free_refuses):
        _job(db, "briefing_ready")
        r = actions.request_continue_prep(db, "fp")
        assert (r.outcome, r.sentence) == ("free_refused", FREE_SENTENCE)
        assert free_refuses == ["prep_phase_b"]
        _assert_untouched(db, popen_calls, stage="briefing_ready")

    def test_spend_refusal_after_a_kept_briefing_resurface_keeps_the_resurface(
        self, db, popen_calls, tmp_path, spend_refuses
    ):
        """Deliberate (#1401): the default order runs the no-spend resurface (#1222) before the
        spend gate, so a refused click on a kept briefing leaves the row at ``briefing_ready``
        with its folder. The briefing is on disk and costs nothing, so showing it is not
        spend. Nothing is claimed or launched."""
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "scored", folder=folder, briefing=True)
        r = actions.request_continue_prep(db, "fp", resurface_kept_briefing=True)
        assert (r.outcome, r.spend) == ("spend_ceiling", SPEND)
        assert _stage(db) == "briefing_ready"
        assert _flag_and_folder(db)[1] == str(folder)  # the folder is kept
        assert _tasks(db) == []
        assert db.execute("SELECT COUNT(*) FROM background_tasks").fetchone()[0] == 0
        assert popen_calls == []

    def test_free_refusal_leaves_a_kept_briefing_at_scored(self, db, popen_calls, tmp_path, free_refuses):
        """The free gate runs before the resurface, which writes a stage change."""
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=True)
        assert actions.request_continue_prep(db, "fp", resurface_kept_briefing=True).outcome == "free_refused"
        _assert_untouched(db, popen_calls, stage="scored")

    def test_queue_full_waits_in_line(self, db, popen_calls):
        _fill_queue(db)
        _job(db, "briefing_ready")
        assert actions.request_continue_prep(db, "fp") == ActionResult("queued", stage="briefing_ready")
        assert _queue(db) == [("id_fp", "write", None)]
        _assert_untouched(db, popen_calls, stage="briefing_ready")

    def test_lost_race(self, db, popen_calls, monkeypatch):
        _job(db, "briefing_ready")
        monkeypatch.setattr(actions, "claim_prep_slot", lambda *a, **k: "invalid_stage")
        assert actions.request_continue_prep(db, "fp").outcome == "lost_race"
        _assert_untouched(db, popen_calls, stage="briefing_ready")

    # The two orders. Default (materials, job page): 404, already, free, resurface,
    # stage, spend, claim. refusals_first=True (board): spend, free, 404, already, stage, claim.

    def test_default_order_answers_unknown_fingerprint_before_a_refusal(self, db, spend_refuses, free_refuses):
        assert actions.request_continue_prep(db, "nope").outcome == "not_found"

    def test_default_order_free_before_spend(self, db, popen_calls, spend_refuses, free_refuses):
        _job(db, "briefing_ready")
        assert actions.request_continue_prep(db, "fp").outcome == "free_refused"

    def test_default_order_stage_before_spend(self, db, popen_calls, spend_refuses):
        _job(db, "scored")
        assert actions.request_continue_prep(db, "fp").outcome == "wrong_stage"

    def test_refusals_first_spend_before_free(self, db, popen_calls, spend_refuses, free_refuses):
        _job(db, "briefing_ready")
        assert actions.request_continue_prep(db, "fp", refusals_first=True).outcome == "spend_ceiling"
        assert free_refuses == []

    def test_refusals_first_free_before_lookup(self, db, free_refuses):
        r = actions.request_continue_prep(db, "nope", refusals_first=True)
        assert (r.outcome, r.sentence) == ("free_refused", FREE_SENTENCE)

    def test_refusals_first_spend_before_lookup(self, db, spend_refuses):
        assert actions.request_continue_prep(db, "nope", refusals_first=True).outcome == "spend_ceiling"

    def test_refusals_first_refusal_before_already(self, db, popen_calls, spend_refuses):
        _job(db, "materials_drafted")
        assert actions.request_continue_prep(db, "fp", refusals_first=True).outcome == "spend_ceiling"

    def test_refusals_first_refusal_before_stage(self, db, popen_calls, free_refuses):
        _job(db, "scored")
        assert actions.request_continue_prep(db, "fp", refusals_first=True).outcome == "free_refused"

    def test_refusals_first_without_refusals_matches_the_default(self, db, popen_calls):
        _job(db, "briefing_ready")
        assert actions.request_continue_prep(db, "fp", refusals_first=True).outcome == "done"
        assert actions.request_continue_prep(db, "nope", refusals_first=True).outcome == "not_found"


# ── request_regenerate ────────────────────────────────────────────────────────


class TestRequestRegenerate:
    def test_unknown_fingerprint(self, db):
        assert actions.request_regenerate(db, "nope").outcome == "not_found"

    def test_already(self, db, popen_calls):
        _job(db, "prep_in_progress")
        assert actions.request_regenerate(db, "fp").outcome == "already"
        _assert_untouched(db, popen_calls, stage="prep_in_progress")

    def test_materials_drafted_is_not_already(self, db, popen_calls):
        """Regenerate redoes finished drafts, so only a live run is idempotent."""
        _job(db, "materials_drafted")
        assert actions.request_regenerate(db, "fp").outcome == "done"

    def test_done_deletes_folder_claims_and_launches_full_prep(self, db, popen_calls, tmp_path):
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "materials_drafted", folder=folder, briefing=True)
        (folder / DRAFT).write_text("draft")
        r = actions.request_regenerate(db, "fp")
        assert (r.outcome, r.stage) == ("done", "prep_in_progress")
        assert not folder.exists()
        assert _stage(db) == "prep_in_progress"
        assert db.execute("SELECT prep_folder_path, apply_flag FROM jobs WHERE fingerprint='fp'").fetchone()[:] == (
            None,
            1,
        )
        assert _tasks(db) == [("prep", "running")]
        assert not any(a.startswith("--phase") for a in popen_calls[0])

    def test_source_event_keyword(self, db, popen_calls):
        _job(db, "scored")
        actions.request_regenerate(db, "fp", source_event="web_regen_dispatched_from_materials")
        assert "web_regen_dispatched_from_materials" in Path(audit.LOG_PATH).read_text()

    def test_spend_refusal_keeps_the_folder(self, db, popen_calls, tmp_path, spend_refuses):
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "materials_drafted", folder=folder, briefing=True)
        r = actions.request_regenerate(db, "fp")
        assert (r.outcome, r.spend) == ("spend_ceiling", SPEND)
        assert folder.exists()
        _assert_untouched(db, popen_calls, stage="materials_drafted")

    def test_free_refusal_keeps_the_folder_and_asks_for_prep(self, db, popen_calls, tmp_path, free_refuses):
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "materials_drafted", folder=folder, briefing=True)
        r = actions.request_regenerate(db, "fp")
        assert (r.outcome, r.sentence) == ("free_refused", FREE_SENTENCE)
        assert free_refuses == ["prep"]
        assert folder.exists()
        _assert_untouched(db, popen_calls, stage="materials_drafted")

    def test_queue_full_keeps_the_folder(self, db, popen_calls, tmp_path):
        _fill_queue(db)
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "materials_drafted", folder=folder, briefing=True)
        assert actions.request_regenerate(db, "fp") == ActionResult("queued", stage="materials_drafted")
        assert _queue(db) == [("id_fp", "redo", None)]
        assert folder.exists()
        _assert_untouched(db, popen_calls, stage="materials_drafted")

    def test_lost_race_keeps_the_folder(self, db, popen_calls, tmp_path, monkeypatch):
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "materials_drafted", folder=folder, briefing=True)
        monkeypatch.setattr(actions, "claim_prep_slot", lambda *a, **k: "invalid_stage")
        assert actions.request_regenerate(db, "fp").outcome == "lost_race"
        assert folder.exists()
        _assert_untouched(db, popen_calls, stage="materials_drafted")

    # Default (materials, job page): 404, already, spend, free, claim.
    # refusals_first=True (board): spend, free, 404, already, claim.

    def test_default_order_unknown_fingerprint_before_refusals(self, db, spend_refuses, free_refuses):
        assert actions.request_regenerate(db, "nope").outcome == "not_found"

    def test_default_order_already_before_refusals(self, db, popen_calls, spend_refuses):
        _job(db, "prep_in_progress")
        assert actions.request_regenerate(db, "fp").outcome == "already"

    def test_default_order_spend_before_free(self, db, popen_calls, spend_refuses, free_refuses):
        _job(db, "scored")
        assert actions.request_regenerate(db, "fp").outcome == "spend_ceiling"
        assert free_refuses == []

    def test_refusals_first_spend_before_lookup(self, db, spend_refuses):
        assert actions.request_regenerate(db, "nope", refusals_first=True).outcome == "spend_ceiling"

    def test_refusals_first_free_before_lookup(self, db, free_refuses):
        assert actions.request_regenerate(db, "nope", refusals_first=True).outcome == "free_refused"

    def test_refusals_first_refusal_before_already(self, db, popen_calls, spend_refuses):
        _job(db, "prep_in_progress")
        assert actions.request_regenerate(db, "fp", refusals_first=True).outcome == "spend_ceiling"

    def test_refusals_first_without_refusals_matches_the_default(self, db, popen_calls):
        assert actions.request_regenerate(db, "nope", refusals_first=True).outcome == "not_found"
        _job(db, "prep_in_progress")
        assert actions.request_regenerate(db, "fp", refusals_first=True).outcome == "already"


# ── a Redo on a job without drafts redoes the research only (#1584) ───────────

REDO_FROM = ["scored", "briefing_ready", "materials_drafted"]


def _files(folder: Path) -> dict[str, str]:
    return {p.name: p.read_text() for p in folder.iterdir()}


def _stage_rows(db: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return [
        tuple(r)
        for r in db.execute(
            "SELECT old_value, new_value, changed_by FROM audit_log WHERE field_changed='stage' ORDER BY id"
        )
    ]


@pytest.fixture()
def removed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every folder a Redo tried to delete; none is."""
    calls: list[str] = []
    monkeypatch.setattr(actions.shutil, "rmtree", lambda path, *_a, **_k: calls.append(str(path)))
    return calls


def _refuse_to_list(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """``chmod`` does nothing for root, so listing ``folder`` is made to fail."""
    real = os.scandir

    def _scandir(path: object = ".") -> object:
        if not isinstance(path, int) and os.fspath(path) == str(folder):  # type: ignore[call-overload]
            raise PermissionError(str(folder))
        return real(path)  # type: ignore[call-overload]

    monkeypatch.setattr(os, "scandir", _scandir)


def _before_the_claim(monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]) -> None:
    """``change`` happens after the gate's checks and just before its claim."""
    real_claim = actions.claim_prep_slot

    def _claim(*args, **kwargs) -> str:
        change()
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(actions, "claim_prep_slot", _claim)


class TestResearchRedo:
    def _researched(self, db: sqlite3.Connection, tmp_path: Path, stage: str = "briefing_ready", **job) -> Path:
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, stage, folder=folder, briefing=True, **job)
        return folder

    def _assert_handed_back(self, db, popen_calls, removed, *, stage: str, mark: str) -> None:
        """The claim landed and was undone: two audit rows, and nothing else is different."""
        assert _stage(db) == stage
        assert _flag_and_folder(db) == _AS_INSERTED[(id(db), "fp")]
        assert _stage_rows(db) == [(stage, "prep_in_progress", mark), ("prep_in_progress", stage, "system")]
        assert (_tasks(db), popen_calls, removed) == ([], [], [])
        assert not db.in_transaction

    @pytest.mark.parametrize("research_only", [False, True])
    @pytest.mark.parametrize("stage", REDO_FROM)
    def test_redo_without_drafts_runs_phase_a_and_deletes_nothing(
        self, db, popen_calls, removed, tmp_path, stage, research_only
    ):
        folder = self._researched(db, tmp_path, stage)
        files = _files(folder)

        r = actions.request_regenerate(db, "fp", research_only=research_only)

        assert r == ActionResult("done", stage="prep_in_progress")
        assert _files(folder) == files and removed == []
        assert _flag_and_folder(db) == (1, str(folder))
        assert _tasks(db) == [("prep", "running")]
        [launched] = popen_calls
        assert "--phase=a" in launched
        assert _stage_rows(db) == [(stage, "prep_in_progress", actions.RESEARCH_REDO)]
        assert actions.research_redo_origin(db, "id_fp") == stage

    @pytest.mark.parametrize("synthetic", [0, 1], ids=["real job with drafts", "outreach job without"])
    def test_redo_with_drafts_is_unchanged(self, db, popen_calls, tmp_path, synthetic):
        folder = self._researched(db, tmp_path, "materials_drafted", synthetic=synthetic)
        if not synthetic:
            (folder / DRAFT).write_text("draft")

        assert actions.request_regenerate(db, "fp").outcome == "done"

        assert not folder.exists()
        assert _flag_and_folder(db) == (1, None)
        [launched] = popen_calls
        assert not any(a.startswith("--phase") for a in launched)
        assert _stage_rows(db) == [("materials_drafted", "prep_in_progress", "system")]
        assert actions.research_redo_origin(db, "id_fp") is None

    def test_a_gone_folder_with_the_drafts_ready_runs_both_phases(self, db, popen_calls, tmp_path):
        self._researched(db, tmp_path, "materials_drafted")
        gone = str(tmp_path / "companies" / "Acme_gone")
        db.execute("UPDATE jobs SET prep_folder_path=? WHERE id='id_fp'", (gone,))
        db.commit()

        assert actions.request_regenerate(db, "fp").outcome == "done"

        assert _flag_and_folder(db) == (1, None)
        assert not any(a.startswith("--phase") for a in popen_calls[0])

    @pytest.mark.parametrize("refusals_first", [False, True])
    @pytest.mark.parametrize("research_only", [False, True])
    @pytest.mark.parametrize("synthetic", [0, 1])
    def test_an_unreadable_folder_is_refused_and_nothing_changes(
        self, db, popen_calls, removed, tmp_path, monkeypatch, synthetic, research_only, refusals_first
    ):
        folder = self._researched(db, tmp_path, "materials_drafted", synthetic=synthetic)
        _refuse_to_list(monkeypatch, folder)

        r = actions.request_regenerate(db, "fp", research_only=research_only, refusals_first=refusals_first)

        assert r == ActionResult("redo_unreadable")
        assert folder.is_dir() and removed == [] and _queue(db) == []
        _assert_untouched(db, popen_calls, stage="materials_drafted")

    @pytest.mark.parametrize("stage", REDO_FROM)
    def test_drafts_that_land_before_the_claim_undo_it(self, db, popen_calls, removed, tmp_path, monkeypatch, stage):
        """A run that failed back to the same stage can leave draft files between the two reads."""
        folder = self._researched(db, tmp_path, stage)
        _before_the_claim(monkeypatch, lambda: (folder / DRAFT).write_text("draft"))

        assert actions.request_regenerate(db, "fp") == ActionResult("redo_changed")

        assert (folder / DRAFT).read_text() == "draft"
        self._assert_handed_back(db, popen_calls, removed, stage=stage, mark=actions.RESEARCH_REDO)

    def test_drafts_that_go_before_the_claim_undo_it(self, db, popen_calls, removed, tmp_path, monkeypatch):
        """The other way round: the user agreed to a full Redo, and the folder now holds research only."""
        folder = self._researched(db, tmp_path, "materials_drafted")
        (folder / DRAFT).write_text("draft")
        _before_the_claim(monkeypatch, (folder / DRAFT).unlink)

        assert actions.request_regenerate(db, "fp") == ActionResult("redo_changed")

        self._assert_handed_back(db, popen_calls, removed, stage="materials_drafted", mark="system")

    def test_a_folder_that_goes_with_the_drafts_ready_undoes_a_research_redo(
        self, db, popen_calls, removed, tmp_path, monkeypatch
    ):
        """The second answer needs the stage from before the claim, or a gone folder would still read as research."""
        folder = self._researched(db, tmp_path, "materials_drafted")
        _before_the_claim(monkeypatch, lambda: folder.rename(tmp_path / "elsewhere"))

        assert actions.request_regenerate(db, "fp") == ActionResult("redo_changed")

        self._assert_handed_back(db, popen_calls, removed, stage="materials_drafted", mark=actions.RESEARCH_REDO)

    @pytest.mark.parametrize("drafts", [False, True])
    def test_a_folder_that_becomes_unreadable_after_the_claim_undoes_it(
        self, db, popen_calls, removed, tmp_path, monkeypatch, drafts
    ):
        folder = self._researched(db, tmp_path, "materials_drafted")
        if drafts:
            (folder / DRAFT).write_text("draft")
        _before_the_claim(monkeypatch, lambda: _refuse_to_list(monkeypatch, folder))

        assert actions.request_regenerate(db, "fp") == ActionResult("redo_unreadable")

        assert folder.is_dir()
        mark = "system" if drafts else actions.RESEARCH_REDO
        self._assert_handed_back(db, popen_calls, removed, stage="materials_drafted", mark=mark)

    @pytest.mark.parametrize("research_only", [False, True])
    @pytest.mark.parametrize("stage", REDO_FROM)
    def test_interview_files_refuse_a_research_redo(self, db, popen_calls, removed, tmp_path, stage, research_only):
        folder = self._researched(db, tmp_path, stage)
        (folder / GUIDE).write_text("guide")

        r = actions.request_regenerate(db, "fp", research_only=research_only)

        assert r == ActionResult("redo_interview_files")
        assert (folder / GUIDE).is_file() and removed == [] and _queue(db) == []
        _assert_untouched(db, popen_calls, stage=stage)

    def test_interview_files_that_land_before_the_claim_undo_it(self, db, popen_calls, removed, tmp_path, monkeypatch):
        folder = self._researched(db, tmp_path)
        _before_the_claim(monkeypatch, lambda: (folder / GUIDE).write_text("guide"))

        assert actions.request_regenerate(db, "fp") == ActionResult("redo_interview_files")

        assert (folder / GUIDE).is_file()
        self._assert_handed_back(db, popen_calls, removed, stage="briefing_ready", mark=actions.RESEARCH_REDO)

    def test_a_full_redo_with_interview_files_is_unchanged(self, db, popen_calls, tmp_path):
        folder = self._researched(db, tmp_path, "materials_drafted")
        (folder / DRAFT).write_text("draft")
        (folder / GUIDE).write_text("guide")

        assert actions.request_regenerate(db, "fp").outcome == "done"

        assert not folder.exists()
        assert not any(a.startswith("--phase") for a in popen_calls[0])

    @pytest.mark.parametrize(
        ("stage", "change"),
        [
            ("materials_drafted", "drafts"),
            ("briefing_ready", "drafts"),
            ("briefing_ready", "outreach"),
            ("briefing_ready", "no folder"),
            ("materials_drafted", "no folder"),
            ("briefing_ready", "no briefing"),
            ("briefing_ready", "archived"),
            ("briefing_ready", "duplicate"),
            ("manual_review", ""),
            ("waitlisted", ""),
            ("rejected", ""),
        ],
    )
    def test_the_new_button_never_starts_a_full_redo(self, db, popen_calls, removed, tmp_path, stage, change):
        folder = self._researched(db, tmp_path, stage)
        if change == "drafts":
            (folder / DRAFT).write_text("draft")
        elif change == "no briefing":
            [briefing] = folder.iterdir()
            briefing.unlink()
        elif change:
            column = {
                "outreach": "synthetic=1",
                "no folder": "prep_folder_path=NULL",
                "archived": "archived_at='2026-03-12T10:00:00+00:00'",
                "duplicate": "dupe_of='x'",
            }[change]
            db.execute(f"UPDATE jobs SET {column} WHERE id='id_fp'")
            db.commit()
        before = _flag_and_folder(db)

        assert actions.request_regenerate(db, "fp", research_only=True) == ActionResult("redo_changed")

        assert folder.is_dir() and removed == [] and _queue(db) == []
        assert (_stage(db), _flag_and_folder(db)) == (stage, before)
        assert (_tasks(db), popen_calls, _stage_rows(db)) == ([], [], [])

    @pytest.mark.parametrize("queue", ["free", "full", "others in line"])
    @pytest.mark.parametrize("refusals_first", [False, True])
    @pytest.mark.parametrize("change", ["drafts", "no folder"])
    def test_a_click_agreed_as_research_never_starts_a_full_redo(
        self, db, popen_calls, removed, tmp_path, change, refusals_first, queue
    ):
        """The older pages' confirm: the text said research only, and the scope is a full Redo by now."""
        folder = self._researched(db, tmp_path, "materials_drafted")
        if change == "drafts":
            (folder / DRAFT).write_text("draft")
        else:
            db.execute("UPDATE jobs SET prep_folder_path=NULL WHERE id='id_fp'")
            db.commit()
        if queue == "full":
            _fill_queue(db)
        elif queue == "others in line":
            _job(db, "scored", fp="first")
            _in_line(db, "first")
        files, before = _files(folder), _flag_and_folder(db)

        r = actions.request_regenerate(db, "fp", agreed="research", refusals_first=refusals_first)

        assert r == ActionResult("redo_changed")
        assert _files(folder) == files and removed == []
        assert prep_queue.entry(db, "id_fp") is None
        assert (_stage(db), _flag_and_folder(db)) == ("materials_drafted", before)
        assert (_tasks(db), popen_calls, _stage_rows(db)) == ([], [], [])

    def test_drafts_that_land_after_the_check_undo_a_click_agreed_as_research(
        self, db, popen_calls, removed, tmp_path, monkeypatch
    ):
        folder = self._researched(db, tmp_path, "materials_drafted")
        _before_the_claim(monkeypatch, lambda: (folder / DRAFT).write_text("draft"))

        assert actions.request_regenerate(db, "fp", agreed="research") == ActionResult("redo_changed")

        assert (folder / DRAFT).read_text() == "draft"
        self._assert_handed_back(db, popen_calls, removed, stage="materials_drafted", mark=actions.RESEARCH_REDO)

    @pytest.mark.parametrize(
        ("asked", "drafts", "agreed"),
        [
            ({"research_only": True}, False, "research"),
            ({"agreed": "research"}, False, "research"),
            # Told "deleted", but there are no drafts: the page of the waiting job says the research stays.
            ({}, False, "research"),
            ({}, True, "all"),
        ],
    )
    @pytest.mark.parametrize("full", [True, False])
    def test_the_row_remembers_what_the_user_agreed_to(self, db, popen_calls, tmp_path, asked, drafts, agreed, full):
        """Whether a full cap or a job in line sent the click to the queue. A second click changes nothing."""
        folder = self._researched(db, tmp_path)
        if drafts:
            (folder / DRAFT).write_text("draft")
        if full:
            _fill_queue(db)
        else:
            _job(db, "scored", fp="first")
            _in_line(db, "first")

        assert actions.request_regenerate(db, "fp", **asked).outcome == "queued"
        second = {"agreed": "all" if agreed == "research" else "research"}
        # A click for less than the folder now asks for is refused before the queue. Either way the row stays.
        assert actions.request_regenerate(db, "fp", **second).outcome == ("redo_changed" if drafts else "queued")

        row = prep_queue.entry(db, "id_fp")
        assert row is not None and (row.action, row.agreed) == ("redo", agreed)
        assert popen_calls == []
        assert db.execute("SELECT COUNT(*) FROM audit_log WHERE job_id='id_fp'").fetchone()[0] == 0

    @pytest.mark.parametrize("research_only", [False, True])
    @pytest.mark.parametrize(
        ("refusal", "outcome"),
        [
            ("spend", "spend_ceiling"),
            ("free", "free_refused"),
            ("posting", "redo_research_no_posting"),
            ("sent", "sent_kept"),
            ("podcast", "prep_running"),
            ("full", "queued"),
        ],
    )
    def test_each_redo_refusal_applies_to_research(
        self, db, popen_calls, removed, tmp_path, monkeypatch, refusal, outcome, research_only
    ):
        folder = self._researched(db, tmp_path, jd="too short" if refusal == "posting" else REAL_POSTING)
        asked: list[str] = []
        if refusal == "spend":
            monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: SPEND)
        elif refusal == "free":
            # Free mode and used-up credit both answer here.
            monkeypatch.setattr(
                "findajob.llm.free_mode.launch_refusal", lambda kind, **_kw: asked.append(kind) or FREE_SENTENCE
            )
        elif refusal == "sent":
            (folder / DRAFT.replace(".md", ".applied-2026-05-14.md")).write_text("sent")
        elif refusal == "podcast":
            _seed_running(db, "podcast")
        elif refusal == "full":
            _fill_queue(db)

        assert actions.request_regenerate(db, "fp", research_only=research_only).outcome == outcome

        assert asked == (["prep"] if refusal == "free" else [])
        assert folder.is_dir() and removed == [] and popen_calls == []
        assert _queue(db) == ([("id_fp", "redo", None)] if refusal == "full" else [])
        assert _stage(db) == "briefing_ready"
        assert _flag_and_folder(db) == _AS_INSERTED[(id(db), "fp")]
        assert _stage_rows(db) == []

    def test_a_launch_that_fails_returns_to_the_start(self, db, tmp_path, monkeypatch):
        folder = self._researched(db, tmp_path, "scored")

        def _boom(*_a, **_k):
            raise OSError("no more processes")

        monkeypatch.setattr(actions.subprocess, "Popen", _boom)
        with pytest.raises(OSError, match="no more processes"):
            actions.request_regenerate(db, "fp", research_only=True)

        assert _stage(db) == "scored"
        assert _flag_and_folder(db)[1] == str(folder)
        assert folder.is_dir()


# ── request_reactivate_and_prep ───────────────────────────────────────────────


class TestRequestReactivateAndPrep:
    def test_unknown_fingerprint(self, db):
        assert actions.request_reactivate_and_prep(db, "nope").outcome == "not_found"

    @pytest.mark.parametrize("stage", ["prep_in_progress", "materials_drafted"])
    def test_already(self, db, popen_calls, stage):
        _job(db, stage)
        assert actions.request_reactivate_and_prep(db, "fp").outcome == "already"
        _assert_untouched(db, popen_calls, stage=stage)

    @pytest.mark.parametrize("stage", ["scored", "briefing_ready", "applied"])
    def test_wrong_stage(self, db, popen_calls, stage):
        _job(db, stage)
        r = actions.request_reactivate_and_prep(db, "fp")
        assert (r.outcome, r.stage) == ("wrong_stage", stage)
        _assert_untouched(db, popen_calls, stage=stage)

    def test_done_moves_the_folder_back_claims_flags_and_launches(self, db, popen_calls, tmp_path):
        waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
        _job(db, "waitlisted", folder=waitlisted, briefing=True)
        r = actions.request_reactivate_and_prep(db, "fp")
        assert (r.outcome, r.stage) == ("done", "prep_in_progress")
        dest = tmp_path / "companies" / "Acme_1"
        assert dest.is_dir()
        assert not waitlisted.exists()
        row = db.execute("SELECT prep_folder_path, apply_flag, stage FROM jobs WHERE fingerprint='fp'").fetchone()
        assert (row["prep_folder_path"], row["apply_flag"], row["stage"]) == (str(dest), 1, "prep_in_progress")
        assert _tasks(db) == [("prep", "running")]
        assert not any(a.startswith("--phase") for a in popen_calls[0])
        # One audit row (waitlisted -> prep_in_progress), written by the claim.
        assert [
            (a["old_value"], a["new_value"])
            for a in db.execute("SELECT old_value, new_value FROM audit_log WHERE field_changed='stage'")
        ] == [("waitlisted", "prep_in_progress")]

    def test_done_without_a_folder(self, db, popen_calls):
        _job(db, "waitlisted")
        assert actions.request_reactivate_and_prep(db, "fp").outcome == "done"

    def test_source_event_names_the_log_line(self, db, popen_calls):
        _job(db, "waitlisted")
        actions.request_reactivate_and_prep(db, "fp")
        assert '"web_reactivate_and_prep_dispatched"' in Path(audit.LOG_PATH).read_text()

    def test_spend_refusal_leaves_the_row_waitlisted_with_its_folder(self, db, popen_calls, tmp_path, spend_refuses):
        waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
        _job(db, "waitlisted", folder=waitlisted, briefing=True)
        r = actions.request_reactivate_and_prep(db, "fp")
        assert (r.outcome, r.spend) == ("spend_ceiling", SPEND)
        assert waitlisted.is_dir()
        _assert_untouched(db, popen_calls, stage="waitlisted")

    def test_free_refusal_asks_for_prep(self, db, popen_calls, free_refuses):
        _job(db, "waitlisted")
        r = actions.request_reactivate_and_prep(db, "fp")
        assert (r.outcome, r.sentence) == ("free_refused", FREE_SENTENCE)
        assert free_refuses == ["prep"]
        _assert_untouched(db, popen_calls, stage="waitlisted")

    def test_order_stage_before_refusals_and_spend_before_free(self, db, popen_calls, spend_refuses, free_refuses):
        _job(db, "scored", fp="a")
        assert actions.request_reactivate_and_prep(db, "a").outcome == "wrong_stage"
        _job(db, "waitlisted", fp="b")
        assert actions.request_reactivate_and_prep(db, "b").outcome == "spend_ceiling"
        assert free_refuses == []

    def test_queue_full_waits_in_line(self, db, popen_calls, tmp_path):
        _fill_queue(db)
        waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
        _job(db, "waitlisted", folder=waitlisted, briefing=True)
        assert actions.request_reactivate_and_prep(db, "fp") == ActionResult("queued", stage="waitlisted")
        assert _queue(db) == [("id_fp", "bring_back", None)]
        assert waitlisted.is_dir()
        _assert_untouched(db, popen_calls, stage="waitlisted")

    def test_lost_race(self, db, popen_calls, tmp_path, monkeypatch):
        waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
        _job(db, "waitlisted", folder=waitlisted, briefing=True)
        monkeypatch.setattr(actions, "claim_prep_slot", lambda *a, **k: "invalid_stage")
        assert actions.request_reactivate_and_prep(db, "fp").outcome == "lost_race"
        assert waitlisted.is_dir()
        _assert_untouched(db, popen_calls, stage="waitlisted")


# ── the queue: a click waits in line instead of being refused (#1523) ─────────

# queue action -> its gate, and a stage a click on it starts from
_CLICKS: dict[str, tuple[Callable[..., ActionResult], str]] = {
    "research": (actions.request_prep, "scored"),
    "write": (actions.request_continue_prep, "briefing_ready"),
    "redo": (actions.request_regenerate, "materials_drafted"),
    "bring_back": (actions.request_reactivate_and_prep, "waitlisted"),
}


def _in_line(db: sqlite3.Connection, fp: str, action: str = "research", *, hold: str | None = None) -> None:
    """Give the job a queue row, in line or held."""
    assert prep_queue.add(db, f"id_{fp}", action, _stage(db, fp), "all" if action == "redo" else None)
    db.execute("UPDATE prep_queue SET hold_reason=? WHERE job_id=?", (hold, f"id_{fp}"))
    db.commit()


@pytest.mark.parametrize("action", _CLICKS)
class TestAClickQueues:
    def _click_job(
        self, db: sqlite3.Connection, tmp_path: Path, action: str
    ) -> tuple[Callable[..., ActionResult], str]:
        """The clicked job, with a folder. Research's folder holds no briefing, or the click would show it instead."""
        gate, stage = _CLICKS[action]
        parent = tmp_path / "companies" / ("_waitlisted" if action == "bring_back" else "")
        _job(db, stage, folder=parent / "Acme_1", briefing=action != "research")
        return gate, stage

    def test_a_full_cap_adds_one_row_and_changes_nothing_else(self, db, popen_calls, tmp_path, action):
        _fill_queue(db)
        gate, stage = self._click_job(db, tmp_path, action)
        folder = Path(str(_flag_and_folder(db)[1]))
        files = sorted(p.name for p in folder.iterdir())

        assert gate(db, "fp") == ActionResult("queued", stage=stage)

        assert _queue(db) == [("id_fp", action, None)]
        assert sorted(p.name for p in folder.iterdir()) == files
        _assert_untouched(db, popen_calls, stage=stage)
        assert Path(audit.LOG_PATH).read_text().count('"prep_queued"') == 1

    def test_a_free_slot_with_another_job_in_line_goes_to_the_back(self, db, popen_calls, tmp_path, action):
        _job(db, "scored", fp="first")
        _in_line(db, "first")
        gate, stage = self._click_job(db, tmp_path, action)

        assert gate(db, "fp").outcome == "queued"

        assert _queue(db) == [("id_first", "research", None), ("id_fp", action, None)]
        _assert_untouched(db, popen_calls, stage=stage)

    def test_only_held_jobs_waiting_starts_at_once(self, db, popen_calls, tmp_path, action):
        _job(db, "scored", fp="held")
        _in_line(db, "held", hold="budget")
        gate, _ = self._click_job(db, tmp_path, action)

        assert gate(db, "fp") == ActionResult("done", stage="prep_in_progress")

        assert _queue(db) == [("id_held", "research", "budget")]
        assert len(_prep_popens(popen_calls)) == 1

    @pytest.mark.parametrize("full", [True, False])
    def test_a_second_click_keeps_the_row_and_its_place(self, db, popen_calls, tmp_path, action, full):
        if full:
            _fill_queue(db)
        gate, stage = self._click_job(db, tmp_path, action)
        _in_line(db, "fp", action)
        _job(db, "scored", fp="later")
        _in_line(db, "later")
        before = prep_queue.rows(db)

        assert gate(db, "fp") == ActionResult("queued", stage=stage)

        assert prep_queue.rows(db) == before
        _assert_untouched(db, popen_calls, stage=stage)
        log = Path(audit.LOG_PATH)
        assert not log.exists() or '"prep_queued"' not in log.read_text()

    def test_a_click_for_another_action_keeps_the_first_one(self, db, popen_calls, tmp_path, action):
        gate, stage = self._click_job(db, tmp_path, action)
        first = "write" if action == "redo" else "redo"
        _in_line(db, "fp", first)

        assert gate(db, "fp") == ActionResult("queued", stage=stage)

        assert _queue(db) == [("id_fp", first, None)]
        _assert_untouched(db, popen_calls, stage=stage)

    @pytest.mark.parametrize("reason", ["budget", "credit"])
    def test_a_click_on_a_held_job_leaves_it_held(self, db, popen_calls, tmp_path, action, reason):
        gate, stage = self._click_job(db, tmp_path, action)
        _in_line(db, "fp", action, hold=reason)

        assert gate(db, "fp") == ActionResult("queued", stage=stage, held=True)

        assert _queue(db) == [("id_fp", action, reason)]
        _assert_untouched(db, popen_calls, stage=stage)

    @pytest.mark.parametrize("full", [True, False])
    def test_the_budget_refusal_comes_first(self, db, popen_calls, tmp_path, action, full, spend_refuses):
        """Every slot taken, or a free slot with a job in line: over budget is refused, never queued."""
        _fill_queue(db) if full else _job(db, "scored", fp="first")
        if not full:
            _in_line(db, "first")
        before = prep_queue.rows(db)
        gate, stage = self._click_job(db, tmp_path, action)

        assert gate(db, "fp") == ActionResult("spend_ceiling", spend=SPEND)

        assert prep_queue.rows(db) == before
        _assert_untouched(db, popen_calls, stage=stage)

    def test_the_free_mode_refusal_comes_first(self, db, popen_calls, tmp_path, action, free_refuses):
        _fill_queue(db)
        gate, stage = self._click_job(db, tmp_path, action)

        assert gate(db, "fp").outcome == "free_refused"

        assert _queue(db) == []
        _assert_untouched(db, popen_calls, stage=stage)

    @pytest.mark.parametrize("stage", ["prep_in_progress", "applied", "offer"])
    def test_a_stage_refusal_comes_first(self, db, popen_calls, action, stage):
        _fill_queue(db)
        _job(db, stage)

        assert _CLICKS[action][0](db, "fp").outcome in ("already", "wrong_stage")

        assert _queue(db) == []
        _assert_untouched(db, popen_calls, stage=stage)

    @pytest.mark.parametrize("own_row", [True, False])
    def test_a_running_prep_of_the_job_comes_first(self, db, popen_calls, tmp_path, action, own_row):
        """Also for a job with a row: the row must not hide the refusal."""
        _job(db, "scored", fp="first")
        _in_line(db, "first")
        gate, stage = self._click_job(db, tmp_path, action)
        if own_row:
            _in_line(db, "fp", action)
        before = prep_queue.rows(db)
        db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fp', 'prep', 'running')")
        db.commit()

        assert gate(db, "fp").outcome == "prep_running"

        assert prep_queue.rows(db) == before
        assert _stage(db) == stage
        assert popen_calls == []

    def test_an_unknown_job_adds_no_row(self, db, popen_calls, action):
        _fill_queue(db)
        assert _CLICKS[action][0](db, "nope").outcome == "not_found"
        assert _queue(db) == []

    @pytest.mark.parametrize(
        ("change", "outcome"),
        [
            ("UPDATE jobs SET archived_at='2026-03-12T10:00:00+00:00' WHERE id='id_fp'", "lost_race"),
            ("UPDATE jobs SET stage='rejected' WHERE id='id_fp'", "lost_race"),
            ("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fp', 'prep', 'running')", "prep_running"),
        ],
        ids=["archived", "moved", "started"],
    )
    @pytest.mark.parametrize("full", [True, False])
    def test_a_change_between_the_read_and_the_insert_adds_no_row(
        self, db, popen_calls, tmp_path, monkeypatch, action, full, change, outcome
    ):
        """The change commits just before the insert, whether a full cap or a job in line led to it."""
        if full:
            _fill_queue(db)
        else:
            _job(db, "scored", fp="first")
            _in_line(db, "first")
        gate, _ = self._click_job(db, tmp_path, action)
        real_add = prep_queue.add

        def _add(conn, *args):
            conn.execute(change)
            conn.commit()
            return real_add(conn, *args)

        monkeypatch.setattr(prep_queue, "add", _add)

        assert gate(db, "fp").outcome == outcome

        assert prep_queue.entry(db, "id_fp") is None
        assert popen_calls == []

    def test_another_click_that_queued_it_first_wins(self, db, popen_calls, tmp_path, monkeypatch, action):
        _fill_queue(db)
        gate, stage = self._click_job(db, tmp_path, action)
        real_add = prep_queue.add

        def _add(conn, *args):
            assert real_add(conn, *args)
            return real_add(conn, *args)

        monkeypatch.setattr(prep_queue, "add", _add)

        assert gate(db, "fp") == ActionResult("queued", stage=stage)
        assert _queue(db) == [("id_fp", action, None)]

    def test_a_start_from_the_queue_never_waits_again(self, db, popen_calls, tmp_path, action):
        """With every slot taken the pass must hear ``queue_full``; with others in line it still starts."""
        gate, _ = self._click_job(db, tmp_path, action)
        _in_line(db, "fp", action)
        _job(db, "scored", fp="later")
        _in_line(db, "later")
        row = prep_queue.entry(db, "id_fp")
        assert row is not None
        _fill_queue(db)
        assert gate(db, "fp", queue_id=row.id) == ActionResult("queue_full")
        assert prep_queue.entry(db, "id_fp") == row

        db.execute("UPDATE jobs SET stage='briefing_ready' WHERE id LIKE 'busy-%'")
        db.commit()
        assert gate(db, "fp", queue_id=row.id).outcome == "done"
        assert _queue(db) == [("id_later", "research", None)]


class TestAKeptBriefingAndTheQueue:
    def test_write_shows_the_briefing_first_so_the_row_stays(self, db, popen_calls, tmp_path):
        """The stage change deletes a job's row, so it has to come before the row."""
        _fill_queue(db)
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=True)

        r = actions.request_continue_prep(db, "fp", resurface_kept_briefing=True)

        assert r == ActionResult("queued", stage="briefing_ready")
        assert _stage(db) == "briefing_ready"
        assert _queue(db) == [("id_fp", "write", None)]
        assert popen_calls == []

    def test_research_shows_the_briefing_and_queues_nothing(self, db, popen_calls, tmp_path):
        _fill_queue(db)
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=True)
        assert actions.request_prep(db, "fp") == ActionResult("done", stage="briefing_ready")
        assert _queue(db) == []

    @pytest.mark.parametrize("hold", [None, "credit"])
    @pytest.mark.parametrize("click", ["research", "write"])
    def test_a_click_does_not_take_a_waiting_redo_out_of_the_queue(self, db, popen_calls, tmp_path, click, hold):
        """Showing the kept briefing would change the stage, and with it delete the Redo's row."""
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=True)
        _in_line(db, "fp", "redo", hold=hold)

        if click == "research":
            r = actions.request_prep(db, "fp")
        else:
            r = actions.request_continue_prep(db, "fp", resurface_kept_briefing=True)

        assert r == ActionResult("queued", stage="scored", held=hold is not None)
        assert _queue(db) == [("id_fp", "redo", hold)]
        _assert_untouched(db, popen_calls, stage="scored")

    @pytest.mark.parametrize("click", ["research", "write"])
    def test_a_click_on_a_waiting_job_is_still_refused_over_budget(
        self, db, popen_calls, tmp_path, spend_refuses, click
    ):
        _job(db, "scored", folder=tmp_path / "companies" / "Acme_1", briefing=True)
        _in_line(db, "fp", "redo", hold="budget")
        if click == "research":
            r = actions.request_prep(db, "fp")
        else:
            r = actions.request_continue_prep(db, "fp", resurface_kept_briefing=True)
        assert r == ActionResult("spend_ceiling", spend=SPEND)
        assert _queue(db) == [("id_fp", "redo", "budget")]
        _assert_untouched(db, popen_calls, stage="scored")

    def test_write_on_a_waiting_job_with_no_briefing_is_still_wrong_stage(self, db, popen_calls):
        _job(db, "scored")
        _in_line(db, "fp")
        r = actions.request_continue_prep(db, "fp", resurface_kept_briefing=True)
        assert r == ActionResult("wrong_stage", stage="scored")
        assert _queue(db) == [("id_fp", "research", None)]


class TestRedoNeedsAPosting:
    @pytest.mark.parametrize("jd", [None, "", "too short", *FETCH_STAND_INS])
    @pytest.mark.parametrize("full", [True, False])
    def test_refused_before_anything_is_deleted_or_queued(self, db, popen_calls, tmp_path, jd, full):
        if full:
            _fill_queue(db)
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "materials_drafted", folder=folder, briefing=True, jd=jd)
        (folder / DRAFT).write_text("draft")
        files = sorted(p.name for p in folder.iterdir())

        assert actions.request_regenerate(db, "fp") == ActionResult("redo_no_posting")

        assert sorted(p.name for p in folder.iterdir()) == files
        assert _queue(db) == []
        _assert_untouched(db, popen_calls, stage="materials_drafted")

    def test_an_outreach_job_needs_none(self, db, popen_calls):
        _job(db, "materials_drafted", jd=None, synthetic=1)
        assert actions.request_regenerate(db, "fp").outcome == "done"

    def test_drafts_that_were_sent_answer_first(self, db, popen_calls, tmp_path):
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "materials_drafted", folder=folder, jd=None)
        (folder / "Resume.applied-2026-05-14.md").write_text("sent")
        _fill_queue(db)
        assert actions.request_regenerate(db, "fp") == ActionResult("sent_kept")
        assert _queue(db) == []


# ── request_interview ─────────────────────────────────────────────────────────


def _interview_popens(popen_calls: list[list[str]]) -> list[list[str]]:
    return [c for c in popen_calls if "interview_prep.py" in c[1]]


@pytest.fixture()
def researched(tmp_path: Path) -> Path:
    """Where the job's folder goes; ``_job(..., folder=researched, briefing=True)`` puts the research in it."""
    return tmp_path / "companies" / "_applied" / "Acme_1"


class TestRequestInterview:
    def test_unknown_fingerprint(self, db):
        assert actions.request_interview(db, "nope").outcome == "not_found"

    def test_from_applied_changes_stage_and_launches(self, db, popen_calls, researched):
        _job(db, "applied", folder=researched, briefing=True)
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage, r.stage_changed, r.launch_note) == ("done", "interview", True, None)
        assert _stage(db) == "interview"
        assert _tasks(db) == [("interview_prep", "running")]
        assert len(_interview_popens(popen_calls)) == 1
        assert "--research" not in popen_calls[0]

    def test_reclick_at_interview_regenerates_without_a_stage_change(self, db, popen_calls, researched):
        _job(db, "interview", folder=researched, briefing=True)
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage_changed, r.launch_note) == ("done", False, None)
        assert _audit_rows(db, "id_fp") == 0
        assert len(_interview_popens(popen_calls)) == 1

    @pytest.mark.parametrize("briefing", [True, False])
    def test_run_already_in_flight_launches_nothing(self, db, popen_calls, researched, briefing):
        _job(db, "interview", folder=researched, briefing=briefing)
        db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fp', 'interview_prep', 'running')")
        db.commit()
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage_changed, r.launch_note) == ("done", False, "already_running")
        assert _interview_popens(popen_calls) == []

    @pytest.mark.parametrize("briefing", [True, False])
    def test_run_already_in_flight_with_a_stage_change(self, db, popen_calls, researched, briefing):
        _job(db, "applied", folder=researched, briefing=briefing)
        db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fp', 'interview_prep', 'running')")
        db.commit()
        r = actions.request_interview(db, "fp")
        assert (r.stage_changed, r.launch_note) == (True, "already_running")
        assert _stage(db) == "interview"

    @pytest.mark.parametrize("stage", ["applied", "response_received", "offer"])
    @pytest.mark.parametrize("notes", [True, False])
    def test_a_used_up_budget_records_the_stage_but_does_not_launch(
        self, db, popen_calls, spend_refuses, free_refuses, researched, stage, notes
    ):
        _job(db, stage, folder=researched, briefing=True)
        if notes:
            (researched / "Tester Interview Prep - Acme - Sr Ops - 20260513-120000.md").write_text("Notes.")
        assert actions.request_interview(db, "fp") == ActionResult(
            "done",
            stage="interview",
            stage_changed=True,
            launch_note="over_budget",
            sentence=actions.INTERVIEW_OVER_BUDGET_NOTES_KEPT if notes else actions.INTERVIEW_OVER_BUDGET,
        )
        assert _stage(db) == "interview"
        assert _audit_rows(db, "id_fp") == 1
        assert _tasks(db) == [] and popen_calls == [] and free_refuses == []

    def test_a_used_up_budget_at_interview_changes_nothing(self, db, popen_calls, spend_refuses, researched):
        _job(db, "interview", folder=researched, briefing=True)
        assert actions.request_interview(db, "fp") == ActionResult("spend_ceiling", spend=SPEND)
        _assert_untouched(db, popen_calls, stage="interview")

    @pytest.mark.parametrize("stage", ["applied", "interview"])
    def test_a_run_already_going_is_named_before_the_budget(self, db, popen_calls, spend_refuses, researched, stage):
        _job(db, stage, folder=researched, briefing=True)
        db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fp', 'interview_prep', 'running')")
        db.commit()
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage_changed, r.launch_note) == ("done", stage == "applied", "already_running")
        assert _stage(db) == "interview" and popen_calls == []

    @pytest.mark.parametrize("case", ["no_research", "folder_unreadable", "posting_missing"])
    @pytest.mark.parametrize("stage", ["applied", "interview"])
    def test_what_is_missing_is_named_before_the_budget(self, db, popen_calls, spend_refuses, researched, stage, case):
        if case == "folder_unreadable":
            _spoil_the_briefing(researched)
        folder = None if case == "no_research" else researched
        posting = None if case == "posting_missing" else REAL_POSTING
        _job(db, stage, folder=folder, briefing=case == "posting_missing", jd=posting)
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage_changed, r.launch_note) == ("done", stage == "applied", case)
        assert "budget" not in (r.sentence or "")
        assert _stage(db) == "interview" and popen_calls == []

    def test_free_refusal_still_records_the_stage_but_does_not_launch(self, db, popen_calls, free_refuses, researched):
        _job(db, "applied", folder=researched, briefing=True)
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage, r.stage_changed, r.launch_note, r.sentence) == (
            "done",
            "interview",
            True,
            "free_refused",
            FREE_SENTENCE,
        )
        assert free_refuses == ["interview_prep"]
        assert _stage(db) == "interview"
        assert _tasks(db) == []
        assert popen_calls == []

    def test_free_refusal_at_interview_changes_nothing(self, db, popen_calls, free_refuses, researched):
        _job(db, "interview", folder=researched, briefing=True)
        r = actions.request_interview(db, "fp")
        assert (r.stage_changed, r.launch_note) == (False, "free_refused")
        assert _stage(db) == "interview"
        assert popen_calls == []

    @pytest.mark.parametrize("jd", [*FETCH_STAND_INS, "too short", "", None])
    @pytest.mark.parametrize("stage", ["applied", "interview"])
    def test_missing_posting_records_the_stage_but_launches_nothing(self, db, popen_calls, researched, jd, stage):
        _job(db, stage, jd=jd, folder=researched, briefing=True)
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage, r.stage_changed, r.launch_note, r.sentence) == (
            "done",
            "interview",
            stage == "applied",
            "posting_missing",
            actions.INTERVIEW_POSTING_PASTE,
        )
        assert _stage(db) == "interview"
        assert _tasks(db) == []
        assert popen_calls == []

    def test_missing_posting_comes_before_the_free_refusal(self, db, popen_calls, free_refuses, researched):
        _job(db, "applied", jd="[No description available]", folder=researched, briefing=True)
        r = actions.request_interview(db, "fp")
        assert r.launch_note == "posting_missing"
        assert free_refuses == []

    def test_synthetic_job_with_a_short_posting_still_launches(self, db, popen_calls, researched):
        _job(db, "applied", jd="short", synthetic=1, folder=researched, briefing=True)
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.launch_note) == ("done", None)
        assert len(_interview_popens(popen_calls)) == 1

    def test_free_refusal_still_applies_to_a_real_posting(self, db, popen_calls, free_refuses, researched):
        _job(db, "applied", folder=researched, briefing=True)
        assert actions.request_interview(db, "fp").launch_note == "free_refused"

    def test_unknown_fingerprint_before_spend(self, db, spend_refuses):
        assert actions.request_interview(db, "nope").outcome == "not_found"


# ── interview prep without research (#1585) ───────────────────────────────────

NO_RESEARCH = "findajob hasn't researched this company yet, so it hasn't started your interview notes."
UNREADABLE = (
    "findajob can't open this job's folder, so it can't tell whether the research is already done. "
    "It started nothing, so you don't pay twice."
)


def _spoil_the_briefing(folder: Path) -> Path:
    """A briefing that is not text: whether the research is there cannot be told."""
    folder.mkdir(parents=True, exist_ok=True)
    briefing = folder / "Tester Briefing - Acme.md"
    briefing.write_bytes(b"\xff\xfe\x00bad")
    return briefing


@pytest.mark.parametrize(("stage", "lead"), [("applied", "Marked as interviewing. "), ("interview", "")])
class TestInterviewWithoutResearch:
    @pytest.mark.parametrize("jd", [REAL_POSTING, None])
    def test_interview_without_research_records_the_stage_only(self, db, popen_calls, free_refuses, stage, lead, jd):
        """The missing research is named before a missing posting and before the free-mode refusal."""
        _job(db, stage, jd=jd)
        assert actions.request_interview(db, "fp") == ActionResult(
            "done",
            stage="interview",
            stage_changed=stage == "applied",
            launch_note="no_research",
            sentence=lead + NO_RESEARCH,
        )
        assert _stage(db) == "interview"
        assert _tasks(db) == [] and popen_calls == [] and free_refuses == []

    def test_interview_with_an_unreadable_folder_launches_nothing(self, db, popen_calls, researched, stage, lead):
        _spoil_the_briefing(researched)
        _job(db, stage, folder=researched)
        assert actions.request_interview(db, "fp") == ActionResult(
            "done",
            stage="interview",
            stage_changed=stage == "applied",
            launch_note="folder_unreadable",
            sentence=lead + UNREADABLE,
        )
        assert _stage(db) == "interview"
        assert _tasks(db) == [] and popen_calls == []


def test_outreach_with_approved_research_launches(db, popen_calls):
    """The approved research is already paid for: the notes start, and it cannot be bought again."""
    _job(db, "applied", jd=None, synthetic=1)
    db.execute("UPDATE jobs SET speculative_briefing_folder='Acme_Outreach' WHERE id='id_fp'")
    db.execute(
        "INSERT INTO speculative_requests (company, status, briefing_folder, briefing_md) "
        "VALUES ('Acme', 'approved', 'Acme_Outreach', 'What the company does.')"
    )
    db.commit()
    r = actions.request_interview(db, "fp")
    assert (r.outcome, r.launch_note) == ("done", None)
    assert [c[2:] for c in popen_calls] == [["--", "Acme", "Sr Ops", "id_fp"]]

    db.execute("UPDATE background_tasks SET status='failed'")
    db.commit()
    assert actions.request_interview_research(db, "fp").outcome == "already"
    assert len(popen_calls) == 1


def test_interview_research_gate_order(db, popen_calls, monkeypatch, researched):
    """Everything is against the click; each step lifts the refusal that answered."""
    asked: list[str] = []
    monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: SPEND)
    monkeypatch.setattr(
        "findajob.llm.free_mode.launch_refusal", lambda kind, **_kw: asked.append(kind) or FREE_SENTENCE
    )
    briefing = _spoil_the_briefing(researched)
    _job(db, "applied", folder=researched, jd=None)
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fp', 'interview_prep', 'running')")
    db.commit()

    def _click(sql: str | None = None) -> ActionResult:
        if sql is not None:
            db.execute(sql)
            db.commit()
        return actions.request_interview_research(db, "fp")

    assert actions.request_interview_research(db, "nope") == ActionResult("not_found")
    assert _click() == ActionResult("wrong_stage", stage="applied")
    archive = "UPDATE jobs SET stage='interview', archived_at='2026-03-20 10:00:00'"
    assert _click(archive) == ActionResult("wrong_stage", stage="interview")
    assert _click("UPDATE jobs SET archived_at=NULL") == ActionResult("already", stage="interview")
    assert _click("UPDATE background_tasks SET status='failed'") == ActionResult(
        "folder_unreadable", stage="interview", sentence=UNREADABLE
    )
    briefing.write_text("Notes.", encoding="utf-8")
    assert _click() == ActionResult("already", stage="interview")
    briefing.unlink()
    assert _click() == ActionResult("posting_missing", stage="interview")
    assert _click(f"UPDATE jobs SET raw_jd_text='{REAL_POSTING}'") == ActionResult("spend_ceiling", spend=SPEND)
    assert asked == []
    monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: None)
    assert _click() == ActionResult("free_refused", sentence=FREE_SENTENCE)
    assert asked == ["interview_research"]
    assert popen_calls == [] and _tasks(db) == [("interview_prep", "failed")]

    monkeypatch.setattr("findajob.llm.free_mode.launch_refusal", lambda _kind, **_kw: None)
    before = dict(db.execute("SELECT * FROM jobs").fetchone())
    assert _click() == ActionResult("done", stage="interview")
    assert [c[2:] for c in popen_calls] == [["--research", "--", "Acme", "Sr Ops", "id_fp"]]
    assert _tasks(db) == [("interview_prep", "failed"), ("interview_prep", "running")]
    assert dict(db.execute("SELECT * FROM jobs").fetchone()) == before
    assert _audit_rows(db, "id_fp") == 0


def test_a_second_research_click_starts_nothing(db, popen_calls):
    _job(db, "interview")
    assert actions.request_interview_research(db, "fp").outcome == "done"
    assert actions.request_interview_research(db, "fp") == ActionResult("already", stage="interview")
    assert actions.request_interview(db, "fp").launch_note == "already_running"
    assert len(popen_calls) == 1


def test_two_connections_start_one_run(db, tmp_path, popen_calls, monkeypatch):
    """The other click lands after this one passed every check: the task row lets one through."""
    _job(db, "interview")
    other = sqlite3.connect(tmp_path / "pipeline.db")
    other.row_factory = sqlite3.Row
    real = actions._free_refusal
    answers: list[str] = []

    def _the_other_click_first(kind: str) -> ActionResult | None:
        monkeypatch.setattr(actions, "_free_refusal", real)
        answers.append(actions.request_interview_research(other, "fp").outcome)
        return real(kind)

    monkeypatch.setattr(actions, "_free_refusal", _the_other_click_first)
    answers.append(actions.request_interview_research(db, "fp").outcome)
    other.close()
    assert answers == ["done", "already"]
    assert len(popen_calls) == 1 and _tasks(db) == [("interview_prep", "running")]


# ── a running prep task of the job (#1413) ────────────────────────────────────


def _seed_running(db: sqlite3.Connection, kind: str, fp: str = "fp") -> None:
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, 'running')", (f"id_{fp}", kind))
    db.commit()


def _assert_refused_by_the_run(db: sqlite3.Connection, popen_calls: list, *, stage: str, kind: str) -> None:
    """A refusal for a running prep task changes nothing: the stage, the one seeded task, no process, no audit row."""
    assert _stage(db) == stage
    assert _tasks(db) == [(kind, "running")]
    assert popen_calls == []
    assert _audit_rows(db, "id_fp") == 0


class TestPrepRunning:
    """Phase B under ``--phase=all`` runs while the row sits at ``briefing_ready``; only the task row says so."""

    @pytest.mark.parametrize("refusals_first", [False, True])
    def test_continue_prep_refuses(self, db, popen_calls, refusals_first):
        _job(db, "briefing_ready")
        _seed_running(db, "prep")
        r = actions.request_continue_prep(db, "fp", refusals_first=refusals_first)
        assert (r.outcome, r.stage) == ("prep_running", "briefing_ready")
        _assert_refused_by_the_run(db, popen_calls, stage="briefing_ready", kind="prep")

    @pytest.mark.parametrize("refusals_first", [False, True])
    def test_regenerate_refuses_and_keeps_the_folder(self, db, popen_calls, tmp_path, refusals_first):
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "briefing_ready", folder=folder, briefing=True)
        _seed_running(db, "prep")
        r = actions.request_regenerate(db, "fp", refusals_first=refusals_first)
        assert (r.outcome, r.stage) == ("prep_running", "briefing_ready")
        assert folder.is_dir()
        assert any(folder.iterdir())
        _assert_refused_by_the_run(db, popen_calls, stage="briefing_ready", kind="prep")

    def test_continue_prep_race_a_run_that_starts_after_the_early_check_still_loses(self, db, popen_calls, monkeypatch):
        _job(db, "briefing_ready")

        def _spend_then_a_run_starts(db_: sqlite3.Connection) -> None:
            _seed_running(db_, "prep_phase_b")

        monkeypatch.setattr(actions, "_spend_refusal", _spend_then_a_run_starts)
        r = actions.request_continue_prep(db, "fp")
        assert r.outcome == "prep_running"
        _assert_refused_by_the_run(db, popen_calls, stage="briefing_ready", kind="prep_phase_b")

    def test_regenerate_race_a_run_that_starts_after_the_early_check_deletes_nothing(
        self, db, popen_calls, tmp_path, monkeypatch
    ):
        folder = tmp_path / "companies" / "Acme_1"
        _job(db, "briefing_ready", folder=folder, briefing=True)
        removed: list[str] = []
        monkeypatch.setattr(actions.shutil, "rmtree", lambda p, *a, **k: removed.append(str(p)))

        def _spend_then_a_run_starts(db_: sqlite3.Connection) -> None:
            _seed_running(db_, "prep_phase_b")

        monkeypatch.setattr(actions, "_spend_refusal", _spend_then_a_run_starts)
        r = actions.request_regenerate(db, "fp")
        assert r.outcome == "prep_running"
        assert removed == []
        assert folder.is_dir()
        _assert_refused_by_the_run(db, popen_calls, stage="briefing_ready", kind="prep_phase_b")

    def test_prep_loses_the_claim_to_a_run_that_owns_the_job(self, db, popen_calls):
        """Phase A from a row a Phase B run owns: the claim, not an early check, refuses."""
        _job(db, "scored")
        _seed_running(db, "prep_phase_b")
        r = actions.request_prep(db, "fp")
        assert r.outcome == "prep_running"
        _assert_refused_by_the_run(db, popen_calls, stage="scored", kind="prep_phase_b")

    def test_prep_race_a_reject_that_lands_between_the_read_and_the_claim_wins(self, db, popen_calls, monkeypatch):
        _job(db, "scored")

        def _rejected_meanwhile(db_: sqlite3.Connection, _job_id: str) -> bool:
            db_.execute("UPDATE jobs SET stage='rejected' WHERE fingerprint='fp'")
            db_.commit()
            return False

        monkeypatch.setattr(actions, "resurface_briefing", _rejected_meanwhile)
        r = actions.request_prep(db, "fp")
        assert r.outcome == "lost_race"
        assert _stage(db) == "rejected"
        assert _tasks(db) == []
        assert _audit_rows(db, "id_fp") == 0
        assert popen_calls == []

    def test_reactivate_and_prep_refuses_while_a_run_owns_the_job(self, db, popen_calls, tmp_path):
        waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
        _job(db, "waitlisted", folder=waitlisted, briefing=True)
        _seed_running(db, "prep")
        r = actions.request_reactivate_and_prep(db, "fp")
        assert r.outcome == "prep_running"
        assert waitlisted.is_dir()
        _assert_refused_by_the_run(db, popen_calls, stage="waitlisted", kind="prep")
