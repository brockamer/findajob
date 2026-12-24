"""The interview run that researches the company first (#1585).

Each test runs the real ``interview.orchestrator.main()`` on a real database, task row and
``companies/`` tree. Only the model calls, the notifications, the waits, the Word step and the
flashcard packer are stand-ins.
"""

from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from docx import Document

from findajob import actions
from findajob.background_tasks import TASK_ID_ENV_VAR, record_start
from findajob.interview import orchestrator, research
from findajob.interview.research import can_save, interview_research, save_word_copy
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused, LLMSpendCeilingExceeded
from findajob.prep import orchestrator as prep
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import assert_plain

COMPANY, TITLE = "Lakeside Supply", "Operations Coordinator"  # the defaults of ``seed_job``
OLD = "Lakeside_Supply_Operations_Coordinator_2026-12-01_090000"
SPEC = "Lakeside_Supply_SPECULATIVE_2026-11-01_090000"
BRIEFING = "# Research\n\n" + "The company moves goods by rail. " * 30 + "\n\n## Overall Recommendation: Pursue\n"
APPROVED = "# Approved\n\nThe company plans a second depot."
FIT = "## Fit Matrix\n- Skills: 80%\n\n## 🎯 Probability Assessment\n- Interview: 60%\n"
SENT = {
    "Candidate Resume - Lakeside Supply.md": "resume",
    "Candidate Resume - Lakeside Supply.applied-2026-12-02.md": "resume",
    "Candidate Resume - Lakeside Supply.docx": "word",
    "Candidate Briefing - Lakeside Supply - 20261201-090000.md": "",
    "JD - Lakeside Supply - Operations Coordinator.txt": "posting",
}
RESEARCH_ROLES = ["company_researcher", "briefing_writer", "fit_analyst"]
NOTES_ROLES = ["interview_prep", "study_guide_generator", "flashcard_generator"]
FAILED_TITLE = f"Interview prep failed: {COMPANY} — {TITLE}"

N1F = (
    "The company research stopped because of an error, so your interview notes weren't started. "
    "Open the job to try again."
)
N1 = N1F + " A new try costs money again."
N2 = (
    "The company research stopped because you reached your monthly AI spending cap. Raise the cap in Settings or "
    "wait until next month, then open the job to try again. A new try costs money again."
)
N3 = "Your interview notes couldn't be written because of an error. Your research is kept. Open the job to try again."
N4 = (
    "Your interview notes stopped because you reached your monthly AI spending cap. Your research is kept. "
    "Raise the cap in Settings or wait until next month, then open the job to try again."
)
N5 = (
    "Your interview notes couldn't start because your profile or your master résumé is missing. "
    "Add it under Your profile and search files, then open the job to try again."
)
N6 = "Your interview notes couldn't start because findajob hasn't researched this company yet. Open the job to go on."
N7 = "Your interview notes couldn't start because findajob can't open this job's folder. Nothing was spent."
N9 = "Your interview notes couldn't start because findajob can't save files for this job. Nothing was spent."
N8F = (
    "The company research couldn't be saved in this job's folder, so your interview notes weren't started. "
    "Open the job to try again."
)
N8 = N8F + " A new try costs money again."


def _tree(root: Path) -> dict[str, tuple[str, int] | None]:
    """Every name below ``root``: a file's hash and time, or None for a folder."""
    return {
        str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
        if p.is_file()
        else None
        for p in root.rglob("*")
    }


def _word_file(_source: object, target: str | Path, **_kwargs: object) -> None:
    Document().save(str(target))


