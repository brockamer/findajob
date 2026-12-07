"""A job opened from the decide deck returns to the deck (#1461 follow-up).

The deck's "Open the job page" link carries ``from=decide`` with the deck's own ``n`` and ``skip``. The job
page links back to the deck at the same place ("Back to new matches"), and Pass and Later from that page
answer 303 to the deck one card further on, as they do from the card itself. ``from`` is a name, ``n`` and
``skip`` are checked by ``return_to.parse_n`` and ``parse_skips``, and nothing else a request sends is echoed.

Every job here is fictional.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader
from findajob.web import all_jobs, return_to
from findajob.web.return_to import BACK_TO_NEW_MATCHES, DECIDE, Origin
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import visible_text


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _config_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()


@pytest.fixture()
def client(base: Path) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _seed_deck(base: Path) -> None:
    """Three matches, best first: the deck deals ``d1``, then ``d2``, then ``d3``."""
    for i, score in ((1, 9), (2, 8), (3, 7)):
        seed_job(base, fingerprint=f"d{i}", title=f"Dock Supervisor {i}", relevance_score=score)


def _html(client: TestClient, url: str) -> str:
    r = client.get(url)
    assert r.status_code == 200, (url, r.status_code)
    return r.text


def _links(html: str) -> list[tuple[str, str]]:
    return [
        (m.group(1).replace("&amp;", "&"), re.sub(r"<[^>]+>", "", m.group(2)).strip())
        for m in re.finditer(r'<a [^>]*href="([^"]*)"[^>]*>(.*?)</a>', html, re.S)
    ]


def _query(url: str) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(url).query, keep_blank_values=True)


# ── the deck links with its place ──────────────────────────────────────────────


def test_the_card_links_to_the_posting_with_the_deck_place(base: Path, client: TestClient) -> None:
    _seed_deck(base)
    html = _html(client, "/decide/")
    assert 'href="/jobs/d1/?from=decide&amp;n=0"' in html
    html = _html(client, "/decide/?n=2&skip=x1&skip=x2")
    assert 'href="/jobs/d1/?from=decide&amp;n=2&amp;skip=x1&amp;skip=x2"' in html


# ── the job page ───────────────────────────────────────────────────────────────


def test_the_back_link_reads_back_to_new_matches_and_returns_to_the_same_card(base: Path, client: TestClient) -> None:
    _seed_deck(base)
    html = _html(client, "/jobs/d1/?from=decide&n=2&skip=x1&skip=x2")
    back = [(h, t) for h, t in _links(html) if t.startswith("Back to")]
    assert back == [("/decide/?n=2&skip=x1&skip=x2", "Back to new matches")]
    assert BACK_TO_NEW_MATCHES == "Back to new matches"
    deck = _html(client, back[0][0])
    assert "Dock Supervisor 1" in visible_text(deck)


def test_every_form_on_the_page_carries_the_deck_place(base: Path, client: TestClient) -> None:
    _seed_deck(base)
    html = _html(client, "/jobs/d1/?from=decide&n=2&skip=x1")
    posts = [a.replace("&amp;", "&") for a in re.findall(r'<form[^>]*method="post"[^>]*action="([^"]*)"', html)]
    assert posts
    for action in posts:
        assert action.endswith("?from=decide&n=2&skip=x1"), action


def test_pass_returns_to_the_deck_one_card_on(base: Path, client: TestClient) -> None:
    _seed_deck(base)
    r = client.post("/jobs/d1/pass?from=decide&n=2&skip=x1", data={"reason": "Other"})
    assert (r.status_code, r.headers["location"]) == (303, "/decide/?n=3&skip=x1")
    deck = _html(client, r.headers["location"])
    text = visible_text(deck)
    assert "Dock Supervisor 2" in text and "Dock Supervisor 1" not in text
    assert "4 of 5" in text  # n=3 passed, two jobs left: the position and total move with n


def test_later_returns_to_the_deck_one_card_on(base: Path, client: TestClient) -> None:
    _seed_deck(base)
    r = client.post("/jobs/d1/later?from=decide&n=0")
    assert r.headers["location"] == "/decide/?n=1"
    assert "Dock Supervisor 2" in visible_text(_html(client, r.headers["location"]))


def test_a_second_pass_goes_to_the_same_place_as_the_first(base: Path, client: TestClient) -> None:
    _seed_deck(base)
    first = client.post("/jobs/d1/pass?from=decide&n=0", data={"reason": "Other"})
    second = client.post("/jobs/d1/pass?from=decide&n=0", data={"reason": "Other"})
    assert first.headers["location"] == second.headers["location"] == "/decide/?n=1"


def test_a_refused_action_stays_on_the_job_page_with_the_deck_place(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="ap", stage="applied")
    r = client.post("/jobs/ap/later?from=decide&n=2&skip=x1")
    assert r.headers["location"] == "/jobs/ap/?from=decide&n=2&skip=x1&action_error=stale#actions"


def test_pass_with_the_deck_place_does_not_follow_a_next_name(base: Path, client: TestClient) -> None:
    """``next=decide`` on the form keeps its own answer (the deck's n is the form's, not the origin's)."""
    _seed_deck(base)
    r = client.post("/jobs/d1/pass?from=decide&n=2", data={"next": "decide", "n": "5", "reason": "Other"})
    assert r.headers["location"] == "/decide/?n=6"


def test_the_deck_after_a_pass_shows_the_next_card_and_the_end_when_none_is_left(
    base: Path, client: TestClient
) -> None:
    seed_job(base, fingerprint="only", title="Dock Supervisor 1")
    r = client.post("/jobs/only/pass?from=decide&n=0", data={"reason": "Other"})
    text = visible_text(_html(client, r.headers["location"]))
    assert "Dock Supervisor 1" not in text
    assert "Read the posting" not in text


# ── the origin is validated ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "query",
    [
        "from=decide&n=abc",
        "from=decide&n=99999",
        "from=decide&n=-1",
        "from=decide&n=1&skip=../x&skip=a%20b",
        "from=decide&n=1&skip=https://evil.example/",
    ],
)
def test_a_crafted_deck_place_is_dropped_and_never_echoed(base: Path, client: TestClient, query: str) -> None:
    _seed_deck(base)
    html = _html(client, f"/jobs/d1/?{query}")
    assert "evil.example" not in html and "../x" not in html and "a b" not in html and "abc" not in html
    back = [h for h, t in _links(html) if t.startswith("Back to")]
    assert back and back[0].startswith("/decide/") and "evil" not in back[0]
    for key, value in _query(back[0]):
        assert key in ("n", "skip")
        assert re.fullmatch(r"[0-9]{1,4}" if key == "n" else r"[A-Za-z0-9_-]{1,64}", value)


