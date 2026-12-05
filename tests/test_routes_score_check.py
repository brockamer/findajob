"""GET /board/score-check/: "Do higher scores lead to interviews?" (#1339).

The page shows one sentence from the score the board shows, and the numbers
under a collapsed Details. It never shows the AI-score or would-score checks
(nothing of the learning trial appears on the board while it is in shadow).
"""

from __future__ import annotations

import html
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.calibration import DEFAULT_PARAMS, Band, Bands, ScoreCheck, score_check
from findajob.onboarding import mark_complete
from findajob.web import learned
from findajob.web.app import create_app
from findajob.web.routes import router
from findajob.web.routes import score_check as score_check_route
from findajob.web.routes.score_check import (
    BAND_WORDS,
    HEADING,
    HEADLINES,
    PAGE_TITLE,
    SCOPE_LINE,
    TITLE,
    band_line,
    band_row,
    waiting_line,
)
from tests.conftest import init_test_db
from tests.plain_copy import assert_plain

_YES = "Yes — your higher-scored jobs have led to more interviews."
_NO_CLEAR = (
    "No clear difference yet — so far, higher-scored jobs haven't clearly led to more interviews "
    "than lower-scored ones."
)
_OPPOSITE = "Not so far — your lower-scored jobs have led to more interviews."
_NOT_ENOUGH = (
    "Not enough answers yet. This fills in as more of your applications get a reply, or go 30 days without one."
)


def _make_client(tmp_path: Path, *, onboarded: bool = True) -> tuple[sqlite3.Connection, TestClient]:
    db_path = tmp_path / "pipeline.db"
    init_test_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    companies = tmp_path / "companies"
    companies.mkdir()
    if onboarded:
        mark_complete(tmp_path)
    client = TestClient(
        create_app(companies_root=companies, db_path=db_path, base_root=tmp_path),
        follow_redirects=False,
    )
    return conn, client


@pytest.fixture
def env(tmp_path):
    conn, client = _make_client(tmp_path)
    yield conn, client
    conn.close()


def _job(conn, jid, stage, relevance, llm=None):
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, "
        "relevance_score, llm_relevance_score, shadow_adjustment) "
        "VALUES (?, ?, ?, 'Widget Program Lead', 'Acme', 'manual', ?, ?, ?, 0)",
        (jid, f"fp-{jid}", f"https://example.com/{jid}", stage, relevance, llm),
    )


def _stage(conn, jid, old, new, days_ago):
    at = (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
        "VALUES (?, 'stage', ?, ?, ?, 'system')",
        (jid, old, new, at),
    )


def _no_reply(conn, jid, relevance, llm):
    _job(conn, jid, "applied", relevance, llm)
    _stage(conn, jid, "materials_drafted", "applied", 60)


def _interview(conn, jid, relevance, llm=5):
    _job(conn, jid, "interview", relevance, llm)
    _stage(conn, jid, "applied", "interview", 20)


def _offer(conn, jid, relevance, llm=5):
    _job(conn, jid, "offer", relevance, llm)
    _stage(conn, jid, "applied", "offer", 20)


def _seed_population(conn) -> None:
    """40 decided jobs. The shown score trends up with interviews; the AI score trends down."""
    llm_for_no_reply = iter([7, 8, 9] * 11)
    n = 0

    def nr(relevance):
        nonlocal n
        n += 1
        _no_reply(conn, f"nr{n}", relevance, next(llm_for_no_reply))

    for _ in range(10):
        nr(5)
    for rel, interviews in ((7, 1), (8, 1)):
        for _ in range(9):
            nr(rel)
        for i in range(interviews):
            _interview(conn, f"iv{rel}-{i}", rel)
    for _ in range(5):
        nr(9)
    for i in range(4):
        _interview(conn, f"iv9-{i}", 9)
    _offer(conn, "of9", 9)
    conn.commit()


def _page_text(page: str) -> str:
    match = re.search(r"<!-- score-check -->(.*?)<!-- /score-check -->", page, re.DOTALL)
    assert match, "score-check marker not found"
    fragment = re.sub(r'\sclass="[^"]*"', "", match.group(1))
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip())


def test_headlines_are_the_agreed_text():
    assert HEADLINES == {
        "yes": _YES,
        "no_clear_difference": _NO_CLEAR,
        "opposite": _OPPOSITE,
        "not_enough": _NOT_ENOUGH,
    }
    assert TITLE == "Do higher scores lead to interviews?"
    assert SCOPE_LINE == (
        "This counts the jobs you applied to that have an answer: an interview, an offer, a rejection, "
        "or no reply after 30 days. It uses only findajob's own records and sends nothing anywhere."
    )


