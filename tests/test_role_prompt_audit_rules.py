"""Static invariants for the materials-audit prompt rules (#1390, from the #877 audit).

The role prompts are instructions to an LLM, so whether the model obeys them is behavioral and
only a live call shows it. These tests pin the TEXT of each rule, so a later prompt edit cannot
drop a rule or bring back the wording the audit found to be wrong. One group per severity.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_ROLES = Path(__file__).parent.parent / "config" / "roles"

_SOURCE_OF_FACT = "The MASTER RESUME and CANDIDATE PROFILE are the only sources of fact about the candidate."


def _text(name: str) -> str:
    return (_ROLES / f"{name}.md").read_text(encoding="utf-8")


# ── High ──────────────────────────────────────────────────────────────────────

_PRESENT_HIGH = [
    ("interview_prep", "No fabrication, anywhere in the document."),
    ("interview_prep", "Every action, result, date, reason and metric"),
    ("interview_prep", "Do not join two separate master-resume items into one cause-and-effect story"),
    ("interview_prep", "use only reasons the CANDIDATE PROFILE gives"),
    ("interview_prep", "first check it against the MASTER RESUME"),
    ("interview_prep", _SOURCE_OF_FACT),
    ("study_guide_generator", _SOURCE_OF_FACT),
    ("flashcard_generator", _SOURCE_OF_FACT),
    ("study_guide_generator", "Every STAR story must come from the MASTER RESUME."),
    ("flashcard_generator", "Draw examples about the candidate from the MASTER RESUME only"),
    ("resume_tailor", "only to name a capability that a master-resume bullet or Skills entry already shows"),
    ("resume_tailor", "Every term must be a Skills entry or a direct shortening of one"),
    ("cover_letter_writer", "Keep every qualifier the master resume puts on a number"),
]

_ABSENT_HIGH = [
    ("interview_prep", "factor that into the tough-questions section"),
    ("interview_prep", "Every metric, every project name, every team name in a STAR must trace"),
    ("study_guide_generator", "Every STAR story must come from the TAILORED RESUME or MASTER RESUME."),
    ("flashcard_generator", "Draw all examples from the TAILORED RESUME, MASTER RESUME, or COMPANY BRIEFING."),
    ("resume_tailor", "JD language and keywords belong in the Summary and Core Competencies only."),
]


@pytest.mark.parametrize(("role", "phrase"), _PRESENT_HIGH)
def test_high_rule_is_in_the_prompt(role: str, phrase: str) -> None:
    assert phrase in _text(role)


@pytest.mark.parametrize(("role", "phrase"), _ABSENT_HIGH)
def test_high_wrong_wording_is_gone(role: str, phrase: str) -> None:
    assert phrase not in _text(role)


def test_the_source_of_fact_sentence_sits_in_what_you_receive() -> None:
    """It must come before the output rules, in each of the three prompts."""
    for role in ("interview_prep", "study_guide_generator", "flashcard_generator"):
        text = _text(role)
        assert text.index(_SOURCE_OF_FACT) < text.index(
            "## Your output" if role != "interview_prep" else "## ANTI-DRIFT"
        )
