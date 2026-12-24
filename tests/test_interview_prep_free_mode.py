"""Interview prep under a free-mode pause (#1355).

A pause at any LLM step of the interview-prep run (the notes, the study guide,
the flashcards, the podcast script) stops the run without a failure: the task
row ends ``paused`` with the user's sentence, one ``interview_prep_paused``
notice goes out, and no failure notice or failure-named event is written. The
on-demand materials routes record ``paused`` the same way.
"""

from __future__ import annotations

import runpy
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob import audit
from findajob.background_tasks import PAUSED_EXIT_CODE, TASK_ID_ENV_VAR, record_start
from findajob.interview import orchestrator
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused
from tests.conftest import init_test_db
from tests.fetch_stand_ins import FETCH_STAND_INS

REAL_POSTING = "Coordinate weekly deliveries across two warehouses and lead the operations team."
FAILURE_KINDS = {"interview_prep_failed", "study_guide_failed", "flashcard_failed", "podcast_failed"}


def _paused(reason: str = "busy", role: str = "interview_prep") -> FreeModelsPaused:
    return FreeModelsPaused(reason=reason, role=role)


class _Run:
    """One ``orchestrator.main()`` run against a real task row, with the LLM roles faked."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.db_path = tmp_path / "pipeline.db"
        init_test_db(self.db_path)
        self.folder = tmp_path / "prep"
        self.folder.mkdir()
        (self.folder / "briefing.md").write_text("BRIEFING")  # without research, the run stops first (#1585)
        (tmp_path / "profile.md").write_text("PROFILE")
        (tmp_path / "master_resume.md").write_text("MASTER")
        db = sqlite3.connect(self.db_path)
        db.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, raw_jd_text) "
            "VALUES ('jid', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', 'interview', ?, ?)",
            (str(self.folder), REAL_POSTING),
        )
        db.commit()
        self.task_id = record_start(db, job_id="jid", kind="interview_prep")
        db.close()
        monkeypatch.setenv(TASK_ID_ENV_VAR, str(self.task_id))
        monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
        self.events: list[tuple[str, dict]] = []
        self.sent: list[tuple[tuple, dict]] = []
        self.roles: list[str] = []

    def run(self, *, pause_at: str, exc: FreeModelsPaused, gemini: bool = False) -> None:
        outputs = {
            "interview_prep": "# Notes\n" + ("Story paragraph. " * 60),
            "study_guide_generator": "# Study Guide\n\n" + ("Key theme paragraph. " * 30),
            "flashcard_generator": '[{"front": "Q1", "back": "A1"}]',
        }

        def fake_role(role: str, prompt: str, **_kw: object) -> str:
            self.roles.append(role)
            if role == pause_at:
                raise exc
            return outputs[role]

        def fake_podcast(**_kw: object) -> str:
            if pause_at == "podcast_scriptwriter":
                raise exc
            return "podcast.mp3"

        env = {"GEMINI_API_KEY": "test-key"} if gemini else {"GEMINI_API_KEY": ""}
        with (
            patch.dict("os.environ", env),
            patch.object(orchestrator, "DB_PATH", str(self.db_path)),
            patch.object(orchestrator, "PROFILE_PATH", str(self.tmp_path / "profile.md")),
            patch.object(orchestrator, "MASTER_RESUME_PATH", str(self.tmp_path / "master_resume.md")),
            patch.object(orchestrator, "load_env"),
            patch.object(orchestrator, "positional_argv", return_value=["Acme", "Sr Ops", "jid"]),
            patch.object(orchestrator, "read_file_prefix", return_value="Tester"),
            patch.object(orchestrator, "run_role", side_effect=fake_role),
            patch.object(orchestrator, "build_flashcards", return_value={"apkg": "d.apkg"}),
            patch.object(orchestrator, "generate_podcast_for_job", side_effect=fake_podcast),
            patch.object(orchestrator.subprocess, "run"),
            patch.object(orchestrator, "markdown_to_docx"),
            patch.object(orchestrator, "log_event", side_effect=lambda name, **kw: self.events.append((name, kw))),
            patch.object(orchestrator, "ntfy_send", side_effect=lambda *a, **kw: self.sent.append((a, kw))),
        ):
            orchestrator.main()

    def task_row(self) -> sqlite3.Row:
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        try:
            return db.execute(
                "SELECT status, error_message FROM background_tasks WHERE id=?", (self.task_id,)
            ).fetchone()
        finally:
            db.close()

    def kinds(self) -> list[str]:
        return [kw["kind"] for _a, kw in self.sent]


@pytest.fixture()
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Run:
    return _Run(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("pause_at", "gemini"),
    [
        ("interview_prep", False),
        ("study_guide_generator", False),
        ("flashcard_generator", False),
        ("podcast_scriptwriter", True),
    ],
)
@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy"])
def test_a_pause_at_any_step_records_paused_and_sends_only_the_paused_notice(run, pause_at, gemini, reason):
    exc = _paused(reason, role=pause_at)
    with pytest.raises(FreeModelsPaused):
        run.run(pause_at=pause_at, exc=exc, gemini=gemini)

    row = run.task_row()
    assert row["status"] == "paused"
    assert row["error_message"] == free_mode.message_for(exc)
    # One paused notice with the user's sentence; no failure notice of any kind.
    assert run.kinds() == ["interview_prep_paused"]
    assert not FAILURE_KINDS & set(run.kinds())
    assert run.sent[0][0][1] == free_mode.message_for(exc)
    names = [name for name, _kw in run.events]
    assert "interview_prep_paused" in names
    assert not [n for n in names if "fail" in n or "error" in n], names


def test_a_pause_in_the_study_guide_keeps_the_finished_notes(run):
    with pytest.raises(FreeModelsPaused):
        run.run(pause_at="study_guide_generator", exc=_paused())
    assert list(Path(run.folder).glob("* Interview Prep - *.md"))
    assert "flashcard_generator" not in run.roles  # the run stops; the pause is not a per-artifact failure


def test_a_clean_run_still_records_succeeded_and_sends_the_ready_notice(run):
    run.run(pause_at="none", exc=_paused())
    assert run.task_row()["status"] == "succeeded"
    assert run.kinds() == ["interview_prep_ready"]


def test_the_entry_script_exits_with_the_paused_code_and_logs_no_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    events: list[str] = []
    monkeypatch.setattr(audit, "log_event", lambda name, **_kw: events.append(name))
    script = Path(__file__).parent.parent / "scripts" / "interview_prep.py"
    with (
        patch("findajob.interview.orchestrator.main", side_effect=_paused()),
        patch("findajob.restore_lock.state_job") as state_job,
        patch("findajob.prep.run_lock.hold"),  # no lock, and no line in the checkout's own log
    ):
        state_job.return_value.__enter__.return_value = None
        state_job.return_value.__exit__.return_value = False
        with pytest.raises(SystemExit) as exit_info:
            runpy.run_path(str(script), run_name="__main__")
    assert exit_info.value.code == PAUSED_EXIT_CODE
    assert "interview_prep_failed" not in events


def test_the_entry_script_still_logs_a_real_failure(tmp_path, monkeypatch):
    events: list[str] = []
    monkeypatch.setattr(audit, "log_event", lambda name, **_kw: events.append(name))
    script = Path(__file__).parent.parent / "scripts" / "interview_prep.py"
    with (
        patch("findajob.interview.orchestrator.main", side_effect=RuntimeError("boom")),
        patch("findajob.restore_lock.state_job") as state_job,
        patch("findajob.prep.run_lock.hold"),
    ):
        state_job.return_value.__enter__.return_value = None
        state_job.return_value.__exit__.return_value = False
        with pytest.raises(RuntimeError):
            runpy.run_path(str(script), run_name="__main__")
    assert "interview_prep_failed" in events


@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy"])
def test_generate_podcast_for_job_lets_a_pause_in_the_script_step_through(tmp_path, monkeypatch, reason):
    """The function's own scriptwriter call: a pause propagates, nothing is voiced, no failure notice."""
    from findajob.llm import model_resolver, tts

    exc = _paused(reason, role="podcast_scriptwriter")
    sent: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(model_resolver, "direct_model", lambda key, *, config_dir=None: None)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")  # a sendable key: the check before the scriptwriter passes
    with (
        patch.object(orchestrator, "run_role", side_effect=exc),
        patch.object(tts, "generate_podcast") as generate_podcast,
        patch.object(orchestrator, "log_event"),
        patch.object(orchestrator, "ntfy_send", side_effect=lambda *a, **kw: sent.append((a, kw))),
    ):
        with pytest.raises(FreeModelsPaused) as raised:
            orchestrator.generate_podcast_for_job(
                prep_folder=str(tmp_path),
                company="Acme",
                title="Sr Ops",
                job_id="jid",
                jd_text="JD",
                briefing="B",
                resume="R",
                cover="",
                critique="",
                interview_prep="P",
                cached_prefix="",
                podcast_format="brief",
            )
    assert raised.value is exc
    generate_podcast.assert_not_called()
    assert sent == []


