"""#1512: the guard that decides whether a model's tidied posting may replace the plain layout.

The guard is deterministic. It accepts layout changes (joined lines, new headings and
list markers, whole leftover lines dropped) and rejects anything that adds, changes,
reorders or partly deletes a word.
"""

from __future__ import annotations

import time

import pytest

from findajob.posting_format import (
    MAX_MIDDLE_DROP_TOKENS,
    MIN_KEPT_SHARE,
    check_tidy,
    source_text,
    tokens,
)
from tests.test_posting_fixtures import NAMES, read

BODY = """About the role

We plan the weekly stock levels for four warehouses and we need a planner to help us.

What you will do

- Build the weekly plan for each warehouse and publish it every Monday morning.
- Call suppliers when a delivery will be late and tell the buying team the same day.
- Keep item data accurate, including lead times, case sizes and the supplier's name.

Apply now

What you bring

- Three or more years of planning work in a busy warehouse or distribution centre.
- Clear writing and a calm voice on the phone when a shipment is late for a store.
- This role does not sponsor visas for any candidate at this time, so please check first.

Pay and benefits

The pay range is $68,000 to $84,000 a year, depending on experience. We offer health cover,
a retirement plan with a company match, and twenty days of paid time off each year.
"""


def reason_of(source: str, md: str) -> str:
    result = check_tidy(source, md)
    assert not result.ok
    return result.reason


@pytest.mark.parametrize("name", NAMES)
def test_every_fixture_tidy_copy_is_accepted(name: str, capsys: pytest.CaptureFixture[str]) -> None:
    source = source_text(read(name, ".txt"))
    result = check_tidy(source, read(name, ".tidy.md"))
    assert result.ok, (name, result)
    assert result.reason == ""
    assert MIN_KEPT_SHARE <= result.kept_share <= 1.0
    print(f"{name}: kept_share={result.kept_share:.3f}")


def test_the_chrome_fixture_drops_leading_and_trailing_lines_only() -> None:
    source = source_text(read("fetched_page", ".txt"))
    result = check_tidy(source, read("fetched_page", ".tidy.md"))
    assert result.ok
    assert 0.6 <= result.kept_share < 0.95


@pytest.mark.parametrize("name", NAMES)
def test_the_unchanged_source_is_accepted(name: str) -> None:
    source = source_text(read(name, ".txt"))
    result = check_tidy(source, source)
    assert result.ok, (name, result)
    assert result.kept_share == 1.0


def test_a_list_marker_swap_is_accepted() -> None:
    source = "Steps\n1. Open the door\n2. Check the load\n3. Sign the sheet for the driver\n"
    md = "## Steps\n\n- Open the door\n- Check the load\n- Sign the sheet for the driver\n"
    assert check_tidy(source, md).ok


def test_joining_wrapped_lines_is_accepted() -> None:
    source = "We plan the weekly stock levels for four warehouses and\nwe need a planner to help us do that well.\n"
    md = "We plan the weekly stock levels for four warehouses and we need a planner to help us do that well.\n"
    assert check_tidy(source, md).ok


def test_a_heading_mark_is_accepted_and_a_case_change_is_not() -> None:
    source = "RESPONSIBILITIES\n- Build the weekly plan for each warehouse and publish it.\n"
    md = "## RESPONSIBILITIES\n\n- Build the weekly plan for each warehouse and publish it.\n"
    assert check_tidy(source, md).ok
    assert reason_of(source, md.replace("## RESPONSIBILITIES", "## Responsibilities")) == "added_or_moved"


def test_a_line_may_be_cut_at_a_word_and_inline_dashes_are_layout() -> None:
    source = "What you will do - Answer the questions by email and chat - Find the cause of it\n"
    md = "## What you will do\n\n- Answer the questions by email and chat\n- Find the cause of it\n"
    assert check_tidy(source, md).ok


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("<5 years", ">5 years"),
        ("$68,000", "\u20ac68,000"),
        ("C++", "C#"),
        ("1.5", "1-5"),
        ("Monday", "monday"),
    ],
)
def test_a_changed_character_is_rejected(old: str, new: str) -> None:
    source = (
        "You need <5 years of work with C++ on a 1.5 year plan.\n"
        "Pay is $68,000 and the plan is published every Monday morning.\n"
    )
    assert old in source
    assert reason_of(source, source.replace(old, new)) == "added_or_moved"


