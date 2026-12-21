"""Characterization test for ``findajob.analyze_feedback.analyze``.

Builds a minimal feedback_log + jobs schema in :memory:, populates it
with a small rejection corpus, and asserts the output dict has the
documented shape. AC #3 of #558.

Behavior preserved across the M3+ extraction (pre-#558 the same logic
lived in ``scripts/analyze_feedback.py``).
"""

from __future__ import annotations

import sqlite3

import pytest
import yaml

from findajob import config_loader
from findajob.analyze_feedback import _prefilter_candidates, analyze, format_report, main


@pytest.fixture
def conn(monkeypatch):
    """In-memory DB with feedback_log + jobs at the analyze-required shape."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE feedback_log (
            id INTEGER PRIMARY KEY,
            job_id TEXT,
            title TEXT,
            company TEXT,
            relevance_score INTEGER,
            reject_reason TEXT
        );
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            title TEXT,
            company TEXT,
            source TEXT,
            url TEXT,
            stage TEXT,
            dupe_of TEXT DEFAULT '',
            relevance_score INTEGER,
            llm_relevance_score INTEGER,
            scored_by TEXT,
            synthetic INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    # Stub load_reject_reasons so _prefilter_candidates can run without
    # the real config file. Both the canonical (full) reasons set AND
    # the title-signal-reasons subset are needed.
    import findajob.analyze_feedback as af

    monkeypatch.setattr(
        af,
        "load_reject_reasons",
        lambda: (["Low Fit Score", "Already Applied", "Stale/Closed"], frozenset({"Low Fit Score"})),
    )
    return conn


def _seed_feedback(conn, job_id, title, company, score, reason, *, synthetic=0):
    """Insert a rejected ``jobs`` row and its matching ``feedback_log`` row."""
    conn.execute(
        "INSERT INTO jobs (id, title, company, source, url, stage, relevance_score, dupe_of, synthetic) "
        "VALUES (?, ?, ?, 'test', 'http://x', 'rejected', ?, '', ?)",
        (job_id, title, company, score, synthetic),
    )
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason) VALUES (?, ?, ?, ?, ?)",
        (job_id, title, company, score, reason),
    )


def test_analyze_returns_no_feedback_error_when_empty(conn):
    """Empty feedback_log → ``error`` field set, early-return shape."""
    result = analyze(conn)
    assert result["total_feedback"] == 0
    assert result.get("error") == "No feedback entries yet"


def test_analyze_with_rejections_returns_documented_shape(conn):
    """Populated DB → all 8 documented fields present in output."""
    # 3 rejections, mix of reasons + scores
    _seed_feedback(conn, "j1", "Senior Data Center Manager", "Acme", 9, "Low Fit Score")
    _seed_feedback(conn, "j2", "Junior DevOps Engineer", "Beta Corp", 8, "Low Fit Score")
    _seed_feedback(conn, "j3", "Software Engineer III", "Gamma", 4, "Already Applied")
    # 1 applied job + 1 rejected high-score job for keyword-signal computation
    conn.execute(
        "INSERT INTO jobs (id, title, company, source, url, stage, relevance_score, dupe_of) VALUES "
        "('j10', 'Senior NPI Manager', 'AppliedCo', 'jsearch', 'http://x', 'applied', 8, ''),"
        "('j11', 'Junior DevOps Engineer', 'RejectCo', 'jsearch', 'http://y', 'rejected', 8, '')"
    )
    conn.commit()

    result = analyze(conn)

    # Documented top-level fields
    assert result["total_feedback"] == 3
    assert isinstance(result["by_reason"], list)
    assert result["false_positives"] == 2  # score >= 8: j1, j2
    assert isinstance(result["fp_pct"], float)
    assert isinstance(result["fp_by_reason"], list)
    assert isinstance(result["score_distribution"], list)
    assert isinstance(result["keyword_signals"], list)
    assert isinstance(result["company_fp_counts"], list)
    assert isinstance(result["fp_by_source"], list)
    assert isinstance(result["source_fp_rates"], list)
    assert isinstance(result["fp_title_word_freq"], list)
    assert isinstance(result["prefilter_candidates"], list)
    assert "n_applied_jobs" in result
    assert "n_rejected_high_score" in result


def test_format_report_renders_without_error(conn):
    """``format_report`` produces a non-empty string for both empty + populated cases."""
    empty_report = format_report(analyze(conn))
    assert "No feedback entries yet" in empty_report

    _seed_feedback(conn, "j1", "Senior Data Center Manager", "Acme", 9, "Low Fit Score")
    conn.commit()

    populated_report = format_report(analyze(conn))
    assert "JSP FEEDBACK LOOP ANALYSIS" in populated_report
    assert "REJECTION BREAKDOWN" in populated_report
    assert "FALSE POSITIVES" in populated_report


def test_prefilter_candidates_filters_title_signal_reasons_only(monkeypatch):
    """``_prefilter_candidates`` ignores rows whose reject_reason isn't in title_signal_reasons.

    Stub sets title_signal_reasons={'Low Fit Score'}. A 'Stale/Closed'
    rejection should not contribute to the n-gram count even if it would
    otherwise meet the recurrence threshold.
    """
    import findajob.analyze_feedback as af

    monkeypatch.setattr(
        af,
        "load_reject_reasons",
        lambda: (["Low Fit Score", "Stale/Closed"], frozenset({"Low Fit Score"})),
    )

    # Three rejections sharing the n-gram "junior devops" — but two are
    # 'Stale/Closed' (not a title-signal reason), so the recurrence count
    # for filtering purposes is 1 (below min_recurrences=2).
    rejected = [
        {"title": "Junior DevOps Engineer", "reject_reason": "Low Fit Score"},
        {"title": "Junior DevOps Specialist", "reject_reason": "Stale/Closed"},
        {"title": "Junior DevOps Lead", "reject_reason": "Stale/Closed"},
    ]
    applied: list[dict] = []
    candidates = _prefilter_candidates(rejected, applied, min_recurrences=2)
    # Should be empty — only 1 row contributes to the count after filter.
    assert candidates == []


def test_main_notify_calls_ntfy_send_with_feedback_review_kind(tmp_path, monkeypatch):
    """--notify flag routes through ntfy.send() with kind='feedback_review' (#838)."""
    import findajob.analyze_feedback as af

    db_path = str(tmp_path / "pipeline.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE feedback_log (
            id INTEGER PRIMARY KEY, job_id TEXT, title TEXT, company TEXT,
            relevance_score INTEGER, reject_reason TEXT
        );
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY, title TEXT, company TEXT, source TEXT,
            url TEXT, stage TEXT, dupe_of TEXT DEFAULT '', relevance_score INTEGER,
            llm_relevance_score INTEGER, scored_by TEXT,
            synthetic INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO jobs (id, title, company, source, url, stage, relevance_score)
            VALUES ('j1', 'Engineer', 'Acme', 'test', 'http://x', 'rejected', 7);
        INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason)
            VALUES ('j1', 'Engineer', 'Acme', 7, 'Low Fit Score');
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(af, "DB_PATH", db_path)
    monkeypatch.setattr(
        af,
        "load_reject_reasons",
        lambda: (["Low Fit Score"], frozenset({"Low Fit Score"})),
    )
    monkeypatch.setattr("sys.argv", ["analyze_feedback.py", "--notify"])

    calls: list[dict] = []

    def fake_send(*, title, body, tags, kind):
        calls.append({"title": title, "body": body, "tags": tags, "kind": kind})

    monkeypatch.setattr("findajob.notifications.ntfy.send", fake_send)

    main()

    assert len(calls) == 1
    assert calls[0]["kind"] == "feedback_review"
    assert calls[0]["title"] == "JSP Feedback Analysis"
    assert calls[0]["tags"] == "magnifying_glass"
    assert "rejections" in calls[0]["body"]


