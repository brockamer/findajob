"""The decide page, ``GET /decide/`` (#1402, Task 5): the card, the choices, the chips, the notices and skip.

Every job here is fictional. The page posts each choice to the job page's own route with
``next=decide``, the current ``n`` and every ``skip``; skip is a plain link and writes nothing.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader
from findajob.web import decide, job_actions, job_story
from findajob.web.app import create_app
from tests.conftest import init_test_db
from tests.job_page_seed import add_stage, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text

LONG_POSTING = "Plan weekly stock counts and keep the receiving dock moving across two shifts."


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixed zone and fixed 'today'."""
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 20))


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No reject_reasons.yaml: the page reads the built-in reasons, never a file on this machine."""
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture(autouse=True)
def _config_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rules file and the profile are tmp paths, so no test reads or writes the checkout's own."""
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path, popen_calls: list[list[str]]) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


# ── helpers ────────────────────────────────────────────────────────────────────


def _q(base: Path, sql: str, *args: object) -> list[sqlite3.Row]:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _seed_three(base: Path) -> None:
    """A Strong (9), a Good (7) and a Fair (6) match; only the first two are in the queue."""
    seed_job(
        base,
        fingerprint="s9",
        title="Dock Lead",
        company="Harbor Freight Co-op",
        relevance_score=9,
        created_at="2026-03-18T14:00:00+00:00",
    )
    seed_job(base, fingerprint="g7", title="Inventory Planner", company="Lakeside Supply", relevance_score=7)
    seed_job(base, fingerprint="f6", title="Fleet Clerk", company="Lakeside Supply", relevance_score=6)


def _main(html: str) -> str:
    """The page's <main>: the footer's version number is left out of the digit checks."""
    start = html.index("<main")
    return html[start : html.index("</main>", start)]


def _text(html: str) -> str:
    return visible_text(_main(html))


def _form(html: str, form_id: str) -> str:
    m = re.search(rf'<form id="{form_id}".*?</form>', html, re.DOTALL)
    assert m is not None, f"no form {form_id}"
    return m.group(0)


def _no_codes(html: str) -> None:
    """No stage code, no "triage", no score next to "match" in what the user reads."""
    text = _text(html)
    for code in ("scored", "manual_review", "waitlisted", "triage", "Low Fit Score"):
        assert code not in text, code
    assert not re.search(r"\d\s*match|match\s*\d", text, re.IGNORECASE), text
    assert_plain(html)


def _page(client: TestClient, query: str = "") -> str:
    r = client.get(f"/decide/{query}")
    assert r.status_code == 200, r.text
    return r.text


# ── the card ───────────────────────────────────────────────────────────────────


def test_best_first_strong_and_good_only(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client)
    text = _text(html)
    assert "Dock Lead" in text and "Strong match" in text
    assert "1 of 2" in text
    assert "Next: Inventory Planner · Lakeside Supply" in text
    assert "Fleet Clerk" not in html and "Fair match" not in html
    assert "Good match" not in text  # the 7 is only previewed, not marked
    assert not re.search(r"(?<![\w.])9(?![\w.])", text), "the score shows"
    assert "<title>New matches - findajob</title>" in html
    _no_codes(html)


def test_the_three_choices_are_forms_to_the_job_routes(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client)
    assert 'action="/jobs/s9/research"' in html and 'action="/jobs/s9/later"' in html
    assert 'name="next" value="decide"' in html and 'name="n" value="0"' in html  # a fresh card carries the current n
    assert 'action="/jobs/s9/keep"' not in html and "Looks fine" not in html
    research = _form(html, "decide-research")
    later = _form(html, "decide-later")
    for form in (research, later):
        assert 'name="next" value="decide"' in form and 'name="n" value="0"' in form
        assert 'name="skip"' not in form  # nothing skipped yet
    assert "Research it" in research and "findajob writes a briefing" in research
    assert "Later" in later and "keep it for another day" in later
    assert "Research it" not in later
    _no_codes(html)


def test_pass_chips_post_the_reason_not_relevant_first(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client)
    m = re.search(r'<details id="decide-pass".*?</details>', html, re.DOTALL)
    assert m is not None
    block = m.group(0)
    assert "Pass" in block and "tell findajob why" in block
    assert "Why pass?" in block and 'aria-label="Why pass?"' in block
    reasons = re.findall(r'name="reason" value="([^"]*)"', block)
    assert reasons and reasons[0] == "Not relevant"
    assert block.count('action="/jobs/s9/pass"') == len(reasons)
    assert block.count('name="next" value="decide"') == len(reasons)
    assert block.count('name="n" value="0"') == len(reasons)
    assert "Low Fit Score" not in html
    _no_codes(html)


def test_research_is_the_primary_button_on_every_card(client: TestClient, base: Path) -> None:
    """Styled by route, not by the panel's kind: on a check card the panel's primary was the dropped keep."""
    seed_job(base, fingerprint="c1", stage="manual_review", relevance_score=None, raw_jd_text=LONG_POSTING)
    html = _page(client)
    research = _form(html, "decide-research")
    later = _form(html, "decide-later")
    assert re.search(r'<button class="btn primary[^"]*" type="submit"', research)
    assert "primary" not in later
    pass_summary = re.search(r'<details id="decide-pass".*?</summary>', html, re.DOTALL)
    assert pass_summary is not None and "primary" not in pass_summary.group(0)
    _no_codes(html)


def test_research_is_primary_on_a_match_card_too(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client)
    assert re.search(r'<button class="btn primary[^"]*" type="submit"', _form(html, "decide-research"))
    assert "primary" not in _form(html, "decide-later")


