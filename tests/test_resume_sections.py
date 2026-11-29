"""#1224 criterion 5: an Education section the master resume does not have is
removed from the tailored resume in code, because rule 6 of the role prompt
alone did not stop the model from inventing one."""

from __future__ import annotations

from findajob.prep.resume_sections import drop_invented_education, master_has_education

MASTER_NO_EDU = "# Resume\n\n## Summary\nRan the night shift.\n\n## Experience\n- Lead, Example Co\n"

TAILORED_WITH_INVENTED = (
    "# Resume\n\n## Summary\nRan the night shift.\n\n"
    "## Experience\n- Lead, Example Co\n\n"
    "## Education\n[MISSING: degree, institution, and year if applicable]\n\n"
    "## Certifications\n- Forklift\n"
)


def test_invented_education_section_is_removed() -> None:
    cleaned, removed = drop_invented_education(TAILORED_WITH_INVENTED, MASTER_NO_EDU)

    assert removed is True
    assert "Education" not in cleaned
    assert "[MISSING" not in cleaned
    # Sections before and after survive untouched.
    assert "## Experience\n- Lead, Example Co\n" in cleaned
    assert "## Certifications\n- Forklift" in cleaned


def test_education_is_kept_when_master_has_it() -> None:
    master = MASTER_NO_EDU + "\n## Education\nB.A., Example University\n"
    tailored = TAILORED_WITH_INVENTED.replace(
        "[MISSING: degree, institution, and year if applicable]", "B.A., Example University"
    )

    cleaned, removed = drop_invented_education(tailored, master)

    assert removed is False
    assert cleaned == tailored


def test_last_section_education_is_removed_to_end() -> None:
    tailored = "# Resume\n\n## Experience\n- Lead\n\n## Education\n[MISSING: degree]\n- more\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is True
    assert cleaned == "# Resume\n\n## Experience\n- Lead\n"


def test_subsections_under_education_go_with_it() -> None:
    tailored = "## Experience\n- Lead\n\n## Education\n### Degree\n[MISSING: degree]\n\n## Skills\n- Lifting\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is True
    assert "Degree" not in cleaned
    assert "## Skills\n- Lifting" in cleaned


def test_heading_variants_are_recognized() -> None:
    for heading in ("## EDUCATION", "### Education:", "## **Education**"):
        tailored = f"## Experience\n- Lead\n\n{heading}\n[MISSING: degree]\n"
        cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)
        assert removed is True, heading
        assert "MISSING" not in cleaned, heading


def test_combined_heading_is_not_removed() -> None:
    """A heading that also names other content (certifications) is left alone:
    removing it could drop material the master resume does have."""
    tailored = "## Experience\n- Lead\n\n## Education & Certifications\n- Forklift\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is False
    assert cleaned == tailored


def test_word_education_in_body_is_not_a_section() -> None:
    tailored = "## Experience\n- Built an education program for new hires\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is False
    assert cleaned == tailored


def test_heading_inside_code_fence_is_ignored() -> None:
    tailored = "## Experience\n```\n## Education\n```\n- Lead\n"

    cleaned, removed = drop_invented_education(tailored, MASTER_NO_EDU)

    assert removed is False
    assert cleaned == tailored


def test_master_education_detection_accepts_non_heading_labels() -> None:
    """Master resumes are free-form. A bold or all-caps label line counts, so a
    real Education section written without a Markdown heading is never removed."""
    assert master_has_education("# Resume\n\n## Education\nB.A.\n")
    assert master_has_education("# Resume\n\n**EDUCATION**\nB.A.\n")
    assert master_has_education("# Resume\n\nEDUCATION\nB.A.\n")
    assert master_has_education("# Resume\n\n## Education & Training\nB.A.\n")
    assert not master_has_education(MASTER_NO_EDU)
    assert not master_has_education("# Resume\n\n- Built an education program for new hires\n")
    assert not master_has_education("")
