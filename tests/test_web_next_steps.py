"""The Next steps page, ``GET /next/`` and ``GET /next/steps`` (#1404).

Every job here is fictional. The rules are tested in ``tests/test_next_steps.py``; these tests
pin what reaches the user: the page, the count strip, the buttons, the empty states, the setup
cards, the poll and its stop, and that the page reads and writes nothing. The page is the home
page and the first item of the top bar (#1406).
"""

from __future__ import annotations

import contextlib
import dataclasses
import re
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader, openrouter_credits
from findajob.fetchers.adapters import registry
from findajob.openrouter_credits import CreditInfo, CreditLookup
from findajob.web import decide, new_matches, next_steps, setup_reminders, update_check
from findajob.web.app import create_app
from findajob.web.cron_registry import CRON_TILES_BY_SLUG
from findajob.web.return_to import NEXT_ORIGIN, job_page_url
from findajob.web.routes import materials
from findajob.web.routes import next_steps as next_route
from tests.conftest import init_test_db
from tests.job_page_seed import add_posting_check, add_stage, client_for, make_base, make_folder, seed_job
from tests.plain_copy import assert_plain, visible_text

HX = {"HX-Request": "true"}
BEFORE_SWAP_KEY = "hx-on::before-swap"
TRIGGER = "every 10s [document.visibilityState === 'visible' && !document.querySelector('#next-body dialog[open]')]"
CHANGELOG = "https://example.org/changelog"
PREP_PACK = "Pat Doe Lakeside Supply Interview Prep - 20260310.md"
WHEN = "tonight at 2:00 AM"


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(next_route, "_now", lambda: datetime(2026, 3, 30, 9, 0))
    monkeypatch.setattr(decide, "next_search_words", lambda now: WHEN)
    monkeypatch.setattr(next_route, "is_currently_running", lambda slug, root: False)


UNKNOWN_CREDIT = CreditLookup(status="unknown", info=None)


class FakeCredit:
    """What the credit lookup answers (``unknown`` at first) and how many times it was asked."""

    def __init__(self) -> None:
        self.answer = UNKNOWN_CREDIT
        self.calls = 0

    def set(self, state: str) -> None:
        self.answer = CreditLookup(status="ok", info=CreditInfo(remaining_usd=3.0, state=state))  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _credit(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCredit]:
    """No test reaches the network: both credit reads are patched and the cache is cleared around the test."""
    openrouter_credits.reset_cache_for_tests()
    fake = FakeCredit()

    def lookup() -> CreditLookup:
        fake.calls += 1
        return fake.answer

    monkeypatch.setattr(openrouter_credits, "credit_lookup", lookup)
    monkeypatch.setattr(openrouter_credits, "credit_remaining", lambda: fake.answer.info)
    yield fake
    openrouter_credits.reset_cache_for_tests()


