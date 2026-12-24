"""De-jargon guard for findajob.notifications user-facing subcommands (#151).

Three subcommands are direct user nudges (notifications a non-technical
user reads): daily-stats, apply-reminder, feedback-review. Their
body strings must avoid pipeline-internal jargon. Operator diagnostics
(health-check) keeps its technical detail; only the title is branded.

Post-#537: per-command modules live in `findajob.notifications.*`; the
test monkeypatches the `send` binding inside each command module's
namespace (which is where the `from .ntfy import send` reference lives).
"""

from __future__ import annotations

import inspect
import json
import re
import sqlite3
from pathlib import Path

import pytest

from findajob.scoring_loop import WeeklySummary

REPO = Path(__file__).resolve().parents[1]
NOTIFY_PKG = REPO / "src" / "findajob" / "notifications"

# Pipeline-internal terms that must not appear in user-facing notification bodies.
# Operator-facing subcommands (health-check) are exempt.
USER_FACING_JARGON = (
    "manual_review",
    "feedback_log",
    "Sheet1",
    "ntfy",
    "DeepSeek",
    "GPT-",
    "Materials drafted",
    "False positives",
    "False positive",
    "Top FP",
    "Prefilter candidates",
    "triage backlog",
    "Flag for Prep",
    "Dashboard",  # web /board page name; surface as "matches" / "review" instead
)

BRAND = "💼 findajob"


