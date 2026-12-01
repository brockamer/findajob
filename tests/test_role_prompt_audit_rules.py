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
    ("interview_prep", "Every action, result, date, reason, metric, project name and team name"),
    ("interview_prep", "comes only from the CANDIDATE PROFILE, as set out under Tough Questions"),
    ("interview_prep", "Company facts come from the COMPANY BRIEFING and JOB DESCRIPTION."),
    ("podcast_scriptwriter", _SOURCE_OF_FACT),
    ("podcast_scriptwriter", "A gap is confirmed only against facts in those two"),
    ("study_guide_generator", "when a detail or metric is missing, write `[VERIFY: ...]` instead of supplying it"),
    ("interview_prep", "Do not join two separate master-resume items into one cause-and-effect story"),
    ("interview_prep", "use only reasons the CANDIDATE PROFILE gives"),
    ("interview_prep", "first check it against the MASTER RESUME"),
    ("interview_prep", _SOURCE_OF_FACT),
    ("study_guide_generator", _SOURCE_OF_FACT),
    ("flashcard_generator", _SOURCE_OF_FACT),
    ("study_guide_generator", "Every STAR story must come from the MASTER RESUME."),
    ("flashcard_generator", "Draw examples about the candidate from the MASTER RESUME and CANDIDATE PROFILE only"),
    ("flashcard_generator", "company facts from the COMPANY BRIEFING and JOB DESCRIPTION"),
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
    ("resume_tailor", "Use Key Gaps to inform what the Summary should preemptively address"),
    ("interview_prep", "**Situation** — {"),
    ("interview_prep", "RECRUITER CRITIQUE and INTERVIEW PREP for framing only"),
    ("flashcard_generator", "COVER LETTER, RECRUITER CRITIQUE and INTERVIEW PREP for framing only"),
    ("podcast_scriptwriter", "Every claim about the company, role, or candidate must come from the provided artifacts"),
    ("flashcard_generator", "company facts from the COMPANY BRIEFING. Never invent."),
]


@pytest.mark.parametrize(("role", "phrase"), _PRESENT_HIGH)
def test_high_rule_is_in_the_prompt(role: str, phrase: str) -> None:
    assert phrase in _text(role)


@pytest.mark.parametrize(("role", "phrase"), _ABSENT_HIGH)
def test_high_wrong_wording_is_gone(role: str, phrase: str) -> None:
    assert phrase not in _text(role)


def test_the_source_of_fact_sentence_sits_in_what_you_receive() -> None:
    """It must come before the output rules, in each of the three prompts."""
    ends = {
        "interview_prep": "## ANTI-DRIFT",
        "podcast_scriptwriter": "## Output format",
    }
    for role in ("interview_prep", "study_guide_generator", "flashcard_generator", "podcast_scriptwriter"):
        text = _text(role)
        assert text.index(_SOURCE_OF_FACT) < text.index(ends.get(role, "## Your output"))


# ── Medium ────────────────────────────────────────────────────────────────────

_GAP_INTERVIEW = "If the master resume does not meet a basic qualification, prepare them honestly"

_PRESENT_MEDIUM = [
    ("cover_letter_writer", "Do not reuse the\n      wording of this instruction or of any example"),
    ("cover_letter_writer", "Do not raise work authorization or visa sponsorship, compensation"),
    ("cover_letter_writer", "Mention one of them only if the CANDIDATE PROFILE says to put it in cover letters."),
    ("cover_letter_writer", "Use at most one number, only where it carries the story"),
    ("cover_letter_writer", "Do not mention the gap anywhere in the letter, in a sentence or as a note"),
    ("cover_letter_writer", "the candidate sees gaps in the briefing's Key Gaps list"),
    ("podcast_scriptwriter", _GAP_INTERVIEW),
    ("podcast_scriptwriter", "never replace the script with a refusal"),
    ("study_guide_generator", "fewer is correct, never pad"),
    ("recruiter_critic", "never tell the candidate to remove the qualifier"),
    ("recruiter_critic", "output one line saying so and nothing else"),
    ("study_guide_generator", "only when the briefing or JD states it"),
    ("study_guide_generator", "give one honest bridge sentence instead of writing expertise for them"),
    ("study_guide_generator", _GAP_INTERVIEW),
    ("study_guide_generator", "put the gap first under Behavioral Questions (STAR Format)"),
    ("interview_prep", _GAP_INTERVIEW),
    ("flashcard_generator", "never write cards about whether to apply"),
    ("resume_tailor", "never replace the resume with a message to the operator"),
]

