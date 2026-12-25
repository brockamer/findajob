"""The All jobs list, ``GET /jobs/`` and ``GET /jobs/rows`` (#1403, Task 5).

Every job here is fictional. The page is one plain GET form (search, sort links, a Filters sheet)
over the list state in the URL; "Show more" and the poll of the rows in flight (#1138) are the only HTMX on
it. The top bar links to it (#1406).
"""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader, prep_queue_worker
from findajob.llm import free_mode
from findajob.web import all_jobs, job_story
from findajob.web.app import create_app
from tests.conftest import init_test_db
from tests.job_page_seed import add_posting_check, add_stage, client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text

HX = {"HX-Request": "true"}


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 12))


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No reject_reasons.yaml: the page reads the built-in reasons, never a file on this machine."""
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


class _Tags(HTMLParser):
    """Every start tag as ``(tag, attrs)``, and every ``src`` / ``href`` value."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def _tags(html: str) -> list[tuple[str, dict[str, str | None]]]:
    parser = _Tags()
    parser.feed(html)
    return parser.tags


def _get(client: TestClient, url: str, **kw) -> str:
    response = client.get(url, **kw)
    assert response.status_code == 200, (url, response.status_code)
    assert_plain(response.text)
    return response.text


def _list_text(html: str) -> str:
    """What the list itself says: from the list to the first sheet."""
    return visible_text(html[html.index('class="jlist"') : html.index("<dialog")])


class _Tops(HTMLParser):
    """The tags directly inside the first ``<ul class="jlist">`` (or at the top of a fragment)."""

    def __init__(self, *, in_list: bool) -> None:
        super().__init__()
        self.depth = 0 if not in_list else -1
        self.in_list = in_list
        self.tops: list[tuple[str, str]] = []
        self.done = False

    _VOID = {"input", "br", "img", "hr", "meta", "link"}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.done:
            return
        a = dict(attrs)
        if self.in_list and self.depth == -1:
            if tag == "ul" and "jlist" in (a.get("class") or ""):
                self.depth = 0
            return
        if self.depth == 0:
            self.tops.append((tag, a.get("class") or ""))
        if tag not in self._VOID:
            self.depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self.done or (self.in_list and self.depth == -1):
            return
        self.depth -= 1
        if self.in_list and self.depth < 0:
            self.done = True


def _list_children(html: str) -> list[tuple[str, str]]:
    """Every direct child of the page's list as ``(tag, class)``."""
    parser = _Tops(in_list=True)
    parser.feed(html)
    return parser.tops


def _fragment_tops(html: str) -> list[tuple[str, str]]:
    parser = _Tops(in_list=False)
    parser.feed(html)
    return parser.tops


def _seed_each_view(base: Path) -> None:
    """One job in each of a few chips, each with its own title."""
    seed_job(base, fingerprint="s9", title="Dock Supervisor", relevance_score=9, created_at="2026-03-10T14:00:00+00:00")
    seed_job(base, fingerprint="fa", title="Stock Clerk", relevance_score=5)
    seed_job(base, fingerprint="wk", title="Night Porter", relevance_score=3)
    seed_job(base, fingerprint="ap", title="Yard Lead", stage="applied", stage_updated="2026-03-08 09:00:00")
    seed_job(
        base, fingerprint="ip", title="Forklift Trainer", stage="prep_in_progress", stage_updated="2026-03-11 09:00:00"
    )
    seed_job(base, fingerprint="lt", title="Route Planner", stage="waitlisted", stage_updated="2026-03-09 09:00:00")


# ── Default view and chips ─────────────────────────────────────────────────────


def test_the_default_page_is_all_jobs_with_the_all_chip_current_and_the_counts(base: Path, client: TestClient) -> None:
    _seed_each_view(base)
    html = _get(client, "/jobs/")
    text = visible_text(html)
    assert "<title>All jobs - findajob</title>" in html
    assert "<h1>All jobs</h1>" in html
    nav = html[html.index('aria-label="Which jobs"') :]
    nav = nav[: nav.index("</nav>")]
    assert 'class="chip on" href="/jobs/?view=all" aria-current="true"' in nav
    assert re.search(r">All <span class=\"n\">6</span>", nav)
    assert re.search(r">New <span class=\"n\">1</span>", nav)
    assert re.search(r">Researching <span class=\"n\">1</span>", nav)
    assert re.search(r">Applied <span class=\"n\">1</span>", nav)
    assert re.search(r">Later <span class=\"n\">1</span>", nav)
    assert nav.count('aria-current="true"') == 1
    # A chip with no jobs is not offered (Open question 8): All and the current chip stay.
    assert "Backup" not in nav and "Offer" not in nav and "Withdrew" not in nav
    assert "Dock Supervisor" in text


def test_a_chip_links_to_its_view_and_keeps_the_search(base: Path, client: TestClient) -> None:
    _seed_each_view(base)
    plain = _get(client, "/jobs/")
    assert 'href="/jobs/?view=new"' in plain
    searched = _get(client, "/jobs/?q=dock&sort=company&show=pay&rows=compact")
    # A chip keeps the search, filters and sort but not the row choices (each chip has its own, #1403 ruling).
    assert 'href="/jobs/?view=new&amp;q=dock&amp;sort=company"' in searched
    assert 'href="/jobs/?view=new&amp;q=dock&amp;sort=company&amp;show=pay' not in searched
    assert 'href="/jobs/?view=new&amp;q=dock"' not in searched


def test_the_current_chip_shows_even_with_no_jobs_and_a_chip_with_none_is_hidden(
    base: Path, client: TestClient
) -> None:
    seed_job(base, fingerprint="one", relevance_score=9)
    html = _get(client, "/jobs/?view=later")
    nav = html[html.index('aria-label="Which jobs"') :]
    nav = nav[: nav.index("</nav>")]
    assert re.search(r'aria-current="true">Later <span class="n">0</span>', nav)
    assert "Backup" not in nav


def test_the_archived_chip_shows_with_its_count_and_lists_only_archived_jobs(base: Path, client: TestClient) -> None:
    _seed_each_view(base)
    seed_job(
        base,
        fingerprint="ar",
        title="Pier Scheduler",
        company="Larkspur Provisioning",
        stage="applied",
        stage_updated="2026-03-04 09:00:00",
        archived_at="2026-03-10T09:00:00+00:00",
    )
    html = _get(client, "/jobs/?view=archived")
    nav = html[html.index('aria-label="Which jobs"') :]
    nav = nav[: nav.index("</nav>")]
    assert re.search(r'aria-current="true">Archived <span class="n">1</span>', nav)
    # All no longer counts an archived job, and it lists none.
    assert re.search(r">All <span class=\"n\">6</span>", nav)
    text = _list_text(html)
    assert "Pier Scheduler" in text and "Archived" in text and "Dock Supervisor" not in text
    assert "Pier Scheduler" not in visible_text(_get(client, "/jobs/"))
    assert "Pier Scheduler" not in visible_text(_get(client, "/jobs/?view=applied"))


def test_the_archived_chip_is_hidden_when_empty_unless_it_is_current(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="one", relevance_score=9)
    quiet = visible_text(_get(client, "/jobs/"))
    assert "Archived" not in quiet
    html = _get(client, "/jobs/?view=archived")
    nav = html[html.index('aria-label="Which jobs"') :]
    nav = nav[: nav.index("</nav>")]
    assert re.search(r'aria-current="true">Archived <span class="n">0</span>', nav)


