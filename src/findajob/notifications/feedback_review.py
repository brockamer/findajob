"""Analysis of jobs the user has passed on — user-facing."""

import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime

from findajob.audit import log_event
from findajob.db import connect
from findajob.notifications.ntfy import DB_PATH, _p, _runtime, db_connect, send
from findajob.paths import IMAGE_ROOT
from findajob.scoring_loop import learned_adjustment_mode, weekly_summary
from findajob.web.all_jobs import view_url


def refresh_filter_proposals(db_path: str) -> int:
    """Mine new prefilter proposals into the queue. Returns count inserted."""
    from findajob import filter_proposals

    conn = connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return filter_proposals.generate_proposals(conn)
    finally:
        conn.close()


def cmd_feedback_review() -> None:
    THRESHOLD = 10

    conn = db_connect()
    # Same rows analyze_feedback counts, so the message's numbers agree.
    count = conn.execute(
        "SELECT COUNT(*) FROM feedback_log f JOIN jobs j ON j.id = f.job_id WHERE j.synthetic = 0"
    ).fetchone()[0]
    conn.close()

    if count < THRESHOLD:
        print(f"feedback_log has {count} entries — below threshold ({THRESHOLD}). No ping sent.")
        return

    web_base_url = _runtime()["web_base_url"]

    # Run analyze_feedback.py and capture key stats for the notification
    try:
        result = subprocess.run(
            [sys.executable, f"{IMAGE_ROOT}/scripts/analyze_feedback.py", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        data = json.loads(result.stdout) if result.stdout else {}
    except Exception:
        data = {}

    if data and not data.get("error"):
        fp = data.get("false_positives", 0)
        fp_pct = data.get("fp_pct", 0)
        top_reason = data["by_reason"][0] if data.get("by_reason") else ("?", 0)
        top_company = data["company_fp_counts"][0] if data.get("company_fp_counts") else ("?", 0)
        bad_kws = [
            kw["keyword"] for kw in data.get("keyword_signals", []) if kw["ratio"] < 0.4 and kw["rejected_n"] >= 3
        ][:4]
        body = (
            f"You've passed on {count} jobs so far.\n"
            f"{fp} of those were strong matches the ranker recommended ({fp_pct}%) — these are where it got it wrong.\n"
            f"Most common reason for passing: {top_reason[0]} ({top_reason[1]} times)\n"
            f"Company you keep passing on: {top_company[0]} ({top_company[1]} times)\n"
            + (f"Words that often signal a pass: {', '.join(bad_kws)}\n" if bad_kws else "")
            + f"Review your passes: {web_base_url}{view_url('you-passed')}"
        )
    else:
        body = f"You've passed on {count} jobs so far.\nReview your passes: {web_base_url}{view_url('you-passed')}"

    # What findajob is learning from the passes (#1337). Its own guard: a database
    # without the learning columns must not stop the push.
    try:
        mode = learned_adjustment_mode()
        if mode in ("shadow", "on"):
            learning_conn = db_connect()
            try:
                if mode == "on":
                    summary = weekly_summary(learning_conn, now=datetime.now(UTC), lowered_only=True)
                else:
                    summary = weekly_summary(learning_conn, now=datetime.now(UTC))
            finally:
                learning_conn.close()
            if summary is not None and summary.top_reason:
                looks = "it looks" if summary.count == 1 else "they look"
                if mode == "on":
                    body += (
                        "\nfindajob is learning from the jobs you turn down. "
                        f"findajob ranked {_p(summary.count, 'new job')} lower because "
                        f'{looks} like ones you passed on for "{summary.top_reason}".'
                    )
                else:
                    body += (
                        "\nfindajob is learning from the jobs you turn down. "
                        f"This week it would have ranked {_p(summary.count, 'new job')} lower because "
                        f'{looks} like ones you passed on for "{summary.top_reason}". '
                        "It isn't acting on this yet."
                    )
    except sqlite3.Error as e:
        log_event("learning_summary_unavailable", error=str(e))

    # Refresh filter proposals and surface pending count in the notification.
    try:
        refresh_filter_proposals(DB_PATH)
        _conn = db_connect()
        try:
            pending = _conn.execute("SELECT COUNT(*) FROM filter_proposals WHERE status='pending'").fetchone()[0]
        finally:
            _conn.close()
        if pending > 0:
            body += f"\n{pending} filter proposal(s) to review → /board/filter-proposals/"
    except Exception as e:
        log_event("filter_proposal_refresh_failed", error=str(e))

    send("💼 findajob — feedback check", body, priority="default", tags="magnifying", kind="feedback_review")
