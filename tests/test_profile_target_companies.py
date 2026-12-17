from findajob.profile import target_company_names


def test_both_aliases_bullets_emphasis_and_tails():
    text = (
        "## Target Companies / Organizations\n"
        "- **Acme Robotics** — hardware\n"
        "* Borealis Labs: research\n"
        "+ Cobalt Works (formerly X)\n"
        "1. **Delta Foods**\n"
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


def _names(*lines):
    return target_company_names("## Target Companies\n" + "\n".join(lines) + "\n")


def test_group_headers_give_nothing():
    assert _names("- Big Tech:") == []
    assert _names("- **Big Tech**:") == []
    assert _names("Dream employers:") == []
    assert _names("- Hardware:", "  - Acme") == ["Acme"]


def test_notes_are_cut_before_comma_split():
    assert _names("- Acme\u2014hardware") == ["Acme"]
    assert _names("- Acme \u2013 hardware") == ["Acme"]
    assert _names("- Acme \u2014 makes robots, drones") == ["Acme"]
    assert _names("- Acme: hardware, software") == ["Acme"]


def test_name_note_colon_with_label_like_words():
    assert _names("- Carlyle Group: investment firm") == ["Carlyle Group"]
    assert _names("- Target Corporation: retail") == ["Target Corporation"]
    assert _names("- Priority Health: insurer") == ["Priority Health"]


def test_label_readings():
    assert _names("- **Tier 1:** Acme, Beta") == ["Acme", "Beta"]
    assert _names("- Tier 2: Gamma, Delta") == ["Gamma", "Delta"]
    assert _names("Acme, Beta Co, Gamma Inc.") == ["Acme", "Beta Co", "Gamma Inc"]


def test_intra_word_punctuation_kept():
    assert _names("- Hewlett-Packard") == ["Hewlett-Packard"]
    assert _names("- Acme_Labs") == ["Acme_Labs"]


def test_all_four_aliases():
    for h in (
        "Target Companies / Organizations",
        "Target Companies/Organizations",
        "Target Companies",
        "Target Organizations",
    ):
        assert target_company_names(f"## {h}\n- Acme\n") == ["Acme"]


def test_round3_shapes():
    assert _names("- **Acme Robotics**: makes industrial robots") == ["Acme Robotics", "makes industrial robots"]
    assert _names("- **Acme Robotics:** makes robots, drones") == ["Acme Robotics", "makes robots", "drones"]
    assert _names("- Tier1: Acme") == ["Acme"]
    assert _names("1. _Delta Foods_") == ["Delta Foods"]
    assert _names("1. **Delta Foods**") == ["Delta Foods"]
    assert _names("- Acme_Labs") == ["Acme_Labs"]
    assert _names("- Acme (x, y), Beta") == ["Acme", "Beta"]
    assert _names("- Acme (robots), Beta, Gamma") == ["Acme", "Beta", "Gamma"]
    assert _names("| Acme | hardware |") == []
    assert _names("- Acme (unclosed, Beta") == ["Acme"]