# ── a missing posting (#1570) ─────────────────────────────────────────────────

NO_POSTING_BODY = (
    "Your interview notes couldn't be made because the saved job description is missing or too short. "
    "Paste the job description on the job's page, then try again."
)


def _set_jd(run: _Run, jd: str, synthetic: int = 0) -> None:
    db = sqlite3.connect(run.db_path)
    db.execute("UPDATE jobs SET raw_jd_text=?, synthetic=? WHERE id='jid'", (jd, synthetic))
    db.commit()
    db.close()


@pytest.mark.parametrize("jd", [*FETCH_STAND_INS, "too short", "", None])
def test_a_missing_posting_makes_no_llm_call_and_sends_one_notice(run, jd):
    _set_jd(run, jd)
    run.run(pause_at="none", exc=_paused())
    assert run.roles == []
    assert run.task_row()["status"] == "succeeded"
    assert [kw["kind"] for _a, kw in run.sent] == ["interview_prep_failed"]
    (args, _kw) = run.sent[0]
    assert args == ("Interview prep failed: Acme — Sr Ops", NO_POSTING_BODY)
    assert (
        "interview_prep_error",
        {"job_id": "jid", "company": "Acme", "title": "Sr Ops", "reason": "posting_missing"},
    ) in run.events


def test_a_synthetic_job_with_a_short_posting_still_reaches_the_model(run):
    _set_jd(run, "short", synthetic=1)
    with pytest.raises(FreeModelsPaused):
        run.run(pause_at="interview_prep", exc=_paused())
    assert run.roles == ["interview_prep"]


def test_a_real_posting_reaches_the_model(run):
    _set_jd(run, "Coordinate weekly deliveries across two warehouses and lead the operations team.")
    with pytest.raises(FreeModelsPaused):
        run.run(pause_at="interview_prep", exc=_paused())
    assert run.roles == ["interview_prep"]
