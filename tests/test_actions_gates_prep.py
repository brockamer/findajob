"""The five prep-launching gate functions in ``findajob.actions`` (#1401, Task 2).

``request_prep``, ``request_continue_prep``, ``request_regenerate``,
``request_reactivate_and_prep`` and ``request_interview`` run every gate in a
fixed order, do the transition and return an ``ActionResult``. The board, the
materials page and (later) the job page turn that result into their own
responses. These tests run the functions directly on a migrated database with
``subprocess.Popen`` faked, so a refusal that leaked a write or a launch shows
up here and not only through a route.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.actions import ActionResult
from findajob.spend_ceiling import LaunchGateRefusal
from tests.conftest import init_test_db
from tests.fetch_stand_ins import FETCH_STAND_INS

SPEND = LaunchGateRefusal(ceiling_usd=50.0, current_sum_usd=51.23)
FREE_SENTENCE = "The free limit is used up for today."
REAL_POSTING = "Coordinate weekly deliveries across two warehouses and lead the operations team."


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

    def test_queue_full(self, db, popen_calls):
        _fill_queue(db)
        _job(db, "scored")
        assert actions.request_prep(db, "fp").outcome == "queue_full"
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

    def test_queue_full(self, db, popen_calls):
        _fill_queue(db)
        _job(db, "briefing_ready")
        assert actions.request_continue_prep(db, "fp").outcome == "queue_full"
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
        assert actions.request_regenerate(db, "fp").outcome == "queue_full"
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

    def test_queue_full(self, db, popen_calls, tmp_path):
        _fill_queue(db)
        waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
        _job(db, "waitlisted", folder=waitlisted, briefing=True)
        assert actions.request_reactivate_and_prep(db, "fp").outcome == "queue_full"
        assert waitlisted.is_dir()
        _assert_untouched(db, popen_calls, stage="waitlisted")

    def test_lost_race(self, db, popen_calls, tmp_path, monkeypatch):
        waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
        _job(db, "waitlisted", folder=waitlisted, briefing=True)
        monkeypatch.setattr(actions, "claim_prep_slot", lambda *a, **k: "invalid_stage")
        assert actions.request_reactivate_and_prep(db, "fp").outcome == "lost_race"
        assert waitlisted.is_dir()
        _assert_untouched(db, popen_calls, stage="waitlisted")


# ── request_interview ─────────────────────────────────────────────────────────


def _interview_popens(popen_calls: list[list[str]]) -> list[list[str]]:
    return [c for c in popen_calls if "interview_prep.py" in c[1]]


class TestRequestInterview:
    def test_unknown_fingerprint(self, db):
        assert actions.request_interview(db, "nope").outcome == "not_found"

    def test_from_applied_changes_stage_and_launches(self, db, popen_calls):
        _job(db, "applied")
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage, r.stage_changed, r.launch_note) == ("done", "interview", True, None)
        assert _stage(db) == "interview"
        assert _tasks(db) == [("interview_prep", "running")]
        assert len(_interview_popens(popen_calls)) == 1

    def test_reclick_at_interview_regenerates_without_a_stage_change(self, db, popen_calls):
        _job(db, "interview")
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage_changed, r.launch_note) == ("done", False, None)
        assert _audit_rows(db, "id_fp") == 0
        assert len(_interview_popens(popen_calls)) == 1

    def test_run_already_in_flight_launches_nothing(self, db, popen_calls):
        _job(db, "interview")
        db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fp', 'interview_prep', 'running')")
        db.commit()
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage_changed, r.launch_note) == ("done", False, "already_running")
        assert _interview_popens(popen_calls) == []

    def test_run_already_in_flight_with_a_stage_change(self, db, popen_calls):
        _job(db, "applied")
        db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fp', 'interview_prep', 'running')")
        db.commit()
        r = actions.request_interview(db, "fp")
        assert (r.stage_changed, r.launch_note) == (True, "already_running")
        assert _stage(db) == "interview"

    def test_spend_refusal_changes_nothing(self, db, popen_calls, spend_refuses):
        _job(db, "applied")
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.spend) == ("spend_ceiling", SPEND)
        _assert_untouched(db, popen_calls, stage="applied")

    def test_free_refusal_still_records_the_stage_but_does_not_launch(self, db, popen_calls, free_refuses):
        _job(db, "applied")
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

    def test_free_refusal_at_interview_changes_nothing(self, db, popen_calls, free_refuses):
        _job(db, "interview")
        r = actions.request_interview(db, "fp")
        assert (r.stage_changed, r.launch_note) == (False, "free_refused")
        assert _stage(db) == "interview"
        assert popen_calls == []

    @pytest.mark.parametrize("jd", [*FETCH_STAND_INS, "too short", "", None])
    @pytest.mark.parametrize("stage", ["applied", "interview"])
    def test_missing_posting_records_the_stage_but_launches_nothing(self, db, popen_calls, jd, stage):
        _job(db, stage, jd=jd)
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.stage, r.stage_changed, r.launch_note, r.sentence) == (
            "done",
            "interview",
            stage == "applied",
            "posting_missing",
            actions.INTERVIEW_POSTING_MISSING,
        )
        assert _stage(db) == "interview"
        assert _tasks(db) == []
        assert popen_calls == []

    def test_missing_posting_comes_before_the_free_refusal(self, db, popen_calls, free_refuses):
        _job(db, "applied", jd="[No description available]")
        r = actions.request_interview(db, "fp")
        assert r.launch_note == "posting_missing"
        assert free_refuses == []

    def test_synthetic_job_with_a_short_posting_still_launches(self, db, popen_calls):
        _job(db, "applied", jd="short", synthetic=1)
        r = actions.request_interview(db, "fp")
        assert (r.outcome, r.launch_note) == ("done", None)
        assert len(_interview_popens(popen_calls)) == 1

    def test_free_refusal_still_applies_to_a_real_posting(self, db, popen_calls, free_refuses):
        _job(db, "applied")
        assert actions.request_interview(db, "fp").launch_note == "free_refused"

    def test_default_order_unknown_fingerprint_before_spend(self, db, spend_refuses):
        assert actions.request_interview(db, "nope").outcome == "not_found"

    def test_refusals_first_spend_before_lookup(self, db, spend_refuses):
        assert actions.request_interview(db, "nope", refusals_first=True).outcome == "spend_ceiling"

    def test_refusals_first_without_a_refusal_matches_the_default(self, db, popen_calls):
        assert actions.request_interview(db, "nope", refusals_first=True).outcome == "not_found"
        _job(db, "applied")
        assert actions.request_interview(db, "fp", refusals_first=True).outcome == "done"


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