@pytest.fixture
def fixtured_db(tmp_path, monkeypatch):
    """Set up a tmp pipeline.db, point ntfy.DB_PATH at it, and capture send() calls."""
    db = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            company TEXT NOT NULL DEFAULT '',
            stage TEXT DEFAULT 'scored',
            relevance_score INTEGER,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            stage_updated TEXT,
            apply_flag INTEGER DEFAULT 0,
            dupe_of TEXT DEFAULT '',
            prep_folder_path TEXT,
            synthetic INTEGER NOT NULL DEFAULT 0,
            score_status TEXT,
            scored_by TEXT,
            llm_relevance_score INTEGER,
            shadow_adjustment INTEGER NOT NULL DEFAULT 0,
            shadow_evidence TEXT,
            archived_at TEXT
        );
        CREATE TABLE audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            field_changed TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            changed_at TEXT DEFAULT (datetime('now')),
            changed_by TEXT DEFAULT 'system'
        );
        CREATE TABLE feedback_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT,
            reason TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE prep_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL UNIQUE,
            action TEXT NOT NULL,
            queued_at TEXT DEFAULT (datetime('now')),
            hold_reason TEXT
        );
        INSERT INTO jobs (id, title, stage, relevance_score) VALUES ('a','t','scored',8);
        INSERT INTO jobs (id, title, stage, relevance_score, apply_flag)
            VALUES ('b','t','scored',9,1);
        INSERT INTO jobs (id, title, stage) VALUES ('c','t','materials_drafted');
        INSERT INTO jobs (id, title, stage) VALUES ('d','t','applied');
        INSERT INTO jobs (id, title, stage) VALUES ('e','t','rejected');
        INSERT INTO jobs (id, title, stage) VALUES ('f','t','waitlisted');
        INSERT INTO jobs (id, title, stage) VALUES ('g','t','manual_review');
        """
    )
    conn.commit()
    conn.close()

    from findajob.notifications import ntfy

    monkeypatch.setattr(ntfy, "DB_PATH", str(db))

    sent: list[dict] = []

    def fake_send(title, body, **kw):
        sent.append({"title": title, "body": body, **kw})

    return db, sent, fake_send


def _assert_no_jargon(body: str, label: str):
    for token in USER_FACING_JARGON:
        assert token not in body, f"{label} body contains pipeline jargon {token!r}: {body!r}"


def test_daily_stats_is_branded_and_plain_english(fixtured_db, monkeypatch):
    _db, sent, fake_send = fixtured_db
    from findajob.notifications import daily_stats

    monkeypatch.setattr(daily_stats, "send", fake_send)
    daily_stats.cmd_daily_stats()

    assert sent, "send() not called"
    msg = sent[0]
    assert msg["title"].startswith(BRAND), f"title not branded: {msg['title']!r}"
    _assert_no_jargon(msg["body"], "daily-stats")


def test_apply_reminder_is_branded_and_plain_english(fixtured_db, monkeypatch):
    _db, sent, fake_send = fixtured_db
    from findajob.notifications import apply_reminder

    monkeypatch.setattr(apply_reminder, "send", fake_send)
    apply_reminder.cmd_apply_reminder()

    assert sent, "send() not called"
    msg = sent[0]
    assert msg["title"].startswith(BRAND), f"title not branded: {msg['title']!r}"
    _assert_no_jargon(msg["body"], "apply-reminder")
    # The checklist names the buttons the new pages show, not the retired board's verbs (#1406).
    assert "Research it or Pass on each" in msg["body"]
    assert "for you to check\n" in msg["body"]
    for old in ("flag the keepers", "promote or pass", "for you to review"):
        assert old not in msg["body"]


def test_apply_reminder_quips_have_no_tech_specific_jokes():
    quips_to_keep = (
        "The perfect resume is the enemy of the submitted one. Go click Apply.",
        "Your resume can't apply to itself. We checked. Open a tab.",
    )
    from findajob.notifications import apply_reminder

    src = inspect.getsource(apply_reminder)
    for token in ("DeepSeek", "GPT-", "ChatGPT", "Claude ", "the pipeline", "the Dashboard"):
        assert token not in src, f"apply_reminder source contains tech-specific token {token!r}"
    for q in quips_to_keep:
        assert q in src, f"expected quip missing: {q!r}"


def test_feedback_review_is_branded_and_plain_english(fixtured_db, monkeypatch):
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.setattr(feedback_review, "send", fake_send)

    # cmd_feedback_review only sends when feedback_log has >= 10 entries.
    _seed_rejects(db, real=15)

    feedback_review.cmd_feedback_review()
    assert sent, "send() not called for >=10 feedback entries"
    msg = sent[0]
    assert msg["title"].startswith(BRAND), f"title not branded: {msg['title']!r}"
    _assert_no_jargon(msg["body"], "feedback-review")


def _seed_rejects(db, *, real=0, synthetic=0, orphan=0):
    """Seed rejected jobs and their feedback_log rows (#1337)."""
    conn = sqlite3.connect(db)
    for kind, n, synth in (("r", real, 0), ("s", synthetic, 1)):
        for i in range(n):
            job_id = f"fb-{kind}{i}"
            conn.execute(
                "INSERT INTO jobs (id, title, stage, synthetic) VALUES (?, 'Grant Writer', 'rejected', ?)",
                (job_id, synth),
            )
            conn.execute("INSERT INTO feedback_log (job_id, reason) VALUES (?, 'too senior')", (job_id,))
    for i in range(orphan):
        conn.execute("INSERT INTO feedback_log (job_id, reason) VALUES (?, 'too senior')", (f"gone{i}",))
    conn.commit()
    conn.close()


_LEARNING_OPENING = "findajob is learning from the jobs you turn down."

# The copy rules for text a user reads (#1337): no signed numbers, decimals,
# "/10", or technical words. Plain job counts are allowed.
_COPY_BANNED = (
    re.compile(r"(?<![\w])[+\-\u2212]\d"),
    re.compile(r"\d\.\d"),
    re.compile(r"/10"),
    re.compile(r"shadow|would-score|would score|loop|evidence|scope", re.IGNORECASE),
)


def _assert_copy_rules(text: str) -> None:
    for pattern in _COPY_BANNED:
        assert not pattern.search(text), f"copy rule {pattern.pattern!r} broken in {text!r}"


def _seed_would_lower(db, *, job_id="wl0", n=1, reasons=("Skills Mismatch",), status="would_lower"):
    """Seed one eligible scored job with stored evidence naming reject neighbours."""
    evidence = {
        "v": 1,
        "mode": "shadow",
        "status": status,
        "role": {"n": n},
        "company": {"n": 0},
        "neighbors": [
            {"title": "Grant Writer", "company": "Riverbend Clinic", "reason": r, "kind": "reject", "age_days": 3}
            for r in reasons
        ],
    }
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (id, title, company, stage, score_status, scored_by, llm_relevance_score, shadow_evidence) "
        "VALUES (?, 'Grant Writer', 'Northwind Analytics', 'scored', 'scored', 'llm', 8, ?)",
        (job_id, json.dumps(evidence)),
    )
    conn.commit()
    conn.close()


