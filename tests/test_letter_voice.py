"""The cover-letter voice check (#1478): AI-cadence shapes in a generated letter.

Every example is synthetic. The check names shapes, not punctuation: the same
contrast written with a dash, a semicolon or a full stop is one hit.
"""

from __future__ import annotations

import pytest

from findajob.prep.letter_voice import find_ai_cadence, letter_body, revision_note

HEADER = (
    "# Example Co | Operations Lead\n\n"
    "Pat Example · Springfield · 555-0100 · [pat@example.com](mailto:pat@example.com)\n\n"
    "January 05, 2027\n\n"
    "**Example Co Hiring Team**\n\n"
    "**Re: Operations Lead**\n\n"
)


def _letter(body: str) -> str:
    return f"{HEADER}{body}\n\nPat Example\n"


def _kinds(body: str) -> list[str]:
    return [h.kind for h in find_ai_cadence(_letter(body))]


# ── the contrast shape, in every punctuation ────────────────────────────────────


@pytest.mark.parametrize(
    "sentence",
    [
        "The schedule isn't a document; it's a promise to the crew.",
        "The schedule isn't a document. It's a promise to the crew.",
        "The schedule isn't a document — it's a promise to the crew.",
        "The audit wasn't a formality. It was the whole job.",
        "The reports weren't paperwork for their own sake. They were how we chose what to fix.",
        "The handbook is not a rulebook: it is a map.",
    ],
)
def test_contrast_shape_is_caught_in_any_punctuation(sentence: str) -> None:
    assert "contrast" in _kinds(f"I ran the depot for four years. {sentence} I would do it again.")


@pytest.mark.parametrize(
    ("sentence", "kind"),
    [
        ("I wrote the guides from the drivers' experience, not from the launch plan.", "trailing_not"),
        ("Training was a loop, not a single session.", "trailing_not"),
        ("They sang, not as a show but as a welcome.", "not_but"),
        ("The move didn't just cut costs. It changed the team.", "not_just"),
        ("The checklist didn't keep the site safe. The habit did.", "reveal"),
        ("I spent a year on it — the hardest year of my career.", "dash"),
        ("I'd welcome a conversation about your plans for the depot.", "stock_phrase"),
        ("That's exactly the kind of problem I've spent ten years solving.", "stock_phrase"),
        ("Here's what I learned at the depot.", "stock_phrase"),
    ],
)
def test_each_shape_is_named(sentence: str, kind: str) -> None:
    assert kind in _kinds(f"I ran the depot for four years. {sentence}")


def test_rather_than_once_is_fine_twice_is_a_hit() -> None:
    once = "I'd fix it before the opening rather than after. The team agreed."
    twice = once + " We trained on site rather than in a classroom."
    assert "rather_than" not in _kinds(once)
    assert "rather_than" in _kinds(twice)


def test_a_run_of_fragments_is_a_hit_but_one_short_sentence_is_not() -> None:
    one = "I counted every pallet that spring. It worked. The losses fell by half over the year."
    run = "I counted every pallet that spring. No shortcuts. No guesses. The losses fell by half."
    assert "fragments" not in _kinds(one)
    assert "fragments" in _kinds(run)


# ── plain writing passes ────────────────────────────────────────────────────────


def test_plain_letter_has_no_hits() -> None:
    body = (
        "I'm applying for the Operations Lead role. Your posting mentions a second depot "
        "opening next spring, and I opened one at my last employer in 2023.\n\n"
        "When we added the north site, late deliveries went up for about three months, "
        "mostly because the two sites used different cut-off times. I moved both to one "
        "schedule and met the night drivers every Tuesday until it settled. Late deliveries "
        "were back under two percent by the end of that year.\n\n"
        "I can start in March, and the drive between your sites is fine for me. I'm happy "
        "to talk whenever it suits you."
    )
    assert find_ai_cadence(_letter(body)) == []


def test_not_in_an_ordinary_sentence_is_not_a_hit() -> None:
    body = (
        "The old system did not track returns, so I added a column for them. "
        "We were not able to hire until May. It was a busy summer for the whole team."
    )
    assert find_ai_cadence(_letter(body)) == []


def test_header_and_signature_are_not_checked() -> None:
    # The header's own em-dash-free lines and the name line are skipped; a dash in
    # the title line must not count against the body.
    letter = "# Example Co | Lead — Night Shift\n\n" + HEADER.split("\n", 1)[1] + "I ran the depot.\n\nPat Example\n"
    assert find_ai_cadence(letter) == []
    assert letter_body(letter) == "I ran the depot."


# ── the documented gap ──────────────────────────────────────────────────────────


def test_known_gap_contrast_without_a_negation_word_is_not_caught() -> None:
    """Pinned gap (#1478): an antithesis with no "not" passes the check.

    The prompt's ban list carries this shape; the code check does not. If this
    test starts failing because the check learned the shape, update the docs
    and flip the assertion.
    """
    body = (
        "Signing the contract is the easy part. The harder part happens on an ordinary "
        "morning at the depot, months later."
    )
    assert "contrast" not in _kinds(body)


