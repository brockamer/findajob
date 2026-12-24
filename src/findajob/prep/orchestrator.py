"""Application-materials prep orchestrator.

Extracted from `scripts/prep_application.py` in M3 (#537). Module-load
`load_env()` moved into `main()` so this module is import-safe (no env
file read at import time).

`run_role()` was consolidated to `findajob.llm.role_runner` in M3's
cleanup PR. Notifications use `findajob.notifications.ntfy.send()` for
persistent kind-tagged delivery (#840). `abbrev_title()`
was consolidated to `findajob.prep_naming` in #556.
"""

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from findajob.actions import (
    failed_redo_standing,
    research_redo_origin,
    reset_prep_to_briefing_ready,
    reset_prep_to_scored,
    resurface_briefing,
)
from findajob.audit import log_event, write_audit
from findajob.background_tasks import PAUSED_EXIT_CODE, pause_reason_from_stderr, prep_run_guard, writeback_subprocess
from findajob.classification import posting_missing
from findajob.cliargs import positional_argv
from findajob.db import connect
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused, LLMSpendCeilingExceeded
from findajob.llm.role_runner import RoleOutputIncomplete, on_no_credit, run_role
from findajob.notifications.ntfy import send as ntfy_send
from findajob.openrouter_models import fetch_models
from findajob.paths import BASE, IMAGE_ROOT, load_env, resolve_prep_folder
from findajob.prep.briefing import (
    NO_RECOMMENDATION,
    RECOMMENDATION_HEADING_RE,
    ResearchState,
    find_briefing,
    read_briefing,
    research_state,
    split_recommendation,
)
from findajob.prep.change_report import check_change_report, resume_diff_summary
from findajob.prep.cost_projection import compute_projection
from findajob.prep.docx_postprocess import _add_briefing_spacing, _add_cover_letter_spacing, _linkify_contact_info
from findajob.prep.docx_render import render_md_to_docx
from findajob.prep.failure_words import (  # noqa: F401 - the two tables are read here by name in tests
    _DRAFTS_FAILED_BODIES,
    _DRAFTS_UNFINISHED_TAIL,
    _RESEARCH_FAILED_BODIES,
    RedoStanding,
    _drafts_failed_body,
    _redo_body,
    _redo_failed_body,
    _research_failed_body,
)
from findajob.prep.letter_voice import find_ai_cadence, flagged_sentences, revision_note, write_flag
from findajob.prep.quarantine import (
    another_prep_shares_prefix,
    create_prep_folder,
    quarantine_stale_prep_folders,
    restore_speculative_folder,
)
from findajob.prep.redo import folder_contents
from findajob.prep.resume_markers import MARKER_RE, find_marked_text, split_marked_sections
from findajob.prep.resume_sections import drop_invented_education
from findajob.prep_naming import build_prep_filenames, prep_folder_prefix
from findajob.prep_queue import hold_line_for_credit
from findajob.profile import load_voice_samples, read_file_prefix

DB_PATH = f"{BASE}/data/pipeline.db"
PROFILE_PATH = f"{BASE}/candidate_context/profile.md"
MASTER_RESUME_PATH = f"{BASE}/candidate_context/master_resume.md"

_PROBABILITY_HEADING_RE = re.compile(r"##\s*🎯\s*Probability Assessment")
_PERCENT_SCORE_RE = re.compile(r":\s*\d{1,3}%")


def _fit_analysis_is_complete(text: str | None) -> bool:
    """True iff fit_analysis has both required sections AND parseable scores in each.

    Gates the retry loop after the fit_analyst LLM call AND the Step 7 validation
    that blocks shipment of an incomplete briefing. The downstream score-parsing
    regex requires "## 🎯 Probability Assessment" as a section delimiter and
    `:NN%` patterns on each side of it; if any of these are missing, scores
    parse to None and the dashboard renders empty cells.
    """
    if not text:
        return False
    if "Fit Matrix" not in text:
        return False
    parts = _PROBABILITY_HEADING_RE.split(text, maxsplit=1)
    if len(parts) != 2:
        return False
    return bool(_PERCENT_SCORE_RE.search(parts[0]) and _PERCENT_SCORE_RE.search(parts[1]))


class PrepNotApplied(SystemExit):
    """A prep run that finished without changing the job (#1319).

    Raised when a run is refused (``prep_not_claimed``) or its guarded final
    write matched no row (``prep_result_discarded``). It is a ``SystemExit`` with
    code 3, so the process exits 3 and :func:`writeback_subprocess` records the
    run's ``background_tasks`` row ``failed``, never ``succeeded``. It is not an
    ``Exception``: the unexpected-error recovery in :func:`main` does not run
    for it, because nothing was left half-done.
    """

    def __init__(self, event: str, *, phase: str, stage: str | None) -> None:
        super().__init__(3)
        self.event = event
        self.phase = phase
        self.stage = stage

    def __str__(self) -> str:
        return f"{self.event}: phase={self.phase} stage={self.stage}"


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Prep application materials")
    parser.add_argument("company")
    parser.add_argument("title")
    parser.add_argument("url")
    parser.add_argument("job_id")
    parser.add_argument("--phase", choices=["a", "b", "all"], default="all")
    args = parser.parse_args()

    # The phase now running decides where an unexpected error resets the job
    # (#1142). In --phase=all it becomes "b" once Phase A has returned.
    # "all_b" is Phase B under --phase=all: the row is at briefing_ready, the
    # stage an error would reset it to, so recovery leaves it alone (#1141).
    phase = "b" if args.phase == "b" else "a"
    # Recovery runs INSIDE the writeback context: writeback_subprocess marks the
    # run's task ``failed`` as the exception leaves it, and the recovery's run-token
    # guard (#1319) needs this run's task still ``running``. ``load_env`` sits
    # inside it too, so an unreadable .env is recovered and recorded the same way.
    # A 402 in any call holds the waiting preps before this run frees its slot (#1523).
    with writeback_subprocess(DB_PATH) as task_id, on_no_credit(lambda: hold_line_for_credit(DB_PATH)):
        try:
            # Module-load side effect deferred to here so import is safe.
            load_env()
            if args.phase == "a":
                _run_prep_phase_a(args.company, args.title, args.url, args.job_id, task_id=task_id)
            elif args.phase == "b":
                _run_prep_phase_b(args.company, args.title, args.url, args.job_id, task_id=task_id)
            else:
                if _run_prep_phase_a(args.company, args.title, args.url, args.job_id, task_id=task_id):
                    phase = "all_b"
                    _run_prep_phase_b(args.company, args.title, args.url, args.job_id, task_id=task_id)
        except Exception as exc:
            _recover_from_unhandled_exception(args.company, args.title, args.job_id, phase, exc, task_id=task_id)
            raise


def _recover_from_unhandled_exception(
    company: str, title: str, job_id: str, phase: str, exc: Exception, *, task_id: int | None = None
) -> None:
    """Log ``prep_failed`` and reset a job an unexpected error left at
    ``prep_in_progress`` (#1142).

    A Phase B error resets to ``briefing_ready`` with the briefing folder kept,
    so a retry does not re-pay Phase A; a Phase A error resets to ``scored``
    (a research redo: to its starting stage, #1584).
    Both resets are guarded on ``prep_in_progress``, so a job that already moved
    on is left alone. Best-effort: a recovery error is swallowed, and the
    watchdog's stale-prep reset is the backstop."""
    log_event("prep_failed", job_id=job_id, company=company, title=title, error=f"{type(exc).__name__}: {exc}")
    reason = f"exception:{type(exc).__name__}"
    try:
        conn = connect(DB_PATH, timeout=30)
    except Exception:
        return
    try:
        if phase == "all_b":
            # The row is already at briefing_ready. A prep_in_progress row here
            # belongs to a second run that claimed it, so do not reset it (#1141).
            pass
        elif phase == "b":
            reset_prep_to_briefing_ready(conn, job_id, reason=reason, task_id=task_id)
        else:
            reset_prep_to_scored(conn, job_id, reason=reason, task_id=task_id)
    except Exception:
        pass
    finally:
        conn.close()


# ── Prep-failure notice text (#1447) ──
# The research and drafts texts, and the rules for wording them, are in ``prep/failure_words.py``.

_MISSING_FOLDER_BODY = (
    "Its research folder is missing, so the drafts could not start. "
    "Open the job from All jobs and choose Research it to run the research again."
)
_NO_RESEARCH_BODY = (
    "Your drafts could not start because this job has no research to write them from. "
    "You were not charged for the drafts. "
    "Open the job from All jobs and choose Research it to do the research again."
)
_EARLIER_DRAFTS_KEPT = "Your earlier drafts are no longer on the job's page, but findajob kept the files."


