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
"""

import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from findajob.actions import interview_posting_next
from findajob.audit import log_event
from findajob.background_tasks import writeback_subprocess
from findajob.classification import posting_missing
from findajob.cliargs import positional_argv
from findajob.db import connect
from findajob.interview.flashcards import build_all as build_flashcards
from findajob.interview.podcast_formats import PodcastFormatUnavailable, load_format_instructions
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused
from findajob.llm.role_runner import run_role
from findajob.notifications.ntfy import send as ntfy_send
from findajob.paths import BASE, load_env, resolve_prep_folder
from findajob.prep.briefing import read_briefing
from findajob.prep.docx_render import markdown_to_docx
from findajob.prep_naming import safe_filename_part
from findajob.profile import read_file_prefix

DB_PATH = f"{BASE}/data/pipeline.db"
PROFILE_PATH = f"{BASE}/candidate_context/profile.md"
MASTER_RESUME_PATH = f"{BASE}/candidate_context/master_resume.md"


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


def _run_interview_prep() -> None:
    fields = positional_argv()
    if len(fields) < 3:
        print("Usage: interview_prep.py [--] <company> <title> <job_id>", file=sys.stderr)
        sys.exit(2)

    company, title, job_id = fields[0], fields[1], fields[2]

    # ── Look up job + prep folder ──
    conn = connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT prep_folder_path, raw_jd_text, stage, synthetic, archived_at FROM jobs WHERE id=?",
        (job_id,),
    ).fetchone()

    if not row:
        conn.close()
        log_event("interview_prep_error", job_id=job_id, reason="job_not_found")
        return

    try:
        prep_folder = resolve_prep_folder(row["prep_folder_path"], os.path.join(BASE, "companies"))
        if not prep_folder or not os.path.isdir(prep_folder):
            log_event(
                "interview_prep_error",
                job_id=job_id,
                company=company,
                title=title,
                reason="no_prep_folder",
                folder=prep_folder,
            )
            ntfy_send(
                f"Interview prep failed: {company} — {title}",
                "no_prep_folder\nNo prep folder; apply was likely manual.",
                kind="interview_prep_failed",
            )
            return

        # #1570: a stand-in line or a too-short posting is not a posting. No LLM call reads it.
        if not row["synthetic"] and posting_missing(row["raw_jd_text"]):
            log_event(
                "interview_prep_error",
                job_id=job_id,
                company=company,
                title=title,
                reason="posting_missing",
            )
            ntfy_send(
                f"Interview prep failed: {company} — {title}",
                "Your interview notes couldn't be made because the saved job description is missing or too short. "
                f"{interview_posting_next(row)}",
                kind="interview_prep_failed",
            )
            return

        # M6: concurrency control via background_tasks rows, not the
        # prior `.interview_prep_in_progress` sentinel file. Re-clicks
        # are no-ops in the action layer if a `running` row already
        # exists for this (job_id, kind='interview_prep'); see
        # findajob.actions._launch_interview_prep_subprocess.
        try:
            _generate(prep_folder, company, title, job_id, row["raw_jd_text"] or "", conn=conn)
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

    # ── Discover existing artifacts in the prep folder ──
    # `Resume Changes` must NOT match the resume regex — it's a different doc.
    resume_path = _latest(prep_folder, re.compile(r"(?<!Changes )Resume(?! Changes).*\.md$"))
    cover_path = _latest(prep_folder, re.compile(r"Cover.*\.md$"))
    critique_path = _latest(prep_folder, re.compile(r"Critique.*\.md$"))

    briefing = read_briefing(prep_folder)
    resume = _read_or_empty(resume_path)
    cover = _read_or_empty(cover_path)
    critique = _read_or_empty(critique_path)

    if not briefing:
        log_event(
            "interview_prep_error",
            job_id=job_id,
            company=company,
            title=title,
            reason="no_briefing_in_prep_folder",
            folder=prep_folder,
        )
        ntfy_send(
            f"Interview prep failed: {company} — {title}",
            "no_briefing\nNo briefing found in prep folder; cannot expand.",
            kind="interview_prep_failed",
        )
        return

    # ── Load profile + master resume — injected directly, never via RAG ──
    profile = _read_or_empty(PROFILE_PATH)
    master = _read_or_empty(MASTER_RESUME_PATH)

    if not profile or not master:
        log_event(
            "interview_prep_error",
            job_id=job_id,
            company=company,
            title=title,
            reason="missing_candidate_files",
            profile=bool(profile),
            master=bool(master),
        )
        ntfy_send(
            f"Interview prep failed: {company} — {title}",
            "missing_files\nMissing profile.md or master_resume.md.",
            kind="interview_prep_failed",
        )
        return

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

    if not output_md or len(output_md) < 500:
        log_event(
            "interview_prep_error",
            job_id=job_id,
            company=company,
            title=title,
            reason="empty_or_short_output",
            chars=len(output_md) if output_md else 0,
        )
        ntfy_send(
            f"Interview prep failed: {company} — {title}",
            "empty_or_short_output\nLLM returned empty/short output.",
            kind="interview_prep_failed",
        )
        return

    # ── Write artifact ──
    file_prefix = read_file_prefix()
    co = safe_filename_part(company, 40)
    t = safe_filename_part(title, 60)
    timestamp_fn = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{file_prefix} Interview Prep - {co} - {t} - {timestamp_fn}"
    md_path = os.path.join(prep_folder, f"{base}.md")
    docx_path = os.path.join(prep_folder, f"{base}.docx")

    with open(md_path, "w") as f:
        f.write(output_md)

    try:
        markdown_to_docx(Path(md_path).read_bytes(), docx_path)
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
        chars=len(output_md),
    )

    # ── Study materials: study guide + flashcard deck ──
    _generate_study_materials(
        prep_folder=prep_folder,
        company=company,
        title=title,
        job_id=job_id,
        jd_text=jd_text,
        briefing=briefing,
        resume=resume,
        cover=cover,
        critique=critique,
        interview_prep=output_md,
        cached_prefix=cached_prefix,
        conn=conn,
    )

    # ── Podcast: auto-generate Deep Dive format ──
    _generate_podcast_if_configured(
        prep_folder=prep_folder,
        company=company,
        title=title,
        job_id=job_id,
        jd_text=jd_text,
        briefing=briefing,
        resume=resume,
        cover=cover,
        critique=critique,
        interview_prep=output_md,
        cached_prefix=cached_prefix,
        conn=conn,
    )

    ntfy_send(
        f"Interview prep ready: {company} — {title}",
        md_path,
        kind="interview_prep_ready",
    )
    print(f"INTERVIEW_PREP_COMPLETE:{md_path}")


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

    log_event(
        "flashcard_complete",
        job_id=job_id,
        company=company,
        title=title,
        apkg=os.path.basename(paths["apkg"]),
        cards=len(paths),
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