def test_skips_are_capped_at_the_decks_own_limit(base: Path, client: TestClient) -> None:
    _seed_deck(base)
    skips = "&".join(f"skip=s{i}" for i in range(250))
    html = _html(client, f"/jobs/d1/?from=decide&n=1&{skips}")
    back = [h for h, t in _links(html) if t.startswith("Back to")][0]
    kept = [v for k, v in _query(back) if k == "skip"]
    assert len(kept) == return_to.MAX_SKIPS and kept[-1] == "s249"


# ── units ──────────────────────────────────────────────────────────────────────


def test_origin_from_reads_the_deck_place() -> None:
    origin = all_jobs.origin_from({"from": "decide", "n": "2", "skip": "a,b", "view": "x", "junk": "1"})
    assert origin == Origin(DECIDE, (("n", "2"), ("skip", "a"), ("skip", "b")))
    assert origin.query() == "?from=decide&n=2&skip=a&skip=b"
    assert origin.back_label == "Back to new matches"
    assert all_jobs.origin_from({"from": "decide"}) == Origin(DECIDE, ())
    assert all_jobs.origin_from({"from": "decide", "n": "x", "skip": "a b,,c"}) == Origin(DECIDE, (("skip", "c"),))


def test_origin_list_url_for_the_deck() -> None:
    origin = Origin(DECIDE, (("n", "2"), ("skip", "a")))
    assert origin.list_url() == "/decide/?n=2&skip=a"
    assert origin.list_url(done="passed", job="fp") == "/decide/?n=3&skip=a"
    assert origin.list_url(done="later", job="fp") == "/decide/?n=3&skip=a"
    assert origin.list_url(done="withdrew", job="fp") == "/decide/?n=2&skip=a"
    assert Origin(DECIDE, ()).list_url(done="passed", job="fp") == "/decide/"
    assert Origin(DECIDE, (("n", "1000"),)).list_url(done="passed", job="fp") == "/decide/"


@pytest.mark.parametrize(("route", "stage"), [("they-passed", "applied"), ("withdrew", "applied")])
def test_they_passed_and_withdrew_stay_on_the_job_page(base: Path, client: TestClient, route: str, stage: str) -> None:
    """The deck has no result line for them, so a post that carries the deck's place is answered by the job page."""
    seed_job(base, fingerprint="ap", stage=stage)
    r = client.post(f"/jobs/ap/{route}?from=decide&n=2&skip=x1", data={"reason": "Position filled"})
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/ap/?from=decide&n=2&skip=x1#actions"
    again = client.post(f"/jobs/ap/{route}?from=decide&n=2&skip=x1", data={"reason": "Position filled"})
    assert again.headers["location"] == "/jobs/ap/?from=decide&n=2&skip=x1#actions"


def test_only_later_and_pass_answer_for_the_deck() -> None:
    deck = Origin(DECIDE, (("n", "2"),))
    assert [deck.answers(c) for c in sorted(return_to.LIST_DONE)] == [
        c in (return_to.LATER, return_to.PASSED) for c in sorted(return_to.LIST_DONE)
    ]
    assert all(Origin("jobs", ()).answers(c) and return_to.NEXT_ORIGIN.answers(c) for c in return_to.LIST_DONE)
