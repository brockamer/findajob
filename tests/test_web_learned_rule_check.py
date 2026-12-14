"""Learned and the rules page for title rules that may hide good matches (#1474, Task 8).

The Rules in use card flags a rule that hides good matches, offers Show and Keep, and the Undo confirm
says how many good matches come back. Every job and company is fictional. Rules are set through a rules
file, never through the loader's cache.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader, user_rules
from findajob.web import learned
from findajob.web.app import create_app
from tests.job_page_seed import _connect, client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text
from tests.title_rule_seed import CATEGORY, seed_check, seed_flagged, write_rules

SHIFT = r"\bshift\s+supervisor\b"
DESK = r"\bfront\s+desk\b"
ONE_BODY = (
    "findajob will show new jobs like this again. Jobs it already hid stay hidden, "
    "except the 1 that looked like a good match: it comes back unless something else still hides it."
)
MANY_BODY = (
    "findajob will show new jobs like this again. Jobs it already hid stay hidden, "
    "except the 3 that looked like good matches: those come back unless something else still hides them."
)
PLAIN_UNDONE = "Rule undone. New jobs like this will show again."


@pytest.fixture()
def rules_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "prefilter_rules.yaml"
    monkeypatch.setattr(config_loader, "_RULES_PATH", path)
    config_loader._reset_cache()
    return path


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rules_path: Path) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _no_redirects(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _seed_restorable(base: Path, pattern: str, *, tag: str, score: int = 8) -> None:
    """A job the rule hid at scoring (restorable) with one check at ``score``."""
    job_id = seed_job(
        base,
        fingerprint=tag,
        url=f"https://example.org/{tag}",
        stage="scored",
        title="Night Shift Supervisor",
        company="Example Corp",
        relevance_score=1,
        scored_by="prefilter_stage1",
    )
    conn = _connect(base)
    try:
        seed_check(conn, job_id, (CATEGORY, pattern), score, datetime.now(UTC) - timedelta(days=1))
    finally:
        conn.close()


def _applied(base: Path, pattern: str) -> int:
    conn = _connect(base)
    try:
        cur = conn.execute(
            "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, decided_at, support_sample, "
            "affected_jobs) VALUES (?, ?, 'auto_added', 'applied', '2026-03-10 09:00:00', '[]', '[]')",
            (pattern, pattern),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def test_a_flagged_user_rule_shows_its_line_and_both_buttons(base: Path, client: TestClient, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT)
    seed_flagged(base, SHIFT, good=3)
    html = client.get("/learned/").text
    text = visible_text(html)
    assert "Hides titles with “shift supervisor”" in text
    assert "May be hiding jobs you'd want: 3 looked like good matches." in text
    rid = user_rules.rule_id(CATEGORY, SHIFT)
    assert f'action="/learned/title-rules/{rid}/show"' in html
    assert f'action="/learned/title-rules/{rid}/keep"' in html
    assert "Show these jobs again" in text and "Keep hiding them" in text and "\\b" not in html
    assert_plain(html)


def test_an_unflagged_rule_has_no_line_and_no_buttons(base: Path, client: TestClient, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT)
    seed_flagged(base, SHIFT, good=1)
    html = client.get("/learned/").text
    assert "May be hiding jobs" not in html and "/show" not in html and "Keep hiding them" not in html
    assert "Hides titles with “shift supervisor”" in visible_text(html)
    assert_plain(html)


def test_the_singular_flag_line() -> None:
    assert learned.flag_line(1) == "May be hiding jobs you'd want: 1 looked like a good match."
    assert learned.flag_line(2) == "May be hiding jobs you'd want: 2 looked like good matches."


def test_a_setup_rule_shows_only_while_flagged(base: Path, rules_path: Path) -> None:
    rules_path.write_text("hard_rejects:\n  spam:\n    - '" + DESK + "'\n  operator_added: []\n", encoding="utf-8")
    config_loader._reset_cache()
    conn = _connect(base)
    try:
        for i in range(2):
            job_id = seed_job(base, fingerprint=f"d{i}", url=f"https://example.org/d{i}", stage="rejected")
            seed_check(conn, job_id, ("spam", DESK), 8, datetime.now(UTC) - timedelta(days=1))
    finally:
        conn.close()
    client = client_for(base)
    html = client.get("/learned/").text
    text = visible_text(html)
    rid = user_rules.rule_id("spam", DESK)
    assert "Hides titles with “front desk”" in text and "You added this" not in text
    assert learned.rules_card(_connect(base), [], title_rules=[("spam", DESK)]).line == "1 rule hides jobs."
    assert "1 rule hides jobs." in text and "Undo it if you change your mind." not in text
    assert f'action="/learned/title-rules/{rid}/show"' in html
    assert_plain(html)
    r = _no_redirects(base).post(f"/learned/title-rules/{rid}/keep", data={"next": "learned"})
    assert r.status_code == 303
    after = visible_text(client.get("/learned/").text)
    assert "front desk" not in after and "No rules hide jobs yet." in after


def test_a_flagged_suggested_rule_keeps_its_undo_and_gains_the_buttons(base: Path, rules_path: Path) -> None:
    rules_path.write_text(yaml_auto(SHIFT), encoding="utf-8")
    config_loader._reset_cache()
    _applied(base, SHIFT)
    conn = _connect(base)
    try:
        for i in range(2):
            job_id = seed_job(base, fingerprint=f"s{i}", url=f"https://example.org/s{i}", stage="rejected")
            seed_check(conn, job_id, ("auto_added", SHIFT), 8, datetime.now(UTC) - timedelta(days=1))
    finally:
        conn.close()
    html = client_for(base).get("/learned/").text
    rid = user_rules.rule_id("auto_added", SHIFT)
    assert html.count(f'action="/learned/title-rules/{rid}/show"') == 1
    assert "/board/filter-proposals/" in html and "Undo rule" in html
    assert "May be hiding jobs you'd want: 2 looked like good matches." in visible_text(html)
    assert "1 rule hides jobs." in visible_text(html)
    assert_plain(html)


def yaml_auto(pattern: str) -> str:
    return "hard_rejects:\n  auto_added:\n    - '" + pattern + "'\n  operator_added: []\n"


@pytest.mark.parametrize("pending,body", [(0, learned.MY_UNDO_BODY), (1, ONE_BODY), (3, MANY_BODY)])
def test_the_undo_confirm_says_what_comes_back(
    base: Path, client: TestClient, rules_path: Path, pending: int, body: str
) -> None:
    write_rules(rules_path, SHIFT)
    for i in range(pending):
        _seed_restorable(base, SHIFT, tag=f"r{i}")
    for page in ("/learned/", "/board/filter-proposals/"):
        html = client.get(page).text
        assert body in visible_text(html)
        if pending:
            assert learned.MY_UNDO_BODY + " " not in visible_text(html)
        assert_plain(html)


@pytest.mark.parametrize(
    "n,text",
    [
        ("", PLAIN_UNDONE),
        ("0", PLAIN_UNDONE),
        ("1", "Rule undone. New jobs like this will show again, and the good match is back on your list."),
        ("4", "Rule undone. New jobs like this will show again, and the 4 good matches are back on your list."),
    ],
)
def test_the_undo_done_notice(client: TestClient, n: str, text: str) -> None:
    for page in ("/learned/", "/board/filter-proposals/"):
        html = client.get(f"{page}?done=my_rule_undone&n={n}").text
        assert_plain(html)
        body = visible_text(html)
        assert text in body
        if n in ("", "0"):
            assert "good match" not in body


def test_undo_redirect_carries_the_restored_count(base: Path, rules_path: Path) -> None:
    write_rules(rules_path, SHIFT)
    _seed_restorable(base, SHIFT, tag="u0")
    rid = user_rules.rule_id(CATEGORY, SHIFT)
    r = _no_redirects(base).post(f"/learned/my-rules/{rid}/undo", data={"next": "learned"})
    assert r.status_code == 303 and r.headers["location"] == "/learned/?done=my_rule_undone&n=1"


def _count_statements(conn: sqlite3.Connection, fn: object) -> int:
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    try:
        fn()  # type: ignore[operator]
    finally:
        conn.set_trace_callback(None)
    return len([s for s in seen if s.lstrip().upper().startswith(("SELECT", "WITH"))])


def test_the_number_of_queries_does_not_grow_with_flagged_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "prefilter_rules.yaml"
    monkeypatch.setattr(config_loader, "_RULES_PATH", path)
    counts = []
    for size in (5, 60):
        root = tmp_path / f"b{size}"
        root.mkdir()
        base = make_base(root, monkeypatch)
        patterns = [rf"\brole{size}x{i}\b" for i in range(size)]
        write_rules(path, *patterns)
        for i, pattern in enumerate(patterns):
            seed_flagged(base, pattern, good=2, tag=f"q{size}x{i}")
        conn = _connect(base)
        try:
            conn.row_factory = sqlite3.Row
            counts.append(
                _count_statements(
                    conn,
                    lambda c=conn, ps=patterns: learned.rules_card(
                        c,
                        user_rules.title_rules(),
                        title_rules=[(CATEGORY, p) for p in ps],
                    ),
                )
            )
        finally:
            conn.close()
    assert counts[0] == counts[1] and counts[0] > 0


def test_two_flagged_hand_written_rules_read_differently(base: Path, client: TestClient, rules_path: Path) -> None:
    a, b = r"night\s*(shift|crew)", r"(dock|yard)\s*lead"
    write_rules(rules_path, a, b)
    conn = _connect(base)
    try:
        for tag, pattern, title in (("a", a, "Night Crew Supervisor"), ("b", b, "Yard Lead, Warehouse")):
            for i in range(2):
                job_id = seed_job(
                    base,
                    fingerprint=f"{tag}{i}",
                    url=f"https://example.org/{tag}{i}",
                    stage="rejected",
                    title=title,
                    company="Example Corp",
                )
                seed_check(conn, job_id, (CATEGORY, pattern), 8, datetime.now(UTC) - timedelta(days=1))
    finally:
        conn.close()
    html = client.get("/learned/").text
    text = visible_text(html)
    assert "Hides titles like “Night Crew Supervisor”" in text
    assert "Hides titles like “Yard Lead, Warehouse”" in text
    assert text.count("A title rule you wrote") == 0
    assert "night\\s" not in html and "dock|yard" not in html
    assert_plain(html)


def test_the_rules_page_shows_flag_lines_and_both_forms_for_setup_and_user_rules(
    base: Path, client: TestClient, rules_path: Path
) -> None:
    rules_path.write_text(
        "hard_rejects:\n  spam:\n    - '" + DESK + "'\n  operator_added:\n    - '" + SHIFT + "'\n", encoding="utf-8"
    )
    config_loader._reset_cache()
    seed_flagged(base, SHIFT, good=2, tag="u")
    conn = _connect(base)
    try:
        for i in range(2):
            job_id = seed_job(base, fingerprint=f"s{i}", url=f"https://example.org/s{i}", stage="rejected")
            seed_check(conn, job_id, ("spam", DESK), 8, datetime.now(UTC) - timedelta(days=1))
    finally:
        conn.close()
    html = client.get("/board/filter-proposals/").text
    text = visible_text(html)
    assert text.count("May be hiding jobs you'd want: 2 looked like good matches.") == 2
    for category, pattern in (("spam", DESK), (CATEGORY, SHIFT)):
        rid = user_rules.rule_id(category, pattern)
        assert f'action="/learned/title-rules/{rid}/show"' in html
        assert f'action="/learned/title-rules/{rid}/keep"' in html
    assert DESK not in html and "front\\s" not in html  # the starting rule's pattern is never shown
    assert "Hides titles with “front desk”" in text
    assert_plain(html)
