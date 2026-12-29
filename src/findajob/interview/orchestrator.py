"""Interview-prep orchestrator.

Extracted from `scripts/interview_prep.py` in M3 (#537). Module-load
`load_env()` deferred into `main()`. `run_role()` was consolidated to
`findajob.llm.role_runner` and `notify()` to
`findajob.notifications.ntfy.send()` for persistent kind-tagged
delivery (#840).

M6 swap (2026-05-08): the prior `.interview_prep_in_progress` sentinel
file was replaced by the `background_tasks` row contract. Concurrency
control still happens — but at the row level, with the launcher
inserting a `running` row before spawn and the watchdog reaping stuck
rows by per-kind timeout. The `findajob.interview.sentinel` module
was deleted in the same PR.

A job can reach its interview without company research (#1585). A run that was
started with `--research` before the `--` gets it first: this is the only way
this script pays for research. The research is saved before the notes start, so
a failure after that never costs it.

Task status: a run that stopped after it may have spent money, or that lost what
it had, ends `failed`. One that stopped before its first paid call ends
`succeeded`, because the job page tells the user that a failed try costs again.
"""

import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import NoReturn

from findajob.actions import interview_posting_next
from findajob.audit import log_event
from findajob.background_tasks import task_id_from_env, writeback_subprocess
from findajob.classification import posting_missing
from findajob.cliargs import positional_argv
from findajob.db import connect
from findajob.interview.flashcards import build_all as build_flashcards
from findajob.interview.flashcards import parse_flashcards_json
from findajob.interview.podcast_formats import PodcastFormatUnavailable, load_format_instructions
from findajob.interview.research import can_save, interview_research, save_briefing, save_word_copy
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused, LLMSpendCeilingExceeded
from findajob.llm.role_runner import run_role
from findajob.notifications.ntfy import send as ntfy_send
from findajob.paths import BASE, load_env, resolve_prep_folder
from findajob.prep.briefing import read_briefing
from findajob.prep.docx_render import markdown_to_docx
from findajob.prep.orchestrator import MIN_RESEARCH_CHARS, research_company
from findajob.prep_naming import safe_filename_part
from findajob.profile import read_file_prefix

DB_PATH = f"{BASE}/data/pipeline.db"
PROFILE_PATH = f"{BASE}/candidate_context/profile.md"
MASTER_RESUME_PATH = f"{BASE}/candidate_context/master_resume.md"

RESEARCH_FLAG = "--research"
MIN_CHARS = 500
"""Notes shorter than this are a failed answer."""

# What the user is told when a run stops. The wording was agreed before it was built (#1585).
RESEARCH_FAILED = (
    "The company research stopped because of an error, so your interview notes weren't started. "
    "Open the job to try again."
)
RESEARCH_NOT_SAVED = (
    "The company research couldn't be saved in this job's folder, so your interview notes weren't started. "
    "Open the job to try again."
)
NEW_TRY_COSTS = " A new try costs money again."
"""Ends the two above, unless a new try costs nothing."""
RESEARCH_OVER_BUDGET = (
    "The company research stopped because you reached your monthly AI spending cap. "
    "Raise the cap in Settings or wait until next month, then open the job to try again." + NEW_TRY_COSTS
)
NOTES_FAILED = (
    "Your interview notes couldn't be written because of an error. Your research is kept. Open the job to try again."
)
NOTES_OVER_BUDGET = (
    "Your interview notes stopped because you reached your monthly AI spending cap. Your research is kept. "
    "Raise the cap in Settings or wait until next month, then open the job to try again."
)
CANDIDATE_FILES_MISSING = (
    "Your interview notes couldn't start because your profile or your master résumé is missing. "
    "Add it under Your profile and search files, then open the job to try again."
)
RESEARCH_MISSING = (
    "Your interview notes couldn't start because findajob hasn't researched this company yet. Open the job to go on."
)
FOLDER_UNREADABLE = (
    "Your interview notes couldn't start because findajob can't open this job's folder. Nothing was spent."
)
CANNOT_SAVE = "Your interview notes couldn't start because findajob can't save files for this job. Nothing was spent."
"""The job's folder, or the place where a new one is made, cannot be written."""
POSTING_MISSING = (
    "Your interview notes couldn't be made because the saved job description is missing or too short. {next_step}"
)


