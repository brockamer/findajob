"""The question before "Hide jobs like this" saves a title rule that reaches too far (#1420)."""

from __future__ import annotations

import html
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader
from findajob.web import hide_check
from tests.job_page_seed import client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text

HX = {"HX-Request": "true"}
GOOD_ONE = "This would also hide jobs like 1 good or strong match on your list"
GOOD_TWO = "This would also hide jobs like 2 good or strong matches on your list"
MOST = "This would hide most new jobs"
ALSO = "It also matches these good or strong matches:"


@pytest.fixture()
def rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config" / "prefilter_rules.yaml"
    path.parent.mkdir(exist_ok=True)
    monkeypatch.setattr(config_loader, "_RULES_PATH", path)
    config_loader._reset_cache()
    return path


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rules: Path) -> Path:
    from findajob import openrouter_credits
    from findajob.web import update_check

    monkeypatch.setattr(openrouter_credits, "credit_lookup", lambda: None)
    monkeypatch.setattr(update_check, "update_banner_state", lambda request, background_tasks: None)
    root = make_base(tmp_path, monkeypatch)
    seed_job(root, title="Dock Supervisor")
    return root


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _other(base: Path, n: int, title: str, **cols: object) -> None:
    seed_job(base, fingerprint=f"o{n}", title=title, url=f"https://jobs.example.test/o{n}", **cols)


def _state(base: Path) -> tuple[list[tuple], ...]:
    with sqlite3.connect(base / "pipeline.db") as conn:
        return tuple(conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("jobs", "config_changes", "audit_log"))


def _hide(client: TestClient, pattern: str, url: str = "/jobs/fp/hide-like-this", **data: object):
    return client.post(url, data={"choice": "title", "pattern": pattern, **data}, follow_redirects=False)


def _exclude(client: TestClient, pattern: str, **data: object):
    return client.post("/board/jobs/fp/exclude", data={"locus": "title", "pattern": pattern, **data}, headers=HX)


def _fields(page: str) -> dict[str, list[str]]:
    form = re.search(r'<form method="post" action="[^"]*hide-like-this.*?</form>', page, re.DOTALL)
    assert form
    found: dict[str, list[str]] = {}
    for name, value in re.findall(r'name="(\w+)" value="([^"]*)"', form.group(0)):
        found.setdefault(name, []).append(html.unescape(value))
    return found


def test_an_ordinary_rule_saves_with_one_press(client, base, rules) -> None:
    _other(base, 1, "Dock Supervisor", relevance_score=6)  # a weak match is no reason to ask
    _other(base, 2, "Office Clerk")
    assert _hide(client, r"\bdock\b").status_code == 303
    assert "dock" in rules.read_text()


def test_good_matches_are_shown_and_nothing_is_saved(client, base, rules) -> None:
    _other(base, 1, "Dock Planner <b>", company="Lakeside Supply")
    before = _state(base)
    r = _hide(client, r"\bdock\b")
    assert r.status_code == 200
    assert GOOD_ONE in r.text
    assert "Dock Planner &lt;b&gt;, Lakeside Supply" in r.text
    assert "Dock Supervisor" not in r.text  # the job it came from is not counted
    assert "These jobs stay on your list." in visible_text(r.text)
    assert_plain(r.text)
    assert not rules.exists() and _state(base) == before


