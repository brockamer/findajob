"""The text of every prep-failure notice is plain language (#1447).

Each body says what stopped and what the user can do next. Reason codes, phase
letters, commands, exit codes and paths stay in the event log. The strings are
pinned word for word because they were agreed before they were built.
The tests that each failure path sends its body are in ``test_prep_phase_split.py``.
"""

from __future__ import annotations

import re
import subprocess
import sys

import pytest

import findajob.prep.orchestrator as orch
from findajob.prep import failure_words

RESEARCH_TAIL = "Open the job from All jobs and choose Research it to try again."
DRAFTS_TAIL = "Your research is kept. Open the job and choose Finish my drafts to try again."

RESEARCH_BODIES = {
    "subprocess_failed": f"The research stopped because of an error. {RESEARCH_TAIL}",
    "spend_ceiling": (
        "The research stopped because you reached your monthly AI spending cap. Raise the cap in Settings, "
        "or wait until next month, then open the job from All jobs and choose Research it."
    ),
    "db_error": f"The research stopped because findajob could not read its saved data. {RESEARCH_TAIL}",
    "jd_unavailable": (
        "The research could not start because the saved job description is missing or too short. "
        "Add the job again on the Add a job page with the full description pasted in, "
        "then choose Research it on the job."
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
        "Your drafts could not start because the saved job description is missing or too short. "
        "Your research is kept. Add the job again on the Add a job page with the full description pasted in, "
        "then open the job and choose Finish my drafts."
    ),
    "validation_failed": (
        "Your drafts came back incomplete. Your research is kept. "
        "Open the job and choose Finish my drafts to make them again."
    ),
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
        f"Add {pronoun} under Your profile and search files, "
        "then open the job from All jobs and choose Research it."
    )


# #1584: a failed research redo. What stopped, then what to do next.
REDO_TAIL = "Open the job from All jobs and choose Redo the research to try again."
REDO_BODIES = {
    "subprocess_failed": ("The research stopped because of an error.", REDO_TAIL),
    "spend_ceiling": (
        "The research stopped because you reached your monthly AI spending cap.",
        "Raise the cap in Settings, or wait until next month, then open the job from All jobs "
        "and choose Redo the research.",
    ),
    "db_error": ("The research stopped because findajob could not read its saved data.", REDO_TAIL),
    "jd_unavailable": (
        "The research could not start because the saved job description is missing or too short.",
        "Add the job again on the Add a job page with the full description pasted in, "
        "then choose Redo the research on the job.",
    ),
    "validation_failed": ("The research came back incomplete, so it was not kept.", REDO_TAIL),
}


STANDINGS: tuple[failure_words.RedoStanding, ...] = ("gone", "unsure", "kept", "offered")


def _redo_texts(first: str, what_next: str) -> dict[str, str]:
    kept = f"{first} Your earlier research is still there."
    return {"unsure": first, "kept": kept, "offered": f"{kept} {what_next}"}


# A reason code (``word_word``), a phase prefix (``A:``), a path, an exit code or a command.
_CODE_SHAPES = re.compile(r"(?i)\w_\w|\b[AB]:|/|\bexit\b|\.md\b|\.py\b|\d|\bpandoc\b|\bstage\b")


def _all_bodies() -> list[str]:
    bodies = [orch._research_failed_body(r) for r in RESEARCH_BODIES]
    bodies += [orch._drafts_failed_body(r) for r in DRAFTS_BODIES]
    bodies += [orch._drafts_failed_body("some_new_reason")]
    bodies += [orch._missing_files_body(profile=p, resume=r) for p, r in MISSING_BODIES]
    bodies += [orch._redo_failed_body(r, standing) for r in REDO_BODIES for standing in STANDINGS]
    bodies += [
        orch._missing_files_body(profile=p, resume=r, standing=standing)
        for p, r in MISSING_BODIES
        for standing in STANDINGS
    ]
    bodies += [orch._drafts_unfinished_body(role) for role in ("resume_tailor", "cover_letter_writer", "x")]
    bodies += [orch._MISSING_FOLDER_BODY, orch._NO_RESEARCH_BODY, orch._EARLIER_DRAFTS_KEPT]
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