def test_a_choice_moves_on(client: TestClient, base: Path) -> None:
    _seed_three(base)
    r = client.post("/jobs/s9/later", data={"next": "decide", "n": "0"}, follow_redirects=True)
    assert r.status_code == 200
    text = _text(r.text)
    assert "Inventory Planner" in text and "2 of 2" in text
    assert "Dock Lead" not in text
    assert 'name="n" value="1"' in r.text
    _no_codes(r.text)


def test_skip_moves_on_and_writes_nothing(client: TestClient, base: Path) -> None:
    _seed_three(base)
    fresh = _page(client)
    assert 'id="decide-skip"' in fresh
    assert 'href="/decide/?n=1&amp;skip=s9"' in fresh  # the current n is 0, and skip always moves on
    assert 'href="/decide/?n=0' not in fresh

    def snapshot() -> tuple[object, ...]:
        row = _q(base, "SELECT stage, updated_at, stage_updated FROM jobs WHERE fingerprint='s9'")[0]
        audit = _q(base, "SELECT COUNT(*) FROM audit_log")[0][0]
        feedback = _q(base, "SELECT COUNT(*) FROM feedback_log")[0][0]
        return (*tuple(row), audit, feedback)

    before = snapshot()
    html = _page(client, "?n=1&skip=s9")
    assert snapshot() == before
    assert _q(base, "SELECT COUNT(*) FROM feedback_log")[0][0] == 0
    text = _text(html)
    assert "Inventory Planner" in text and "2 of 2" in text
    assert "Dock Lead" not in text
    # The forms on the next card carry the count passed and every skip.
    research = _form(html, "decide-research")
    assert 'name="n" value="1"' in research and 'name="skip" value="s9"' in research
    assert 'name="n" value="0"' not in research
    assert 'href="/decide/?n=2&amp;skip=s9&amp;skip=g7"' in html
    _no_codes(html)


def test_an_arrival_adds_only_to_the_total(client: TestClient, base: Path) -> None:
    _seed_three(base)
    assert "2 of 2" in _text(_page(client, "?n=1&skip=s9"))
    seed_job(base, fingerprint="new8", title="Yard Coordinator", company="Lakeside Supply", relevance_score=8)
    text = _text(_page(client, "?n=1&skip=s9"))
    assert "2 of 3" in text
    assert "1 of 3" not in text


def test_bad_n_and_skip_values_are_dropped(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client, "?n=9999&skip=../evil&skip=a%20b")
    assert "1 of 2" in _text(html)
    assert 'name="n" value="0"' in html
    assert "evil" not in html and 'value="a b"' not in html and "skip=a" not in html
    assert 'name="skip"' not in html


class _Node:
    """One element of a parsed page: a tag, its attributes and its element children."""

    def __init__(self, tag: str, attrs: dict[str, str | None], parent: _Node | None) -> None:
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.children: list[_Node] = []

    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()

    def find(self, pred: Callable[[_Node], bool]) -> _Node | None:
        for child in self.children:
            if pred(child):
                return child
            found = child.find(pred)
            if found is not None:
                return found
        return None


class _Tree(HTMLParser):
    _VOID = {"input", "br", "meta", "link", "img", "hr"}

    def __init__(self) -> None:
        super().__init__()
        self.root = _Node("#root", {}, None)
        self._at = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, dict(attrs), self._at)
        self._at.children.append(node)
        if tag not in self._VOID:
            self._at = node

    def handle_endtag(self, tag: str) -> None:
        node = self._at
        while node.parent is not None and node.tag != tag:
            node = node.parent
        if node.parent is not None:
            self._at = node.parent


def _tree(html: str) -> _Node:
    tree = _Tree()
    tree.feed(html)
    return tree.root


def test_the_open_pass_reasons_sit_in_a_full_width_row_under_the_buttons(client: TestClient, base: Path) -> None:
    """Pass keeps its place (#1406): the three buttons share one row, the reasons are their own row.

    The DOM is pinned, not the pixels: the page renders Pass closed, so the test opens it by adding
    the `open` attribute the browser adds on a click.
    """
    _seed_three(base)
    html = _page(client).replace('<details id="decide-pass"', '<details id="decide-pass" open', 1)
    root = _tree(_main(html))
    row = root.find(lambda n: "choice" in n.classes())
    assert row is not None
    details = root.find(lambda n: n.tag == "details" and n.attrs.get("id") == "decide-pass")
    assert details is not None and "open" in details.attrs
    assert details.parent is row, "Pass is a child of the button row, not a row of its own"
    # The three buttons are the row's own children: two forms and the Pass summary.
    kids = [c for c in row.children]
    assert [c.attrs.get("id") for c in kids] == ["decide-research", "decide-later", "decide-pass"]
    summary = details.children[0]
    assert summary.tag == "summary"
    # The reasons are the details' second child, a block of their own: never inside the summary.
    reasons = details.children[1]
    assert "reasons" in reasons.classes()
    assert reasons.find(lambda n: n.tag == "button") is not None
    assert summary.find(lambda n: n.tag == "button") is None
    # The CSS that makes it one row of buttons and a full-width row of reasons.
    css = (_DECIDE_JS.parent / "ui.css").read_text()
    pass_rule = re.search(r"\.choice-pass \{([^}]*)\}", css)
    assert pass_rule is not None and "display: contents" in pass_rule.group(1)
    assert "grid-column: 1 / -1" in re.search(r"\.reasons \{([^}]*)\}", css).group(1)  # type: ignore[union-attr]
    assert "grid-column: 1 / -1" in re.search(r"\.choice-pass::details-content \{([^}]*)\}", css).group(1)  # type: ignore[union-attr]
    assert not re.search(r"\.choice-pass\[open\] \{[^}]*grid-column", css)
    # Closed, Chrome would still make the content slot a grid item: an empty row and a gap. Its own rule.
    assert "display: none" in re.search(r"\.choice-pass:not\(\[open\]\)::details-content \{([^}]*)\}", css).group(1)  # type: ignore[union-attr]