@pytest.fixture(autouse=True)
def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Config paths in tmp, and no setup item pending: tests that want one remove its file.

    The checkout's own config must never decide a result, and the update check never leaves the process.
    """
    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    ceiling = cfg / "spend_ceiling.txt"
    ceiling.write_text("25\n", encoding="utf-8")
    sources = cfg / "active_sources.txt"
    sources.write_text("jobs-api14\n", encoding="utf-8")
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", ceiling)
    monkeypatch.setattr(registry, "_active_sources_path", lambda: sources)
    # Absent unless a test writes it: the sentinel the registry reads, kept off the checkout's own data/.
    monkeypatch.setattr(registry, "_onboarding_complete_path", lambda: cfg / "registry-sentinel")
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", cfg / "reject_reasons.yaml")
    monkeypatch.setattr(config_loader, "_RULES_PATH", cfg / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()
    monkeypatch.setattr(update_check, "update_banner_state", lambda request, background_tasks: None)
    return {"ceiling": ceiling, "sources": sources, "sentinel": cfg / "registry-sentinel"}


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def _tags(html: str) -> list[tuple[str, dict[str, str | None]]]:
    parser = _Tags()
    parser.feed(html)
    return parser.tags


class _Anchors(HTMLParser):
    """Every ``<a>`` as ``(attrs, text)``."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[dict[str, str | None], str]] = []
        self._open: tuple[dict[str, str | None], list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._open = (dict(attrs), [])

    def handle_data(self, data: str) -> None:
        if self._open:
            self._open[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._open:
            self.found.append((self._open[0], " ".join("".join(self._open[1]).split())))
            self._open = None


def _anchors(html: str) -> list[tuple[dict[str, str | None], str]]:
    parser = _Anchors()
    parser.feed(html)
    return parser.found


def _body_attrs(html: str) -> dict[str, str | None]:
    """The attributes of the ``#next-body`` element (the page also has the bell's own poll wrapper)."""
    found = [attrs for _, attrs in _tags(html) if attrs.get("id") == "next-body"]
    assert len(found) == 1, found
    return found[0]


def _page(client: TestClient, url: str = "/next/", **kw: object) -> str:
    response = client.get(url, **kw)  # type: ignore[arg-type]
    assert response.status_code == 200, (url, response.status_code)
    assert_plain(response.text)
    return response.text


def _text(client: TestClient, url: str = "/next/") -> str:
    return visible_text(_page(client, url))


def _task(base: Path, job_id: str, kind: str, status: str = "running") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, ?)", (job_id, kind, status))
        conn.commit()
    finally:
        conn.close()


def _sql(base: Path, statement: str, *params: object) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _email(base: Path, n: int, subject: str = "Your application to Riverbend Goods") -> None:
    _sql(
        base,
        "INSERT INTO rejection_suggestions (gmail_message_id, received_at, detected_at, sender, subject, "
        "body_excerpt, extracted_company, matched_job_id, match_status, confidence, suggested_reason, user_action) "
        "VALUES (?, '2026-03-20 10:00:00', '2026-03-21 10:00:00', 'hr@example.org', ?, 'We went another way.', "
        "'Riverbend Goods', NULL, 'none', 'high', 'company_rejection', 'pending')",
        f"m{n}",
        subject,
    )


def _proposal(base: Path, n: int) -> None:
    _sql(
        base,
        "INSERT INTO filter_proposals (pattern, pattern_norm, status) VALUES (?, ?, 'pending')",
        rf"\bwarehouse\s+associate{n}\b",
        f"norm{n}",
    )


def _full_day(base: Path) -> None:
    """One job of each kind the page shows, and a rejected one it must not."""
    seed_job(base, fingerprint="s9", url="https://example.org/s9", relevance_score=9, company="Harbor Freight Co-op")
    seed_job(
        base,
        fingerprint="dr",
        url="https://example.org/dr",
        stage="materials_drafted",
        company="Lakeside Supply",
        stage_updated="2026-03-20 09:00:00",
    )
    seed_job(
        base,
        fingerprint="rd",
        url="https://example.org/rd",
        stage="briefing_ready",
        company="Riverbend Goods",
        title="Office Manager",
        stage_updated="2026-03-21 09:00:00",
    )
    folder = make_folder(base, "co-iv", {PREP_PACK: "Questions to expect."})
    seed_job(
        base,
        fingerprint="iv",
        url="https://example.org/iv",
        stage="interview",
        company="Northgate Parts",
        prep_folder_path=str(folder),
        stage_updated="2026-03-22 09:00:00",
    )
    ap = seed_job(
        base,
        fingerprint="ap",
        url="https://example.org/ap",
        stage="applied",
        company="Eastside Freight",
        stage_updated="2026-03-15 12:00:00",
    )
    add_stage(base, ap, "applied", at="2026-03-15 12:00:00", old="materials_drafted")
    seed_job(base, fingerprint="pi", url="https://example.org/pi", stage="prep_in_progress", company="Westfield Mills")
    seed_job(base, fingerprint="rj", url="https://example.org/rj", stage="rejected", company="Quarry Street Works")
    _email(base, 1)
    _proposal(base, 1)


# ── The page ──────────────────────────────────────────────────────────────────


def test_the_page_shows_the_heading_the_strip_and_start_deciding(base: Path, client: TestClient) -> None:
    _full_day(base)
    html = _page(client)
    text = visible_text(html)
    assert "Good morning. 6 things today." in text
    assert "Most important first. Each one takes a minute or two." in text
    assert "<title>Next steps - findajob</title>" in html
    navs = [a for t, a in _tags(html) if t == "nav" and a.get("aria-label") == "Your search at a glance"]
    assert len(navs) == 1
    assert 'href="/jobs/?view=ready"' in html
    start = [a for a, label in _anchors(html) if label == "Start deciding"]
    assert [(a["href"], a["class"]) for a in start] == [("/decide/", "btn primary")]
    assert "Pipeline at a glance" not in html  # the old landing page


def test_the_strip_counts_and_links_follow_the_count_strip_rule(base: Path, client: TestClient) -> None:
    _full_day(base)
    html = _page(client)
    start = html.index('<nav class="next-strip"')
    nav = html[start : html.index("</nav>", start)]
    chips = [(a["href"], label) for a, label in _anchors(nav) if a["class"] == "chip"]
    assert chips == [
        ("/jobs/?view=all", "Found 7"),
        ("/jobs/?view=researching", "Researching 1"),
        ("/jobs/?view=ready", "Ready for you 2"),
        ("/jobs/?view=applied", "Applied 1"),
        ("/jobs/?view=interviewing", "Interviewing 1"),
        ("/jobs/?view=offer", "Offer 0"),
    ]
    assert nav.count('aria-hidden="true">→</span>') == 5
    assert "→" not in re.sub(r'<span[^>]*aria-hidden="true">→</span>', "", nav)


def test_every_step_kind_reaches_the_user_and_a_rejected_job_does_not(base: Path, client: TestClient) -> None:
    _full_day(base)
    text = _text(client)
    for expected in (
        "Decide on 1 new match",
        "Interviewing at Northgate Parts",
        "Your prep pack is ready.",
        "Drafts ready for Lakeside Supply",
        "Research done: Riverbend Goods",
        "No reply from Eastside Freight in 15 days",
        "Help findajob learn: is this a rejection?",
        "Researching Westfield Mills",
        "Hide jobs with \u201cwarehouse associate1\u201d in the title?",
        "Based on jobs you passed on. Hide them and findajob hides these in your list now",
    ):
        assert expected in text, expected
    assert "Quarry Street Works" not in text
    assert "Harbor Freight Co-op" not in text  # the decide card names no job
    assert "\\b" not in text  # the rule is in words, never as its pattern


def test_the_cards_link_to_the_pages_that_act(base: Path, client: TestClient) -> None:
    _full_day(base)
    html = _page(client)
    hrefs = [a.get("href") for t, a in _tags(html) if t == "a"]
    for expected in (
        "/decide/",
        "/jobs/iv/?from=next",
        "/jobs/dr/?from=next",
        "/jobs/rd/?from=next",
        "/jobs/ap/?from=next",
        "/jobs/pi/?from=next",
    ):
        assert expected in hrefs, expected
    assert "/jobs/rj/" not in hrefs
    # Every card is the step macro's. The buttons that act in place are forms (#1406c): Pass, They passed
    # and the email's three answers; the other buttons are links, and Search now is not shown here.
    assert html.count('class="card step"') == 8
    main = html.split("<main", 1)[1].split("</main>", 1)[0]
    actions = [a.get("action") or "" for t, a in _tags(main) if t == "form" and a.get("method") == "post"]
    assert "/jobs/ap/they-passed" in actions
    assert "/jobs/rd/pass" in actions
    # The email is not matched to a job, so it has No and the job sheet but no "Yes".
    assert "/board/rejections-review/1/dismiss" in actions
    assert "/board/rejections-review/1/confirm" not in actions
    # The rule is safe to hide, so its card has Hide them and Skip (forms) and no link to the rules page.
    assert "/board/filter-proposals/1/apply" in actions
    assert "/board/filter-proposals/1/skip" in actions
    assert "/board/filter-proposals/" not in hrefs
    assert all(act.startswith(("/jobs/", "/board/rejections-review/", "/board/filter-proposals/")) for act in actions)


def test_the_researching_cards_follow_the_steps_and_the_also_group_comes_last(base: Path, client: TestClient) -> None:
    _full_day(base)
    html = _page(client)
    body = html[html.index('id="next-body"') :]
    decide_at = body.index("Decide on 1 new match")
    researching_at = body.index("Researching Westfield Mills")
    also_at = body.index(">Also<")
    rule_at = body.index("in the title?")
    assert decide_at < researching_at < also_at < rule_at
    assert 'class="label"' in body[also_at - 40 : also_at]


def test_no_also_label_without_also_cards(base: Path, client: TestClient) -> None:
    _full_day(base)
    _sql(base, "UPDATE filter_proposals SET status = 'applied'")
    assert ">Also<" not in _page(client)
    _proposal(base, 2)
    assert ">Also<" in _page(client)


def test_a_summary_card_links_to_the_list(base: Path, client: TestClient) -> None:
    for n in range(4):
        seed_job(base, fingerprint=f"d{n}", url=f"https://example.org/d{n}", stage="materials_drafted")
    html = _page(client)
    assert "Drafts ready for 4 jobs" in visible_text(html)
    see = [a for a, label in _anchors(html) if label == "See them"]
    assert [(a["href"], a["class"]) for a in see] == [("/jobs/?view=ready", "btn primary")]
    assert "Drafts ready for Lakeside Supply" not in html


def test_a_summary_card_has_no_empty_paragraph(base: Path, client: TestClient) -> None:
    for n in range(4):
        seed_job(base, fingerprint=f"d{n}", url=f"https://example.org/d{n}", stage="materials_drafted")
    html = _page(client)
    assert "Drafts ready for 4 jobs" in html
    assert "<p></p>" not in html
    assert not re.search(r"<p>\s*</p>", html)


def test_text_from_a_suggestion_a_company_and_a_title_is_escaped(base: Path, client: TestClient) -> None:
    _email(base, 1, subject="<b>x</b>")
    seed_job(
        base,
        fingerprint="xs",
        url="https://example.org/xs",
        stage="materials_drafted",
        company="Co <i>y</i>",
        title="Lead <i>y</i>",
    )
    html = _page(client)
    assert "&lt;b&gt;" in html
    assert "&lt;i&gt;" in html
    assert "<b>x</b>" not in html
    assert "<i>y</i>" not in html


def test_the_search_facts_are_not_read_when_the_page_has_steps(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object) -> object:
        raise AssertionError("a search fact was read for a page with steps")

    seed_job(base, fingerprint="n9", relevance_score=9)
    monkeypatch.setattr(decide, "next_search_words", boom)
    monkeypatch.setattr(next_route, "is_currently_running", boom)
    _page(client)
    _page(client, "/next/steps", headers=HX)


# ── Empty states ──────────────────────────────────────────────────────────────


def _search_form(html: str) -> str | None:
    m = re.search(r'<form[^>]*action="/board/trigger-triage".*?</form>', html, re.DOTALL)
    return m.group(0) if m else None


def test_first_run_says_when_the_search_runs_and_offers_search_now(client: TestClient) -> None:
    html = _page(client)
    text = visible_text(html)
    assert decide.first_run_text(WHEN) in text
    form = _search_form(html)
    assert form is not None
    assert 'method="post"' in form
    assert re.search(r'<input type="hidden" name="next" value="decide">', form)
    assert ">Search now<" in form
    assert "Start deciding" not in text
    assert 'aria-label="Your search at a glance"' not in html  # no strip on a first run
    assert "things today" not in text
    assert "Good morning." in text


def test_all_done_says_when_the_next_search_runs(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    html = _page(client)
    text = visible_text(html)
    assert f"All done for today. The next search runs {WHEN}." in text
    assert _search_form(html) is not None
    assert "Start deciding" not in text
    assert "Most important first" not in text  # no sub-line with nothing to do
    assert 'aria-label="Your search at a glance"' in html  # jobs exist, so the strip shows


def test_a_running_search_replaces_the_button_with_the_searching_line(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    monkeypatch.setattr(next_route, "is_currently_running", lambda slug, root: slug == "triage")
    html = _page(client)
    assert decide.SEARCHING in visible_text(html)
    assert _search_form(html) is None
    assert "All done for today." not in html


def test_a_disabled_search_tile_offers_no_search_now(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    monkeypatch.setitem(CRON_TILES_BY_SLUG, "triage", dataclasses.replace(CRON_TILES_BY_SLUG["triage"], enabled=False))
    html = _page(client)
    assert "All done for today." in visible_text(html)
    assert _search_form(html) is None


def test_the_also_cards_show_in_both_empty_states(base: Path, client: TestClient, _config: dict[str, Path]) -> None:
    _config["ceiling"].unlink()
    assert "Set a monthly budget" in _text(client)  # first run
    seed_job(base, fingerprint="rj", stage="rejected")
    text = _text(client)  # all done
    assert "All done for today." in text
    assert "Set a monthly budget" in text


# ── Setup cards and the update card ───────────────────────────────────────────


def test_a_dismissed_budget_reminder_is_not_a_card_and_a_get_sets_no_cookie(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _config["ceiling"].unlink()
    response = client.get("/next/")
    assert "Set a monthly budget" in visible_text(response.text)
    assert "Nothing limits spending yet." in visible_text(response.text)
    assert not response.headers.get_list("set-cookie")
    assert 'href="/settings/spend-ceiling/"' in response.text
    client.cookies.set("spend_ceiling_banner_dismissed", "1")
    dismissed = client.get("/next/")
    assert "Set a monthly budget" not in dismissed.text
    assert "Nothing limits spending yet." not in dismissed.text
    assert not dismissed.headers.get_list("set-cookie")


def test_only_the_first_setup_item_is_a_card_with_a_plain_count_of_the_rest(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _config["ceiling"].unlink()
    _config["sources"].unlink()
    html = _page(client)
    text = visible_text(html)
    assert "Choose where findajob looks for jobs" in text
    assert "One more setup item is waiting." in text
    assert "Set a monthly budget" not in text
    assert "Nothing limits spending yet." not in text


NOTHING_TICKED = "Nothing is ticked, so findajob isn't looking for new jobs."


def test_a_header_only_sources_file_shows_the_nothing_ticked_card(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _config["sources"].write_text("# Managed by /settings/active-sources/.\n", encoding="utf-8")
    html = _page(client)
    text = visible_text(html)
    assert "Choose where findajob looks for jobs" in text
    assert NOTHING_TICKED in text
    assert "starting list of job sites" not in text
    assert 'href="/settings/active-sources/"' in html


@pytest.mark.parametrize("listed", ["jobs-apl4\n", "jsearch\n"])
def test_a_sources_file_of_only_unsearched_names_shows_the_nothing_ticked_card(
    base: Path, client: TestClient, _config: dict[str, Path], listed: str
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _config["sources"].write_text(listed, encoding="utf-8")
    assert NOTHING_TICKED in visible_text(_page(client))


def test_the_dismissed_sources_banner_cookie_does_not_hide_the_nothing_ticked_card(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _config["sources"].write_text("# Managed by /settings/active-sources/.\n", encoding="utf-8")
    client.cookies.set("active_sources_banner_dismissed", "1")
    assert NOTHING_TICKED in visible_text(_page(client))


def test_an_absent_file_after_onboarding_shows_the_nothing_ticked_card_not_the_starting_list(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _config["sources"].unlink()
    _config["sentinel"].write_text("ok", encoding="utf-8")
    text = visible_text(_page(client))
    assert NOTHING_TICKED in text
    assert "starting list of job sites" not in text


def test_a_registered_name_beside_a_typo_shows_no_nothing_ticked_card(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _config["sources"].write_text("jobs-apl4\ngreenhouse\n", encoding="utf-8")
    assert NOTHING_TICKED not in visible_text(_page(client))


def test_no_nothing_ticked_card_for_a_file_with_names_or_an_absent_file(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    assert NOTHING_TICKED not in visible_text(_page(client))  # the fixture file names a source
    _config["sources"].unlink()
    absent = visible_text(_page(client))
    assert NOTHING_TICKED not in absent
    assert "starting list of job sites" in absent


def test_the_update_card_links_to_the_changelog_in_a_new_tab(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    banner = update_check.UpdateBanner(current="1.2.3", latest="1.4.5", substrate="docker", changelog_url=CHANGELOG)
    monkeypatch.setattr(update_check, "update_banner_state", lambda request, background_tasks: banner)
    html = _page(client)
    text = visible_text(html)
    assert "A new version is ready" in text
    assert "1.2.3" not in text and "1.4.5" not in text
    external = [a for t, a in _tags(html) if t == "a" and a.get("href") == CHANGELOG]
    assert len(external) == 1
    assert external[0]["target"] == "_blank"
    assert external[0]["rel"] == "noopener"
    internal = [a for t, a in _tags(html) if t == "a" and a.get("href") == "/docs/operations/install-docker#updating"]
    assert len(internal) == 1
    assert "target" not in internal[0]


def test_no_update_card_without_a_newer_version(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    assert "A new version is ready" not in _text(client)


# ── The poll ──────────────────────────────────────────────────────────────────


def test_the_wrapper_polls_only_while_work_is_in_flight(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, fingerprint="pi", stage="prep_in_progress", company="Westfield Mills")
    quiet = _body_attrs(_page(client))
    assert not {"hx-get", "hx-trigger", "hx-swap", BEFORE_SWAP_KEY} & set(quiet)
    _task(base, job_id, "prep")
    attrs = _body_attrs(_page(client))
    assert re.fullmatch(r"/next/steps\?v=[0-9a-f]{16}", attrs["hx-get"] or "")
    assert attrs["hx-trigger"] == TRIGGER
    assert attrs["hx-swap"] == "outerHTML"


def test_the_poll_waits_while_a_sheet_is_open(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, fingerprint="pi", stage="prep_in_progress", company="Westfield Mills")
    _task(base, job_id, "prep")
    trigger = _body_attrs(_page(client))["hx-trigger"] or ""
    assert "dialog[open]" in trigger
    assert "#next-body dialog[open]" in trigger
    assert "document.visibilityState === 'visible'" in trigger


def test_a_poll_that_returns_after_a_sheet_opened_does_not_swap(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, fingerprint="pi", stage="prep_in_progress", company="Westfield Mills")
    _task(base, job_id, "prep")
    guard = _body_attrs(_page(client)).get(BEFORE_SWAP_KEY) or ""
    assert "document.querySelector('#next-body dialog[open]')" in guard
    assert "event.detail.shouldSwap = false" in guard


def test_skipping_a_rule_changes_what_the_poll_asks_about(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, fingerprint="pi", stage="prep_in_progress", company="Westfield Mills")
    _task(base, job_id, "prep")
    _proposal(base, 1)
    _proposal(base, 2)
    url = _body_attrs(_page(client))["hx-get"] or ""
    assert client.get(url, headers=HX).status_code == 204
    skip = client.post("/board/filter-proposals/1/skip", data={"next": "next"}, follow_redirects=False)
    assert skip.status_code == 303
    changed = client.get(url, headers=HX)
    assert changed.status_code == 200  # the digest includes each rule card's key
    assert changed.text.count("in the title?") == 1


def _poll_url(client: TestClient) -> str:
    return _body_attrs(_page(client))["hx-get"] or ""


def test_the_poll_answers_204_when_nothing_changed_while_work_runs(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, fingerprint="pi", stage="prep_in_progress")
    _task(base, job_id, "prep")
    url = _poll_url(client)
    response = client.get(url, headers=HX)
    assert response.status_code == 204
    assert response.content == b""
    other = client.get("/next/steps?v=" + "0" * 16, headers=HX)
    assert other.status_code == 200  # a different digest gets the page body
    assert 'id="next-body"' in other.text


def test_research_finishing_swaps_in_research_done_and_stops_the_poll(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, fingerprint="pi", stage="prep_in_progress", company="Westfield Mills")
    _task(base, job_id, "prep")
    url = _poll_url(client)
    _sql(base, "UPDATE jobs SET stage = 'briefing_ready' WHERE id = ?", job_id)
    _sql(base, "UPDATE background_tasks SET status = 'succeeded'")
    response = client.get(url, headers=HX)
    assert response.status_code == 200
    text = visible_text(response.text)
    assert "Research done: Westfield Mills" in text
    assert "Researching Westfield Mills" not in text
    attrs = _body_attrs(response.text)
    assert "hx-trigger" not in attrs and "hx-get" not in attrs and BEFORE_SWAP_KEY not in attrs
    assert "hx-trigger" not in response.text


def test_the_poll_stops_when_work_ends_with_no_change_to_the_cards(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The digest can stay the same while the work ends. A 204 then would leave the trigger on for ever."""
    folder = make_folder(base, "co-iv", {PREP_PACK: "Questions to expect."})
    job_id = seed_job(base, fingerprint="iv", stage="interview", prep_folder_path=str(folder))
    _task(base, job_id, "interview_prep")
    url = _poll_url(client)
    assert client.get(url, headers=HX).status_code == 204  # work runs, nothing changed
    _sql(base, "UPDATE background_tasks SET status = 'succeeded'")
    # Prove the digest did not move: with the flag forced on, the same value is a 204 again.
    with monkeypatch.context() as forced:
        forced.setattr(next_steps, "in_flight", lambda db: True)
        assert client.get(url, headers=HX).status_code == 204
    response = client.get(url, headers=HX)
    assert response.status_code == 200
    assert 'id="next-body"' in response.text
    assert "hx-trigger" not in response.text
    assert "Your prep pack is ready." in visible_text(response.text)


@pytest.mark.parametrize("url", ["/next/", "/next/steps"])
def test_the_page_reads_the_database_inside_one_snapshot(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    """Each read of the page runs inside the request's one read transaction, so the counts and the cards agree."""
    seen: dict[str, bool] = {}

    def spy(name: str, real: object) -> object:
        def wrapper(db: sqlite3.Connection, *args: object, **kwargs: object) -> object:
            seen[name] = db.in_transaction
            return real(db, *args, **kwargs)  # type: ignore[operator]

        return wrapper

    monkeypatch.setattr(new_matches, "kept_briefing_fingerprints", spy("kept", new_matches.kept_briefing_fingerprints))
    monkeypatch.setattr(next_steps, "ready_steps", spy("ready", next_steps.ready_steps))
    monkeypatch.setattr(next_steps, "in_flight", spy("in_flight", next_steps.in_flight))
    seed_job(base, fingerprint="s9", relevance_score=9)
    assert client.get(url, headers=HX).status_code == 200
    assert seen == {"kept": True, "ready": True, "in_flight": True}


def test_a_poll_without_htmx_goes_to_the_page(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9", relevance_score=9)
    response = client.get("/next/steps?v=" + "a" * 16, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/next/"
    assert client.get("/next/steps", follow_redirects=False).status_code == 303


def test_a_bad_digest_is_never_echoed_and_never_matches(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, fingerprint="pi", stage="prep_in_progress")
    _task(base, job_id, "prep")
    good = (_poll_url(client)).split("v=", 1)[1]
    for bad in ("<script>alert(1)</script>", good.upper(), good + "\n", good[:15], "x" * 16, ""):
        response = client.get("/next/steps", params={"v": bad}, headers=HX)
        assert response.status_code == 200, bad
        assert 'id="next-body"' in response.text
        assert "<script>" not in response.text
        assert "alert(1)" not in response.text
        assert _body_attrs(response.text)["hx-get"] == f"/next/steps?v={good}"  # the live digest, not ``bad``
    assert client.get(f"/next/steps?v={good}", headers=HX).status_code == 204  # the real one still matches


def test_the_fragment_is_the_wrapper_alone(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s9", relevance_score=9)
    response = client.get("/next/steps", headers=HX)
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<div id="next-body"')
    assert "<html" not in response.text
    assert "Decide on 1 new match" in response.text


# ── Classification, old pages, guard, layout, cost ───────────────────────────


def test_no_unsafe_route_lives_under_next(client: TestClient) -> None:
    under = {r.path: set(r.methods or ()) for r in client.app.routes if getattr(r, "path", "").startswith("/next")}  # type: ignore[attr-defined]
    assert set(under) == {"/next/", "/next/steps"}
    for path, methods in under.items():
        assert methods <= {"GET", "HEAD"}, (path, methods)
    assert client.post("/next/").status_code == 405
    assert client.post("/next/steps").status_code == 405


@pytest.mark.classic_pages
@pytest.mark.parametrize("path", ["/", "/board/dashboard", "/jobs/"])
def test_the_old_pages_still_answer(base: Path, client: TestClient, path: str) -> None:
    seed_job(base, fingerprint="s9", relevance_score=9)
    response = client.get(path, follow_redirects=True)
    assert response.status_code == 200, path
    assert "</html>" in response.text
    assert 'id="next-body"' not in response.text


def test_without_onboarding_the_page_goes_to_onboarding(tmp_path: Path) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    plain = TestClient(app, follow_redirects=False)
    for url in ("/next/", "/next/steps"):
        response = plain.get(url)
        assert response.status_code == 307, url
        assert response.headers["location"] == "/onboarding/", url
    # A poll is told to leave by header, so the onboarding page is never swapped into the wrapper.
    poll = plain.get("/next/steps", headers=HX)
    assert poll.status_code == 200
    assert poll.headers["hx-redirect"] == "/onboarding/"
    assert 'id="next-body"' not in poll.text


def test_the_page_uses_the_new_shell_and_no_outside_code(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _full_day(base)
    banner = update_check.UpdateBanner(current="1.2.3", latest="1.4.5", substrate="docker", changelog_url=CHANGELOG)
    monkeypatch.setattr(update_check, "update_banner_state", lambda request, background_tasks: banner)
    html = _page(client)
    assert "tailwind" not in html.lower()
    assert 'style="' not in html
    assert "<style" not in html
    for tag, attrs in _tags(html):
        for name in ("src", "href"):
            value = attrs.get(name)
            if value is None:
                continue
            same_origin = value.startswith("/") and not value.startswith("//")
            assert same_origin or value == CHANGELOG or value.startswith("#"), (tag, value)
    outside = [a for t, a in _tags(html) if t == "a" and (a.get("href") or "").startswith("http")]
    assert [a["href"] for a in outside] == [CHANGELOG]
    assert outside[0]["rel"] == "noopener"
    assert "/static/ui.css" in html


def _bulk(base: Path, n: int) -> None:
    """``n`` jobs of each kind the page shows, every kind above the per-kind cap (so no per-job lookups)."""
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        kinds = [
            ("s", "scored", 9, None),
            ("iv", "interview", 8, None),
            ("dr", "materials_drafted", 8, None),
            ("rd", "briefing_ready", 8, None),
            ("ap", "applied", 8, "2026-03-15 12:00:00"),
            ("pi", "prep_in_progress", 8, None),
        ]
        for prefix, stage, score, applied_at in kinds:
            for i in range(n):
                job_id = f"id-{prefix}{i:03d}"
                conn.execute(
                    "INSERT INTO jobs (id, fingerprint, url, source, title, company, location, stage, "
                    "relevance_score, created_at, stage_updated, synthetic) VALUES "
                    "(?, ?, ?, 'greenhouse_json', 'Operations Coordinator', 'Lakeside Supply', 'Springfield', ?, "
                    "?, '2026-03-10T14:00:00+00:00', '2026-03-20 09:00:00', 0)",
                    (job_id, f"{prefix}{i:03d}", f"https://example.org/{prefix}{i}", stage, score),
                )
                if applied_at:
                    conn.execute(
                        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
                        "VALUES (?, 'stage', 'materials_drafted', 'applied', ?)",
                        (job_id, applied_at),
                    )
        for i in range(n):
            conn.execute(
                "INSERT INTO rejection_suggestions (gmail_message_id, received_at, detected_at, sender, subject, "
                "body_excerpt, extracted_company, matched_job_id, match_status, confidence, suggested_reason, "
                "user_action) VALUES (?, '2026-03-20 10:00:00', '2026-03-21 10:00:00', 'hr@example.org', "
                "'Your application', 'No.', 'Riverbend Goods', NULL, 'none', 'high', 'company_rejection', 'pending')",
                (f"bulk{i}",),
            )
            conn.execute(
                "INSERT INTO filter_proposals (pattern, pattern_norm, status) VALUES (?, ?, 'pending')",
                (f"pattern{i}", f"norm{i}"),
            )
        conn.commit()
    finally:
        conn.close()


def _statements(base: Path, url: str, headers: dict[str, str] | None = None) -> list[str]:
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
    response = TestClient(app).get(url, headers=headers or {})
    assert response.status_code == 200, url
    return seen


@pytest.mark.parametrize("url", ["/next/", "/next/steps"])
def test_the_number_of_queries_does_not_grow_with_the_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    """A guard against a per-job query (D12): 5 and 60 jobs of every kind cost the same statements."""
    (tmp_path / "few").mkdir()
    (tmp_path / "many").mkdir()
    few_base = make_base(tmp_path / "few", monkeypatch)
    many_base = make_base(tmp_path / "many", monkeypatch)
    _bulk(few_base, 5)
    _bulk(many_base, 60)
    headers = HX if url == "/next/steps" else None
    few = _statements(few_base, url, headers)
    many = _statements(many_base, url, headers)
    assert len(few) == len(many), (url, len(few), len(many))
    assert 10 <= len(many) <= 60, (url, len(many))  # the trace saw the rules and nothing per job


# ── Budget and credit cards (#1405, Task 9) ───────────────────────────────────


def _spend(base: Path, usd: float, at: str = "2026-03-10 10:00:00") -> None:
    _sql(
        base,
        "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) VALUES (NULL, 'prep', 'm', ?, ?)",
        usd,
        at,
    )


def _main(html: str) -> str:
    """The page's <main>: the top bar's Setup menu holds its own Spending link, which is not a card button."""
    start = html.index("<main")
    return html[start : html.index("</main>", start)]


def _money_page(
    base: Path, client: TestClient, _config: dict[str, Path], *, spent: float, ceiling: str = "10\n"
) -> str:
    _config["ceiling"].write_text(ceiling, encoding="utf-8")
    if spent:
        _spend(base, spent)
    return _page(client)


def test_a_budget_that_is_nearly_used_shows_its_card_with_a_link_to_spending(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    html = _money_page(base, client, _config, spent=8.5)
    text = visible_text(html)
    assert "Your monthly budget is nearly used" in text
    assert "New research may stop before the month ends." in text
    assert "Your monthly budget is used up" not in text
    assert "Your AI credit is running low" not in text
    assert "Set a monthly budget" not in text
    assert [t for (a, t) in _anchors(_main(html)) if a.get("href") == "/spending/"] == ["See spending"]
    assert not any(c in text for c in "$¢")


def test_a_budget_that_is_used_up_shows_that_card_only(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    html = _money_page(base, client, _config, spent=10.0)
    text = visible_text(html)
    assert "Your monthly budget is used up" in text
    assert "findajob has paused its AI work until next month, or until you raise the budget." in text
    assert "nearly used" not in text
    assert "Your AI credit is running low" not in text
    assert [t for (a, t) in _anchors(_main(html)) if a.get("href") == "/spending/"] == ["See spending"]
    assert not any(c in text for c in "$¢")


def test_low_credit_shows_its_card(
    base: Path, client: TestClient, _config: dict[str, Path], _credit: FakeCredit
) -> None:
    _credit.set("amber")
    html = _money_page(base, client, _config, spent=1.0)
    text = visible_text(html)
    assert "Your AI credit is running low" in text
    assert "Add credit with your AI provider so findajob can keep working." in text
    assert "monthly budget" not in text
    assert [t for (a, t) in _anchors(_main(html)) if a.get("href") == "/spending/"] == ["See spending"]
    assert not any(c in text for c in "$¢")


def test_credit_with_no_figure_or_a_normal_state_shows_no_card(
    base: Path, client: TestClient, _config: dict[str, Path], _credit: FakeCredit
) -> None:
    for answer in (
        _credit.answer,  # unknown
        openrouter_credits.CreditLookup(status="no_limit", info=None),
        openrouter_credits.CreditLookup(status="ok", info=CreditInfo(remaining_usd=90.0, state="normal")),
    ):
        _credit.answer = answer
        text = visible_text(_money_page(base, client, _config, spent=1.0))
        assert "Your AI credit is running low" not in text
        assert "See spending" not in text


def test_in_the_default_state_the_page_body_does_not_link_to_spending(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    """No money card, so no button in the page body; the top bar's Setup menu always links to Spending."""
    seed_job(base, fingerprint="s9", relevance_score=9)
    for spent in (0.0, 7.9):
        html = _money_page(base, client, _config, spent=spent)
        assert "/spending" not in _main(html)
        assert "See spending" not in visible_text(_main(html))
        assert [t for (a, t) in _anchors(html) if a.get("href") == "/spending/"] == ["Spending"]
    _config["ceiling"].unlink()
    assert "/spending" not in _main(_page(client))


def test_no_budget_shows_the_setup_card_and_none_of_the_budget_cards(
    base: Path, client: TestClient, _config: dict[str, Path]
) -> None:
    _spend(base, 500.0)  # spend with no budget means nothing to warn about
    _config["ceiling"].unlink()
    text = _text(client)
    assert "Set a monthly budget" in text
    assert "nearly used" not in text
    assert "used up" not in text
    with_budget = _money_page(base, client, _config, spent=0.0)
    assert "Set a monthly budget" not in visible_text(with_budget)


def test_the_also_order_is_rules_money_update_setup(
    base: Path, client: TestClient, _config: dict[str, Path], _credit: FakeCredit, monkeypatch: pytest.MonkeyPatch
) -> None:
    _credit.set("red")
    _proposal(base, 1)
    monkeypatch.setattr(
        update_check,
        "update_banner_state",
        lambda request, background_tasks: update_check.UpdateBanner(
            current="9.8.7", latest="9.9.0", substrate="docker", changelog_url=CHANGELOG
        ),
    )
    _config["sources"].unlink()
    text = visible_text(_money_page(base, client, _config, spent=9.0))
    order = [
        text.index(w)
        for w in (
            "in the title?",
            "Your monthly budget is nearly used",
            "Your AI credit is running low",
            "A new version is ready",
            "Choose where findajob looks for jobs",
        )
    ]
    assert order == sorted(order)


def test_the_poll_digest_follows_the_money_state(
    base: Path, client: TestClient, _config: dict[str, Path], _credit: FakeCredit
) -> None:
    job_id = seed_job(base, fingerprint="pi", stage="prep_in_progress")
    _task(base, job_id, "prep")
    _config["ceiling"].write_text("10\n", encoding="utf-8")
    first = _poll_url(client).split("v=", 1)[1]
    assert client.get(f"/next/steps?v={first}", headers=HX).status_code == 204
    _spend(base, 8.5)
    nearly = client.get(f"/next/steps?v={first}", headers=HX)
    assert nearly.status_code == 200
    assert "Your monthly budget is nearly used" in visible_text(nearly.text)
    assert "$" not in nearly.text
    assert "¢" not in nearly.text
    second = _body_attrs(nearly.text)["hx-get"].split("v=", 1)[1]
    assert second != first
    _credit.set("amber")
    low = client.get(f"/next/steps?v={second}", headers=HX)
    assert low.status_code == 200
    assert "Your AI credit is running low" in visible_text(low.text)
    assert "$" not in low.text
    assert "¢" not in low.text


@pytest.mark.parametrize("url", ["/next/", "/next/steps"])
def test_credit_and_the_budget_are_read_once_each_before_the_snapshot(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    order: list[str] = []
    real_snapshot = next_route.read_snapshot
    real_spend = next_steps.cost_rollups.spend_this_month

    @contextlib.contextmanager
    def recording(db: sqlite3.Connection) -> Iterator[None]:
        order.append("snapshot")
        with real_snapshot(db):
            yield

    def spend(db: sqlite3.Connection, *args: object, **kwargs: object) -> float:
        order.append("spend-in-snapshot" if db.in_transaction else "spend-outside")
        return real_spend(db, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(next_route, "read_snapshot", recording)
    monkeypatch.setattr(next_route, "load_spend_ceiling", lambda: (order.append("ceiling"), 10.0)[1])
    monkeypatch.setattr(openrouter_credits, "credit_lookup", lambda: (order.append("credit"), UNKNOWN_CREDIT)[1])
    monkeypatch.setattr(next_steps.cost_rollups, "spend_this_month", spend)
    assert client.get(url, headers=HX).status_code == 200
    assert order == ["credit", "ceiling", "snapshot", "spend-in-snapshot"]


@pytest.mark.parametrize("url", ["/next/", "/next/steps"])
@pytest.mark.parametrize("ceiling", [25.0, None])  # the fixture writes 25; None removes the file
def test_one_request_reads_the_budget_exactly_once(
    base: Path,
    client: TestClient,
    _config: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    ceiling: float | None,
) -> None:
    """The money cards and the setup card take one value, so they cannot disagree about the budget."""
    if ceiling is None:
        _config["ceiling"].unlink()
    reads: list[float | None] = []
    real = config_loader.load_spend_ceiling

    def counted() -> float | None:
        value = real()
        reads.append(value)
        return value

    # The source, and the two modules that bound the name when they were imported.
    monkeypatch.setattr(config_loader, "load_spend_ceiling", counted)
    monkeypatch.setattr(next_route, "load_spend_ceiling", counted)
    monkeypatch.setattr(setup_reminders, "load_spend_ceiling", counted)
    assert client.get(url, headers=HX).status_code == 200
    assert reads == [ceiling]


# ── the search pause (#1467) ───────────────────────────────────────────────────


def _pause(base: Path) -> None:
    (base / "config").mkdir(exist_ok=True)
    (base / "config" / "search_pause.json").write_text('{"paused_since": "2026-03-01T00:00:00+00:00"}\n')


def test_paused_all_done_says_so_and_offers_no_search_now(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _pause(base)
    html = _page(client)
    text = visible_text(html)
    assert "All done for today. Your search is paused, so no new jobs come in until you resume it." in text
    assert "The next search runs" not in text
    assert _search_form(html) is None and "Search now" not in text


def test_paused_first_run_says_it_waits_for_resume(client: TestClient, base: Path) -> None:
    _pause(base)
    html = _page(client)
    text = visible_text(html)
    assert "Your first search hasn't run yet. Your search is paused, so it won't run until you resume it." in text
    assert _search_form(html) is None and "Search now" not in text


def test_a_running_search_wins_over_the_paused_empty_state(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    _pause(base)
    monkeypatch.setattr(next_route, "is_currently_running", lambda slug, root: slug == "triage")
    assert decide.SEARCHING in visible_text(_page(client))


def test_pausing_changes_the_poll_digest(base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The digest the poll compares moves when only the empty state's kind moves (all done, then paused)."""
    seed_job(base, fingerprint="rj", stage="rejected")
    homes: list[next_steps.Home] = []
    real_build = next_steps.build

    def spy(*args: object, **kwargs: object) -> next_steps.Home:
        home = real_build(*args, **kwargs)  # type: ignore[arg-type]
        homes.append(home)
        return home

    monkeypatch.setattr(next_route.next_steps, "build", spy)
    assert client.get("/next/", headers=HX).status_code == 200
    _pause(base)
    assert client.get("/next/", headers=HX).status_code == 200
    before, after = homes
    assert before.empty is not None and before.empty.kind == "all_done"
    assert after.empty is not None and after.empty.kind == "paused"
    # Nothing but the empty state differs, so a digest that left it out would not change.
    assert (before.strip, before.steps, before.researching, before.also) == (
        after.strip,
        after.steps,
        after.researching,
        after.also,
    )
    assert before.digest == next_steps.digest(before) != after.digest == next_steps.digest(after)


# ── Waiting preps (#1523) ─────────────────────────────────────────────────────


def _queue(base: Path, fingerprint: str, hold: str | None = None) -> None:
    job_id = seed_job(base, fingerprint=fingerprint, url=f"https://example.org/{fingerprint}")
    _sql(base, "INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", job_id, hold)


class _Block:
    """What ``waiting_block`` answers, and whether each call was made outside a transaction."""

    def __init__(self) -> None:
        self.answer: str | None = None
        self.outside: list[bool] = []

    def __call__(self, db: sqlite3.Connection) -> str | None:
        self.outside.append(not db.in_transaction)
        return self.answer


@pytest.fixture()
def block(monkeypatch: pytest.MonkeyPatch) -> _Block:
    fake = _Block()
    monkeypatch.setattr(actions, "waiting_block", fake)
    return fake


def test_waiting_block_is_not_asked_with_no_job_held(base: Path, client: TestClient, block: _Block) -> None:
    _queue(base, "q")
    assert "1 job queued" in _text(client)
    assert block.outside == []


def test_waiting_block_is_asked_once_outside_the_snapshot_with_a_job_held(
    base: Path, client: TestClient, block: _Block
) -> None:
    _queue(base, "h0", hold="budget")
    _queue(base, "h1", hold="credit")
    block.answer = "budget"
    assert "2 jobs are waiting because your monthly budget is used up" in _text(client)
    assert block.outside == [True]


def test_a_job_held_after_the_first_look_still_gets_the_block(
    base: Path, client: TestClient, block: _Block, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 402 can hold the line between the route's look and its snapshot."""
    _queue(base, "h", hold="credit")
    monkeypatch.setattr(next_route, "_any_held", lambda db: False)
    block.answer = "budget"
    assert "1 job is waiting because your monthly budget is used up" in _text(client)
    assert block.outside == [True]


def _queue_links(client: TestClient) -> list[tuple[str | None, str]]:
    """The queue cards' buttons: the links labelled "Open" or "See them"."""
    links = [(a.get("href"), text.strip()) for a, text in _anchors(_page(client))]
    return [(href, label) for href, label in links if label in ("Open", "See them")]


@pytest.mark.parametrize("hold", [None, "budget"], ids=["in_line", "held"])
def test_a_card_about_one_waiting_job_opens_that_job(
    base: Path, client: TestClient, block: _Block, hold: str | None
) -> None:
    _queue(base, "q", hold=hold)
    assert _queue_links(client) == [(job_page_url("q") + NEXT_ORIGIN.query(), "Open")]


@pytest.mark.parametrize("hold", [None, "budget"], ids=["in_line", "held"])
def test_a_card_about_several_waiting_jobs_links_to_the_researching_list(
    base: Path, client: TestClient, block: _Block, hold: str | None
) -> None:
    _queue(base, "q0", hold=hold)
    _queue(base, "q1", hold=hold)
    assert _queue_links(client) == [("/jobs/?view=researching", "See them")]


def test_each_queue_card_opens_its_own_job(base: Path, client: TestClient, block: _Block) -> None:
    _queue(base, "q0")
    _queue(base, "h0", hold="budget")
    assert _queue_links(client) == [
        (job_page_url("q0") + NEXT_ORIGIN.query(), "Open"),
        (job_page_url("h0") + NEXT_ORIGIN.query(), "Open"),
    ]


def test_the_digest_changes_when_the_one_waiting_job_is_another(base: Path, client: TestClient, block: _Block) -> None:
    """The card's words are the same, so without the job in its key the poll would keep the old link."""
    _queue(base, "q0")
    other = seed_job(base, fingerprint="q1", url="https://example.org/q1")
    before = _poll_url(client)
    _sql(base, "UPDATE prep_queue SET job_id = ?", other)
    assert _poll_url(client) != before


def test_the_page_polls_for_a_row_in_line_and_stops_when_it_is_held(
    base: Path, client: TestClient, block: _Block
) -> None:
    _queue(base, "q")
    url = _poll_url(client)
    assert client.get(url, headers=HX).status_code == 204
    _sql(base, "UPDATE prep_queue SET hold_reason='budget'")
    held = client.get(url, headers=HX)
    assert held.status_code == 200
    assert "hx-get" not in _body_attrs(held.text)
    assert "hx-get" not in _body_attrs(_page(client))


# ── closed postings (#1485) ───────────────────────────────────────────────────


def _closed(base: Path, fingerprint: str, *, closed: bool = True) -> str:
    """A job saved for later, with its posting closed or still listed."""
    job_id = seed_job(base, fingerprint=fingerprint, stage="waitlisted")
    at = "2026-03-11 08:00:00" if closed else None
    add_posting_check(base, job_id, missed=at, closed=at)
    return job_id


def _closed_form(html: str) -> str:
    """The ``seen`` value of the card's "Archive" form."""
    found = re.findall(r'action="/archive-closed/"><input type="hidden" name="seen" value="([0-9a-f]{16})"', html)
    assert len(found) == 1, found
    return found[0]


def test_archive_and_undo_from_the_closed_card(base: Path, client: TestClient) -> None:
    _closed(base, "g1")
    _closed(base, "g2")
    html = _page(client)
    assert "2 jobs you haven't applied to have closed" in visible_text(html)
    assert 'href="/jobs/?view=all&amp;closed=1"' in html

    done = client.post("/archive-closed/", data={"seen": _closed_form(html)})

    text = visible_text(done.text)
    assert "Archived 2 jobs. They're in the Archived list on All jobs." in text
    assert "have closed" not in text
    (undo,) = re.findall(r'action="(/archive-closed/undo/closed-[0-9a-f]{32})"', done.text)

    back = visible_text(client.post(undo).text)

    assert "Undone. The jobs are back in your lists." in back
    assert "2 jobs you haven't applied to have closed" in back


def test_the_poll_answers_again_when_one_closed_job_replaces_another(base: Path, client: TestClient) -> None:
    first = _closed(base, "a")
    other = _closed(base, "b", closed=False)
    working = seed_job(base, fingerprint="w", stage="prep_in_progress")
    _task(base, working, "prep")
    url = str(_body_attrs(_page(client))["hx-get"])
    assert client.get(url, headers=HX).status_code == 204

    _sql(base, "DELETE FROM posting_checks WHERE job_id=?", first)
    at = "2026-03-11 08:00:00"
    _sql(base, "UPDATE posting_checks SET missed_at=?, closed_at=? WHERE job_id=?", at, at, other)

    response = client.get(url, headers=HX)

    assert response.status_code == 200
    assert "1 job you haven't applied to has closed" in visible_text(response.text)