@pytest.mark.parametrize("reason", sorted(REDO_BODIES))
def test_the_redo_texts_are_the_agreed_ones(reason: str) -> None:
    texts = _redo_texts(*REDO_BODIES[reason]) | {"gone": RESEARCH_BODIES[reason]}
    assert {standing: orch._redo_failed_body(reason, standing) for standing in STANDINGS} == texts


def test_a_redo_reason_with_a_command_or_an_unknown_one_reads_as_an_error() -> None:
    expected = _redo_texts(*REDO_BODIES["subprocess_failed"])["offered"]
    assert orch._redo_failed_body("subprocess_failed:pandoc", "offered") == expected
    assert orch._redo_failed_body("some_new_reason", "offered") == expected


@pytest.mark.parametrize(("profile", "resume"), sorted(MISSING_BODIES))
def test_the_redo_text_for_missing_files_is_the_agreed_one(profile: bool, resume: bool) -> None:
    what = MISSING_BODIES[profile, resume]
    pronoun = "them" if profile and resume else "it"
    texts = _redo_texts(
        f"The research could not start because {what}.",
        f"Add {pronoun} under Your profile and search files, "
        "then open the job from All jobs and choose Redo the research.",
    )
    got = {
        standing: orch._missing_files_body(profile=profile, resume=resume, standing=standing) for standing in STANDINGS
    }
    assert got == texts | {"gone": _missing_body(what)}


def test_the_orchestrator_reads_the_shared_words() -> None:
    names = ("_RESEARCH_FAILED_BODIES", "_DRAFTS_FAILED_BODIES", "_research_failed_body", "_drafts_failed_body")
    names += ("_redo_body", "_redo_failed_body")
    for name in names:
        assert getattr(orch, name) is getattr(failure_words, name), name


def test_the_shared_words_import_neither_actions_nor_the_orchestrator() -> None:
    """``actions`` reads them and the orchestrator imports ``actions`` (#1523)."""
    code = (
        "import sys, findajob.prep.failure_words; "
        "print([m for m in ('findajob.actions', 'findajob.prep.orchestrator') if m in sys.modules])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_no_body_shows_a_code_path_command_or_exit_code() -> None:
    for body in _all_bodies():
        assert not _CODE_SHAPES.search(body), body


def test_the_code_check_catches_the_old_bodies() -> None:
    """The check above must fail on the text this issue replaced."""
    old = [
        "A: subprocess_error\n/usr/bin/pandoc exit 1",
        "A: spend_ceiling\nStage reset to scored.",
        "A: missing_files\nprofile.md (/app/candidate_context/profile.md)",
        "Pandoc Exit one",
        "B: validation_failed\nBriefing intact; retry available.",
    ]
    for body in old:
        assert _CODE_SHAPES.search(body), body


def test_the_missing_folder_body_is_the_agreed_text() -> None:
    """#1424's notice: the job goes to ``scored``, which is not always in new matches."""
    assert orch._MISSING_FOLDER_BODY == (
        "Its research folder is missing, so the drafts could not start. "
        "Open the job from All jobs and choose Research it to run the research again."
    )


def test_the_no_research_body_is_the_agreed_text() -> None:
    """#1625: the drafts run stopped before it paid for anything."""
    assert orch._NO_RESEARCH_BODY == (
        "Your drafts could not start because this job has no research to write them from. "
        "You were not charged for the drafts. "
        "Open the job from All jobs and choose Research it to do the research again."
    )
    assert orch._EARLIER_DRAFTS_KEPT == (
        "Your earlier drafts are no longer on the job's page, but findajob kept the files."
    )