# ── Check this one ─────────────────────────────────────────────────────────────


def test_a_check_card_says_why_in_plain_words(client: TestClient, base: Path) -> None:
    seed_job(
        base,
        fingerprint="c1",
        stage="manual_review",
        relevance_score=None,
        raw_jd_text=LONG_POSTING,
        score_flag_reason="Scorer timeout",
    )
    html = _page(client)
    text = _text(html)
    assert "Check this one" in text and decide.CHECK_FAILED in text
    assert "Scorer" not in html and "timeout" not in html
    assert "Weak match" not in html and 'class="mm' not in _main(html)
    _no_codes(html)


def test_a_check_card_has_no_why_it_matched_and_a_match_card_has_it(client: TestClient, base: Path) -> None:
    seed_job(
        base,
        fingerprint="c1",
        stage="manual_review",
        relevance_score=None,
        raw_jd_text=LONG_POSTING,
        score_flag_reason="Scorer timeout",
        strengths_alignment="Ran receiving for two sites.",
    )
    seed_job(base, fingerprint="m9", relevance_score=9, strengths_alignment="Ran receiving for two sites.")
    # The queue holds matches before check rows: skip the match to reach the check card.
    check = _text(_page(client, "?skip=m9"))
    assert decide.CHECK_FAILED in check
    assert "Why it matched" not in check and "Ran receiving for two sites." not in check
    match = _text(_page(client))
    assert "Why it matched." in match and "Ran receiving for two sites." in match


def test_a_short_check_posting_says_so(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="c1", stage="manual_review", relevance_score=None, raw_jd_text="Short text.")
    html = _page(client)
    text = _text(html)
    assert "The posting was too short to judge." in text
    assert decide.CHECK_FAILED not in text and decide.CHECK_UNSURE not in text
    assert text.count("The posting was too short to judge.") == 1
    _no_codes(html)


def test_a_card_with_no_buttons_still_skips_and_reads(client: TestClient, base: Path) -> None:
    """A duplicate check card gets an empty panel: no choices, but Skip and Read the posting stay."""
    seed_job(
        base, fingerprint="d1", stage="manual_review", relevance_score=None, dupe_of="other", raw_jd_text=LONG_POSTING
    )
    html = _page(client)
    assert 'id="decide-skip"' in html and 'href="/decide/?n=1&amp;skip=d1"' in html
    assert 'href="/jobs/d1/?from=decide&amp;n=0"' in html and "Read the posting" in html
    assert decide.OPEN_JOB_PAGE in html
    assert "decide-research" not in html and "decide-later" not in html and "decide-pass" not in html
    assert "/jobs/d1/research" not in html and "/jobs/d1/pass" not in html
    assert job_actions.HIDE_LABEL not in html and "/hide-like-this" not in html
    assert decide.KEYS_LINE not in _text(html)
    _no_codes(html)


# ── the posting on the card (#1512) ────────────────────────────────────────────


def _posting_details(html: str) -> str:
    m = re.search(r'<details[^>]*id="decide-posting".*?</details>', html, re.DOTALL)
    assert m is not None, "no posting details on the card"
    return m.group(0)


def test_the_posting_sits_on_the_card_folded(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="p1", raw_jd_text=LONG_POSTING)
    html = _page(client)
    details = _posting_details(html)
    opening = details[: details.index(">") + 1]
    assert re.search(r"\sopen[\s=>]", opening) is None
    summary = re.search(r"<summary.*?</summary>", details, re.DOTALL)
    assert summary is not None
    assert decide.READ_POSTING in summary.group(0) and decide.HIDE_POSTING in summary.group(0)
    assert re.search(r'<pre class="posting"[^>]*>' + re.escape(LONG_POSTING) + "</pre>", details)
    assert decide.NO_POSTING not in details
    _no_codes(html)


@pytest.mark.parametrize(
    "raw",
    [None, "", "   ", "[No description available]", "[ERROR fetching JD: URL not allowed]"],
)
def test_no_posting_or_a_placeholder_says_so(client: TestClient, base: Path, raw: str | None) -> None:
    seed_job(base, fingerprint="p2", raw_jd_text=raw)
    html = _page(client)
    details = _posting_details(html)
    assert decide.NO_POSTING in details
    assert "<pre" not in details
    assert "ERROR fetching" not in html and "[No description available]" not in html


def test_the_posting_text_is_escaped(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="p3", raw_jd_text="<script>alert(1)</script> " + LONG_POSTING)
    html = _page(client)
    assert "&lt;script&gt;" in html
    assert "<script>alert" not in html


def test_open_the_job_page_keeps_the_deck_place(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="p4", raw_jd_text=LONG_POSTING)
    html = _page(client, "?n=2&skip=x1")
    links = re.findall(r'<a href="([^"]*)">' + re.escape(decide.OPEN_JOB_PAGE) + "</a>", html)
    assert links == ["/jobs/p4/?from=decide&amp;n=2&amp;skip=x1"]
    under = re.search(r'<div class="under">.*?</div>', html, re.DOTALL)
    assert under is not None and decide.OPEN_JOB_PAGE in under.group(0)
    # The label is no longer a link of its own: it is the summary of the posting.
    assert not re.search(r"<a [^>]*>" + re.escape(decide.READ_POSTING) + "</a>", html)


