"""The Learned page, ``GET /learned/``, and Undo through the existing rule revert (#1405, plan Task 5).

Every job and company here is fictional. The rules behind each card are tested in ``tests/test_learned.py``;
these tests pin what reaches the user: the page and its five cards, the Undo form, the revert route's
additive ``next=learned`` answer (and that any other ``next`` is ignored), the notices, that the page reads
and writes nothing, that no unsafe route lives under ``/learned``, and that the top bar links to it (#1406).
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader, openrouter_credits
from findajob.web.app import create_app
from findajob.web.routes import learned as learned_route
from findajob.web.routes import materials
from tests.conftest import init_test_db
from tests.job_page_seed import _connect, client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=ZoneInfo("UTC"))
RULE = r"\bfleet\s+readiness\b"


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(learned_route, "_now", lambda: NOW)


@pytest.fixture(autouse=True)
def _credit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old nav chips ask for credit: no test reaches the network."""
    openrouter_credits.reset_cache_for_tests()
    monkeypatch.setattr(openrouter_credits, "credit_lookup", lambda: openrouter_credits.CreditLookup("unknown", None))
    monkeypatch.setattr(openrouter_credits, "credit_remaining", lambda: None)
    yield
    openrouter_credits.reset_cache_for_tests()


@pytest.fixture(autouse=True)
def _rules_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The revert gate edits the prefilter rules file: point it into tmp, never the checkout's."""
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "prefilter_rules.yaml")
    config_loader._reset_cache()


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _no_redirects(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _applied(base: Path, pattern: str = RULE, decided_at: str = "2026-03-10 09:00:00", sample: list[str] | None = None):
    conn = _connect(base)
    try:
        cur = conn.execute(
            "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, decided_at, support_sample, "
            "affected_jobs) VALUES (?, ?, 'auto_added', 'applied', ?, ?, '[]')",
            (pattern, pattern, decided_at, json.dumps(sample or [])),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _status(base: Path, proposal_id: int) -> str:
    conn = _connect(base)
    try:
        return conn.execute("SELECT status FROM filter_proposals WHERE id=?", (proposal_id,)).fetchone()["status"]
    finally:
        conn.close()


def _feedback(base: Path, job_id: str, title: str, reason: str) -> None:
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO feedback_log (job_id, title, company, reject_reason) VALUES (?, ?, 'Lakeside Supply', ?)",
            (job_id, title, reason),
        )
        conn.commit()
    finally:
        conn.close()


def _suggestion(base: Path, n: int, action: str = "pending", at: str | None = None) -> None:
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO rejection_suggestions (gmail_message_id, received_at, detected_at, sender, subject, "
            "body_excerpt, extracted_company, matched_job_id, match_status, confidence, suggested_reason, "
            "user_action, user_action_at) VALUES (?, '2026-03-02 10:00:00', '2026-03-02 11:00:00', "
            "'hr@example.org', 'Your application', 'No.', 'Riverbend Goods', NULL, 'none', 'high', "
            "'company_rejection', ?, ?)",
            (f"msg{n}", action, at),
        )
        conn.commit()
    finally:
        conn.close()


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        href = dict(attrs).get("href")
        if href is not None:
            self.hrefs.append(href)


def _hrefs(html: str) -> list[str]:
    parser = _Links()
    parser.feed(html)
    return parser.hrefs


def _main_hrefs(html: str) -> list[str]:
    """The links inside <main>: the page's own, not the top bar's."""
    return _hrefs(html.split("<main", 1)[1].split("</main>", 1)[0])


def _get(client: TestClient, url: str = "/learned/") -> str:
    response = client.get(url)
    assert response.status_code == 200, url
    return response.text


# ── the page ──────────────────────────────────────────────────────────────────


def test_page_has_the_heading_and_the_five_cards(client: TestClient) -> None:
    html = _get(client)
    text = visible_text(html)
    assert "<title>What findajob learned - findajob</title>" in html
    assert re.search(r"<h1[^>]*>What findajob learned</h1>", html)
    assert "findajob's questions show up in Next steps. This page keeps the record." in text
    for title in (
        "Is the match working?",
        "Why you passed",
        "Rules in use",
        "Companies found for you",
        "Emails you confirmed",
    ):
        assert title in text
    assert 'href="/board/score-check/"' in html
    assert "Details" in text
    assert [h for h in _main_hrefs(html) if h.startswith("/spending")] == []  # the page itself links to no Spending
    assert "Undo" not in text and "See all" not in text and "Answer" not in text  # nothing to act on yet
    assert_plain(html)


def test_the_match_card_gives_the_verdict_in_words(client: TestClient) -> None:
    text = visible_text(_get(client))
    assert "Not enough answers yet." in text
    assert "applications with an answer" not in text  # nothing to base it on yet


def test_why_you_passed_counts_reasons_and_hides_titles(base: Path, client: TestClient) -> None:
    for i, (title, reason) in enumerate(
        [
            ("Operations Coordinator", "Skills Mismatch"),
            ("Office Manager", "Skills Mismatch"),
            ("Dock Supervisor", "Geography"),
        ]
    ):
        _feedback(base, seed_job(base, fingerprint=f"fp{i}", title=title), title, reason)
    html = _get(client)
    text = visible_text(html)
    assert "Skills Mismatch: 2 jobs" in text
    assert "Geography: 1 job" in text
    assert "You haven't passed on any jobs yet." not in text
    assert "Operations Coordinator" not in text and "Office Manager" not in text
    assert "See all" not in text  # three reasons or fewer fit on the card


def test_why_you_passed_with_nothing_passed(client: TestClient) -> None:
    html = _get(client)
    assert "You haven't passed on any jobs yet." in visible_text(html)
    assert "See all" not in visible_text(html)
    assert "/board/filter-proposals/#passed" not in html


def test_more_than_three_reasons_offer_see_all(base: Path, client: TestClient) -> None:
    for i, reason in enumerate(["Skills Mismatch", "Geography", "Compensation", "Seniority"]):
        _feedback(base, seed_job(base, fingerprint=f"fp{i}", title=f"Role {i}"), f"Role {i}", reason)
    html = _get(client)
    assert "See all" in visible_text(html)
    assert 'href="/board/filter-proposals/#passed"' in html
    assert visible_text(html).count(": 1 job") == 3  # the card names the top three of the four only
    assert "You haven't passed on any jobs yet." not in visible_text(html)


# ── rules in use ──────────────────────────────────────────────────────────────


def test_a_rule_in_use_shows_its_words_and_an_undo_form(base: Path, client: TestClient) -> None:
    pid = _applied(base)
    html = _get(client)
    text = visible_text(html)
    assert "Hides titles with “fleet readiness”" in text
    assert "Added Mar 10" in text
    assert "1 rule hides jobs. Undo it if you change your mind." in text
    assert f'action="/board/filter-proposals/{pid}/revert"' in html
    assert re.search(r'<input[^>]*name="next"[^>]*value="learned"|<input[^>]*value="learned"[^>]*name="next"', html)
    assert "Undo this rule?" in text
    assert "Jobs this rule hid when you turned it on come back. findajob won't suggest this rule again." in text
    assert "Undo rule" in text
    assert "fleet\\s+" not in html and "\\bfleet" not in html  # the pattern is never shown
    assert "No rules hide jobs yet." not in text
    assert_plain(html)


def test_two_rules_each_have_their_own_undo(base: Path, client: TestClient) -> None:
    first = _applied(base, decided_at="2026-03-09 09:00:00")
    second = _applied(base, r"\bwarehouse\s+lead\b", decided_at="2026-03-11 09:00:00")
    html = _get(client)
    assert "2 rules hide jobs. Undo any of them." in visible_text(html)
    assert html.index(f"/{second}/revert") < html.index(f"/{first}/revert")  # newest first
    assert len(set(re.findall(r'<dialog class="sheet" id="([^"]+)"', html))) == 2


def test_no_rules_says_so(client: TestClient) -> None:
    html = _get(client)
    text = visible_text(html)
    assert "No rules hide jobs yet. findajob suggests one when it spots a pattern in the jobs you pass on." in text
    assert "/revert" not in html
    assert "Undo rule" not in text


def test_a_reverted_rule_is_not_listed(base: Path, client: TestClient) -> None:
    pid = _applied(base)
    conn = _connect(base)
    try:
        conn.execute("UPDATE filter_proposals SET status='reverted' WHERE id=?", (pid,))
        conn.commit()
    finally:
        conn.close()
    html = _get(client)
    assert "fleet readiness" not in html
    assert f"/{pid}/revert" not in html


# ── undo through the existing revert route ────────────────────────────────────


def test_undo_with_next_learned_goes_back_to_the_page(base: Path) -> None:
    pid = _applied(base)
    client = _no_redirects(base)
    response = client.post(f"/board/filter-proposals/{pid}/revert", data={"next": "learned"})
    assert response.status_code == 303
    assert response.headers["location"] == "/learned/?done=rule_undone"
    assert _status(base, pid) == "reverted"
    conn = _connect(base)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM config_changes WHERE changed_by='auto_tuner_revert' AND lever='prefilter_rules'"
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == 1
    # Undoing it again: the gate refuses, the page says it was already undone.
    again = client.post(f"/board/filter-proposals/{pid}/revert", data={"next": "learned"})
    assert again.status_code == 303
    assert again.headers["location"] == "/learned/?action_error=rule_gone"
    assert _status(base, pid) == "reverted"


@pytest.mark.parametrize(
    "target",
    ["https://evil.example/", "//x", "/learned/", "/learned", "xlearned", "Learned", "learned ", "http://example.org"],
)
def test_any_other_next_is_ignored(base: Path, target: str) -> None:
    pid = _applied(base)
    response = _no_redirects(base).post(f"/board/filter-proposals/{pid}/revert", data={"next": target})
    assert response.status_code == 303
    assert response.headers["location"] == "/board/filter-proposals/"
    assert "evil" not in response.headers["location"]
    assert _status(base, pid) == "reverted"  # the gate itself is unchanged


def test_without_next_the_answer_is_as_it_was(base: Path) -> None:
    pid = _applied(base)
    response = _no_redirects(base).post(f"/board/filter-proposals/{pid}/revert")
    assert response.status_code == 303
    assert response.headers["location"] == "/board/filter-proposals/"


def test_an_htmx_request_is_answered_as_it_was_even_with_next_learned(base: Path) -> None:
    pid = _applied(base)
    response = _no_redirects(base).post(
        f"/board/filter-proposals/{pid}/revert", data={"next": "learned"}, headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert response.text == ""
    assert _status(base, pid) == "reverted"


def test_undo_on_an_unknown_rule_says_it_is_gone(base: Path) -> None:
    response = _no_redirects(base).post("/board/filter-proposals/9999/revert", data={"next": "learned"})
    assert response.status_code == 303
    assert response.headers["location"] == "/learned/?action_error=rule_gone"


def test_the_undo_round_trip_lands_on_a_page_that_says_so(base: Path, client: TestClient) -> None:
    pid = _applied(base)
    response = client.post(f"/board/filter-proposals/{pid}/revert", data={"next": "learned"})  # follows the 303
    assert response.status_code == 200
    text = visible_text(response.text)
    assert "Rule undone. Those jobs are back." in text
    assert "fleet readiness" not in text
    assert "No rules hide jobs yet." in text


# ── notices ───────────────────────────────────────────────────────────────────


def test_notices_are_fixed_sentences(client: TestClient) -> None:
    done = visible_text(_get(client, "/learned/?done=rule_undone"))
    assert "Rule undone. Those jobs are back." in done
    assert "That rule was already undone." not in done
    gone = visible_text(_get(client, "/learned/?action_error=rule_gone"))
    assert "That rule was already undone." in gone
    assert "Rule undone. Those jobs are back." not in gone


@pytest.mark.parametrize(
    "query",
    ["done=<script>alert(1)</script>", "action_error=<script>", "done=rule_gone", "action_error=rule_undone"],
)
def test_any_other_notice_value_shows_nothing_and_is_not_echoed(client: TestClient, query: str) -> None:
    html = _get(client, f"/learned/?{query}")
    text = visible_text(html)
    assert "<script>" not in html
    assert "Rule undone." not in text and "already undone" not in text
    assert 'role="status"' not in html


# ── the other cards ───────────────────────────────────────────────────────────


def test_the_companies_card_reads_the_weekly_file(base: Path, client: TestClient) -> None:
    (base / "candidate_context").mkdir()
    (base / "candidate_context" / "discovered_companies.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-03-16T04:00:00+00:00",
                "companies": [{"name": "Lakeside Supply"}, {"name": "Riverbend Goods"}],
            }
        ),
        encoding="utf-8",
    )
    text = visible_text(_get(client))
    assert "2 companies, updated 2 days ago." in text
    assert "Including Lakeside Supply and Riverbend Goods." in text
    assert "findajob looks for companies once a week." not in text