# ── the revision note ───────────────────────────────────────────────────────────


def test_revision_note_quotes_each_flagged_sentence_and_names_its_shape() -> None:
    hits = find_ai_cadence(_letter("The audit wasn't a formality. It was the whole job. I'd welcome a conversation."))
    note = revision_note(hits)
    assert "The audit wasn't a formality." in note
    assert "I'd welcome a conversation." in note
    assert "from the start" in note
    # Each sentence is listed once even when two shapes match it.
    assert note.count("I'd welcome a conversation.") == 1


# ── the flag file ───────────────────────────────────────────────────────────────


def test_flag_lines_drop_out_as_the_user_rewrites_them(tmp_path) -> None:
    from findajob.prep.letter_voice import flag_path, remaining_flagged_lines, write_flag

    cover = tmp_path / "TST Cover Letter - Co - Role - 20270105-120000.md"
    cover.write_text(_letter("The audit wasn't a formality. It was the whole job. I'd welcome a conversation."))
    write_flag(cover, find_ai_cadence(cover.read_text()))
    assert flag_path(cover).name.startswith(".")
    assert remaining_flagged_lines(cover) == ["The audit wasn't a formality.", "I'd welcome a conversation."]

    cover.write_text(_letter("The audit took a month. I'd welcome a conversation."))
    assert remaining_flagged_lines(cover) == ["I'd welcome a conversation."]


@pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"lines": "x"}', '{"lines": [3, ""]}'])
def test_a_malformed_flag_reads_as_no_flag(tmp_path, content: str) -> None:
    from findajob.prep.letter_voice import flag_path, remaining_flagged_lines

    cover = tmp_path / "c.md"
    cover.write_text("x")
    flag_path(cover).write_text(content)
    assert remaining_flagged_lines(cover) == []


def test_no_flag_file_reads_as_no_flag(tmp_path) -> None:
    from findajob.prep.letter_voice import remaining_flagged_lines

    cover = tmp_path / "c.md"
    cover.write_text("x")
    assert remaining_flagged_lines(cover) == []


# ── review findings (#1478 Opus review) ─────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        "I ran the depot for four years and kept it on schedule.\n\nThank you. Best regards,",
        "I ran the depot for four years and kept it on schedule.\n\nThank you.\n\nSincerely,",
        "I live in Denver. I can relocate. The move would take about a month.",
        "I worked with Dr. Smith at the U.S. plant for three years on the packaging line.",
        "I ran the depot for four years.\n\nThanks again.\n\nYes, I can start in March.",
    ],
)
def test_ordinary_closes_logistics_and_abbreviations_are_not_fragments(body: str) -> None:
    assert "fragments" not in _kinds(body)


def test_abbreviations_do_not_split_a_flagged_sentence() -> None:
    hits = find_ai_cadence(_letter("At the U.S. plant, the audit wasn't a formality. It was the whole job."))
    assert [h.sentence for h in hits if h.kind == "contrast"] == ["At the U.S. plant, the audit wasn't a formality."]


def test_a_plain_didnt_sentence_followed_by_a_long_one_is_not_a_reveal() -> None:
    body = "We didn't have budget for a new line in 2020. So we rebuilt the old one, as most plants do."
    assert "reveal" not in _kinds(body)


def test_a_quoted_testimonial_in_italics_is_not_checked() -> None:
    body = (
        "A former manager put it this way: *She isn't a planner — she's the plan.* I took that as my job description."
    )
    assert _kinds(body) == []


def test_known_tradeoff_a_gerund_after_was_not_counts_as_a_contrast() -> None:
    """Pinned trade-off (#1478): gerunds are kept so "isn't staying ... They're living" is caught.

    The price is this plain narrative counting too; it costs one rewrite.
    """
    assert "contrast" in _kinds("The line was not running when I arrived. It was down for a retool.")


def test_a_flagged_sentence_with_italics_is_quoted_as_the_letter_has_it(tmp_path) -> None:
    """Re-look finding: the stored sentence must be findable in the letter, so the page can show it."""
    from findajob.prep.letter_voice import remaining_flagged_lines, write_flag

    cover = tmp_path / "c.md"
    flagged = "As *the plant manager* saw it, the role wasn't paperwork."
    cover.write_text(_letter(f"{flagged} It was the core of how the plant runs every day."))
    hits = find_ai_cadence(cover.read_text())
    assert [h.sentence for h in hits if h.kind == "contrast"] == [flagged]
    write_flag(cover, hits)
    assert remaining_flagged_lines(cover) == [flagged]


@pytest.mark.parametrize(
    "body",
    ["I'm available immediately. Thank you.", "I can relocate. I live nearby. The drive is short and easy."],
)
def test_two_short_plain_sentences_are_not_fragments(body: str) -> None:
    assert "fragments" not in _kinds(f"I ran the depot for four years and kept it on schedule.\n\n{body}")


def test_three_short_sentences_in_a_row_are_fragments() -> None:
    assert "fragments" in _kinds("We counted every pallet. No shortcuts. No guesses. Just counts. It took a week.")
