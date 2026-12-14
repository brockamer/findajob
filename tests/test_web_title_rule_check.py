"""The Next steps card for a title rule that may hide good matches, and its two routes (#1474, Task 7).

Show and Keep are plain forms to ``POST /learned/title-rules/{id}/show`` and ``…/keep``. Every job here is
fictional. Rules are set through a rules file, never through the loader's cache.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader, scorer_prefilter, user_rules
from findajob.web import return_to
from findajob.web.app import create_app
from tests.job_page_seed import _connect, client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text
from tests.test_web_next_steps import (  # noqa: F401  # fixtures are used by name
    _clock,
    _config,
    _credit,
)
from tests.title_rule_seed import seed_check, seed_decision, seed_flagged, write_rules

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
