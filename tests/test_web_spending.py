"""The Spending page, ``GET /spending/`` (#1405, plan Task 4).

Every job here is fictional. The figures and rules are tested in ``tests/test_spending.py``; these tests
pin what reaches the user: the page, the four tiles, the budget and credit words, the per-job list, the
order of the reads (credit before the snapshot, never inside it), that the page reads and writes nothing,
and that the Setup menu of every page links to it (#1406).
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader, cost_rollups, openrouter_credits
from findajob.openrouter_credits import CreditInfo, CreditLookup
from findajob.web.app import create_app
from findajob.web.routes import materials
from findajob.web.routes import next_steps as next_route
from findajob.web.routes import spending as spending_route
from findajob.web.routes.settings_models import format_cost
from tests.conftest import init_test_db
from tests.job_page_seed import _connect, client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=ZoneInfo("UTC"))  # a Wednesday; the week began Sunday Mar 15
UNKNOWN = CreditLookup(status="unknown", info=None)


class _FrozenDatetime(datetime):
    """``datetime`` whose ``now()`` is NOW: ``weekly_spend`` reads the clock itself and takes no ``now=``."""

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return NOW if tz is None else NOW.astimezone(tz)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr("findajob.cost_rollups.datetime", _FrozenDatetime)
    monkeypatch.setattr(spending_route, "_now", lambda: NOW)


@pytest.fixture(autouse=True)
def _credit(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """No test reaches the network. The list records each call to the credit lookup."""
    openrouter_credits.reset_cache_for_tests()
    calls: list[str] = []

    def lookup() -> CreditLookup:
        calls.append("credit")
        return UNKNOWN

    monkeypatch.setattr(openrouter_credits, "credit_lookup", lookup)
    monkeypatch.setattr(openrouter_credits, "credit_remaining", lambda: None)
    yield calls
    openrouter_credits.reset_cache_for_tests()


@pytest.fixture(autouse=True)
def _ceiling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ceiling file in tmp, absent until a test writes it: the checkout's own config never decides a result."""
    path = tmp_path / "ceiling-config" / "spend_ceiling.txt"
    path.parent.mkdir()
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", path)
    return path


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _cost(base: Path, job_id: str | None, operation: str, usd: float, at: str = "2026-03-14 10:00:00") -> None:
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) VALUES (?, ?, 'm', ?, ?)",
            (job_id, operation, usd, at),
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


def _main(html: str) -> str:
    """The page's own markup, without the top bar (which links to Spending from the Setup menu)."""
    return html.split("<main", 1)[1].split("</main>", 1)[0]


def _get(client: TestClient) -> str:
    response = client.get("/spending/")
    assert response.status_code == 200
    return response.text


# ── the page ──────────────────────────────────────────────────────────────────


def test_page_has_the_heading_and_the_four_tiles(client: TestClient) -> None:
    html = _get(client)
    text = visible_text(html)
    assert "<title>Spending - findajob</title>" in html
    assert re.search(r"<h1[^>]*>Spending</h1>", html)
    assert "What findajob's AI work has cost. Each figure is what your AI provider charged." in text
    for label in ("This week", "This month so far", "Likely this month", "Credit left"):
        assert label in text
    assert "Since Sunday." in text
    assert "If the last seven days' pace keeps up." in text
    assert_plain(html)


def test_figures_come_from_the_cost_log(base: Path, client: TestClient) -> None:
    jid = seed_job(base, fingerprint="fp-a")
    _cost(base, jid, "resume_tailor", 1.25, "2026-03-16 10:00:00")  # this week and this month
    _cost(base, jid, "resume_tailor", 3.0, "2026-03-02 10:00:00")  # this month only
    text = visible_text(_get(client))
    assert "$1.25" in text
    assert "$4.25" in text
    assert "about $" in text
    assert "$7.25" not in text  # a total of both rows plus a double count would be wrong


def test_the_page_is_not_cached_into_a_write(base: Path, client: TestClient) -> None:
    """A read: no write reaches the database or the cost log."""
    before = _count(base)
    _get(client)
    assert _count(base) == before


def _count(base: Path) -> tuple[int, int]:
    conn = _connect(base)
    try:
        return (
            conn.execute("SELECT COUNT(*) FROM cost_log").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0],
        )
    finally:
        conn.close()