_ABSENT_MEDIUM = [
    ("cover_letter_writer", "line as the first line of the body"),
    ("cover_letter_writer", "put one `[MISSING: <unmet qualification>]`"),
    ("cover_letter_writer", "Example pattern:"),
    ("cover_letter_writer", "Include specific numbers (team size, budget, scale metrics, program volume)"),
    ("study_guide_generator", "Include the\ndate or quarter for each."),
]


@pytest.mark.parametrize(("role", "phrase"), _PRESENT_MEDIUM)
def test_medium_rule_is_in_the_prompt(role: str, phrase: str) -> None:
    assert phrase in _text(role)


@pytest.mark.parametrize(("role", "phrase"), _ABSENT_MEDIUM)
def test_medium_wrong_wording_is_gone(role: str, phrase: str) -> None:
    assert phrase not in _text(role)


def test_a_resume_is_never_marked_for_the_gap() -> None:
    """Neither the submitted resume nor the cover letter is marked for a gap with a [MISSING] line."""
    assert "[MISSING" not in _text("resume_tailor").split("## OUTPUT FORMAT", 1)[1]
    assert "[MISSING: <unmet qualification>]" not in _text("cover_letter_writer")


_RULE_HEADINGS = {
    "cover_letter_writer": "## CRITICAL RULES",
    "flashcard_generator": "## Card design rules",
    "interview_prep": "## Critical rules",
}


@pytest.mark.parametrize("role", sorted(_RULE_HEADINGS))
def test_numbered_rules_stay_in_order(role: str) -> None:
    import re

    block = _text(role).split(_RULE_HEADINGS[role], 1)[1].split("\n## ", 1)[0]
    nums = [int(m) for m in re.findall(r"^(\d+)\.\s", block, re.MULTILINE)]
    assert nums == sorted(nums), (role, nums)
    assert len(set(nums)) == len(nums), (role, nums)


# ── Low ───────────────────────────────────────────────────────────────────────

_PRESENT_LOW = [
    ("resume_tailor", "List roles in reverse-chronological order (most recent first)"),
    ("resume_tailor", "except that any em dash becomes a comma"),
    ("study_guide_generator", "# Interview Study Guide | {Company} | {Role Title}"),
    ("flashcard_generator", "Do not use em dashes in any field"),
    ("flashcard_generator", "Your prepared answer: concise, specific, with a concrete example"),
    ("briefing_writer", "A market estimate must name where in the research it comes from; otherwise omit it"),
    ("briefing_writer", "if it has none, say the research has no figure"),
    ("recruiter_critic", "a qualified number is honest, not padding"),
    ("recruiter_critic", "a real qualification gap the candidate should be ready to answer"),
    ("study_guide_generator", "never supply a metric the bullet lacks"),
    ("interview_prep", "motives that the MASTER RESUME or CANDIDATE PROFILE does not state"),
    ("podcast_scriptwriter", "Every claim about the candidate must come from the MASTER RESUME or CANDIDATE PROFILE"),
    ("resume_tailor", "the Summary never names, addresses or hints at a gap"),
    ("study_guide_generator", "Up to 5-7 bullet points of recent news"),
    ("recruiter_critic", "compute it from the dates in the resume"),
]


_ABSENT_LOW = [
    ("briefing_writer", 'label any market estimate as "unsourced estimate"'),
    ("recruiter_critic", "what numbers feel padded"),
    ("recruiter_critic", "that the materials do not address head-on"),
]


@pytest.mark.parametrize(("role", "phrase"), _PRESENT_LOW)
def test_low_rule_is_in_the_prompt(role: str, phrase: str) -> None:
    assert phrase in _text(role)


@pytest.mark.parametrize(("role", "phrase"), _ABSENT_LOW)
def test_low_wrong_wording_is_gone(role: str, phrase: str) -> None:
    assert phrase not in _text(role)


def test_the_study_guide_template_and_the_flashcard_example_hold_no_em_dash() -> None:
    """The output rules ban em dashes, so the templates the model copies must not use one."""
    study = _text("study_guide_generator")
    template = study.split("```", 2)[1]
    assert "—" not in template
    star = _text("interview_prep").split("#### Q:", 1)[1].split("```", 1)[0]
    assert "—" not in star
    flash = _text("flashcard_generator")
    example = flash.split("```json", 1)[1].split("```", 1)[0]
    assert "—" not in example
