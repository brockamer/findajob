"""The "Prep failed" notice texts for research and drafts, and their two readers (#1447).

Kept out of ``prep/orchestrator.py`` so that ``findajob.actions``, which the orchestrator
imports, can word the notice for a queued launch that failed (#1523). Imports nothing of findajob.
"""

from __future__ import annotations

from typing import Literal

# ── Prep-failure notice text (#1447) ──
# Plain words only: what stopped and what the user can do next. Reason codes,
# commands, exit codes and paths go to the event log, never to a notice. The
# wording was agreed before it was built; tests/test_prep_failure_notices.py pins it.

# The reset goes to ``scored``, which is in new matches only at a high enough score, so the
# text points at All jobs, where every job is.
_RESEARCH_TAIL = "Open the job from All jobs and choose Research it to try again."
_DRAFTS_UNFINISHED_TAIL = "Your research is kept. Open the job and choose Finish my drafts to try again."
# ``jd_unavailable`` means under ``PREP_MIN_JD_CHARS`` or a fetch stand-in line, not only empty.
_DESCRIPTION_UNUSABLE = "the saved job description is missing or too short"
_ADD_THE_JOB_AGAIN = "Add the job again on the Add a job page with the full description pasted in"

_RESEARCH_FAILED_BODIES = {
    "subprocess_failed": f"The research stopped because of an error. {_RESEARCH_TAIL}",
    "spend_ceiling": (
        "The research stopped because you reached your monthly AI spending cap. Raise the cap in Settings, "
        "or wait until next month, then open the job from All jobs and choose Research it."
    ),
    "db_error": f"The research stopped because findajob could not read its saved data. {_RESEARCH_TAIL}",
    "jd_unavailable": (
        f"The research could not start because {_DESCRIPTION_UNUSABLE}. "
        f"{_ADD_THE_JOB_AGAIN}, then choose Research it on the job."
    ),
    "validation_failed": f"The research came back incomplete, so it was not kept. {_RESEARCH_TAIL}",
}

_DRAFTS_FAILED_BODIES = {
    "subprocess_failed": f"Your drafts stopped because of an error. {_DRAFTS_UNFINISHED_TAIL}",
    "spend_ceiling": (
        "Your drafts stopped because you reached your monthly AI spending cap. Your research is kept. "
        "Raise the cap in Settings, then open the job and choose Finish my drafts."
    ),
    "db_error": f"Your drafts stopped because findajob could not read its saved data. {_DRAFTS_UNFINISHED_TAIL}",
    "jd_unavailable": (
        f"Your drafts could not start because {_DESCRIPTION_UNUSABLE}. Your research is kept. "
        f"{_ADD_THE_JOB_AGAIN}, then open the job and choose Finish my drafts."
    ),
    # The files stay in the folder (written before the size check), so no "not kept" here.
    "validation_failed": (
        "Your drafts came back incomplete. Your research is kept. "
        "Open the job and choose Finish my drafts to make them again."
    ),
}
_DRAFTS_FAILED_FALLBACK = f"Your drafts stopped. {_DRAFTS_UNFINISHED_TAIL}"


def _reason_key(reason: str) -> str:
    """``subprocess_failed:pandoc`` → ``subprocess_failed``: the detail stays in the log."""
    return reason.split(":", 1)[0]


def _research_failed_body(reason: str) -> str:
    """The notice text for a Phase A failure. An unknown reason reads as an error."""
    return _RESEARCH_FAILED_BODIES.get(_reason_key(reason), _RESEARCH_FAILED_BODIES["subprocess_failed"])


# ── a failed research redo (#1584) ──

RedoStanding = Literal["gone", "unsure", "kept", "offered"]
"""``actions.failed_redo_standing``: what is true of the job's earlier research when the notice is sent."""

_RESEARCH_KEPT = "Your earlier research is still there."
_REDO_TAIL = "Open the job from All jobs and choose Redo the research to try again."

# What stopped, and what to do next when the job page offers to redo the research.
_REDO_FAILED_BODIES = {
    "subprocess_failed": ("The research stopped because of an error.", _REDO_TAIL),
    "spend_ceiling": (
        "The research stopped because you reached your monthly AI spending cap.",
        "Raise the cap in Settings, or wait until next month, then open the job from All jobs and choose "
        "Redo the research.",
    ),
    "db_error": ("The research stopped because findajob could not read its saved data.", _REDO_TAIL),
    "jd_unavailable": (
        f"The research could not start because {_DESCRIPTION_UNUSABLE}.",
        f"{_ADD_THE_JOB_AGAIN}, then choose Redo the research on the job.",
    ),
    "validation_failed": ("The research came back incomplete, so it was not kept.", _REDO_TAIL),
}


def _redo_body(stopped: str, what_next: str, standing: RedoStanding) -> str:
    """The sentences that are true now: what stopped, that the research is kept, and the button to use."""
    said = {"kept": [_RESEARCH_KEPT], "offered": [_RESEARCH_KEPT, what_next]}
    return " ".join([stopped, *said.get(standing, [])])


def _redo_failed_body(reason: str, standing: RedoStanding) -> str:
    """The notice text for a failed research redo. ``gone``: the job is back at "Research it", so its text is right."""
    if standing == "gone":
        return _research_failed_body(reason)
    stopped, what_next = _REDO_FAILED_BODIES.get(_reason_key(reason), _REDO_FAILED_BODIES["subprocess_failed"])
    return _redo_body(stopped, what_next, standing)


# ── a refused Redo (#1584): what the pages and the queue's notice say ──

REDO_FOLDER_UNREADABLE = (
    "findajob can't open this job's folder, so it can't tell what a redo would replace. Nothing was changed."
)
REDO_RESEARCH_NO_POSTING = (
    "findajob can't redo this research because the saved job description is missing or too short. "
    "Your research is unchanged."
)
REDO_INTERVIEW_FILES = (
    "findajob can't redo this research because this job also has interview notes, a study guide, flashcards or a "
    "podcast. Nothing was changed."
)


def _drafts_failed_body(reason: str) -> str:
    """The notice text for a Phase B failure. An unknown reason gets the general text."""
    return _DRAFTS_FAILED_BODIES.get(_reason_key(reason), _DRAFTS_FAILED_FALLBACK)