def _missing_files_body(*, profile: bool, resume: bool, standing: RedoStanding = "gone") -> str:
    """The notice text when the profile, the master résumé or both are missing. Names only what is.

    ``standing`` is for a failed research redo (#1584); the default gives the text of an ordinary run.
    """
    if profile and resume:
        what = "your profile and your master résumé are missing"
    elif profile:
        what = "your profile is missing"
    else:
        what = "your master résumé is missing"
    stopped = f"The research could not start because {what}."
    add = (
        f"Add {'them' if profile and resume else 'it'} under Your profile and search files, "
        "then open the job from All jobs and choose "
    )
    if standing != "gone":
        return _redo_body(stopped, f"{add}Redo the research.", standing)
    return f"{stopped} {add}Research it."


def _phase_a_failed_body(conn: sqlite3.Connection, job_id: str, reason: str, *, redo: bool) -> str:
    """The notice text for a failed Phase A. A research redo's says only what is true now (#1584)."""
    if redo:
        return _redo_failed_body(reason, failed_redo_standing(conn, job_id))
    return _research_failed_body(reason)


def _handle_prep_subprocess_failure(
    conn: sqlite3.Connection,
    job_id: str,
    company: str,
    title: str,
    outdir: str,
    exc: subprocess.CalledProcessError,
    task_id: int | None = None,
    *,
    redo: bool = False,
) -> None:
    # The 4 must-succeed subprocesses (3× pandoc, 1× find_contacts) raise
    # CalledProcessError when they fail. Without this handler the prep folder
    # would still be partially populated and stage would advance to
    # materials_drafted as if everything succeeded (#495). Sentinel keeps the
    # partial folder for operator inspection rather than rmtree-ing it.
    cmd = exc.cmd[0] if isinstance(exc.cmd, list) and exc.cmd else str(exc.cmd)
    raw_stderr = exc.stderr if exc.stderr else b""
    if isinstance(raw_stderr, bytes):
        stderr_tail = raw_stderr[-2000:].decode("utf-8", errors="replace")
    else:
        stderr_tail = raw_stderr[-2000:]
    sentinel_path = os.path.join(outdir, ".failed_subprocess")
    try:
        with open(sentinel_path, "w") as f:
            f.write(
                f"ts: {datetime.now(UTC).isoformat()}\n"
                f"cmd: {cmd}\n"
                f"returncode: {exc.returncode}\n"
                f"stderr_tail:\n{stderr_tail}\n"
            )
    except OSError:
        pass  # outdir may not exist yet; sentinel is best-effort
    log_event(
        "prep_subprocess_failed",
        company=company,
        title=title,
        job_id=job_id,
        cmd=cmd,
        returncode=exc.returncode,
    )
    if not reset_prep_to_scored(conn, job_id, reason=f"subprocess_failed:{os.path.basename(cmd)}", task_id=task_id):
        return  # the job moved on (a reject, or a newer run's claim): no "research it again" text (#1447)
    ntfy_send(
        f"Prep failed: {company} — {title}",
        _phase_a_failed_body(conn, job_id, "subprocess_failed", redo=redo),
        kind="prep_failure",
    )


def _handle_prep_runtime_failure(
    conn: sqlite3.Connection,
    job_id: str,
    company: str,
    title: str,
    outdir: str,
    reason: str,
    task_id: int | None = None,
    *,
    redo: bool = False,
) -> None:
    """Roll Phase A back to ``scored`` after a non-subprocess runtime failure.

    Covers the spend-ceiling breach (``LLMSpendCeilingExceeded``) and the
    fail-closed DB-error path from the ceiling gate (#956) — failure classes
    the original handler (``CalledProcessError`` only) let fall through
    uncaught, stranding the job in ``prep_in_progress`` until the 60-min
    watchdog with no notification.

    The reset is guarded on stage='prep_in_progress' (``reset_prep_to_scored``).
    If it's a no-op because the job already advanced — e.g. an OperationalError
    surfacing from a write AFTER stage was committed to ``briefing_ready`` —
    this is a post-success hiccup, not a prep failure: skip the sentinel/event/
    ntfy so a succeeded prep isn't mislabeled as failed. If the reset call
    itself errors (genuinely unavailable DB), still alert — the watchdog
    remains the backstop.

    ``redo``: the run is a research redo, which goes back to its starting stage (#1584).
    """
    try:
        did_reset = reset_prep_to_scored(conn, job_id, reason=reason, task_id=task_id)
    except Exception as e:  # noqa: BLE001 — recovery is best-effort; watchdog backstops
        log_event("prep_reset_failed", job_id=job_id, reason=reason, error=f"{type(e).__name__}: {e}")
        did_reset = True  # the reset itself errored mid-failure — alert the operator
        if redo:
            # The notice reads the job's row: a half-done reset must not look like a finished one.
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
    if not did_reset:
        return  # stage already advanced — a post-success hiccup, not a prep failure
    sentinel_path = os.path.join(outdir, ".failed_prep")
    try:
        with open(sentinel_path, "w") as f:
            f.write(f"ts: {datetime.now(UTC).isoformat()}\nreason: {reason}\n")
    except OSError:
        pass  # outdir may not exist yet; sentinel is best-effort
    log_event("prep_runtime_failed", company=company, title=title, job_id=job_id, reason=reason)
    ntfy_send(
        f"Prep failed: {company} — {title}",
        _phase_a_failed_body(conn, job_id, reason, redo=redo),
        kind="prep_failure",
    )


def _handle_prep_pause(
    conn: sqlite3.Connection,
    job_id: str,
    exc: FreeModelsPaused,
    *,
    phase: str,
    company: str,
    title: str,
    expected_stage: str | None = None,
    task_id: int | None = None,
) -> None:
    """Reset a prep the free-model limit stopped (#1355). Not a failure.

    Phase A goes back to ``scored`` (a research redo: to its starting stage, #1584),
    Phase B to ``briefing_ready`` with the briefing kept, through the same guarded resets a failure uses. Unlike a
    failure it writes no ``.failed_prep`` sentinel, logs no ``prep_failed`` event and
    sends no ``prep_failure`` notice (the guarded reset logs ``prep_failed_reset`` with a
    ``free_mode_`` reason); it logs ``prep_paused`` and sends one
    ``prep_paused`` notice with the user's sentence. If the guarded reset did
    nothing (the row moved on: an operator reject, a watchdog reset, a newer
    run), nothing is logged or sent. The caller then exits with
    ``PAUSED_EXIT_CODE`` so the run's task is recorded ``paused``.
    """
    reason = f"free_mode_{exc.reason}"
    try:
        if phase == "b":
            did_reset = _handle_phase_b_failure(
                conn, job_id, company, title, reason, expected_stage=expected_stage, task_id=task_id, notify=False
            )
        else:
            did_reset = reset_prep_to_scored(conn, job_id, reason=reason, task_id=task_id)
    except Exception as e:  # noqa: BLE001 — recovery is best-effort; watchdog backstops
        log_event("prep_reset_failed", job_id=job_id, reason=reason, error=f"{type(e).__name__}: {e}")
        return
    if not did_reset:
        return
    log_event("prep_paused", company=company, title=title, job_id=job_id, phase=phase, reason=exc.reason)
    ntfy_send(
        f"Prep paused: {company} — {title}",
        free_mode.message_for(exc),
        kind="prep_paused",
    )


def _run_prep() -> None:
    """Legacy wrapper: run Phase A then Phase B in sequence (--phase=all default)."""
    company, title, url, job_id = positional_argv()[:4]
    if _run_prep_phase_a(company, title, url, job_id):
        _run_prep_phase_b(company, title, url, job_id)


@dataclass(frozen=True)
class CompanyResearch:
    """What :func:`research_company` returns.

    ``text`` is the whole document: the briefing with the fit analysis placed before its
    recommendation. ``briefing`` is the company part alone, so a caller can tell a document that
    holds only a fit analysis. A score is ``None`` when the fit analysis did not give one.
    """

    text: str
    briefing: str
    fit_score: float | None
    probability_score: float | None


MIN_RESEARCH_CHARS = 500
"""A briefing shorter than this is a failed answer to a caller of :func:`research_company` that keeps partial ones."""

_CALL_STOPS = (FreeModelsPaused, LLMSpendCeilingExceeded, sqlite3.OperationalError)
"""What a model call raises instead of giving an empty answer."""


