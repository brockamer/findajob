"""#1584: redo the research of a job without drafts. The old research stays until the new one is saved.

The texts of the failure notices are pinned in ``test_prep_failure_notices.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import findajob.prep.orchestrator as orch
from findajob import actions, audit
from findajob.background_tasks import record_failed, record_start
from findajob.llm.openrouter import FreeModelsPaused, LLMSpendCeilingExceeded
from findajob.prep import redo
from findajob.prep.quarantine import quarantine_stale_prep_folders
from findajob.prep.redo import DRAFT_MARKERS, INTERVIEW_MARKERS, folder_contents
from findajob.prep_naming import build_outreach_filename, build_prep_filenames, prep_folder_prefix, safe_filename_part
from findajob.web.routes import materials
from tests.conftest import init_test_db

COMPANY, TITLE, URL = "Acme", "Sr Ops", "https://x.test/job"
POSTING = "Coordinate weekly deliveries across two warehouses and lead the operations team."
PREFIX = prep_folder_prefix(COMPANY, TITLE)
OLD_NAME = f"{PREFIX}2026-01-02_030405"
OLD_BRIEFING = "Tester Briefing - Acme - Sr Ops - 20260102-030405.md"
OLD_TEXT = "# Briefing\n\nThe old research, with my edits.\n"
NEW_BRIEFING = "# Briefing\n\nNew research.\n\n## Overall Recommendation: Apply\n"
NEW_FIT = "## Fit Matrix\n- Skills: 80%\n\n## 🎯 Probability Assessment\n- Interview: 60%\n"
STILL_THERE = " Your earlier research is still there."
OFFER = " Open the job from All jobs and choose Redo the research to try again."
STARTS = ["scored", "briefing_ready", "materials_drafted"]


def _answer(role: str, _prompt: str, **_kwargs: Any) -> str:
    return {"briefing_writer": NEW_BRIEFING, "fit_analyst": NEW_FIT}.get(role, "Raw research.")


class World:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.companies = base / "companies"
        self.old = self.companies / OLD_NAME
        self.db_path = base / "data" / "pipeline.db"
        self.log = base / "events.jsonl"
        self.notices: list[tuple[str, str]] = []
        self.roles: list[str] = []
        self.answer: Callable[..., str] = _answer
        self.during: Callable[[], None] = lambda: None
        for folder in (self.companies, base / "data", base / "candidate_context"):
            folder.mkdir()
        (base / "candidate_context" / "profile.md").write_text("# Profile\n")
        (base / "candidate_context" / "master_resume.md").write_text("# Resume\n")
        init_test_db(self.db_path)
        self.db = sqlite3.connect(self.db_path, timeout=10)
        self.db.row_factory = sqlite3.Row

    def run_role(self, role: str, prompt: str, **kwargs: Any) -> str:
        self.roles.append(role)
        self.during()
        return self.answer(role, prompt, **kwargs)

    def job(self, stage: str, *, job_id: str = "j", folder: Path | None = None) -> None:
        """A real job. With ``folder``, it holds the old research."""
        if folder is not None:
            folder.mkdir(parents=True)
            (folder / OLD_BRIEFING).write_text(OLD_TEXT)
        self.db.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text, prep_folder_path) "
            "VALUES (?, ?, ?, ?, ?, 'test', ?, ?, ?)",
            (job_id, f"fp-{job_id}", URL, TITLE, COMPANY, stage, POSTING, str(folder) if folder else None),
        )
        self.db.commit()

    def claim(self, start: str, changed_by: str | None = actions.RESEARCH_REDO, *, job_id: str = "j") -> None:
        claimed = actions.claim_prep_slot(
            self.db, job_id, from_stages=(start,), audit_old_value=start, changed_by=changed_by
        )
        assert claimed == "claimed"

    def row(self, job_id: str = "j") -> tuple[str, str | None]:
        return tuple(self.db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone())

    def full_row(self) -> dict[str, Any]:
        return dict(self.db.execute("SELECT * FROM jobs WHERE id='j'").fetchone())

    def audits(self) -> list[tuple[str, str, str]]:
        rows = self.db.execute(
            "SELECT old_value, new_value, changed_by FROM audit_log "
            "WHERE job_id='j' AND field_changed='stage' ORDER BY id"
        )
        return [tuple(r) for r in rows]

    def resets(self) -> list[dict[str, Any]]:
        """The reset events, without their time."""
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        events = [json.loads(line) for line in lines]
        return [{k: v for k, v in e.items() if k != "ts"} for e in events if e["event"].endswith("_failed_reset")]

    def run(self, job_id: str = "j") -> bool:
        return orch._run_prep_phase_a(COMPANY, TITLE, URL, job_id)


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    base = tmp_path / "instance"
    base.mkdir()
    w = World(base)
    monkeypatch.setattr(audit, "LOG_PATH", str(w.log))
    monkeypatch.setattr(actions, "BASE", str(base))
    monkeypatch.setattr(orch, "BASE", str(base))
    monkeypatch.setattr(orch, "DB_PATH", str(w.db_path))
    monkeypatch.setattr(orch, "PROFILE_PATH", str(base / "candidate_context" / "profile.md"))
    monkeypatch.setattr(orch, "MASTER_RESUME_PATH", str(base / "candidate_context" / "master_resume.md"))
    monkeypatch.setattr(orch, "run_role", w.run_role)
    monkeypatch.setattr(orch, "ntfy_send", lambda _title, body, *, kind: w.notices.append((kind, body)))
    monkeypatch.setattr(orch, "render_md_to_docx", lambda *a, **k: None)
    monkeypatch.setattr(orch, "_add_briefing_spacing", lambda *a, **k: None)
    monkeypatch.setattr(orch, "fetch_models", lambda: {})
    monkeypatch.setattr(orch, "load_voice_samples", lambda: "")
    monkeypatch.setattr(orch, "read_file_prefix", lambda: "Tester")
    yield w
    w.db.close()


def _refuse(monkeypatch: pytest.MonkeyPatch, name: str, path: Path) -> None:
    """Make ``os.<name>`` raise ``PermissionError`` for ``path`` only. ``chmod`` does nothing for root."""
    real = getattr(os, name)

    def fake(asked: Any = ".", *args: Any, **kwargs: Any) -> Any:
        # pytest's own cleanup of the temporary folder asks by file descriptor
        if not isinstance(asked, int) and os.fspath(asked) == str(path):
            raise PermissionError(str(path))
        return real(asked, *args, **kwargs)

    monkeypatch.setattr(os, name, fake)


# ── Task 1: what the folder holds, and what a Redo would do ───────────────────


@pytest.mark.parametrize(
    ("names", "answer"),
    [
        ([], "none"),
        ([OLD_BRIEFING, OLD_BRIEFING.replace(".md", ".docx"), "JD - Acme - Sr Ops.txt"], "none"),
        (["Tester Resume - Acme - Sr Ops - 1.md"], "drafts"),
        (["Tester Resume - Acme - Sr Ops - 1.applied-2026-01-03.md"], "sent"),
        (["Tester Resume - Acme - Sr Ops - 1.md", "Tester Interview Prep - Acme - Sr Ops - 1.md"], "drafts"),
        (["Tester Cover - Acme - Sr Ops - 1.md", "notes.applied-2026-01-03.md"], "sent"),
        (["something of mine.txt"], "none"),
    ],
)
def test_each_folder_answer(world: World, names: list[str], answer: str) -> None:
    world.old.mkdir()
    for name in names:
        (world.old / name).write_text("x")

    assert folder_contents(str(world.old), world.companies) == answer


@pytest.mark.parametrize("stored", [None, "", OLD_NAME])
def test_no_folder_is_gone(world: World, stored: str | None) -> None:
    path = str(world.companies / stored) if stored else stored
    assert folder_contents(path, world.companies) == "gone"


def test_an_unreadable_folder_is_unknown_not_none(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.old.mkdir()
    _refuse(monkeypatch, "scandir", world.old)

    assert folder_contents(str(world.old), world.companies) == "unknown"


def test_a_folder_that_cannot_be_looked_for_is_unknown(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse(monkeypatch, "listdir", world.companies)

    assert folder_contents(str(world.old), world.companies) == "unknown"


@pytest.mark.parametrize("holding", [".stale", "_waitlisted"])
def test_a_folder_found_in_another_place_is_unknown(world: World, holding: str) -> None:
    (world.companies / holding / OLD_NAME).mkdir(parents=True)

    assert folder_contents(str(world.old), world.companies) == "unknown"


def test_a_path_that_is_not_a_folder_is_unknown(world: World) -> None:
    world.old.write_text("a file")

    assert folder_contents(str(world.old), world.companies) == "unknown"


@pytest.mark.parametrize("suffix", ["", ".bak"])
def test_interrupted_drafts_count_as_drafts(world: World, suffix: str) -> None:
    """A run that stopped after any one of the files, or left only the backup of an edit."""
    named = build_prep_filenames(COMPANY, TITLE, "20260102-030405", "Tester")
    drafts = [name for key, name in named.items() if not key.startswith(("briefing", "jd"))]
    drafts.append(build_outreach_filename("A Contact", COMPANY, "20260102-030405", "Tester"))
    assert len(drafts) == 8
    world.old.mkdir()
    (world.old / OLD_BRIEFING).write_text(OLD_TEXT)
    for name in drafts:
        file = world.old / f"{name}{suffix}"
        file.write_text("half")
        assert folder_contents(str(world.old), world.companies) == "drafts", name
        file.unlink()


NASTY_COMPANIES = ["Acme", "Cover", "Briefing", "Resume", "Briefing - Press", "JD - Works", "Review Checklist - Co"]
NASTY_TITLES = [
    "Sr Ops",
    "Outreach to Veterans Coordinator",
    "Briefing - Editor",
    "Editor, Resume",
    "Author, Study Guide",
    "JD - Clerk",
    "Interview Prep - Coach",
    "Cover - Critique - Resume Changes",
    "Host of interview_prep_podcast_",
]


@pytest.mark.parametrize("prefix", ["Tester", "Briefing", "Resume", "JD"])
@pytest.mark.parametrize("company", NASTY_COMPANIES)
@pytest.mark.parametrize("title", NASTY_TITLES)
def test_a_marker_in_the_company_or_the_title_does_not_change_the_kind(
    world: World, company: str, title: str, prefix: str
) -> None:
    stamp = "20260102-030405"
    named = build_prep_filenames(company, title, stamp, prefix)
    world.old.mkdir()

    def _alone(name: str) -> str:
        file = world.old / name
        file.write_text("x")
        try:
            return folder_contents(str(world.old), world.companies)
        finally:
            file.unlink()

    for key in ("briefing_md", "briefing_docx", "jd_txt"):
        assert _alone(named.pop(key)) == "none", key
    drafts = [*named.values(), build_outreach_filename(title, company, stamp, prefix)]
    assert len(drafts) == 8
    for name in drafts:
        assert _alone(name) == "drafts", name
        assert _alone(f"{name}.bak") == "drafts", name
    tail = f"{safe_filename_part(company, 40)} - {safe_filename_part(title, 60)} - {stamp}.md"
    for kind in ("Interview Prep", "Study Guide", "Flashcards"):
        assert _alone(f"{prefix} {kind} - {tail}") == "interview", kind
    assert _alone(f"{prefix} Study Guide - Acme - Sr Ops - {stamp}.md") == "interview"
    # A snapshot of what was sent counts under every name, the briefing's too.
    assert _alone(f"{prefix} Briefing - {company} - {title} - {stamp}.applied-2026-01-03.md") == "sent"


def test_draft_markers_match_the_document_rules() -> None:
    """Every rule of the documents page is a draft, an interview file, the posting or the briefing."""
    neither = {"JD - ", "briefing.md", " Briefing - "}
    podcast = INTERVIEW_MARKERS[-1]

    assert {marker for marker, _, _ in materials._GROUP_RULES} == neither | {*DRAFT_MARKERS, *INTERVIEW_MARKERS} - {
        podcast
    }
    assert podcast in materials._HIDE_FROM_VIEW_RE.pattern
    assert materials._HIDE_FROM_VIEW_RE.search(f"{podcast}deep_dive.mp3")


@pytest.mark.parametrize(
    "name",
    [
        "Tester Interview Prep - Acme - Sr Ops - 1.md",
        "Tester Study Guide - Acme - Sr Ops - 1.md",
        "Tester Flashcards - Acme - Sr Ops - 1.json",
        "interview_prep_podcast_deep_dive.mp3",
    ],
)
def test_interview_files_are_seen(world: World, name: str) -> None:
    world.old.mkdir()
    (world.old / OLD_BRIEFING).write_text(OLD_TEXT)
    (world.old / name).write_text("x")

    assert folder_contents(str(world.old), world.companies) == "interview"


SCOPES = [
    # what the folder holds, the stage, a real job, an outreach job
    ("unknown", "scored", "unreadable", "unreadable"),
    ("sent", "scored", "sent", "sent"),
    ("drafts", "materials_drafted", "all", "all"),
    ("interview", "briefing_ready", "interview_files", "all"),
    ("none", "briefing_ready", "research", "all"),
    ("none", "materials_drafted", "research", "all"),
    ("gone", "scored", "research", "all"),
    ("gone", "materials_drafted", "all", "all"),
]


@pytest.mark.parametrize(("contents", "stage", "real", "_outreach"), SCOPES)
def test_redo_scope_of_a_real_job(
    monkeypatch: pytest.MonkeyPatch, contents: str, stage: str, real: str, _outreach: str
) -> None:
    monkeypatch.setattr(actions, "folder_contents", lambda *_a: contents)

    assert actions.redo_scope({"synthetic": 0, "stage": stage, "prep_folder_path": "x"}) == real


@pytest.mark.parametrize(("contents", "stage", "_real", "outreach"), SCOPES)
def test_outreach_keeps_the_full_redo(
    monkeypatch: pytest.MonkeyPatch, contents: str, stage: str, _real: str, outreach: str
) -> None:
    """Only a folder that cannot be read is newly refused."""
    monkeypatch.setattr(actions, "folder_contents", lambda *_a: contents)

    assert actions.redo_scope({"synthetic": 1, "stage": stage, "prep_folder_path": "x"}) == outreach


def test_actions_reads_the_moved_snapshot_pattern() -> None:
    assert actions._APPLIED_SNAPSHOT_RE is redo._APPLIED_SNAPSHOT_RE


# ── Task 2: a failed redo goes back to where it started ───────────────────────


def _stranded(world: World) -> str | None:
    seen = world.db.execute("SELECT stage_updated FROM jobs WHERE id='j'").fetchone()[0]
    return actions.reset_stranded_prep(world.db, "j", seen_stage_updated=seen)


def _launch_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: Any, **_k: Any) -> None:
        raise OSError("exec format error")

    monkeypatch.setattr(actions.subprocess, "Popen", _boom)
    job = world.db.execute("SELECT id, company, title, url FROM jobs WHERE id='j'").fetchone()
    with pytest.raises(OSError, match="exec format error"):
        actions._launch_prep_subprocess(world.db, job, extra_args=("--phase=a",))


@pytest.mark.parametrize("start", STARTS)
def test_a_failed_redo_returns_to_its_start_with_the_old_folder(world: World, start: str) -> None:
    world.job(start, folder=world.old)
    world.claim(start)
    assert actions.research_redo_origin(world.db, "j") == start

    assert actions.reset_prep_to_scored(world.db, "j", reason="validation_failed") is True

    assert world.row() == (start, str(world.old))
    assert (world.old / OLD_BRIEFING).read_text() == OLD_TEXT
    assert world.audits() == [
        (start, "prep_in_progress", "research_redo"),
        ("prep_in_progress", start, "system"),
    ]
    assert world.resets() == [
        {"event": "prep_failed_reset", "job_id": "j", "reason": "validation_failed", "to_stage": start}
    ]
    assert actions.research_redo_origin(world.db, "j") == start  # the page asks it after the failure
    assert not world.db.in_transaction


@pytest.mark.parametrize("start", STARTS)
def test_a_launch_failure_returns_to_the_start(world: World, monkeypatch: pytest.MonkeyPatch, start: str) -> None:
    world.job(start, folder=world.old)
    world.claim(start)

    _launch_fails(world, monkeypatch)

    assert world.row() == (start, str(world.old))
    assert world.audits()[-1] == ("prep_in_progress", start, "system")
    assert world.db.execute("SELECT status FROM background_tasks").fetchone()[0] == "failed"


@pytest.mark.parametrize("reset", ["scored", "stranded", "launch"])
def test_an_ordinary_run_resets_exactly_as_before(world: World, monkeypatch: pytest.MonkeyPatch, reset: str) -> None:
    """An older redo in the job's history does not count: only the current claim does."""
    world.job("scored", folder=world.old)
    world.claim("scored")
    assert actions.reset_prep_to_scored(world.db, "j", reason="older")
    world.log.unlink()
    world.claim("scored", changed_by="user")
    assert actions.research_redo_origin(world.db, "j") is None
    before = world.full_row()
    asked: list[object] = []
    real = actions.research_state

    def _spy(*args: Any) -> Any:
        asked.append(args)
        return real(*args)

    monkeypatch.setattr(actions, "research_state", _spy)

    if reset == "scored":
        assert actions.reset_prep_to_scored(world.db, "j", reason="why") is True
        stage, path = "scored", None
        events = [{"event": "prep_failed_reset", "job_id": "j", "reason": "why"}]
    elif reset == "stranded":
        assert _stranded(world) == "briefing_ready"
        stage, path, events = "briefing_ready", str(world.old), []
    else:
        _launch_fails(world, monkeypatch)
        stage, path = "briefing_ready", str(world.old)
        events = [{"event": "prep_phase_b_failed_reset", "job_id": "j", "reason": "launch_failed"}]

    after = world.full_row()
    assert (after["stage"], after["prep_folder_path"]) == (stage, path)
    changed = {key for key in after if after[key] != before[key]}
    assert changed <= {"stage", "prep_folder_path", "stage_updated", "updated_at"}
    assert world.audits()[2:] == [("scored", "prep_in_progress", "user"), ("prep_in_progress", stage, "system")]
    assert world.resets() == events
    # Once, for whether the briefing is an empty file (#1621). The research redo's own reset would ask again.
    assert len(asked) == (0 if reset == "scored" else 1)