def test_an_added_number_prefix_is_rejected() -> None:
    plain = "Open the door for the driver\nCheck the load against the sheet\n"
    assert reason_of(plain, "99. Open the door for the driver\nCheck the load against the sheet\n") == "added_or_moved"


@pytest.mark.parametrize("wrap", ["~~{}~~", "**{}**"])
def test_a_wrapper_around_a_word_is_rejected(wrap: str) -> None:
    md = BODY.replace("calm voice", wrap.format("calm voice"))
    assert reason_of(BODY, md) == "added_or_moved"


def test_the_tail_of_a_wrapped_paragraph_dropped_mid_text_is_rejected() -> None:
    source = (
        "Intro line that stays in the text of this posting for the reader.\n\n"
        "We need a planner who has worked with suppliers and a degree is\nnot required.\n\n"
        "Closing line that stays in the text of this posting for the reader.\n"
    )
    md = source.replace("\nnot required.", "")
    assert reason_of(source, md) == "long_middle_deletion"


def test_an_output_cut_short_in_a_line_is_a_partial_line() -> None:
    assert reason_of(BODY, BODY.rsplit(" and", 1)[0] + "\n") == "partial_line"


def test_the_plain_body_with_a_button_dropped_mid_text_is_accepted() -> None:
    md = BODY.replace("Apply now\n\n", "")
    result = check_tidy(BODY, md)
    assert result.ok, result
    assert result.kept_share > 0.95


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("a planner to help us", "a very good planner to help us"),
        ("calm voice", "calm, warm voice"),
        ("distribution centre", "distribution center"),
        ("lead times", "lead-time"),
        ("retirement plan with a company match", "retirement plan with a company match and bonus"),
    ],
)
def test_an_added_or_changed_word_is_rejected(old: str, new: str) -> None:
    assert old in BODY
    assert reason_of(BODY, BODY.replace(old, new)) == "added_or_moved"


def test_a_fixed_typo_is_rejected() -> None:
    source = "We will recieve the goods and check them against the order sheet before we sign for them.\n"
    md = "We will receive the goods and check them against the order sheet before we sign for them.\n"
    assert reason_of(source, md) == "added_or_moved"


def test_an_ampersand_turned_into_and_is_rejected() -> None:
    source = "You will work with the Shipping & Receiving team on the dock every day of the week.\n"
    md = "You will work with the Shipping and Receiving team on the dock every day of the week.\n"
    assert reason_of(source, md) == "added_or_moved"


def test_two_sentences_swapped_is_rejected() -> None:
    source = "The first sentence says the dock opens at six. The second sentence says the dock closes at four.\n"
    md = "The second sentence says the dock closes at four. The first sentence says the dock opens at six.\n"
    assert reason_of(source, md) == "added_or_moved"


def test_a_duplicated_word_is_rejected() -> None:
    assert reason_of(BODY, BODY.replace("for four warehouses", "for for four warehouses")) == "added_or_moved"


def test_a_whole_paragraph_repeated_is_rejected() -> None:
    assert reason_of(BODY, BODY + "\n" + BODY.splitlines()[2] + "\n") == "added_or_moved"


def test_deleting_one_word_from_a_line_is_rejected() -> None:
    md = BODY.replace("This role does not sponsor visas", "This role does sponsor visas")
    assert reason_of(BODY, md) == "added_or_moved"


def test_a_long_line_deleted_mid_text_is_rejected() -> None:
    line = "- This role does not sponsor visas for any candidate at this time, so please check first.\n"
    assert len(tokens(line)) > MAX_MIDDLE_DROP_TOKENS
    assert reason_of(BODY, BODY.replace(line, "")) == "long_middle_deletion"


def test_a_short_button_deleted_mid_text_is_accepted() -> None:
    assert check_tidy(BODY, BODY.replace("Apply now\n", "")).ok


def test_long_lines_may_be_deleted_before_the_first_and_after_the_last_kept_line() -> None:
    menu = "Home Jobs Life at the company Benefits Sign in and see all of the other jobs we have open right now\n\n"
    footer = (
        "\nPrivacy policy and terms of use. Copyright the company. All rights reserved by the company, worldwide.\n"
    )
    source = menu + BODY + footer
    result = check_tidy(source, BODY)
    assert result.ok, result
    assert result.kept_share >= MIN_KEPT_SHARE


