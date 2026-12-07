"""One top bar in both layouts (#1406).

The redesigned layout (``ui/base.html``) and the classic one (``_nav.html``) loop over the same lists
in ``findajob.web.nav``. These tests render a page of each layout and pin that the two bars show the
same three items and the same seven Setup items, in order, that every link is a real GET route, that
the right item is marked, and that no spend chip is left in either bar. Each probe also asserts its
layout marker, so a test cannot pass on two pages of one layout.
"""

from __future__ import annotations

import re
import sqlite3
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Match

from findajob import config_loader
from findajob.web import nav
from findajob.web.app import create_app
from tests.conftest import init_test_db
from tests.job_page_seed import seed_job
from tests.test_web_ui_shell import base as base  # noqa: F401  (fixture)

TAILWIND = "tailwindcss-play"
NEW_CSS = "/static/ui.css"

MAIN = [("/next/", "Next steps"), ("/jobs/", "All jobs"), ("/learned/", "Learned")]
SETUP = [
    ("/ingest/", "Add a job"),
    ("/config/", "Your profile and search files"),
    ("/settings/reject-reasons/", "Settings"),
    ("/settings/archive-old/", "Archive old jobs"),
    ("/spending/", "Spending"),
    ("/tools/", "Tools"),
    ("/docs/", "Help"),
    ("/about/", "About"),
]

# The pages probed in each layout. The review pages under /board/ were restyled with Learned (#1405).
OLD_PAGES = ["/docs/", "/ingest/", "/tools/", "/config/"]
NEW_PAGES = ["/next/", "/jobs/", "/learned/", "/about/", "/board/filter-proposals/"]


class _Anchors(HTMLParser):
    """Every anchor in a fragment: (href, text, aria-current, class)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[dict[str, str]] = []
        self._open: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            a = {k: v or "" for k, v in attrs}
            self._open = {
                "href": a.get("href", ""),
                "text": "",
                "current": a.get("aria-current", ""),
                "class": a.get("class", ""),
            }
            self.anchors.append(self._open)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._open = None

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._open["text"] += data


def _bar(html: str) -> str:
    """The top bar's markup: the classic <nav> or the redesigned <header class="ui-top">."""
    m = re.search(r'<header class="ui-top">.*?</header>', html, flags=re.S) or re.search(
        r"<nav\b[^>]*>.*?</nav>", html, flags=re.S
    )
    assert m, "no top bar"
    return m.group(0)


def _anchors(html: str) -> list[dict[str, str]]:
    p = _Anchors()
    p.feed(_bar(html))
    out = []
    for a in p.anchors:
        a["text"] = " ".join(a["text"].split())
        out.append(a)
    return out


def _links(html: str) -> list[tuple[str, str]]:
    """The bar's (href, label) pairs, leaving out the brand and the bell."""
    return [(a["href"], a["text"]) for a in _anchors(html)[1:] if a["href"] != "/notifications/"]


@pytest.fixture()
def app(base: Path):  # noqa: F811
    return create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)


@pytest.fixture()
def client(app) -> TestClient:
    return TestClient(app)


def _marked(html: str) -> list[str]:
    return [a["text"] for a in _anchors(html) if a["current"] == "page"]


def _layout(html: str, path: str) -> None:
    if path in OLD_PAGES:
        assert TAILWIND in html, f"{path} is not the classic layout"
        assert NEW_CSS not in html, path
    else:
        assert NEW_CSS in html, f"{path} is not the redesigned layout"
        assert TAILWIND not in html, path