@pytest.mark.parametrize("newer", ["user", actions.RESEARCH_REDO])
def test_a_newer_claim_is_not_restored_over(world: World, monkeypatch: pytest.MonkeyPatch, newer: str) -> None:
    """The job is reset and claimed again after the claim was read and before the write."""
    world.job("scored", folder=world.old)
    world.claim("scored")

    def _claimed_meanwhile(*_a: object) -> str:
        world.db.execute("UPDATE jobs SET stage='scored' WHERE id='j'")
        audit.write_audit(world.db, "j", "stage", "prep_in_progress", "scored")
        world.claim("scored", changed_by=newer)
        return "ready"

    monkeypatch.setattr(actions, "research_state", _claimed_meanwhile)

    assert actions.reset_prep_to_scored(world.db, "j", reason="late") is False

    assert world.row() == ("prep_in_progress", str(world.old))
    assert world.audits()[-1] == ("scored", "prep_in_progress", newer)
    assert world.resets() == []
    assert not world.db.in_transaction


def test_the_callers_own_guard_still_counts(world: World) -> None:
    """A run whose task has already failed does not move the job, and does not clear its path."""
    world.job("briefing_ready", folder=world.old)
    world.claim("briefing_ready")
    task = record_start(world.db, job_id="j", kind="prep")
    record_failed(world.db, task, error_message="stopped")

    assert actions.reset_prep_to_scored(world.db, "j", reason="late", task_id=task) is False

    assert world.row() == ("prep_in_progress", str(world.old))