def test_the_companies_card_before_the_first_search(client: TestClient) -> None:
    text = visible_text(_get(client))
    assert "findajob looks for companies once a week. The first list appears after that." in text
    assert "Including" not in text


def test_emails_card_with_pending_offers_answer(base: Path, client: TestClient) -> None:
    _suggestion(base, 1, "confirmed", "2026-03-05 10:00:00")
    _suggestion(base, 2, "pending")
    _suggestion(base, 3, "pending")
    html = _get(client)
    text = visible_text(html)
    assert "1 rejection recorded from your inbox this month." in text
    assert "2 more are waiting for your answer." in text
    assert "Answer" in text
    assert 'href="/board/rejections-review/"' in html


def test_emails_card_with_nothing_pending_has_no_answer_button(base: Path, client: TestClient) -> None:
    _suggestion(base, 1, "confirmed", "2026-03-05 10:00:00")
    html = _get(client)
    text = visible_text(html)
    assert "1 rejection recorded from your inbox this month." in text
    assert "waiting for your answer" not in text
    assert "Answer" not in text
    assert "/board/rejections-review/" not in html


def test_emails_from_last_month_are_not_counted(base: Path, client: TestClient) -> None:
    _suggestion(base, 1, "confirmed", "2026-02-27 10:00:00")
    text = visible_text(_get(client))
    assert "No rejections recorded from your inbox this month." in text
    assert "1 rejection recorded" not in text


