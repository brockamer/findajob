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