# ── facts ──────────────────────────────────────────────────────────────────────


def test_the_card_facts(client: TestClient, base: Path) -> None:
    seed_job(
        base,
        fingerprint="s9",
        title="Dock Lead",
        company="Harbor Freight Co-op",
        relevance_score=9,
        created_at="2026-03-18T14:00:00+00:00",
        comp_estimate="About 60,000 a year",
        known_contacts="Sam Rivers (Shift Lead)",
        strengths_alignment="Ran receiving for two sites.",
    )
    sib = seed_job(base, fingerprint="old", title="Dock Supervisor", company="Harbor Freight Co-op", stage="applied")
    add_stage(base, sib, "applied", at="2026-03-08 15:00:00", old="scored")
    html = _page(client)
    text = _text(html)
    assert "Found 2 days ago" in text
    assert "About 60,000 a year" in text
    assert "People you know" in text and "Sam Rivers" not in html
    assert "Why it matched." in text and "Ran receiving for two sites." in text
    assert "You applied here before: Dock Supervisor, 12 days ago." in text
    assert 'href="/jobs/s9/?from=decide&amp;n=0"' in html and "Read the posting" in text
    assert "Springfield" in text and "Hybrid" in text
    assert "1 person" not in text and "Found 10 days ago" not in text
    _no_codes(html)


# ── Hide jobs like this ────────────────────────────────────────────────────────


def test_the_hide_sheet_returns_to_the_deck(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client, "?n=1&skip=zz1")
    m = re.search(r'<dialog class="sheet" id="hide-like-this".*?</dialog>', html, re.DOTALL)
    assert m is not None
    sheet = m.group(0)
    forms = re.findall(r"<form method=\"post\".*?</form>", sheet, re.DOTALL)
    assert len(forms) == 2
    for form in forms:
        assert 'action="/jobs/s9/hide-like-this"' in form
        assert 'name="next" value="decide"' in form and 'name="n" value="1"' in form
        assert 'name="skip" value="zz1"' in form
        assert 'name="n" value="0"' not in form
    assert job_actions.HIDE_LABEL in _text(html)


def test_after_a_hide_the_same_card_shows_and_the_count_stays(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_three(base)
    written: list[str] = []
    monkeypatch.setattr(config_loader, "profile_excluded_category_present", lambda _s: False)
    monkeypatch.setattr(config_loader, "append_profile_excluded_category", written.append)
    r = client.post(
        "/jobs/s9/hide-like-this",
        data={"choice": "describe", "sentence": "night shifts", "next": "decide", "n": "0"},
    )
    assert r.status_code == 303 and r.headers["location"] == "/decide/?n=0&done=hidden"
    assert written == ["night shifts"]
    html = _page(client, "?n=0&done=hidden")
    text = _text(html)
    assert "Dock Lead" in text and "1 of 2" in text
    assert "findajob will hide jobs like this from now on." in text
    assert "2 of 2" not in text
    _no_codes(html)


# ── notices ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("?action_error=spend_ceiling", job_actions.NOTICES["spend_ceiling"]),
        ("?action_error=moved", decide.MOVED),
        ("?action_error=interview_running", job_actions.NOTICES["interview_running"]),
        ("?action_error=hide_empty", job_actions.NOTICES["hide_empty"]),
        ("?action_error=hide_pattern", job_actions.NOTICES["hide_pattern"]),
        ("?action_error=hide_failed", job_actions.NOTICES["hide_failed"]),
        ("?action_error=hide_no_section", job_actions.NOTICES["hide_no_section"]),
        ("?done=hidden", job_actions.DONE_NOTICES["hidden"]),
        ("?done=queued", decide.QUEUED),
    ],
)
def test_each_known_notice_shows_its_sentence(client: TestClient, base: Path, query: str, words: str) -> None:
    _seed_three(base)
    html = _page(client, query)
    assert words in _text(html)
    assert 'role="status"' in _main(html)
    assert job_actions.NOTICES["stale"] not in html
    # Only the budget notice carries the "See spending" button (#1406).
    buttons = re.findall(r'<a class="btn[^"]*" href="/spending/"[^>]*>([^<]*)</a>', html)
    assert buttons == (["See spending"] if "spend_ceiling" in query else [])
    _no_codes(html)


@pytest.mark.parametrize(
    "query",
    [
        "?action_error=stale",
        "?action_error=prep_running",
        "?action_error=queue_full",
        "?action_error=sent_kept",
        "?action_error=undo_expired",
        "?action_error=free_drafts",
        "?action_error=%3Cb%3Ex%3C%2Fb%3E",
        "?done=applied",
        "?done=%3Cb%3Ex%3C%2Fb%3E",
    ],
)
def test_any_other_code_shows_nothing_and_is_never_echoed(client: TestClient, base: Path, query: str) -> None:
    _seed_three(base)
    html = _page(client, query)
    main = _main(html)
    assert "job-notice" not in main and 'role="status"' not in main
    assert "<b>x</b>" not in html and "&lt;b&gt;" not in html
    for words in (*job_actions.NOTICES.values(), decide.MOVED, job_actions.TOAST_APPLIED):
        assert words not in html
    assert "Dock Lead" in _text(html)