def test_no_money_on_the_page(base: Path, client: TestClient) -> None:
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) "
            "VALUES (NULL, 'resume_tailor', 'm', 1.25, '2026-03-16 10:00:00')"
        )
        conn.commit()
    finally:
        conn.close()
    _applied(base)
    _suggestion(base, 1, "pending")
    html = _get(client)
    assert [h for h in _main_hrefs(html) if h.startswith("/spending")] == []
    text = visible_text(html)
    assert "$" not in text and "¢" not in text
    assert "1.25" not in text


# ── guard, classification, linked ──────────────────────────────────────────


def test_without_onboarding_the_page_goes_to_onboarding(tmp_path: Path) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    response = TestClient(app, follow_redirects=False).get("/learned/")
    assert response.status_code == 307


def test_only_the_rule_forms_are_unsafe_under_learned(base: Path) -> None:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    found = [
        (method, route.path)  # type: ignore[attr-defined]
        for route in app.routes
        for method in (getattr(route, "methods", None) or ())
        if route.path.startswith("/learned") and method not in ("GET", "HEAD")  # type: ignore[attr-defined]
    ]
    assert sorted(found) == [
        ("POST", "/learned/my-rules/{rule_id}/undo"),
        ("POST", "/learned/title-rules/{rule_id}/hide-all"),
        ("POST", "/learned/title-rules/{rule_id}/keep"),
        ("POST", "/learned/title-rules/{rule_id}/narrow"),
        ("POST", "/learned/title-rules/{rule_id}/show"),
    ]
    paths = sorted(route.path for route in app.routes if route.path.startswith("/learned"))  # type: ignore[attr-defined]
    assert paths == [
        "/learned/",
        "/learned/my-rules/{rule_id}/undo",
        "/learned/title-rules/{rule_id}/hide-all",
        "/learned/title-rules/{rule_id}/keep",
        "/learned/title-rules/{rule_id}/narrow",
        "/learned/title-rules/{rule_id}/show",
    ]


