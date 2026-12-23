"""Tests for scoring.py normalization and helpers."""

import json
import sqlite3

import pytest

from findajob import scoring
from findajob.scoring import _normalize_llm_output
from tests.fetch_stand_ins import FETCH_STAND_INS


class TestNormalizeLlmOutput:
    """Test _normalize_llm_output fixes common LLM output issues."""

    def _make_raw(self, **overrides):
        base = {
            "score_status": "scored",
            "relevance_score": 7,
            "interview_likelihood": 6,
            "strengths_alignment": "Good fit.",
            "industry_sector": "Technology",
            "comp_estimate": "$150k-200k",
            "ai_notes": "Solid match.",
            "score_flag_reason": None,
            "remote_status": "Remote",
        }
        base.update(overrides)
        return json.dumps(base)

    def test_passthrough_valid(self):
        raw = self._make_raw(remote_status="Remote")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Remote"

    def test_remote_friendly_maps_to_remote(self):
        raw = self._make_raw(remote_status="Remote-Friendly")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Remote"

    def test_remote_friendly_travel_maps_to_remote(self):
        raw = self._make_raw(remote_status="Remote-Friendly (Travel-Required)")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Remote"

    def test_remote_friendly_travel_v2(self):
        raw = self._make_raw(remote_status="Remote-Friendly (Travel Required)")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Remote"

    def test_hybrid_passthrough(self):
        raw = self._make_raw(remote_status="Hybrid")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Hybrid"

    def test_hybrid_flexible(self):
        raw = self._make_raw(remote_status="Hybrid/Flexible")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Hybrid"

    def test_onsite_passthrough(self):
        raw = self._make_raw(remote_status="Onsite")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Onsite"

    def test_on_site_variant(self):
        raw = self._make_raw(remote_status="On-Site")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Onsite"

    def test_in_office(self):
        raw = self._make_raw(remote_status="In-Office")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Onsite"

    def test_unknown_passthrough(self):
        raw = self._make_raw(remote_status="Unknown")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Unknown"

    def test_unrecognized_maps_to_unknown(self):
        raw = self._make_raw(remote_status="Flexible with Travel")
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Unknown"

    def test_clamp_negative_score(self):
        raw = self._make_raw(relevance_score=-1)
        result = json.loads(_normalize_llm_output(raw))
        assert result["relevance_score"] == 1

    def test_clamp_zero_score(self):
        raw = self._make_raw(relevance_score=0)
        result = json.loads(_normalize_llm_output(raw))
        assert result["relevance_score"] == 1

    def test_clamp_high_score(self):
        raw = self._make_raw(relevance_score=15)
        result = json.loads(_normalize_llm_output(raw))
        assert result["relevance_score"] == 10

    def test_clamp_interview_likelihood(self):
        raw = self._make_raw(interview_likelihood=-1)
        result = json.loads(_normalize_llm_output(raw))
        assert result["interview_likelihood"] == 1

    def test_invalid_json_passthrough(self):
        raw = "not valid json at all"
        assert _normalize_llm_output(raw) == raw

    def test_markdown_fenced(self):
        inner = self._make_raw(remote_status="Remote-Friendly")
        raw = f"```json\n{inner}\n```"
        result = json.loads(_normalize_llm_output(raw))
        assert result["remote_status"] == "Remote"

    def test_null_scores_untouched(self):
        raw = self._make_raw(relevance_score=None, interview_likelihood=None)
        result = json.loads(_normalize_llm_output(raw))
        assert result["relevance_score"] is None
        assert result["interview_likelihood"] is None


