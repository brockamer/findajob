"""#1512: the deterministic layout of a posting's stored text.

``format_plain`` never drops, adds or changes a word. These tests pin that on every
fixture, then pin the layout each source family should get.
"""

from __future__ import annotations

import pytest

from findajob.classification import is_fetch_placeholder
from findajob.posting_format import (
    Heading,
    ListBlock,
    Para,
    format_plain,
    source_text,
    tokens,
)
from tests.test_posting_fixtures import NAMES, PANDOC_NAMES, read


def block_tokens(blocks: list) -> list[str]:
    parts: list[str] = []
    for b in blocks:
        if isinstance(b, ListBlock):
            parts.extend(b.items)
        else:
            parts.append(b.text)
    return tokens("\n".join(parts))


def blocks_of(name: str) -> list:
    return format_plain(source_text(read(name, ".txt")))


@pytest.mark.parametrize("name", NAMES)
def test_every_word_is_kept_in_order(name: str) -> None:
    src = source_text(read(name, ".txt"))
    blocks = format_plain(src)
    assert blocks
    assert block_tokens(blocks) == tokens(src)


@pytest.mark.parametrize("name", PANDOC_NAMES)
def test_wrapped_lines_are_joined(name: str) -> None:
    blocks = blocks_of(name)
    texts = [b.text for b in blocks if not isinstance(b, ListBlock)]
    texts += [i for b in blocks if isinstance(b, ListBlock) for i in b.items]
    assert texts
    for text in texts:
        assert "\n" not in text
    # A pandoc paragraph is 72 columns wide: after the join no long paragraph is left ending mid-sentence.
    for b in blocks:
        if isinstance(b, Para) and len(b.text) > 72:
            assert b.text.rstrip()[-1] in ".!?)", b.text[-40:]


@pytest.mark.parametrize("name", ["greenhouse_json", "ashby_json"])
def test_a_label_before_a_list_is_a_heading_followed_by_the_list(name: str) -> None:
    blocks = blocks_of(name)
    i = next(i for i, b in enumerate(blocks) if b == Heading("What you will do"))
    nxt = blocks[i + 1]
    assert isinstance(nxt, ListBlock)
    assert not nxt.ordered
    assert len(nxt.items) == 5


def test_a_numbered_list_is_ordered() -> None:
    blocks = blocks_of("ashby_json")
    ordered = [b for b in blocks if isinstance(b, ListBlock) and b.ordered]
    assert len(ordered) == 1
    assert len(ordered[0].items) == 3
    assert ordered[0].items[0].startswith("Every shift starts")
    assert ordered[0].start == 1


@pytest.mark.parametrize("name", ["linkedin_api", "indeed_inline"])
def test_one_paragraph_per_line_and_bullets_become_items(name: str) -> None:
    blocks = blocks_of(name)
    lists = [b for b in blocks if isinstance(b, ListBlock)]
    assert len(lists) >= 3
    for lst in lists:
        for item in lst.items:
            assert not item.startswith(("•", "*", "-"))
    # Sentences the source put on separate lines stay separate paragraphs.
    paras = [b.text for b in blocks if isinstance(b, Para)]
    assert "Pay: $62,000 to $78,000 a year, based on experience." in paras or any(
        p.startswith("Pay: $18.50") for p in paras
    )
    for p in paras:
        assert "\n" not in p


def test_linkedin_label_lines_before_bullets_are_headings() -> None:
    blocks = blocks_of("linkedin_api")
    assert Heading("Responsibilities:") in blocks
    assert Heading("Qualifications:") in blocks
    assert Heading("Benefits:") in blocks


def test_indeed_labels_inside_one_block_end_the_previous_list() -> None:
    blocks = blocks_of("indeed_inline")
    benefits = blocks.index(Heading("Benefits:"))
    assert blocks[benefits + 1] == ListBlock(False, ("Health insurance", "Paid time off", "Retirement plan"))
    schedule = blocks.index(Heading("Schedule:"))
    assert blocks[schedule + 1] == ListBlock(False, ("Monday to Friday", "7:00 AM to 3:30 PM"))


def test_hn_header_line_is_a_paragraph_and_lists_follow_their_labels() -> None:
    blocks = blocks_of("hn_whoishiring")
    assert isinstance(blocks[0], Para)
    assert blocks[0].text.startswith("Bright Bench | Operations Analyst")
    assert Heading("You would:") in blocks
    assert Heading("You should have:") in blocks


def test_manual_paste_normalises_crlf_and_tabs() -> None:
    raw = read("manual_paste", ".txt")
    assert "\r" in raw
    blocks = format_plain(source_text(raw))
    for b in blocks:
        text = "\n".join(b.items) if isinstance(b, ListBlock) else b.text
        assert "\r" not in text
        assert "\t" not in text
        assert "\xa0" not in text
    lists = [b for b in blocks if isinstance(b, ListBlock)]
    # The tab-indented bullets and the star bullets are one list.
    assert lists[0].items[0] == "Turn open orders into a weekly work plan for the cutting, bending and welding shops"
    assert "Run the Friday review of late orders with the shop leads" in lists[0].items
    assert len(lists[0].items) == 5


def test_html_fallback_keeps_its_list_items_as_list_items() -> None:
    blocks = blocks_of("html_fallback")
    lists = [b for b in blocks if isinstance(b, ListBlock)]
    assert [len(b.items) for b in lists] == [4, 4]