def test_a_free_mode_refusal_shows_the_live_sentence(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_three(base)
    monkeypatch.setattr(
        "findajob.web.routes.materials.launch_refusal",
        lambda kind, **_kw: "The free limit for research is used up today." if kind == "prep" else None,
    )
    html = _page(client, "?action_error=free_prep")
    assert "The free limit for research is used up today." in _text(html)
    monkeypatch.setattr("findajob.web.routes.materials.launch_refusal", lambda kind, **_kw: None)
    lifted = _page(client, "?action_error=free_prep")
    assert "free limit" not in lifted and "job-notice" not in _main(lifted)


# ── interrupted research ───────────────────────────────────────────────────────


def test_an_interrupted_research_says_so(client: TestClient, base: Path) -> None:
    job_id = seed_job(
        base, fingerprint="s9", title="Dock Lead", relevance_score=9, stage_updated="2026-03-12T10:00:00+00:00"
    )
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind, status, started_at, finished_at) "
            "VALUES (?, 'prep', 'failed', '2026-03-12 11:00:00', '2026-03-12 11:05:00')",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    html = _page(client)
    assert "Research stopped before it finished." in _text(html)
    assert "Your drafts stopped" not in html
    assert 'action="/jobs/s9/research"' in html
    _no_codes(html)


def test_a_fresh_job_says_nothing_about_stopping(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client)
    assert "Research stopped" not in html
    assert "Dock Lead" in html


# ── where the page lives ───────────────────────────────────────────────────────


def test_the_page_is_behind_the_onboarding_guard(tmp_path: Path) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    r = TestClient(app).get("/decide/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"].endswith("/onboarding/")
    assert "Done for now" not in r.text


def test_the_page_is_linked_from_next_steps_and_marks_its_top_bar_item(client: TestClient, base: Path) -> None:
    """Next steps (home) holds the one way in, "Start deciding"; the deck lights the Next steps item."""
    _seed_three(base)
    for path in ("/", "/next/"):
        r = client.get(path, follow_redirects=True)
        assert r.status_code == 200, path
        assert re.search(r'<a [^>]*href="/decide/"[^>]*>Start deciding</a>', _main(r.text)), path
    deck = _page(client)
    assert re.search(r'<a [^>]*href="/next/"[^>]*aria-current="page"[^>]*>Next steps</a>', deck)
    # The top bar itself lists no deck link: the deck belongs to the Next steps item.
    assert 'href="/decide/' not in deck.split("<main")[0]


def test_the_top_and_bottom_links(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _main(_page(client))
    assert re.search(r'<a [^>]*href="/next/"[^>]*>← Done for now</a>', html)
    assert not re.search(r'<a [^>]*href="/"[^>]*>← Done for now</a>', html)
    assert re.search(r'<a [^>]*href="/jobs/\?view=new"[^>]*>See all as a list</a>', html)
    assert 'href="/board/dashboard"' not in html
    assert decide.KEYS_LINE in visible_text(html) and ">Skip</a>" in html
    assert 'href="/board/"' not in html


class _Refs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name in ("src", "href", "action") and value is not None:
                self.refs.append((tag, name, value))


def test_the_page_uses_the_new_layout_and_loads_nothing_from_another_origin(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client)
    assert "tailwind" not in html.lower()
    assert "/static/ui.css" in html
    parser = _Refs()
    parser.feed(html)
    assert parser.refs
    for tag, name, url in parser.refs:
        assert (url.startswith("/") and not url.startswith("//")) or url.startswith("#"), (tag, name, url)
    assert 'style="' not in _main(html)


# ── Task 5 review follow-ups ───────────────────────────────────────────────────


def _flat(html: str) -> str:
    """Tags removed with NO separator, so a missing space between a label and its subtitle shows."""
    return " ".join(re.sub(r"<[^>]+>", "", html).split())


def test_each_button_label_and_its_subtitle_read_as_two_words(client: TestClient, base: Path) -> None:
    """M1: the accessible name is "Research it findajob writes a briefing", not "Research itfindajob…"."""
    _seed_three(base)
    html = _page(client)
    research = _flat(_form(html, "decide-research"))
    later = _flat(_form(html, "decide-later"))
    summary = re.search(r'<details id="decide-pass".*?</summary>', html, re.DOTALL)
    assert summary is not None
    assert "Research it findajob writes a briefing" in research
    assert "Later keep it for another day" in later
    assert "Pass tell findajob why" in _flat(summary.group(0))
    flat = _flat(_main(html))
    assert "itfindajob" not in flat and "Laterkeep" not in flat and "Passtell" not in flat


def _seed_three_matches(base: Path) -> None:
    """Three jobs in the queue, best first: a 9, an 8 and a 7."""
    seed_job(base, fingerprint="m9", title="Dock Lead", company="Harbor Freight Co-op", relevance_score=9)
    seed_job(base, fingerprint="m8", title="Yard Coordinator", company="Lakeside Supply", relevance_score=8)
    seed_job(base, fingerprint="m7", title="Inventory Planner", company="Riverbend Grocers", relevance_score=7)


def test_the_next_preview_skips_a_skipped_job(client: TestClient, base: Path) -> None:
    """M2: with the middle job skipped, Next names the third job, not the second."""
    _seed_three_matches(base)
    text = _text(_page(client, "?skip=m8"))
    assert "Dock Lead" in text
    assert "Next: Inventory Planner · Riverbend Grocers" in text
    assert "Yard Coordinator" not in text


def test_the_next_preview_has_no_dot_without_a_company(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="s9", title="Dock Lead", company="Harbor Freight Co-op", relevance_score=9)
    seed_job(base, fingerprint="g7", title="Inventory Planner", company="", relevance_score=7)
    html = _page(client)
    preview = re.search(r'<p class="next-up[^"]*">(.*?)</p>', html, re.DOTALL)
    assert preview is not None
    words = " ".join(preview.group(1).split())
    assert words == "Next: Inventory Planner"
    assert "·" not in words


def test_skipping_every_job_shows_the_skipped_end(client: TestClient, base: Path) -> None:
    """M3: a skip list that covers the whole queue is a 200 with the skipped end and no card."""
    _seed_three(base)
    html = _page(client, "?n=2&skip=s9&skip=g7")
    text = _text(html)
    assert "You skipped 2 jobs." in text and decide.GO_BACK in text
    assert 'id="decide-card"' not in html
    assert "That's everything" not in text and "of 2" not in text
    _no_codes(html)


def test_at_the_skip_cap_skip_still_moves_on(client: TestClient, base: Path) -> None:
    """M4: with 200 skips already, Skip keeps the NEWEST 200, so the current job is always among them."""
    from findajob.web.return_to import MAX_SKIPS

    _seed_three(base)
    old = [f"x{i:03d}" for i in range(MAX_SKIPS)]
    query = "?n=5&" + "&".join(f"skip={s}" for s in old)
    html = _page(client, query)
    assert "Dock Lead" in _text(html)
    m = re.search(r'id="decide-skip" href="([^"]*)"', html)
    assert m is not None
    url = m.group(1).replace("&amp;", "&")
    skips = re.findall(r"skip=([^&]+)", url)
    assert len(skips) == MAX_SKIPS
    assert skips[-1] == "s9" and "x000" not in skips and "x001" in skips
    following = _page(client, url.removeprefix("/decide/"))
    assert "Inventory Planner" in _text(following)
    assert "Dock Lead" not in _text(following)


# ── the end, the first run, searching, and Search now (Task 6) ────────────────


@pytest.fixture()
def schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """A nightly search at 9 PM, and 'now' fixed at 10 AM on the fixed 'today'."""
    from findajob.web.routes import decide as decide_route

    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", "0 21 * * *")
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "true")
    monkeypatch.setattr(decide_route, "_now", lambda: datetime(2026, 3, 20, 10, 0))