def research_company(
    conn: sqlite3.Connection,
    job_id: str,
    company: str,
    title: str,
    *,
    jd_text: str,
    profile_text: str,
    master_text: str,
    approved_briefing: str = "",
    keep_partial: bool = False,
) -> CompanyResearch:
    """company_researcher → briefing_writer → fit_analyst, merged into one briefing text (#1585).

    Reads and writes no job file and no job row. ``conn`` is only handed to :func:`run_role`,
    which writes the ``cost_log`` rows. With ``approved_briefing`` (an outreach job's approved
    research) only the fit analyst runs.

    An incomplete result is returned, not refused: the caller decides what it accepts. Phase A
    refuses a missing recommendation or fit analysis. ``keep_partial`` is for a caller that keeps
    such a briefing. A second answer of the writer then replaces a first one that lacked only its
    recommendation when it has one or is at least as long, and the run stops with ``text`` and
    ``briefing`` both ``""`` when there is nothing to work from: before the writer when the first
    answer is empty, and before the fit analyst when the briefing is under :data:`MIN_RESEARCH_CHARS`.

    ``FreeModelsPaused``, ``LLMSpendCeilingExceeded`` and ``sqlite3.OperationalError`` from a
    call pass through. With ``keep_partial`` they do not once there is a briefing of that length:
    it is paid for, so it is returned without the rest, and the caller's own next call stops too
    if the same limit applies to it. Any other failed call gives an empty answer, as :func:`run_role` does.
    """
    rec_re = RECOMMENDATION_HEADING_RE
    nothing = CompanyResearch(text="", briefing="", fit_score=None, probability_score=None)

    def keep_after(exc: Exception, text: str, role: str) -> bool:
        """Whether ``text``, already paid for, is kept although ``exc`` stopped a later call."""
        if not keep_partial or len(text) < MIN_RESEARCH_CHARS:
            return False
        log_event("company_research_cut_short", job_id=job_id, company=company, role=role, reason=type(exc).__name__)
        return True

    briefing = approved_briefing

    if not briefing:
        # ── Shared cached_prefix string for Opus stages ──
        # Stable content shared across briefing_writer, resume_tailor, cover_letter_writer,
        # and recruiter_critic. Placed as cache_control-marked blocks so Anthropic can
        # serve a prompt-cache hit on the second+ call within a batch prep session.
        # Cross-role caching within a single prep run is deferred to #478.
        shared_candidate_jd = (
            f"CANDIDATE PROFILE:\n{profile_text}\n\n"
            f"MASTER RESUME:\n{master_text}\n\n"
            f"Company: {company}\nTitle: {title}\n\n"
            f"JD:\n{jd_text}\n\n"
            f"---\n\n"
        )
        brief_prompt = f"Research {company} thoroughly.\nJob title: {title}\nJD:\n{jd_text}"
        # Stage 1 — company_researcher (Perplexity, no caching)
        raw_briefing = run_role("company_researcher", brief_prompt, conn=conn, job_id=job_id)
        if keep_partial and not raw_briefing:
            log_event("company_research_empty", job_id=job_id, company=company, role="company_researcher")
            return nothing

        # Pass raw research through briefing_writer with candidate context for stories.
        # Stage 2 — briefing_writer (Opus, cached_prefix=shared_candidate_jd)
        briefing_tail = (
            f"Format the following company research into a structured briefing 1-pager "
            f"for {company}. Job: {title}.\n\n"
            f"RAW RESEARCH:\n{raw_briefing}"
        )
        briefing = run_role(
            "briefing_writer",
            briefing_tail,
            cached_prefix=shared_candidate_jd,
            pin_provider="anthropic",
            conn=conn,
            job_id=job_id,
        )

        # ── Validate: briefing must end with an Overall Recommendation section ──
        # The role prompt requires this verdict heading; model sometimes drops it.
        # Retry once; if still missing, the caller decides (Phase A fails prep cleanly).
        if not briefing or not rec_re.search(briefing):
            log_event("briefing_missing_recommendation", job_id=job_id, company=company, retry=1)
            first_briefing = briefing
            try:
                briefing = run_role(
                    "briefing_writer",
                    briefing_tail,
                    cached_prefix=shared_candidate_jd,
                    pin_provider="anthropic",
                    conn=conn,
                    job_id=job_id,
                )
            except _CALL_STOPS as exc:
                if not keep_after(exc, first_briefing, "briefing_writer"):
                    raise
                briefing = first_briefing
            worse = not rec_re.search(briefing) or len(briefing) < MIN_RESEARCH_CHARS
            if keep_partial and worse and len(briefing) < len(first_briefing):
                briefing = first_briefing
        if keep_partial and len(briefing) < MIN_RESEARCH_CHARS:
            log_event(
                "company_research_empty",
                job_id=job_id,
                company=company,
                role="briefing_writer",
                chars=len(briefing),
            )
            return nothing

    # Fit analysis: multi-dimensional assessment appended to briefing
    # Stage 3 — fit_analyst (Perplexity, no caching)
    fit_prompt = (
        f"Analyze the fit between this candidate and this role.\n\n"
        f"CANDIDATE PROFILE:\n{profile_text}\n\n"
        f"MASTER RESUME:\n{master_text}\n\n"
        f"Company: {company}\nTitle: {title}\n\n"
        f"JD:\n{jd_text}\n\n"
        f"COMPANY BRIEFING:\n{briefing}"
    )
    fit_analysis = ""
    try:
        fit_analysis = run_role("fit_analyst", fit_prompt, conn=conn, job_id=job_id)

        # Retry once when fit_analysis is empty or structurally incomplete.
        if not _fit_analysis_is_complete(fit_analysis):
            log_event("fit_analyst_retry", job_id=job_id, company=company, title=title, retry=1)
            fit_analysis = run_role("fit_analyst", fit_prompt, conn=conn, job_id=job_id)
    except _CALL_STOPS as exc:
        if not keep_after(exc, briefing, "fit_analyst"):
            raise

    # Combine briefing and fit analysis into one document.
    # The briefing ends with an Overall Recommendation verdict; fit analysis
    # contains the Matrix/Probability/Strengths/Gaps detail that should sit
    # BEFORE the verdict so the doc reads detail → synthesis → recommendation.
    fit_score_avg = None
    prob_score_avg = None
    full_briefing = briefing
    if fit_analysis:
        rec_match = rec_re.search(briefing)
        if approved_briefing:
            # The approved text is fixed, so a missing recommendation would stop every try
            # after paying for the fit analysis again. The job's copy says so instead (#1582).
            briefing_pre, briefing_rec = split_recommendation(briefing)
            if briefing_rec == NO_RECOMMENDATION:
                log_event("speculative_briefing_no_recommendation", job_id=job_id, company=company)
            full_briefing = f"{briefing_pre}\n\n---\n\n# Fit Analysis\n\n{fit_analysis}\n\n---\n\n{briefing_rec}"
        elif rec_match:
            briefing_pre = briefing[: rec_match.start()].rstrip()
            briefing_rec = briefing[rec_match.start() :]
            full_briefing = f"{briefing_pre}\n\n---\n\n# Fit Analysis\n\n{fit_analysis}\n\n---\n\n{briefing_rec}"
        else:
            full_briefing = f"{briefing}\n\n---\n\n# Fit Analysis\n\n{fit_analysis}"
        # Parse scores from fit analysis for DB storage
        # All scores are 0-100%. Fit Matrix section has 6 dimensions, Probability has 3.
        try:
            # Split on Probability Assessment heading to separate the two sections
            parts = re.split(r"##\s*🎯\s*Probability Assessment", fit_analysis, maxsplit=1)
            fit_section = parts[0] if parts else fit_analysis
            prob_section = parts[1] if len(parts) > 1 else ""
            fit_scores = [int(m.group(1)) for m in re.finditer(r":\s*(\d{1,3})%", fit_section)]
            prob_scores = [int(m.group(1)) for m in re.finditer(r":\s*(\d{1,3})%", prob_section)]
            if fit_scores:
                fit_score_avg = round(sum(fit_scores) / len(fit_scores), 1)
            if prob_scores:
                prob_score_avg = round(sum(prob_scores) / len(prob_scores), 1)
            log_event(
                "fit_analysis",
                company=company,
                title=title,
                fit_score=fit_score_avg,
                probability_score=prob_score_avg,
                fit_scores=fit_scores,
                prob_scores=prob_scores,
            )
        except Exception:
            pass

    return CompanyResearch(
        text=full_briefing, briefing=briefing, fit_score=fit_score_avg, probability_score=prob_score_avg
    )


def _research_for_drafts(stored: str | None, *, synthetic: bool) -> ResearchState:
    """:func:`research_state`, where a blank briefing of an outreach job is ``missing`` (#1625).

    The folder of an outreach job also holds a copy of its approved research, so ``research_state``
    answers ``unknown`` for a blank briefing there. Phase A then writes the
    briefing from the approved research in the speculative folder and pays for the fit analysis only,
    or does the whole research when that is gone too.
    """
    state = research_state(stored, os.path.join(BASE, "companies"))
    if state != "unknown" or not synthetic or not stored:
        return state
    try:
        briefing = find_briefing(stored)
        if briefing is not None and not briefing.read_text(encoding="utf-8").strip():
            return "missing"
    except (OSError, ValueError):  # ValueError: not UTF-8 text
        pass
    return state