def test_each_chip_lists_its_own_rows(base: Path, client: TestClient) -> None:
    _seed_each_view(base)
    expected = {
        "all": {"Dock Supervisor", "Stock Clerk", "Night Porter", "Yard Lead", "Forklift Trainer", "Route Planner"},
        "new": {"Dock Supervisor"},
        "fair": {"Stock Clerk"},
        "weak": {"Night Porter"},
        "applied": {"Yard Lead"},
        "researching": {"Forklift Trainer"},
        "later": {"Route Planner"},
    }
    everything = set().union(*expected.values())
    for view, titles in expected.items():
        text = visible_text(_get(client, f"/jobs/?view={view}"))
        for title in titles:
            assert title in text, (view, title)
        for title in everything - titles:
            assert title not in text, (view, title)


def test_an_unknown_view_renders_the_default_and_echoes_nothing(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="one", title="Dock Supervisor")
    html = _get(client, "/jobs/?view=<b>x</b>")
    assert "<b>x</b>" not in html
    assert "&lt;b&gt;x&lt;/b&gt;" not in html
    assert 'class="chip on" href="/jobs/?view=all"' in html


def test_a_search_is_escaped_where_it_is_shown(base: Path, client: TestClient) -> None:
    html = _get(client, "/jobs/?q=%3Cscript%3Ealert(1)%3C/script%3E")
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_rows_link_to_the_job_page(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9", title="Dock Supervisor")
    html = _get(client, "/jobs/")
    # The link carries the list's own state, so the job page links back to it (#1461).
    assert 'href="/jobs/s9/?from=jobs&amp;view=all"' in html
    assert 'href="/jobs/s9"' not in html and "/jobs/id-s9" not in html
    assert "Dock Supervisor" in visible_text(html)
    assert "Lakeside Supply" in visible_text(html)
    assert "[SPEC]" not in html


# ── The form, the sort and the Filters sheet ───────────────────────────────────


def test_search_is_one_plain_get_form_and_sort_is_links(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9")
    html = _get(client, "/jobs/?view=weak&sort=company&show=pay&rows=compact")
    tags = _tags(html)
    toolbar = _tags(html[: html.index("<dialog")])
    forms = [a for t, a in tags if t == "form" and a.get("action") == "/jobs/"]
    assert forms and all(f.get("method") == "get" for f in forms)
    search = next(a for t, a in tags if t == "input" and a.get("name") == "q")
    assert search["type"] == "search"
    assert search["placeholder"] == "Search"
    assert search["aria-label"] == "Search titles, companies, places and your notes"
    hidden = {a["name"]: a.get("value") for t, a in toolbar if t == "input" and a.get("type") == "hidden"}
    assert hidden["view"] == "weak" and hidden["sort"] == "company" and hidden["rows"] == "compact"
    assert hidden["show"] == "pay"
    # The sort menu is links to the same list with another sort.
    for label in (
        "Best match first",
        "Newest found first",
        "Newest posted first",
        "Company A to Z",
        "Recently changed",
        "Newest applied first",
    ):
        assert f">{label}</a>" in html, label
    assert 'href="/jobs/?view=weak&amp;sort=found&amp;show=pay&amp;rows=compact"' in html
    # The #1218 rule by construction: no HTMX on the page's own inputs, selects or forms, and no push-url at all.
    assert "hx-push-url" not in html
    for tag, attrs in tags:
        if tag in ("input", "select", "form", "textarea"):
            assert not [k for k in attrs if k.startswith("hx-")], (tag, attrs)


def test_the_filters_sheet_is_a_dialog_with_every_field(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9")
    html = _get(client, "/jobs/?match=strong,fair&remote=Hybrid&found_from=2026-03-01&people=1")
    start = html.index('id="filters-sheet"')
    sheet = html[html.rindex("<dialog", 0, start) : html.index("</dialog>", start)]
    text = visible_text(sheet)
    for word in (
        "Filters",
        "How good a match",
        "Strong match",
        "Good match",
        "Fair match",
        "Weak match",
        "Where you'd work",
        "Remote",
        "Hybrid",
        "On-site",
        "Found between",
        "Applied between",
        "From",
        "To",
        "People you know",
        "Has documents",
        "Posting closed",
        "Show jobs",
        "Clear filters",
    ):
        assert word in text, word
    tags = _tags(sheet)
    inputs = {(a["name"], a.get("value")): a for t, a in tags if t == "input" and a.get("name")}
    # Every control belongs to the page's one search form, and the current picks are checked.
    assert all(a.get("form") == "jobs-form" for a in inputs.values())
    assert "checked" in inputs[("match", "strong")] and "checked" in inputs[("match", "fair")]
    assert "checked" not in inputs[("match", "weak")]
    assert "checked" in inputs[("remote", "Hybrid")]
    assert inputs[("found_from", "2026-03-01")]["type"] == "date"
    assert "checked" in inputs[("people", "1")] and "checked" not in inputs[("docs", "1")]
    assert "checked" not in inputs[("closed", "1")]
    assert 'href="/jobs/?view=all"' in sheet  # Clear filters
    assert "<form" not in sheet.replace('<form method="dialog">', "")  # no nested forms: the head's own


def test_the_show_on_each_row_sheet_lists_the_choices_and_the_compact_toggle(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9")
    html = _get(client, "/jobs/?q=dock&show=pay,notes&rows=compact")
    start = html.index('id="show-sheet"')
    sheet = html[html.rindex("<dialog", 0, start) : html.index("</dialog>", start)]
    text = visible_text(sheet)
    for word in (
        "Show on each row",
        "Location",
        "Pay",
        "People you know",
        "Found date",
        "Applied here before",
        "Your notes",
        "Compact rows",
        "One line per job, without the extras above.",
    ):
        assert word in text, word
    inputs = {(a["name"], a.get("value")): a for t, a in _tags(sheet) if t == "input" and a.get("name")}
    assert "checked" in inputs[("show", "pay")] and "checked" in inputs[("show", "notes")]
    assert "checked" not in inputs[("show", "place")]
    assert "checked" in inputs[("rows", "compact")]
    assert inputs[("q", "dock")]["type"] == "hidden"
    # The sheet's own choices are not repeated as hidden fields.
    assert not [k for k in inputs if k[0] == "show" and inputs[k]["type"] == "hidden" and k[1]]
    buttons = [t for t, a in _tags(html) if t == "button" and a.get("data-sheet") in ("filters-sheet", "show-sheet")]
    assert len(buttons) == 2


def test_submitting_the_show_sheet_names_every_choice_and_an_empty_choice_means_none(
    base: Path, client: TestClient
) -> None:
    seed_job(base, fingerprint="s9", comp_estimate="Pay band A", user_notes="Called the dock lead.")
    # The sheet sends one ``show`` per ticked box and an always-present empty one.
    both = _get(client, "/jobs/?view=all&show=&show=pay&show=notes")
    text = visible_text(both)
    assert "Pay band A" in text and "Called the dock lead." in text
    none = visible_text(_get(client, "/jobs/?view=all&show="))
    assert "Pay band A" not in none and "Called the dock lead." not in none
    # Repeated match picks are one filter.
    seed_job(base, fingerprint="wk", title="Night Porter", relevance_score=3)
    picked = visible_text(_get(client, "/jobs/?view=all&match=weak&match=strong"))
    assert "Night Porter" in picked and "Operations Coordinator" in picked


def test_the_toolbar_has_a_copy_link_button(base: Path, client: TestClient) -> None:
    html = _get(client, "/jobs/")
    assert "Copy link" in visible_text(html)
    assert any(t == "button" and "data-copy-link" in a for t, a in _tags(html))
    # It is a plain button: it must not submit the search form or carry HTMX.
    copy = next(a for t, a in _tags(html) if t == "button" and "data-copy-link" in a)
    assert copy.get("type") == "button" and not [k for k in copy if k.startswith("hx-")]
    assert "Copied" not in visible_text(html) and "Couldn't copy" not in visible_text(html)


_ALL_JOBS_JS = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web" / "static" / "all_jobs.js"


_CLIPBOARD_JS = _ALL_JOBS_JS.parent / "clipboard.js"


def test_the_page_loads_the_clipboard_helper_then_all_jobs_js_and_the_copy_button_has_a_live_region(
    base: Path, client: TestClient
) -> None:
    seed_job(base, fingerprint="s9")
    html = _get(client, "/jobs/")
    helper = '<script src="/static/clipboard.js" defer></script>'
    script = '<script src="/static/all_jobs.js" defer></script>'
    assert html.count(helper) == 1 and html.count(script) == 1
    assert html.index(helper) < html.index(script)  # deferred scripts run in order
    assert "/static/decide.js" not in html and "/static/job_page.js" not in html
    assert any(t == "button" and "data-copy-link" in a for t, a in _tags(html))
    status = [a for t, a in _tags(html) if t == "span" and "data-copy-status" in a]
    assert len(status) == 1 and status[0].get("role") == "status"
    assert status[0].get("aria-live") != "off"
    # The helper is for this page only for now: no other page loads it.
    assert "/static/clipboard.js" not in client.get("/decide/").text


def test_all_jobs_js_says_copied_or_failed_for_three_seconds_and_guards_its_elements() -> None:
    js = _ALL_JOBS_JS.read_text()
    assert "window.findajobCopyText(location.href)" in js
    assert "Link copied." in js
    assert "Couldn't copy the link. Copy it from the address bar." in js
    assert "copied ? COPIED : FAILED" in js and "say(FAILED)" in js
    assert "3000" in js and "setTimeout" in js
    # Each handler does nothing when its element is missing.
    assert "[data-copy-link]" in js and "[data-copy-status]" in js
    assert "if (button)" in js and "if (!status) return;" in js and "if (current &&" in js
    # The chip that is on scrolls into view on load.
    assert ".chip.on" in js and "scrollIntoView" in js
    # The address bar keeps its own path: no pushState, no hx-push-url, no history writes at all.
    assert "pushState" not in js and "hx-push-url" not in js and "history." not in js
    # No dependency: plain script, no module syntax, no CDN; the copy lives in the helper only.
    assert "import " not in js and "http://" not in js and "https://" not in js
    assert "execCommand" not in js and "navigator.clipboard" not in js


def test_clipboard_js_writes_with_the_clipboard_api_then_falls_back_to_a_textarea() -> None:
    js = _CLIPBOARD_JS.read_text()
    assert "window.findajobCopyText = function (text)" in js and "Promise.resolve(" in js
    # First path: the clipboard API.
    assert "navigator.clipboard.writeText(text)" in js
    # The fallback runs when the API is missing (plain http) and when its promise rejects.
    guard = "if (!navigator.clipboard || !navigator.clipboard.writeText) {"
    assert guard + "\n      return Promise.resolve(copyWithTextarea(text));" in js
    assert "function () { return true; },\n      function () { return copyWithTextarea(text); }" in js
    # The fallback: an off-screen read-only textarea, selected, copied, and always removed.
    assert "createElement('textarea')" in js and "setAttribute('readonly', '')" in js
    assert "area.select();" in js and "setSelectionRange" in js
    assert "ok = !!document.execCommand('copy');" in js
    assert js.index("finally {") < js.index("document.body.removeChild(area)") and "return ok;" in js
    assert js.count("document.body.appendChild(area)") == 1 and js.count("removeChild(area)") == 1
    # The fallback's select() moves focus; the helper saves the active element and puts focus back.
    assert "var prev = document.activeElement;" in js
    assert js.index("var prev = document.activeElement;") < js.index("document.body.appendChild(area)")
    assert js.index("document.body.removeChild(area)") < js.index("prev.focus()")
    assert "document.body.contains(prev)" in js and "typeof prev.focus === 'function'" in js
    # Plain script: no storage of the text, no history writes, no CDN, no dependency, no strings shown.
    assert "pushState" not in js and "hx-push-url" not in js and "history." not in js
    assert "import " not in js and "http://" not in js and "https://" not in js
    assert "textContent" not in js and "innerHTML" not in js


def test_view_new_and_the_deck_both_leave_out_fair_matches(base: Path, client: TestClient) -> None:
    """A Strong and a Good match are in both; a Fair match (6) is in neither the New chip nor the deck."""
    seed_job(base, fingerprint="s9", title="Dock Lead", relevance_score=9)
    seed_job(base, fingerprint="g7", title="Inventory Planner", relevance_score=7)
    seed_job(base, fingerprint="f6", title="Fleet Clerk", relevance_score=6)
    text = visible_text(_get(client, "/jobs/?view=new"))
    assert "Dock Lead" in text and "Inventory Planner" in text
    assert "Fleet Clerk" not in text
    deck = client.get("/decide/")
    assert deck.status_code == 200
    assert "Dock Lead" in deck.text and "Fleet Clerk" not in deck.text


# ── Active filters ─────────────────────────────────────────────────────────────


def test_active_filters_show_as_chips_with_a_link_that_removes_only_their_own(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9", title="Dock Supervisor", relevance_score=9)
    html = _get(client, "/jobs/?q=dock&match=strong")
    start = html.index('class="jactive"')
    active = html[start : html.index("</div>", start)]
    text = visible_text(active)
    assert "Search: dock" in text and "Strong match" in text
    assert 'aria-label="Remove Search: dock"' in active and 'aria-label="Remove Strong match"' in active
    assert 'href="/jobs/?view=all&amp;match=strong"' in active  # ✕ of the search: only q is gone
    assert 'href="/jobs/?view=all&amp;q=dock"' in active  # ✕ of the match: only match is gone
    assert 'href="/jobs/?view=all"' in active and "Clear all" in text


def test_clear_all_keeps_the_view_and_the_row_choices(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9")
    html = _get(client, "/jobs/?view=new&q=dock&sort=company&show=pay&rows=compact")
    start = html.index('class="jactive"')
    active = html[start : html.index("</div>", start)]
    clear = re.search(r'<a href="([^"]+)">Clear all</a>', active)
    assert clear and clear.group(1) == "/jobs/?view=new&amp;show=pay&amp;rows=compact"
    quiet = _get(client, "/jobs/")
    assert 'class="jactive"' not in quiet


def test_a_date_filter_reads_in_words(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9")
    text = visible_text(_get(client, "/jobs/?found_from=2026-03-03&applied_to=2026-03-10"))
    assert "Found from Mar 3" in text and "Applied until Mar 10" in text
    assert "2026-03-03" not in text and "2026-03-10" not in text  # words, not the stored form
    assert "Found until" not in text and "Applied from" not in text  # only the bounds that were set


# ── Empty states ───────────────────────────────────────────────────────────────


def test_a_filter_that_matches_nothing_says_so_and_offers_to_clear_it(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9", title="Dock Supervisor")
    html = _get(client, "/jobs/?q=nothinglikeit&show=pay")
    assert "No jobs match." in visible_text(html)
    assert "No jobs here yet." not in visible_text(html)
    link = re.search(r'<a [^>]*href="([^"]+)"[^>]*>Clear filters</a>', html[html.index("No jobs match.") :])
    assert link and link.group(1) == "/jobs/?view=all&amp;show=pay"
    assert "Dock Supervisor" not in visible_text(html)


def test_an_empty_view_with_no_filters_says_there_is_nothing_yet(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9", title="Dock Supervisor")
    text = visible_text(_get(client, "/jobs/?view=offer"))
    assert "No jobs here yet." in text
    assert "No jobs match." not in text
    assert "Dock Supervisor" not in text


# ── Rows ───────────────────────────────────────────────────────────────────────


def test_a_full_row_has_the_pill_the_match_and_the_story(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9", relevance_score=9, strengths_alignment="Ran shipping for two sites.")
    html = _get(client, "/jobs/")
    row = html[html.index('class="jrow"') : html.index("</li>", html.index('class="jrow"'))]
    text = _list_text(html)
    assert "Strong match" in text
    assert 'class="pill ' in html
    assert "Found 2 days ago" in text
    assert "Ran shipping for two sites." in text
    assert 'class="jrow"' in html and "compact" not in row
    assert 'class="jrow compact"' not in html and 'class="extras"' not in row
    assert "Strong match" in row and "Found 2 days ago" in row and "Ran shipping for two sites." in row


def _rows_by_title(html: str) -> dict[str, str]:
    """Each row's markup, keyed by the title it links."""
    rows = re.findall(r'<li class="jrow.*?</li>', html, flags=re.S)
    return {re.search(r'class="jtitle"[^>]*>([^<]+)<', r)[1]: r for r in rows}  # type: ignore[index]


def test_only_rows_in_the_new_chip_show_new_and_a_check_row_says_check_this_one(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="st", title="Dock Supervisor", relevance_score=9)
    seed_job(base, fingerprint="gd", title="Office Manager", relevance_score=7)
    seed_job(base, fingerprint="fr", title="Stock Clerk", relevance_score=5)
    seed_job(base, fingerprint="wk", title="Night Porter", relevance_score=3)
    seed_job(base, fingerprint="ck", title="Route Planner", stage="manual_review", relevance_score=None)
    for rows_param in ("", "&rows=compact"):
        html = _get(client, f"/jobs/?view=all{rows_param}")
        by_title = _rows_by_title(html)
        assert set(by_title) == {"Dock Supervisor", "Office Manager", "Stock Clerk", "Night Porter", "Route Planner"}
        for title in ("Dock Supervisor", "Office Manager"):
            assert ">New<" in by_title[title], title
        for title in ("Stock Clerk", "Night Porter"):
            assert ">New<" not in by_title[title], title
            assert 'class="pill' not in by_title[title], title  # no empty pill either
        assert ">Check this one<" in by_title["Route Planner"] and ">New<" not in by_title["Route Planner"]
        if not rows_param:
            assert "Fair match" in by_title["Stock Clerk"] and "Weak match" in by_title["Night Porter"]
        # The pills the page shows and the chip's count are one number.
        conn = sqlite3.connect(base / "pipeline.db")
        conn.row_factory = sqlite3.Row
        try:
            new_count = all_jobs.counts(conn)["new"]
        finally:
            conn.close()
        assert new_count == 2
        assert sum(r.count(">New<") for r in by_title.values()) == new_count


def test_every_direct_child_of_the_list_is_a_list_item(base: Path, client: TestClient) -> None:
    _seed_weak(base, 51)
    for url in ("/jobs/?view=weak", "/jobs/?view=weak&rows=compact"):
        html = _get(client, url)
        children = _list_children(html)
        assert len(children) == 51  # fifty rows and the Show more item
        assert {tag for tag, _ in children} == {"li"}, url
        assert 'role="list"' not in html and 'role="listitem"' not in html


def test_the_chosen_extras_show_on_each_row_and_the_others_do_not(base: Path, client: TestClient) -> None:
    seed_job(
        base,
        fingerprint="s9",
        comp_estimate="Pay band A",
        user_notes="Called the dock lead.",
        location="Springfield",
        known_contacts="A. Rivera",
    )
    html = _get(client, "/jobs/?show=pay,place")
    text = _list_text(html)
    assert "Pay band A" in text and "Springfield" in text
    assert "Called the dock lead." not in text and "People you know" not in text
    assert 'class="extras"' in html
    assert 'class="extras"' not in _get(client, "/jobs/")


def test_compact_rows_are_one_line_with_no_extras(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9", comp_estimate="Pay band A", strengths_alignment="Ran shipping for two sites.")
    html = _get(client, "/jobs/?rows=compact&show=pay")
    assert 'class="jrow compact"' in html
    assert 'class="extras"' not in html
    body = _list_text(html)
    assert "Pay band A" not in body and "Ran shipping for two sites." not in body
    assert "2 days ago" in body


def test_a_renamed_reject_reason_shows_in_its_current_words(base: Path, client: TestClient) -> None:
    job = seed_job(
        base, fingerprint="rn", stage="rejected", reject_reason="Low Fit Score", stage_updated="2026-03-08 09:00:00"
    )
    add_stage(base, job, "rejected", at="2026-03-08 09:00:00", old="scored")
    text = visible_text(_get(client, "/jobs/?view=you-passed"))
    assert "You passed 4 days ago · Not a good fit" in text
    assert "Low Fit Score" not in text


def test_a_job_findajob_set_aside_shows_no_reason_not_even_other(base: Path, client: TestClient) -> None:
    job = seed_job(base, fingerprint="so", stage="rejected", reject_reason="Other", stage_updated="2026-03-09 09:00:00")
    add_stage(base, job, "rejected", at="2026-03-09 09:00:00", old="discovered")
    html = _get(client, "/jobs/?view=all")
    text = visible_text(html)
    assert "findajob set this one aside 3 days ago" in text
    assert "Other" not in _list_text(html)
    assert "You passed" not in text


def test_no_score_money_or_stage_code_reaches_the_page(base: Path, client: TestClient) -> None:
    _seed_each_view(base)
    for url in ("/jobs/", "/jobs/?show=place,pay,people,found,history,notes", "/jobs/?rows=compact"):
        html = _get(client, url)
        body = visible_text(html)
        for code in ("prep_in_progress", "scored", "waitlisted", "applied_", "relevance"):
            assert code not in body, (url, code)
        assert not re.search(r"\b\d+(\.\d+)?\s*/\s*10\b", body)


# ── Show more ──────────────────────────────────────────────────────────────────


def _seed_weak(base: Path, n: int, score: int = 3) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        for i in range(n):
            conn.execute(
                "INSERT INTO jobs (id, fingerprint, url, source, title, company, location, stage, "
                "relevance_score, created_at, synthetic) "
                "VALUES (?, ?, ?, 'greenhouse_json', ?, 'Harbor Freight Co-op', 'Springfield', 'scored', ?, ?, 0)",
                (
                    f"id-w{i:03d}",
                    f"w{i:03d}",
                    f"https://jobs.example.test/w{i}",
                    f"Porter {i:03d}",
                    score,
                    f"2026-03-01T10:{i // 60:02d}:{i % 60:02d}+00:00",
                ),
            )
        conn.commit()
    finally:
        conn.close()


def test_show_more_loads_the_next_page_without_touching_the_address_bar(base: Path, client: TestClient) -> None:
    _seed_weak(base, 51)
    html = _get(client, "/jobs/?view=weak&sort=company&show=pay")
    more = next(a for t, a in _tags(html) if t == "button" and "hx-get" in a)
    assert more["hx-get"] == "/jobs/rows?view=weak&sort=company&show=pay&offset=50"
    assert more["hx-target"] == "closest li" and more["hx-swap"] == "outerHTML"
    assert "Show more" in visible_text(html)
    assert "hx-push-url" not in html
    assert html.count('class="jrow"') == 50
    assert _list_children(html)[-1] == ("li", "jmore")  # the button sits in its own list item

    page = client.get(more["hx-get"], headers=HX)
    assert page.status_code == 200
    assert_plain(page.text)
    assert page.text.count('class="jrow"') == 1
    assert [tag for tag, _ in _fragment_tops(page.text)] == ["li"]
    assert "Show more" not in page.text
    assert "hx-push-url" not in page.text
    assert "<html" not in page.text.lower()  # a fragment, not a page


def test_exactly_one_page_has_no_show_more(base: Path, client: TestClient) -> None:
    _seed_weak(base, 50)
    html = _get(client, "/jobs/?view=weak")
    assert html.count('class="jrow"') == 50
    assert "Show more" not in html


def test_the_rows_route_without_htmx_goes_to_the_page_and_drops_the_offset(base: Path, client: TestClient) -> None:
    _seed_weak(base, 51)
    response = client.get("/jobs/rows?view=weak&q=porter&offset=50", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs/?view=weak&q=porter"
    assert "offset" not in response.headers["location"]


def test_no_show_more_where_the_next_page_would_pass_the_offset_cap(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last allowed page has more rows beyond the cap: no Show more, since its request would be a 400."""
    from findajob.web.routes import all_jobs as routes

    monkeypatch.setattr(routes, "MAX_OFFSET", 50)
    _seed_weak(base, 101)
    # One page earlier, the next page (offset 50) is allowed: Show more renders.
    first = client.get("/jobs/rows?view=weak&offset=0", headers=HX)
    assert "Show more" in first.text and "offset=50" in first.text
    page = _get(client, "/jobs/?view=weak")
    assert "Show more" in visible_text(page)
    # At the cap there are 51 rows, so the query says more follows, but its offset (100) is over the cap.
    last = client.get("/jobs/rows?view=weak&offset=50", headers=HX)
    assert last.status_code == 200
    assert last.text.count('class="jrow"') == 50
    assert "Show more" not in last.text and "offset=100" not in last.text
    # The full page honours the same rule.
    monkeypatch.setattr(routes, "MAX_OFFSET", 0)
    capped = _get(client, "/jobs/?view=weak")
    assert capped.count('class="jrow"') == 50
    assert "Show more" not in visible_text(capped) and "offset=" not in capped


@pytest.mark.parametrize("offset", ["7", "49", "-50", "5050", "abc", "", "50.0", "1e2"])
def test_a_bad_offset_is_refused(client: TestClient, offset: str) -> None:
    assert client.get(f"/jobs/rows?view=weak&offset={offset}", headers=HX).status_code == 400
    assert client.get(f"/jobs/rows?view=weak&offset={offset}").status_code == 400


def test_a_missing_offset_means_the_first_page_and_5000_is_allowed(base: Path, client: TestClient) -> None:
    _seed_weak(base, 3)
    first = client.get("/jobs/rows?view=weak", headers=HX)
    assert first.text.count('class="jrow"') == 3
    assert_plain(first.text)
    last = client.get("/jobs/rows?view=weak&offset=5000", headers=HX)
    assert last.status_code == 200
    assert_plain(last.text)
    assert 'class="jrow"' not in last.text  # nothing that far in


# ── Old pages and what links to them ────────────────────────────────────────────


def test_the_old_pages_still_answer(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9")
    for path in ("/board/dashboard", "/board/applied", "/board/waitlist", "/board/archive", "/jobs/s9/"):
        assert client.get(path, follow_redirects=True).status_code == 200, path


def test_the_top_bar_links_to_the_list_on_both_layouts(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9")
    for path in ("/", "/board/dashboard", "/board/archive", "/tools/", "/docs/", "/ingest/", "/jobs/s9/", "/ui/"):
        html = client.get(path, follow_redirects=True).text
        bar = re.search(r'<header class="ui-top">.*?</header>|<nav\b.*?</nav>', html, flags=re.S)
        assert bar, path
        assert '<a href="/jobs/"' in bar.group(0), path
    ui_base = Path(__file__).resolve().parent.parent / "src/findajob/web/templates/ui/base.html"
    assert "All jobs" not in ui_base.read_text()  # the label lives in findajob/web/nav.py


def test_without_onboarding_the_list_goes_to_onboarding(tmp_path: Path) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    client = TestClient(app, follow_redirects=False)
    for url in ("/jobs/", "/jobs/rows?view=all"):
        response = client.get(url)
        assert response.status_code == 307, url
        assert response.headers["location"] == "/onboarding/"


def test_the_page_loads_no_tailwind_and_nothing_from_another_origin(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9")
    html = _get(client, "/jobs/")
    assert "tailwind" not in html.lower()
    for tag, attrs in _tags(html):
        for key in ("src", "href", "action", "hx-get"):
            value = attrs.get(key)
            if value and tag != "a":
                assert value.startswith("/") and not value.startswith("//"), (tag, key, value)
            elif value and key == "href":
                assert value.startswith(("/", "#")) and not value.startswith("//"), (tag, key, value)
    assert not re.search(r"\sstyle=", html)  # tokens only, no inline styles


# ── Performance guard ──────────────────────────────────────────────────────────


def test_five_thousand_jobs_answer_within_the_sanity_bound(base: Path, client: TestClient) -> None:
    """A guard against a per-row query, not a benchmark."""
    conn = sqlite3.connect(base / "pipeline.db")
    # Few jobs are applied or turned down. The "New" chip's sibling rule probes each of those once per
    # match and has no index on company, so a list that is a quarter applied would cost several times more.
    stages = (
        ("scored",) * 60
        + ("rejected",) * 30
        + ("waitlisted", "manual_review", "withdrawn") * 2
        + ("applied", "not_selected", "offer", "interview")
    )
    try:
        conn.executemany(
            "INSERT INTO jobs (id, fingerprint, url, source, title, company, location, stage, "
            "relevance_score, created_at, stage_updated, synthetic, strengths_alignment) "
            "VALUES (?, ?, ?, 'greenhouse_json', ?, ?, 'Springfield', ?, ?, ?, ?, 0, ?)",
            [
                (
                    f"id-p{i}",
                    f"p{i}",
                    f"https://jobs.example.test/p{i}",
                    f"Coordinator {i}",
                    f"Company {i % 400}",
                    stages[i % len(stages)],
                    3 + i % 7,
                    "2026-03-01T10:00:00+00:00",
                    "2026-03-05 10:00:00",
                    "Ran shipping for two sites.",
                )
                for i in range(5000)
            ],
        )
        conn.commit()
    finally:
        conn.close()
    for url in ("/jobs/", "/jobs/?view=new", "/jobs/?show=place,pay,people,found,history,notes"):
        started = time.perf_counter()
        response = client.get(url)
        elapsed = time.perf_counter() - started
        assert response.status_code == 200, url
        # A sanity bound only: the query-count guard below is what catches a per-row query.
        assert elapsed < 5.0, (url, elapsed)
        assert response.text.count('class="jrow"') <= 50
        assert_plain(response.text)


def _statements(base: Path, url: str) -> list[str]:
    """The SQL statements one request runs on the page's own connection."""
    from findajob.web.routes import materials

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
    response = TestClient(app).get(url)
    assert response.status_code == 200, url
    return seen


@pytest.mark.parametrize(
    "url",
    [
        "/jobs/?view=weak",
        "/jobs/?view=new",
        "/jobs/?view=weak&show=place,pay,people,found,history,notes",
        "/jobs/?view=weak&q=porter&match=weak&people=1",
    ],
)
def test_the_number_of_queries_does_not_grow_with_the_rows_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    """A guard against a per-row query (N+1): 10 rows and 60 rows (one full page and more) cost the same."""
    (tmp_path / "few").mkdir()
    (tmp_path / "many").mkdir()
    few_base = make_base(tmp_path / "few", monkeypatch)
    many_base = make_base(tmp_path / "many", monkeypatch)
    score = 9 if "view=new" in url else 3
    _seed_weak(few_base, 10, score)
    _seed_weak(many_base, 60, score)
    few = _statements(few_base, url)
    many = _statements(many_base, url)
    assert len(few) == len(many), (url, len(few), len(many))
    assert 3 <= len(many) <= 12, (url, many)  # the trace saw the list and the counts, and nothing per row


def _seed_history(base: Path, company: str = "Harbor Freight Co-op") -> None:
    """Two prior applications at the company, each with an ``applied`` audit row, so every row has history."""
    for i, (title, day) in enumerate((("Dock Lead", "2026-02-20 15:00:00"), ("Dock Clerk", "2026-02-10 15:00:00"))):
        job_id = seed_job(
            base, fingerprint=f"h{i}", stage="applied", title=title, company=company, id=f"id-h{i}", url=f"u{i}"
        )
        add_stage(base, job_id, "applied", at=day, old="scored")


def test_the_applied_before_extra_runs_the_same_queries_for_10_and_60_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With company history, "Applied here before" must not query the audit log per row or per prior entry."""
    (tmp_path / "few").mkdir()
    (tmp_path / "many").mkdir()
    few_base = make_base(tmp_path / "few", monkeypatch)
    many_base = make_base(tmp_path / "many", monkeypatch)
    for b, n in ((few_base, 10), (many_base, 60)):
        _seed_weak(b, n)
        _seed_history(b)
    url = "/jobs/?view=weak&show=history"
    few = _statements(few_base, url)
    many = _statements(many_base, url)
    assert len(few) == len(many), (len(few), len(many))
    assert 3 <= len(many) <= 12, many


def test_the_applied_before_text_is_the_newest_prior_application_in_days(base: Path, client: TestClient) -> None:
    _seed_weak(base, 3)
    _seed_history(base)
    html = _get(client, "/jobs/?view=weak&show=history")
    text = visible_text(html)
    # The clock is 2026-03-12 in the fixture; the newest of the two applications (Feb 20) is named.
    assert text.count("You applied here before: Dock Lead, 20 days ago.") == 3
    assert "Dock Clerk" not in text


def test_all_jobs_js_runs_the_bulk_bar_without_words_or_history() -> None:
    js = _ALL_JOBS_JS.read_text()
    for needle in (
        "bulk-form",
        "event.submitter",
        "requestSubmit",
        "showModal",
        "htmx:afterSwap",
        "pageshow",
        "data-confirm",
        "confirmOver",
        "confirmPass",
        "textContent",
        ":checked",
        "indeterminate",
        "Enter",
    ):
        assert needle in js, needle
    for sentence in ("Move ", "Archive ", "Pass on", "withdrawn", "selected", "Yes, do it"):
        assert sentence not in js, sentence
    assert "innerHTML" not in js and "pushState" not in js and "history." not in js


# ── a closed posting (#1485) ──────────────────────────────────────────────────

_CLOSED_PILL = '<span class="pill warn">Closed</span>'
_GONE = {"seen": "2026-03-09 08:00:00", "missed": "2026-03-10 08:00:00", "closed": "2026-03-11 08:00:00"}


@pytest.mark.parametrize("url", ["/jobs/", "/jobs/?rows=compact"], ids=("full", "compact"))
def test_a_closed_new_job_shows_the_pill(base: Path, client: TestClient, url: str) -> None:
    add_posting_check(base, seed_job(base, fingerprint="s9"), **_GONE)
    html = _get(client, url)
    assert html.count(_CLOSED_PILL) == 1
    assert "May be closed" not in html


@pytest.mark.parametrize(
    ("cols", "url"),
    [
        ({"stage": "applied"}, "/jobs/?view=applied"),
        ({"stage": "rejected"}, "/jobs/?view=you-passed"),
        ({"archived_at": "2026-03-11 09:00:00"}, "/jobs/?view=archived"),
    ],
    ids=("applied", "passed-on", "archived"),
)
@pytest.mark.parametrize("rows", ["", "&rows=compact"], ids=("full", "compact"))
def test_an_applied_passed_or_archived_job_shows_no_pill(
    base: Path, client: TestClient, cols: dict, url: str, rows: str
) -> None:
    add_posting_check(base, seed_job(base, fingerprint="s9", **cols), **_GONE)
    html = _get(client, url + rows)
    assert 'href="/jobs/s9/' in html
    assert _CLOSED_PILL not in html


@pytest.mark.parametrize("rows_param", ["", "&rows=compact"])
def test_an_accepted_offer_wears_its_badge_in_full_and_compact_rows(
    base: Path, client: TestClient, rows_param: str
) -> None:
    """#1468: the Offer and All lists say "Offer accepted"; a plain offer still says "Offer"."""
    seed_job(base, fingerprint="acc", stage="offer", title="Dock Lead")
    seed_job(base, fingerprint="plain", stage="offer", title="Route Planner", company="Northfield Depot")
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        result = actions.request_accept_offer(
            conn, "acc", pause_search=False, withdraw=False, seen="", archive_waiting=False, base=base
        )
    finally:
        conn.close()
    assert result.outcome == "done"
    for view in ("offer", "all"):
        text = _list_text(_get(client, f"/jobs/?view={view}{rows_param}"))
        assert text.count("Offer accepted") == 1, (view, text)


# ── Jobs that wait to be prepped (#1523) ───────────────────────────────────────

RESEARCHING = "/jobs/?view=researching"
BUSY = "findajob is busy right now. Try again in a minute."


def _queued(base: Path, fp: str, *, hold: str | None = None, **cols: object) -> None:
    job_id = seed_job(base, fingerprint=fp, company=f"{fp} Co", title=f"{fp} role", **cols)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", (job_id, hold))
        conn.commit()
    finally:
        conn.close()


def _holds(base: Path) -> list[str | None]:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return [r[0] for r in conn.execute("SELECT hold_reason FROM prep_queue ORDER BY id")]
    finally:
        conn.close()


@pytest.fixture()
def block(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """``waiting_block`` faked: ``block["now"]`` is its answer and ``block["calls"]`` counts it."""
    state: dict[str, object] = {"now": None, "calls": 0}

    def _fake(db: sqlite3.Connection) -> object:
        assert not db.in_transaction
        state["calls"] = int(state["calls"]) + 1  # type: ignore[call-overload]
        return state["now"]

    monkeypatch.setattr(actions, "waiting_block", _fake)
    return state


def _page(client: TestClient, url: str) -> str:
    """Not :func:`_get`: the approved credit lines name OpenRouter, which the plain-copy check refuses."""
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    return response.text


def _rows_text(html: str) -> dict[str, str]:
    """Each row's visible text, keyed by the job named in its title link."""
    items = re.findall(r'<li class="jrow[^"]*"[^>]*>(.*?)</li>', html, re.S)
    rows: dict[str, str] = {}
    for item in items:
        link = re.search(r'href="/jobs/([^/]+)/', item)
        assert link, item
        rows[link.group(1)] = visible_text(item)
    return rows


def _forms(html: str) -> list[str]:
    return [a["action"] or "" for tag, a in _tags(html) if tag == "form" and a.get("method") == "post"]


@pytest.mark.parametrize("compact", ["", "&rows=compact"], ids=["full", "compact"])
def test_queued_and_waiting_rows_say_so_and_can_be_taken_out(
    base: Path, client: TestClient, block: dict[str, object], compact: str
) -> None:
    _queued(base, "first")
    _queued(base, "second")
    _queued(base, "money", hold="budget")
    _queued(base, "empty", hold="credit")
    seed_job(base, fingerprint="run", title="run role", stage="prep_in_progress")

    html = _page(client, RESEARCHING + compact)

    rows = _rows_text(html)
    assert list(rows) == ["run", "first", "second", "money", "empty"]
    for fp, label, line in (
        ("first", "Queued", "Starts next."),
        ("second", "Queued", "Starts after 1 other."),
        ("money", "Waiting", "Waiting because your monthly budget ran out."),
        ("empty", "Waiting", "Waiting because your OpenRouter credit ran out."),
    ):
        assert label in rows[fp] and line in rows[fp] and "Take out of the queue" in rows[fp], (fp, rows[fp])
    assert "Take out of the queue" not in rows["run"] and "Queued" not in rows["run"]
    takes = [a for a in _forms(html) if "/leave-queue" in a]
    waiting = ("first", "second", "money", "empty")
    assert [a.split("?")[0] for a in takes] == [f"/jobs/{fp}/leave-queue" for fp in waiting]
    assert all("from=jobs" in a and "view=researching" in a for a in takes), takes


def test_the_all_chip_shows_the_queue_words_too_and_show_more_keeps_them(
    base: Path, client: TestClient, block: dict[str, object]
) -> None:
    _queued(base, "first")
    assert "Starts next." in _rows_text(_page(client, "/jobs/?view=all"))["first"]
    more = client.get("/jobs/rows?view=all&offset=0", headers=HX)
    assert "Starts next." in _rows_text(more.text)["first"]
    assert block["calls"] == 0  # nothing is held, and this is not Researching


@pytest.mark.parametrize(
    ("now", "lines", "button"),
    [
        (
            "budget",
            ["Your monthly budget is used up. 3 jobs are waiting. You can start them when there is budget again."],
            "",
        ),
        (
            "credit",
            ["Your OpenRouter credit is used up. 3 jobs are waiting. You can start them when you have added credit."],
            "",
        ),
        (
            None,
            [
                "There is budget again. 1 job is waiting for you to start it.",
                "2 jobs are waiting because your OpenRouter credit ran out. "
                "If you have added credit, you can start them now.",
            ],
            "Start all 3 waiting jobs",
        ),
    ],
    ids=["over-budget", "no-credit", "no-block"],
)
def test_the_lines_above_researching(
    base: Path, client: TestClient, block: dict[str, object], now: str | None, lines: list[str], button: str
) -> None:
    block["now"] = now
    _queued(base, "a", hold="budget")
    _queued(base, "b", hold="credit")
    _queued(base, "c", hold="credit")
    _queued(base, "d")

    html = _page(client, RESEARCHING)
    text = visible_text(html)

    for line in lines:
        assert line in text, line
        assert text.index(line) < text.index("a role")
    assert block["calls"] == 1
    if button:
        assert button in text
        assert "/jobs/start-waiting" in _forms(html)
    else:
        assert "waiting jobs" not in text.replace(lines[0], "")
        assert "/jobs/start-waiting" not in _forms(html)


@pytest.mark.parametrize("url", ["/jobs/", "/jobs/?view=all", "/jobs/?view=weak"])
def test_the_lines_and_the_button_show_only_on_researching(
    base: Path, client: TestClient, block: dict[str, object], url: str
) -> None:
    _queued(base, "a", hold="budget")
    html = _page(client, url)
    assert "waiting for you to start" not in visible_text(html)
    assert "/jobs/start-waiting" not in _forms(html)
    assert block["calls"] == 0


def test_with_nothing_held_the_block_is_never_asked(base: Path, client: TestClient, block: dict[str, object]) -> None:
    _queued(base, "a")
    html = _page(client, RESEARCHING)
    assert block["calls"] == 0
    assert "/jobs/start-waiting" not in _forms(html)


def test_no_sort_is_marked_while_the_queue_order_is_in_use(base: Path, client: TestClient) -> None:
    _queued(base, "a")

    def marked(url: str) -> list[str]:
        html = _page(client, url)
        start = html.index("Sort <span")
        tags = _tags(html[start : html.index("</details>", start)])
        return [a["href"] or "" for tag, a in tags if tag == "a" and a.get("aria-current") == "true"]

    assert not [h for h in marked(RESEARCHING) if "sort=" in h]
    assert [h for h in marked(RESEARCHING + "&sort=changed") if "sort=changed" in h]


def test_the_queue_is_read_the_same_number_of_times_for_2_and_20_waiting_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: dict[str, object]
) -> None:
    seen: list[int] = []
    for name, count in (("few", 2), ("many", 20)):
        (tmp_path / name).mkdir()
        root = make_base(tmp_path / name, monkeypatch)
        for i in range(count):
            _queued(root, f"j{i}", hold="budget" if i % 2 else None)
        seen.append(len(_statements(root, RESEARCHING)))
    assert seen[0] == seen[1], seen


# ── Start the waiting jobs ─────────────────────────────────────────────────────


@pytest.fixture()
def wakes(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    calls: list[bool] = []
    monkeypatch.setattr(prep_queue_worker, "wake", lambda: calls.append(True))
    return calls


def _start(client: TestClient, data: dict[str, str] | None = None) -> str:
    response = client.post("/jobs/start-waiting", data=data or {}, follow_redirects=False)
    assert response.status_code == 303, response.status_code
    return response.headers["location"]


def test_start_releases_the_held_jobs_wakes_the_worker_and_goes_to_researching(
    base: Path, client: TestClient, wakes: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(free_mode, "credit_used_up", lambda kinds: False)
    _queued(base, "a", hold="budget")
    _queued(base, "b", hold="credit")

    assert _start(client) == RESEARCHING

    assert _holds(base) == [None, None]
    assert wakes == [True]


@pytest.mark.parametrize(
    ("job", "target"),
    [
        ("fp_1", "/jobs/fp_1/"),
        ("../settings", RESEARCHING),
        ("https://evil.example", RESEARCHING),
        ("", RESEARCHING),
    ],
)
def test_start_goes_to_a_valid_job_and_ignores_a_bad_one(
    client: TestClient, wakes: list[bool], monkeypatch: pytest.MonkeyPatch, job: str, target: str
) -> None:
    monkeypatch.setattr(actions, "request_start_waiting_preps", lambda db: actions.ActionResult("done"))
    assert _start(client, {"job": job}) == target


@pytest.mark.parametrize("outcome", ["already", "no_credit", "spend_ceiling"])
def test_a_start_that_does_nothing_adds_no_notice_and_wakes_nothing(
    client: TestClient, wakes: list[bool], monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    monkeypatch.setattr(actions, "request_start_waiting_preps", lambda db: actions.ActionResult(outcome))
    assert _start(client) == RESEARCHING
    assert wakes == []


def test_a_busy_start_says_so_on_the_list_and_on_the_job_page(
    base: Path, client: TestClient, wakes: list[bool], monkeypatch: pytest.MonkeyPatch, block: dict[str, object]
) -> None:
    monkeypatch.setattr(actions, "request_start_waiting_preps", lambda db: actions.ActionResult("busy"))
    _queued(base, "a", hold="budget")

    on_list, on_job = _start(client), _start(client, {"job": "a"})

    assert BUSY in visible_text(_page(client, on_list))
    assert BUSY in visible_text(_page(client, on_job))
    assert BUSY not in visible_text(_page(client, RESEARCHING))
    assert wakes == []


def test_the_busy_notice_survives_a_saved_row_choice(
    base: Path, client: TestClient, wakes: list[bool], monkeypatch: pytest.MonkeyPatch, block: dict[str, object]
) -> None:
    monkeypatch.setattr(actions, "request_start_waiting_preps", lambda db: actions.ActionResult("busy"))
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        assert all_jobs.save_display(conn, "researching", ("pay",), "")
    finally:
        conn.close()
    _queued(base, "a", hold="budget")

    response = client.get(_start(client))

    assert response.url.params["show"] == "pay"
    assert BUSY in visible_text(response.text)


# ── Posting closed (#1485) ────────────────────────────────────────────────────


def _seed_closed(base: Path) -> None:
    """Two jobs the rule takes, and one of each kind with a closed posting that it leaves out."""
    closed_at = "2026-03-11 08:00:00"
    for fp, stage, cols in (
        ("gone_a", "scored", {}),
        ("gone_b", "waitlisted", {}),
        ("applied", "applied", {}),
        ("in_prep", "prep_in_progress", {}),
        ("waiting", "scored", {}),
        ("archived", "scored", {"archived_at": "2026-03-10T10:00:00+00:00"}),
    ):
        job_id = seed_job(base, fingerprint=fp, stage=stage, title=f"Role {fp}", **cols)
        add_posting_check(base, job_id, missed=closed_at, closed=closed_at)
    seed_job(base, fingerprint="open", title="Role open")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO prep_queue (job_id, action) VALUES ('id-waiting', 'research')")
        conn.commit()
    finally:
        conn.close()


def _listed(html: str) -> set[str]:
    return {
        href.split("/")[2]
        for tag, a in _tags(html)
        if tag == "a" and (href := a.get("href") or "").startswith("/jobs/") and "from=jobs" in href
    }


def test_the_posting_closed_filter_lists_the_jobs_the_rule_takes(base: Path, client: TestClient) -> None:
    _seed_closed(base)
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        ids = actions.closed_job_ids(conn)
        counts = all_jobs.counts(conn, all_jobs.ListState(closed=True))
    finally:
        conn.close()

    html = _get(client, "/jobs/?view=all&closed=1&show=none")

    assert ids == ["id-gone_a", "id-gone_b"]
    assert counts["all"] == len(ids)
    assert _listed(html) == {"gone_a", "gone_b"}


def test_the_posting_closed_filter_survives_the_ways_round_the_list(base: Path, client: TestClient) -> None:
    _seed_closed(base)
    saved = client.post(
        "/jobs/view-prefs",
        data={"view": "all", "closed": "1", "do": "save", "show": "pay"},
        follow_redirects=False,
    )
    assert saved.status_code == 303 and "closed=1" in saved.headers["location"]

    cold = client.get("/jobs/?view=all&closed=1", follow_redirects=False)
    assert cold.status_code == 303 and "closed=1" in cold.headers["location"]

    page = _get(client, "/jobs/?view=all&closed=1&show=none")
    hidden = [a for t, a in _tags(page) if t == "input" and a.get("name") == "closed" and a.get("type") == "hidden"]
    assert hidden and hidden[0]["value"] == "1"  # the row-choices and bulk forms carry it
    assert 'href="/jobs/gone_a/?from=jobs&amp;view=all&amp;closed=1' in page

    job_page = _get(client, "/jobs/gone_a/?from=jobs&view=all&closed=1")
    assert 'href="/jobs/?view=all&amp;closed=1"' in job_page


def test_show_more_keeps_the_posting_closed_filter(base: Path, client: TestClient) -> None:
    closed_at = "2026-03-11 08:00:00"
    for i in range(all_jobs.PAGE_SIZE + 1):
        job_id = seed_job(base, fingerprint=f"g{i:03d}")
        add_posting_check(base, job_id, missed=closed_at, closed=closed_at)
    page = _get(client, "/jobs/?view=all&closed=1&show=none")

    (more,) = [a["hx-get"] for _t, a in _tags(page) if (a.get("hx-get") or "").startswith("/jobs/rows?")]

    assert "closed=1" in more
    assert len(_listed(_get(client, more, headers=HX))) == 1


def test_archive_in_the_bulk_bar_of_the_closed_list_records_no_reason(base: Path, client: TestClient) -> None:
    _seed_closed(base)

    r = client.post(
        "/jobs/bulk",
        data={"view": "all", "closed": "1", "do": "archive", "fp": ["gone_a"]},
        follow_redirects=False,
    )

    assert r.status_code == 303 and "closed=1" in r.headers["location"]
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        row = conn.execute("SELECT archived_at, archive_batch FROM jobs WHERE id='id-gone_a'").fetchone()
    finally:
        conn.close()
    assert row[0] is not None and row[1] is None


# ── a job that was posted again (#1485) ───────────────────────────────────────

_POSTED_PILL = '<span class="pill warn">Posted again on Mar 9</span>'


@pytest.mark.parametrize("url", ["/jobs/", "/jobs/?rows=compact"], ids=("full", "compact"))
def test_a_job_that_came_back_shows_the_day(base: Path, client: TestClient, url: str) -> None:
    add_posting_check(base, seed_job(base, fingerprint="s9"), posted_again="2026-03-09 08:00:00")
    assert _get(client, url).count(_POSTED_PILL) == 1


def test_a_compact_row_with_a_posting_label_keeps_room_for_its_title(base: Path, client: TestClient) -> None:
    add_posting_check(base, seed_job(base, fingerprint="s9"), posted_again="2026-03-09 08:00:00")
    closed = seed_job(base, fingerprint="s8")
    add_posting_check(base, closed, missed="2026-03-08 08:00:00", closed="2026-03-09 08:00:00")
    seed_job(base, fingerprint="s7")
    html = _get(client, "/jobs/?rows=compact")
    assert html.count('<li class="jrow compact jstacked">') == 2
    assert html.count('<li class="jrow compact">') == 1


def test_an_applied_job_that_came_back_earlier_shows_no_mark(base: Path, client: TestClient) -> None:
    add_posting_check(base, seed_job(base, fingerprint="s9", stage="applied"), posted_again="2026-03-09 08:00:00")
    html = _get(client, "/jobs/?view=applied")
    assert 'href="/jobs/s9/' in html
    assert "Posted again" not in html