def _search_form(html: str) -> str | None:
    m = re.search(r'<form[^>]*action="/board/trigger-triage".*?</form>', html, re.DOTALL)
    return m.group(0) if m else None


def _seed_out_of_queue(base: Path) -> None:
    """Jobs exist, none of them in the queue (a Fair match and one the user passed on)."""
    seed_job(base, fingerprint="f6", title="Fleet Clerk", company="Lakeside Supply", relevance_score=6)
    seed_job(base, fingerprint="r9", title="Dock Lead", stage="rejected", relevance_score=9)


def test_the_end_says_when_the_next_search_runs(client: TestClient, base: Path, schedule: None) -> None:
    _seed_out_of_queue(base)
    html = _page(client)
    text = _text(html)
    assert "That's everything for now. The next search runs tonight at 9:00 PM." in text
    form = _search_form(html)
    assert form is not None and 'method="post"' in form
    assert 'name="next" value="decide"' in form and "Search now" in form
    assert 'name="n"' not in form and 'name="skip"' not in form  # Search now restarts the session
    assert "1 of" not in text and "Triage" not in text and 'id="decide-card"' not in html
    assert "Your first search" not in text
    _no_codes(html)


def test_the_first_run_says_the_first_search_has_not_run(client: TestClient, base: Path, schedule: None) -> None:
    html = _page(client)
    text = _text(html)
    assert "Your first search hasn't run yet. It runs tonight at 9:00 PM." in text
    assert _search_form(html) is not None and "Search now" in text
    assert "That's everything" not in text
    _no_codes(html)


def test_with_no_schedule_both_sentences_stop_at_the_first_full_stop(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "false")
    first = _text(_page(client))
    assert "Your first search hasn't run yet." in first
    assert "It runs" not in first and "None" not in first
    _seed_out_of_queue(base)
    end = _text(_page(client))
    assert "That's everything for now." in end
    assert "The next search" not in end and "None" not in end