class World:
    """One instance with one job, and the run's stand-ins."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = make_base(tmp_path, monkeypatch)
        self.root = self.base / "companies"
        (self.root / "_applied").mkdir()
        self.monkeypatch = monkeypatch
        self.db_path = self.base / "pipeline.db"
        self.job_id = ""
        self.task_id = 0
        self.calls: list[str] = []
        self.prompts: dict[str, str] = {}
        self.sent: list[tuple[str, str, str]] = []
        self.answers: dict[str, Any] = {
            "company_researcher": "Sources.",
            "briefing_writer": BRIEFING,
            "fit_analyst": FIT,
            "interview_prep": "# Notes\n" + "Story paragraph. " * 60,
            "study_guide_generator": "# Study Guide\n\n" + "Key theme paragraph. " * 30,
            "flashcard_generator": '[{"front": "Q1", "back": "A1"}]',
        }
        """An answer, an exception to raise, or a function that is called for the answer."""
        for name in ("profile.md", "master_resume.md"):
            (self.base / name).write_text(name)

        monkeypatch.setattr(actions, "BASE", str(self.base))
        for name, value in {
            "BASE": str(self.base),
            "DB_PATH": str(self.db_path),
            "PROFILE_PATH": str(self.base / "profile.md"),
            "MASTER_RESUME_PATH": str(self.base / "master_resume.md"),
            "load_env": lambda: None,
            "run_role": self._model,
            "read_file_prefix": lambda: "Candidate",
            "ntfy_send": lambda title, body, *, kind: self.sent.append((title, body, kind)),
            "markdown_to_docx": _word_file,
            "build_flashcards": self._flashcards,
        }.items():
            monkeypatch.setattr(orchestrator, name, value)
        monkeypatch.setattr(prep, "run_role", self._model)
        monkeypatch.setattr(research, "read_file_prefix", lambda: "Candidate")
        monkeypatch.setattr(research, "render_md_to_docx", _word_file)
        monkeypatch.setattr(research, "sleep", lambda _seconds: None)
        monkeypatch.setattr(free_mode, "click_costs_money", lambda kind, *, podcast: True)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    def _model(self, role: str, prompt: str, **_kwargs: object) -> str:
        self.calls.append(role)
        self.prompts[role] = prompt
        answer = self.answers[role]
        if callable(answer):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @staticmethod
    def _flashcards(*, output_dir: str, base_name: str, **_kwargs: object) -> dict[str, str]:
        path = Path(output_dir) / f"{base_name}.apkg"
        path.write_text("cards")
        return {"apkg": str(path)}

    def folder(self, files: dict[str, str], place: str = "_applied") -> Path:
        folder = self.root / place / OLD
        folder.mkdir(parents=True)
        for name, text in files.items():
            (folder / name).write_text(text)
            os.utime(folder / name, (1_000_000, 1_000_000))
        return folder

    def seed(self, folder: Path | None = None, **cols: object) -> None:
        cols.setdefault("stage", "interview")
        self.job_id = seed_job(self.base, prep_folder_path=str(folder) if folder else None, **cols)  # type: ignore[arg-type]

    def sql(self, statement: str, *params: object) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(statement, params)
            conn.commit()
        finally:
            conn.close()

    def run(self, *, flag: bool = True) -> str:
        """One launched run. Returns how its task ended. A pause is raised, as the entry script needs it."""
        conn = sqlite3.connect(self.db_path)
        self.task_id = record_start(conn, job_id=self.job_id, kind="interview_prep")
        conn.close()
        self.monkeypatch.setenv(TASK_ID_ENV_VAR, str(self.task_id))
        argv = ["interview_prep.py", *(["--research"] if flag else []), "--", COMPANY, TITLE, self.job_id]
        self.monkeypatch.setattr("sys.argv", argv)
        try:
            orchestrator.main()
        except SystemExit as exc:
            assert exc.code == 1
        return self.status()

    def _row(self, statement: str, key: object) -> sqlite3.Row:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(statement, (key,)).fetchone()
        finally:
            conn.close()

    def status(self) -> str:
        return self._row("SELECT status FROM background_tasks WHERE id=?", self.task_id)[0]

    def job(self) -> dict[str, Any]:
        return dict(self._row("SELECT * FROM jobs WHERE id=?", self.job_id))

    def state(self) -> tuple[str, str]:
        conn = sqlite3.connect(self.db_path)
        try:
            return interview_research(conn, self.job_id, companies_root=self.root)
        finally:
            conn.close()

    def new_kinds(self, before: dict[str, Any]) -> list[str]:
        """The files that are new, by kind. Every old one must be there unchanged."""
        after = _tree(self.root)
        assert {name: after.get(name, "gone") for name in before} == before
        names = [name for name, file in after.items() if name not in before and file is not None]
        return sorted(f"{Path(n).name.split(' - ')[0].removeprefix('Candidate ')}{Path(n).suffix}" for n in names)


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


RESEARCH_FILES = ["Briefing.docx", "Briefing.md"]
ALL_FILES = [*RESEARCH_FILES, "Flashcards.apkg", "Interview Prep.docx", "Interview Prep.md", "Study Guide.md"]


def _budget() -> LLMSpendCeilingExceeded:
    return LLMSpendCeilingExceeded(ceiling_usd=10, current_sum_usd=11)


# ── both halves ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("sent_files", [True, False], ids=["folder_with_sent_files", "no_folder"])
def test_research_then_notes(world: World, sent_files: bool) -> None:
    world.seed(world.folder(SENT) if sent_files else None)
    before = _tree(world.root)

    assert world.run() == "succeeded"

    assert world.calls == RESEARCH_ROLES + NOTES_ROLES
    assert world.new_kinds(before) == ALL_FILES
    folder = Path(world.job()["prep_folder_path"])
    assert folder.parent == world.root / "_applied"
    (saved,) = [p for p in folder.glob("*Briefing*.md") if p.stat().st_size]
    assert "moves goods by rail" in saved.read_text()
    assert "# Fit Analysis" in world.prompts["interview_prep"]
    assert [kind for _t, _b, kind in world.sent] == ["interview_prep_ready"]


def test_stage_and_dates_do_not_change(world: World) -> None:
    world.seed(stage_updated="2026-12-20T10:00:00+00:00", updated_at="2026-12-20T10:00:00+00:00", apply_flag=1)
    before = world.job()

    assert world.run() == "succeeded"

    after = world.job()
    changed = {key for key in before if before[key] != after[key]}
    assert changed == {"prep_folder_path", "fit_score", "probability_score"}
    assert (after["fit_score"], after["probability_score"]) == (80.0, 60.0)


# ── when nothing may be bought ───────────────────────────────────────────────


def test_without_the_flag_nothing_is_researched(world: World) -> None:
    world.seed(world.folder(SENT))
    before = _tree(world.root)

    assert world.run(flag=False) == "succeeded"

    assert world.calls == []
    assert world.sent == [(FAILED_TITLE, N6, "interview_prep_failed")]
    assert _tree(world.root) == before


@pytest.mark.parametrize(
    ("args", "asked"),
    [
        (["--research", "--", "a", "b", "c"], True),
        (["--", "--research", "b", "c"], False),  # a job field
        (["--research", "b", "c"], False),
        (["--", "a", "b", "c"], False),
    ],
)
def test_only_the_launchers_flag_counts(monkeypatch: pytest.MonkeyPatch, args: list[str], asked: bool) -> None:
    monkeypatch.setattr("sys.argv", ["interview_prep.py", *args])
    assert orchestrator._research_asked() is asked


@pytest.mark.parametrize("appears", ["before_the_run", "during_the_research"])
def test_existing_research_is_not_bought_again(world: World, appears: str) -> None:
    folder = world.folder(SENT)
    world.seed(folder)
    theirs = folder / "Candidate Briefing - theirs.md"

    def arrive() -> str:
        theirs.write_text("Their research.")
        return FIT

    if appears == "before_the_run":
        arrive()
    else:
        world.answers["fit_analyst"] = arrive

    assert world.run() == "succeeded"

    assert world.calls == ([] if appears == "before_the_run" else RESEARCH_ROLES) + NOTES_ROLES
    assert "Their research." in world.prompts["interview_prep"]
    assert [p for p in folder.glob("*Briefing*.md") if p.stat().st_size] == [theirs]


@pytest.mark.parametrize("flag", [True, False])
def test_a_folder_that_cannot_be_read_buys_nothing(world: World, flag: bool) -> None:
    folder = world.folder({})
    (folder / "briefing.md").write_bytes(b"\xff\xfe\xff")
    world.seed(folder)
    before = _tree(world.root)

    assert world.run(flag=flag) == "succeeded"

    assert world.calls == []
    assert [body for _t, body, _k in world.sent] == [N7]
    assert _tree(world.root) == before


@pytest.mark.parametrize("name", ["profile.md", "master_resume.md"])
def test_missing_candidate_files_stop_before_any_call(world: World, name: str) -> None:
    world.seed()
    (world.base / name).unlink()

    assert world.run() == "succeeded"

    assert world.calls == []
    assert world.sent == [(FAILED_TITLE, N5, "interview_prep_failed")]


@pytest.mark.parametrize("has_folder", [True, False])
def test_an_unwritable_folder_stops_before_any_call(world: World, has_folder: bool) -> None:
    folder = world.folder(SENT) if has_folder else None
    world.seed(folder)
    asked: list[str] = []

    def refuse(*, dir: str, **_kwargs: object) -> None:
        asked.append(dir)
        raise PermissionError(errno.EACCES, "no", dir)

    world.monkeypatch.setattr(research.tempfile, "TemporaryFile", refuse)

    assert world.run() == "succeeded"

    assert asked == [str(folder or world.root / "_applied")]
    assert world.calls == []
    assert [body for _t, body, _k in world.sent] == [N9]


def test_a_name_too_long_to_save_stops_before_any_call(world: World) -> None:
    folder = world.folder(SENT)
    assert not can_save(str(folder), world.root, company="\u6771" * 40, title="\u6771" * 29)  # only the notes' name
    long = "\u6771" * 90  # three bytes a letter; a file name takes the first 40 and 60 letters
    assert not can_save(str(folder), world.root, company=long, title=long)
    assert can_save(str(folder), world.root, company=long, title=TITLE)
    assert not can_save(None, world.root, company=long, title=TITLE)  # a folder name takes them all
    assert can_save(None, world.root, company=COMPANY, title=TITLE)
    world.seed(folder)
    world.monkeypatch.setattr(research, "_NAME_MAX", 20)
    assert world.run() == "succeeded"
    assert (world.calls, [body for _t, body, _k in world.sent]) == ([], [N9])


def test_a_slash_in_the_users_name_stops_before_any_call(world: World) -> None:
    """``read_file_prefix`` takes a slash out of the name (#1616), so it is replaced here to test the check itself."""
    folder = world.folder(SENT)
    for stored in (str(folder), None):  # a slash in the job's own names is taken out of them
        assert can_save(stored, world.root, company="Lakeside/Supply", title="Rail/Road Coordinator")
    world.monkeypatch.setattr(research, "read_file_prefix", lambda: "she/her")
    assert not can_save(str(folder), world.root, company=COMPANY, title=TITLE)
    world.seed(folder)
    assert world.run() == "succeeded"
    assert (world.calls, [body for _t, body, _k in world.sent]) == ([], [N9])


def test_the_write_check_leaves_nothing_behind(world: World) -> None:
    folder = world.folder(SENT)
    before = _tree(world.root)
    assert can_save(str(folder), world.root)
    assert can_save(None, world.root)
    (world.root / "_rejected").write_text("not a folder")  # a new name could not be checked in it
    assert not can_save(None, world.root)
    (world.root / "_rejected").unlink()
    assert _tree(world.root) == before
    (world.root / "_applied").rename(world.base / "elsewhere")
    assert can_save(None, world.root)
    assert not (world.root / "_applied").exists()
    assert not can_save(None, world.base / "gone")


def test_a_missing_posting_stops_a_real_job_only(world: World) -> None:
    world.seed(raw_jd_text="")
    assert world.run() == "succeeded"
    assert world.calls == []
    (body,) = [body for _t, body, _k in world.sent]
    assert body.startswith("Your interview notes couldn't be made because the saved job description is missing")

    world.sql("UPDATE jobs SET synthetic=1 WHERE id=?", world.job_id)
    assert world.run() == "succeeded"
    assert world.calls == RESEARCH_ROLES + NOTES_ROLES


# ── failures ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "answers",
    [
        {"company_researcher": ""},
        {"company_researcher": RuntimeError("boom")},
        {"briefing_writer": ""},
        {"briefing_writer": "Too short.", "fit_analyst": FIT + "Long enough on its own. " * 40},
        {"company_researcher": sqlite3.OperationalError("no such table")},
    ],
    ids=["no_sources", "error", "no_briefing", "short_briefing", "database_error"],
)
@pytest.mark.parametrize(("paid", "body"), [(True, N1), (False, N1F)], ids=["paid", "free"])
def test_research_failure_is_failed_with_one_notice(
    world: World, answers: dict[str, Any], paid: bool, body: str
) -> None:
    world.seed(world.folder(SENT))
    world.answers.update(answers)
    asked: list[tuple[str, bool]] = []
    world.monkeypatch.setattr(
        free_mode, "click_costs_money", lambda kind, *, podcast: asked.append((kind, podcast)) or paid
    )
    before, job = _tree(world.root), world.job()

    assert world.run() == "failed"

    assert "interview_prep" not in world.calls
    assert world.sent == [(FAILED_TITLE, body, "interview_prep_failed")]
    assert asked == [("interview_research", False)]
    assert (_tree(world.root), world.job()) == (before, job)