def _latest(folder: str, pattern: re.Pattern[str]) -> str | None:
    """Return the absolute path of the most recently modified file in `folder`
    whose basename matches `pattern`, or None if no match."""
    if not folder or not os.path.isdir(folder):
        return None
    matches = [
        os.path.join(folder, name)
        for name in os.listdir(folder)
        if pattern.search(name) and os.path.isfile(os.path.join(folder, name))
    ]
    if not matches:
        return None
    matches.sort(key=os.path.getmtime, reverse=True)
    return matches[0]


def _read_or_empty(path: str | None) -> str:
    if not path:
        return ""
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def main() -> None:
    # Module-load side effect deferred to here so import is safe.
    load_env()
    with writeback_subprocess(DB_PATH):
        _run_interview_prep()


def _research_asked() -> bool:
    """True when the launcher put :data:`RESEARCH_FLAG` before the ``--``. After it, it is a job field."""
    args = sys.argv[1:]
    return "--" in args and RESEARCH_FLAG in args[: args.index("--")]


def _stopped(company: str, title: str, job_id: str, reason: str, body: str, **details: object) -> None:
    """Log why the run stops and send its one notice."""
    log_event("interview_prep_error", job_id=job_id, company=company, title=title, reason=reason, **details)
    ntfy_send(f"Interview prep failed: {company} — {title}", body, kind="interview_prep_failed")


def _failed(company: str, title: str, job_id: str, reason: str, body: str, **details: object) -> NoReturn:
    """:func:`_stopped`, and the task ends ``failed``. The entry script adds no event for ``SystemExit``."""
    _stopped(company, title, job_id, reason, body, **details)
    raise SystemExit(1)


def _with_cost(body: str) -> str:
    """``body``, and that a new try costs money unless every model of it is free."""
    from findajob.llm.tts import gemini_key_usable  # noqa: PLC0415

    paid = free_mode.click_costs_money("interview_research", podcast=gemini_key_usable())
    return body + NEW_TRY_COSTS if paid else body


def _still_wanted(conn: sqlite3.Connection, job_id: str) -> bool:
    """True while the job is at its interview, is not archived, and this run's task is still running."""
    task_id = task_id_from_env()
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE id=? AND stage='interview' AND archived_at IS NULL "
        "AND (? IS NULL OR EXISTS (SELECT 1 FROM background_tasks WHERE id=? AND status='running'))",
        (job_id, task_id, task_id),
    ).fetchone()
    return row is not None


def _job_folder(conn: sqlite3.Connection, job_id: str) -> str:
    """Where the job's folder is now, or ``""``. A button can move it at any time."""
    row = conn.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    return (resolve_prep_folder(row[0], os.path.join(BASE, "companies")) if row else None) or ""