def _run_prep_phase_a(company: str, title: str, url: str, job_id: str, *, task_id: int | None = None) -> bool:
    """Phase A: company_researcher → briefing_writer → fit_analyst.

    Writes briefing.md + briefing.docx to the prep folder, stores fit_score
    and probability_score in the DB, and transitions stage to ``briefing_ready``.
    On any failure, resets stage to ``scored`` (a research redo: to its starting stage).

    A research redo (:func:`findajob.actions.research_redo_origin`, #1584) researches although the job's
    folder holds a briefing. The job points at the old folder until the final write, which is also what
    keeps the clean-up below away from it. On a failure the job returns to its starting stage.

    Returns True when the job ends at ``briefing_ready`` (a new briefing, or a
    resumed one), False when materials were already drafted and nothing ran (a
    duplicate skip). ``--phase=all`` runs Phase B only on True.

    A handled failure (no usable JD, missing candidate files, failed validation)
    resets the job, sends one notice, and raises ``SystemExit(1)``,
    so the run's task is recorded ``failed`` and ``--phase=all`` does not run
    Phase B to send a second missing-folder notice (#1142, #1343).

    Raises :class:`PrepNotApplied` (exit 3) when the row is not at
    ``prep_in_progress`` or when the guarded final write matched no row because
    the job moved mid-run or a newer run owns it (#1141, #1319).
    """
    rec_re = RECOMMENDATION_HEADING_RE

    # Guard: skip if prep already completed for this job
    conn_check = connect(DB_PATH, timeout=30)
    conn_check.row_factory = sqlite3.Row
    existing = conn_check.execute(
        "SELECT prep_folder_path, stage, synthetic FROM jobs WHERE id=?", (job_id,)
    ).fetchone()
    redo = research_redo_origin(conn_check, job_id) is not None
    conn_check.close()
    if existing and existing["prep_folder_path"] and existing["stage"] == "materials_drafted":
        log_event("prep_skipped_duplicate", company=company, title=title, job_id=job_id)
        print(f"PREP_SKIPPED: materials already drafted for {job_id}")
        return False

    # Claimed rows only (#1141): every launch path claims the row to
    # prep_in_progress first, and the final write below is guarded on that
    # stage. A row in any other stage would pay for every role and then have
    # its result discarded, so refuse before spending anything.
    if not existing or existing["stage"] != "prep_in_progress":
        log_event(
            "prep_not_claimed",
            company=company,
            title=title,
            job_id=job_id,
            phase="a",
            stage=existing["stage"] if existing else None,
        )
        print(f"PREP_SKIPPED: job {job_id} is not at prep_in_progress")
        raise PrepNotApplied("prep_not_claimed", phase="a", stage=existing["stage"] if existing else None)

    # Resume, don't re-run (#1222): when the tracked folder already holds a
    # briefing, Phase A's work is on disk. Launch paths that keep the folder —
    # reactivate-and-prep of a job waitlisted after its briefing, a manual CLI
    # run — land here. Runs before the quarantine and the new folder, so
    # nothing is created, moved or billed. A full Redo clears the path first, and
    # a research redo is marked on its claim (#1584), so a requested fresh
    # briefing still runs Phase A.
    # An empty briefing is no resume point: the research runs (#1625).
    if (
        not redo
        and existing
        and existing["stage"] == "prep_in_progress"
        and _research_for_drafts(existing["prep_folder_path"], synthetic=bool(existing["synthetic"])) != "missing"
    ):
        resume_conn = connect(DB_PATH, timeout=30)
        try:
            resumed = resurface_briefing(resume_conn, job_id, from_stage="prep_in_progress", task_id=task_id)
        finally:
            resume_conn.close()
        if resumed:
            resumed_folder = resolve_prep_folder(existing["prep_folder_path"], os.path.join(BASE, "companies"))
            ntfy_send(
                f"Briefing ready: {company} — {title}",
                resumed_folder,
                kind="prep_briefing_ready",
            )
            print(f"PREP_PHASE_A_RESUMED:{resumed_folder}")
            return True

    companies_dir = f"{BASE}/companies"
    folder_prefix = prep_folder_prefix(company, title)

    # Quarantine any prior prep folders for this {company, title} that aren't
    # tracked by the DB — Regenerate and prep races otherwise leave orphans (#174).
    # Not while another job whose folder would match is in prep: its folder isn't tracked yet.
    cleanup_conn = connect(DB_PATH, timeout=30)
    try:
        if not another_prep_shares_prefix(cleanup_conn, job_id, folder_prefix):
            quarantine_stale_prep_folders(cleanup_conn, companies_dir, folder_prefix, current_folder_name="")
    finally:
        cleanup_conn.close()

    outdir, started = create_prep_folder(companies_dir, folder_prefix, datetime.now())

    # Build per-file output paths using the candidate's file prefix (from profile.md).
    # Pattern: {Prefix} Resume - {Company} - {Title} - {YYYYMMDD-HHMMSS}.{ext}
    file_prefix = read_file_prefix()
    timestamp_fn = f"{started:%Y%m%d-%H%M%S}"
    fn = build_prep_filenames(company, title, timestamp_fn, file_prefix)
    out = {k: os.path.join(outdir, v) for k, v in fn.items()}

    log_event("prep_started", company=company, title=title, job_id=job_id, file_prefix=file_prefix)

    # ── Step 1: Load JD from DB (already fetched during triage) ──
    # Never fetch the URL here — the JD was stored at ingest, and a fetch at prep
    # time would follow whatever the stored URL says.
    conn = connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT raw_jd_text, stage, synthetic, speculative_briefing_folder FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        jd_text = (row["raw_jd_text"] or "").strip() if row else ""
        is_synthetic = bool(row["synthetic"]) if row and "synthetic" in row.keys() else False
        speculative_briefing_folder = (
            row["speculative_briefing_folder"] if row and "speculative_briefing_folder" in row.keys() else None
        )

        if not is_synthetic and posting_missing(jd_text):
            log_event(
                "prep_jd_unavailable", phase="a", company=company, title=title, job_id=job_id, jd_chars=len(jd_text)
            )
            shutil.rmtree(outdir, ignore_errors=True)
            if reset_prep_to_scored(conn, job_id, reason="jd_unavailable", task_id=task_id):  # moved on: no notice
                ntfy_send(
                    f"Prep failed: {company} — {title}",
                    _phase_a_failed_body(conn, job_id, "jd_unavailable", redo=redo),
                    kind="prep_failure",
                )
            raise SystemExit(1)

        with open(out["jd_txt"], "w") as f:
            f.write(jd_text)

        # ── Load profile and master resume — injected directly, never via RAG ──
        missing_files = []
        profile_missing = resume_missing = False
        try:
            with open(PROFILE_PATH) as f:
                profile_text = f.read()
        except FileNotFoundError:
            missing_files.append(f"profile.md ({PROFILE_PATH})")
            profile_missing = True
            profile_text = ""

        try:
            with open(MASTER_RESUME_PATH) as f:
                master_text = f.read()
        except FileNotFoundError:
            missing_files.append(f"master_resume.md ({MASTER_RESUME_PATH})")
            resume_missing = True
            master_text = ""

        if missing_files:
            log_event("prep_missing_candidate_files", job_id=job_id, company=company, missing="; ".join(missing_files))
            shutil.rmtree(outdir, ignore_errors=True)
            if reset_prep_to_scored(
                conn, job_id, reason="missing_candidate_files", task_id=task_id
            ):  # moved on: no notice
                ntfy_send(
                    f"Prep failed: {company} — {title}",
                    _missing_files_body(
                        profile=profile_missing,
                        resume=resume_missing,
                        standing=failed_redo_standing(conn, job_id) if redo else "gone",
                    ),
                    kind="prep_failure",
                )
            raise SystemExit(1)

        # ── Per-prep cost projection (#713) ──
        # Whole-prep projection at Phase A start. Best-effort: a projection
        # failure never blocks the prep — the operator wanted early warning,
        # not a gate. ``prep_cost_projection_high`` fires only when both
        # values are populated and projection exceeds 1.5x recent median.
        try:
            projection = compute_projection(conn, models=fetch_models())
            log_event(
                "prep_cost_projection",
                job_id=job_id,
                company=company,
                title=title,
                projected_cost_usd=projection.projected_usd,
                n_roles=projection.n_roles,
                n_roles_with_history=projection.n_roles_with_history,
                n_roles_without_history_for_model=projection.n_roles_without_history_for_model,
                expensive_role=projection.expensive_role,
                recent_median_usd=projection.recent_median_usd,
                n_history_preps=projection.n_history_preps,
                ceiling_usd=projection.ceiling_usd,
            )
            if (
                projection.projected_usd is not None
                and projection.ceiling_usd is not None
                and projection.projected_usd > projection.ceiling_usd
            ):
                log_event(
                    "prep_cost_projection_high",
                    job_id=job_id,
                    company=company,
                    title=title,
                    projected_cost_usd=projection.projected_usd,
                    ceiling_usd=projection.ceiling_usd,
                    expensive_role=projection.expensive_role,
                )
        except Exception as e:  # noqa: BLE001 — projection is best-effort
            log_event("prep_cost_projection_failed", job_id=job_id, error=f"{type(e).__name__}: {e}")

        # Logged only; the shared cached prefix itself is built in research_company().
        voice_samples = load_voice_samples()
        log_event("voice_samples_loaded", caller="prep_shared_prefix", chars=len(voice_samples))

        # ── Step 2: Company briefing FIRST — gives all downstream steps rich context ──
        # For synthetic rows (#131 speculative), the deep-research briefing was
        # already generated at submission time and approved by the operator on the
        # review page. Reuse it instead of regenerating via briefing_writer (#320 —
        # spec drift fix). Falls back to the regular briefing_writer flow if the
        # column is unset, the folder is missing, or briefing.md is empty/absent.
        briefing = ""
        reused_briefing = False
        if is_synthetic and speculative_briefing_folder:
            # The folder may have been tidied into companies/.stale/ (or lost);
            # bring it back, or rebuild it from the stored research, before
            # paying for new research (#1483). A recovery failure never fails prep.
            restore_result = ""
            try:
                restore_result = restore_speculative_folder(
                    conn, os.path.join(BASE, "companies"), speculative_briefing_folder
                )
            except Exception as e:  # noqa: BLE001 — recovery is best-effort; fall back to fresh research
                log_event(
                    "speculative_folder_restore_failed",
                    job_id=job_id,
                    folder=speculative_briefing_folder,
                    error=f"{type(e).__name__}: {e}",
                )
            spec_briefing_path = os.path.join(BASE, "companies", speculative_briefing_folder, "briefing.md")
            if restore_result == "invalid_name":
                # Not a safe folder name: never build a path from it. Pay for fresh research.
                log_event(
                    "speculative_briefing_missing",
                    job_id=job_id,
                    company=company,
                    folder=speculative_briefing_folder,
                    reason="invalid_name",
                )
            else:
                try:
                    with open(spec_briefing_path) as f:
                        briefing = f.read().strip()
                    if briefing:
                        reused_briefing = True
                        log_event(
                            "speculative_briefing_reused",
                            job_id=job_id,
                            company=company,
                            folder=speculative_briefing_folder,
                            chars=len(briefing),
                        )
                        # Copy into the prep folder so the materials view surfaces the
                        # raw deep-research briefing as a distinct artifact alongside
                        # the prep-time merged briefing+fit_analysis. Bare filename
                        # `briefing.md` is classified as "Briefing (speculative)" by
                        # findajob.web.routes.materials._classify_file (#485).
                        try:
                            shutil.copy2(spec_briefing_path, os.path.join(outdir, "briefing.md"))
                        except OSError as e:
                            # Copy failure is non-fatal — the merged briefing still gets
                            # written and the spec briefing remains in its origin folder.
                            log_event(
                                "speculative_briefing_copy_failed",
                                job_id=job_id,
                                company=company,
                                error=f"{type(e).__name__}: {e}",
                            )
                except OSError:
                    log_event(
                        "speculative_briefing_missing",
                        job_id=job_id,
                        company=company,
                        folder=speculative_briefing_folder,
                        expected_path=spec_briefing_path,
                    )
                    briefing = ""

        # Empty for a real row, OR a synthetic one whose speculative briefing is missing: then the
        # whole research runs. With the approved briefing, only the fit analysis does.
        research = research_company(
            conn,
            job_id,
            company,
            title,
            jd_text=jd_text,
            profile_text=profile_text,
            master_text=master_text,
            approved_briefing=briefing,
        )
        fit_score_avg = research.fit_score
        prob_score_avg = research.probability_score

        with open(out["briefing_md"], "w") as f:
            f.write(research.text)
        render_md_to_docx(out["briefing_md"], out["briefing_docx"], has_yaml_frontmatter=True)
        _add_briefing_spacing(out["briefing_docx"])

        # ── Phase A validation ──
        # A briefing written in this run must end with an Overall Recommendation verdict.
        try:
            with open(out["briefing_md"]) as f:
                briefing_check = f.read()
        except OSError:
            briefing_check = ""
        validation_failures = []
        if not reused_briefing and not rec_re.search(briefing_check):
            validation_failures.append("briefing: missing Overall Recommendation")
        if fit_score_avg is None or prob_score_avg is None:
            validation_failures.append(
                f"briefing: missing fit analysis (fit_score={fit_score_avg}, prob_score={prob_score_avg})"
            )
        if validation_failures:
            log_event(
                "prep_validation_failed",
                company=company,
                title=title,
                failures="; ".join(validation_failures),
            )
            shutil.rmtree(outdir, ignore_errors=True)
            if reset_prep_to_scored(conn, job_id, reason="validation_failed", task_id=task_id):  # moved on: no notice
                ntfy_send(
                    f"Prep failed: {company} — {title}",
                    _phase_a_failed_body(conn, job_id, "validation_failed", redo=redo),
                    kind="prep_failure",
                )
            raise SystemExit(1)

        # ── Phase A DB write: transition to briefing_ready with scores ──
        now = datetime.now(UTC).isoformat()
        old_stage = row["stage"] if row else "unknown"
        # Guarded on prep_in_progress (#1141): an operator reject or waitlist,
        # or a watchdog reset, may have moved the row while the roles ran.
        # Also guarded on the run token (#1319), in the same statement: a newer
        # run's claim, or a reaped run's failed task, refuses the write.
        guard, guard_params = prep_run_guard(task_id, require_running=True)
        cur = conn.execute(
            """
            UPDATE jobs SET stage='briefing_ready', stage_updated=?, prep_folder_path=?,
                   fit_score=?, probability_score=?, updated_at=?
            WHERE id=? AND stage='prep_in_progress'
            """
            + guard,
            (now, outdir, fit_score_avg, prob_score_avg, now, job_id, *guard_params),
        )
        conn.commit()
        if cur.rowcount == 0:
            stage_now = _log_result_discarded(conn, job_id, company, title, "a", outdir)
            conn.close()
            raise PrepNotApplied("prep_result_discarded", phase="a", stage=stage_now)
        write_audit(conn, job_id, "stage", old_stage, "briefing_ready")

        log_event("prep_phase_a_complete", company=company, title=title, folder=outdir)
        ntfy_send(
            f"Briefing ready: {company} — {title}",
            outdir,
            kind="prep_briefing_ready",
        )

        conn.close()
        print(f"PREP_PHASE_A_COMPLETE:{outdir}")
        return True

    except FreeModelsPaused as exc:
        # #1355: the free-model limit stopped Phase A. Not a failure: reset to
        # scored, record nothing as failed, exit with the paused code.
        _handle_prep_pause(conn, job_id, exc, phase="a", company=company, title=title, task_id=task_id)
        raise SystemExit(PAUSED_EXIT_CODE) from exc
    except LLMSpendCeilingExceeded as exc:
        # #956: a spend-ceiling breach mid-prep is routine (operator-configured
        # affordability gate), not exotic. run_role re-raises it (it is
        # deliberately NOT an OpenRouterError). Reset + notify immediately
        # instead of stranding the job in prep_in_progress for the watchdog.
        _handle_prep_runtime_failure(
            conn, job_id, company, title, outdir, reason="spend_ceiling", task_id=task_id, redo=redo
        )
        raise SystemExit(1) from exc
    except sqlite3.OperationalError as exc:
        # #956: the ceiling gate is fail-closed — a missing/half-initialized
        # pipeline.db propagates a raw OperationalError through complete().
        # Recover the same way rather than crash uncaught.
        _handle_prep_runtime_failure(
            conn, job_id, company, title, outdir, reason="db_error", task_id=task_id, redo=redo
        )
        raise SystemExit(1) from exc
    except subprocess.CalledProcessError as exc:
        _handle_prep_subprocess_failure(conn, job_id, company, title, outdir, exc, task_id=task_id, redo=redo)
        raise SystemExit(1) from exc