@pytest.mark.parametrize("has_folder", [True, False])
@pytest.mark.parametrize(("paid", "body"), [(True, N8), (False, N8F)], ids=["paid", "free"])
def test_research_that_cannot_be_saved(world: World, has_folder: bool, paid: bool, body: str) -> None:
    world.seed(world.folder(SENT) if has_folder else None)
    world.monkeypatch.setattr(free_mode, "click_costs_money", lambda kind, *, podcast: paid)

    def full_disk(*_args: object) -> None:
        raise OSError(errno.ENOSPC, "full")

    world.monkeypatch.setattr(research, "_write_briefing", full_disk)
    before, job = _tree(world.root), world.job()

    assert world.run() == "failed"

    assert world.calls == RESEARCH_ROLES
    assert world.sent == [(FAILED_TITLE, body, "interview_prep_failed")]
    assert (_tree(world.root), world.job()) == (before, job)


def test_an_error_out_of_the_save_is_told_too(world: World) -> None:
    world.seed()
    world.monkeypatch.setattr(orchestrator, "save_briefing", lambda *_a, **_k: 1 / 0)
    assert world.run() == "failed"
    assert world.sent == [(FAILED_TITLE, N8, "interview_prep_failed")]


def test_a_failed_word_copy_is_only_logged(world: World) -> None:
    world.seed(world.folder(SENT))
    before = _tree(world.root)

    def no_pandoc(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError("pandoc")

    world.monkeypatch.setattr(research, "render_md_to_docx", no_pandoc)

    assert world.run() == "succeeded"

    assert world.new_kinds(before) == [name for name in ALL_FILES if name != "Briefing.docx"]
    assert [kind for _t, _b, kind in world.sent] == ["interview_prep_ready"]


def test_the_word_copy_never_replaces_a_file(world: World) -> None:
    folder = world.folder({"b.md": "text", "b.docx": "theirs"})
    before = _tree(world.root)
    with pytest.raises(FileExistsError):
        save_word_copy(str(folder), "b.md", "b.docx")
    assert _tree(world.root) == before


@pytest.mark.parametrize("answer", ["", "Too short.", RuntimeError("boom")], ids=["empty", "short", "error"])
def test_notes_failure_keeps_the_research(world: World, answer: Any) -> None:
    world.seed(world.folder(SENT))
    good = world.answers["interview_prep"]
    world.answers["interview_prep"] = answer
    before = _tree(world.root)

    assert world.run() == "failed"

    assert world.sent == [(FAILED_TITLE, N3, "interview_prep_failed")]
    assert world.new_kinds(before) == RESEARCH_FILES
    assert world.state() == ("ready", "")

    # The next click has no flag and pays for the notes only.
    world.answers["interview_prep"] = good
    world.calls.clear()
    assert world.run(flag=False) == "succeeded"
    assert world.calls == NOTES_ROLES


def test_a_folder_that_moves_while_the_notes_are_written_is_told(world: World) -> None:
    folder = world.folder({"briefing.md": "Research."})
    world.seed(folder)

    def move() -> str:
        folder.rename(world.root / OLD)
        return "# Notes\n" + "Story paragraph. " * 60

    world.answers["interview_prep"] = move
    assert world.run(flag=False) == "failed"
    assert world.sent == [(FAILED_TITLE, N3, "interview_prep_failed")]
    assert not folder.exists()


@pytest.mark.parametrize("role", [*RESEARCH_ROLES, "interview_prep"])
def test_budget_stop_in_each_half(world: World, role: str) -> None:
    """A used-up budget stops every later call too. A briefing that is paid for is kept."""
    world.seed(world.folder(SENT))
    order = [*RESEARCH_ROLES, *NOTES_ROLES]
    for later in order[order.index(role) :]:
        world.answers[later] = _budget()
    before = _tree(world.root)

    assert world.run() == "failed"

    in_notes = role in ("fit_analyst", "interview_prep")
    assert world.sent == [(FAILED_TITLE, N4 if in_notes else N2, "interview_prep_failed")]
    assert world.new_kinds(before) == (RESEARCH_FILES if in_notes else [])
    assert world.calls[-1] == ("interview_prep" if in_notes else role)


@pytest.mark.parametrize("notes_paused", [True, False])
def test_a_pause_after_the_briefing_keeps_it(world: World, notes_paused: bool) -> None:
    """The notes meet the pause themselves when they need a free model, and are written when they do not."""
    world.seed(world.folder(SENT))
    before = _tree(world.root)
    world.answers["fit_analyst"] = FreeModelsPaused(reason="daily_cap", role="fit_analyst")
    if notes_paused:
        world.answers["interview_prep"] = FreeModelsPaused(reason="daily_cap", role="interview_prep")
        with pytest.raises(FreeModelsPaused):
            world.run()
        assert world.status() == "paused"
        assert world.new_kinds(before) == RESEARCH_FILES
    else:
        assert world.run() == "succeeded"
        assert world.new_kinds(before) == ALL_FILES
    assert world.state() == ("ready", "")


@pytest.mark.parametrize("role", [*RESEARCH_ROLES[:2], *NOTES_ROLES])
def test_a_pause_in_each_half(world: World, role: str) -> None:
    world.seed(world.folder(SENT))
    pause = FreeModelsPaused(reason="busy", role=role)
    world.answers[role] = pause
    before = _tree(world.root)

    with pytest.raises(FreeModelsPaused):
        world.run()

    assert world.status() == "paused"
    title = f"Interview prep paused: {COMPANY} — {TITLE}"
    assert world.sent == [(title, free_mode.message_for(pause), "interview_prep_paused")]
    new = world.new_kinds(before)
    if role in RESEARCH_ROLES:
        assert new == []
    else:
        assert set(RESEARCH_FILES) <= set(new)
        assert world.state() == ("ready", "")


# ── the job changes while the run is going (plan 4b) ─────────────────────────


def _stage(world: World, stage: str) -> None:
    world.sql("UPDATE jobs SET stage=? WHERE id=?", stage, world.job_id)


def _move(world: World, stage: str, place: str) -> None:
    new = world.root / place / OLD
    new.parent.mkdir(exist_ok=True)
    (world.root / "_applied" / OLD).rename(new)
    world.sql("UPDATE jobs SET stage=?, prep_folder_path=? WHERE id=?", stage, str(new), world.job_id)


CHANGES: dict[str, Callable[[World], None]] = {
    "withdrew": lambda w: _stage(w, "withdrawn"),
    "they_passed": lambda w: _stage(w, "not_selected"),
    "offer": lambda w: _stage(w, "offer"),
    "undo_interview": lambda w: _stage(w, "applied"),
    "undo_apply": lambda w: _move(w, "materials_drafted", "."),
    "pass": lambda w: _move(w, "rejected", "_rejected"),
    "archived": lambda w: w.sql("UPDATE jobs SET archived_at='2026-12-24T10:00:00' WHERE id=?", w.job_id),
    "stopped_by_the_watchdog": lambda w: w.sql("UPDATE background_tasks SET status='failed' WHERE id=?", w.task_id),
}


@pytest.mark.parametrize("change", CHANGES)
def test_a_job_that_left_interviewing_gets_no_notes(world: World, change: str) -> None:
    world.seed(world.folder(SENT))

    def answer() -> str:
        CHANGES[change](world)
        return FIT

    world.answers["fit_analyst"] = answer

    assert world.run() == ("failed" if change == "stopped_by_the_watchdog" else "succeeded")

    assert world.calls == RESEARCH_ROLES
    assert world.sent == []
    assert world.state() == ("ready", "")  # saved where the folder is now
    folder = Path(world.job()["prep_folder_path"])
    assert {name for name in SENT if (folder / name).is_file()} == set(SENT)


@pytest.mark.parametrize("change", ["offer", "archived"])
def test_a_job_that_left_before_the_run_costs_nothing(world: World, change: str) -> None:
    world.seed()
    CHANGES[change](world)
    assert world.run() == "succeeded"
    assert (world.calls, world.sent) == ([], [])


def test_a_new_prep_owns_the_job(world: World) -> None:
    world.seed(world.folder(SENT))
    before = _tree(world.root)

    def claim() -> str:
        _stage(world, "prep_in_progress")
        return FIT

    world.answers["fit_analyst"] = claim

    assert world.run() == "failed"  # what it paid for is lost
    assert world.calls == RESEARCH_ROLES
    assert world.sent == []
    assert _tree(world.root) == before


def test_a_run_without_the_flag_does_not_ask_where_the_job_is(world: World) -> None:
    world.seed(world.folder({"briefing.md": "Research."}), stage="offer")
    assert world.run(flag=False) == "succeeded"
    assert world.calls == NOTES_ROLES


# ── outreach jobs ────────────────────────────────────────────────────────────


def _approve(world: World, kept_in: str) -> None:
    if kept_in == "database":
        world.sql(
            "INSERT INTO speculative_requests (company, status, briefing_md, briefing_folder) VALUES (?, ?, ?, ?)",
            COMPANY,
            "approved",
            APPROVED,
            SPEC,
        )
        return
    folder = world.root / kept_in / SPEC
    folder.mkdir(parents=True)
    (folder / "briefing.md").write_text(APPROVED)


@pytest.mark.parametrize("kept_in", [".", ".stale", "database"])
@pytest.mark.parametrize("flag", [True, False])
def test_approved_outreach_research_is_copied_at_no_cost(world: World, kept_in: str, flag: bool) -> None:
    _approve(world, kept_in)
    world.seed(synthetic=1, raw_jd_text="", speculative_briefing_folder=SPEC)
    before = _tree(world.root)

    assert world.run(flag=flag) == "succeeded"

    assert world.calls == NOTES_ROLES
    assert world.new_kinds(before) == ALL_FILES
    (copy,) = Path(world.job()["prep_folder_path"]).glob("*Briefing*.md")
    assert copy.read_text() == APPROVED


def test_a_failed_copy_does_not_say_that_money_was_spent(world: World) -> None:
    _approve(world, "database")
    world.seed(synthetic=1, speculative_briefing_folder=SPEC)
    world.monkeypatch.setattr(orchestrator, "save_briefing", lambda *_a, **_k: 1 / 0)
    assert world.run(flag=False) == "failed"
    assert (world.calls, world.sent) == ([], [(FAILED_TITLE, N8F, "interview_prep_failed")])


def test_approved_research_that_cannot_be_read_is_unknown(world: World) -> None:
    world.seed(synthetic=1, speculative_briefing_folder=SPEC)
    assert world.state() == ("missing", "")

    _approve(world, ".")
    assert world.state() == ("speculative", APPROVED)
    (world.root / SPEC / "briefing.md").write_bytes(b"\xff\xfe\xff")
    assert world.state() == ("unknown", "")

    world.root.rename(world.base / "elsewhere")
    assert world.state() == ("unknown", "")

    world.sql("UPDATE jobs SET synthetic=0 WHERE id=?", world.job_id)
    assert world.state() == ("missing", "")
    world.job_id = "no-such-job"
    assert world.state() == ("unknown", "")


# ── words ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("body", [N1, N2, N3, N4, N5, N6, N7, N8, N9])
def test_notices_are_plain(body: str) -> None:
    """The other tests pin which notice each stop sends; these are the agreed words."""
    assert_plain(f"<p>{body}</p>")
