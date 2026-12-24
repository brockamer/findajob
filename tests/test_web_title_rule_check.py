"""The Next steps card for a title rule that may hide good matches, and its two routes (#1474, Task 7).

Show and Keep are plain forms to ``POST /learned/title-rules/{id}/show`` and ``…/keep``. Every job here is
fictional. Rules are set through a rules file, never through the loader's cache.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader, scorer_prefilter, title_rule_narrow, user_rules
from findajob.web import learned, return_to
from findajob.web.app import create_app
from tests.job_page_seed import _connect, client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text
from tests.test_web_next_steps import (  # noqa: F401  # fixtures are used by name
    _clock,
    _config,
    _credit,
)
from tests.title_rule_seed import seed_check, seed_decision, seed_flagged, seed_narrowable, write_rules

# ruff: noqa: F811 - the imported fixtures are named again as test arguments

CATEGORY = "operator_added"
SHIFT = r"\bshift\s+supervisor\b"
FRONT = r"\bfront\s+desk\b"
RID = user_rules.rule_id(CATEGORY, SHIFT)
SHOWN = "Done. New jobs like these will show again."
KEPT = "OK, they stay hidden. findajob will ask again only if more good matches turn up."


GOOD: dict[str, object] = {
    "relevance_score": 8,
    "interview_likelihood": 7,
    "strengths_alignment": "Ran shipping for two sites.",
    "industry_sector": "",
    "comp_estimate": "",
    "ai_notes": "Looks right",
    "score_status": "scored",
    "score_flag_reason": "",
    "remote_status": "Unknown",
    "scored_by": "llm",
    "company_tier": "unknown",
}


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def rules_path(_config: dict[str, Path]) -> Path:
    return _config["ceiling"].parent / "prefilter_rules.yaml"


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _no_redirects(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _decisions(base: Path) -> list[tuple[str, str, str]]:
    conn = _connect(base)
    try:
        return [tuple(r) for r in conn.execute("SELECT category, pattern, decision FROM title_rule_decisions")]
    finally:
        conn.close()


def test_show_from_next_steps_answers_with_the_count(
    base: Path, rules_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_rules(rules_path, SHIFT)
    monkeypatch.setattr(user_rules, "request_remove_title_rule", lambda db, rid: user_rules.TitleRuleRemoval("done", 2))
    r = _no_redirects(base).post(f"/learned/title-rules/{RID}/show", data={"next": "next"})
    assert r.status_code == 303 and r.headers["location"] == "/next/?done=rule_shown&n=2"


@pytest.mark.parametrize(
    "n,text",
    [
        ("2", "Done. New jobs like these will show again, and the 2 good matches are back on your list."),
        ("1", "Done. New jobs like these will show again, and the good match is back on your list."),
        ("0", SHOWN),
        ("abc", SHOWN),
        ("99999", SHOWN),
    ],
)
def test_the_show_notice_on_next_and_learned(client: TestClient, n: str, text: str) -> None:
    for page in ("/next/", "/learned/"):
        html = client.get(f"{page}?done=rule_shown&n={n}").text
        assert_plain(html)
        body = visible_text(html)
        assert text in body and "abc" not in body and "99999" not in body
        if n in ("0", "abc", "99999"):
            assert "good match" not in body


def test_the_notice_needs_done_not_the_error_parameter(client: TestClient) -> None:
    html = client.get("/next/?action_error=rule_shown&n=2").text
    assert_plain(html)
    body = visible_text(html)
    assert "will show again" not in body


def test_show_removes_the_rule_and_restores_its_matches(base: Path, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT, FRONT)
    seed_flagged(base, SHIFT)
    job_id = seed_job(
        base,
        fingerprint="restore1",
        url="https://example.org/restore1",
        stage="scored",
        title="Night Shift Supervisor",
        company="Example Corp",
        relevance_score=1,
        scored_by="prefilter_stage1",
        ai_notes=scorer_prefilter.TITLE_REJECT_NOTE_PREFIX + " a rule",
        raw_jd_text="Coordinate weekly deliveries across two warehouses and keep the floor staffed each night.",
    )
    conn = _connect(base)
    try:
        seed_check(conn, job_id, (CATEGORY, SHIFT), 8, datetime.now(UTC), result=GOOD)
    finally:
        conn.close()
    r = _no_redirects(base).post(f"/learned/title-rules/{RID}/show", data={"next": "next"})
    assert r.status_code == 303 and r.headers["location"] == "/next/?done=rule_shown&n=1"
    conn = _connect(base)
    try:
        assert conn.execute("SELECT relevance_score FROM jobs WHERE id = ?", (job_id,)).fetchone()[0] == 8
    finally:
        conn.close()
    assert SHIFT not in rules_path.read_text(encoding="utf-8") and FRONT in rules_path.read_text(encoding="utf-8")


def test_keep_records_the_decision_and_says_so(base: Path, client: TestClient, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT)
    seed_flagged(base, SHIFT)
    r = _no_redirects(base).post(f"/learned/title-rules/{RID}/keep", data={"next": "next"})
    assert r.status_code == 303 and r.headers["location"] == "/next/?done=rule_kept"
    assert _decisions(base) == [(CATEGORY, SHIFT, "kept")]
    assert SHIFT in rules_path.read_text(encoding="utf-8")
    page = client.get("/next/?done=rule_kept")
    assert_plain(page.text)
    assert KEPT in visible_text(page.text)
    after = client.get("/next/").text
    assert_plain(after)
    assert "A rule may be hiding jobs you'd want" not in visible_text(after)


def test_a_gone_rule_says_it_was_already_undone(base: Path, rules_path: Path) -> None:
    write_rules(rules_path, FRONT)
    other = user_rules.rule_id(CATEGORY, SHIFT)
    for action in ("show", "keep"):
        r = _no_redirects(base).post(f"/learned/title-rules/{other}/{action}", data={"next": "next"})
        assert r.status_code == 303 and r.headers["location"] == "/next/?action_error=rule_gone"
    gone = _no_redirects(base).get("/next/?action_error=rule_gone").text
    assert_plain(gone)
    assert "That rule was already undone." in visible_text(gone)
    assert _decisions(base) == []


@pytest.mark.parametrize("action", ["show", "keep"])
@pytest.mark.parametrize("bad", ["abc", "0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0"])
def test_a_malformed_id_is_404(base: Path, action: str, bad: str) -> None:
    r = _no_redirects(base).post(f"/learned/title-rules/{bad}/{action}", data={"next": "next"})
    assert r.status_code == 404


@pytest.mark.parametrize("next_value", ["", "learned", "https://evil.example/", "/next/", "NEXT", "next "])
def test_next_learned_and_garbage_next_go_to_learned(base: Path, rules_path: Path, next_value: str) -> None:
    write_rules(rules_path, FRONT)
    unknown = RID  # not in the file: answers the gone error, to the page the form names
    r = _no_redirects(base).post(f"/learned/title-rules/{unknown}/keep", data={"next": next_value})
    assert r.status_code == 303 and r.headers["location"] == "/learned/?action_error=rule_gone"


def test_show_without_next_goes_to_learned_with_the_count(base: Path, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT)
    r = _no_redirects(base).post(f"/learned/title-rules/{RID}/show")
    assert r.status_code == 303 and r.headers["location"] == "/learned/?done=rule_shown&n=0"


def test_the_card_on_the_page_is_plain_and_shows_no_pattern(base: Path, client: TestClient, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT)
    seed_flagged(base, SHIFT)
    html = client.get("/next/").text
    text = visible_text(html)
    assert "A rule may be hiding jobs you'd want" in text
    assert "Show these jobs again" in text and "Keep hiding them" in text
    assert "and 2 looked like good matches." in text
    assert "\\b" not in html and "shift\\s" not in html and "We " not in text
    assert f"/learned/title-rules/{RID}/show" in html and f"/learned/title-rules/{RID}/keep" in html
    assert_plain(html)


def test_a_rule_the_user_decided_is_not_on_the_page(base: Path, client: TestClient, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT)
    seed_flagged(base, SHIFT)
    conn = _connect(base)
    try:
        seed_decision(conn, (CATEGORY, SHIFT), "kept", datetime.now(UTC))
    finally:
        conn.close()
    html = client.get("/next/").text
    assert_plain(html)
    assert "A rule may be hiding" not in visible_text(html)


def test_four_flagged_rules_are_one_summary_card_to_learned(base: Path, client: TestClient, rules_path: Path) -> None:
    patterns = [rf"\bnight\s+porter{i}\b" for i in range(4)]
    write_rules(rules_path, *patterns)
    for i, p in enumerate(patterns):
        seed_flagged(base, p, tag=f"p{i}")
    html = client.get("/next/").text
    assert "4 rules may be hiding jobs you'd want" in visible_text(html)
    assert "Show these jobs again" not in visible_text(html)
    assert 'href="/learned/"' in html
    assert_plain(html)


def test_an_unreadable_rules_file_shows_no_card(base: Path, client: TestClient, rules_path: Path) -> None:
    seed_flagged(base, SHIFT)
    rules_path.write_text("hard_rejects: [unclosed", encoding="utf-8")
    config_loader._reset_cache()
    r = client.get("/next/")
    assert r.status_code == 200 and "A rule may be hiding" not in visible_text(r.text)
    assert_plain(r.text)


@pytest.mark.parametrize("bad", [b"\xff\xfe\x00bad", None])
def test_an_unreadable_or_undecodable_rules_file_still_answers(
    base: Path, client: TestClient, rules_path: Path, bad: bytes | None
) -> None:
    seed_flagged(base, SHIFT)
    if bad is None:
        write_rules(rules_path, SHIFT)
        rules_path.chmod(0)
    else:
        rules_path.write_bytes(bad)
    config_loader._reset_cache()
    if bad is None and os.access(rules_path, os.R_OK):  # root ignores the mode: nothing to test
        rules_path.chmod(0o644)
        pytest.skip("file mode is not enforced for this user")
    try:
        for page in ("/next/", "/learned/"):
            r = client.get(page)
            assert r.status_code == 200 and "A rule may be hiding" not in visible_text(r.text)
            assert_plain(r.text)
    finally:
        rules_path.chmod(0o644)


def test_a_cross_site_post_to_show_is_refused_and_changes_nothing(base: Path, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT)
    r = _no_redirects(base).post(
        f"/learned/title-rules/{RID}/show",
        data={"next": "next"},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403
    assert SHIFT in rules_path.read_text(encoding="utf-8")


def test_n_is_kept_only_with_done_and_in_range() -> None:
    assert return_to.next_url(done="rule_shown", n=2) == "/next/?done=rule_shown&n=2"
    assert return_to.next_url(done="rule_shown", n=0) == "/next/?done=rule_shown&n=0"
    assert return_to.next_url(done="rule_shown", n=1001) == "/next/?done=rule_shown"
    assert return_to.next_url(done="rule_shown", n=-1) == "/next/?done=rule_shown"
    assert return_to.next_url(n=2) == "/next/"
    assert return_to.next_url(error="rule_gone", n=2) == "/next/?action_error=rule_gone"
    assert return_to.learned_url(done="rule_shown", n=3) == "/learned/?done=rule_shown&n=3"
    assert return_to.learned_url(n=3) == "/learned/"
    assert return_to.rules_url(done="rule_shown", n=3) == "/board/filter-proposals/?done=rule_shown&n=3#in-use"
    assert return_to.rules_url(n=3) == "/board/filter-proposals/#in-use"


# ── narrowing a rule (#1537) ──────────────────────────────────────────────────

DIRECTOR = r"\bdevelopment\s+director\b"
DIRECTOR_ID = user_rules.rule_id(CATEGORY, DIRECTOR)
COMMUNITY = r"\bcommunitys?\b"
HOUSING = r"\bhousings?\b"
BY_HAND = r"\b(community|housing)\b"
NARROW = "Show only the ones like the good matches"
OFFER_LINE = (
    "You can also keep the rule but stop it hiding new jobs with "
    "\u201ccommunity\u201d or \u201chousing\u201d in the title."
)
NO_OFFER_LINE = (
    "findajob can't show only the good ones, because no words in their titles clearly set them apart from the rest."
)
LET_THROUGH_LINE = "This rule doesn't hide jobs with \u201ccommunity\u201d or \u201chousing\u201d in the title."
BY_HAND_LINE = "This rule doesn't hide some jobs, because of a setting added by hand."
NARROWED = (
    "Done. The rule no longer hides new jobs like the good matches, and still hides the rest. "
    "You can undo this on Learned."
)
NARROWED_ONE = (
    "Done. The rule no longer hides new jobs like the good matches, and still hides the rest. "
    "1 good match is back on your list. You can undo this on Learned."
)
NARROWED_TWO = (
    "Done. The rule no longer hides new jobs like the good matches, and still hides the rest. "
    "2 good matches are back on your list. You can undo this on Learned."
)
CHANGED = (
    "That rule, or the jobs it hid, changed after you opened this page, so findajob left the rule as it was. "
    "This page is up to date now."
)
NOT_SAVED = "findajob couldn't save that change. Please try again."
WIDENED = "Done. The rule hides new jobs like those again. Jobs already on your list stay there."


@pytest.fixture(autouse=True)
def _fresh_offers() -> None:
    title_rule_narrow._page_cache.clear()


def _narrowed_rules(path: Path, *exceptions: str, pattern: str = DIRECTOR) -> None:
    write_rules(path, pattern)
    if exceptions:
        config_loader.set_title_rule_exceptions(CATEGORY, pattern, exceptions)


def _seen(page: str) -> str:
    match = re.search(r'name="seen" value="([0-9a-f]{16})"', page)
    assert match, "no narrow form"
    return match.group(1)


@pytest.mark.parametrize("next_value,page", [("next", "/next/"), ("learned", "/learned/")])
@pytest.mark.parametrize(
    "status,restored,query",
    [
        ("done", 2, "done=rule_narrowed&n=2"),
        ("gone", 0, "action_error=rule_gone"),
        ("changed", 0, "action_error=rule_changed"),
        ("not_saved", 0, "action_error=rule_not_saved"),
    ],
)
def test_each_narrowing_answer_redirects_to_its_notice(
    base: Path, monkeypatch: pytest.MonkeyPatch, next_value: str, page: str, status: str, restored: int, query: str
) -> None:
    calls: list[tuple[str, str]] = []

    def gate(db: object, rid: str, seen: str) -> user_rules.TitleRuleNarrowing:
        calls.append((rid, seen))
        return user_rules.TitleRuleNarrowing(status, restored)  # type: ignore[arg-type]

    monkeypatch.setattr(user_rules, "request_narrow_title_rule", gate)
    r = _no_redirects(base).post(
        f"/learned/title-rules/{RID}/narrow", data={"next": next_value, "seen": "0123456789abcdef"}
    )
    assert r.status_code == 303 and r.headers["location"] == f"{page}?{query}"
    assert calls == [(RID, "0123456789abcdef")]


@pytest.mark.parametrize("next_value,page", [("next", "/next/"), ("learned", "/learned/")])
@pytest.mark.parametrize(
    "status,query",
    [("done", "done=rule_widened"), ("gone", "action_error=rule_gone"), ("not_saved", "action_error=rule_not_saved")],
)
def test_each_undo_answer_redirects_to_its_notice(
    base: Path, monkeypatch: pytest.MonkeyPatch, next_value: str, page: str, status: str, query: str
) -> None:
    monkeypatch.setattr(user_rules, "request_clear_title_rule_exceptions", lambda db, rid: status)
    r = _no_redirects(base).post(f"/learned/title-rules/{RID}/hide-all", data={"next": next_value})
    assert r.status_code == 303 and r.headers["location"] == f"{page}?{query}"


@pytest.mark.parametrize("action", ["narrow", "hide-all"])
@pytest.mark.parametrize("bad", ["abc", "0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0"])
def test_a_malformed_id_is_404_for_narrow_and_undo(base: Path, action: str, bad: str) -> None:
    r = _no_redirects(base).post(f"/learned/title-rules/{bad}/{action}", data={"next": "next"})
    assert r.status_code == 404


@pytest.mark.parametrize("seen", ["", "abc", "0123456789ABCDEF", "0123456789abcdef0"])
def test_a_malformed_seen_counts_as_changed(base: Path, monkeypatch: pytest.MonkeyPatch, seen: str) -> None:
    def gate(*args: object) -> None:
        raise AssertionError("the gate must not run")

    monkeypatch.setattr(user_rules, "request_narrow_title_rule", gate)
    r = _no_redirects(base).post(f"/learned/title-rules/{RID}/narrow", data={"next": "next", "seen": seen})
    assert r.status_code == 303 and r.headers["location"] == "/next/?action_error=rule_changed"


@pytest.mark.parametrize("action", ["narrow", "hide-all"])
def test_a_cross_site_post_to_narrow_or_undo_is_refused(base: Path, rules_path: Path, action: str) -> None:
    seed_narrowable(base, DIRECTOR)
    exceptions = () if action == "narrow" else (COMMUNITY,)
    _narrowed_rules(rules_path, *exceptions)
    seen = title_rule_narrow.exceptions_id((COMMUNITY, HOUSING))
    before = rules_path.read_bytes()
    r = _no_redirects(base).post(
        f"/learned/title-rules/{DIRECTOR_ID}/{action}",
        data={"next": "next", "seen": seen},
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403
    assert rules_path.read_bytes() == before and _decisions(base) == []


def test_the_card_with_an_offer_has_three_buttons_and_narrows(base: Path, client: TestClient, rules_path: Path) -> None:
    write_rules(rules_path, DIRECTOR)
    seed_narrowable(base, DIRECTOR)
    html = client.get("/next/").text
    text = visible_text(html)
    assert f"and 2 looked like good matches. {OFFER_LINE}" in text
    assert text.index("Show these jobs again") < text.index(NARROW) < text.index("Keep hiding them")
    assert f'action="/learned/title-rules/{DIRECTOR_ID}/narrow"' in html
    assert "\\b" not in html and "communitys" not in html and "development\\s" not in html
    assert_plain(html)

    r = _no_redirects(base).post(
        f"/learned/title-rules/{DIRECTOR_ID}/narrow", data={"next": "next", "seen": _seen(html)}
    )
    assert r.status_code == 303 and r.headers["location"] == "/next/?done=rule_narrowed&n=2"
    after = client.get(r.headers["location"]).text
    assert NARROWED_TWO in visible_text(after)
    assert config_loader.load_rule_exceptions()[(CATEGORY, DIRECTOR)] == (COMMUNITY, HOUSING)
    assert_plain(after)


@pytest.mark.parametrize(
    "exceptions,low,line,button",
    [
        ((), False, NO_OFFER_LINE, False),
        ((HOUSING,), False, NO_OFFER_LINE, False),
        ((COMMUNITY, HOUSING), True, LET_THROUGH_LINE, True),
        ((BY_HAND,), True, BY_HAND_LINE, True),
    ],
)
def test_the_card_without_an_offer_says_why(
    base: Path, client: TestClient, rules_path: Path, exceptions: tuple[str, ...], low: bool, line: str, button: bool
) -> None:
    """A rule that already lets every good match through keeps the button: a narrowing may have been cut off."""
    seed_narrowable(base, DIRECTOR, low=low)
    _narrowed_rules(rules_path, *exceptions)
    html = client.get("/next/").text
    text = visible_text(html)
    assert f"and 2 looked like good matches. {line}" in text
    assert "Show these jobs again" in text and "Keep hiding them" in text
    assert (NARROW in text) is button and ("/narrow" in html) is button
    assert "You can also keep the rule" not in text
    assert "\\b" not in html and "communitys" not in html
    assert_plain(html)


def test_the_summary_card_derives_no_offer(
    base: Path, client: TestClient, rules_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patterns = [rf"\bnight\s+porter{i}\b" for i in range(4)]
    write_rules(rules_path, *patterns)
    for i, p in enumerate(patterns):
        seed_flagged(base, p, tag=f"p{i}")

    def derive(*args: object, **kwargs: object) -> None:
        raise AssertionError("no offer is derived for the summary card")

    monkeypatch.setattr(learned, "page_offers", derive)
    r = client.get("/next/")
    text = visible_text(r.text)
    assert r.status_code == 200 and "4 rules may be hiding jobs you'd want" in text
    assert NARROW not in text and "You can also keep the rule" not in text and NO_OFFER_LINE not in text


def test_an_offer_that_cannot_be_worked_out_still_answers(
    base: Path, client: TestClient, rules_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_rules(rules_path, DIRECTOR)
    seed_narrowable(base, DIRECTOR)

    def fail(*args: object, **kwargs: object) -> None:
        raise config_loader.ConfigError("made up")

    monkeypatch.setattr(learned, "page_offers", fail)
    r = client.get("/next/")
    text = visible_text(r.text)
    assert r.status_code == 200 and "A rule may be hiding" in text
    assert NARROW not in text and NO_OFFER_LINE not in text


def test_exceptions_of_a_wrong_shape_show_no_card(base: Path, client: TestClient, rules_path: Path) -> None:
    seed_narrowable(base, DIRECTOR)
    rules_path.write_text(
        f"hard_rejects:\n  operator_added:\n    - '{DIRECTOR}'\nrule_exceptions: nonsense\n", encoding="utf-8"
    )
    config_loader._reset_cache()
    r = client.get("/next/")
    assert r.status_code == 200 and "A rule may be hiding" not in visible_text(r.text)


@pytest.mark.parametrize(
    "query,text",
    [
        ("done=rule_narrowed&n=0", NARROWED),
        ("done=rule_narrowed", NARROWED),
        ("done=rule_narrowed&n=1", NARROWED_ONE),
        ("done=rule_narrowed&n=2", NARROWED_TWO),
        ("action_error=rule_changed", CHANGED),
        ("action_error=rule_not_saved", NOT_SAVED),
        ("done=rule_widened", WIDENED),
    ],
)
def test_the_narrowing_notices_on_next_and_learned(client: TestClient, query: str, text: str) -> None:
    for page in ("/next/", "/learned/"):
        html = client.get(f"{page}?{query}").text
        assert text in visible_text(html), page
        assert_plain(html)


@pytest.mark.parametrize(
    "words,shown",
    [
        (["a"], "\u201ca\u201d"),
        (["a", "b"], "\u201ca\u201d or \u201cb\u201d"),
        (["a", "b", "c"], "\u201ca\u201d, \u201cb\u201d or \u201cc\u201d"),
        (list("abcdefgh"), ", ".join(f"\u201c{w}\u201d" for w in "abcdefg") + " or \u201ch\u201d"),
        (list("abcdefghi"), ", ".join(f"\u201c{w}\u201d" for w in "abcdefgh") + " or 1 other word"),
        (list("abcdefghijk"), ", ".join(f"\u201c{w}\u201d" for w in "abcdefgh") + " or 3 other words"),
    ],
)
def test_the_words_of_an_offer(words: list[str], shown: str) -> None:
    assert learned.quoted_words(words) == shown


# ── a change that could not be saved (#1537) ──────────────────────────────────

NEXT_AND_LEARNED = [("next", "/next/"), ("learned", "/learned/")]


@pytest.mark.parametrize("next_value,page", NEXT_AND_LEARNED)
@pytest.mark.parametrize("status,code", [("not_saved", "rule_not_saved"), ("gone", "rule_gone")])
def test_a_keep_that_fails_says_which_way(
    base: Path, monkeypatch: pytest.MonkeyPatch, next_value: str, page: str, status: str, code: str
) -> None:
    monkeypatch.setattr(user_rules, "request_keep_title_rule", lambda db, rid: status)
    r = _no_redirects(base).post(f"/learned/title-rules/{RID}/keep", data={"next": next_value})
    assert r.status_code == 303 and r.headers["location"] == f"{page}?action_error={code}"


@pytest.mark.parametrize(
    "url,next_value,location",
    [
        (f"/learned/title-rules/{RID}/show", "next", "/next/?action_error=rule_not_saved"),
        (f"/learned/title-rules/{RID}/show", "learned", "/learned/?action_error=rule_not_saved"),
        (f"/learned/my-rules/{RID}/undo", "learned", "/learned/?action_error=rule_not_saved"),
        (f"/learned/my-rules/{RID}/undo", "rules", "/board/filter-proposals/?action_error=rule_not_saved#in-use"),
        (f"/learned/title-rules/{RID}/keep", "next", "/next/?action_error=rule_not_saved"),
        (f"/learned/title-rules/{RID}/keep", "learned", "/learned/?action_error=rule_not_saved"),
    ],
)
def test_a_removal_or_keep_with_an_unreadable_rules_file_is_not_called_undone(
    base: Path, rules_path: Path, url: str, next_value: str, location: str
) -> None:
    rules_path.write_text("hard_rejects: [unclosed", encoding="utf-8")
    config_loader._reset_cache()
    web = _no_redirects(base)
    r = web.post(url, data={"next": next_value})
    assert r.status_code == 303 and r.headers["location"] == location
    text = visible_text(web.get(location).text)
    assert NOT_SAVED in text and "already undone" not in text


@pytest.mark.parametrize("how", ["not UTF-8", "cannot be opened"])
@pytest.mark.parametrize("action", ["show", "keep", "narrow", "hide-all"])
def test_a_post_on_a_rules_file_that_cannot_be_read_as_text_is_not_saved(
    base: Path, rules_path: Path, action: str, how: str
) -> None:
    if how == "not UTF-8":
        rules_path.write_bytes(b"hard_rejects:\n  operator_added:\n    - '\xff'\n")
    else:
        rules_path.mkdir()  # exists, and reading it raises OSError
    config_loader._reset_cache()
    web = _no_redirects(base)
    r = web.post(f"/learned/title-rules/{RID}/{action}", data={"next": "learned", "seen": "0" * 16})
    assert r.status_code == 303 and r.headers["location"] == "/learned/?action_error=rule_not_saved"
    assert NOT_SAVED in visible_text(web.get(r.headers["location"]).text)
    assert _decisions(base) == []


def _applied_rule(base: Path, rules_path: Path) -> int:
    rules_path.write_text("hard_rejects: [unclosed", encoding="utf-8")
    config_loader._reset_cache()
    conn = _connect(base)
    try:
        cur = conn.execute(
            "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, decided_at, support_sample, "
            "affected_jobs) VALUES (?, ?, 'auto_added', 'applied', '2026-03-10 09:00:00', '[]', '[]')",
            (SHIFT, SHIFT),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "next_value,location",
    [
        ("next", "/next/?action_error=rule_not_saved"),
        ("learned", "/learned/?action_error=rule_not_saved"),
        ("rules", "/board/filter-proposals/?action_error=rule_not_saved#in-use"),
        ("", "/board/filter-proposals/?action_error=rule_not_saved#in-use"),
    ],
)
def test_a_revert_with_an_unreadable_rules_file_says_it_was_not_saved(
    base: Path, rules_path: Path, next_value: str, location: str
) -> None:
    proposal = _applied_rule(base, rules_path)
    web = _no_redirects(base)
    r = web.post(f"/board/filter-proposals/{proposal}/revert", data={"next": next_value})
    assert r.status_code == 303 and r.headers["location"] == location
    assert NOT_SAVED in visible_text(web.get(location).text)
    conn = _connect(base)
    try:
        assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (proposal,)).fetchone()[0] == "applied"
    finally:
        conn.close()


def test_a_revert_with_a_rules_file_that_is_not_text_says_it_was_not_saved(base: Path, rules_path: Path) -> None:
    proposal = _applied_rule(base, rules_path)
    rules_path.write_bytes(b"hard_rejects:\n  auto_added:\n    - '\xff'\n")
    config_loader._reset_cache()
    r = _no_redirects(base).post(f"/board/filter-proposals/{proposal}/revert", data={"next": "learned"})
    assert r.status_code == 303 and r.headers["location"] == "/learned/?action_error=rule_not_saved"


def test_an_htmx_revert_that_cannot_be_saved_leaves_the_row(base: Path, rules_path: Path) -> None:
    proposal = _applied_rule(base, rules_path)
    r = _no_redirects(base).post(f"/board/filter-proposals/{proposal}/revert", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert r.headers["HX-Redirect"] == "/board/filter-proposals/?action_error=rule_not_saved#in-use"