def test_band_line_singulars_and_rounding():
    assert (
        band_line(Band(label="8", index=2, jobs=1, interviews=1, offers=1, readable=True))
        == "Scored 8: 1 job with an answer · 1 interview (100%) · 1 offer (100%)"
    )
    assert (
        band_line(Band(label="8", index=2, jobs=8, interviews=1, offers=0, readable=True))
        == "Scored 8: 8 jobs with an answer · 1 interview (13%) · 0 offers (0%)"
    )
    assert (
        band_line(Band(label="9–10", index=3, jobs=12, interviews=5, offers=1, readable=True))
        == "Scored 9–10: 12 jobs with an answer · 5 interviews (42%) · 1 offer (8%)"
    )
    assert (
        band_line(Band(label="7", index=1, jobs=3, interviews=1, offers=0, readable=False))
        == "Scored 7: Not enough decided jobs yet"
    )


def test_waiting_line_forms():
    assert waiting_line(0) is None
    assert waiting_line(1) == "Still waiting to hear on 1 application."
    assert waiting_line(6) == "Still waiting to hear on 6 applications."


def test_page_on_empty_db_says_not_enough(env):
    _conn, client = env
    r = client.get("/board/score-check/")
    assert r.status_code == 200
    text = _page_text(r.text)
    assert HEADING in text
    assert _NOT_ENOUGH in text
    assert SCOPE_LINE in text
    assert "Details" in text
    assert text.count("not enough answers yet.") == 4
    assert "Still waiting" not in text


def test_page_follows_relevance_score_not_the_trial(env):
    conn, client = env
    _seed_population(conn)
    text = _page_text(client.get("/board/score-check/").text)
    assert learned.VERDICT_SENTENCES["yes"] in text
    assert "Not so far" not in text
    # The data the page must not show really disagrees with the shown score.
    check = score_check(conn)
    assert check.relevance.verdict == "yes"
    assert check.llm_score.verdict == "opposite"
    assert check.would_score.verdict == "opposite"


def test_page_details_rows(env):
    conn, client = env
    _seed_population(conn)
    _job(conn, "wait1", "applied", 8, 8)
    _stage(conn, "wait1", "materials_drafted", "applied", 3)
    conn.commit()
    text = _page_text(client.get("/board/score-check/").text)
    for line in (
        "Weak or fair matches: 0 of 10 led to an interview, 0 to an offer.",
        "Good matches: 1 of 10 led to an interview, 0 to an offer.",
        "Strong matches: 1 of 10 led to an interview, 0 to an offer.",
        "Very strong matches: 5 of 10 led to an interview, 1 to an offer.",
        "Still waiting to hear on 1 application.",
    ):
        assert line in text


def test_page_has_no_trial_words(env):
    conn, client = env
    _seed_population(conn)
    _job(conn, "wait1", "applied", 8, 8)
    _stage(conn, "wait1", "materials_drafted", "applied", 3)
    conn.commit()
    text = _page_text(client.get("/board/score-check/").text)
    for pattern in (
        re.compile(r"shadow|would|trial|learn|llm|evidence|adjust|loop", re.IGNORECASE),
        re.compile(r"/10"),
        re.compile(r"\d\.\d"),
        re.compile(r"(?<![\w])[+\-−]\d"),
    ):
        assert not pattern.search(text), f"copy rule {pattern.pattern!r} broken in {text!r}"


def test_page_reads_only_and_calls_no_llm(env, monkeypatch):
    conn, client = env
    _seed_population(conn)

    def _boom(*args, **kwargs):
        raise AssertionError("the score-check page must not call an LLM")

    monkeypatch.setattr("findajob.llm.openrouter.complete", _boom)

    def _state():
        counts = tuple(
            conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("jobs", "audit_log", "cost_log")
        )
        stages = conn.execute("SELECT group_concat(id||stage, ',') FROM jobs").fetchone()[0]
        return counts, stages

    before = _state()
    assert client.get("/board/score-check/").status_code == 200
    assert _state() == before


@pytest.mark.classic_pages
def test_dashboard_links_to_score_check(env):
    _conn, client = env
    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert 'href="/board/score-check/"' in r.text
    assert "Do higher scores lead to interviews?" in r.text


def test_learned_links_to_score_check(env):
    _conn, client = env
    r = client.get("/learned/")
    assert r.status_code == 200
    assert 'href="/board/score-check/"' in r.text