# ── the budget ────────────────────────────────────────────────────────────────


def test_with_a_budget_the_month_says_so_and_links_to_it(_ceiling: Path, client: TestClient) -> None:
    _ceiling.write_text("50\n", encoding="utf-8")
    html = _get(client)
    text = visible_text(html)
    assert "Of your $50.00 monthly budget." in text
    assert "No monthly budget." not in text
    assert "Set a budget" not in text
    assert "nearly used" not in text and "used up" not in text
    assert 'href="/settings/spend-ceiling/"' not in html  # nothing to change while the budget is fine


def test_without_a_budget_the_month_says_so_and_offers_one(client: TestClient) -> None:
    html = _get(client)
    text = visible_text(html)
    assert "No monthly budget." in text
    assert "Of your" not in text
    assert "Set a budget" in text
    assert "Change budget" not in text
    assert 'href="/settings/spend-ceiling/"' in html


@pytest.mark.parametrize(
    ("spent", "shown", "hidden"),
    [
        (42.5, "Your monthly budget is nearly used.", "Your monthly budget is used up."),
        (50.0, "Your monthly budget is used up.", "Your monthly budget is nearly used."),
    ],
)
def test_a_budget_nearly_or_fully_used_shows_a_notice(
    base: Path, _ceiling: Path, client: TestClient, spent: float, shown: str, hidden: str
) -> None:
    _ceiling.write_text("50\n", encoding="utf-8")
    _cost(base, seed_job(base, fingerprint="fp-a"), "resume_tailor", spent, "2026-03-05 10:00:00")
    html = _get(client)
    text = visible_text(html)
    assert shown in text
    assert hidden not in text
    assert "Change budget" in text
    assert "Set a budget" not in text
    assert 'href="/settings/spend-ceiling/"' in html
    assert_plain(html)


def test_used_up_notice_says_what_it_means(base: Path, _ceiling: Path, client: TestClient) -> None:
    _ceiling.write_text("50\n", encoding="utf-8")
    _cost(base, seed_job(base, fingerprint="fp-a"), "resume_tailor", 51.0, "2026-03-05 10:00:00")
    text = visible_text(_get(client))
    assert (
        "Your monthly budget is used up. findajob has paused its AI work until next month, "
        "or until you raise the budget." in text
    )


# ── credit ────────────────────────────────────────────────────────────────────


def _lookup(monkeypatch: pytest.MonkeyPatch, result: CreditLookup) -> None:
    monkeypatch.setattr(openrouter_credits, "credit_lookup", lambda: result)


def test_credit_unknown_says_it_is_not_available(client: TestClient) -> None:
    text = visible_text(_get(client))
    assert "Not available for your account right now." in text
    assert "No limit set on your AI key." not in text
    assert "Running low." not in text