def test_feedback_clusters_exclude_synthetic(tmp_path):
    """The rejection-history hint (built only by the #1331 eval since #1391) must
    not include rejection history from synthetic jobs. Even if a synthetic-job rejection bypassed the write-time
    guard (data already in feedback_log from before the guard landed), the
    read-time filter excludes it."""
    import sqlite3

    from findajob import scoring

    db_path = tmp_path / "test_pipeline.db"

    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            fingerprint TEXT UNIQUE,
            title TEXT,
            company TEXT,
            synthetic INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE feedback_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            title TEXT NOT NULL,
            company TEXT NOT NULL,
            relevance_score INTEGER,
            reject_reason TEXT NOT NULL,
            jd_excerpt TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
    """)
    # Two rejected jobs: one synthetic, one real, same reason.
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, title, company, synthetic) VALUES (?, ?, ?, ?, ?)",
        ("syn1", "fp-syn", "[SPEC] X Eng", "PSI", 1),
    )
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, title, company, synthetic) VALUES (?, ?, ?, ?, ?)",
        ("real1", "fp-real", "Real X Eng", "RealCo", 0),
    )
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason) VALUES (?, ?, ?, ?, ?)",
        ("syn1", "[SPEC] X Eng", "PSI", 7, "Fit Mismatch"),
    )
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason) VALUES (?, ?, ?, ?, ?)",
        ("real1", "Real X Eng", "RealCo", 7, "Fit Mismatch"),
    )
    conn.commit()
    block = scoring.format_feedback_block(scoring._feedback_clusters(conn))
    conn.close()
    assert "Real X Eng" in block
    assert "[SPEC]" not in block, "synthetic rejection title leaked into feedback block"
    # Should report "1x" (the real one), not "2x"
    assert '1x "Fit Mismatch"' in block


def test_score_job_llm_branch_has_scored_by(monkeypatch):
    from unittest.mock import MagicMock

    from findajob.scoring import score_job

    fake_result = MagicMock()
    fake_result.text = (
        '{"score_status":"scored","relevance_score":7,"interview_likelihood":6,'
        '"strengths_alignment":"good","industry_sector":"tech","comp_estimate":"",'
        '"ai_notes":"","score_flag_reason":null,"remote_status":"Remote"}'
    )
    fake_result.usage = MagicMock(prompt_tokens=100, completion_tokens=50, cost=0.001)
    fake_result.model = "openrouter:test/scorer"

    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: fake_result)
    monkeypatch.setattr("findajob.scoring.prefilter_score", lambda *a, **kw: (None, None))

    result, latency, completion = score_job(
        title="Operations Program Manager",
        company="Some Company",
        location="Remote",
        jd_text="A long usable JD about running operations programs. " * 20,
        candidate_profile="CANDIDATE PROFILE: example",
    )
    assert result["scored_by"] == "llm"
    assert "company_tier" in result


# ── Location constraints (#1217) ──────────────────────────────────────────────

_USABLE_JD = "A long usable JD about running operations programs. " * 20


def _llm_json(relevance: int, flag: str | None) -> str:
    return json.dumps(
        {
            "score_status": "scored",
            "relevance_score": relevance,
            "interview_likelihood": 6,
            "strengths_alignment": "x",
            "industry_sector": None,
            "comp_estimate": None,
            "ai_notes": "",
            "score_flag_reason": flag,
            "remote_status": "Onsite",
        }
    )


@pytest.mark.parametrize(
    "flag",
    [
        "location_mismatch",
        "Location mismatch",
        "LOCATION_MISMATCH",
        "location-mismatch",
        "location_mismatch: posting is in another city",
    ],
)
def test_normalize_caps_a_flagged_location_mismatch_at_3(flag):
    out = json.loads(_normalize_llm_output(_llm_json(8, flag)))
    assert out["relevance_score"] == 3
    assert out["score_flag_reason"] == "location_mismatch"


def test_normalize_keeps_a_flagged_score_already_at_or_below_3():
    out = json.loads(_normalize_llm_output(_llm_json(2, "location_mismatch")))
    assert out["relevance_score"] == 2


@pytest.mark.parametrize("flag", [None, "Seniority unclear"])
def test_normalize_leaves_an_unflagged_score_alone(flag):
    out = json.loads(_normalize_llm_output(_llm_json(8, flag)))
    assert out["relevance_score"] == 8
    assert out["score_flag_reason"] == flag


def _denver_targets(tmp_path, monkeypatch):
    from findajob import location_gate

    f = tmp_path / "target_locations.txt"
    f.write_text("Denver, CO\nRemote\n")
    monkeypatch.setattr(location_gate, "_TARGET_LOCATIONS_PATH", f)


def _capture_complete(monkeypatch) -> dict:
    from unittest.mock import MagicMock

    captured: dict = {}
    fake = MagicMock()
    fake.text = _llm_json(7, None)
    fake.model = "openrouter:test/scorer"

    def _complete(**kw):
        captured.update(kw)
        return fake

    monkeypatch.setattr("findajob.scoring.complete", _complete)
    return captured


def test_score_job_prefilters_an_out_of_area_posting_without_the_llm(tmp_path, monkeypatch):
    from findajob.scoring import score_job

    _denver_targets(tmp_path, monkeypatch)
    captured = _capture_complete(monkeypatch)

    result, latency, completion = score_job(
        "Product Manager", "Acme", "Seoul, South Korea", _USABLE_JD, "CANDIDATE PROFILE: example"
    )
    assert result["relevance_score"] == 2
    assert result["score_flag_reason"] == "location_mismatch"
    assert completion is None
    assert captured == {}


def test_score_job_gives_the_target_locations_to_the_scorer(tmp_path, monkeypatch):
    from findajob.scoring import score_job

    _denver_targets(tmp_path, monkeypatch)
    captured = _capture_complete(monkeypatch)

    score_job("Product Manager", "Acme", "Boulder, CO", _USABLE_JD, "CANDIDATE PROFILE: example")
    assert "Denver, CO" in captured["cached_prefix"]
    assert "Remote" in captured["cached_prefix"]


def test_score_job_without_a_target_file_names_no_target_locations(monkeypatch):
    from findajob.scoring import score_job

    captured = _capture_complete(monkeypatch)

    score_job("Product Manager", "Acme", "Boulder, CO", _USABLE_JD, "CANDIDATE PROFILE: example")
    assert "TARGET LOCATIONS" not in captured["cached_prefix"]


# ── Billed scorer failures carry real cost/tokens (#1282) ────────────────────


def test_score_job_billed_error_usage(monkeypatch):
    from findajob.llm.openrouter import OpenRouterError
    from findajob.scoring import score_job

    def _raise_billed(**kw):
        raise OpenRouterError(
            "null content, finish_reason=length",
            kind="malformed",
            finish_reason="length",
            prompt_tokens=123,
            completion_tokens=456,
            cost_usd=0.0789,
        )

    monkeypatch.setattr("findajob.scoring.complete", _raise_billed)
    monkeypatch.setattr("findajob.scoring.prefilter_score", lambda *a, **kw: (None, None))

    result, latency, completion = score_job(
        "Product Manager", "Acme", "Remote", _USABLE_JD, "CANDIDATE PROFILE: example"
    )
    assert result["score_status"] == "manual_review"
    assert completion is not None
    assert completion.cost_usd == 0.0789
    assert completion.prompt_tokens == 123
    assert completion.completion_tokens == 456


def test_score_job_unbilled_error_has_no_completion(monkeypatch):
    from findajob.llm.openrouter import OpenRouterError
    from findajob.scoring import score_job

    def _raise_unbilled(**kw):
        raise OpenRouterError("connection refused", kind="network")

    monkeypatch.setattr("findajob.scoring.complete", _raise_unbilled)
    monkeypatch.setattr("findajob.scoring.prefilter_score", lambda *a, **kw: (None, None))

    result, latency, completion = score_job(
        "Product Manager", "Acme", "Remote", _USABLE_JD, "CANDIDATE PROFILE: example"
    )
    assert result["score_status"] == "manual_review"
    assert completion is None


class TestFormatFeedbackBlock:
    def test_format_feedback_block_pins_todays_text(self):
        clusters = {
            "Skills Mismatch": ["Grant Writer", "Grant Writer", "Nurse Manager"],
            "Not relevant": ["Electrician"],
        }
        assert scoring.format_feedback_block(clusters) == (
            "\n---\n\nUSER REJECTION HISTORY (from manual feedback \u2014 consider when scoring similar jobs):\n"
            '- 2x "Skills Mismatch": Grant Writer, Nurse Manager\n'
            '- 1x "Not relevant": Electrician\n'
            "If this job closely matches rejected patterns above, reduce your score by 2-3 points. "
            "The user has explicitly rejected similar jobs. Minimum score is always 1."
        )

    def test_format_feedback_block_empty_is_blank(self):
        assert scoring.format_feedback_block({}) == ""

    def test_format_feedback_block_truncates_after_six(self):
        titles = [f"Field Service Technician Level {i} with an extra long suffix here" for i in range(8)]
        out = scoring.format_feedback_block({"Skills Mismatch": titles})
        line = out.split("\n")[4]
        assert line.endswith(", ... (+2 more)")
        assert titles[0][:40] in line
        assert titles[0][:41] not in line
        assert titles[6][:40] not in line


def _enriched_job_conn(tmp_path):
    """A migrated database holding one enriched job (made-up data)."""
    from tests.conftest import init_test_db

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) "
        "VALUES ('wj1', 'fp-wj1', 'https://example.com/wj1', 'Charge Nurse', 'Riverbend Clinic', 'test', 'enriched')"
    )
    conn.commit()
    return conn


_LLM_SCORED = {
    "relevance_score": 7,
    "interview_likelihood": 6,
    "strengths_alignment": "Ward leadership",
    "industry_sector": "Healthcare",
    "comp_estimate": "$90k",
    "ai_notes": "Good fit",
    "score_status": "scored",
    "score_flag_reason": "",
    "remote_status": "Onsite",
    "scored_by": "llm",
    "company_tier": "tier_1",
}


class TestWriteScore:
    def test_write_score_llm_row(self, tmp_path):
        conn = _enriched_job_conn(tmp_path)
        assert scoring.write_score(conn, "wj1", _LLM_SCORED) == "scored"
        row = conn.execute("SELECT * FROM jobs WHERE id='wj1'").fetchone()
        assert row["stage"] == "scored"
        assert row["status"] == "active"
        assert row["relevance_score"] == 7
        assert row["interview_likelihood"] == 6
        assert row["strengths_alignment"] == "Ward leadership"
        assert row["industry_sector"] == "Healthcare"
        assert row["comp_estimate"] == "$90k"
        assert row["ai_notes"] == "Good fit"
        assert row["score_status"] == "scored"
        assert row["remote_status"] == "Onsite"
        assert row["scored_by"] == "llm"
        assert row["company_tier"] == "tier_1"
        assert row["stage_updated"]
        assert row["updated_at"]
        conn.close()

    def test_write_score_manual_review_row(self, tmp_path):
        conn = _enriched_job_conn(tmp_path)
        scored = {"relevance_score": None, "score_status": "manual_review", "score_flag_reason": "parse error"}
        assert scoring.write_score(conn, "wj1", scored) == "manual_review"
        row = conn.execute("SELECT * FROM jobs WHERE id='wj1'").fetchone()
        assert row["stage"] == "manual_review"
        assert row["status"] == "manual_review"
        assert row["relevance_score"] is None
        assert row["score_flag_reason"] == "parse error"
        assert row["company_tier"] == "unknown"
        assert row["remote_status"] == "Unknown"
        conn.close()

    def test_write_score_uses_the_given_now(self, tmp_path):
        conn = _enriched_job_conn(tmp_path)
        scoring.write_score(conn, "wj1", _LLM_SCORED, now="2026-01-02T03:04:05+00:00")
        row = conn.execute("SELECT stage_updated, updated_at FROM jobs WHERE id='wj1'").fetchone()
        assert row["stage_updated"] == row["updated_at"] == "2026-01-02T03:04:05+00:00"
        conn.close()

    def test_write_score_does_not_commit(self, tmp_path):
        conn = _enriched_job_conn(tmp_path)
        scoring.write_score(conn, "wj1", _LLM_SCORED)
        conn.rollback()
        row = conn.execute("SELECT stage, relevance_score FROM jobs WHERE id='wj1'").fetchone()
        assert row["stage"] == "enriched"
        assert row["relevance_score"] is None
        conn.close()

    def test_write_score_writes_no_audit(self, tmp_path):
        conn = _enriched_job_conn(tmp_path)
        before = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        scoring.write_score(conn, "wj1", _LLM_SCORED)
        assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == before
        conn.close()

    def test_write_score_keeps_the_llms_own_score(self, tmp_path):
        conn = _enriched_job_conn(tmp_path)
        scoring.write_score(conn, "wj1", {**_LLM_SCORED, "relevance_score": 8, "scored_by": "llm"})
        row = conn.execute("SELECT relevance_score, llm_relevance_score FROM jobs WHERE id='wj1'").fetchone()
        assert (row["relevance_score"], row["llm_relevance_score"]) == (8, 8)
        conn.close()

    def test_write_score_leaves_llm_score_null_for_a_prefilter_row(self, tmp_path):
        conn = _enriched_job_conn(tmp_path)
        scored = {**_LLM_SCORED, "relevance_score": 1, "scored_by": "prefilter_stage1"}
        scoring.write_score(conn, "wj1", scored)
        row = conn.execute("SELECT relevance_score, llm_relevance_score FROM jobs WHERE id='wj1'").fetchone()
        assert row["relevance_score"] == 1
        assert row["llm_relevance_score"] is None
        conn.close()

    def test_write_score_clears_stale_shadow_values(self, tmp_path):
        conn = _enriched_job_conn(tmp_path)
        conn.execute("UPDATE jobs SET shadow_adjustment=-1, shadow_evidence='{}' WHERE id='wj1'")
        scoring.write_score(conn, "wj1", _LLM_SCORED)
        row = conn.execute("SELECT shadow_adjustment, shadow_evidence FROM jobs WHERE id='wj1'").fetchone()
        assert row["shadow_adjustment"] == 0
        assert row["shadow_evidence"] is None
        conn.close()


# ── LLM-only entry point (#1474) ──────────────────────────────────────────────

_RULE_TITLE = "Night Shift Supervisor"


def _seed_title_rule(monkeypatch):
    """Make \\bshift\\s+supervisor\\b the one Stage-1 title rule (no suppressors)."""
    import re

    from findajob import config_loader

    monkeypatch.setattr(
        config_loader, "_hard_reject_cache", (re.compile(r"\bshift\s+supervisor\b", re.IGNORECASE), None, None)
    )


def test_score_job_still_prefilters_a_title_rule_without_the_llm(monkeypatch):
    from findajob import scorer_prefilter

    _seed_title_rule(monkeypatch)
    captured = _capture_complete(monkeypatch)
    result, latency, completion = scoring.score_job(_RULE_TITLE, "Example Corp", "Remote", _USABLE_JD, "P")
    assert result["scored_by"] == "prefilter_stage1" and result["relevance_score"] == 1
    assert result["ai_notes"].startswith(scorer_prefilter.TITLE_REJECT_NOTE_PREFIX)
    assert completion is None and captured == {}


def test_score_job_keeps_the_stage_1_5_fallback(monkeypatch):
    from unittest.mock import MagicMock

    _seed_title_rule(monkeypatch)
    bad = MagicMock(text="not json", model="openrouter:test/scorer")
    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: bad)
    monkeypatch.setattr("findajob.scoring.prefilter_score", lambda *a, **kw: (None, None))
    result, _, completion = scoring.score_job(_RULE_TITLE, "Example Corp", "Remote", _USABLE_JD, "P")
    assert result["scored_by"] == "prefilter_stage1" and result["relevance_score"] == 1
    assert result["ai_notes"] == "LLM validation failed; hard-reject title pattern matched"
    assert completion is bad


def test_score_job_llm_skips_the_prefilter(monkeypatch):
    _seed_title_rule(monkeypatch)
    captured = _capture_complete(monkeypatch)
    result, _, completion = scoring.score_job_llm(_RULE_TITLE, "Example Corp", "Remote", _USABLE_JD, "P")
    assert result["scored_by"] == "llm" and result["relevance_score"] == 7
    assert "CANDIDATE PROFILE:\nP" in captured["cached_prefix"]
    assert completion is not None


def test_score_job_llm_has_no_stage_1_5_fallback(monkeypatch):
    from unittest.mock import MagicMock

    _seed_title_rule(monkeypatch)
    bad = MagicMock(text="not json", model="openrouter:test/scorer")
    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: bad)
    result, _, _ = scoring.score_job_llm(_RULE_TITLE, "Example Corp", "Remote", _USABLE_JD, "P")
    assert result["score_status"] == "manual_review" and result["scored_by"] == "llm"


def test_score_job_llm_gives_the_target_locations(tmp_path, monkeypatch):
    _denver_targets(tmp_path, monkeypatch)
    captured = _capture_complete(monkeypatch)
    scoring.score_job_llm("Product Manager", "Example Corp", "Seoul, South Korea", _USABLE_JD, "P")
    assert "Denver, CO" in captured["cached_prefix"]  # no location gate here, same prompt as real scoring


@pytest.mark.parametrize("text", ["[]", '"x"', "3"])
def test_a_reply_that_is_not_a_json_object_is_unusable_and_keeps_the_completion(monkeypatch, text):
    from unittest.mock import MagicMock

    _seed_title_rule(monkeypatch)
    bad = MagicMock(text=text, model="openrouter:test/scorer")
    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: bad)
    result, _, completion = scoring.score_job_llm(_RULE_TITLE, "Example Corp", "Remote", _USABLE_JD, "P")
    assert result["score_status"] == "manual_review" and result["scored_by"] == "llm"
    assert completion is bad


def test_score_job_also_treats_a_non_object_reply_as_unusable(monkeypatch):
    from unittest.mock import MagicMock

    _seed_title_rule(monkeypatch)
    bad = MagicMock(text="[]", model="openrouter:test/scorer")
    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: bad)
    monkeypatch.setattr("findajob.scoring.prefilter_score", lambda *a, **kw: (None, None))
    result, _, completion = scoring.score_job(_RULE_TITLE, "Example Corp", "Remote", _USABLE_JD, "P")
    assert result["scored_by"] == "prefilter_stage1" and completion is bad


@pytest.mark.parametrize("stand_in", FETCH_STAND_INS)
def test_a_fetch_stand_in_never_reaches_the_scorer_prompt(monkeypatch, stand_in):
    """#1517: an error line stored in place of the posting is scored as no posting."""
    monkeypatch.setattr("findajob.scoring.prefilter_score", lambda *a, **kw: (None, None))
    captured = _capture_complete(monkeypatch)
    scoring.score_job("Warehouse Lead", "Acme", "Remote", stand_in, "CANDIDATE PROFILE: example")

    prompt = captured.get("prompt", "")
    assert "score from title and company only" in prompt
    assert stand_in.strip().splitlines()[0] not in prompt


@pytest.mark.parametrize("stand_in", FETCH_STAND_INS)
def test_score_job_tells_the_prefilter_a_stand_in_is_no_posting(monkeypatch, stand_in):
    """#1517: the prefilter's Stage 2 (no usable posting) sees a stand-in as no posting."""
    seen: list[bool] = []

    def _spy(title, company, jd_usable, **kw):
        seen.append(jd_usable)
        return {"relevance_score": 5, "scored_by": "prefilter_stage2"}, "stage2"

    monkeypatch.setattr("findajob.scoring.prefilter_score", _spy)
    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: pytest.fail("no LLM call for a Stage-2 hit"))
    result, _, completion = scoring.score_job("Warehouse Lead", "Acme", "Remote", stand_in, "P")
    assert seen == [False]
    assert result["scored_by"] == "prefilter_stage2" and completion is None