def test_while_a_search_runs_the_page_says_so(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob.web.routes import decide as decide_route

    _seed_out_of_queue(base)
    monkeypatch.setattr(decide_route, "is_currently_running", lambda slug, root: slug == "triage")
    html = _page(client)
    text = _text(html)
    assert decide.SEARCHING in text
    assert _search_form(html) is None and "Search now" not in text
    assert "That's everything" not in text
    _no_codes(html)


def test_a_search_running_on_the_first_run_says_searching(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob.web.routes import decide as decide_route

    monkeypatch.setattr(decide_route, "is_currently_running", lambda slug, root: True)
    text = _text(_page(client))
    assert decide.SEARCHING in text
    assert "Your first search" not in text


def test_a_disabled_search_tile_offers_no_search_now(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses

    from findajob.web.cron_registry import CRON_TILES_BY_SLUG

    monkeypatch.setitem(CRON_TILES_BY_SLUG, "triage", dataclasses.replace(CRON_TILES_BY_SLUG["triage"], enabled=False))
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "false")
    _seed_out_of_queue(base)
    html = _page(client)
    text = _text(html)
    assert "That's everything for now." in text
    assert _search_form(html) is None and "Search now" not in text


def test_the_skipped_end_wins_over_a_running_search(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everything left was skipped: "Go back to them" stays reachable even while a search runs."""
    from findajob.web.routes import decide as decide_route

    _seed_three(base)
    monkeypatch.setattr(decide_route, "is_currently_running", lambda slug, root: True)
    html = _page(client, "?n=2&skip=s9&skip=g7")
    text = _text(html)
    assert "You skipped 2 jobs." in text
    assert re.search(r'<a [^>]*href="/decide/"[^>]*>Go back to them</a>', html)
    assert decide.SEARCHING not in text and "That's everything" not in text
    _no_codes(html)


def test_one_skipped_job_reads_singular(client: TestClient, base: Path, schedule: None) -> None:
    seed_job(base, fingerprint="s9", title="Dock Lead", relevance_score=9)
    text = _text(_page(client, "?n=1&skip=s9"))
    assert "You skipped 1 job." in text and "1 jobs" not in text


def test_skips_of_jobs_that_left_the_queue_are_the_plain_end(client: TestClient, base: Path, schedule: None) -> None:
    _seed_out_of_queue(base)
    text = _text(_page(client, "?n=3&skip=gone1&skip=gone2"))
    assert "That's everything for now." in text
    assert "You skipped" not in text


def test_search_now_reaches_the_searching_state(
    client: TestClient,
    base: Path,
    schedule: None,
    popen_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from findajob.web.routes import decide as decide_route

    _seed_out_of_queue(base)
    form = _search_form(_page(client))
    assert form is not None
    r = client.post("/board/trigger-triage", data={"next": "decide"})
    assert r.status_code == 303
    assert r.headers["location"] == "/decide/"
    assert len(popen_calls) == 1 and popen_calls[0][1].endswith("scripts/triage.py")
    monkeypatch.setattr(decide_route, "is_currently_running", lambda slug, root: True)
    html = _page(client)
    assert decide.SEARCHING in _text(html)
    assert _search_form(html) is None


def _refused(client: TestClient) -> str:
    r = client.post("/board/trigger-triage", data={"next": "decide"})
    assert r.status_code == 303
    return r.headers["location"]


def test_search_now_with_the_budget_used_up(
    client: TestClient, base: Path, schedule: None, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    _seed_out_of_queue(base)
    refusal = SimpleNamespace(current_sum_usd=12.5, ceiling_usd=10.0)
    monkeypatch.setattr("findajob.web.cron_dispatch.check_launch_gate", lambda conn: refusal)
    location = _refused(client)
    assert location == "/decide/?action_error=spend_ceiling"
    assert popen_calls == []
    html = _page(client, location.removeprefix("/decide/"))
    text = _text(html)
    assert "Your monthly budget is used up." in text
    assert re.findall(r'<a class="btn[^"]*" href="/spending/"[^>]*>([^<]*)</a>', html) == ["See spending"]
    assert "$" not in text and "12.50" not in html
    _no_codes(html)


def test_search_now_refused_by_free_mode_shows_the_live_sentence(
    client: TestClient, base: Path, schedule: None, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    sentence = "The free limit for searching is used up today."

    def refuse(kind: str, **_kw: object) -> str | None:
        return sentence if kind == "triage" else None

    _seed_out_of_queue(base)
    monkeypatch.setattr("findajob.web.cron_dispatch.launch_refusal", refuse)
    monkeypatch.setattr("findajob.web.routes.materials.launch_refusal", refuse)
    location = _refused(client)
    assert location == "/decide/?action_error=free_search"
    assert popen_calls == []
    text = _text(_page(client, "?action_error=free_search"))
    assert sentence in text and decide.SEARCH_FAILED not in text
    monkeypatch.setattr("findajob.web.routes.materials.launch_refusal", lambda kind, **_kw: None)
    lifted = _page(client, "?action_error=free_search")
    assert sentence not in lifted and "job-notice" not in _main(lifted)


def test_search_now_while_a_search_runs_goes_to_the_searching_state(
    client: TestClient, base: Path, schedule: None, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("findajob.web.cron_dispatch.is_currently_running", lambda slug, root: True)
    monkeypatch.setattr("findajob.web.routes.board_actions.is_currently_running", lambda slug, root: True)
    assert _refused(client) == "/decide/"
    assert popen_calls == []


def test_search_now_with_a_disabled_tile_says_it_could_not_start(
    client: TestClient, base: Path, schedule: None, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disabled tile is search_failed, even while free mode would also refuse."""
    import dataclasses

    from findajob.web.cron_registry import CRON_TILES_BY_SLUG

    monkeypatch.setitem(CRON_TILES_BY_SLUG, "triage", dataclasses.replace(CRON_TILES_BY_SLUG["triage"], enabled=False))
    monkeypatch.setattr("findajob.web.cron_dispatch.launch_refusal", lambda kind, **_kw: "refused")
    location = _refused(client)
    assert location == "/decide/?action_error=search_failed"
    assert popen_calls == []
    _seed_out_of_queue(base)
    text = _text(_page(client, "?action_error=search_failed"))
    assert decide.SEARCH_FAILED in text and "refused" not in text


def test_search_now_when_the_launch_fails_says_it_could_not_start(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_kw: object) -> None:
        raise OSError("no such file")

    monkeypatch.setattr(actions.subprocess, "Popen", boom)
    location = _refused(client)
    assert location == "/decide/?action_error=search_failed"
    html = _page(client, "?action_error=search_failed")
    assert decide.SEARCH_FAILED in _text(html) and "no such file" not in html


# ── keyboard shortcuts and notice stripping (Task 7) ───────────────────────────

_DECIDE_JS = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web" / "static" / "decide.js"


def test_the_page_loads_decide_js_and_the_keys_have_their_targets(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client)
    assert '<script src="/static/decide.js" defer></script>' in html
    assert "/static/job_page.js" not in html
    research = _form(html, "decide-research")
    later = _form(html, "decide-later")
    assert 'aria-keyshortcuts="r"' in research and 'aria-keyshortcuts="l"' not in research
    assert 'aria-keyshortcuts="l"' in later and 'aria-keyshortcuts="r"' not in later
    assert re.search(r'<details id="decide-pass"[^>]*>\s*<summary[^>]*aria-keyshortcuts="p"', html)
    assert re.search(r'<a id="decide-skip" href="[^"]+" aria-keyshortcuts="ArrowRight">', html)
    assert 'id="decide-research"' not in _form(html, "decide-later")


def test_the_keys_line_hides_on_a_phone_and_skip_stays(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _page(client)
    assert re.search(r'<span class="muted deck-keys">r research', html)
    assert 'id="decide-skip"' in html and "deck-keys" not in re.search(r"<a id=\"decide-skip\"[^>]*>", html).group(0)  # type: ignore[union-attr]
    css = (_DECIDE_JS.parent / "ui.css").read_text()
    m = re.search(r"@media \(max-width: 760px\) \{[^@]*?\.deck-keys \{\s*display: none;", css)
    assert m is not None


def test_decide_js_guards_and_targets() -> None:
    js = _DECIDE_JS.read_text()
    for needle in (
        "defaultPrevented",
        "e.repeat",
        '[contenteditable]:not([contenteditable="false"])',
        "ctrlKey",
        "metaKey",
        "altKey",
        "input, textarea, select",
        "[contenteditable]",
        "dialog[open]",
        "requestSubmit",
        "replaceState",
        "decide-research",
        "decide-later",
        "decide-pass",
        "decide-skip",
    ):
        assert needle in js, needle
    # Each key does nothing when its element is missing.
    assert js.count("if (!form) return;") == 1 and "if (!pass) return;" in js and "if (!skip" in js
    # The address bar keeps its own path: no pushState, no hx-push-url.
    assert "pushState" not in js and "hx-push-url" not in js
    assert "key === 's'" not in js and "key === '/'" not in js  # no key for Search


def test_decide_js_strips_only_the_two_notice_codes() -> None:
    js = _DECIDE_JS.read_text()
    assert js.count("['action_error', 'done']") == 1
    lists = re.findall(r"\[('[a-z_]+'(?:, '[a-z_]+')*)\]\.forEach", js)
    assert lists == ["'action_error', 'done'"]
    for kept in ("'skip'", "'n'"):
        assert kept not in lists[0]


# ── a free-mode refusal is read from the refusal itself (M1) ───────────────────


def test_a_free_mode_refusal_is_free_search_whatever_the_state_is_now() -> None:
    """The 409 that carries the toast header is free mode's own; no state re-read can change it."""
    from fastapi import HTTPException

    from findajob.web.launch_refusal import free_mode_refusal
    from findajob.web.routes import board_actions

    refusal = free_mode_refusal("The free limit for searching is used up today.")
    # The search tile is on, none is running and free mode has since lifted: still the free-mode notice.
    assert board_actions._search_refusal_code(refusal, Path("/nonexistent-base")) == "free_search"
    # Any other 409 is read from the state: no header means free mode did not refuse.
    other = HTTPException(status_code=409, detail="'triage' is already running — retry after current run finishes")
    assert board_actions._search_refusal_code(other, Path("/nonexistent-base")) != "free_search"
    assert board_actions._search_refusal_code(HTTPException(status_code=402, detail="x"), Path("/x")) == "spend_ceiling"
    assert board_actions._search_refusal_code(HTTPException(status_code=500, detail="x"), Path("/x")) == "search_failed"


def test_a_free_mode_refusal_wins_over_a_search_that_started_since(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Free mode refused the launch; a search that appears right after must not turn it into 'searching'."""
    from findajob.web.routes import board_actions

    seen: list[str] = []

    def refuse(kind: str, **_kw: object) -> str | None:
        seen.append(kind)
        return "The free limit for searching is used up today." if kind == "triage" else None

    monkeypatch.setattr("findajob.web.cron_dispatch.launch_refusal", refuse)
    # After the refusal, a search is reported as running (a race); the answer must still be free_search.
    monkeypatch.setattr(board_actions, "is_currently_running", lambda slug, root: True)
    monkeypatch.setattr("findajob.web.cron_dispatch.is_currently_running", lambda slug, root: False)
    r = client.post("/board/trigger-triage", data={"next": "decide"})
    assert r.status_code == 303
    assert r.headers["location"] == "/decide/?action_error=free_search"
    assert seen == ["triage"]


# ── the search pause (#1467) ───────────────────────────────────────────────────


def _pause(base: Path) -> Path:
    path = base / "config" / "search_pause.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text('{"paused_since": "2026-03-01T00:00:00+00:00"}\n', encoding="utf-8")
    return path


def test_a_paused_end_says_so_and_offers_no_search_now(client: TestClient, base: Path, schedule: None) -> None:
    from findajob.web import pause_words

    _seed_out_of_queue(base)
    _pause(base)
    html = _page(client)
    text = _text(html)
    assert pause_words.DECK_END in text
    assert _search_form(html) is None and "Search now" not in text
    assert "The next search runs" not in text


def test_a_paused_first_run_says_it_waits_for_resume(client: TestClient, base: Path, schedule: None) -> None:
    from findajob.web import pause_words

    _pause(base)
    html = _page(client)
    text = _text(html)
    assert pause_words.FIRST_RUN in text
    assert _search_form(html) is None and "Search now" not in text


def test_the_pause_notice_shows_while_paused_and_not_after_resume(client: TestClient, base: Path) -> None:
    from findajob.web import pause_words

    path = _pause(base)
    assert pause_words.REFUSED_DECK in _text(_page(client, "?action_error=search_paused"))
    path.unlink()
    assert pause_words.REFUSED_DECK not in _page(client, "?action_error=search_paused")


def test_a_running_search_still_wins_over_the_paused_end(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob.web.routes import decide as decide_route

    _seed_out_of_queue(base)
    _pause(base)
    monkeypatch.setattr(decide_route, "is_currently_running", lambda slug, root: slug == "triage")
    assert decide.SEARCHING in _text(_page(client))
