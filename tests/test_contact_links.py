"""Contact links in a resume (#1646): each address gets one whole link, and a link that is there stays."""

from __future__ import annotations

import time

import pytest

from findajob.prep.docx_postprocess import _linkify_contact_info

WWW = "https://www.linkedin.com/in/jane-doe"

LINKED = [
    "[alice@example.com](mailto:alice@example.com)",
    "[first.last@example.com](mailto:first.last@example.com)",
    "[first-last@example.com](mailto:first-last@example.com)",
    "[first+jobs@example.com](mailto:first+jobs@example.com)",
    "[Email: first.last@example.com](mailto:first.last@example.com)",
    "[[work] first.last@example.com](mailto:first.last@example.com)",
    "[linkedin.com/in/jane-doe](https://linkedin.com/in/jane-doe)",
    f"[LinkedIn]({WWW})",
    f"[www.linkedin.com/in/jane-doe]({WWW})",
    f"[{WWW}]({WWW})",
    "[Portfolio](https://example.com/a_(b)?mail=first.last@example.com)",
    "<first.last@example.com>",
    f"<{WWW}>",
]

BARE = [
    ("alice@example.com", "mailto:alice@example.com"),
    ("first.last@example.com", "mailto:first.last@example.com"),
    ("first-last@example.com", "mailto:first-last@example.com"),
    ("first+jobs@mail.example.co.uk", "mailto:first+jobs@mail.example.co.uk"),
    ("linkedin.com/in/jane-doe", "https://linkedin.com/in/jane-doe"),
    ("https://linkedin.com/in/jane-doe", "https://linkedin.com/in/jane-doe"),
    ("www.linkedin.com/in/jane-doe", WWW),
    (WWW, WWW),
    (f"{WWW}/", f"{WWW}/"),
    ("uk.linkedin.com/in/jane-doe", "https://uk.linkedin.com/in/jane-doe"),
    ("linkedin.com/in/zoë-doe?a=b", "https://linkedin.com/in/zoë-doe?a=b"),
]


@pytest.mark.parametrize("link", LINKED)
def test_a_link_that_is_there_stays_as_it_is(link: str) -> None:
    line = f"555-0100 | {link} | Barstow, CA"
    assert _linkify_contact_info(line) == line


@pytest.mark.parametrize(("address", "target"), BARE)
@pytest.mark.parametrize("around", ["{}", "Contact: {}.", "**{}** | Barstow, CA", "({}), 555-0100"])
def test_a_bare_address_gets_one_whole_link(address: str, target: str, around: str) -> None:
    once = _linkify_contact_info(around.format(address))
    assert once == around.format(f"[{address}]({target})")
    assert _linkify_contact_info(once) == once  # each save of an edited resume runs it again


@pytest.mark.parametrize("sep", ["·", "•", ",", ";", "—", "|"])
def test_a_separator_with_no_spaces_ends_an_address(sep: str) -> None:
    line = f"linkedin.com/in/jane-doe/{sep}first.last@example.com{sep}https://example.com/work{sep}a@example.com"
    assert _linkify_contact_info(line) == (
        f"[linkedin.com/in/jane-doe/](https://linkedin.com/in/jane-doe/){sep}"
        f"[first.last@example.com](mailto:first.last@example.com){sep}https://example.com/work{sep}"
        "[a@example.com](mailto:a@example.com)"
    )


def test_a_whole_contact_line() -> None:
    line = f"555-0100 | first.last@example.com | [LinkedIn]({WWW}) | www.linkedin.com/in/jane-doe"
    assert _linkify_contact_info(line) == (
        "555-0100 | [first.last@example.com](mailto:first.last@example.com) "
        f"| [LinkedIn]({WWW}) | [www.linkedin.com/in/jane-doe]({WWW})"
    )


@pytest.mark.parametrize(
    "text",
    [
        "https://example.com/?mail=first.last@example.com",
        "https://mobile.linkedin.com/in/jane-doe",
        "linkedin.com/company/example",
        "Cut cost by 40% @ two sites. Led A/B tests.",
        "o'brien@example.com",  # linked from the b on, it would open a wrong address
        "josé.last@example.com",
        "first\\_last@example.com",
    ],
)
def test_other_text_stays_as_it_is(text: str) -> None:
    assert _linkify_contact_info(text) == text


@pytest.mark.parametrize(
    "broken",
    [
        "[first.last@example.com](mailto:first[.last@example.com](mailto:.last@example.com))",
        "[LinkedIn](https://www.[linkedin.com/in/jane-doe](https://linkedin.com/in/jane-doe))",
        "[www.[linkedin.com/in/jane-do](https://linkedin.com/in/jane-do)e]"
        "(https://www.[linkedin.com/in/jane-doe](https://linkedin.com/in/jane-doe))",
        "https://www.[linkedin.com/in/jane-doe](https://linkedin.com/in/jane-doe)",
    ],
)
def test_a_link_broken_by_an_older_version_gets_no_worse(broken: str) -> None:
    assert _linkify_contact_info(broken) == broken


@pytest.mark.parametrize("unit", ["a", "a.", "a-", "www.", "[", "[a](", "<a", "a@"])
def test_long_text_with_no_break_is_read_quickly(unit: str) -> None:
    text = (unit * 20_000)[:20_000]
    start = time.process_time()
    assert _linkify_contact_info(text) == text
    assert time.process_time() - start < 5  # about 0.1 s; trying again at every letter takes far longer