def test_the_page_writes_nothing(base: Path, client: TestClient) -> None:
    _applied(base)
    _suggestion(base, 1, "pending")
    _get(client)
    _get(client, "/learned/?done=rule_undone")
    conn = _connect(base)
    try:
        assert conn.execute("SELECT COUNT(*) FROM config_changes").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM filter_proposals").fetchone()[0] == "applied"
    finally:
        conn.close()


@pytest.mark.parametrize(
    "url",
    ["/", "/next/", "/jobs/", "/docs/", "/ingest/", "/board/score-check/", "/board/filter-proposals/", "/learned/"],
)
def test_the_top_bar_links_to_learned_in_both_layouts(base: Path, client: TestClient, url: str) -> None:
    """Learned is the third item of the top bar on a classic page and on a redesigned one (#1406)."""
    _applied(base)
    response = client.get(url)
    assert response.status_code == 200, url
    bar = re.search(r'<header class="ui-top">.*?</header>|<nav\b.*?</nav>', response.text, flags=re.S)
    assert bar, url
    assert '<a href="/learned/"' in bar.group(0), url


# ── cost of a request ─────────────────────────────────────────────────────────


def _statements(base: Path, url: str) -> list[str]:
    seen: list[str] = []
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)

    def traced():
        conn = sqlite3.connect(base / "pipeline.db", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(seen.append)
        try:
            yield conn
        finally:
            conn.close()

    app.dependency_overrides[materials.get_db] = traced
    assert TestClient(app).get(url).status_code == 200
    return seen


def _bulk(base: Path, n: int) -> None:
    for i in range(n):
        job = seed_job(base, fingerprint=f"bulk{i}", title=f"Role {i}")
        _feedback(base, job, f"Role {i}", ["Skills Mismatch", "Geography", "Compensation"][i % 3])
        _applied(base, rf"\bpattern{i}\b", decided_at=f"2026-03-{10 + i % 8:02d} 09:00:00")
        _suggestion(base, i, ["pending", "confirmed", "reassigned"][i % 3], "2026-03-05 10:00:00")


def test_the_number_of_queries_does_not_grow_with_the_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A guard against a per-row query: 5 and 60 jobs, rules and emails cost the same statements."""
    (tmp_path / "few").mkdir()
    (tmp_path / "many").mkdir()
    few_base = make_base(tmp_path / "few", monkeypatch)
    many_base = make_base(tmp_path / "many", monkeypatch)
    _bulk(few_base, 5)
    _bulk(many_base, 60)
    few = _statements(few_base, "/learned/")
    many = _statements(many_base, "/learned/")
    assert len(few) == len(many), (len(few), len(many))
    assert 5 <= len(many) <= 40, len(many)