_ANALYSIS_JSON = json.dumps(
    {
        "total_feedback": 15,
        "false_positives": 4,
        "fp_pct": 26.7,
        "by_reason": [["Skills Mismatch", 9], ["Geography", 4]],
        "company_fp_counts": [["Riverbend Clinic", 3]],
        "keyword_signals": [{"keyword": "grant", "ratio": 0.2, "rejected_n": 5}],
    }
)
_REAL_BODY_LINE = "Most common reason for passing: Skills Mismatch (9 times)"


def _stub_analysis(monkeypatch, feedback_review, stdout=_ANALYSIS_JSON):
    """Make analyze_feedback --json answer with canned output.

    Without this, cmd_feedback_review reads the checkout's own data/pipeline.db
    and the fixture never reaches the real message body.
    """

    class _Done:
        returncode = 0

    done = _Done()
    done.stdout = stdout  # type: ignore[attr-defined]
    monkeypatch.setattr(feedback_review.subprocess, "run", lambda *a, **kw: done)


def _learning_sentence(body: str) -> str:
    """The learning sentence: it starts at the opener in shadow mode and at "findajob ranked" when on."""
    start = body.index(_LEARNING_OPENING) if _LEARNING_OPENING in body else body.index("findajob ranked")
    return body[start:].splitlines()[0]


def test_feedback_review_adds_learning_sentence(fixtured_db, monkeypatch):
    """One lowered job this week adds the plain-language learning sentence after the real body (#1337)."""
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review)
    _seed_rejects(db, real=15)
    _seed_would_lower(db)

    feedback_review.cmd_feedback_review()
    body = sent[0]["body"]
    assert _REAL_BODY_LINE in body
    assert body.index(_REAL_BODY_LINE) < body.index(_LEARNING_OPENING)
    assert '"Skills Mismatch"' in body
    assert "It isn't acting on this yet." in body
    assert "ranked 1 new job lower because it looks like ones you passed on" in body
    _assert_no_jargon(body, "feedback-review")
    sentence = _learning_sentence(body)
    print("WEEKLY SENTENCE:", sentence)
    _assert_copy_rules(sentence)


def test_feedback_review_learning_sentence_plural(fixtured_db, monkeypatch):
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review)
    _seed_rejects(db, real=15)
    _seed_would_lower(db, job_id="wl0")
    _seed_would_lower(db, job_id="wl1")

    feedback_review.cmd_feedback_review()
    body = sent[0]["body"]
    assert _REAL_BODY_LINE in body
    _assert_no_jargon(body, "feedback-review")
    sentence = _learning_sentence(body)
    print("WEEKLY SENTENCE (plural):", sentence)
    assert "ranked 2 new jobs lower because they look like ones you passed on" in sentence
    _assert_copy_rules(sentence)


def _seed_lowered(db, job_id, *, lowered):
    """Seed a would_lower row; ``lowered`` decides whether its score was really cut."""
    _seed_would_lower(db, job_id=job_id)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE jobs SET relevance_score = ? WHERE id = ?", (6 if lowered else 8, job_id))
    conn.commit()
    conn.close()