# --- #1004: de-field-locked title-keyword signals (synthetic terms only) ----


def test_section3_keywords_come_from_loader_not_hardcoded(conn, monkeypatch):
    """Section 3 tracks the configured/default keyword set, not a hardcoded
    field-specific list."""
    import findajob.analyze_feedback as af

    monkeypatch.setattr(af, "load_title_signal_keywords", lambda: ("widget", "gadget"))
    _seed_feedback(conn, "r1", "Sprocket Analyst", "R", 8, "Low Fit Score")
    conn.execute(
        "INSERT INTO jobs (id, title, company, source, url, stage, relevance_score, dupe_of) VALUES "
        "('a1', 'Widget Manager', 'A', 'jsearch', 'http://a', 'applied', 8, ''),"
        "('j2', 'Gadget Lead', 'B', 'jsearch', 'http://b', 'rejected', 8, '')"
    )
    conn.commit()

    kws = {s["keyword"] for s in analyze(conn)["keyword_signals"]}
    assert kws <= {"widget", "gadget"}  # only configured keywords are tracked
    assert "widget" in kws
    assert "npi" not in kws and "data center" not in kws  # old hardcoded terms gone


def test_section6_fp_word_freq_not_field_locked(conn):
    """False-positive word frequency no longer hardcodes domain words
    (data/center/operations) in its exclusion list; universal title noise
    (manager/lead) stays suppressed."""
    _seed_feedback(conn, "f1", "Data Platform Lead", "Acme", 9, "Low Fit Score")
    _seed_feedback(conn, "f2", "Operations Manager", "Beta", 8, "Low Fit Score")
    conn.commit()

    freq = dict(analyze(conn)["fp_title_word_freq"])
    assert "data" in freq and "operations" in freq  # field words no longer excluded
    assert "manager" not in freq and "lead" not in freq  # universal noise still suppressed