def test_credit_with_no_limit_says_so(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _lookup(monkeypatch, CreditLookup("no_limit", None))
    text = visible_text(_get(client))
    assert "No limit set on your AI key." in text
    assert "Not available for your account right now." not in text


def test_credit_figure_when_there_is_plenty(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _lookup(monkeypatch, CreditLookup("ok", CreditInfo(remaining_usd=12.5, state="normal")))
    text = visible_text(_get(client))
    assert "$12.50" in text
    assert "Running low." not in text
    assert "Not available for your account right now." not in text


def test_credit_running_low_shows_the_pill(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _lookup(monkeypatch, CreditLookup("ok", CreditInfo(remaining_usd=3.0, state="amber")))
    html = _get(client)
    text = visible_text(html)
    assert "$3.00" in text
    assert "Running low." in text
    assert_plain(html)


# ── cost per job ──────────────────────────────────────────────────────────────


def test_a_job_with_spend_is_a_row_linked_to_its_page(base: Path, client: TestClient) -> None:
    jid = seed_job(base, fingerprint="fp-a", title="Operations Coordinator", company="Lakeside Supply")
    _cost(base, jid, "company_researcher", 0.30)
    _cost(base, jid, "resume_tailor", 0.20)
    html = _get(client)
    text = visible_text(html)
    assert "Cost per job" in text
    assert "Operations Coordinator at Lakeside Supply" in text
    assert format_cost(0.50) in text
    assert format_cost(0.30) in text and format_cost(0.20) in text
    assert "/jobs/fp-a/" in _hrefs(html)
    assert "What it paid for" in text
    assert "Researching the company" in text
    assert "Writing the application" in text
    assert "Nothing yet. Costs show here once findajob researches a job for you." not in text
    assert "Checking each new job costs a little too. That is in the totals above, not in this list." in text
    assert "The 20 most recent jobs." not in text
    assert_plain(html)


def test_a_job_with_only_a_match_check_is_not_listed(base: Path, client: TestClient) -> None:
    only_match = seed_job(base, fingerprint="fp-score", title="Dock Supervisor", company="Riverbend Goods")
    _cost(base, only_match, "score", 0.02)
    researched = seed_job(base, fingerprint="fp-prep", title="Operations Coordinator", company="Lakeside Supply")
    _cost(base, researched, "resume_tailor", 0.20)
    html = _get(client)
    assert "Operations Coordinator at Lakeside Supply" in visible_text(html)
    assert "Dock Supervisor" not in visible_text(html)
    assert "/jobs/fp-score/" not in _hrefs(html)
    assert "/jobs/fp-prep/" in _hrefs(html)


def test_without_costs_the_list_says_so(client: TestClient) -> None:
    text = visible_text(_get(client))
    assert "Nothing yet. Costs show here once findajob researches a job for you." in text
    assert "What it paid for" not in text
    assert "usually costs about" not in text
    assert "The 20 most recent jobs." not in text


def test_typical_cost_and_the_cap_note(base: Path, client: TestClient) -> None:
    for i in range(20):
        _cost(base, seed_job(base, fingerprint=f"fp-{i}"), "resume_tailor", 0.40, "2026-03-10 10:00:00")
    text = visible_text(_get(client))
    assert f"Researching a job and writing its application usually costs about {format_cost(0.40)}." in text
    assert "The 20 most recent jobs." in text


def test_a_row_never_shows_a_cost_operation_name(base: Path, client: TestClient) -> None:
    jid = seed_job(base, fingerprint="fp-a")
    for op in ("company_researcher", "resume_tailor", "interview_prep", "podcast_tts_deep_dive", "mystery_operation"):
        _cost(base, jid, op, 0.10)
    text = visible_text(_get(client))
    for name in ("company_researcher", "resume_tailor", "interview_prep", "podcast_tts", "mystery_operation"):
        assert name not in text
    assert "Other" in text
    assert "Interview prep" in text


# ── order of reads ────────────────────────────────────────────────────────────


def test_credit_is_read_once_and_before_the_snapshot(
    base: Path, monkeypatch: pytest.MonkeyPatch, _credit: list[str]
) -> None:
    order: list[str] = []
    real = spending_route.read_snapshot

    @contextlib.contextmanager
    def recording(db: sqlite3.Connection) -> Iterator[None]:
        order.append("snapshot")
        with real(db):
            yield

    monkeypatch.setattr(spending_route, "read_snapshot", recording)
    monkeypatch.setattr(openrouter_credits, "credit_lookup", lambda: (order.append("credit"), UNKNOWN)[1])
    assert client_for(base).get("/spending/").status_code == 200
    assert order == ["credit", "snapshot"]


# ── classification and links ──────────────────────────────────────────────────


def test_no_unsafe_route_under_spending() -> None:
    app = create_app(
        companies_root=Path("/nonexistent"), db_path=Path("/nonexistent.db"), base_root=Path("/nonexistent")
    )
    found = [
        (route.path, sorted(route.methods or ()))  # type: ignore[attr-defined]
        for route in app.routes
        if getattr(route, "path", "").startswith("/spending")
    ]
    assert found, "the route is not mounted"
    for path, methods in found:
        assert set(methods) <= {"GET", "HEAD"}, (path, methods)


def test_a_stack_that_has_not_onboarded_is_sent_to_onboarding(tmp_path: Path) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    response = TestClient(app, follow_redirects=False).get("/spending/")
    assert response.status_code == 307
    assert response.headers["location"] == "/onboarding/"
    assert "Spending" not in visible_text(response.text)


@pytest.mark.parametrize("url", ["/", "/next/", "/jobs/", "/learned/", "/docs/", "/ingest/", "/spending/", "/about/"])
def test_the_setup_menu_links_to_spending_in_both_layouts(client: TestClient, url: str) -> None:
    """Spending is the fourth Setup item, on a classic page and on a redesigned one (#1406)."""
    response = client.get(url)
    assert response.status_code == 200, url
    bar = re.search(r'<header class="ui-top">.*?</header>|<nav\b.*?</nav>', response.text, flags=re.S)
    assert bar, url
    assert '<a href="/spending/"' in bar.group(0), url


def test_next_steps_does_not_link_to_spending_in_its_default_state(
    base: Path, _ceiling: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No budget, or a budget that is fine, with credit unknown: no money card, so no See spending button."""
    monkeypatch.setattr(next_route, "_now", lambda: NOW.replace(tzinfo=None))
    for ceiling in (None, "50\n"):
        if ceiling is not None:
            _ceiling.write_text(ceiling, encoding="utf-8")
            _cost(base, seed_job(base, fingerprint="fp-a"), "resume_tailor", 5.0, "2026-03-05 10:00:00")
        response = client.get("/next/")
        assert response.status_code == 200
        if ceiling is not None:
            # The budget-is-fine state is real: this month has spend, under the nearly-used line, and no card says so.
            conn = _connect(base)
            try:
                assert 0 < cost_rollups.spend_this_month(conn, "UTC", now=NOW) < 0.8 * 50
            finally:
                conn.close()
            assert "monthly budget" not in visible_text(response.text)
        assert not any(h.startswith("/spending") for h in _hrefs(_main(response.text))), ceiling
        assert 'href="/spending/' not in _main(response.text), ceiling


@pytest.mark.parametrize(
    ("spent", "credit_state", "title"),
    [
        (45.0, None, "Your monthly budget is nearly used"),
        (50.0, None, "Your monthly budget is used up"),
        (1.0, "amber", "Your AI credit is running low"),
    ],
)
def test_next_steps_links_to_spending_only_from_a_money_card(
    base: Path,
    _ceiling: Path,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    spent: float,
    credit_state: str | None,
    title: str,
) -> None:
    monkeypatch.setattr(next_route, "_now", lambda: NOW.replace(tzinfo=None))
    _ceiling.write_text("50\n", encoding="utf-8")
    _cost(base, seed_job(base, fingerprint="fp-a"), "resume_tailor", spent, "2026-03-05 10:00:00")
    if credit_state:
        _lookup(monkeypatch, CreditLookup(status="ok", info=CreditInfo(remaining_usd=2.0, state=credit_state)))  # type: ignore[arg-type]
    html = client.get("/next/").text
    assert title in visible_text(html)
    assert [h for h in _hrefs(_main(html)) if h.startswith("/spending")] == ["/spending/"]
    # The link sits in the card: its button is the only place the page's own content names Spending.
    assert _main(html).count("/spending") == 1
    assert "See spending" in visible_text(html)


# ── cost of a request ─────────────────────────────────────────────────────────


def _bulk(base: Path, n: int) -> None:
    for i in range(n):
        jid = seed_job(base, fingerprint=f"bulk-{i}", title=f"Dock Planner {i}")
        _cost(base, jid, "company_researcher", 0.30, "2026-03-10 10:00:00")
        _cost(base, jid, "resume_tailor", 0.10, "2026-03-16 10:00:00")
        _cost(base, jid, "score", 0.01, "2026-03-16 11:00:00")


def _statements(base: Path) -> list[str]:
    seen: list[str] = []
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)

    def traced() -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(base / "pipeline.db", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(seen.append)
        try:
            yield conn
        finally:
            conn.close()

    app.dependency_overrides[materials.get_db] = traced
    assert TestClient(app).get("/spending/").status_code == 200
    return seen


def test_the_number_of_queries_does_not_grow_with_the_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A guard against a per-job query (D9): 5 and 60 jobs with spend cost the same statements."""
    (tmp_path / "few").mkdir()
    (tmp_path / "many").mkdir()
    few_base = make_base(tmp_path / "few", monkeypatch)
    many_base = make_base(tmp_path / "many", monkeypatch)
    _bulk(few_base, 5)
    _bulk(many_base, 60)
    few = _statements(few_base)
    many = _statements(many_base)
    assert len(few) == len(many), (len(few), len(many))
    assert 5 <= len(many) <= 30, len(many)
