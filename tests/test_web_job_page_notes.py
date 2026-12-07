"""Editing notes on the job page (#1406): actions.save_notes and POST /jobs/{fp}/notes."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from findajob import actions
from tests.job_page_seed import add_note_version, client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text

NOTICE = "Notes saved."


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _db(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _saved(base: Path, fp: str = "fp") -> str | None:
    conn = _db(base)
    try:
        return conn.execute("SELECT user_notes FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0]
    finally:
        conn.close()


def _history(base: Path, job_id: str = "id-fp") -> list[str]:
    conn = _db(base)
    try:
        rows = conn.execute("SELECT notes FROM notes_history WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


# ── actions.save_notes ─────────────────────────────────────────────────────────


def test_save_notes_with_history_writes_the_notes_and_one_history_row(base: Path) -> None:
    seed_job(base)
    conn = _db(base)
    try:
        assert actions.save_notes(conn, "fp", "Call Friday.", history=True) == "done"
    finally:
        conn.close()
    assert _saved(base) == "Call Friday."
    assert _history(base) == ["Call Friday."]


def test_save_notes_without_history_writes_the_notes_and_no_history_row(base: Path) -> None:
    seed_job(base)
    conn = _db(base)
    try:
        assert actions.save_notes(conn, "fp", "Mid-edit text", history=False) == "done"
    finally:
        conn.close()
    assert _saved(base) == "Mid-edit text"
    assert _history(base) == []


def test_save_notes_for_an_unknown_job_writes_nothing(base: Path) -> None:
    seed_job(base, user_notes="Keep me.")
    conn = _db(base)
    try:
        assert actions.save_notes(conn, "nope", "Lost", history=True) == "not_found"
        stray = conn.execute("SELECT COUNT(*) FROM notes_history").fetchone()[0]
    finally:
        conn.close()
    assert stray == 0
    assert _saved(base) == "Keep me."


# ── the board route keeps its behaviour ────────────────────────────────────────


def test_board_route_writes_history_on_blur_only(base: Path) -> None:
    seed_job(base)
    client = client_for(base)
    hx = {"HX-Request": "true"}
    r = client.post("/board/jobs/fp/notes", data={"notes": "typing", "event_type": "keyup"}, headers=hx)
    assert r.status_code == 200
    assert _saved(base) == "typing"
    assert _history(base) == []
    r = client.post("/board/jobs/fp/notes", data={"notes": "typed", "event_type": "blur"}, headers=hx)
    assert r.status_code == 200
    assert _saved(base) == "typed"
    assert _history(base) == ["typed"]


# ── POST /jobs/{fp}/notes ──────────────────────────────────────────────────────


def test_post_saves_notes_and_redirects_with_the_done_code(base: Path) -> None:
    seed_job(base)
    r = client_for(base).post("/jobs/fp/notes", data={"notes": "Ask about the team."}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/fp/?done=notes_saved#notes"
    assert _saved(base) == "Ask about the team."
    assert _history(base) == ["Ask about the team."]


def test_post_needs_no_htmx_header(base: Path) -> None:
    seed_job(base)
    r = client_for(base).post("/jobs/fp/notes", data={"notes": "x"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.status_code != 403


def test_post_can_clear_the_notes(base: Path) -> None:
    seed_job(base, user_notes="Old text.")
    r = client_for(base).post("/jobs/fp/notes", data={"notes": ""}, follow_redirects=False)
    assert r.status_code == 303
    assert _saved(base) == ""
    assert _saved(base) != "Old text."


def test_post_for_an_unknown_job_is_404_and_writes_nothing(base: Path) -> None:
    seed_job(base, user_notes="Keep me.")
    r = client_for(base).post("/jobs/nope/notes", data={"notes": "Lost"}, follow_redirects=False)
    assert r.status_code == 404
    assert _saved(base) == "Keep me."
    assert _history(base) == []


def test_fingerprint_with_odd_characters_is_quoted_in_the_redirect(base: Path) -> None:
    seed_job(base, fingerprint="a b&c")
    r = client_for(base).post("/jobs/a%20b%26c/notes", data={"notes": "x"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/a%20b%26c/?done=notes_saved#notes"
    assert "a b&c" not in r.headers["location"]


# ── the page ───────────────────────────────────────────────────────────────────


def test_page_has_a_notes_form_with_the_current_text(base: Path) -> None:
    seed_job(base, user_notes="Call the hiring manager Friday.")
    html = client_for(base).get("/jobs/fp/").text
    assert re.search(r'<section[^>]*id="notes"', html)
    # The form keeps the page's origin (#1461); with none, the page falls back to All jobs.
    form = re.search(r'<form[^>]*action="/jobs/fp/notes\?from=jobs[^"]*"[^>]*>(.*?)</form>', html, re.S)
    assert form is not None
    assert 'method="post"' in form.group(0)[:200]
    box = r"<textarea[^>]*name=\"notes\"[^>]*>\s*Call the hiring manager Friday\.\s*</textarea>"
    assert re.search(box, form.group(1))
    assert "Save notes" in form.group(1)
    assert "hx-post" not in form.group(0)
    text = visible_text(html)
    assert "Your notes" in text
    assert "No notes yet." not in html
    assert_plain(html)


def test_empty_notes_still_show_an_empty_form(base: Path) -> None:
    seed_job(base)
    html = client_for(base).get("/jobs/fp/").text
    assert re.search(r"<textarea[^>]*name=\"notes\"[^>]*>\s*</textarea>", html)
    assert "Save notes" in html
    assert "Earlier versions" not in html


def test_notes_text_is_escaped_in_the_textarea(base: Path) -> None:
    seed_job(base, user_notes="</textarea><script>alert(1)</script>")
    html = client_for(base).get("/jobs/fp/").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;/textarea&gt;" in html


def test_done_notice_shows_after_saving_and_not_before(base: Path) -> None:
    seed_job(base)
    client = client_for(base)
    assert NOTICE not in visible_text(client.get("/jobs/fp/").text)
    r = client.post("/jobs/fp/notes", data={"notes": "Saved text."}, follow_redirects=True)
    assert r.status_code == 200
    html = r.text
    assert NOTICE in visible_text(html)
    assert visible_text(html).count(NOTICE) == 1
    assert "Saved text." in html
    assert_plain(html)
    # A reload without the code shows no notice.
    assert NOTICE not in visible_text(client.get("/jobs/fp/").text)


def test_notice_sits_in_the_notes_section(base: Path) -> None:
    seed_job(base)
    html = client_for(base).get("/jobs/fp/?done=notes_saved").text
    section = re.search(r'<section[^>]*id="notes".*?</section>', html, re.S)
    assert section is not None
    assert NOTICE in section.group(0)
    actions_block = re.search(r'<section id="actions".*?</section>', html, re.S)
    assert actions_block is not None
    assert NOTICE not in actions_block.group(0)


def test_saving_adds_the_previous_text_to_earlier_versions(base: Path) -> None:
    job_id = seed_job(base, user_notes="First text.")
    add_note_version(base, job_id, "First text.", "2026-03-11 10:00:00")
    client = client_for(base)
    client.post("/jobs/fp/notes", data={"notes": "Second text."}, follow_redirects=False)
    html = client.get("/jobs/fp/").text
    assert re.search(r"<summary>Earlier versions</summary>", html)
    assert "First text." in visible_text(html)
    assert _saved(base) == "Second text."


def test_leading_blank_line_survives_the_textarea_round_trip(base: Path) -> None:
    seed_job(base, user_notes="\nSecond line.")
    html = client_for(base).get("/jobs/fp/").text
    # A browser drops one newline right after <textarea>, so the page writes one extra.
    assert re.search(r'<textarea[^>]*name="notes"[^>]*>\n\nSecond line\.</textarea>', html)
    assert not re.search(r'<textarea[^>]*name="notes"[^>]*>\nSecond line\.</textarea>', html)
    # And a note that does not start with a blank line gets only the one the browser drops.
    seed_job(base, fingerprint="fp2", user_notes="Plain.")
    html2 = client_for(base).get("/jobs/fp2/").text
    assert re.search(r'<textarea[^>]*name="notes"[^>]*>\nPlain\.</textarea>', html2)
    assert not re.search(r'<textarea[^>]*name="notes"[^>]*>\n\nPlain\.', html2)


def test_error_notice_stays_in_the_actions_block_with_the_saved_notice(base: Path) -> None:
    seed_job(base)
    html = client_for(base).get("/jobs/fp/?action_error=stale&done=notes_saved").text
    stale = "This job changed since the page loaded."  # the sentence's apostrophe is HTML-escaped
    section = re.search(r'<section[^>]*id="notes".*?</section>', html, re.S)
    actions_block = re.search(r'<section id="actions".*?</section>', html, re.S)
    assert section is not None and actions_block is not None
    assert NOTICE in section.group(0)
    assert stale not in section.group(0)
    assert stale in actions_block.group(0)
    assert NOTICE not in actions_block.group(0)


def test_unknown_error_code_does_not_put_the_saved_notice_in_the_actions_block(base: Path) -> None:
    seed_job(base)
    html = client_for(base).get("/jobs/fp/?action_error=bogus&done=notes_saved").text
    actions_block = re.search(r'<section id="actions".*?</section>', html, re.S)
    assert actions_block is not None
    assert NOTICE not in actions_block.group(0)
    assert "bogus" not in html