def _run_interview_prep() -> None:
    fields = positional_argv()
    if len(fields) < 3:
        print("Usage: interview_prep.py [--research] [--] <company> <title> <job_id>", file=sys.stderr)
        sys.exit(2)

    company, title, job_id = fields[0], fields[1], fields[2]
    asked = _research_asked()

    # ── Look up job + research ──
    conn = connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id, prep_folder_path, raw_jd_text, stage, synthetic, archived_at FROM jobs WHERE id=?",
        (job_id,),
    ).fetchone()

    if not row:
        conn.close()
        log_event("interview_prep_error", job_id=job_id, reason="job_not_found")
        return

    try:
        state, approved = interview_research(conn, job_id, companies_root=os.path.join(BASE, "companies"))
        if state == "unknown":
            _stopped(company, title, job_id, "folder_unreadable", FOLDER_UNREADABLE, folder=row["prep_folder_path"])
            return
        if state == "missing" and not asked:
            _stopped(company, title, job_id, "no_research", RESEARCH_MISSING, folder=row["prep_folder_path"])
            return
        if asked and not _still_wanted(conn, job_id):
            log_event("interview_prep_not_wanted", job_id=job_id, company=company, title=title, before="research")
            return

        # #1570: a stand-in line or a too-short posting is not a posting. No LLM call reads it.
        if not row["synthetic"] and posting_missing(row["raw_jd_text"]):
            _stopped(
                company, title, job_id, "posting_missing", POSTING_MISSING.format(next_step=interview_posting_next(row))
            )
            return

        # M6: concurrency control via background_tasks rows, not the
        # prior `.interview_prep_in_progress` sentinel file. Re-clicks
        # are no-ops in the action layer if a `running` row already
        # exists for this (job_id, kind='interview_prep'); see
        # findajob.actions._launch_interview_prep_subprocess.
        try:
            if state != "ready" and not _get_research(conn, row, company, title, approved):
                return
            # The research can take many minutes. It is kept whatever happened to the job meanwhile.
            # A run without the flag has just started, and goes on as it always did.
            if asked and not _still_wanted(conn, job_id):
                log_event("interview_prep_not_wanted", job_id=job_id, company=company, title=title, before="notes")
                return
            _generate(_job_folder(conn, job_id), company, title, job_id, row["raw_jd_text"] or "", conn=conn)
        except FreeModelsPaused as exc:
            # #1355: the free-model limit stopped the run. Not a failure: one
            # "paused" notice, then the pause goes on to ``writeback_subprocess``,
            # which records the task ``paused``, and to the entry script, which
            # exits with the paused code. Whatever was written stays.
            log_event(
                "interview_prep_paused", job_id=job_id, company=company, title=title, role=exc.role, reason=exc.reason
            )
            ntfy_send(
                f"Interview prep paused: {company} — {title}",
                free_mode.message_for(exc),
                kind="interview_prep_paused",
            )
            raise
    finally:
        conn.close()


def _get_research(conn: sqlite3.Connection, row: sqlite3.Row, company: str, title: str, approved: str) -> bool:
    """Put the company research into the job's folder: ``approved`` when there is one, else paid for now.

    True when the job has its research. False when the run stopped before anything was paid. A failure
    after that raises ``SystemExit(1)``. The user has been told in both cases. No file is written
    before the research is complete. A free-model pause passes through.
    """
    job_id = row["id"]
    companies = os.path.join(BASE, "companies")
    text, fit_score, probability_score = approved, None, None
    if not approved:
        try:
            profile, master = _read_or_empty(PROFILE_PATH), _read_or_empty(MASTER_RESUME_PATH)
            if not profile or not master:
                _stopped(company, title, job_id, "missing_candidate_files", CANDIDATE_FILES_MISSING)
                return False
            if not can_save(row["prep_folder_path"], companies, company=company, title=title):
                _stopped(company, title, job_id, "folder_not_writable", CANNOT_SAVE)
                return False
            log_event("interview_research_started", job_id=job_id, company=company, title=title)
            research = research_company(
                conn,
                job_id,
                company,
                title,
                jd_text=(row["raw_jd_text"] or "").strip(),
                profile_text=profile,
                master_text=master,
                keep_partial=True,
            )
        except FreeModelsPaused:
            raise
        except LLMSpendCeilingExceeded:
            _failed(company, title, job_id, "research_spend_ceiling", RESEARCH_OVER_BUDGET)
        except Exception as exc:  # noqa: BLE001 — the user must be told, whatever it was
            error = f"{type(exc).__name__}: {exc}"
            _failed(company, title, job_id, "research_failed", _with_cost(RESEARCH_FAILED), error=error)
        # The company part alone: ``text`` can hold a fit analysis and nothing else.
        chars = len(research.briefing)
        if chars < MIN_RESEARCH_CHARS:
            _failed(company, title, job_id, "empty_or_short_research", _with_cost(RESEARCH_FAILED), chars=chars)
        text, fit_score, probability_score = research.text, research.fit_score, research.probability_score

    # A cost row whose commit failed leaves a transaction open, and the save needs its own.
    try:
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
    not_saved = RESEARCH_NOT_SAVED if approved else _with_cost(RESEARCH_NOT_SAVED)
    try:
        saved = save_briefing(
            conn, job_id, text, companies_root=companies, fit_score=fit_score, probability_score=probability_score
        )
    except Exception as exc:  # noqa: BLE001 — the user must be told, whatever it was
        _failed(company, title, job_id, "research_not_saved", not_saved, error=f"{type(exc).__name__}: {exc}")
    if saved.outcome == "failed":
        _failed(company, title, job_id, "research_not_saved", not_saved)
    if saved.outcome == "new_prep":
        # The user started a prep for the job, which writes its own research. Nothing to tell them.
        log_event("interview_research_discarded", job_id=job_id, company=company, title=title, reason="new_prep")
        raise SystemExit(1)
    if saved.outcome == "already" and not approved:
        # Somebody put a briefing there meanwhile. The notes use that one.
        log_event("interview_research_discarded", job_id=job_id, company=company, title=title, reason="already")
    if saved.briefing_name and saved.docx_name:
        log_event(
            "interview_research_saved",
            job_id=job_id,
            company=company,
            title=title,
            folder=saved.folder,
            chars=len(text),
            copied=bool(approved),
        )
        try:
            save_word_copy(_job_folder(conn, job_id), saved.briefing_name, saved.docx_name)
        except Exception as exc:  # noqa: BLE001 — the briefing is saved, so the run goes on without the Word file
            log_event("interview_research_docx_failed", job_id=job_id, reason=f"{type(exc).__name__}: {exc}")
    return True