def _run_prep_phase_b(company: str, title: str, url: str, job_id: str, *, task_id: int | None = None) -> None:
    """Phase B: resume_tailor → resume_change_reviewer → cover_letter_writer →
    recruiter_critic → find_contacts.

    Re-reads briefing from disk and JD/scores from DB on entry (no in-memory
    handoff). On subprocess failure, resets stage to ``briefing_ready`` (NOT
    ``scored``) so the operator can retry without re-paying Phase A.
    """
    # ── Re-read state from DB ──
    conn = connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    entry_stage: str | None = None
    try:
        row = conn.execute(
            "SELECT raw_jd_text, stage, synthetic, prep_folder_path, fit_score, probability_score, "
            "speculative_briefing_folder FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        jd_text = (row["raw_jd_text"] or "").strip() if row else ""
        is_synthetic = bool(row["synthetic"]) if row and "synthetic" in row.keys() else False
        mode_marker = "<<SPECULATIVE_MODE>>\n\n" if is_synthetic else ""
        # The stored path can carry a stale base prefix after a restore across
        # layouts (#1388); write into the folder where it really is.
        outdir = resolve_prep_folder(row["prep_folder_path"], os.path.join(BASE, "companies")) if row else ""
        outdir = outdir or ""

        # #1141: --phase=b runs on a row claimed to prep_in_progress; --phase=all
        # runs on the briefing_ready row Phase A just wrote. The final write is
        # guarded on the stage read here, so refuse any other stage before spending.
        entry_stage = row["stage"] if row else None
        if entry_stage not in ("prep_in_progress", "briefing_ready"):
            log_event("prep_not_claimed", company=company, title=title, job_id=job_id, phase="b", stage=entry_stage)
            print(f"PREP_SKIPPED: job {job_id} is at {entry_stage}, not prep_in_progress or briefing_ready")
            conn.close()
            raise PrepNotApplied("prep_not_claimed", phase="b", stage=entry_stage)

        if not outdir or not os.path.isdir(outdir):
            log_event(
                "prep_phase_b_missing_folder",
                job_id=job_id,
                company=company,
                title=title,
                outdir=outdir or "(empty)",
            )
            _handle_phase_b_without_research(
                conn, job_id, company, title, entry_stage, task_id, reason="missing_folder", body=_MISSING_FOLDER_BODY
            )
            raise SystemExit(1)

        # ── Re-read briefing from disk ──
        # The drafts are written from it, so stop before the first paid call without it (#1625).
        # find_briefing handles both {Prefix} Briefing - ... .md (regular) and
        # bare briefing.md (speculative), newest Title-Cased draft first (#1031).
        companies_dir = os.path.join(BASE, "companies")
        research = _research_for_drafts(outdir, synthetic=is_synthetic)
        full_briefing = read_briefing(outdir) if research == "ready" else ""
        if not full_briefing.strip():
            log_event(
                "prep_phase_b_no_briefing",
                job_id=job_id,
                company=company,
                title=title,
                outdir=outdir,
                research=research,
            )
            if research == "missing":
                body = _NO_RESEARCH_BODY
                if folder_contents(outdir, companies_dir) in ("drafts", "sent"):
                    body = f"{body} {_EARLIER_DRAFTS_KEPT}"
                _handle_phase_b_without_research(
                    conn, job_id, company, title, entry_stage, task_id, reason="no_briefing", body=body
                )
            else:  # there may be research that could not be read: keep it, so it is not bought again
                _handle_phase_b_failure(
                    conn,
                    job_id,
                    company,
                    title,
                    "briefing_unreadable",
                    expected_stage=entry_stage,
                    task_id=task_id,
                    body=_drafts_failed_body("subprocess_failed"),
                )
            raise SystemExit(1)

        if not is_synthetic and posting_missing(jd_text):
            log_event(
                "prep_jd_unavailable", phase="b", company=company, title=title, job_id=job_id, jd_chars=len(jd_text)
            )
            _handle_phase_b_failure(
                conn, job_id, company, title, "jd_unavailable", expected_stage=entry_stage, task_id=task_id
            )
            raise SystemExit(1)

        # ── Re-read profile and master resume ──
        try:
            with open(PROFILE_PATH) as f:
                profile_text = f.read()
        except FileNotFoundError:
            profile_text = ""

        try:
            with open(MASTER_RESUME_PATH) as f:
                master_text = f.read()
        except FileNotFoundError:
            master_text = ""

        # #1098: sections marked "not for submitted resumes" never reach
        # resume_tailor or the change reviewer. The cover letter may use them,
        # so they follow the voice samples in its prefix — after the part it
        # shares with the tailor, which keeps that prefix's cache hit.
        kept_master, marked_master = split_marked_sections(master_text)
        if MARKER_RE.search(kept_master):
            log_event("master_resume_marker_unrecognized", company=company, title=title, job_id=job_id)
        marked_section = (
            "MASTER RESUME SECTIONS NOT FOR SUBMITTED RESUMES "
            f"(the cover letter may use these; the resume must not):\n{marked_master}\n\n"
            if marked_master
            else ""
        )

        # ── Re-load voice samples ──
        voice_samples = load_voice_samples()
        log_event("voice_samples_loaded", caller="prep_phase_b", chars=len(voice_samples))
        voice_section = f"VOICE SAMPLES:\n{voice_samples}\n\n" if voice_samples else ""
        shared_candidate_jd = (
            f"CANDIDATE PROFILE:\n{profile_text}\n\n"
            f"MASTER RESUME:\n{kept_master}\n\n"
            f"Company: {company}\nTitle: {title}\n\n"
            f"JD:\n{jd_text}\n\n"
            f"---\n\n"
        )
        shared_with_voice = f"{shared_candidate_jd}{voice_section}{marked_section}---\n\n"

        briefing_context = full_briefing

        # ── Build output paths using a fresh timestamp ──
        file_prefix = read_file_prefix()
        date = datetime.now().strftime("%Y-%m-%d")
        time_str = datetime.now().strftime("%H%M%S")
        timestamp_fn = f"{date.replace('-', '')}-{time_str}"
        fn = build_prep_filenames(company, title, timestamp_fn, file_prefix)
        out = {k: os.path.join(outdir, v) for k, v in fn.items()}

        # ── Stage 4: resume_tailor ──
        # #1495: a résumé still cut off after one retry raises before anything
        # is written, so Phase B fails and the job page offers "Finish my drafts".
        resume_md = run_role(
            "resume_tailor",
            f"COMPANY BRIEFING AND FIT ANALYSIS:\n{briefing_context}",
            cached_prefix=shared_candidate_jd,
            pin_provider="anthropic",
            conn=conn,
            job_id=job_id,
            # 16384 tokens can outrun 300 s; a read timeout is retried at the same timeout,
            # not doubled, so the first attempt gets the longer one (#1495).
            timeout=600,
            retry_truncated=True,
        )
        # Strip [VERIFY: ...] lines that appear before the first # header
        rlines = resume_md.split("\n")
        first_hdr = next((i for i, line in enumerate(rlines) if line.startswith("#")), 0)
        rlines = [line for i, line in enumerate(rlines) if not (i < first_hdr and line.startswith("[VERIFY:"))]
        resume_md = "\n".join(rlines).strip()
        resume_md = _linkify_contact_info(resume_md)
        # Post-check (#1224): rule 6 forbids an Education section the master
        # resume lacks, but a JD that requires a degree can still produce one
        # holding only [MISSING: ...] flags. Remove that; keep any section with text.
        resume_md, education_removed = drop_invented_education(resume_md)
        if education_removed:
            log_event("resume_education_invented_removed", company=company, title=title, job_id=job_id)
        # Post-check (#1098): the briefing can still carry marked text to the tailor.
        marked_hits = find_marked_text(resume_md, marked_master, kept_master) if marked_master else []
        if marked_hits:
            log_event(
                "resume_marked_content",
                severity="HIGH",
                company=company,
                title=title,
                job_id=job_id,
                count=len(marked_hits),
            )
        with open(out["resume_md"], "w") as f:
            f.write(resume_md)

        # Quality check — informational only, never block prep
        try:
            qc = subprocess.run(
                [sys.executable, f"{IMAGE_ROOT}/scripts/diag/validate_resume.py", "--json", out["resume_md"]],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if qc.stdout:
                viols_by_file = json.loads(qc.stdout)
                viols = list(viols_by_file.values())[0] if viols_by_file else []
                log_event(
                    "resume_quality_check",
                    company=company,
                    title=title,
                    violations=len(viols),
                    high=sum(1 for v in viols if v["severity"] == "HIGH"),
                    med=sum(1 for v in viols if v["severity"] == "MED"),
                )
        except Exception:
            pass

        render_md_to_docx(out["resume_md"], out["resume_docx"])

        # ── Stage 5: resume_change_reviewer ──
        # #1099: the reviewer explains a computed diff of the kept master (marked
        # sections would all read as removals) and returns JSON; every passage it
        # quotes is checked here, and unfound ones are marked [UNVERIFIED].
        diff_summary = resume_diff_summary(kept_master, resume_md)
        changes_prompt = (
            f"ORIGINAL MASTER RESUME:\n{kept_master}\n\nTAILORED RESUME:\n{resume_md}\n\n"
            f"LINE DIFF:\n{diff_summary}\n\nTARGET JD:\n{jd_text}"
        )
        raw_changes = run_role("resume_change_reviewer", changes_prompt, conn=conn, job_id=job_id)
        checked = check_change_report(raw_changes, kept_master, resume_md)
        log_event(
            "change_report_checked",
            company=company,
            title=title,
            job_id=job_id,
            claims=checked.claims,
            unsupported=checked.unsupported,
            parse_failed=checked.parse_failed,
        )
        with open(out["changes_md"], "w") as f:
            f.write(checked.markdown)

        # ── Stage 6: cover_letter_writer ──
        today_str = datetime.now().strftime("%B %d, %Y")
        cover_prompt = (
            f"{mode_marker}Date: {today_str}\n\n"
            f"COMPANY BRIEFING AND FIT ANALYSIS:\n{briefing_context}\n\n"
            f"TAILORED RESUME:\n{resume_md}"
        )
        cover_md_text = run_role(
            "cover_letter_writer",
            cover_prompt,
            cached_prefix=shared_with_voice,
            pin_provider="anthropic",
            conn=conn,
            job_id=job_id,
            retry_truncated=True,
        )
        # #1478: one rewrite when the letter uses a sentence shape the prompt bans,
        # naming the sentences. An empty rewrite (a failed call) keeps the first draft.
        voice_hits = find_ai_cadence(cover_md_text)
        if voice_hits:
            log_event(
                "cover_letter_voice_retry",
                company=company,
                title=title,
                job_id=job_id,
                hits=len(voice_hits),
                kinds=sorted({h.kind for h in voice_hits}),
            )
            # A rewrite still cut off (#1495) or empty keeps the first draft.
            try:
                rewrite = run_role(
                    "cover_letter_writer",
                    f"{cover_prompt}\n\n{revision_note(voice_hits)}",
                    cached_prefix=shared_with_voice,
                    pin_provider="anthropic",
                    conn=conn,
                    job_id=job_id,
                    retry_truncated=True,
                )
            except RoleOutputIncomplete:
                rewrite = ""
            # Keep the rewrite only when it is a letter (it starts with the "# " heading)
            # and is no worse than the first draft; otherwise keep the first draft.
            rewrite_hits = find_ai_cadence(rewrite) if rewrite else []
            if rewrite.lstrip().startswith("# ") and len(rewrite_hits) <= len(voice_hits):
                cover_md_text, voice_hits = rewrite, rewrite_hits
            else:
                log_event("cover_letter_voice_rewrite_kept_first", company=company, title=title, job_id=job_id)
        # Strip horizontal rules — LLM inserts "---" between header and body.
        cover_md_text = re.sub(r"\n---\n", "\n\n", cover_md_text)
        with open(out["cover_md"], "w") as f:
            f.write(cover_md_text)
        if voice_hits:
            # The job page points the user at the sentences that remain.
            write_flag(Path(out["cover_md"]), voice_hits)
            log_event(
                "cover_letter_voice_flagged",
                company=company,
                title=title,
                job_id=job_id,
                lines=len(flagged_sentences(voice_hits)),
            )
        render_md_to_docx(out["cover_md"], out["cover_docx"])
        _add_cover_letter_spacing(out["cover_docx"])

        # ── Stage 7: recruiter_critic ──
        # #1495: a critique still cut off is left out; prep carries on without it.
        critic_prompt = (
            f"Company: {company}\nTitle: {title}\n\nTAILORED RESUME:\n{resume_md}\n\nCOVER LETTER:\n{cover_md_text}"
        )
        try:
            critique_md = run_role(
                "recruiter_critic",
                critic_prompt,
                cached_prefix=f"JD:\n{jd_text}\n\n---\n\n",
                pin_provider="anthropic",
                conn=conn,
                job_id=job_id,
                retry_truncated=True,
            )
        except RoleOutputIncomplete:
            critique_md = ""
        if critique_md:
            with open(out["critique_md"], "w") as f:
                f.write(critique_md)

        # ── Step 5: Network outreach ──
        try:
            subprocess.run(
                [
                    sys.executable,
                    f"{IMAGE_ROOT}/scripts/find_contacts.py",
                    company,
                    jd_text,
                    outdir,
                    file_prefix,
                    timestamp_fn,
                    "1" if is_synthetic else "0",
                    job_id,
                ],
                check=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError as contacts_exc:
            # Exit code 4 is the contacts step's report of a free-model pause
            # (#1355). Matched here, on this one command: the same number from
            # pandoc is an I/O error and stays a failure.
            if contacts_exc.returncode != PAUSED_EXIT_CODE:
                raise
            pause = free_mode.active_pause()
            # The child names its reason on stderr (``no_credit`` has no pause file); an older
            # child or a bare exit 4 falls back to what the pause file shows.
            reason = pause_reason_from_stderr(contacts_exc.stderr) or ("daily_cap" if pause else "busy")
            raise FreeModelsPaused(
                reason=reason,
                role="outreach_drafter",
                resume_at=pause.resume_at if pause and reason == "daily_cap" else None,
            ) from contacts_exc

        # ── Step 6: Review checklist ──
        fix_block = ""
        if marked_hits:
            hit_lines = "".join(f"      - {hit[:120]}\n" for hit in marked_hits)
            fix_block = (
                "    ## Fix before sending\n"
                "    - [ ] The resume contains text from a master-resume section marked "
                '"not for submitted resumes". Remove it:\n'
                f"{hit_lines}\n"
            )
        with open(out["checklist_md"], "w") as f:
            f.write(f"""# Review Checklist — {company} / {title}
    Generated: {date}

{fix_block}    ## Before sending, complete these steps:
    - [ ] Open `{fn["changes_md"]}` — review every change; a line marked [UNVERIFIED] was not found in the documents
    - [ ] Open `{fn["resume_docx"]}` — fill any [MISSING: ...] placeholders
    - [ ] Open `{fn["cover_docx"]}` — fill any [MISSING: ...] placeholders (expect 1-2 max)
    - [ ] Read cover letter aloud — does it sound like you?
    - [ ] Verify every factual claim in the cover letter (metrics, company names, titles)
    - [ ] Check `{fn["briefing_docx"]}` — any red flags or new intel to weave in?
    - [ ] Read Key Gaps in the briefing, if it has any: the cover letter leaves them out, so be ready to talk about them
    - [ ] Review outreach drafts if you plan to reach out before applying

    ## Files in this folder:
    - `{fn["resume_docx"]}`    ← start here
    - `{fn["changes_md"]}`    ← what the AI changed and why
    - `{fn["cover_docx"]}`       ← fill placeholders before sending
    - `{fn["briefing_docx"]}`
    - `{fn["jd_txt"]}`    ← original JD for reference
    - `{file_prefix} Outreach to *.txt`    ← network outreach drafts
    """)

        # ── Step 7: Validate output ──
        MIN_BYTES = 500
        validation_failures = []
        for label, path in [("resume", out["resume_md"]), ("cover_letter", out["cover_md"])]:
            try:
                sz = os.path.getsize(path)
            except OSError:
                sz = 0
            if sz < MIN_BYTES:
                validation_failures.append(f"{label}: {sz}B (min {MIN_BYTES})")
        if validation_failures:
            log_event(
                "prep_validation_failed",
                company=company,
                title=title,
                failures="; ".join(validation_failures),
            )
            # Phase B validation failure: reset to briefing_ready (NOT scored).
            # Briefing + folder stay intact so operator can retry Phase B.
            _handle_phase_b_failure(
                conn, job_id, company, title, "validation_failed", expected_stage=entry_stage, task_id=task_id
            )
            raise SystemExit(1)

        # ── Step 8: Update SQLite (stage = materials_drafted) ──
        now = datetime.now(UTC).isoformat()
        old_stage = row["stage"] if row else "unknown"
        # Guarded on the stage Phase B saw at entry (#1141): prep_in_progress for
        # --phase=b, briefing_ready for --phase=all. Anything else means the
        # operator or the watchdog moved the row while the roles ran.
        # Also guarded on the run token (#1319), in the same statement: the
        # task must still be ``running`` and no newer run may have claimed the
        # job. A run the watchdog reaped is stopped and its result is refused.
        guard, guard_params = prep_run_guard(task_id, require_running=True)
        cur = conn.execute(
            """
            UPDATE jobs SET stage='materials_drafted', stage_updated=?, updated_at=?
            WHERE id=? AND stage=?
            """
            + guard,
            (now, now, job_id, old_stage, *guard_params),
        )
        conn.commit()
        if cur.rowcount == 0:
            stage_now = _log_result_discarded(conn, job_id, company, title, "b", outdir)
            conn.close()
            raise PrepNotApplied("prep_result_discarded", phase="b", stage=stage_now)
        write_audit(conn, job_id, "stage", old_stage, "materials_drafted")

        log_event("prep_complete", company=company, title=title, folder=outdir)
        ntfy_send(
            f"Drafts ready: {company} — {title}",
            outdir,
            kind="prep_drafts_ready",
        )

        conn.close()
        print(f"PREP_COMPLETE:{outdir}")

    except FreeModelsPaused as exc:
        # #1355: the free-model limit stopped Phase B (a role call, or the
        # contacts step reporting it with exit code 4). Reset to briefing_ready
        # with the briefing kept; record nothing as failed.
        _handle_prep_pause(
            conn, job_id, exc, phase="b", company=company, title=title, expected_stage=entry_stage, task_id=task_id
        )
        raise SystemExit(PAUSED_EXIT_CODE) from exc
    except LLMSpendCeilingExceeded as exc:
        # #956: ceiling breach mid-Phase-B — reset to briefing_ready (NOT
        # scored), preserving the briefing folder so the operator can retry
        # Phase B without re-paying Phase A. Same recovery as a subprocess crash.
        _handle_phase_b_failure(
            conn, job_id, company, title, "spend_ceiling", expected_stage=entry_stage, task_id=task_id
        )
        raise SystemExit(1) from exc
    except RoleOutputIncomplete as exc:
        # #1499: a résumé or cover letter still cut off after its retry (#1495).
        # Same reset as a spend-ceiling breach, plus one plain notice, sent only
        # when the guarded reset landed. SystemExit skips main()'s recovery, so
        # nothing resets or logs the failure a second time.
        _handle_phase_b_failure(
            conn,
            job_id,
            company,
            title,
            f"output_incomplete:{exc.role}",
            expected_stage=entry_stage,
            task_id=task_id,
            body=_drafts_unfinished_body(exc.role),
        )
        raise SystemExit(1) from exc
    except sqlite3.OperationalError as exc:
        # #956: fail-closed ceiling-gate DB error mid-Phase-B — recover, don't crash.
        _handle_phase_b_failure(conn, job_id, company, title, "db_error", expected_stage=entry_stage, task_id=task_id)
        raise SystemExit(1) from exc
    except subprocess.CalledProcessError as exc:
        # Phase B subprocess failure: reset to briefing_ready (NOT scored).
        # Preserves the briefing folder so operator can retry without re-paying Phase A.
        cmd_name = exc.cmd[0] if isinstance(exc.cmd, list) and exc.cmd else str(exc.cmd)
        _handle_phase_b_failure(
            conn,
            job_id,
            company,
            title,
            f"subprocess_failed:{os.path.basename(cmd_name)}",
            expected_stage=entry_stage,
            task_id=task_id,
        )
        raise SystemExit(1) from exc


def _log_result_discarded(
    conn: sqlite3.Connection, job_id: str, company: str, title: str, phase: str, outdir: str
) -> str | None:
    """Record a finished phase whose guarded final write matched no row (#1141).

    The row left the stage this run started from — an operator reject or
    waitlist, or a watchdog reset. Its stage and ``prep_folder_path`` stay
    as that move left them. No audit row and no ntfy: nothing changed. A
    Phase A folder is left on disk unreferenced; the watchdog's orphan sweep
    moves it to ``companies/.stale/``.

    Returns the row's current stage; the caller raises :class:`PrepNotApplied`
    so the run exits 3 and is recorded ``failed`` (#1319).
    """
    current = conn.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()
    log_event(
        "prep_result_discarded",
        company=company,
        title=title,
        job_id=job_id,
        phase=phase,
        stage=current[0] if current else None,
        folder=outdir,
    )
    print(f"PREP_RESULT_DISCARDED:{phase}:{job_id}")
    return current[0] if current else None


def _handle_phase_b_without_research(
    conn: sqlite3.Connection,
    job_id: str,
    company: str,
    title: str,
    entry_stage: str,
    task_id: int | None,
    *,
    reason: str,
    body: str,
) -> None:
    """Return a job whose research folder (#1424) or briefing text (#1625) is gone to ``scored``; tell the user once.

    There is no briefing, so ``briefing_ready`` would send the next
    Continue to this same exit. The reset clears ``prep_folder_path`` and carries
    the run token (#1319) and the stage Phase B read at entry (``prep_in_progress``,
    or ``briefing_ready`` under ``--phase=all``): a row that moved on, or that a newer
    run claimed, is left alone and nothing is sent. A reset that raises is logged
    (``prep_reset_failed``) and sends nothing: the row waits for the watchdog's
    stranded-job pass.
    """
    try:
        did_reset = reset_prep_to_scored(conn, job_id, reason=reason, task_id=task_id, from_stage=entry_stage)
    except Exception as e:  # noqa: BLE001 — recovery is best-effort; the watchdog backstops
        log_event("prep_reset_failed", job_id=job_id, reason=reason, error=f"{type(e).__name__}: {e}")
        did_reset = False  # no "research it again" text for a job that did not move
    if not did_reset:
        return
    ntfy_send(
        f"Prep failed: {company} — {title}",
        body,
        kind="prep_failure",
    )


def _drafts_unfinished_body(role: str) -> str:
    """The notice text for a résumé or cover letter that stayed cut off after its retry (#1499).

    Plain words only: no role id, token count or reason code.
    """
    what = {"resume_tailor": "résumé", "cover_letter_writer": "cover letter"}.get(role)
    if what is None:
        return f"Your drafts could not be finished. {_DRAFTS_UNFINISHED_TAIL}"
    return f"Your {what} could not be finished. {_DRAFTS_UNFINISHED_TAIL}"


def _handle_phase_b_failure(
    conn: sqlite3.Connection,
    job_id: str,
    company: str,
    title: str,
    reason: str,
    expected_stage: str | None = None,
    task_id: int | None = None,
    *,
    notify: bool = True,
    body: str | None = None,
) -> bool:
    """Roll Phase B back to ``briefing_ready``. Returns True when the reset happened.

    ``body`` replaces the ``prep_failure`` ntfy text (#1499); ``None`` keeps
    ``_drafts_failed_body(reason)`` (#1447). The title and the ``prep_phase_b_failed``
    event (which carries ``reason``) do not change.

    ``notify=False`` is for a free-mode pause (#1355), which is not a failure:
    the guarded reset runs, but the ``prep_phase_b_failed`` event and the
    ``prep_failure`` ntfy are skipped. The caller reports the pause instead.

    ``expected_stage`` is the stage Phase B read at entry (#1141). When it is
    set, the reset runs only while the row is still at that stage: a row that
    moved on (an operator reject or waitlist, or a second prep run that
    claimed it) is left alone, with no ntfy. ``None`` (the entry read itself
    failed) keeps the two-stage check below.

    ``task_id`` is this run's ``background_tasks`` id (#1319): the reset also
    refuses a job a newer prep run has claimed, and a run whose task is no
    longer ``running`` (the watchdog reaped it), in the same UPDATE.

    Does NOT call ``_handle_prep_subprocess_failure`` (which resets to
    ``scored`` and rmtrees the folder). Phase B preserves the briefing
    folder so the operator can retry without re-paying Phase A.

    The ``old_value`` in the audit row is read from the current row
    rather than hard-coded — Phase B can be entered from either
    ``briefing_ready`` (legacy ``--phase=all`` wrapper, Phase A just
    finished) or ``prep_in_progress`` (the ``/continue-prep`` route,
    which transitions stage before spawning the subprocess).

    Guards on those two pre-materials stages: if the job already advanced to
    ``materials_drafted`` — e.g. an OperationalError surfacing from the
    post-commit ``write_audit`` AFTER the success stage was committed (Phase B
    commits ``materials_drafted`` before its audit write) — this is a
    post-success hiccup, not a Phase B failure. Reverting it would clobber a
    completed application, so skip the reset AND the misleading prep_failure
    ntfy. (#956)
    """
    try:
        existing = conn.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()
        old_stage = existing[0] if existing else "unknown"
    except Exception:  # noqa: BLE001 — best-effort; can't safely act on an unreadable stage
        old_stage = "unknown"
    if old_stage not in ("prep_in_progress", "briefing_ready"):
        return False  # already advanced (or unreadable) — don't revert a completed prep or false-notify
    if expected_stage is not None and old_stage != expected_stage:
        return False  # the row left the stage this run started from (#1141) — not this run's to reset
    now = datetime.now(UTC).isoformat()
    try:
        # Run-token guard (#1319), as on the success write: the task must still
        # be ``running``, so a reaped run's failure reset is refused too.
        guard, guard_params = prep_run_guard(task_id, require_running=True)
        cur = conn.execute(
            "UPDATE jobs SET stage='briefing_ready', stage_updated=?, updated_at=? WHERE id=? AND stage=?" + guard,
            (now, now, job_id, old_stage, *guard_params),
        )
        conn.commit()
    except Exception as e:  # noqa: BLE001 — the original error is already propagating
        # The reset did not land (#1499): send nothing, as the missing-folder path
        # does. The row waits for the watchdog's stranded-prep pass.
        log_event("prep_reset_failed", job_id=job_id, reason=reason, error=f"{type(e).__name__}: {e}")
        return False
    if cur.rowcount == 0:
        return False  # the row moved since the read above (#1141) — leave it alone
    try:
        write_audit(conn, job_id, "stage", old_stage, "briefing_ready")
    except Exception:  # noqa: BLE001
        pass  # best-effort; the reset itself landed, so the notice below is true
    if notify:
        log_event("prep_phase_b_failed", company=company, title=title, job_id=job_id, reason=reason)
        ntfy_send(
            f"Prep failed: {company} — {title}",
            body if body is not None else _drafts_failed_body(reason),
            kind="prep_failure",
        )
    return True
