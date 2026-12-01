"""The decide page, ``GET /decide/`` (#1402, Task 5): the card, the choices, the chips, the notices and skip.

Every job here is fictional. The page posts each choice to the job page's own route with
``next=decide``, the current ``n`` and every ``skip``; skip is a plain link and writes nothing.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date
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
    assert 'href="/jobs/d1/"' in html and "Read the posting" in html
    assert "decide-research" not in html and "decide-later" not in html and "decide-pass" not in html
    assert "/jobs/d1/research" not in html and "/jobs/d1/pass" not in html
    assert job_actions.HIDE_LABEL not in html and "/hide-like-this" not in html
    assert decide.KEYS_LINE not in _text(html)
    _no_codes(html)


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
    assert 'href="/jobs/s9/"' in html and "Read the posting" in text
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
        ("?action_error=queue_full", job_actions.NOTICES["queue_full"]),
        ("?action_error=spend_ceiling", job_actions.NOTICES["spend_ceiling"]),
        ("?action_error=moved", decide.MOVED),
        ("?action_error=hide_empty", job_actions.NOTICES["hide_empty"]),
        ("?action_error=hide_pattern", job_actions.NOTICES["hide_pattern"]),
        ("?action_error=hide_failed", job_actions.NOTICES["hide_failed"]),
        ("?action_error=hide_no_section", job_actions.NOTICES["hide_no_section"]),
        ("?done=hidden", job_actions.DONE_NOTICES["hidden"]),
    ],
)
def test_each_known_notice_shows_its_sentence(client: TestClient, base: Path, query: str, words: str) -> None:
    _seed_three(base)
    html = _page(client, query)
    assert words in _text(html)
    assert 'role="status"' in _main(html)
    assert job_actions.NOTICES["stale"] not in html
    _no_codes(html)


@pytest.mark.parametrize(
    "query",
    [
        "?action_error=stale",
        "?action_error=prep_running",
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


def test_the_page_is_linked_from_nowhere_yet(client: TestClient, base: Path) -> None:
    _seed_three(base)
    for path in ("/", "/board/dashboard", "/board/review", "/tools/", "/jobs/s9/"):
        r = client.get(path, follow_redirects=True)
        assert r.status_code == 200, path
        assert 'href="/decide/' not in r.text, path
    shell = Path(__file__).resolve().parents[1] / "src" / "findajob" / "web" / "templates" / "ui" / "base.html"
    source = shell.read_text(encoding="utf-8")
    assert "/decide/" not in source
    assert '"/board/dashboard"' in source  # the nav list is where the test looks


def test_the_top_and_bottom_links(client: TestClient, base: Path) -> None:
    _seed_three(base)
    html = _main(_page(client))
    assert re.search(r'<a [^>]*href="/"[^>]*>← Done for now</a>', html)
    assert re.search(r'<a [^>]*href="/board/dashboard"[^>]*>See all as a list</a>', html)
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