@pytest.mark.parametrize("path", OLD_PAGES + NEW_PAGES)
def test_both_layouts_show_the_same_items_in_the_same_order(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 200, path
    _layout(r.text, path)
    assert _links(r.text) == MAIN + SETUP, path


def test_the_lists_are_the_ones_in_the_nav_module() -> None:
    assert [(i.href, i.label) for i in nav.NAV_ITEMS] == MAIN
    assert list(nav.SETUP_ITEMS) == SETUP


@pytest.mark.parametrize("path", ["/docs/", "/next/"])
def test_the_brand_links_to_next_steps_in_both_layouts(client: TestClient, path: str) -> None:
    anchors = _anchors(client.get(path).text)
    assert anchors[0]["href"] == "/next/"
    assert "findajob" in anchors[0]["text"].replace("\n", "")


def test_every_link_in_the_bar_is_a_registered_get_route(app, client: TestClient) -> None:
    hrefs = {h for h, _ in MAIN + SETUP}
    for path in ("/docs/", "/next/"):
        hrefs |= {a["href"] for a in _anchors(client.get(path).text)}
    assert {"/next/", "/jobs/", "/learned/", "/about/", "/spending/"} <= hrefs
    for href in sorted(hrefs):
        scope = {"type": "http", "method": "GET", "path": href}
        assert any(route.matches(scope)[0] == Match.FULL for route in app.routes), f"{href} is not a GET route"


@pytest.mark.parametrize(
    ("path", "label"),
    [
        ("/board/filter-proposals/", "Learned"),
        ("/board/rejections-review/", "Learned"),
        ("/board/score-check/", "Learned"),
        ("/learned/", "Learned"),
        ("/jobs/", "All jobs"),
        ("/next/", "Next steps"),
        ("/decide/", "Next steps"),
    ],
)
def test_the_right_item_is_marked(client: TestClient, path: str, label: str) -> None:
    r = client.get(path)
    assert r.status_code == 200, path
    assert _marked(r.text) == [label], path


@pytest.mark.parametrize("path", ["/docs/", "/ingest/", "/tools/", "/config/", "/about/", "/spending/"])
def test_a_setup_page_marks_no_top_bar_item(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 200, path
    assert _marked(r.text) == [], path


def test_the_classic_bar_does_not_boost_its_links(client: TestClient) -> None:
    r = client.get("/docs/")
    assert re.search(r"<nav\b[^>]*hx-boost=\"false\"", r.text)
    # The classic layout boosts its own links on <body>, so the opt-out has something to override.
    assert re.search(r"<body\b[^>]*hx-boost=\"true\"", r.text)


@pytest.mark.classic_pages
def test_the_classic_bar_marks_next_steps_on_the_classic_home(client: TestClient) -> None:
    """With the rollback switch on, the old home renders again: the one classic page a top-bar item marks."""
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 200
    assert TAILWIND in r.text and NEW_CSS not in r.text
    assert _marked(r.text) == ["Next steps"]
    nav_html = _bar(r.text)
    assert 'aria-current="page"' in nav_html and "bg-slate-600" in nav_html


def test_the_classic_setup_menu_opens_and_closes_like_the_new_one(client: TestClient) -> None:
    for path in ("/docs/", "/next/"):
        html = _bar(client.get(path).text)
        assert "<details" in html and "<summary" in html, path
        assert "@click.outside" in html and "@keydown.escape" in html, path


@pytest.mark.parametrize("path", ["/docs/", "/next/"])
def test_the_bell_keeps_its_badge_poll(client: TestClient, path: str) -> None:
    html = client.get(path).text
    assert 'href="/notifications/"' in html
    assert 'hx-get="/notifications/badge"' in html and 'hx-trigger="load, every 60s"' in html


def test_the_bell_is_left_out_before_onboarding(tmp_path: Path) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    html = TestClient(app).get("/docs/").text
    assert "/notifications/badge" not in html


def _seed_spend(base: Path) -> None:
    jid = seed_job(base, fingerprint="sp1")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) "
            "VALUES (?, 'resume_tailor', 'm', 3.5, datetime('now'))",
            (jid,),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("spend", [False, True])
@pytest.mark.parametrize("path", ["/docs/", "/ingest/", "/next/", "/jobs/", "/about/"])
def test_no_spend_chip_in_either_bar(
    base: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    spend: bool,
) -> None:
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", base / "candidate_context" / "profile.md")
    if spend:
        _seed_spend(base)
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    r = TestClient(app).get(path)
    assert r.status_code == 200, path
    assert "nav-credits" not in r.text
    assert "nav-credit-remaining" not in r.text
    assert "this month" not in _bar(r.text).lower(), path


def test_the_redesigned_layout_has_no_footer(client: TestClient) -> None:
    r = client.get("/next/")
    assert r.status_code == 200
    assert 'data-testid="app-version"' not in r.text
    assert "<footer" not in r.text


# --- the matching rule ---------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "href"),
    [
        ("/", "/next/"),
        ("/next/", "/next/"),
        ("/decide/", "/next/"),
        ("/decide/s9", "/next/"),
        ("/jobs/", "/jobs/"),
        ("/jobs/s9/", "/jobs/"),
        ("/learned/", "/learned/"),
        ("/board/score-check/", "/learned/"),
        ("/board/filter-proposals/", "/learned/"),
        ("/board/rejections-review/", "/learned/"),
        ("/board/dashboard", None),
        ("/board/applied", None),
        ("/tools/", None),
        ("/ingest/", None),
        ("/settings/models/", None),
        ("/about/", None),
        ("", None),
    ],
)
def test_active_href_picks_the_longest_matching_prefix(path: str, href: str | None) -> None:
    assert nav.active_href(path) == href
