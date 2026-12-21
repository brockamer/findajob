"""Route tests for the /board/filter-proposals/ surface (#1055).

Covers index render, apply happy path, apply danger→confirm firewall,
and skip. Built on the same apply_pending-based fixture other route tests
use, with the _RULES_PATH monkeypatch from the lib-level apply tests so
add_prefilter_title_pattern can write without touching real config.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from findajob import config_loader
from findajob.db.migrate import apply_pending
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.plain_copy import assert_plain, visible_text


def _make_client(tmp_path: Path, monkeypatch) -> tuple[sqlite3.Connection, TestClient]:
    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    apply_pending(conn)
    conn.commit()

    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "prefilter_rules.yaml")
    config_loader._reset_cache()

    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    client = TestClient(create_app(companies_root=companies, db_path=db_path, base_root=tmp_path))
    return conn, client


def _seed(conn: sqlite3.Connection, pattern: str = r"\bfleet\s+readiness\b") -> int:
    cur = conn.execute(
        "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, preview_count, preview_danger_count) "
        "VALUES (?, ?, 'auto_added', 'pending', 2, 1)",
        (pattern, pattern),
    )
    conn.commit()
    return cur.lastrowid


# ── index ─────────────────────────────────────────────────────────────────────


def test_index_lists_pending(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    _seed(conn)
    r = client.get("/board/filter-proposals/")
    assert r.status_code == 200
    assert "fleet" in r.text
    # The history panel promises nothing is hidden on its own: the scorer no longer reads it (#1391).
    text = visible_text(r.text)
    assert "Jobs you passed on" in text
    assert "Grouped by reason. Nothing here hides a job on its own." in text
    assert "Jobs you turned down" not in text
    assert "Nothing here changes a score on its own." not in text
    assert "already adapting" not in r.text


# ── apply ─────────────────────────────────────────────────────────────────────


def test_apply_writes_rule(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed(conn)
    r = client.post(
        f"/board/filter-proposals/{pid}/apply",
        data={"pattern": r"\bfleet\s+readiness\b"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "applied"


def test_apply_danger_shows_confirm_then_applies(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed(conn)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, source, title, company, relevance_score, scored_by, stage) "
        "VALUES ('j1','fp1','http://x/1','test','Fleet Readiness Director','Beta',8,'llm','scored')"
    )
    conn.commit()

    # First apply → danger check fires, returns confirm prompt
    r = client.post(
        f"/board/filter-proposals/{pid}/apply",
        data={"pattern": r"\bfleet\s+readiness\b"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert "Hide them anyway" in r.text
    assert "Apply anyway" not in r.text
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "pending"

    # Second apply with confirm=1 → actually applies
    r2 = client.post(
        f"/board/filter-proposals/{pid}/apply",
        data={"pattern": r"\bfleet\s+readiness\b", "confirm": "1"},
        headers={"HX-Request": "true"},
    )
    assert r2.status_code == 200
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "applied"


# ── skip ──────────────────────────────────────────────────────────────────────


def test_skip(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed(conn)
    r = client.post(
        f"/board/filter-proposals/{pid}/skip",
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "skipped"


# ── applied section + revert ──────────────────────────────────────────────────


def test_applied_section_and_revert(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    cur = conn.execute(
        "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, affected_jobs) "
        "VALUES (?, ?, 'auto_added', 'applied', '[]')",
        (r"\bfleet\s+readiness\b", r"\bfleet\s+readiness\b"),
    )
    conn.commit()
    pid = cur.lastrowid
    # Applied section renders with a Revert button.
    r = client.get("/board/filter-proposals/")
    text = visible_text(r.text)
    assert r.status_code == 200 and "In use" in text and "Undo" in text
    assert "Applied rules" not in text and "Revert" not in text
    # Revert works via the route.
    r2 = client.post(f"/board/filter-proposals/{pid}/revert", headers={"HX-Request": "true"})
    assert r2.status_code == 200
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "reverted"


def test_apply_error_is_html_escaped(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed(conn)
    # An invalid regex containing HTML must come back escaped, not raw.
    r = client.post(
        f"/board/filter-proposals/{pid}/apply",
        data={"pattern": "<img src=x>["},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    # The reply is one fixed sentence: the exception text, which quotes the pattern, is not echoed.
    assert "<img" not in r.text
    assert "findajob couldn't use that pattern. Check it under Advanced, or skip this rule." in visible_text(r.text)
    # The operator's own pattern is echoed into the textarea, escaped (#1405, item 16): never as raw markup.
    assert "&lt;img src=x&gt;[" in r.text


# ── restyle in the new shell (#1405, Task 7) ──────────────────────────────────

_TEMPLATES = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web" / "templates"
APPLIED_RULE = r"\bwarehouse\s+lead\b"


def _seed_full(conn: sqlite3.Connection, pattern: str = r"\bfleet\s+readiness\b", **extra) -> int:
    cur = conn.execute(
        "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, support_count, source_reason, "
        "support_sample, preview_count, preview_danger_count, created_at) "
        "VALUES (?, ?, 'auto_added', 'pending', 4, 'Skills Mismatch', ?, 3, ?, '2026-03-01 10:00:00')",
        (
            pattern,
            pattern,
            '["Fleet Readiness Lead", "Fleet Readiness Analyst"]',
            extra.get("danger", 0),
        ),
    )
    conn.commit()
    return cur.lastrowid


def _seed_applied(conn: sqlite3.Connection, pattern: str, decided_at: str = "2026-03-10 09:00:00") -> int:
    cur = conn.execute(
        "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, affected_jobs, decided_at, "
        "support_sample) VALUES (?, ?, 'auto_added', 'applied', '[]', ?, '[]')",
        (pattern, pattern, decided_at),
    )
    conn.commit()
    return cur.lastrowid


def _feedback(conn: sqlite3.Connection, title: str, reason: str) -> None:
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, reject_reason) VALUES ('no-job', ?, 'Acme', ?)",
        (title, reason),
    )
    conn.commit()


def _outside_textareas(html: str) -> str:
    return re.sub(r"<textarea[^>]*>.*?</textarea>", "", html, flags=re.DOTALL)


def test_page_is_on_the_new_shell_and_plain(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    _seed_full(conn)
    _seed_applied(conn, APPLIED_RULE)
    _feedback(conn, "Office Manager", "Skills Mismatch")
    r = client.get("/board/filter-proposals/")
    assert r.status_code == 200
    assert "/static/ui.css" in r.text
    assert "tailwind" not in r.text.lower()
    assert_plain(r.text)
    text = visible_text(r.text)
    assert "Rules that hide jobs" in text
    assert (
        "findajob suggests a rule when it sees a pattern in the jobs you pass on. "
        "Nothing is hidden until you say yes." in text
    )
    for head in ("Suggested", "In use", "Jobs you passed on"):
        assert head in text
    assert "Filter proposals" not in text
    assert "<title>Rules - findajob</title>" in r.text


def test_card_keeps_the_htmx_contract(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    html = client.get("/board/filter-proposals/").text
    assert f'id="proposal-{pid}"' in html
    assert f'hx-post="/board/filter-proposals/{pid}/apply"' in html
    assert f'hx-post="/board/filter-proposals/{pid}/skip"' in html
    assert html.count(f'hx-target="#proposal-{pid}"') == 2
    assert html.count('hx-swap="outerHTML"') >= 2
    assert re.search(r"<textarea[^>]*name=\"pattern\"", html)
    text = visible_text(html)
    assert "Hide them" in text and "No, keep showing them" in text
    assert "Apply" not in text
    assert "Hides titles with “fleet readiness”" in text
    assert "Based on 4 jobs you passed on as “Skills Mismatch”, such as “Fleet Readiness Lead”." in text
    assert "When findajob suggested it, it matched 3 jobs in your list." in text
    assert "good or strong matches" not in text  # no danger on this rule


def test_card_danger_sentence_and_preview_variants(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    _seed_full(conn, danger=2)
    text = visible_text(client.get("/board/filter-proposals/").text)
    assert (
        "When findajob suggested it, it matched 3 jobs in your list. "
        "2 of them are good or strong matches you haven't acted on." in text
    )
    conn.execute("UPDATE filter_proposals SET preview_count=1, preview_danger_count=0")
    conn.commit()
    text = visible_text(client.get("/board/filter-proposals/").text)
    assert "it matched 1 job in your list." in text
    conn.execute("UPDATE filter_proposals SET preview_count=0")
    conn.commit()
    text = visible_text(client.get("/board/filter-proposals/").text)
    assert "it matched no jobs in your list." in text


def test_pattern_appears_only_in_the_advanced_textarea(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    _seed_full(conn)
    _seed_applied(conn, APPLIED_RULE)
    html = client.get("/board/filter-proposals/").text
    area = re.search(
        r"<details[^>]*>\s*<summary>Advanced</summary>.*?<textarea[^>]*>(.*?)</textarea>.*?</details>",
        html,
        flags=re.DOTALL,
    )
    assert area is not None
    assert r"\bfleet\s+readiness\b" in area.group(1)
    rest = _outside_textareas(html)
    assert r"\bfleet" not in rest and r"\s+" not in rest  # the suggested rule's pattern
    assert r"\bwarehouse" not in html  # the applied rule's pattern is shown nowhere
    assert "The rule's pattern. Edit with care." in visible_text(html).replace("&#39;", "'")
    assert "Hides titles with “warehouse lead”" in visible_text(html)


def test_card_fragment_route_renders_the_same_card(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    html = client.get(f"/board/filter-proposals/{pid}/card").text
    assert f'id="proposal-{pid}"' in html
    assert "<html" not in html
    assert "Advanced" in html
    assert_plain(html)
    assert client.get("/board/filter-proposals/999/card").text == ""


def test_confirm_fragment_lists_titles_without_a_score(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, source, title, company, relevance_score, scored_by, stage) "
        "VALUES ('j1','fp1','http://x/1','test','Fleet Readiness Director','Beta',8,'llm','scored')"
    )
    conn.commit()
    html = client.post(
        f"/board/filter-proposals/{pid}/apply",
        data={"pattern": r"\bfleet\s+readiness\b"},
        headers={"HX-Request": "true"},
    ).text
    text = visible_text(html)
    assert f'id="proposal-{pid}"' in html
    assert f'hx-post="/board/filter-proposals/{pid}/apply"' in html
    assert f'hx-get="/board/filter-proposals/{pid}/card"' in html
    assert 'name="confirm"' in html and 'value="1"' in html
    assert "This would also hide 1 good or strong match" in text
    assert "1 good or strong matches" not in text
    assert "You haven't acted on them yet:" in text
    assert "Fleet Readiness Director" in text
    assert "They will leave your list. Hide them only if that's what you want." in text
    assert "Hide them anyway" in text and "Cancel" in text
    assert "(score" not in text and "8" not in text
    assert_plain(html)
    # The pattern is carried by the hidden field only, never in the words.
    assert r"\bfleet" not in _outside_hidden_inputs(html)


def _outside_hidden_inputs(html: str) -> str:
    return re.sub(r'<input type="hidden"[^>]*>', "", html)


def test_pattern_error_is_one_fixed_plain_sentence_and_keeps_the_card(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    r = client.post(
        f"/board/filter-proposals/{pid}/apply",
        data={"pattern": "["},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    text = visible_text(r.text)
    assert "findajob couldn't use that pattern. Check it under Advanced, or skip this rule." in text
    assert "Advanced" in text and f'id="proposal-{pid}"' in r.text  # the card stays, so Advanced is there to open
    assert "unterminated" not in r.text.lower() and "regex" not in text.lower()
    assert_plain(r.text)
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "pending"


def test_pattern_error_on_a_proposal_that_is_gone_is_just_the_sentence(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)

    def _fail(db, *_a, **_k):
        db.execute("UPDATE filter_proposals SET status='skipped' WHERE id=?", (pid,))
        db.commit()
        raise config_loader.ConfigError("bad pattern")

    monkeypatch.setattr("findajob.filter_proposals.apply_proposal", _fail)
    r = client.post(f"/board/filter-proposals/{pid}/apply", data={"pattern": "["}, headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert "findajob couldn't use that pattern." in visible_text(r.text)
    assert "<textarea" not in r.text and "bad pattern" not in r.text


def test_in_use_list_is_not_capped_at_twenty(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    for i in range(25):
        pattern = rf"\bword{chr(97 + i % 26)}{chr(97 + i // 26)}\s+role\b"
        _seed_applied(conn, pattern, f"2026-03-{1 + i % 9:02d} 09:00:00")
    html = client.get("/board/filter-proposals/").text
    assert len(set(re.findall(r'<dialog class="sheet" id="(undo-rule-\d+)"', html))) == 25
    assert html.count('data-sheet="undo-rule-') == 25


def test_undo_form_posts_next_rules_and_comes_back_here(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_applied(conn, APPLIED_RULE)
    html = client.get("/board/filter-proposals/").text
    assert f'action="/board/filter-proposals/{pid}/revert"' in html
    assert re.search(r'<input[^>]*name="next"[^>]*value="rules"', html)
    text = visible_text(html)
    assert "Undo this rule?" in text and "Undo rule" in text
    assert "Jobs this rule hid when you turned it on come back. findajob won't suggest this rule again." in text
    r = client.post(f"/board/filter-proposals/{pid}/revert", data={"next": "rules"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/board/filter-proposals/?done=rule_undone#in-use"
    # Without a next the answer is as it always was.
    again = client.post(f"/board/filter-proposals/{pid}/revert", follow_redirects=False)
    assert again.status_code == 303 and again.headers["location"] == "/board/filter-proposals/"
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "reverted"


def test_empty_states(tmp_path, monkeypatch):
    _conn, client = _make_client(tmp_path, monkeypatch)
    text = visible_text(client.get("/board/filter-proposals/").text)
    assert "No suggestions right now. findajob looks for new ones once a week." in text
    assert "No rules hide jobs yet." in text
    assert "You haven't passed on any jobs yet." in text


def test_jobs_you_passed_on_has_an_anchor_and_up_to_three_titles(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    for i in range(4):
        _feedback(conn, f"Office Manager {i}", "Skills Mismatch")
    _feedback(conn, "Dispatcher", "Pay Too Low")
    html = client.get("/board/filter-proposals/").text
    assert 'id="passed"' in html
    text = visible_text(html)
    assert "Skills Mismatch: 4 jobs, such as “Office Manager 0”, “Office Manager 1”, “Office Manager 2”" in text
    assert "Office Manager 3" not in text
    assert "Pay Too Low: 1 job, such as “Dispatcher”" in text
    assert_plain(html)


def test_page_links_to_learned_and_spending_from_the_top_bar(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    _seed_full(conn)
    _seed_applied(conn, APPLIED_RULE)
    html = client.get("/board/filter-proposals/").text
    top_bar = html.split("<main")[0]
    assert 'href="/learned/"' in top_bar and 'href="/spending/"' in top_bar


def test_old_widget_link_is_not_boosted(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    _seed_full(conn)
    html = client.get("/board/filter-proposals/widget").text
    assert re.search(r'<a href="/board/filter-proposals/"[^>]*hx-boost="false"', html)


def test_old_templates_stay_in_the_tree():
    for name in (
        "filter_proposals.html",
        "board/_filter_proposal_card.html",
        "board/_filter_proposal_confirm.html",
        "board/_path_a_panel.html",
    ):
        assert (_TEMPLATES / name).is_file(), name
    for name in ("rules.html", "_rule_card.html", "_rule_confirm.html"):
        assert (_TEMPLATES / "learned" / name).is_file(), name


def test_path_a_delegates_to_the_learned_helper(monkeypatch):
    from findajob.web import learned
    from findajob.web.routes import filter_proposals as fp_routes

    sentinel = [{"reason": "x", "count": 1, "sample": ["t"]}]
    monkeypatch.setattr(learned, "passed_reasons", lambda db: sentinel)
    assert fp_routes._path_a(None) is sentinel


def _seed_dangerous_jobs(conn: sqlite3.Connection, n: int) -> None:
    for i in range(n):
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, source, title, company, relevance_score, scored_by, stage) "
            "VALUES (?, ?, ?, 'test', ?, 'Beta', 8, 'llm', 'scored')",
            (f"d{i}", f"fpd{i}", f"http://x/{i}", f"Fleet Readiness Director {i}"),
        )
    conn.commit()


def test_confirm_heading_is_singular_for_one_and_plural_for_more(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    _seed_dangerous_jobs(conn, 1)
    one = visible_text(
        client.post(
            f"/board/filter-proposals/{pid}/apply", data={"pattern": RULE_FLEET}, headers={"HX-Request": "true"}
        ).text
    )
    assert "This would also hide 1 good or strong match" in one
    assert "good or strong matches" not in one
    _seed_dangerous_jobs_more(conn)
    two = visible_text(
        client.post(
            f"/board/filter-proposals/{pid}/apply", data={"pattern": RULE_FLEET}, headers={"HX-Request": "true"}
        ).text
    )
    assert "This would also hide 2 good or strong matches" in two
    assert "1 good or strong match " not in two


RULE_FLEET = r"\bfleet\s+readiness\b"


def _seed_dangerous_jobs_more(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, source, title, company, relevance_score, scored_by, stage) "
        "VALUES ('d9','fpd9','http://x/9','test','Fleet Readiness Manager','Beta',9,'llm','scored')"
    )
    conn.commit()


def _alerts(html: str) -> int:
    return len(re.findall(r'role="alert"', html))


def test_pattern_error_notice_sits_inside_the_card_so_notices_never_stack(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    first = client.post(
        f"/board/filter-proposals/{pid}/apply", data={"pattern": "["}, headers={"HX-Request": "true"}
    ).text
    second = client.post(
        f"/board/filter-proposals/{pid}/apply", data={"pattern": "(("}, headers={"HX-Request": "true"}
    ).text
    for reply in (first, second):
        assert _alerts(reply) == 1
        stripped = reply.strip()
        # The reply is the card itself, notice first inside it: swapping it (outerHTML) replaces the old notice.
        assert stripped.startswith(f'<div id="proposal-{pid}"')
        assert re.match(rf'<div id="proposal-{pid}"[^>]*>\s*<div class="job-notice notice" role="alert">', stripped)
        assert stripped.endswith("</div>")
    # A later reply with no error carries no notice at all.
    card = client.get(f"/board/filter-proposals/{pid}/card").text
    assert _alerts(card) == 0


def test_pattern_error_returns_what_the_operator_typed(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    reply = client.post(
        f"/board/filter-proposals/{pid}/apply", data={"pattern": "my edit ["}, headers={"HX-Request": "true"}
    ).text
    area = re.search(r"<textarea[^>]*>(.*?)</textarea>", reply, re.DOTALL)
    assert area and area.group(1) == "my edit ["
    assert r"\bfleet" not in reply  # the stored pattern is not shown over their edit
    # Without an error the card still shows the stored pattern.
    card = client.get(f"/board/filter-proposals/{pid}/card").text
    assert r"\bfleet" in card


def test_a_submitted_pattern_is_echoed_only_escaped(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    reply = client.post(
        f"/board/filter-proposals/{pid}/apply",
        data={"pattern": "</textarea><script>alert(1)</script>["},
        headers={"HX-Request": "true"},
    ).text
    assert "<script" not in reply
    assert "</textarea><" not in reply
    assert "&lt;/textarea&gt;&lt;script&gt;alert(1)&lt;/script&gt;[" in reply
    assert len(re.findall(r"<textarea", reply)) == 1 and len(re.findall(r"</textarea>", reply)) == 1


def test_a_support_sample_that_is_not_a_list_reads_as_empty(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path, monkeypatch)
    pid = _seed_full(conn)
    for bad in ('{"a": 1}', '"just text"', "7", "null"):
        conn.execute("UPDATE filter_proposals SET support_sample=? WHERE id=?", (bad, pid))
        conn.commit()
        page = client.get("/board/filter-proposals/")
        assert page.status_code == 200, bad
        assert "Based on 4 jobs you passed on as “Skills Mismatch”." in visible_text(page.text), bad
        assert "such as" not in visible_text(page.text), bad
        assert client.get(f"/board/filter-proposals/{pid}/card").status_code == 200


def test_no_suggestions_line_while_paused_does_not_promise_a_weekly_run(tmp_path, monkeypatch):
    """#1467: the empty suggested-rules section says it will not update while the search is paused."""
    _conn, client = _make_client(tmp_path, monkeypatch)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "search_pause.json").write_text('{"paused_since": "2026-03-01T00:00:00+00:00"}\n')
    text = visible_text(client.get("/board/filter-proposals/").text)
    assert "No suggestions right now. Your search is paused, so this won't update until you resume it." in text
    assert "once a week" not in text