def test_page_needs_onboarding(tmp_path):
    conn, client = _make_client(tmp_path, onboarded=False)
    try:
        r = client.get("/board/score-check/")
        assert r.status_code == 307
        assert r.headers["location"] == "/onboarding/"
    finally:
        conn.close()


def test_route_is_get_only():
    found = [r for r in router.routes if getattr(r, "path", None) == "/board/score-check/"]
    assert found
    for route in found:
        assert route.methods == {"GET"}


def test_details_is_a_closed_disclosure_holding_rows_and_waiting_line(env):
    conn, client = env
    _seed_population(conn)
    _job(conn, "wait1", "applied", 8, 8)
    _stage(conn, "wait1", "materials_drafted", "applied", 3)
    conn.commit()
    page = client.get("/board/score-check/").text
    fragment = re.search(r"<!-- score-check -->(.*?)<!-- /score-check -->", page, re.DOTALL).group(1)
    details = re.search(
        r"<details(?![^>]*\bopen\b)[^>]*>\s*<summary[^>]*>\s*Details\s*</summary>(.*?)</details>", fragment, re.DOTALL
    )
    assert details, "Details must be a closed <details> with a 'Details' summary"
    inside = html.unescape(details.group(1))
    assert "Very strong matches:" in inside
    assert "Still waiting to hear on 1 application." in inside
    assert "Weak or fair matches" not in fragment[: details.start()]


# ── the restyled page (#1405, Task 6) ─────────────────────────────────────────

_TEMPLATES = Path(score_check_route.__file__).resolve().parents[1] / "templates"


def _band(index: int, jobs: int, interviews: int, offers: int, readable: bool = True) -> Band:
    return Band(
        label=DEFAULT_PARAMS.band_labels[index],
        index=index,
        jobs=jobs,
        interviews=interviews,
        offers=offers,
        readable=readable,
    )


def _fake_check(verdict: str, waiting: int = 0) -> ScoreCheck:
    bands = Bands(
        bands=(_band(0, 8, 0, 0), _band(1, 7, 1, 0), _band(2, 9, 2, 1), _band(3, 6, 3, 1)),
        jobs=30,
        interviews=6,
        offers=2,
        z=None,
        verdict=verdict,  # type: ignore[arg-type]
    )
    other = Bands(bands=(), jobs=0, interviews=0, offers=0, z=None, verdict="not_enough")
    return ScoreCheck(bands, other, other, waiting)


def test_band_words_cover_every_band_and_use_no_digits():
    assert len(BAND_WORDS) == len(DEFAULT_PARAMS.band_labels)
    assert BAND_WORDS == ("Weak or fair matches", "Good matches", "Strong matches", "Very strong matches")
    assert not any(ch.isdigit() for word in BAND_WORDS for ch in word)


def test_band_row_forms():
    assert band_row(_band(2, 12, 5, 1)) == "Strong matches: 5 of 12 led to an interview, 1 to an offer."
    assert band_row(_band(0, 1, 1, 1)) == "Weak or fair matches: 1 of 1 led to an interview, 1 to an offer."
    assert band_row(_band(3, 3, 1, 0, readable=False)) == "Very strong matches: not enough answers yet."


def test_page_uses_the_new_shell_and_plain_words(env):
    conn, client = env
    _seed_population(conn)
    _job(conn, "wait1", "applied", 8, 8)
    _stage(conn, "wait1", "materials_drafted", "applied", 3)
    conn.commit()
    page = client.get("/board/score-check/").text
    assert f"<title>{PAGE_TITLE}</title>" in page
    assert PAGE_TITLE == "Is the match working? - findajob"
    assert re.search(r"<h1[^>]*>\s*Is the match working\?\s*</h1>", page)
    assert 'class="ui-top"' in page
    assert "/static/ui.css" in page
    assert "tailwind" not in page.lower()
    assert 'hx-boost="true"' not in page
    assert_plain(page)
    text = _page_text(page)
    assert learned.VERDICT_SENTENCES["yes"] in text
    assert "Based on 40 applications with an answer." in text
    assert "higher-scored" not in text
    assert "Do higher scores lead to interviews?" not in page


@pytest.mark.parametrize("verdict", sorted(learned.VERDICT_SENTENCES))
def test_each_verdict_sentence_is_the_learned_page_sentence(env, monkeypatch, verdict):
    _conn, client = env
    check = _fake_check(verdict)
    monkeypatch.setattr(score_check_route, "score_check", lambda db: check)
    monkeypatch.setattr(learned, "score_check", lambda db: check)
    page = client.get("/board/score-check/").text
    text = _page_text(page)
    assert learned.VERDICT_SENTENCES[verdict] in text
    for other, sentence in learned.VERDICT_SENTENCES.items():
        if other != verdict:
            assert sentence not in text
    assert_plain(page)