def _generate(
    prep_folder: str,
    company: str,
    title: str,
    job_id: str,
    jd_text: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> None:
    log_event(
        "interview_prep_started",
        job_id=job_id,
        company=company,
        title=title,
        folder=prep_folder,
    )
    try:
        written = _write_notes(prep_folder, company, title, job_id, jd_text, conn=conn)
    except FreeModelsPaused:
        raise
    except LLMSpendCeilingExceeded:
        _failed(company, title, job_id, "notes_spend_ceiling", NOTES_OVER_BUDGET)
    except Exception as exc:  # noqa: BLE001 — the user must be told, whatever it was
        _failed(company, title, job_id, "notes_failed", NOTES_FAILED, error=f"{type(exc).__name__}: {exc}")
    if written is None:
        return
    md_path, texts = written
    try:
        markdown_to_docx(Path(md_path).read_bytes(), Path(md_path).with_suffix(".docx"))
    except subprocess.CalledProcessError as exc:
        # The notes are already saved as .md, so the run carries on without the Word file.
        sys.stderr.write((exc.stderr or b"").decode("utf-8", errors="replace"))
        log_event("interview_docx_failed", job_id=job_id, company=company, title=title, returncode=exc.returncode)

    log_event(
        "interview_prep_complete",
        job_id=job_id,
        company=company,
        title=title,
        folder=prep_folder,
        md=os.path.basename(md_path),
        chars=len(texts["interview_prep"]),
    )

    # ── Study materials: study guide + flashcard deck ──
    _generate_study_materials(
        prep_folder=prep_folder,
        company=company,
        title=title,
        job_id=job_id,
        jd_text=jd_text,
        conn=conn,
        **texts,
    )

    # ── Podcast: auto-generate Deep Dive format ──
    _generate_podcast_if_configured(
        prep_folder=prep_folder,
        company=company,
        title=title,
        job_id=job_id,
        jd_text=jd_text,
        conn=conn,
        **texts,
    )

    ntfy_send(
        f"Interview prep ready: {company} — {title}",
        md_path,
        kind="interview_prep_ready",
    )
    print(f"INTERVIEW_PREP_COMPLETE:{md_path}")


def _write_notes(
    prep_folder: str,
    company: str,
    title: str,
    job_id: str,
    jd_text: str,
    *,
    conn: sqlite3.Connection | None,
) -> tuple[str, dict[str, str]] | None:
    """Write the interview notes from the research and the documents in ``prep_folder``.

    Returns the notes' path and the texts that the study guide, flashcards and podcast are made from.
    ``None`` when the run stopped before the paid call and the user has been told.
    """
    # ── Discover existing artifacts in the prep folder ──
    # `Resume Changes` must NOT match the resume regex — it's a different doc.
    resume_path = _latest(prep_folder, re.compile(r"(?<!Changes )Resume(?! Changes).*\.md$"))
    cover_path = _latest(prep_folder, re.compile(r"Cover.*\.md$"))
    critique_path = _latest(prep_folder, re.compile(r"Critique.*\.md$"))

    briefing = read_briefing(prep_folder) if prep_folder else ""
    resume = _read_or_empty(resume_path)
    cover = _read_or_empty(cover_path)
    critique = _read_or_empty(critique_path)

    if not briefing:
        # It was there a moment ago, so the folder has just moved or cannot be read.
        _failed(company, title, job_id, "no_briefing_in_prep_folder", NOTES_FAILED, folder=prep_folder)

    # ── Load profile + master resume — injected directly, never via RAG ──
    profile = _read_or_empty(PROFILE_PATH)
    master = _read_or_empty(MASTER_RESUME_PATH)

    if not profile or not master:
        _stopped(company, title, job_id, "missing_candidate_files", CANDIDATE_FILES_MISSING)
        return None

    # ── Build prompt ──
    # cached_prefix: profile + master_resume — stable across all jobs in a day;
    # enables same-role cache hits. Per-job content (JD, briefing, company) goes in prompt.
    cached_prefix = f"CANDIDATE PROFILE:\n{profile}\n\nMASTER RESUME:\n{master}"

    cover_section = f"\nCOVER LETTER (the version submitted):\n{cover}\n" if cover else ""
    critique_section = f"\nRECRUITER CRITIQUE:\n{critique}\n" if critique else ""
    briefing_header = (
        "COMPANY BRIEFING (canonical — your STAR section MUST expand its questions+stories, not re-derive):"
    )
    prompt = (
        f"Company: {company}\nTitle: {title}\n\n"
        f"JOB DESCRIPTION:\n{jd_text}\n\n"
        f"{briefing_header}\n{briefing}\n\n"
        f"TAILORED RESUME (the version actually submitted):\n{resume}\n"
        f"{cover_section}"
        f"{critique_section}"
    )

    # ── Generate ──
    output_md = run_role(
        "interview_prep",
        prompt,
        cached_prefix=cached_prefix,
        pin_provider="anthropic",
        conn=conn,
        job_id=job_id,
    )

    if len(output_md or "") < MIN_CHARS:
        _failed(company, title, job_id, "empty_or_short_output", NOTES_FAILED, chars=len(output_md or ""))

    # ── Write artifact ──
    file_prefix = read_file_prefix()
    co = safe_filename_part(company, 40)
    t = safe_filename_part(title, 60)
    timestamp_fn = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{file_prefix} Interview Prep - {co} - {t} - {timestamp_fn}"
    md_path = os.path.join(prep_folder, f"{base}.md")

    with open(md_path, "w") as f:
        f.write(output_md)

    texts = {
        "briefing": briefing,
        "resume": resume,
        "cover": cover,
        "critique": critique,
        "interview_prep": output_md,
        "cached_prefix": cached_prefix,
    }
    return md_path, texts


def _generate_study_materials(
    *,
    prep_folder: str,
    company: str,
    title: str,
    job_id: str,
    jd_text: str,
    briefing: str,
    resume: str,
    cover: str,
    critique: str,
    interview_prep: str,
    cached_prefix: str,
    conn: sqlite3.Connection | None,
) -> None:
    """Generate study guide + flashcard deck after interview prep completes.

    Delegates to the standalone generators (shared with the on-demand
    materials-page routes, #873). Non-fatal: each generator logs + notifies
    on its own failure before raising, so the overall interview-prep run
    survives a study-guide or flashcard failure. The two are independent —
    a study-guide failure no longer blocks flashcard generation (#873; they
    were coupled by an early return before the standalone extraction).
    """
    try:
        generate_study_guide_for_job(
            prep_folder=prep_folder,
            company=company,
            title=title,
            job_id=job_id,
            jd_text=jd_text,
            briefing=briefing,
            resume=resume,
            cover=cover,
            critique=critique,
            interview_prep=interview_prep,
            cached_prefix=cached_prefix,
            conn=conn,
        )
    except FreeModelsPaused:
        raise  # #1355: a pause is not a generator failure; the run stops and is recorded paused
    except Exception:  # noqa: BLE001 — already logged + notified inside the generator
        pass

    try:
        generate_flashcards_for_job(
            prep_folder=prep_folder,
            company=company,
            title=title,
            job_id=job_id,
            jd_text=jd_text,
            briefing=briefing,
            resume=resume,
            interview_prep=interview_prep,
            cached_prefix=cached_prefix,
            conn=conn,
        )
    except FreeModelsPaused:
        raise  # #1355: a pause is not a generator failure; the run stops and is recorded paused
    except Exception:  # noqa: BLE001 — already logged + notified inside the generator
        pass


def generate_study_guide_for_job(
    *,
    prep_folder: str,
    company: str,
    title: str,
    job_id: str,
    jd_text: str,
    briefing: str,
    resume: str,
    cover: str,
    critique: str,
    interview_prep: str,
    cached_prefix: str,
    conn: sqlite3.Connection | None = None,
) -> str:
    """Generate a study guide from existing prep artifacts. Returns the .md path.

    Called by the auto-generate path (after interview prep) and by the
    on-demand route handler (materials page button, #873). Logs
    ``study_guide_complete`` on success; on empty/short output logs
    ``study_guide_error`` + ntfy and raises ``RuntimeError`` so callers
    decide how to surface the failure (the bundled path swallows; the route
    redirects with an error flag).
    """
    cover_section = f"\nCOVER LETTER:\n{cover}\n" if cover else ""
    critique_section = f"\nRECRUITER CRITIQUE:\n{critique}\n" if critique else ""

    study_prompt = (
        f"Company: {company}\nTitle: {title}\n\n"
        f"JOB DESCRIPTION:\n{jd_text}\n\n"
        f"COMPANY BRIEFING:\n{briefing}\n\n"
        f"TAILORED RESUME:\n{resume}\n"
        f"{cover_section}"
        f"{critique_section}"
        f"\nINTERVIEW PREP:\n{interview_prep}\n"
    )

    study_guide_md = run_role(
        "study_guide_generator",
        study_prompt,
        cached_prefix=cached_prefix,
        conn=conn,
        job_id=job_id,
    )

    if not study_guide_md or len(study_guide_md) < 200:
        chars = len(study_guide_md) if study_guide_md else 0
        log_event(
            "study_guide_error",
            job_id=job_id,
            company=company,
            title=title,
            reason="empty_or_short_output",
            chars=chars,
        )
        ntfy_send(
            f"Study guide failed: {company} — {title}",
            "empty_or_short_output",
            kind="study_guide_failed",
        )
        raise RuntimeError(f"Study guide empty or too short ({chars} chars)")

    file_prefix = read_file_prefix()
    co = safe_filename_part(company, 40)
    t = safe_filename_part(title, 60)
    timestamp_fn = datetime.now().strftime("%Y%m%d-%H%M%S")
    sg_base = f"{file_prefix} Study Guide - {co} - {t} - {timestamp_fn}"
    sg_path = os.path.join(prep_folder, f"{sg_base}.md")
    with open(sg_path, "w") as f:
        f.write(study_guide_md)

    log_event(
        "study_guide_complete",
        job_id=job_id,
        company=company,
        title=title,
        chars=len(study_guide_md),
    )
    return sg_path


def generate_flashcards_for_job(
    *,
    prep_folder: str,
    company: str,
    title: str,
    job_id: str,
    jd_text: str,
    briefing: str,
    resume: str,
    interview_prep: str,
    cached_prefix: str,
    conn: sqlite3.Connection | None = None,
) -> dict[str, str]:
    """Generate a flashcard deck from existing prep artifacts. Returns the
    ``build_flashcards`` paths dict (``apkg`` / ``csv`` / ``json``).

    Called by the auto-generate path (after interview prep) and by the
    on-demand route handler (materials page button, #873). Logs
    ``flashcard_complete`` on success; on empty output or a build failure
    logs ``flashcard_error`` + ntfy and raises ``RuntimeError``.
    """
    flashcard_prompt = (
        f"Company: {company}\nTitle: {title}\n\n"
        f"JOB DESCRIPTION:\n{jd_text}\n\n"
        f"COMPANY BRIEFING:\n{briefing}\n\n"
        f"TAILORED RESUME:\n{resume}\n"
        f"\nINTERVIEW PREP:\n{interview_prep}\n"
    )

    flashcard_json_raw = run_role(
        "flashcard_generator",
        flashcard_prompt,
        cached_prefix=cached_prefix,
        conn=conn,
        job_id=job_id,
    )

    if not flashcard_json_raw:
        log_event(
            "flashcard_error",
            job_id=job_id,
            company=company,
            title=title,
            reason="empty_output",
        )
        ntfy_send(
            f"Flashcards failed: {company} — {title}",
            "empty_output",
            kind="flashcard_failed",
        )
        raise RuntimeError("Flashcard generation returned empty output")

    file_prefix = read_file_prefix()
    co = safe_filename_part(company, 40)
    t = safe_filename_part(title, 60)
    timestamp_fn = datetime.now().strftime("%Y%m%d-%H%M%S")
    fc_base = f"{file_prefix} Flashcards - {co} - {t} - {timestamp_fn}"
    try:
        paths = build_flashcards(
            raw_json=flashcard_json_raw,
            company=company,
            title=title,
            output_dir=prep_folder,
            base_name=fc_base,
        )
    except FreeModelsPaused:
        raise  # #1355: nothing here calls a model today; a pause is never a build failure
    except Exception as exc:
        log_event(
            "flashcard_error",
            job_id=job_id,
            company=company,
            title=title,
            reason=f"{type(exc).__name__}: {exc}",
        )
        ntfy_send(
            f"Flashcards failed: {company} — {title}",
            f"{type(exc).__name__}: {exc}",
            kind="flashcard_failed",
        )
        raise RuntimeError(f"Flashcard build failed: {type(exc).__name__}: {exc}") from exc

    try:
        card_count = len(parse_flashcards_json(flashcard_json_raw))
    except ValueError:
        card_count = 0

    log_event(
        "flashcard_complete",
        job_id=job_id,
        company=company,
        title=title,
        apkg=os.path.basename(paths["apkg"]),
        cards=card_count,
    )
    return paths


# ── Podcast generation ──


def _generate_podcast_if_configured(
    *,
    prep_folder: str,
    company: str,
    title: str,
    job_id: str,
    jd_text: str,
    briefing: str,
    resume: str,
    cover: str,
    critique: str,
    interview_prep: str,
    cached_prefix: str,
    conn: sqlite3.Connection | None,
) -> None:
    """Auto-generate a Deep Dive podcast if GEMINI_API_KEY is configured.

    Non-fatal: failures log + notify but don't fail the overall run.
    Skips silently when the API key is absent (opt-in via env var).
    """
    from findajob.llm.tts import gemini_key_usable  # noqa: PLC0415

    if not os.environ.get("GEMINI_API_KEY", "").strip():
        log_event("podcast_skipped", job_id=job_id, reason="no_gemini_api_key")
        return
    if not gemini_key_usable():
        # A key that cannot be sent would fail only after the paid scriptwriter call.
        log_event("podcast_skipped", job_id=job_id, reason="gemini_api_key_unusable")
        return

    try:
        generate_podcast_for_job(
            prep_folder=prep_folder,
            company=company,
            title=title,
            job_id=job_id,
            jd_text=jd_text,
            briefing=briefing,
            resume=resume,
            cover=cover,
            critique=critique,
            interview_prep=interview_prep,
            cached_prefix=cached_prefix,
            podcast_format="deep_dive",
            conn=conn,
        )
    except FreeModelsPaused:
        raise  # #1355: not a podcast failure; no podcast_failed notice
    except Exception as exc:  # noqa: BLE001
        from findajob.llm.model_resolver import DirectModelUnavailable  # noqa: PLC0415
        from findajob.llm.tts import PODCASTS_UNAVAILABLE_MESSAGE  # noqa: PLC0415

        reason = f"{type(exc).__name__}: {exc}"
        log_event("podcast_error", job_id=job_id, company=company, title=title, reason=reason)
        # An unusable pricing entry or format file is a config fault the operator cannot
        # read in a notification: say so in one plain sentence; the log keeps the detail.
        unavailable = isinstance(exc, (DirectModelUnavailable, PodcastFormatUnavailable))
        body = PODCASTS_UNAVAILABLE_MESSAGE if unavailable else reason
        ntfy_send(f"Podcast failed: {company} — {title}", body, kind="podcast_failed")


def generate_podcast_for_job(
    *,
    prep_folder: str,
    company: str,
    title: str,
    job_id: str,
    jd_text: str,
    briefing: str,
    resume: str,
    cover: str,
    critique: str,
    interview_prep: str,
    cached_prefix: str,
    podcast_format: str = "deep_dive",
    focus: str = "",
    conn: sqlite3.Connection | None = None,
) -> str:
    """Generate a podcast for a specific format. Returns the MP3 path.

    Called by the auto-generate path (Deep Dive during interview prep) and
    by the on-demand route handler (any format from the materials page).
    """
    from findajob.llm.model_resolver import direct_model  # noqa: PLC0415
    from findajob.llm.tts import generate_podcast, require_gemini_key  # noqa: PLC0415

    format_instructions = load_format_instructions(podcast_format)  # ValueError: unknown format or missing file
    # Fail on a missing or unusable TTS entry (DirectModelUnavailable), or a Gemini
    # key that is missing or cannot be sent (GeminiTTSError), before the
    # scriptwriter spends money on a script nothing can voice.
    direct_model("podcast_tts")
    require_gemini_key()

    study_guide = _read_or_empty(_latest(prep_folder, re.compile(r"Study Guide.*\.md$")))

    cover_section = f"\nCOVER LETTER:\n{cover}\n" if cover else ""
    critique_section = f"\nRECRUITER CRITIQUE:\n{critique}\n" if critique else ""
    study_section = f"\nSTUDY GUIDE:\n{study_guide}\n" if study_guide else ""
    focus_section = f"\nFOCUS:\n{focus}\n" if focus else ""

    script_prompt = (
        f"Company: {company}\nTitle: {title}\n\n"
        f"JOB DESCRIPTION:\n{jd_text}\n\n"
        f"COMPANY BRIEFING:\n{briefing}\n\n"
        f"TAILORED RESUME:\n{resume}\n"
        f"{cover_section}"
        f"{critique_section}"
        f"\nINTERVIEW PREP:\n{interview_prep}\n"
        f"{study_section}"
        f"\nFORMAT INSTRUCTIONS:\n{format_instructions}\n"
        f"{focus_section}"
    )

    log_event(
        "podcast_script_started",
        job_id=job_id,
        company=company,
        title=title,
        format=podcast_format,
    )

    script = run_role(
        "podcast_scriptwriter",
        script_prompt,
        cached_prefix=cached_prefix,
        conn=conn,
        job_id=job_id,
    )

    if not script or len(script) < 200:
        chars = len(script) if script else 0
        log_event(
            "podcast_script_error",
            job_id=job_id,
            company=company,
            title=title,
            reason="empty_or_short_script",
            chars=chars,
        )
        ntfy_send(
            f"Podcast script failed: {company} — {title}",
            f"empty_or_short_script ({podcast_format})",
            kind="podcast_failed",
        )
        raise RuntimeError(f"Podcast script empty or too short ({chars} chars)")

    mp3_path = os.path.join(prep_folder, f"interview_prep_podcast_{podcast_format}.mp3")

    generate_podcast(
        script,
        mp3_path,
        speaker_a="Speaker A",
        speaker_b="Speaker B",
        conn=conn,
        job_id=job_id,
        operation=f"podcast_tts_{podcast_format}",
    )

    log_event(
        "podcast_complete",
        job_id=job_id,
        company=company,
        title=title,
        format=podcast_format,
        mp3=os.path.basename(mp3_path),
    )

    ntfy_send(
        f"Podcast ready: {company} — {title} ({podcast_format})",
        mp3_path,
        kind="podcast_ready",
    )

    return mp3_path
