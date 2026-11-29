"""#1224 criterion 5: an Education section the master resume could not have
supplied is removed from the tailored resume in code, because rule 6 of the
role prompt alone did not stop the model from inventing one. A real degree must
never be removed, so most tests here are the keep side."""

from __future__ import annotations

import pytest

from findajob.prep.resume_sections import drop_invented_education

MASTER_NO_EDU = "# Resume\n\n## Summary\nRan the night shift.\n\n## Experience\n- Lead, Example Co\n"

TAILORED_WITH_FLAG = (
    "# Resume\n\n## Summary\nRan the night shift.\n\n"
    "## Experience\n- Lead, Example Co\n\n"
    "## Education\n[MISSING: degree, institution, and year if applicable]\n\n"
    "## Certifications\n- Forklift\n"
)


def _tailored(heading: str, body: str) -> str:
    return f"# Resume\n\n## Experience\n- Lead, Example Co\n\n{heading}\n{body}\n\n## Skills\n- Lifting\n"


# ── removed ──────────────────────────────────────────────────────────────────


def test_flag_only_education_section_is_removed() -> None:
    cleaned, removed = drop_invented_education(TAILORED_WITH_FLAG, MASTER_NO_EDU)

    assert removed is True
    assert "Education" not in cleaned
    assert "[MISSING" not in cleaned
    assert "## Experience\n- Lead, Example Co\n\n## Certifications\n- Forklift\n" in cleaned


def test_flag_only_section_is_removed_even_when_master_has_education() -> None:
    """A section holding nothing but flags carries no real content to lose."""
    master = MASTER_NO_EDU + "\n## Education\nB.S., State University\n"

    cleaned, removed = drop_invented_education(_tailored("## Education", "- [MISSING: degree]"), master)

    assert removed is True
    assert "MISSING" not in cleaned


def test_invented_degree_is_removed_when_master_never_mentions_one() -> None:
    cleaned, removed = drop_invented_education(
        _tailored("## Education", "- B.S. Mechanical Engineering, Riverbend Institute"), MASTER_NO_EDU
    )

    assert removed is True
    assert "Riverbend" not in cleaned


def test_last_section_education_is_removed_to_end() -> None:
    tailored = "# Resume\n\n## Experience\n- Lead\n\n## Education\n[MISSING: degree]\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is True
    assert cleaned == "# Resume\n\n## Experience\n- Lead\n"


def test_subsections_under_education_go_with_it() -> None:
    tailored = "# Resume\n\n## Experience\n- Lead\n\n## Education\n### Degree\n[MISSING: degree]\n\n## Skills\n- Lift\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is True
    assert "Degree" not in cleaned
    assert cleaned.endswith("## Experience\n- Lead\n\n## Skills\n- Lift\n")


def test_h1_education_does_not_swallow_later_sections() -> None:
    tailored = "Jane\n\n# Education\n[MISSING: degree]\n\n## Experience\n- did X\n\n## Skills\n- Y\n"

    cleaned, removed = drop_invented_education(tailored, "## Experience\n- did X\n")

    assert removed is True
    assert cleaned == "Jane\n\n## Experience\n- did X\n\n## Skills\n- Y\n"


@pytest.mark.parametrize("heading", ["## EDUCATION", "### Education:", "## **Education**", "## Educational Background"])
def test_heading_variants_are_recognized(heading: str) -> None:
    cleaned, removed = drop_invented_education(_tailored(heading, "[MISSING: degree]"), MASTER_NO_EDU)

    assert removed is True, heading
    assert "MISSING" not in cleaned, heading


def test_blank_line_runs_elsewhere_are_kept() -> None:
    tailored = (
        "# Resume\n\n## Experience\n- Lead\n\n\n\n- Crew\n\n## Education\n[MISSING: degree]\n\n## Skills\n- Lift\n"
    )

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is True
    assert "- Lead\n\n\n\n- Crew\n" in cleaned


# ── kept ─────────────────────────────────────────────────────────────────────

REAL_BODY = "- B.S. EE, State University, 2001"


@pytest.mark.parametrize(
    "master",
    [
        MASTER_NO_EDU + "\n## Education\nB.S. EE, State University, 2001\n",
        MASTER_NO_EDU + "\n## Educational Background\nB.S. EE, State University, 2001\n",
        MASTER_NO_EDU + "\n## Academic Background\nB.S. EE, State University, 2001\n",
        MASTER_NO_EDU + "\n## Certifications & Education\nB.S. EE, State University, 2001\n",
        MASTER_NO_EDU + "\n## 🎓 Education\nB.S. EE, State University, 2001\n",
        MASTER_NO_EDU + "\n| Education | B.S. EE |\n",
        MASTER_NO_EDU + "\n**Education:** B.S. Electrical Engineering, State University, 2001, magna cum laude\n",
        # No education word at all, but the degree itself is in the master.
        MASTER_NO_EDU + "\n## Background\nB.S. EE, State University, 2001\n",
    ],
)
def test_real_education_is_kept_however_the_master_labels_it(master: str) -> None:
    tailored = _tailored("## Education", REAL_BODY)

    cleaned, removed = drop_invented_education(tailored, master)

    assert removed is False
    assert cleaned == tailored


def test_combined_heading_is_not_removed() -> None:
    """A heading that also names other content is left alone: removing it
    could drop material the master resume does have."""
    tailored = _tailored("## Education & Certifications", "[MISSING: degree]\n- Forklift")

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is False
    assert cleaned == tailored


def test_word_education_in_body_is_not_a_section() -> None:
    tailored = "## Experience\n- Built an education program for new hires\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is False
    assert cleaned == tailored


def test_heading_inside_code_fence_is_ignored() -> None:
    tailored = "## Experience\n```\n## Education\n[MISSING: degree]\n```\n- Lead\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is False
    assert cleaned == tailored