def test_confirming_saves_the_rule_that_was_shown(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    pattern = r'\bdock\b|"a" & <b>'
    page = _hide(client, pattern).text
    fields = _fields(page)
    assert fields["pattern"] == [pattern]
    r = client.post("/jobs/fp/hide-like-this", data=fields, follow_redirects=False)
    assert r.status_code == 303 and "done=hidden" in r.headers["location"]
    assert config_loader.prefilter_title_pattern_present(pattern)


@pytest.mark.parametrize(
    ("query", "data", "back"),
    [
        ("", {}, "/jobs/fp/#actions"),
        ("?from=jobs&view=new", {}, None),
        ("", {"next": "decide", "n": "2", "skip": ["aa11", "bb22"]}, "/decide/?n=2&skip=aa11&skip=bb22"),
    ],
)
def test_cancel_goes_back_where_the_user_was_with_no_notice(client, base, rules, query, data, back) -> None:
    _other(base, 1, "Dock Planner")
    before = _state(base)
    page = _hide(client, "dock", url=f"/jobs/fp/hide-like-this{query}", **data).text
    link = html.unescape(re.search(r'<a class="btn" href="([^"]*)">Cancel</a>', page).group(1))  # type: ignore[union-attr]
    assert "done=" not in link and "action_error=" not in link
    if back is not None:
        assert link == back
    else:
        assert link.startswith("/jobs/fp/?from=jobs")
        assert "hide-like-this?from=jobs" in page  # confirming keeps the origin too
    assert client.get(link).status_code == 200
    assert not rules.exists() and _state(base) == before
    if data:
        assert _fields(page)["skip"] == ["aa11", "bb22"]


def test_most_jobs_needs_twenty_and_more_than_half(client, base, rules) -> None:
    for n in range(1, 10):
        _other(base, n, "Dock Hand", relevance_score=2)
    for n in range(10, 19):
        _other(base, n, "Office Clerk", relevance_score=2)
    assert _hide(client, "dock").status_code == 303  # 10 of 19 match
    rules.unlink()
    config_loader._reset_cache()
    _other(base, 19, "Office Clerk", relevance_score=2)
    assert _hide(client, "dock").status_code == 303  # 10 of 20 is half, not more
    rules.unlink()
    config_loader._reset_cache()
    _other(base, 20, "Dock Hand", relevance_score=2, stage="rejected")
    r = _hide(client, "dock")  # 11 of 21, whatever the stage
    assert r.status_code == 200 and MOST in r.text and ALSO not in r.text
    assert_plain(r.text)
    assert not rules.exists()


def test_both_cases_give_the_broad_words_first_then_the_list(client, base, rules) -> None:
    for n in range(20):
        _other(base, n, f"Planner {n}")
    text = visible_text(_hide(client, ".").text)
    assert text.index("Use more words from the title") < text.index(ALSO) < text.index("Planner")
    assert "good or strong matches on your list" not in text
    assert len(re.findall(r"Planner \d+", text)) == 8 and "and 12 more" in text


def test_archived_and_outreach_jobs_are_not_counted(client, base, rules) -> None:
    _other(base, 1, "Dock Planner", archived_at="2026-03-11T00:00:00+00:00")
    _other(base, 2, "[SPEC] Dock Planner", synthetic=1)
    _other(base, 3, "Dock Planner", stage="applied")
    assert _hide(client, "dock").status_code == 303


def test_a_pattern_that_cannot_be_saved_is_refused_not_asked_about(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    config_loader.add_prefilter_title_pattern("(?P<a>crane)")
    for bad in ("x*", "dock(", "(?i)dock", "(?P<a>dock)"):
        r = _hide(client, bad)
        assert r.status_code == 303 and "action_error=hide_pattern" in r.headers["location"]


def test_a_saved_rule_is_asked_about_only_when_it_was_narrowed(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    config_loader.add_prefilter_title_pattern("dock")
    assert _hide(client, "dock").status_code == 303
    config_loader.set_title_rule_exceptions("operator_added", "dock", ("planner",))
    assert GOOD_ONE in _hide(client, "dock").text
    assert config_loader.load_rule_exceptions()  # still narrowed: nothing changed yet


def test_a_rule_saved_in_another_category_is_not_asked_about(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    config_loader.add_prefilter_title_pattern("dock", category="auto_added")
    assert _hide(client, "dock").status_code == 303


def test_a_title_that_no_rule_hides_is_not_listed(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    rules.write_text("hard_rejects: {}\ncontext_suppressors: ['planner']\n")
    config_loader._reset_cache()
    assert _hide(client, "dock").status_code == 303


def test_the_address_opened_as_a_link_goes_to_the_job_page(client, base, rules) -> None:
    r = client.get("/jobs/fp/hide-like-this?from=next", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jobs/fp/?from=next#actions"
    assert not rules.exists()


def test_a_bad_place_in_the_deck_is_dropped_from_cancel(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    assert 'href="/decide/"' in _hide(client, "dock", next="decide", n="1&x=<", skip="<b>").text


def test_the_board_answers_a_confirmed_narrowed_rule_without_an_error(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    config_loader.add_prefilter_title_pattern("dock")
    config_loader.set_title_rule_exceptions("operator_added", "dock", ("planner",))
    assert GOOD_ONE in _exclude(client, "dock").text
    assert "duplicate" not in _exclude(client, "dock", confirm="1").text
    assert not config_loader.load_rule_exceptions()


def test_the_board_saves_a_rule_whose_exceptions_were_left_behind(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    rules.write_text(
        "hard_rejects: {spam: [crane]}\n"
        "rule_exceptions:\n  - {category: operator_added, pattern: dock, except: [planner]}\n"
    )
    config_loader._reset_cache()
    assert GOOD_ONE in _exclude(client, "dock").text
    _exclude(client, "dock", confirm="1")
    assert config_loader.prefilter_title_pattern_present("dock")


def test_the_question_uses_the_file_as_it_is_now(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    assert GOOD_ONE in _hide(client, "dock").text
    rules.write_text("hard_rejects: {}\ncontext_suppressors: ['planner']\n")  # edited on disk, no cache reset
    assert _hide(client, "dock").status_code == 303


def test_describing_what_to_avoid_is_never_asked_about(client, base, monkeypatch) -> None:
    monkeypatch.setattr(hide_check, "question", lambda *a, **kw: pytest.fail("asked"))
    r = client.post("/jobs/fp/hide-like-this", data={"choice": "describe", "sentence": "x"}, follow_redirects=False)
    assert r.status_code == 303


def test_the_classic_board_asks_in_its_cell(client, base, rules) -> None:
    _other(base, 1, "Dock Planner")
    _other(base, 2, "Dock Clerk")
    before = _state(base)
    cell = _exclude(client, '"dock|dock"|dock').text
    assert GOOD_TWO in cell and cell.strip().startswith("<td") and "Dock Clerk, Lakeside Supply" in cell
    assert 'hx-get="/board/jobs/fp/exclude/cell"' in cell
    assert 'value="&#34;dock|dock&#34;|dock"' in cell
    assert client.get("/board/jobs/fp/exclude/cell", headers=HX).status_code == 200
    assert not rules.exists() and _state(base) == before
    assert GOOD_TWO not in _exclude(client, "dock", confirm="1").text
    assert config_loader.prefilter_title_pattern_present("dock")
