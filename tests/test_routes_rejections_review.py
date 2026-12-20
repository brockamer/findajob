"""Route tests for the /board/rejections-review/ surface (#362, M-stage 5).

Covers index render, confirm/dismiss/reattribute happy paths, idempotency on
double-clicks, the 409 guard against confirming an unmatched suggestion,
and the dashboard widget partial. Built on the same ``apply_pending``-based
fixture other route tests use, so the production schema is exercised.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.db.migrate import apply_pending
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.launch_refusal import TOAST_DETAIL_HEADER
from findajob.web.routes import rejections_review
from tests.plain_copy import assert_plain, visible_text


def _make_client(tmp_path: Path) -> tuple[sqlite3.Connection, TestClient]:
    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    apply_pending(conn)
    conn.commit()

    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    client = TestClient(create_app(companies_root=companies, db_path=db_path, base_root=tmp_path))
    return conn, client


def _seed_job(conn: sqlite3.Connection, *, job_id: str, stage: str = "applied", company: str = "Acme Corp") -> None:
    conn.execute(
        """
        INSERT INTO jobs (
            id, fingerprint, title, company, url, source, status, stage, synthetic
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            f"fp-{job_id}",
            "Senior Engineer",
            company,
            f"https://example.com/{job_id}",
            "web_manual",
            "manual_review",
            stage,
            0,
        ),
    )
    conn.commit()