def test_half_the_text_deleted_is_rejected() -> None:
    lines = BODY.splitlines()
    md = "\n".join(lines[: len(lines) // 2]) + "\n"
    result = check_tidy(BODY, md)
    assert not result.ok
    assert result.reason == "too_much_removed"
    assert result.kept_share < MIN_KEPT_SHARE


@pytest.mark.parametrize(
    "addition",
    [
        "See the [job guide](https://example.test/guide) for more.",
        "![a picture](https://example.test/x.png)",
        "Use the <b>big</b> button.",
        "</p>",
        "<!-- a comment -->",
        "| a | b |",
        "> a quoted line",
        "```",
    ],
)
def test_markup_in_the_output_is_rejected(addition: str) -> None:
    assert reason_of(BODY, BODY + "\n" + addition + "\n") == "markup"


def test_a_table_in_the_output_is_rejected() -> None:
    assert reason_of(BODY, "| Role | Pay |\n| --- | --- |\n| Planner | $68,000 |\n") == "markup"


def test_a_less_than_sign_before_a_number_is_not_markup() -> None:
    source = "Requires <5 years of experience in a busy warehouse and a clear, calm way of writing to buyers.\n"
    assert check_tidy(source, source).ok


@pytest.mark.parametrize("md", ["", "   \n\n  "])
def test_empty_output_is_rejected(md: str) -> None:
    result = check_tidy(BODY, md)
    assert not result.ok
    assert result.reason == "empty"
    assert result.kept_share == 0.0


def test_output_shorter_than_a_usable_posting_is_rejected() -> None:
    assert reason_of("Pay is high.\nBut long hours.\n", "Pay is high.") == "too_short"


def test_an_empty_source_is_rejected() -> None:
    assert reason_of("", "Some words in the output that were never in the source text.") == "empty_source"


def test_a_sixteen_thousand_character_posting_is_checked_quickly() -> None:
    source = source_text(read("fetched_page", ".txt"))
    source = (source + "\n\n") * 7
    source = source[:16000]
    started = time.perf_counter()
    result = check_tidy(source, source)
    assert time.perf_counter() - started < 0.5
    assert result.ok


def test_common_words_are_not_treated_as_junk() -> None:
    packed = "the " * 250
    source = "Menu items here now\n" + packed.strip() + "\nFooter notes here now\n"
    result = check_tidy(source, packed.strip() + "\n")
    assert result.ok, result
    assert result.kept_share > 0.9


def test_the_adversarial_repeated_word_case_returns_fast() -> None:
    source = "\n".join(" ".join(["a"] * 10) for _ in range(60)) + "\n"
    md = "\n".join(["a b"] * 300) + "\n"
    started = time.perf_counter()
    result = check_tidy(source, md)
    assert time.perf_counter() - started < 0.5
    assert not result.ok


def test_a_walk_that_costs_too_much_is_too_complex() -> None:
    # 400 long lines that each start like the output line but end differently: every one is tried and fails.
    source = "\n".join(" ".join(["x"] * 999 + ["y"]) for _ in range(400)) + "\n"
    md = " ".join(["x"] * 1000) + "\n"
    started = time.perf_counter()
    result = check_tidy(source, md)
    assert time.perf_counter() - started < 0.5
    assert result.reason == "too_complex"


def test_a_long_run_of_blank_lines_is_judged_quickly() -> None:
    """Model output padded with tens of thousands of newlines must not stall the markup check (#1512)."""
    import time

    from findajob.posting_format import check_tidy

    source = "About the role\n\nWe plan inventory for a regional warehouse and keep stock levels right."
    padded = "\n" * 50000 + source
    padded_spaces = " \n" * 50000 + source
    for md in (padded, padded_spaces):
        start = time.perf_counter()
        check_tidy(source, md)
        assert time.perf_counter() - start < 0.5


# --------------------------------------------------------------------------- #1519


SALARY = "Pay\n\nThe salary is 80,000 - 100,000 a year for this planner role, paid every two weeks.\n"


@pytest.mark.parametrize(
    "new",
    [
        "80,000 100,000",  # the dash dropped
        "80,000 — 100,000",  # an em dash swapped in
        "80,000 - - 100,000",  # an extra dash added
    ],
)
def test_a_dash_inside_a_line_is_a_word(new: str) -> None:
    assert check_tidy(SALARY, SALARY).ok
    assert reason_of(SALARY, SALARY.replace("80,000 - 100,000", new)) == "added_or_moved"


def test_an_added_dash_between_words_is_rejected() -> None:
    source = "Pay\n\nThe salary is 80,000 to 100,000 a year for this planner role, paid every two weeks.\n"
    assert reason_of(source, source.replace("80,000 to", "80,000 - to")) == "added_or_moved"


def test_an_inline_dash_turned_into_a_list_marker_is_layout_but_not_dropped() -> None:
    source = "What you will do - Answer the questions by email and chat - Find the cause of it\n"
    md = "## What you will do\n\nAnswer the questions by email and chat\n- Find the cause of it\n"
    assert reason_of(source, md) == "added_or_moved"


def test_a_leading_marker_on_its_own_line_is_still_layout() -> None:
    source = "Steps\n– Open the door for the driver\n• Check the load against the sheet\n"
    md = "## Steps\n\n- Open the door for the driver\n- Check the load against the sheet\n"
    assert check_tidy(source, md).ok


def test_a_bullet_may_not_become_a_numbered_item() -> None:
    source = "Steps\n- Open the door for the driver\n- Check the load against the sheet\n"
    md = "Steps\n\n1. Open the door for the driver\n2. Check the load against the sheet\n"
    assert reason_of(source, md) == "number_changed"


def test_a_numbered_item_may_not_change_its_number() -> None:
    source = "Steps\n1. Open the door for the driver\n2. Check the load against the sheet\n"
    assert check_tidy(source, source).ok
    assert check_tidy(source, source.replace("1. ", "1) ")).ok
    md = "Steps\n\n7. Open the door for the driver\n8. Check the load against the sheet\n"
    assert reason_of(source, md) == "number_changed"
    assert reason_of(source, source.replace("2. Check", "3. Check")) == "number_changed"


def test_renumbering_that_restores_the_source_lists_own_sequence_is_accepted() -> None:
    source = "Steps\n1. Open the door for the driver\n1. Check the load against the sheet\n1. Sign the sheet\n"
    md = "Steps\n\n1. Open the door for the driver\n2. Check the load against the sheet\n3. Sign the sheet\n"
    assert check_tidy(source, md).ok
    # A second list in the source starts its own sequence.
    two = source + "\nThen\n\n1. Close the door behind you\n1. Lock the gate on the way out\n"
    md_two = md + "\nThen\n\n1. Close the door behind you\n2. Lock the gate on the way out\n"
    assert check_tidy(two, md_two).ok
    # Continuing the first list's count into the second is not the source's sequence.
    restart = "Steps\n1. Open the door for the driver\n2. Check the load\n\n1. Sign the sheet\n2. Close up\n"
    assert check_tidy(restart, restart).ok
    assert reason_of(restart, restart.replace("\n1. Sign", "\n3. Sign").replace("2. Close", "4. Close")) == (
        "number_changed"
    )
    same_then_up = "Steps\n1. Open the door for the driver\n1. Check the load\n2. Sign the sheet\n"
    assert reason_of(same_then_up, same_then_up.replace("1. Check", "2. Check").replace("2. Sign", "3. Sign")) == (
        "number_changed"
    )
    back_down = "Steps\n1. Open the door for the driver\n2. Check the load\n1. Sign the sheet\n"
    assert reason_of(back_down, back_down.replace("1. Sign", "3. Sign")) == "number_changed"
    assert reason_of(two, md_two.replace("1. Close", "4. Close").replace("2. Lock", "5. Lock")) == "number_changed"


def test_an_output_word_cannot_pose_as_a_bullet() -> None:
    source = "Salary 80,000 - 100,000 per year - Remote work from anywhere in the country, paid twice a month.\n"
    md = "Salary 80,000 \x00 100,000 per year\n- Remote work from anywhere in the country, paid twice a month.\n"
    assert check_tidy(source, source.replace(" - Remote", "\n- Remote")).ok
    assert not check_tidy(source, md).ok