@pytest.mark.parametrize(
    ("n", "phrase"),
    [(1, "ranked 1 new job lower because it looks like"), (2, "ranked 2 new jobs lower because they look like")],
)
def test_feedback_review_on_mode_sentence(fixtured_db, monkeypatch, n, phrase):
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review)
    _seed_rejects(db, real=15)
    for i in range(n):
        _seed_lowered(db, f"on{i}", lowered=True)

    feedback_review.cmd_feedback_review()
    body = sent[0]["body"]
    sentence = _learning_sentence(body)
    assert phrase in body
    assert _LEARNING_OPENING not in body
    assert "\nfindajob ranked " in body
    assert 'passed on for "Skills Mismatch".' in body
    assert "would have" not in body
    assert "isn't acting" not in body
    _assert_no_jargon(body, "feedback-review")
    _assert_copy_rules(sentence)


def test_feedback_review_on_mode_counts_only_really_lowered(fixtured_db, monkeypatch):
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review)
    _seed_rejects(db, real=15)
    _seed_lowered(db, "kept", lowered=False)
    _seed_lowered(db, "cut", lowered=True)

    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "shadow")
    feedback_review.cmd_feedback_review()
    assert "would have ranked 2 new jobs lower" in sent[-1]["body"]

    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    feedback_review.cmd_feedback_review()
    assert "findajob ranked 1 new job lower because it looks like" in sent[-1]["body"]


def test_feedback_review_learning_sentence_on_the_fallback_body(fixtured_db, monkeypatch):
    """When the analysis gives nothing, the short fallback body still carries the sentence (#1337)."""
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review, stdout="")
    _seed_rejects(db, real=15)
    _seed_would_lower(db)

    feedback_review.cmd_feedback_review()
    body = sent[0]["body"]
    assert "Most common reason" not in body
    assert body.index("You've passed on 15 jobs so far.") < body.index(_LEARNING_OPENING)
    _assert_no_jargon(body, "feedback-review")
    _assert_copy_rules(_learning_sentence(body))


def test_feedback_review_links_to_the_you_passed_list(fixtured_db, monkeypatch):
    """Both bodies (the full analysis and the short fallback) end with the All jobs "You passed" link (#1406)."""
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _seed_rejects(db, real=15)
    for stdout in (_ANALYSIS_JSON, ""):
        sent.clear()
        _stub_analysis(monkeypatch, feedback_review, stdout=stdout)
        feedback_review.cmd_feedback_review()
        body = sent[0]["body"]
        assert "Review your passes: " in body
        assert re.search(r"Review your passes: \S*/jobs/\?view=you-passed(\n|$)", body)
        assert "/board/rejected" not in body


def test_feedback_review_no_learning_sentence_without_would_lower(fixtured_db, monkeypatch):
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review)
    _seed_rejects(db, real=15)
    _seed_would_lower(db, status="below_threshold")

    feedback_review.cmd_feedback_review()
    assert _REAL_BODY_LINE in sent[0]["body"]
    assert _LEARNING_OPENING not in sent[0]["body"]


def test_feedback_review_no_learning_sentence_when_off(fixtured_db, monkeypatch):
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "off")
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review)
    _seed_rejects(db, real=15)
    _seed_would_lower(db)

    feedback_review.cmd_feedback_review()
    assert _REAL_BODY_LINE in sent[0]["body"]
    assert _LEARNING_OPENING not in sent[0]["body"]


def test_feedback_review_no_learning_sentence_without_a_nameable_reason(fixtured_db, monkeypatch):
    """A summary with no reason to name leaves the sentence out (#1337)."""
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review)
    monkeypatch.setattr(
        feedback_review, "weekly_summary", lambda conn, *, now, days=7: WeeklySummary(count=2, top_reason=None)
    )
    _seed_rejects(db, real=15)

    feedback_review.cmd_feedback_review()
    assert _REAL_BODY_LINE in sent[0]["body"]
    assert _LEARNING_OPENING not in sent[0]["body"]