def test_html_fallback_source_text_strips_tags_and_scripts() -> None:
    raw = read("html_fallback", ".txt")
    assert "<script" in raw
    src = source_text(raw)
    for gone in ("<p>", "</p>", "<li>", "<script", "<style", "<iframe", "<img", "onclick", "onerror", "javascript:"):
        assert gone not in src
    for gone in ("do not show this", "alert", "stealCookies", "applyNow", "color: red", "ads.example.test"):
        assert gone not in src
    assert "Shipping & Receiving focus" in src  # entities are decoded
    assert "(<5 minute walk" in src
    assert "- Run weekly safety walks in both warehouses and the yard." in src.splitlines()
    assert "p" not in tokens(src)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n  ",
        "[No description available]",
        "[No URL available]",
        "[ERROR fetching JD: URL not allowed]",
        "[LinkedIn JD unavailable — no api_id or get request failed]",
    ],
)
def test_empty_text_and_placeholders_give_no_blocks(text: str) -> None:
    assert format_plain(text) == []
    assert format_plain(source_text(text)) == []


def test_the_posting_layout_uses_the_one_fetch_stand_in_detector() -> None:
    # #1519: the same answer as the scorer, the job page and prep. No length cap: a long,
    # multi-line fetch error is still a stand-in, not a posting.
    long_error = "[ERROR fetching JD: HTTP 500\n" + "upstream said no. " * 40 + "]"
    assert len(long_error) > 300
    for text in ("[No description available]", "  [ERROR fetching JD: HTTP 403]\n", long_error):
        assert is_fetch_placeholder(text)
        assert format_plain(source_text(text)) == []
    real = "[Remote] Inventory Planner wanted for a busy warehouse team."
    assert not is_fetch_placeholder(real)
    assert format_plain(real) != []


def test_a_short_location_line_alone_is_not_a_heading() -> None:
    assert format_plain("Remote, US") == [Para("Remote, US")]


def test_a_label_and_value_line_is_not_a_heading() -> None:
    blocks = format_plain("Location: Denver, Colorado\n\nThe role is on site five days a week.")
    assert blocks[0] == Para("Location: Denver, Colorado")


def test_two_short_lines_in_a_row_make_one_heading_at_most() -> None:
    blocks = format_plain("Apply now\n\nOverview\n\nWe run a warehouse and need a planner to help us.")
    assert blocks[0] == Para("Apply now")
    assert blocks[1] == Heading("Overview")


def test_an_all_caps_line_is_a_heading() -> None:
    assert format_plain("RESPONSIBILITIES") == [Heading("RESPONSIBILITIES")]


def test_a_year_at_the_start_of_a_line_is_not_a_list_marker() -> None:
    blocks = format_plain("1986. A good year for the company.")
    assert blocks == [Para("1986. A good year for the company.")]
    assert block_tokens(blocks) == tokens("1986. A good year for the company.")


def test_text_that_looks_like_markup_stays_text() -> None:
    blocks = format_plain("Requires <5 years & 2+ certs\n\n# not a heading mark\n\n- [link](x)")
    assert block_tokens(blocks) == tokens("Requires <5 years & 2+ certs\n\n# not a heading mark\n\n- [link](x)")


def test_hard_wrap_rule_does_not_join_sentence_per_line_text() -> None:
    src = "First sentence here.\nSecond sentence here.\nThird one."
    assert [b.text for b in format_plain(src)] == ["First sentence here.", "Second sentence here.", "Third one."]


def test_hard_wrapped_block_is_joined() -> None:
    src = (
        "Example Co runs regional distribution centers that supply grocery and\n"
        "household goods to independent stores. We are a team of about 400 people\n"
        "who care about getting the right product to the right shelf on time."
    )
    blocks = format_plain(src)
    assert len(blocks) == 1
    assert isinstance(blocks[0], Para)
    assert "\n" not in blocks[0].text
    assert blocks[0].text.startswith("Example Co runs regional distribution centers that supply grocery and household")


def test_source_text_of_plain_text_only_normalises_line_ends() -> None:
    assert source_text("  Line one\r\nLine two\r\n\r\n") == "Line one\nLine two"
    assert source_text(None) == ""


def test_source_text_leaves_text_with_one_angle_bracket_tag_alone() -> None:
    text = "Use the <b>big</b> button and a <p> sign.\nTwo lines."
    assert source_text(text) == text


def test_tokens_ignore_markers_case_and_backslashes() -> None:
    assert tokens("1. Build the plan") == tokens("- build the PLAN") == ["build", "the", "plan"]
    assert tokens("RESPONSIBILITIES") == tokens("## Responsibilities", strip_headings=True)
    assert tokens("shift\\'s") == ["shift's"]
    assert tokens("Dock & Yard") == ["dock", "yard"]
    assert tokens("shift’s output") == ["shift’s", "output"]


def test_a_line_after_an_item_continues_it_only_when_it_is_indented_or_lowercase() -> None:
    blocks = format_plain(
        "- first item that runs\n  on to a second line\n- second item\nand a third line\nNew paragraph here"
    )
    assert blocks == [
        ListBlock(False, ("first item that runs on to a second line", "second item and a third line")),
        Para("New paragraph here"),
    ]


def test_mid_length_sentences_one_per_line_are_not_joined_as_a_wrapped_block() -> None:
    src = (
        "Pay: $62,000 to $78,000 a year, based on experience.\n"
        "Location: Milwaukee, Wisconsin. On site.\n"
        "We are an equal opportunity employer."
    )
    assert len(format_plain(src)) == 3