@pytest.mark.parametrize("reset", ["scored", "stranded", "launch"])
def test_missing_old_research_resets_to_scored(world: World, monkeypatch: pytest.MonkeyPatch, reset: str) -> None:
    world.job("briefing_ready", folder=world.old)
    world.claim("briefing_ready")
    shutil.rmtree(world.old)

    if reset == "scored":
        assert actions.reset_prep_to_scored(world.db, "j", reason="x") is True
    elif reset == "stranded":
        assert _stranded(world) == "scored"
    else:
        _launch_fails(world, monkeypatch)

    assert world.row() == ("scored", None)


def test_old_research_that_cannot_be_read_is_kept(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.job("briefing_ready", folder=world.old)
    world.claim("briefing_ready")
    _refuse(monkeypatch, "scandir", world.old)

    assert actions.reset_prep_to_scored(world.db, "j", reason="x") is True

    assert world.row() == ("briefing_ready", str(world.old))


@pytest.mark.parametrize("start", ["scored", "briefing_ready"])
@pytest.mark.parametrize("holding", ["_waitlisted", "_rejected"])
def test_a_folder_in_a_holding_directory_is_not_moved(world: World, start: str, holding: str) -> None:
    kept = world.companies / holding / OLD_NAME
    world.job(start, folder=kept)
    world.claim(start)

    assert _stranded(world) == start

    assert world.row() == (start, str(kept))
    assert (kept / OLD_BRIEFING).is_file()
    assert not world.old.exists()


# ── Task 3: the run and its notices ───────────────────────────────────────────


@pytest.mark.parametrize("start", STARTS)
def test_a_redo_researches_although_a_briefing_exists(world: World, start: str) -> None:
    world.job(start, folder=world.old)
    world.claim(start)

    assert world.run() is True

    assert "company_researcher" in world.roles
    assert world.row()[0] == "briefing_ready"
    assert world.row()[1] != str(world.old)


def test_an_ordinary_run_still_resumes(world: World) -> None:
    world.job("scored", folder=world.old)
    world.claim("scored", changed_by="user")

    assert world.run() is True

    assert world.roles == []
    assert world.row() == ("briefing_ready", str(world.old))


def test_the_old_folder_stays_until_the_new_one_is_saved(world: World) -> None:
    world.job("briefing_ready", folder=world.old)
    world.claim("briefing_ready")
    seen: list[tuple[tuple[str, str | None], str]] = []
    world.during = lambda: seen.append((world.row(), (world.old / OLD_BRIEFING).read_text()))

    world.run()

    assert len(seen) == len(world.roles) >= 3
    assert set(seen) == {(("prep_in_progress", str(world.old)), OLD_TEXT)}


@pytest.mark.parametrize("place", ["", "_waitlisted"])
def test_the_old_folder_survives_its_own_and_another_jobs_clean_up(world: World, place: str) -> None:
    old = world.companies / place / OLD_NAME
    abandoned = world.companies / f"{PREFIX}2025-01-02_030405"
    abandoned.mkdir()
    world.job("briefing_ready", folder=old)
    world.job("scored", job_id="other")
    world.claim("briefing_ready")
    checks: list[bool] = []

    def _look() -> None:
        checks.append((old / OLD_BRIEFING).is_file())
        # Another job with the same name start, whose clean-up does not see that this one is in prep.
        quarantine_stale_prep_folders(world.db, str(world.companies), PREFIX, "")
        checks.append((old / OLD_BRIEFING).is_file())

    world.during = _look
    # This run's own folder is untracked until the end, so the other clean-up may take it: only the old one counts.
    try:
        world.run()
    except OSError:
        pass

    assert checks and all(checks)
    assert not abandoned.exists()  # the clean-up did run
    assert (world.companies / ".stale" / abandoned.name).is_dir()


def test_another_jobs_run_leaves_the_old_folder_alone(world: World) -> None:
    world.job("briefing_ready", folder=world.old)
    world.job("scored", job_id="other")
    world.claim("briefing_ready")
    world.claim("scored", changed_by="user", job_id="other")

    assert world.run("other") is True

    assert (world.old / OLD_BRIEFING).read_text() == OLD_TEXT
    assert world.row() == ("prep_in_progress", str(world.old))


def test_success_points_at_the_new_folder(world: World) -> None:
    world.job("scored", folder=world.old)
    world.claim("scored")

    world.run()

    stage, path = world.row()
    assert stage == "briefing_ready" and path is not None
    new = Path(path)
    assert new.parent == world.companies and new != world.old
    [briefing] = new.glob("*Briefing*.md")
    assert "New research." in briefing.read_text()
    assert (world.old / OLD_BRIEFING).read_text() == OLD_TEXT  # untracked now, but not deleted
    scores = world.db.execute("SELECT fit_score, probability_score FROM jobs WHERE id='j'").fetchone()
    assert tuple(scores) == (80, 60)
    assert world.audits()[-1] == ("prep_in_progress", "briefing_ready", "system")
    assert [kind for kind, _ in world.notices] == ["prep_briefing_ready"]


def _raises(exc: Exception) -> Callable[..., str]:
    def answer(*_a: Any, **_k: Any) -> str:
        raise exc

    return answer


def _set_up_stop(world: World, monkeypatch: pytest.MonkeyPatch, stop: str) -> None:
    if stop == "pause":
        world.answer = _raises(FreeModelsPaused(reason="daily_cap", role="fit_analyst"))
    elif stop == "spend_ceiling":
        world.answer = _raises(LLMSpendCeilingExceeded(ceiling_usd=50.0, current_sum_usd=55.0))
    elif stop == "db_error":
        world.answer = _raises(sqlite3.OperationalError("unable to open database file"))
    elif stop == "unexpected":
        world.answer = _raises(RuntimeError("boom"))
    elif stop == "word_copy":
        failed = subprocess.CalledProcessError(1, ["/usr/bin/pandoc"], stderr=b"no")
        monkeypatch.setattr(orch, "render_md_to_docx", _raises(failed))
    elif stop == "incomplete":
        world.answer = lambda role, *a, **k: "# No verdict\n" if role == "briefing_writer" else _answer(role, "")
    elif stop == "missing_files":
        Path(orch.PROFILE_PATH).unlink()
    else:
        assert stop == "posting"
        world.db.execute("UPDATE jobs SET raw_jd_text='' WHERE id='j'")
        world.db.commit()


STOPS = {
    "pause": None,
    "unexpected": None,
    "spend_ceiling": (
        "The research stopped because you reached your monthly AI spending cap. Your earlier research is still there. "
        "Raise the cap in Settings, or wait until next month, then open the job from All jobs and choose "
        "Redo the research."
    ),
    "db_error": f"The research stopped because findajob could not read its saved data.{STILL_THERE}{OFFER}",
    "word_copy": f"The research stopped because of an error.{STILL_THERE}{OFFER}",
    "incomplete": f"The research came back incomplete, so it was not kept.{STILL_THERE}{OFFER}",
    "missing_files": (
        "The research could not start because your profile is missing. Your earlier research is still there. "
        "Add it under Your profile and search files, then open the job from All jobs and choose Redo the research."
    ),
    "posting": (
        "The research could not start because the saved job description is missing or too short. "
        "Your earlier research is still there. Add the job again on the Add a job page with the full description "
        "pasted in, then choose Redo the research on the job."
    ),
}


@pytest.mark.parametrize("start", ["scored", "briefing_ready"])
@pytest.mark.parametrize("stop", sorted(STOPS))
def test_each_phase_a_stop_keeps_the_old_research(
    world: World, monkeypatch: pytest.MonkeyPatch, stop: str, start: str
) -> None:
    world.job(start, folder=world.old)
    world.claim(start)
    _set_up_stop(world, monkeypatch, stop)

    if stop == "unexpected":
        with pytest.raises(RuntimeError) as caught:
            world.run()
        orch._recover_from_unhandled_exception(COMPANY, TITLE, "j", "a", caught.value)  # as main() does
    else:
        with pytest.raises(SystemExit):
            world.run()

    assert world.row() == (start, str(world.old))
    assert (world.old / OLD_BRIEFING).read_text() == OLD_TEXT
    assert world.audits()[-1] == ("prep_in_progress", start, "system")
    if stop == "pause":
        assert [kind for kind, _ in world.notices] == ["prep_paused"]
    else:
        body = STOPS[stop]
        assert world.notices == ([("prep_failure", body)] if body else [])


@pytest.mark.parametrize("state", ["ready", "unknown", "missing"])
def test_the_notice_says_still_there_only_when_it_is(world: World, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    world.job("briefing_ready", folder=world.old)
    world.claim("briefing_ready")
    _set_up_stop(world, monkeypatch, "incomplete")
    if state == "unknown":
        _refuse(monkeypatch, "scandir", world.old)
    elif state == "missing":
        world.during = lambda: shutil.rmtree(world.old, ignore_errors=True)

    with pytest.raises(SystemExit):
        world.run()

    first = "The research came back incomplete, so it was not kept."
    body, row = {
        "ready": (f"{first}{STILL_THERE}{OFFER}", ("briefing_ready", str(world.old))),
        "unknown": (first, ("briefing_ready", str(world.old))),
        "missing": (
            f"{first} Open the job from All jobs and choose Research it to try again.",
            ("scored", None),
        ),
    }[state]
    assert world.notices == [("prep_failure", body)]
    assert world.row() == row


@pytest.mark.parametrize(
    ("start", "change", "shows"),
    [
        ("scored", "", True),
        ("briefing_ready", "", True),
        ("materials_drafted", "", True),
        ("manual_review", "", False),
        ("waitlisted", "", False),
        ("rejected", "", False),
        ("briefing_ready", "drafts", False),
        ("briefing_ready", "interview", False),
        ("briefing_ready", "duplicate", False),
        ("briefing_ready", "archived", False),
        ("briefing_ready", "outreach", False),
    ],
)
def test_a_notice_promises_the_button_only_where_it_shows(
    world: World, monkeypatch: pytest.MonkeyPatch, start: str, change: str, shows: bool
) -> None:
    world.job(start, folder=world.old)
    world.claim(start)
    if change == "drafts":
        (world.old / "Tester Resume - Acme - Sr Ops - 1.md").write_text("x")
    elif change == "interview":
        (world.old / "Tester Study Guide - Acme - Sr Ops - 1.md").write_text("x")
    elif change:
        column = {"duplicate": "dupe_of='x'", "archived": "archived_at='2026-01-01'", "outreach": "synthetic=1"}[change]
        world.db.execute(f"UPDATE jobs SET {column} WHERE id='j'")
        world.db.commit()
    _set_up_stop(world, monkeypatch, "word_copy")

    with pytest.raises(SystemExit):
        world.run()

    assert world.row() == (start, str(world.old))
    assert actions.research_redo_offered(world.full_row()) is shows
    body = f"The research stopped because of an error.{STILL_THERE}{OFFER if shows else ''}"
    assert world.notices == [("prep_failure", body)]


def test_a_reset_that_failed_promises_no_button(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The job is still at ``prep_in_progress``, where the page has no buttons, until the watchdog returns it."""
    world.job("briefing_ready", folder=world.old)
    world.claim("briefing_ready")
    _set_up_stop(world, monkeypatch, "db_error")

    def _half_done(*_a: Any, **_k: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")  # after the UPDATE, before its commit

    monkeypatch.setattr(actions, "write_audit", _half_done)

    with pytest.raises(SystemExit):
        world.run()

    assert world.row() == ("prep_in_progress", str(world.old))
    assert world.notices == [
        ("prep_failure", f"The research stopped because findajob could not read its saved data.{STILL_THERE}")
    ]