def test_feedback_review_learning_sentence_not_sent_below_threshold(fixtured_db, monkeypatch):
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(feedback_review, "send", fake_send)
    _stub_analysis(monkeypatch, feedback_review)
    _seed_rejects(db, real=5)
    _seed_would_lower(db)

    feedback_review.cmd_feedback_review()
    assert not sent


def test_feedback_review_survives_a_database_without_the_learning_columns(tmp_path, monkeypatch):
    """A database that lacks the shadow columns must not stop the push, and the miss is logged (#1337)."""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE jobs (id TEXT PRIMARY KEY, title TEXT, synthetic INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE feedback_log (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, reason TEXT);
        """
    )
    for i in range(12):
        conn.execute("INSERT INTO jobs (id, title) VALUES (?, 'Grant Writer')", (f"o{i}",))
        conn.execute("INSERT INTO feedback_log (job_id, reason) VALUES (?, 'too senior')", (f"o{i}",))
    conn.commit()
    conn.close()

    from findajob import audit
    from findajob.notifications import feedback_review, ntfy

    log_path = tmp_path / "events.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log_path))
    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(ntfy, "DB_PATH", str(db))
    monkeypatch.setattr(feedback_review, "DB_PATH", str(db))
    _stub_analysis(monkeypatch, feedback_review)
    sent: list[dict] = []
    monkeypatch.setattr(feedback_review, "send", lambda title, body, **kw: sent.append({"body": body}))

    feedback_review.cmd_feedback_review()
    assert sent, "the push must still go out"
    assert _REAL_BODY_LINE in sent[0]["body"]
    assert _LEARNING_OPENING not in sent[0]["body"]
    events = [json.loads(line)["event"] for line in log_path.read_text().splitlines()]
    assert "learning_summary_unavailable" in events


def test_feedback_review_count_skips_synthetic_and_orphan_rows(fixtured_db, monkeypatch):
    """The 'passed on N jobs' count matches analyze_feedback: no synthetic or orphan rows (#1337)."""
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.setattr(feedback_review, "send", fake_send)
    _seed_rejects(db, real=12, synthetic=3, orphan=2)

    feedback_review.cmd_feedback_review()
    assert sent, "send() not called for 12 real rejects"
    assert "passed on 12 jobs" in sent[0]["body"]
    assert "passed on 17 jobs" not in sent[0]["body"]


def test_feedback_review_synthetic_only_sends_nothing(fixtured_db, monkeypatch):
    """Synthetic rejects never count toward the send threshold (#1337)."""
    db, sent, fake_send = fixtured_db
    from findajob.notifications import feedback_review

    monkeypatch.setattr(feedback_review, "send", fake_send)
    _seed_rejects(db, synthetic=10)

    feedback_review.cmd_feedback_review()
    assert not sent


def test_all_send_titles_are_branded():
    """Every send() call site (except the passthrough send-raw) must use the
    💼 findajob brand prefix on its title literal.

    Post-extraction: scan all per-command modules in
    `src/findajob/notifications/`. send_raw.py is exempt (passthrough).
    """
    titles: list[str] = []
    for module_path in NOTIFY_PKG.glob("*.py"):
        if module_path.name in {"__init__.py", "cli.py", "ntfy.py", "send_raw.py"}:
            continue
        text = module_path.read_text()
        # Match send("Title", ...) or send(\n    "Title",\n    ...)
        titles.extend(re.findall(r'send\(\s*["\']([^"\']+)["\']', text))

    assert titles, "regex failed to find any send() title literals across notification modules"
    unbranded = [t for t in titles if not t.startswith(BRAND)]
    assert not unbranded, f"unbranded send() titles: {unbranded}"