def _seed_suggestion(
    conn: sqlite3.Connection,
    *,
    suggestion_id: int = 1,
    matched_job_id: str | None = "job-1",
    confidence: str = "high",
    user_action: str = "pending",
    suggested_reason: str = "Company passed",
    match_status: str = "matched",
) -> None:
    conn.execute(
        """
        INSERT INTO rejection_suggestions (
            id, gmail_message_id, received_at, sender, subject, body_excerpt,
            extracted_company, extracted_role, matched_job_id, match_status,
            confidence, suggested_reason, user_action
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            suggestion_id,
            f"gmail-msg-{suggestion_id}",
            "2026-05-09T10:00:00+00:00",
            "no-reply@us.greenhouse-mail.io",
            "Update on your application at Acme Corp",
            "We have decided not to move forward.",
            "Acme Corp",
            "Senior Engineer",
            matched_job_id,
            match_status,
            confidence,
            suggested_reason,
            user_action,
        ),
    )
    conn.commit()


def _assert_plain_409(resp, sentence: str) -> None:
    """A refusal the toast shows as written: the marker header, the approved sentence, no internal words."""
    assert resp.status_code == 409
    assert resp.headers[TOAST_DETAIL_HEADER] == "1"
    detail = resp.json()["detail"]
    assert detail == sentence
    assert "stage" not in detail.lower()
    assert "not_selected" not in detail
    assert "<html" not in resp.text.lower()


# ── index ────────────────────────────────────────────────────────────────────


def test_index_renders_pending_only(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1")
    _seed_job(conn, job_id="job-2")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1", user_action="pending")
    _seed_suggestion(conn, suggestion_id=2, matched_job_id="job-2", user_action="confirmed")
    _seed_suggestion(conn, suggestion_id=3, matched_job_id=None, user_action="dismissed", match_status="unmatched")

    resp = client.get("/board/rejections-review/")
    assert resp.status_code == 200
    assert "Is this a rejection?" in resp.text
    assert "1 waiting." in resp.text
    # Pending row visible; confirmed/dismissed rows excluded.
    assert "suggestion-1" in resp.text
    assert "suggestion-2" not in resp.text
    assert "suggestion-3" not in resp.text


def test_index_empty_state(tmp_path):
    _, client = _make_client(tmp_path)
    resp = client.get("/board/rejections-review/")
    assert resp.status_code == 200
    text = visible_text(resp.text)
    assert "No emails waiting. findajob checks your inbox every 30 minutes." in text
    # The old empty line and the count line are gone with it.
    assert "No pending suggestions" not in resp.text
    assert "waiting." not in text.replace("No emails waiting.", "")
    assert "Yes, it's a rejection" not in text


# ── reattribute dropdown ─────────────────────────────────────────────────────


def test_index_renders_reattribute_dropdown_with_legal_targets(tmp_path):
    """Reattribute affordance is a <select> with applied/interview/offer rows only.

    Regression for #661: prior placeholder asked the operator to paste
    `jobs.id`, but that UUID is never UI-visible. The dropdown both removes
    the unusable freeform input and constrains targets to stages the POST
    handler will accept.
    """
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-applied", stage="applied", company="LegalCo")
    _seed_job(conn, job_id="job-interview", stage="interview", company="LegalCo")
    _seed_job(conn, job_id="job-offer", stage="offer", company="LegalCo")
    _seed_job(conn, job_id="job-scored", stage="scored", company="ScoredCo")
    _seed_job(conn, job_id="job-rejected", stage="rejected", company="RejectedCo")
    _seed_job(conn, job_id="job-not-selected", stage="not_selected", company="NotSelCo")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")

    resp = client.get("/board/rejections-review/")
    assert resp.status_code == 200
    assert '<select name="job_id"' in resp.text
    # Legal targets present as options.
    assert 'value="job-applied"' in resp.text
    assert 'value="job-interview"' in resp.text
    assert 'value="job-offer"' in resp.text
    # Non-legal stages absent.
    assert 'value="job-scored"' not in resp.text
    assert 'value="job-rejected"' not in resp.text
    assert 'value="job-not-selected"' not in resp.text
    # Old freeform input + placeholder are gone.
    assert "paste jobs.id" not in resp.text
    assert 'type="text" name="job_id"' not in resp.text


def test_index_reattribute_empty_state_when_no_legal_targets(tmp_path):
    """With zero applied/interview/offer rows, render a non-actionable hint."""
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-scored", stage="scored")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")

    resp = client.get("/board/rejections-review/")
    assert resp.status_code == 200
    assert '<select name="job_id"' not in resp.text
    assert "No jobs are waiting on a reply, so there is nothing to choose." in visible_text(resp.text)


def test_index_reattribute_targets_sorted_by_recency(tmp_path):
    """Most-recently-transitioned legal target appears first in the dropdown."""
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-old", stage="applied", company="OldCo")
    _seed_job(conn, job_id="job-new", stage="applied", company="NewCo")
    conn.execute("UPDATE jobs SET stage_updated = '2026-01-01 00:00:00' WHERE id = 'job-old'")
    conn.execute("UPDATE jobs SET stage_updated = '2026-05-20 00:00:00' WHERE id = 'job-new'")
    conn.commit()
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")

    resp = client.get("/board/rejections-review/")
    assert resp.status_code == 200
    # job-new should appear before job-old in option order.
    new_pos = resp.text.index('value="job-new"')
    old_pos = resp.text.index('value="job-old"')
    assert new_pos < old_pos


# ── confirm ──────────────────────────────────────────────────────────────────


def test_confirm_marks_job_not_selected_and_audits_with_detector_tag(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")

    resp = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert resp.text == ""  # HTMX swap-out

    job_row = conn.execute("SELECT stage, reject_reason FROM jobs WHERE id='job-1'").fetchone()
    assert job_row["stage"] == "not_selected"
    assert job_row["reject_reason"] == "Company passed"

    sug_row = conn.execute("SELECT user_action, user_action_at FROM rejection_suggestions WHERE id=1").fetchone()
    assert sug_row["user_action"] == "confirmed"
    assert sug_row["user_action_at"] is not None

    audits = conn.execute("SELECT changed_by FROM audit_log WHERE job_id='job-1' ORDER BY id").fetchall()
    assert len(audits) == 2
    assert all(a["changed_by"] == "gmail_rejection_detector" for a in audits)


def test_confirm_409_when_unmatched(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")
    resp = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    assert resp.status_code == 409


def test_confirm_409_when_job_stage_outside_applied_window(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="scored")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    assert resp.status_code == 409


def test_confirm_idempotent_after_first_apply(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")

    r1 = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    r2 = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    assert r1.status_code == 200
    assert r2.status_code == 200

    # Second call must NOT re-apply handle_not_selected (no extra audit rows).
    audits = conn.execute("SELECT COUNT(*) FROM audit_log WHERE job_id='job-1'").fetchone()[0]
    assert audits == 2


def test_confirm_404_unknown_suggestion(tmp_path):
    _, client = _make_client(tmp_path)
    resp = client.post("/board/rejections-review/999/confirm", headers={"HX-Request": "true"})
    assert resp.status_code == 404


def test_confirm_non_htmx_redirects(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.post("/board/rejections-review/1/confirm", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/board/rejections-review/"


def test_confirm_unmatched_is_a_plain_409_with_the_pick_a_job_sentence(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")
    resp = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    _assert_plain_409(resp, "Choose the job this rejection was for.")


def test_confirm_with_the_matched_job_gone_is_a_plain_409_with_the_pick_a_job_sentence(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="gone")
    resp = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    _assert_plain_409(resp, "Choose the job this rejection was for.")


def test_confirm_wrong_stage_is_a_plain_409_with_the_moved_on_sentence(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="rejected")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    _assert_plain_409(
        resp, "That job isn't waiting on a reply any more, so findajob didn't record it. Reload the page."
    )


def test_reattribute_wrong_stage_is_a_plain_409_with_the_moved_on_sentence(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_job(conn, job_id="job-2", stage="scored")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.post(
        "/board/rejections-review/1/reattribute", data={"job_id": "job-2"}, headers={"HX-Request": "true"}
    )
    _assert_plain_409(resp, rejections_review.EMAIL_MOVED)
    assert conn.execute("SELECT stage FROM jobs WHERE id='job-2'").fetchone()[0] == "scored"


def test_reattribute_blank_job_is_refused_and_does_not_confirm_the_match(tmp_path):
    """FastAPI refuses an empty ``job_id`` field before the gate (as it always did); the match stays put."""
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.post("/board/rejections-review/1/reattribute", data={"job_id": ""}, headers={"HX-Request": "true"})
    assert resp.status_code == 422
    assert conn.execute("SELECT stage FROM jobs WHERE id='job-1'").fetchone()[0] == "applied"


def test_reattribute_to_an_outreach_job_by_direct_post_is_refused(tmp_path):
    """The dropdown never offers a synthetic job; a hand-made POST still must not move it."""
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_job(conn, job_id="job-outreach", stage="applied")
    conn.execute("UPDATE jobs SET synthetic = 1 WHERE id = 'job-outreach'")
    conn.commit()
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.post(
        "/board/rejections-review/1/reattribute", data={"job_id": "job-outreach"}, headers={"HX-Request": "true"}
    )
    _assert_plain_409(resp, rejections_review.PICK_JOB)
    assert conn.execute("SELECT stage FROM jobs WHERE id='job-outreach'").fetchone()[0] == "applied"
    assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE job_id='job-outreach'").fetchone()[0] == 0
    assert conn.execute("SELECT user_action FROM rejection_suggestions WHERE id=1").fetchone()[0] == "pending"


def test_confirm_and_reattribute_answer_already_with_an_empty_200_or_a_303(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1", user_action="dismissed")
    for path, data in (("confirm", None), ("reattribute", {"job_id": "job-1"})):
        hx = client.post(f"/board/rejections-review/1/{path}", data=data, headers={"HX-Request": "true"})
        assert (hx.status_code, hx.text) == (200, "")
        plain = client.post(f"/board/rejections-review/1/{path}", data=data, follow_redirects=False)
        assert (plain.status_code, plain.headers["location"]) == (303, "/board/rejections-review/")
    assert conn.execute("SELECT stage FROM jobs WHERE id='job-1'").fetchone()[0] == "applied"


def test_reattribute_unknown_suggestion_is_404(tmp_path):
    _, client = _make_client(tmp_path)
    resp = client.post("/board/rejections-review/999/reattribute", data={"job_id": "x"}, headers={"HX-Request": "true"})
    assert resp.status_code == 404


# ── dismiss ──────────────────────────────────────────────────────────────────


def test_dismiss_marks_user_action_and_leaves_job_alone(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    events: list[str] = []
    monkeypatch.setattr(rejections_review, "log_event", lambda name, **kw: events.append(name))

    resp = client.post("/board/rejections-review/1/dismiss", headers={"HX-Request": "true"})
    assert resp.status_code == 200

    sug = conn.execute("SELECT user_action FROM rejection_suggestions WHERE id=1").fetchone()
    assert sug["user_action"] == "dismissed"

    # Job stage UNTOUCHED — dismiss is "this isn't a rejection".
    job = conn.execute("SELECT stage FROM jobs WHERE id='job-1'").fetchone()
    assert job["stage"] == "applied"

    # No audit rows from a dismiss.
    audits = conn.execute("SELECT COUNT(*) FROM audit_log WHERE job_id='job-1'").fetchone()[0]
    assert audits == 0
    assert events == ["rejection_suggestion_dismissed"]


def test_dismiss_after_a_confirm_committed_keeps_the_confirm(tmp_path, monkeypatch):
    # The dismiss read the row as pending, then a Confirm committed first: the dismiss writes nothing.
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    real_load = rejections_review._load_suggestion

    def load_then_lose_the_race(db, suggestion_id):
        row = dict(real_load(db, suggestion_id))
        db.execute("UPDATE rejection_suggestions SET user_action = 'confirmed' WHERE id = ?", (suggestion_id,))
        db.commit()
        return row

    monkeypatch.setattr(rejections_review, "_load_suggestion", load_then_lose_the_race)
    resp = client.post("/board/rejections-review/1/dismiss", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    sug = conn.execute("SELECT user_action FROM rejection_suggestions WHERE id=1").fetchone()
    assert sug["user_action"] == "confirmed"
    assert sug["user_action"] != "dismissed"


# ── elsewhere (#1558) ───────────────────────────────────────────────────────


def _no_writes_for(conn: sqlite3.Connection, job_id: str) -> None:
    assert conn.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "applied"
    assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE job_id=?", (job_id,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM feedback_log WHERE job_id=?", (job_id,)).fetchone()[0] == 0


def test_elsewhere_clears_a_matched_email_without_touching_the_job(tmp_path, monkeypatch):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(rejections_review, "log_event", lambda name, **kw: events.append((name, kw)))

    resp = client.post("/board/rejections-review/1/elsewhere", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert resp.text == ""

    sug = conn.execute("SELECT user_action, user_action_at, user_chose_job_id FROM rejection_suggestions WHERE id=1")
    row = sug.fetchone()
    # Its own answer, never "No": nothing that reads 'dismissed' sees it.
    assert row["user_action"] == "elsewhere"
    assert row["user_action"] != "dismissed"
    assert row["user_action_at"]
    assert row["user_chose_job_id"] is None
    _no_writes_for(conn, "job-1")
    assert events == [("rejection_suggestion_elsewhere", {"suggestion_id": 1})]
    # The email leaves the list.
    assert 'id="suggestion-1"' not in client.get("/board/rejections-review/").text


def test_elsewhere_clears_an_unmatched_email(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")
    resp = client.post("/board/rejections-review/1/elsewhere", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/board/rejections-review/"
    assert conn.execute("SELECT user_action FROM rejection_suggestions WHERE id=1").fetchone()[0] == "elsewhere"
    _no_writes_for(conn, "job-1")


def test_elsewhere_after_another_answer_keeps_that_answer(tmp_path, monkeypatch):
    # The row was read as pending, then a Confirm committed first: this answer writes nothing.
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="applied")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    real_load = rejections_review._load_suggestion

    def load_then_lose_the_race(db, suggestion_id):
        row = dict(real_load(db, suggestion_id))
        db.execute("UPDATE rejection_suggestions SET user_action = 'confirmed' WHERE id = ?", (suggestion_id,))
        db.commit()
        return row

    events: list[str] = []
    monkeypatch.setattr(rejections_review, "_load_suggestion", load_then_lose_the_race)
    monkeypatch.setattr(rejections_review, "log_event", lambda name, **kw: events.append(name))
    resp = client.post("/board/rejections-review/1/elsewhere", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert conn.execute("SELECT user_action FROM rejection_suggestions WHERE id=1").fetchone()[0] == "confirmed"
    assert events == []


def test_elsewhere_on_an_answered_email_is_a_no_op(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, user_action="dismissed")
    resp = client.post("/board/rejections-review/1/elsewhere", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert conn.execute("SELECT user_action FROM rejection_suggestions WHERE id=1").fetchone()[0] == "dismissed"


def test_elsewhere_unknown_suggestion_is_404(tmp_path):
    _conn, client = _make_client(tmp_path)
    assert client.post("/board/rejections-review/999/elsewhere", headers={"HX-Request": "true"}).status_code == 404


def test_every_card_offers_applied_outside_findajob(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_page(conn)
    html = client.get("/board/rejections-review/").text
    for sid in (1, 2):  # matched and unmatched alike
        assert re.search(
            rf'hx-post="/board/rejections-review/{sid}/elsewhere"\s+hx-target="#suggestion-{sid}"\s+'
            rf'hx-swap="outerHTML">Applied outside findajob</button>',
            html,
        )
    assert visible_text(html).count("Applied outside findajob") == 2


# ── reattribute ──────────────────────────────────────────────────────────────


def test_reattribute_applies_to_chosen_job_and_records_user_chose(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-original", stage="applied", company="Acme Corp")
    _seed_job(conn, job_id="job-correct", stage="applied", company="Acme Corp")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-original")

    resp = client.post(
        "/board/rejections-review/1/reattribute",
        data={"job_id": "job-correct"},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200

    sug = conn.execute("SELECT user_action, user_chose_job_id FROM rejection_suggestions WHERE id=1").fetchone()
    assert sug["user_action"] == "reassigned"
    assert sug["user_chose_job_id"] == "job-correct"

    # Operator-chosen job got transitioned, original did not.
    correct = conn.execute("SELECT stage FROM jobs WHERE id='job-correct'").fetchone()
    original = conn.execute("SELECT stage FROM jobs WHERE id='job-original'").fetchone()
    assert correct["stage"] == "not_selected"
    assert original["stage"] == "applied"

    # Audit rows tagged with the detector.
    audits = conn.execute("SELECT changed_by FROM audit_log WHERE job_id='job-correct'").fetchall()
    assert len(audits) == 2
    assert all(a["changed_by"] == "gmail_rejection_detector" for a in audits)


def test_reattribute_unknown_target_job_is_a_plain_409(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")
    resp = client.post(
        "/board/rejections-review/1/reattribute",
        data={"job_id": "does-not-exist"},
        headers={"HX-Request": "true"},
    )
    _assert_plain_409(resp, rejections_review.PICK_JOB)
    assert conn.execute("SELECT user_action FROM rejection_suggestions WHERE id=1").fetchone()[0] == "pending"


# ── widget ───────────────────────────────────────────────────────────────────


def test_widget_renders_when_pending_present(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")
    resp = client.get("/board/rejections-review/widget")
    assert resp.status_code == 200
    assert "Rejection emails detected" in resp.text
    assert "1 pending review" in resp.text


def test_widget_empty_when_zero_pending(tmp_path):
    _, client = _make_client(tmp_path)
    resp = client.get("/board/rejections-review/widget")
    assert resp.status_code == 200
    assert "Rejection emails detected" not in resp.text


@pytest.mark.classic_pages
def test_dashboard_widget_inline_when_pending(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    assert "Rejection emails detected" in resp.text
    assert "1 pending review" in resp.text


@pytest.mark.classic_pages
def test_dashboard_widget_absent_when_zero(tmp_path):
    _, client = _make_client(tmp_path)
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    assert "Rejection emails detected" not in resp.text


# ── restyle on the new shell (#1405, Task 8) ─────────────────────────────────

_TEMPLATES = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web" / "templates"


def _seed_page(conn: sqlite3.Connection) -> None:
    _seed_job(conn, job_id="job-1", stage="applied", company="Acme Corp")
    _seed_job(conn, job_id="job-2", stage="interview", company="Beta Works")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1", confidence="high")
    _seed_suggestion(conn, suggestion_id=2, matched_job_id=None, confidence="low", match_status="unmatched")


def test_page_is_on_the_new_shell_and_plain(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_page(conn)
    html = client.get("/board/rejections-review/").text
    assert '<link rel="stylesheet" href="/static/ui.css">' in html
    assert "cdn.tailwindcss" not in html and "tailwind" not in html.lower()
    assert "<title>Rejection emails - findajob</title>" in html
    text = visible_text(html)
    assert (
        "findajob found these emails in your inbox. Say whether each one is a no. Nothing changes until you answer."
        in text
    )
    assert "2 waiting." in text
    assert "Yes, it's a rejection" in text
    assert "Different job…" in text and "Show the email" in text
    assert "Which job is this about?" in text and "Record rejection" in text
    assert_plain(html)


def test_card_says_which_job_or_that_it_cannot_tell(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_page(conn)
    text = visible_text(client.get("/board/rejections-review/").text)
    assert "From Acme Corp, about Senior Engineer." in text
    assert "findajob couldn't tell which job this is about." in text
    assert "“Update on your application at Acme Corp”" in text
    # One card names a job, the other says it cannot tell; neither leaks a missing value.
    assert text.count("From Acme Corp") == 1
    assert text.count("findajob couldn't tell which job this is about.") == 1
    assert "None" not in text and "From None" not in text


def test_htmx_ids_targets_and_posts_are_unchanged(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_page(conn)
    html = client.get("/board/rejections-review/").text
    assert 'id="suggestion-1"' in html and 'id="suggestion-2"' in html
    for action in ("confirm", "dismiss"):
        assert re.search(
            rf'hx-post="/board/rejections-review/1/{action}"\s+hx-target="#suggestion-1"\s+hx-swap="outerHTML"', html
        )
    assert re.search(
        r'hx-post="/board/rejections-review/2/reattribute"\s+hx-target="#suggestion-2"\s+hx-swap="outerHTML"', html
    )
    assert re.search(r'hx-post="/board/rejections-review/1/reattribute"', html)
    # An unmatched email cannot be confirmed: no confirm button for it.
    assert 'hx-post="/board/rejections-review/2/confirm"' not in html
    assert 'hx-post="/board/rejections-review/2/dismiss"' in html


def test_different_job_is_a_sheet_with_the_job_select(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_page(conn)
    html = client.get("/board/rejections-review/").text
    assert '<dialog class="sheet" id="reattribute-1"' in html
    assert 'data-sheet="reattribute-1"' in html
    assert '<select name="job_id" required>' in html
    assert "Choose…" in html
    text = visible_text(html)
    assert "Senior Engineer at Acme Corp" in text and "Senior Engineer at Beta Works" in text
    # The stage in brackets is gone from the options.
    assert "(applied)" not in text and "(interview)" not in text


def test_page_hides_sender_confidence_reason_code_and_stage(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_page(conn)
    html = client.get("/board/rejections-review/").text
    text = visible_text(html)
    assert "greenhouse" not in html and "no-reply@" not in html
    assert not re.search(r"\b(high|low|medium)\b", text, re.IGNORECASE)
    # Not in an attribute, a comment or a script either: the whole HTML.
    assert not re.search(r"\b(high|low|medium)\b", html, re.IGNORECASE)
    assert "not_selected" not in html and "Company passed" not in html
    assert "(applied)" not in html and "(interview)" not in html
    assert "received" not in text.lower()
    assert "Reattribute" not in text and "Dismiss" not in text and "Confirm" not in text


def test_email_body_is_escaped_and_under_a_disclosure(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    conn.execute(
        "UPDATE rejection_suggestions SET body_excerpt = ?, subject = ? WHERE id = 1",
        ("<img src=x onerror=alert(1)> body", "<script>alert(2)</script>"),
    )
    conn.commit()
    html = client.get("/board/rejections-review/").text
    assert "<img src=x" not in html and "<script>alert(2)" not in html
    assert "&lt;img src=x onerror=alert(1)&gt; body" in html
    assert re.search(r"<details[^>]*>\s*<summary>Show the email</summary>\s*<p>&lt;img", html)


def test_page_links_to_learned_and_spending_from_the_top_bar(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_page(conn)
    html = client.get("/board/rejections-review/").text
    top_bar = html.split("<main")[0]
    assert 'href="/learned/"' in top_bar and 'href="/spending/"' in top_bar


def test_old_widget_link_is_not_boosted(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_suggestion(conn, suggestion_id=1, matched_job_id=None, match_status="unmatched")
    html = client.get("/board/rejections-review/widget").text
    assert re.search(r'<a href="/board/rejections-review/"[^>]*hx-boost="false"', html)
    # No link to the page is left boosted: every one of them carries the opt-out.
    links = re.findall(r'<a href="/board/rejections-review/"[^>]*>', html)
    assert links and all('hx-boost="false"' in link for link in links)


def test_409_still_answers_for_the_toast(tmp_path):
    """htmx_errors.js shows the toast for an HTMX 4xx; a plain-words 409 carries the marker so the toast shows it."""
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", stage="scored")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.post("/board/rejections-review/1/confirm", headers={"HX-Request": "true"})
    _assert_plain_409(resp, rejections_review.EMAIL_MOVED)
    # The refusal changed nothing: the suggestion is still pending and the job did not move.
    assert conn.execute("SELECT user_action FROM rejection_suggestions WHERE id=1").fetchone()[0] == "pending"
    assert conn.execute("SELECT stage FROM jobs WHERE id='job-1'").fetchone()[0] == "scored"
    assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE job_id='job-1'").fetchone()[0] == 0
    assert "<html" not in resp.text.lower()  # a JSON error, not a page swapped into the card


def test_old_template_stays_in_the_tree():
    assert (_TEMPLATES / "rejections_review.html").is_file()
    assert (_TEMPLATES / "learned" / "emails.html").is_file()


# ── a matched job that is gone reads as unmatched (#1405 Task 8 review) ─────────


def test_missing_matched_job_reads_as_unmatched(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    conn.execute("DELETE FROM jobs WHERE id = 'job-1'")
    conn.commit()
    resp = client.get("/board/rejections-review/")
    assert resp.status_code == 200
    html = resp.text
    text = visible_text(html)
    assert "findajob couldn't tell which job this is about." in text
    assert "From None" not in text and "None" not in text
    assert 'hx-post="/board/rejections-review/1/confirm"' not in html
    assert "Yes, it's a rejection" not in text
    # The other answers are still there.
    assert 'hx-post="/board/rejections-review/1/dismiss"' in html
    assert "Different job…" in text


def test_present_matched_job_still_offers_yes(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1")
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    html = client.get("/board/rejections-review/").text
    assert 'hx-post="/board/rejections-review/1/confirm"' in html
    assert "couldn't tell" not in visible_text(html)


def test_job_names_are_plain_no_spec_prefix_no_none(tmp_path):
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1")
    _seed_job(conn, job_id="job-2", company="")
    conn.execute("UPDATE jobs SET title = '[SPEC] Staff Engineer', synthetic = 1 WHERE id = 'job-1'")
    conn.execute("UPDATE jobs SET title = 'Plain Role' WHERE id = 'job-2'")
    conn.commit()
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.get("/board/rejections-review/")
    assert resp.status_code == 200
    html = resp.text
    assert "From Acme Corp, about Staff Engineer." in visible_text(html)
    assert "[SPEC]" not in html
    assert "None" not in html
    # The one offered job has no company: its option is the title alone, never "Plain Role at".
    assert re.search(r'<option value="job-2">\s*Plain Role\s*</option>', html)
    assert "Plain Role at" not in html


def test_matched_job_without_a_company_reads_about_title(tmp_path):
    """String 45b (foreman 12-02): an empty company reads "About {title}.", never "From , about …"."""
    conn, client = _make_client(tmp_path)
    _seed_job(conn, job_id="job-1", company="")
    conn.execute("UPDATE jobs SET title = 'Plain Role' WHERE id = 'job-1'")
    conn.commit()
    _seed_suggestion(conn, suggestion_id=1, matched_job_id="job-1")
    resp = client.get("/board/rejections-review/")
    assert resp.status_code == 200
    text = visible_text(resp.text)
    assert "About Plain Role." in text
    assert "From ," not in text
    assert "From , about" not in text
    assert "couldn't tell which job" not in text


# ── the page's words are an explicit namespace (#1405 Task 8 review) ────────────


def test_template_words_are_an_explicit_namespace_not_the_module():
    import types

    from findajob.web.routes import rejections_review as mod

    assert isinstance(mod.WORDS, types.SimpleNamespace)
    assert not isinstance(mod.WORDS, types.ModuleType)
    assert mod.WORDS.HEADING == "Is this a rejection?"
    # Only page strings: no router, no helpers, no db code.
    assert not hasattr(mod.WORDS, "router") and not hasattr(mod.WORDS, "sqlite3")
    assert all(isinstance(v, str) for v in vars(mod.WORDS).values())


# ── an error from inside the sheet must be visible (#1405 Task 8 review) ────────

_STATIC = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web" / "static"


def test_error_script_is_loaded_and_closes_the_open_sheet(tmp_path):
    """The sheet is a modal <dialog>; the toast sits behind it, so the script closes the dialog first."""
    conn, client = _make_client(tmp_path)
    _seed_page(conn)
    html = client.get("/board/rejections-review/").text
    assert '<dialog class="sheet" id="reattribute-1"' in html
    assert 'src="/static/htmx_errors.js"' in html and 'id="htmx-error-toast"' in html
    script = client.get("/static/htmx_errors.js").text
    assert "dialog[open]" in script and ".close()" in script
    # Both failure kinds close it, before the toast is written.
    for event in ("htmx:responseError", "htmx:sendError"):
        body = script.split(f"addEventListener('{event}'", 1)[1]
        assert body.index("closeDialogOf(evt)") < body.index("toast.textContent")
    # No new dependency: the script loads nothing.
    assert "import " not in script and "http" not in script


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_error_script_closes_only_an_open_dialog_in_node(tmp_path):
    """Run the shipped script against a minimal fake DOM: the failing form's open dialog closes."""
    driver = tmp_path / "driver.js"
    driver.write_text(
        """
const fs = require('fs');
const handlers = {};
const toast = { textContent: '', classList: { remove() {}, add() {} } };
function el(open) {
  const dialog = open === null ? null : { closed: false, close() { this.closed = true; } };
  return { dialog, closest(sel) { return sel === 'dialog[open]' ? dialog : null; } };
}
global.document = {
  body: { addEventListener(name, fn) { handlers[name] = fn; } },
  getElementById(id) { return id === 'htmx-error-toast' ? toast : null; },
};
global.setTimeout = function () {};
console.error = function () {};
eval(fs.readFileSync(process.argv[2], 'utf8'));
const xhr = { status: 409, responseText: '{}', getResponseHeader() { return null; } };
const inside = el(true), outside = el(null);
handlers['htmx:responseError']({ target: inside, detail: { xhr, requestConfig: { path: '/x' } } });
handlers['htmx:responseError']({ target: outside, detail: { xhr, requestConfig: { path: '/x' } } });
const getInside = el(true), getInside2 = el(true), postInside = el(true);
handlers['htmx:responseError']({ target: getInside, detail: { xhr, requestConfig: { path: '/s', verb: 'get' } } });
handlers['htmx:sendError']({ target: getInside2, detail: { requestConfig: { path: '/s', verb: 'get' } } });
handlers['htmx:responseError']({ target: postInside, detail: { xhr, requestConfig: { path: '/s', verb: 'post' } } });
const inside2 = el(true);
handlers['htmx:sendError']({ target: inside2, detail: { requestConfig: { path: '/y' } } });
console.log(JSON.stringify({
  inside: inside.dialog.closed, inside2: inside2.dialog.closed, outsideDialog: outside.dialog,
  getInside: getInside.dialog.closed, getInside2: getInside2.dialog.closed, postInside: postInside.dialog.closed,
  toast: toast.textContent,
}));
"""
    )
    out = subprocess.run(
        ["node", str(driver), str(_STATIC / "htmx_errors.js")], capture_output=True, text=True, timeout=30, check=True
    )
    import json

    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["inside"] is True and got["inside2"] is True
    assert got["getInside"] is False and got["getInside2"] is False  # a GET keeps the sheet open
    assert got["postInside"] is True
    assert got["outsideDialog"] is None  # a request from outside any dialog closes nothing
    assert got["toast"].startswith("Network error")