def test_analyze_excludes_synthetic_feedback(conn):
    """Synthetic (speculative) rejections never count toward the analysis (#1337)."""
    _seed_feedback(conn, "s0", "Grant Writer", "Riverbend Clinic", 9, "Low Fit Score")
    _seed_feedback(conn, "s1", "[SPEC] Charge Nurse", "Maple Grove Schools", 9, "Low Fit Score", synthetic=1)
    conn.commit()

    result = analyze(conn)

    assert result["total_feedback"] == 1
    assert result["false_positives"] == 1


def test_analyze_excludes_orphan_feedback(conn):
    """A feedback row whose job no longer exists is not counted (#1337)."""
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason) "
        "VALUES ('gone', 'Data Analyst', 'Northwind Analytics', 9, 'Low Fit Score')"
    )
    conn.commit()

    assert analyze(conn)["total_feedback"] == 0


def test_analyze_counts_lowered_rejected_job_by_base_score(conn):
    """A rejected job the learning trial lowered 8->6 still counts as a 7+ rejection (#1391)."""
    _seed_feedback(conn, "j1", "Ops Lead", "Acme", 8, "Low Fit Score")
    conn.execute("UPDATE jobs SET relevance_score=6, llm_relevance_score=8, scored_by='llm' WHERE id='j1'")
    conn.commit()

    result = analyze(conn)

    assert result["n_rejected_high_score"] == 1
    assert result["fp_by_source"] == [("test", 1)]
    assert result["source_fp_rates"][0]["total_scored_7plus"] == 1


def _scope_rows(reason):
    return [{"title": t, "reject_reason": reason} for t in ("Junior Widget Lead", "Junior Widget Analyst")]


def _reasons_file(monkeypatch, tmp_path, reasons, ticked, scopes=None):
    """A real reject_reasons.yaml, read by the real loaders."""
    path = tmp_path / "reject_reasons.yaml"
    data = {"reasons": reasons, "title_signal_reasons": ticked}
    if scopes:
        data["scorer_scope"] = scopes
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", path)


def _feeds(reason):
    return bool(_prefilter_candidates(_scope_rows(reason), [], min_recurrences=2))


@pytest.mark.parametrize(
    ("scopes", "expect_candidate"),
    [
        ({"Geography": "none"}, False),
        ({"Geography": "company"}, False),
        (None, False),  # no saved answer: the shipped default (Just this posting) is the answer
        ({"Geography": "role"}, True),
    ],
)
def test_ticked_reason_answered_not_about_the_job_kind_feeds_no_rule(monkeypatch, tmp_path, scopes, expect_candidate):
    _reasons_file(monkeypatch, tmp_path, ["Geography", "Not a good fit"], ["Geography"], scopes)
    assert _feeds("Geography") is expect_candidate


def test_ticked_custom_reason_with_no_answer_still_feeds(monkeypatch, tmp_path):
    _reasons_file(monkeypatch, tmp_path, ["Wrong Widget"], ["Wrong Widget"])
    assert _feeds("Wrong Widget")


def test_ticked_shipped_role_reason_with_no_answer_still_feeds(monkeypatch, tmp_path):
    _reasons_file(monkeypatch, tmp_path, ["Skills Mismatch"], ["Skills Mismatch"])
    assert _feeds("Skills Mismatch")


def test_ticked_label_that_is_not_a_listed_reason_still_feeds(monkeypatch, tmp_path):
    """Hand-edited yaml can tick a label it does not list; it has no answer, so it feeds."""
    _reasons_file(monkeypatch, tmp_path, ["Skills Mismatch"], ["Geography"])
    assert _feeds("Geography")


def test_legacy_label_follows_its_new_labels_scope(monkeypatch, tmp_path):
    _reasons_file(monkeypatch, tmp_path, ["Not a good fit"], ["Not a good fit"], {"Not a good fit": "none"})
    assert not _feeds("Low Fit Score")


def test_legacy_label_listed_itself_follows_its_own_answer(monkeypatch, tmp_path):
    """A file that lists "Low Fit Score" is read as written, as the scorer reads it (#1559)."""
    _reasons_file(monkeypatch, tmp_path, ["Low Fit Score"], ["Low Fit Score"], {"Low Fit Score": "none"})
    assert not _feeds("Low Fit Score")
    _reasons_file(
        monkeypatch, tmp_path, ["Low Fit Score", "Not a good fit"], ["Low Fit Score"], {"Low Fit Score": "none"}
    )
    assert not _feeds("Low Fit Score")
