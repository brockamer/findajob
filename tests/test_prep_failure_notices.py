"""The text of every prep-failure notice is plain language (#1447).

Each body says what stopped and what the user can do next. Reason codes, phase
letters, commands, exit codes and paths stay in the event log. The strings are
pinned word for word because they were agreed before they were built.
The tests that each failure path sends its body are in ``test_prep_phase_split.py``.
"""

from __future__ import annotations

import re

import pytest

import findajob.prep.orchestrator as orch

RESEARCH_TAIL = "The job is back with your new matches; run the research again."
DRAFTS_TAIL = "Your research is kept. Open the job and choose Finish my drafts to try again."

RESEARCH_BODIES = {
    "subprocess_failed": f"The research stopped because of an error. {RESEARCH_TAIL}",
    "spend_ceiling": (
        "The research stopped because you reached your monthly AI spending cap. "
        "The job is back with your new matches. Raise the cap in Settings, or run the research again next month."
    ),
    "db_error": f"The research stopped because findajob could not read its saved data. {RESEARCH_TAIL}",
    "jd_unavailable": (
        "The research could not start because this job has no description saved. "
        "Add the job again on the Add a job page with its description pasted in, then run the research again."
    ),
    "validation_failed": f"The research came back incomplete, so it was not kept. {RESEARCH_TAIL}",
}

DRAFTS_BODIES = {
    "subprocess_failed": f"Your drafts stopped because of an error. {DRAFTS_TAIL}",
    "spend_ceiling": (
        "Your drafts stopped because you reached your monthly AI spending cap. Your research is kept. "
        "Raise the cap in Settings, then open the job and choose Finish my drafts."
    ),
    "db_error": f"Your drafts stopped because findajob could not read its saved data. {DRAFTS_TAIL}",
    "jd_unavailable": (
        "Your drafts could not start because this job has no description saved. Your research is kept. "
        "Add the job again on the Add a job page with its description pasted in, "
        "then open the job and choose Finish my drafts."
    ),
    "validation_failed": f"Your drafts came back incomplete, so they were not kept. {DRAFTS_TAIL}",
}
DRAFTS_FALLBACK = f"Your drafts stopped. {DRAFTS_TAIL}"

MISSING_BODIES = {
    (True, False): "your profile is missing",
    (False, True): "your master résumé is missing",
    (True, True): "your profile and your master résumé are missing",
}


def _missing_body(what: str) -> str:
    pronoun = "them" if " and " in what else "it"
    return (
        f"The research could not start because {what}. "
        f"Add {pronoun} under Your profile and search files, then run the research again."
    )


# A reason code (``word_word``), a phase prefix (``A:``), a path, or an exit code.
_CODE_SHAPES = re.compile(r"\w_\w|\b[AB]:|/|\bexit\b|\.md\b|\.py\b|\d")


def _all_bodies() -> list[str]:
    bodies = [orch._research_failed_body(r) for r in RESEARCH_BODIES]
    bodies += [orch._drafts_failed_body(r) for r in DRAFTS_BODIES]
    bodies += [orch._drafts_failed_body("some_new_reason")]
    bodies += [orch._missing_files_body(profile=p, resume=r) for p, r in MISSING_BODIES]
    return bodies


@pytest.mark.parametrize("reason", sorted(RESEARCH_BODIES))
def test_research_failure_body_is_the_agreed_text(reason: str) -> None:
    assert orch._research_failed_body(reason) == RESEARCH_BODIES[reason]


@pytest.mark.parametrize("reason", sorted(DRAFTS_BODIES))
def test_drafts_failure_body_is_the_agreed_text(reason: str) -> None:
    assert orch._drafts_failed_body(reason) == DRAFTS_BODIES[reason]


def test_a_subprocess_reason_with_a_command_name_reads_as_an_error() -> None:
    """Phase B's reason carries the command (``subprocess_failed:pandoc``); the body does not."""
    assert orch._drafts_failed_body("subprocess_failed:pandoc") == DRAFTS_BODIES["subprocess_failed"]
    assert orch._research_failed_body("subprocess_failed:pandoc") == RESEARCH_BODIES["subprocess_failed"]


def test_an_unknown_drafts_reason_gets_the_general_text() -> None:
    assert orch._drafts_failed_body("some_new_reason") == DRAFTS_FALLBACK


def test_an_unknown_research_reason_reads_as_an_error() -> None:
    assert orch._research_failed_body("some_new_reason") == RESEARCH_BODIES["subprocess_failed"]


@pytest.mark.parametrize(("profile", "resume"), sorted(MISSING_BODIES))
def test_missing_files_body_names_only_what_is_missing(profile: bool, resume: bool) -> None:
    assert orch._missing_files_body(profile=profile, resume=resume) == _missing_body(MISSING_BODIES[profile, resume])


def test_no_body_shows_a_code_path_command_or_exit_code() -> None:
    for body in _all_bodies():
        assert not _CODE_SHAPES.search(body), body


def test_the_code_check_catches_the_old_bodies() -> None:
    """The check above must fail on the text this issue replaced."""
    old = [
        "A: subprocess_error\n/usr/bin/pandoc exit 1",
        "A: spend_ceiling\nStage reset to scored.",
        "A: missing_files\nprofile.md (/app/candidate_context/profile.md)",
        "B: validation_failed\nBriefing intact; retry available.",
    ]
    for body in old:
        assert _CODE_SHAPES.search(body), body
