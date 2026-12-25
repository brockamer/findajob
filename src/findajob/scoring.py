"""Job scoring: deterministic prefilter + LLM scoring via findajob.llm.openrouter (#470).

``score_job`` is the live entry point (prefilter, then the LLM). ``score_job_llm`` is the LLM-only
entry the title rule audit uses (#1474): same prompt, no prefilter, no Stage 1.5 fallback.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Mapping
from datetime import UTC, datetime

from findajob import places
from findajob.audit import log_event
from findajob.classification import jd_is_usable
from findajob.cost_tracking import billed_error_model
from findajob.llm.openrouter import CompletionResult, OpenRouterError, complete
from findajob.llm_parsing import extract_json_payload, validate_llm_json
from findajob.location_gate import target_lines
from findajob.paths import BASE
from findajob.scorer_prefilter import _hard_reject_match, prefilter_score
from findajob.tiers import resolve_tier

# Not read here since #1391; the eval's scratch-base guard (evals.learning_loop) checks it.
DB_PATH: str = f"{BASE}/data/pipeline.db"
SCHEMA_PATH: str = f"{BASE}/config/scoring_schema.json"

_REMOTE_NORM: dict[str, str] = {
    "remote": "Remote",
    "hybrid": "Hybrid",
    "onsite": "Onsite",
    "on-site": "Onsite",
    "in-office": "Onsite",
    "in office": "Onsite",
}

# The job_scorer role caps a location mismatch at this relevance (#1217); the
# code enforces it, because a prompt rule alone is not a guarantee.
_LOCATION_MISMATCH_CAP = 3
_LOCATION_MISMATCH_FLAG_RE = re.compile(r"^location[\s_-]+mismatch", re.IGNORECASE)


def _normalize_llm_output(raw: str) -> str:
    """Normalize common LLM output issues before schema validation.

    Fixes: remote_status variants ("Remote-Friendly" → "Remote"),
           score values outside 1-10 range,
           a location_mismatch flag with relevance above the cap (#1217).
    """
    text = extract_json_payload(raw)
    try:
        d = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return raw  # let validate_llm_json surface the parse error
    if not isinstance(d, dict):
        return raw  # valid JSON but not an object: the schema check rejects it

    rs = d.get("remote_status")
    if isinstance(rs, str):
        rs_lower = rs.lower().strip()
        matched = False
        for key, val in _REMOTE_NORM.items():
            if key in rs_lower:
                d["remote_status"] = val
                matched = True
                break
        if not matched:
            d["remote_status"] = "Unknown"

    for field in ("relevance_score", "interview_likelihood"):
        v = d.get(field)
        if isinstance(v, int) and v < 1:
            d[field] = 1
        elif isinstance(v, int) and v > 10:
            d[field] = 10

    flag = d.get("score_flag_reason")
    if isinstance(flag, str) and _LOCATION_MISMATCH_FLAG_RE.match(flag.strip()):
        d["score_flag_reason"] = "location_mismatch"
        rel = d.get("relevance_score")
        if isinstance(rel, int) and rel > _LOCATION_MISMATCH_CAP:
            d["relevance_score"] = _LOCATION_MISMATCH_CAP

    return json.dumps(d)


def _feedback_clusters(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Raw {reject_reason: [titles-with-dupes]} from feedback_log.

    Applies the exact scorer exclusion set: housekeeping reasons + synthetic
    jobs. NO sort/dedup/sample (callers shape it). Company rejections
    (not_selected) are excluded at the source — they never reach feedback_log —
    so there is intentionally no stage filter here. Connection-agnostic: reads
    columns positionally so it works whether or not row_factory is set.
    """
    rows = conn.execute("""
        SELECT f.reject_reason, f.title
        FROM feedback_log f
        LEFT JOIN jobs j ON j.id = f.job_id
        WHERE f.reject_reason NOT IN ('Stale/Closed', 'Already Applied', 'Other')
          AND COALESCE(j.synthetic, 0) = 0
        ORDER BY f.reject_reason, f.title
    """).fetchall()
    clusters: dict[str, list[str]] = {}
    for r in rows:
        reason, title = r[0], r[1]
        clusters.setdefault(reason, []).append(title)
    return clusters


def format_feedback_block(clusters: dict[str, list[str]]) -> str:
    """Format raw ``{reject_reason: [titles]}`` clusters as the scorer-prompt hint.

    Pure: no database access. An empty dict returns an empty string.
    """
    if not clusters:
        return ""

    lines = ["", "---", "", "USER REJECTION HISTORY (from manual feedback — consider when scoring similar jobs):"]
    for reason, titles in sorted(clusters.items(), key=lambda x: -len(x[1])):
        unique = list(dict.fromkeys(titles))
        sample = ", ".join(t[:40] for t in unique[:6])
        if len(unique) > 6:
            sample += f", ... (+{len(unique) - 6} more)"
        lines.append(f'- {len(unique)}x "{reason}": {sample}')

    lines.append(
        "If this job closely matches rejected patterns above, reduce your score by 2-3 points. "
        "The user has explicitly rejected similar jobs. Minimum score is always 1."
    )
    return "\n".join(lines)


def _manual_review(reason: str, ai_notes: str) -> dict[str, object]:
    """Build a manual_review score dict with the standard skeleton."""
    return {
        "score_status": "manual_review",
        "score_flag_reason": reason,
        "relevance_score": None,
        "interview_likelihood": None,
        "strengths_alignment": None,
        "industry_sector": "",
        "comp_estimate": "",
        "ai_notes": ai_notes,
        "remote_status": "Unknown",
    }


def score_job(
    title: str,
    company: str,
    location: str,
    jd_text: str,
    candidate_profile: str = "",
    feedback_block: str = "",
    *,
    other_locations: str = "",
) -> tuple[dict[str, object], int, CompletionResult | None]:
    """Score a job via deterministic prefilter, then LLM if needed.

    Args:
        title: Job title string.
        company: Company name string.
        location: Location string.
        jd_text: Job description text.
        candidate_profile: Contents of profile.md for the LLM prompt.
        feedback_block: A rejection-history block for the prompt. No live caller sends one
            (#1391); the #1331 eval passes ``format_feedback_block`` output to measure it.
        other_locations: The job's stored ``other_locations``: one place per line (#1637).

    Returns:
        Tuple of ``(score_dict, latency_ms, completion_result)``.
        ``completion_result`` is ``None`` for prefilter hits (no LLM call) and
        for a scorer error that never billed (network/auth/config — raised
        before OpenRouter returned usage); populated for every other LLM
        call, including a billed-but-unusable scorer error (#1282), so
        callers can write authoritative ``cost_usd`` to ``cost_log``.
    """
    usable = jd_is_usable(jd_text)

    # Stage 1, location gate, Stage 2: deterministic pre-filter — no LLM call
    pre, reason = prefilter_score(title, company, usable, location=location, other_locations=other_locations)
    if pre is not None:
        log_event("score_prefilter", title=title, company=company, reason=reason, score=pre.get("relevance_score"))
        return pre, 0, None

    return _score_with_llm(
        title,
        company,
        location,
        jd_text,
        candidate_profile,
        feedback_block,
        title_rule_fallback=True,
        other_locations=other_locations,
    )


def score_job_llm(
    title: str,
    company: str,
    location: str,
    jd_text: str,
    candidate_profile: str = "",
    *,
    other_locations: str = "",
) -> tuple[dict[str, object], int, CompletionResult | None]:
    """Score a job with the LLM only: no prefilter, no location gate, no Stage 1.5 title fallback.

    Builds the same prompt real scoring does, so the title rule audit (#1474) can re-check a job a
    Stage-1 title rule hid without the rule or the fallback hiding it again. ``score_job`` is the
    entry point for live scoring.

    Returns:
        Tuple of ``(score_dict, latency_ms, completion_result)`` as for ``score_job``;
        ``completion_result`` is ``None`` only for a scorer error that never billed (no prefilter runs).
    """
    return _score_with_llm(
        title,
        company,
        location,
        jd_text,
        candidate_profile,
        "",
        title_rule_fallback=False,
        other_locations=other_locations,
    )


def _score_with_llm(
    title: str,
    company: str,
    location: str,
    jd_text: str,
    candidate_profile: str,
    feedback_block: str,
    *,
    title_rule_fallback: bool,
    other_locations: str,
) -> tuple[dict[str, object], int, CompletionResult | None]:
    """Stage 3: the LLM call, validation and normalisation shared by ``score_job`` and ``score_job_llm``.

    ``title_rule_fallback`` turns the Stage 1.5 auto-reject on a validation failure on or off.
    Returns the same tuple as ``score_job``.
    """
    usable = jd_is_usable(jd_text)

    # Stage 3: LLM scoring via findajob.llm.openrouter.
    #
    # The cached_prefix carries the candidate profile, the target locations
    # (#1217; omitted when config/target_locations.txt is absent) and the
    # rejection-history feedback block — content that is stable across every scoring call
    # within a session. The prompt argument carries only the per-job tail
    # (title, company, every location, JD). The split helps only when the scorer's
    # model honours cache_control (Anthropic models do); on other models it is
    # harmless.
    effective_jd = jd_text if usable else "[Job description unavailable — score from title and company only]"
    targets = target_lines()
    target_block = (
        "\nTARGET LOCATIONS (config/target_locations.txt):\n" + "".join(f"- {t}\n" for t in targets) if targets else ""
    )
    cached_prefix = f"CANDIDATE PROFILE:\n{candidate_profile}\n{target_block}{feedback_block}\n\n---\n\n"
    others = places.others_text(location, other_locations)
    others_line = f"Other locations for this job: {others}\n" if others else ""
    job_tail = (
        f"Evaluate this job posting for the candidate described above.\n"
        f"Job: {title} at {company}\n"
        f"Location: {location}\n{others_line}"
        f"JD:\n{effective_jd[:6000]}"
    )

    start = time.time()
    try:
        result = complete(
            role="job_scorer",
            prompt=job_tail,
            cached_prefix=cached_prefix,
            timeout_s=60,
        )
    except OpenRouterError as e:
        latency_ms = int((time.time() - start) * 1000)
        log_event(
            "score_error",
            reason=e.kind,
            kind=e.kind,
            status_code=e.status_code,
            title=title,
            company=company,
            latency_ms=latency_ms,
        )
        _err = _manual_review(
            f"Scorer {e.kind}",
            f"Scorer failed: {e.kind} ({e.status_code or 'n/a'})",
        )
        _err["scored_by"] = "llm"
        _err["company_tier"] = resolve_tier(company)
        # #1282 (follow-up to #1145/#955): OpenRouter bills for consumed tokens
        # even when the response is unusable. e.cost_usd is not None only when
        # usage was actually returned (a billed-but-unusable response); carry
        # it through so callers' log_call sites record the real spend instead
        # of a 0.0/0/0 undercount. A pre-response failure (network/auth/config
        # — e.cost_usd is None) never billed, so callers keep logging zero.
        billed = (
            CompletionResult(
                text="",
                prompt_tokens=e.prompt_tokens or 0,
                completion_tokens=e.completion_tokens or 0,
                cached_tokens=0,
                cost_usd=e.cost_usd,
                generation_id=None,
                model=billed_error_model(e, "job_scorer"),
                finish_reason=e.finish_reason,
            )
            if e.cost_usd is not None
            else None
        )
        return _err, latency_ms, billed
    latency_ms = int((time.time() - start) * 1000)

    if not result.text.strip():
        log_event("score_error", reason="empty_output", title=title, company=company)
        _empty = _manual_review("Scorer empty output", "Scorer returned empty output")
        _empty["scored_by"] = "llm"
        _empty["company_tier"] = resolve_tier(company)
        return _empty, latency_ms, result

    parsed, error = validate_llm_json(_normalize_llm_output(result.text), SCHEMA_PATH)

    if error:
        # Capture the first 500 chars of the raw response so future parse
        # failures can be diagnosed from pipeline.jsonl alone.
        log_event(
            "score_validation_failed",
            error=error,
            title=title,
            company=company,
            raw_excerpt=(result.text or "").strip()[:500],
        )
        # Stage 1.5: if LLM failed AND title matches a hard reject pattern, auto-reject
        # instead of cluttering the manual_review queue with obvious mismatches.
        if title_rule_fallback and _hard_reject_match(title):
            return (
                {
                    "score_status": "scored",
                    "score_flag_reason": f"Validation: {error}",
                    "relevance_score": 1,
                    "interview_likelihood": 1,
                    "strengths_alignment": "LLM failed + title is outside candidate domain.",
                    "industry_sector": "",
                    "comp_estimate": "",
                    "ai_notes": "LLM validation failed; hard-reject title pattern matched",
                    "remote_status": "Unknown",
                    "scored_by": "prefilter_stage1",
                    "company_tier": resolve_tier(company),
                },
                latency_ms,
                result,
            )
        _val_err = _manual_review(
            f"Validation: {error}",
            "Scorer output failed validation",
        )
        _val_err["scored_by"] = "llm"
        _val_err["company_tier"] = resolve_tier(company)
        return _val_err, latency_ms, result

    assert parsed is not None  # guaranteed: error is None means parsed is valid
    if parsed.get("relevance_score") is None:
        log_event("score_error", reason="null_score", title=title, company=company)

    parsed["scored_by"] = "llm"
    parsed["company_tier"] = resolve_tier(company)
    return parsed, latency_ms, result


def write_score(
    conn: sqlite3.Connection,
    job_id: str,
    scored: Mapping[str, object],
    *,
    now: str | None = None,
) -> str:
    """Write one scorer result onto its job row and return the new stage (#1337).

    The single UPDATE behind every scorer result (triage Phase 2, ``rescore_all``, the null-score retry).
    It owns only the UPDATE: it never commits, never writes ``audit_log`` and
    never calls ``log_call``; the caller keeps those, in its own order.

    It also keeps the LLM's own score in ``llm_relevance_score`` (NULL for a prefilter or
    manual-review row) and resets ``shadow_adjustment`` / ``shadow_evidence``, so no row shows a
    shadow result computed for an older score.
    """
    stage = "manual_review" if scored.get("score_status") == "manual_review" else "scored"
    status = "manual_review" if stage == "manual_review" else "active"
    now = now or datetime.now(UTC).isoformat()
    conn.execute(
        """
        UPDATE jobs SET
            relevance_score=?, interview_likelihood=?, strengths_alignment=?,
            industry_sector=?, comp_estimate=?, ai_notes=?,
            score_status=?, score_flag_reason=?, remote_status=?,
            scored_by=?, company_tier=?,
            llm_relevance_score=?, shadow_adjustment=0, shadow_evidence=NULL,
            stage=?, stage_updated=?, status=?, updated_at=?
        WHERE id=?
    """,
        (
            scored.get("relevance_score"),
            scored.get("interview_likelihood"),
            scored.get("strengths_alignment"),
            scored.get("industry_sector", ""),
            scored.get("comp_estimate", ""),
            scored.get("ai_notes", ""),
            scored.get("score_status", "manual_review"),
            scored.get("score_flag_reason", ""),
            scored.get("remote_status", "Unknown"),
            scored.get("scored_by", ""),
            scored.get("company_tier", "unknown"),
            scored.get("relevance_score") if scored.get("scored_by") == "llm" else None,
            stage,
            now,
            status,
            now,
            job_id,
        ),
    )
    return stage
