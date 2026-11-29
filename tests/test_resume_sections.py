"""#1224 criterion 5: an Education section that holds only [MISSING: ...] or
[VERIFY: ...] flags is removed from the tailored resume in code, because rule 6
of the role prompt alone did not stop the model from adding one. A real degree
must never be removed, so any section with other text is kept."""

from __future__ import annotations

import pytest

from findajob.prep.resume_sections import drop_invented_education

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
    cleaned, removed = drop_invented_education(TAILORED_WITH_FLAG)

    assert removed is True
    assert "Education" not in cleaned
    assert "[MISSING" not in cleaned
    assert "## Experience\n- Lead, Example Co\n\n## Certifications\n- Forklift\n" in cleaned


@pytest.mark.parametrize(
    "body",
    [
        "- [MISSING: degree]",
        "[MISSING: degree]\n[VERIFY: year]",
        "* [MISSING: degree] [MISSING: school]",
        "1. [verify: x]",
    ],
)
def test_flag_body_shapes_are_removed(body: str) -> None:
    cleaned, removed = drop_invented_education(_tailored("## Education", body))

    assert removed is True, body
    assert "Education" not in cleaned


def test_last_section_education_is_removed_to_end() -> None:
    tailored = "# Resume\n\n## Experience\n- Lead\n\n## Education\n[MISSING: degree]\n"

    cleaned, removed = drop_invented_education(tailored)

    assert removed is True
    assert cleaned == "# Resume\n\n## Experience\n- Lead\n"


def test_h1_education_does_not_swallow_later_sections() -> None:
    tailored = "Jane\n\n# Education\n[MISSING: degree]\n\n## Experience\n- did X\n\n## Skills\n- Y\n"

    cleaned, removed = drop_invented_education(tailored)

    assert removed is True
    assert cleaned == "Jane\n\n## Experience\n- did X\n\n## Skills\n- Y\n"


@pytest.mark.parametrize("heading", ["## EDUCATION", "### Education:", "## **Education**", "## Educational Background"])
def test_heading_variants_are_recognized(heading: str) -> None:
    cleaned, removed = drop_invented_education(_tailored(heading, "[MISSING: degree]"))

    assert removed is True, heading
    assert "MISSING" not in cleaned, heading


def test_blank_line_runs_elsewhere_are_kept() -> None:
    tailored = (
        "# Resume\n\n## Experience\n- Lead\n\n\n\n- Crew\n\n## Education\n[MISSING: degree]\n\n## Skills\n- Lift\n"
    )

    cleaned, removed = drop_invented_education(tailored)

    assert removed is True
    assert "- Lead\n\n\n\n- Crew\n" in cleaned


# ── kept ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        "- B.S. EE, State University, 2001",
        "- B.S. EE, UC",  # short tokens only
        "- Bachelor of Science, Electrical Engineering, University of California",
        "- B.S. EE, UC [MISSING: year]",  # a real degree with one flag
        "### B.S. EE, State University\n[MISSING: year]",  # degree written as a sub-heading
        "",  # an empty heading: nothing to remove
    ],
)
def test_section_with_any_text_is_kept(body: str) -> None:
    tailored = _tailored("## Education", body)

    cleaned, removed = drop_invented_education(tailored)

    assert removed is False, body
    assert cleaned == tailored


def test_combined_heading_is_not_removed() -> None:
    """A heading that also names other content is left alone."""
    tailored = _tailored("## Education & Certifications", "[MISSING: degree]")

    cleaned, removed = drop_invented_education(tailored)

    assert removed is False
    assert cleaned == tailored


def test_word_education_in_body_is_not_a_section() -> None:
    tailored = "## Experience\n- Built an education program for new hires\n- [MISSING: metric]\n"

    cleaned, removed = drop_invented_education(tailored)

    assert removed is False
    assert cleaned == tailored


def test_heading_inside_code_fence_is_ignored() -> None:
    tailored = "## Experience\n```\n## Education\n[MISSING: degree]\n```\n- Lead\n"

    cleaned, removed = drop_invented_education(tailored)

    assert removed is False
    assert cleaned == tailored


def test_flags_outside_education_are_untouched() -> None:
    tailored = _tailored("## Education", "- B.S. EE") + "\n## Awards\n[MISSING: award]\n"

    cleaned, removed = drop_invented_education(tailored)

    assert removed is False
    assert "[MISSING: award]" in cleaned
