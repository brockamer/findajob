from findajob.profile import target_company_names


def test_both_aliases_bullets_emphasis_and_tails():
    text = (
        "## Target Companies / Organizations\n"
        "- **Acme Robotics** — hardware\n"
        "* Borealis Labs: research\n"
        "+ Cobalt Works (formerly X)\n"
        "1. _Delta Foods_\n"
        "\n## Other\n- Not Included\n"
    )
    assert target_company_names(text) == ["Acme Robotics", "Borealis Labs", "Cobalt Works", "Delta Foods"]
    assert target_company_names("## Target Companies\n- Echo Co\n") == ["Echo Co"]


def test_missing_section_gives_empty():
    assert target_company_names("## Target Roles\n- Writer\n") == []


def test_comma_prose_and_heading_variants():
    assert target_company_names("## Target Companies / Organizations\nAcme, Beta Co, Gamma Inc.\n") == [
        "Acme",
        "Beta Co",
        "Gamma Inc",
    ]
    assert target_company_names("## Target Companies/Organizations\n- Acme\n") == ["Acme"]
    assert target_company_names("## Target Organizations\n- Acme\n- Beta\n") == ["Acme", "Beta"]


def test_label_lines_and_group_headers():
    text = "## Target Companies\n- **Tier 1:** Acme, Beta\n- **Tier 2:**\n  - Gamma\n- Delta / Epsilon\n"
    assert target_company_names(text) == ["Acme", "Beta", "Gamma", "Delta", "Epsilon"]
