"""Undo for the rules a user added, and one Undo behaviour on both pages (#1406, task b3).

``POST /learned/my-rules/{rule_id}/undo`` is a plain form: it removes one user title rule through
``user_rules.request_remove_title_rule`` and answers 303 to the Learned page or the rules page with a fixed
notice code. The suggested-rule revert takes ``next=rules`` as well. Fixtures are fictional and live in tmp.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from fastapi.testclient import TestClient

from findajob import config_loader, openrouter_credits, user_rules
from findajob.web import learned
from findajob.web.app import create_app
from findajob.web.routes import learned as learned_route
from tests.job_page_seed import _connect, client_for, make_base
from tests.plain_copy import assert_plain, visible_text

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=ZoneInfo("UTC"))
MINE_A = r"\boperations\s+coordinator\b"
MINE_B = r"\boffice\s+manager\b"
SUGGESTED = r"\bfleet\s+readiness\b"
ODD = r"^(?:night|weekend) shift$"

WORDS_A = "Hides titles with “operations coordinator”"
TAG = "You added this"
UNDO_TITLE = "Undo this rule?"
UNDO_SUBMIT = "Undo rule"
UNDO_BODY = "findajob will show new jobs like this again. Jobs it already hid stay hidden."
UNDONE = "Rule undone. New jobs like this will show again."
SUGGESTED_UNDONE = "Rule undone. Those jobs are back."
ALREADY = "That rule was already undone."
FALLBACK = "A title rule you wrote"


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(learned_route, "_now", lambda: NOW)


@pytest.fixture(autouse=True)
def _credit(monkeypatch: pytest.MonkeyPatch) -> None:
    openrouter_credits.reset_cache_for_tests()
    monkeypatch.setattr(openrouter_credits, "credit_lookup", lambda: openrouter_credits.CreditLookup("unknown", None))
    monkeypatch.setattr(openrouter_credits, "credit_remaining", lambda: None)
    yield
    openrouter_credits.reset_cache_for_tests()


@pytest.fixture()
def rules_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "prefilter_rules.yaml"
    monkeypatch.setattr(config_loader, "_RULES_PATH", path)
    config_loader._reset_cache()
    return path


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rules_path: Path) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _no_redirects(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _write_rules(path: Path, *mine: str, auto: tuple[str, ...] = ()) -> None:
    hard: dict[str, list[str]] = {"operator_added": list(mine)}
    if auto:
        hard["auto_added"] = list(auto)
    path.write_text(yaml.safe_dump({"hard_rejects": hard}))
    config_loader._reset_cache()


def _mine(path: Path) -> list[str]:
    config_loader._reset_cache()
    return [r.pattern for r in user_rules.title_rules()]


def _id(pattern: str) -> str:
    return next(r.id for r in user_rules.title_rules() if r.pattern == pattern)


def _applied(base: Path, pattern: str = SUGGESTED, decided_at: str = "2026-03-10 09:00:00") -> int:
    conn = _connect(base)
    try:
        cur = conn.execute(
            "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, decided_at, support_sample, "
            "affected_jobs) VALUES (?, ?, 'auto_added', 'applied', ?, '[]', '[]')",
            (pattern, pattern, decided_at),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _undo_form(html: str, rule_id: str, next_name: str) -> bool:
    action = f'action="/learned/my-rules/{rule_id}/undo"'
    pattern = rf'{re.escape(action)}[^>]*>\s*<input[^>]*name="next"[^>]*value="{next_name}"'
    return re.search(pattern, html) is not None


# ── Learned shows the rule ────────────────────────────────────────────────────


def test_learned_lists_a_user_rule_with_words_tag_and_undo(base: Path, client: TestClient, rules_path: Path) -> None:
    _write_rules(rules_path, MINE_A)
    rule_id = _id(MINE_A)
    html = client.get("/learned/").text
    text = visible_text(html)
    assert WORDS_A in text
    assert TAG in text
    assert _undo_form(html, rule_id, "learned")
    assert UNDO_TITLE in text and UNDO_SUBMIT in text and UNDO_BODY in text
    assert "\\b" not in html  # no regex on Learned
    assert "operations\\s" not in html
    assert "1 rule hides jobs. Undo it if you change your mind." in text
    assert "No rules hide jobs yet." not in text
    assert_plain(html)


def test_user_rules_follow_the_suggested_ones_and_both_are_counted(
    base: Path, client: TestClient, rules_path: Path
) -> None:
    _write_rules(rules_path, MINE_A, MINE_B)
    pid = _applied(base)
    html = client.get("/learned/").text
    text = visible_text(html)
    assert "3 rules hide jobs. Undo any of them." in text
    assert html.index(f"/{pid}/revert") < html.index(f"/learned/my-rules/{_id(MINE_A)}/undo")
    assert html.index(f"/learned/my-rules/{_id(MINE_A)}/undo") < html.index(f"/learned/my-rules/{_id(MINE_B)}/undo")
    assert text.count(TAG) == 2  # the suggested rule carries no tag
    assert "Hides titles with “fleet readiness”" in text
    assert_plain(html)


def test_a_pattern_without_words_reads_as_a_title_rule_you_wrote(
    base: Path, client: TestClient, rules_path: Path
) -> None:
    _write_rules(rules_path, ODD)
    html = client.get("/learned/").text
    text = visible_text(html)
    assert FALLBACK in text
    assert "A rule you edited" not in text
    assert "night" not in text and "shift" not in text
    assert_plain(html)


def test_rules_line_counts_both_kinds() -> None:
    assert learned.rules_line(0) == learned.NO_RULES
    assert learned.rules_line(2) == "2 rules hide jobs. Undo any of them."


def test_user_rule_words_use_the_plain_words_or_the_fallback() -> None:
    mine = learned.user_rules_in_use([user_rules.UserRule("0" * 16, MINE_A), user_rules.UserRule("1" * 16, ODD)])
    assert [r.words for r in mine] == [WORDS_A, FALLBACK]
    assert [r.id for r in mine] == ["0" * 16, "1" * 16]


# ── the undo route ────────────────────────────────────────────────────────────


def test_undo_goes_back_to_learned_with_the_notice_and_removes_the_rule(
    base: Path, client: TestClient, rules_path: Path
) -> None:
    _write_rules(rules_path, MINE_A, MINE_B)
    rule_id = _id(MINE_A)
    response = _no_redirects(base).post(f"/learned/my-rules/{rule_id}/undo", data={"next": "learned"})
    assert response.status_code == 303
    assert response.headers["location"] == "/learned/?done=my_rule_undone"
    assert _mine(rules_path) == [MINE_B]
    assert MINE_A not in rules_path.read_text()
    text = visible_text(client.get("/learned/?done=my_rule_undone").text)
    assert UNDONE in text
    assert "operations coordinator" not in text
    assert "office manager" in text


def test_the_round_trip_lands_on_a_page_that_says_so(base: Path, client: TestClient, rules_path: Path) -> None:
    _write_rules(rules_path, MINE_A)
    response = client.post(f"/learned/my-rules/{_id(MINE_A)}/undo", data={"next": "learned"})  # follows the 303
    assert response.status_code == 200
    text = visible_text(response.text)
    assert UNDONE in text
    assert "No rules hide jobs yet." in text
    assert_plain(response.text)


def test_undoing_again_says_it_was_already_undone(base: Path, rules_path: Path) -> None:
    _write_rules(rules_path, MINE_A)
    rule_id = _id(MINE_A)
    plain = _no_redirects(base)
    plain.post(f"/learned/my-rules/{rule_id}/undo", data={"next": "learned"})
    again = plain.post(f"/learned/my-rules/{rule_id}/undo", data={"next": "learned"})
    assert again.status_code == 303
    assert again.headers["location"] == "/learned/?action_error=rule_gone"
    text = visible_text(client_for(base).get("/learned/?action_error=rule_gone").text)
    assert ALREADY in text
    assert UNDONE not in text


@pytest.mark.parametrize(
    "rule_id",
    [
        "abc",
        "0123456789abcde",  # 15
        "0123456789abcdef0",  # 17
        "0123456789ABCDEF",  # upper case
        "0123456789abcdeg",  # not hex
        "0123456789abcde%0A",
        "..%2F..%2Fetc",
    ],
)
def test_an_id_that_is_not_sixteen_lowercase_hex_characters_is_a_404(
    base: Path, rules_path: Path, rule_id: str
) -> None:
    _write_rules(rules_path, MINE_A)
    response = _no_redirects(base).post(f"/learned/my-rules/{rule_id}/undo", data={"next": "learned"})
    assert response.status_code == 404
    assert _mine(rules_path) == [MINE_A]


def test_a_well_formed_id_nobody_owns_is_gone_not_404(base: Path, rules_path: Path) -> None:
    _write_rules(rules_path, MINE_A)
    response = _no_redirects(base).post(f"/learned/my-rules/{'0' * 16}/undo", data={"next": "learned"})
    assert response.status_code == 303
    assert response.headers["location"] == "/learned/?action_error=rule_gone"
    assert _mine(rules_path) == [MINE_A]


def test_next_rules_goes_to_the_rules_page_in_use_section(base: Path, rules_path: Path) -> None:
    _write_rules(rules_path, MINE_A)
    plain = _no_redirects(base)
    response = plain.post(f"/learned/my-rules/{_id(MINE_A)}/undo", data={"next": "rules"})
    assert response.status_code == 303
    assert response.headers["location"] == "/board/filter-proposals/?done=my_rule_undone#in-use"
    again = plain.post(f"/learned/my-rules/{'0' * 16}/undo", data={"next": "rules"})
    assert again.headers["location"] == "/board/filter-proposals/?action_error=rule_gone#in-use"


@pytest.mark.parametrize("target", ["", "https://evil.example/", "//x", "/learned/", "Learned", "learned ", "job"])
def test_a_bad_or_missing_next_goes_where_the_suggested_revert_goes(base: Path, rules_path: Path, target: str) -> None:
    _write_rules(rules_path, MINE_A)
    data = {"next": target} if target else {}
    response = _no_redirects(base).post(f"/learned/my-rules/{_id(MINE_A)}/undo", data=data)
    assert response.status_code == 303
    location = response.headers["location"]
    assert location == "/board/filter-proposals/?done=my_rule_undone#in-use"
    assert "evil" not in location
    assert _mine(rules_path) == []  # the removal itself does not depend on next


def test_an_htmx_request_is_still_a_303(base: Path, rules_path: Path) -> None:
    _write_rules(rules_path, MINE_A)
    response = _no_redirects(base).post(
        f"/learned/my-rules/{_id(MINE_A)}/undo", data={"next": "learned"}, headers={"HX-Request": "true"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/learned/?done=my_rule_undone"


def test_undo_leaves_suggested_and_other_categories_alone(base: Path, rules_path: Path) -> None:
    rules_path.write_text(
        yaml.safe_dump({"hard_rejects": {"operator_added": [MINE_A], "auto_added": [SUGGESTED], "spam": [MINE_B]}})
    )
    config_loader._reset_cache()
    # The id of a pattern that sits in another category is not a user rule.
    other = user_rules._rule_id(SUGGESTED)
    response = _no_redirects(base).post(f"/learned/my-rules/{other}/undo", data={"next": "learned"})
    assert response.headers["location"] == "/learned/?action_error=rule_gone"
    text = rules_path.read_text()
    assert SUGGESTED in text and MINE_B in text


# ── the rules page ────────────────────────────────────────────────────────────


def test_the_rules_page_lists_a_user_rule_with_its_pattern_under_advanced(
    base: Path, client: TestClient, rules_path: Path
) -> None:
    _write_rules(rules_path, MINE_A)
    pid = _applied(base)
    html = client.get("/board/filter-proposals/").text
    text = visible_text(html)
    assert WORDS_A in text and TAG in text
    assert UNDO_TITLE in text and UNDO_SUBMIT in text and UNDO_BODY in text
    assert _undo_form(html, _id(MINE_A), "rules")
    revert_form = rf'action="/board/filter-proposals/{pid}/revert"[^>]*>\s*<input[^>]*name="next"[^>]*value="rules"'
    assert re.search(revert_form, html)
    assert 'id="in-use"' in html
    # The raw pattern appears once, inside the user rule's Advanced disclosure.
    assert html.count(MINE_A) == 1
    advanced = re.search(r"<details[^>]*>\s*<summary>Advanced</summary>(.*?)</details>", html, re.S)
    assert advanced is not None and MINE_A in advanced.group(1)
    assert "No rules hide jobs yet." not in text


def test_the_rules_page_with_only_a_user_rule_is_not_empty(base: Path, client: TestClient, rules_path: Path) -> None:
    _write_rules(rules_path, MINE_A)
    text = visible_text(client.get("/board/filter-proposals/").text)
    assert "No rules hide jobs yet." not in text
    assert WORDS_A in text


def test_the_rules_page_shows_the_same_notices(base: Path, client: TestClient, rules_path: Path) -> None:
    _write_rules(rules_path, MINE_A)
    done = client.get("/board/filter-proposals/?done=my_rule_undone").text
    assert UNDONE in visible_text(done)
    assert 'role="status"' in done
    assert SUGGESTED_UNDONE in visible_text(client.get("/board/filter-proposals/?done=rule_undone").text)
    gone = visible_text(client.get("/board/filter-proposals/?action_error=rule_gone").text)
    assert ALREADY in gone and UNDONE not in gone


@pytest.mark.parametrize(
    "query",
    [
        "done=<script>alert(1)</script>",
        "action_error=<script>",
        "done=rule_gone",
        "action_error=my_rule_undone",
        "done=" + "x" * 300,
    ],
)
def test_an_unknown_notice_value_shows_nothing_and_is_not_echoed(client: TestClient, query: str) -> None:
    for url in (f"/board/filter-proposals/?{query}", f"/learned/?{query}"):
        html = client.get(url).text
        text = visible_text(html)
        assert "<script>" not in html and "xxxxxxxx" not in html
        assert "undone" not in text
        assert 'role="status"' not in html


def test_the_learned_page_accepts_the_new_done_code_only_as_done(client: TestClient) -> None:
    assert UNDONE in visible_text(client.get("/learned/?done=my_rule_undone").text)
    assert UNDONE not in visible_text(client.get("/learned/?action_error=my_rule_undone").text)


def test_a_suggested_revert_with_next_rules_lands_on_the_rules_page(base: Path) -> None:
    pid = _applied(base)
    client = _no_redirects(base)
    response = client.post(f"/board/filter-proposals/{pid}/revert", data={"next": "rules"})
    assert response.status_code == 303
    assert response.headers["location"] == "/board/filter-proposals/?done=rule_undone#in-use"
    again = client.post(f"/board/filter-proposals/{pid}/revert", data={"next": "rules"})
    assert again.headers["location"] == "/board/filter-proposals/?action_error=rule_gone#in-use"
    missing = client.post("/board/filter-proposals/9999/revert", data={"next": "rules"})
    assert missing.headers["location"] == "/board/filter-proposals/?action_error=rule_gone#in-use"


def test_the_suggested_revert_round_trip_shows_string_19_on_the_rules_page(base: Path, client: TestClient) -> None:
    pid = _applied(base)
    response = client.post(f"/board/filter-proposals/{pid}/revert", data={"next": "rules"})
    assert response.status_code == 200
    text = visible_text(response.text)
    assert SUGGESTED_UNDONE in text
    assert "fleet readiness" not in text
    assert_plain(response.text)


@pytest.mark.parametrize("target", ["", "https://evil.example/", "//x", "/learned/", "Rules", "rules ", "job"])
def test_a_bad_next_on_the_suggested_revert_keeps_todays_answers(base: Path, target: str) -> None:
    pid = _applied(base)
    data = {"next": target} if target else {}
    response = _no_redirects(base).post(f"/board/filter-proposals/{pid}/revert", data=data)
    assert response.status_code == 303
    assert response.headers["location"] == "/board/filter-proposals/"


def test_htmx_answers_of_the_suggested_revert_are_unchanged(base: Path) -> None:
    first = _applied(base)
    second = _applied(base, r"\bwarehouse\s+lead\b")
    client = _no_redirects(base)
    for pid, nxt in ((first, "rules"), (second, "learned")):
        response = client.post(
            f"/board/filter-proposals/{pid}/revert", data={"next": nxt}, headers={"HX-Request": "true"}
        )
        assert response.status_code == 200 and response.text == ""


def test_learned_words_are_all_in_the_plan_table() -> None:
    assert learned.NOTICES["my_rule_undone"] == UNDONE
    assert learned.NOTICES["rule_undone"] == SUGGESTED_UNDONE
    assert learned.NOTICES["rule_gone"] == ALREADY
    assert json.dumps(learned.USER_RULE_FALLBACK) == json.dumps(FALLBACK)