def test_band_rows_sit_under_details_with_no_digit_band_label(env, monkeypatch):
    _conn, client = env
    check = _fake_check("yes", waiting=2)
    monkeypatch.setattr(score_check_route, "score_check", lambda db: check)
    monkeypatch.setattr(learned, "score_check", lambda db: check)
    page = client.get("/board/score-check/").text
    fragment = re.search(r"<!-- score-check -->(.*?)<!-- /score-check -->", page, re.DOTALL).group(1)
    details = re.search(r"<details(?![^>]*\bopen\b)[^>]*>(.*?)</details>", fragment, re.DOTALL)
    assert details
    inside = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", details.group(1))))
    for row in (
        "Weak or fair matches: 0 of 8 led to an interview, 0 to an offer.",
        "Good matches: 1 of 7 led to an interview, 0 to an offer.",
        "Strong matches: 2 of 9 led to an interview, 1 to an offer.",
        "Very strong matches: 3 of 6 led to an interview, 1 to an offer.",
        "Still waiting to hear on 2 applications.",
    ):
        assert row in inside
    outside = fragment.replace(details.group(0), "")
    assert "matches:" not in html.unescape(outside)
    for old in ("Scored", "6 or lower", "9–10"):
        assert old not in page


def test_page_links_to_learned_and_spending_from_the_top_bar(env):
    _conn, client = env
    page = client.get("/board/score-check/").text
    top_bar = page.split("<main")[0]
    assert 'href="/learned/"' in top_bar
    assert 'href="/spending/"' in top_bar


def test_old_template_stays_on_disk_for_rollback():
    assert (_TEMPLATES / "board" / "score_check.html").is_file()
    assert (_TEMPLATES / "learned" / "score_check.html").is_file()


@pytest.mark.classic_pages
def test_old_dashboard_link_is_not_boosted(env):
    """With the classic pages on (#1406 rollback switch) the old dashboard still links to the check, unboosted."""
    _conn, client = env
    page = client.get("/board/dashboard").text
    link = re.search(r'<a [^>]*href="/board/score-check/"[^>]*>', page)
    assert link, "the dashboard must still link to the score check"
    assert 'hx-boost="false"' in link.group(0)


def test_the_page_reads_the_score_check_once(tmp_path):
    """The route computes the check and hands it to match_summary: its queries run once, not twice."""
    conn, client = _make_client(tmp_path)
    try:
        _seed_population(conn)
        baseline: list[str] = []
        conn.set_trace_callback(baseline.append)
        score_check(conn)
        conn.set_trace_callback(None)
        assert baseline, "score_check ran no statement: the trace is not measuring anything"

        traced = sqlite3.connect(tmp_path / "pipeline.db", check_same_thread=False)
        traced.row_factory = sqlite3.Row
        seen: list[str] = []
        traced.set_trace_callback(seen.append)
        client.app.dependency_overrides[score_check_route.get_db] = lambda: traced
        try:
            assert client.get("/board/score-check/").status_code == 200
        finally:
            traced.set_trace_callback(None)
            traced.close()
        assert len(seen) == len(baseline)
        assert sorted(seen) == sorted(baseline)
    finally:
        conn.close()


def test_the_page_switches_at_the_calibration_threshold(env):
    """Four answered jobs in a band read "not enough answers yet."; five show the count."""
    conn, client = env
    for i in range(4):
        _no_reply(conn, f"low{i}", 5, 5)
    for i in range(5):
        _no_reply(conn, f"good{i}", 7, 7)
    conn.commit()
    text = _page_text(client.get("/board/score-check/").text)
    assert "Weak or fair matches: not enough answers yet." in text
    assert "Good matches: 0 of 5 led to an interview, 0 to an offer." in text
    assert "Weak or fair matches: 0 of 4" not in text
    assert "Good matches: not enough answers yet." not in text
    # One more answered job in the weak band tips it over the threshold.
    _no_reply(conn, "low4", 5, 5)
    conn.commit()
    text = _page_text(client.get("/board/score-check/").text)
    assert "Weak or fair matches: 0 of 5 led to an interview, 0 to an offer." in text
    assert "Weak or fair matches: not enough answers yet." not in text


def test_band_words_check_survives_python_dash_o():
    """The band-count check raises, so ``python -O`` cannot strip it."""
    import inspect

    source = inspect.getsource(score_check_route)
    assert "assert len(BAND_WORDS)" not in source
    assert "RuntimeError" in source
