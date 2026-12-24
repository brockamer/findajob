"""Find LinkedIn connections at a company and generate outreach drafts.

Extracted from ``scripts/find_contacts.py`` in M3+ (#557). Module-load
``load_env()`` moved into ``main()`` so this module is import-safe (no
env file read at import time).

Subprocess entry point still lives at ``scripts/find_contacts.py`` as a
thin shim that imports ``main`` from here. ``findajob.prep.orchestrator``
spawns it via ``IMAGE_ROOT/scripts/find_contacts.py`` — that subprocess
invocation is unchanged.
"""

from __future__ import annotations

import csv
import os
import re
import sqlite3
import sys
import time
from collections.abc import Collection
from datetime import datetime
from typing import Any

from findajob.audit import log_event
from findajob.background_tasks import PAUSED_EXIT_CODE, pause_reason_line
from findajob.config_loader import load_ranking_boost_terms
from findajob.cost_tracking import billed_error_model, log_call
from findajob.db import connect
from findajob.llm.model_resolver import role_max_tokens
from findajob.llm.openrouter import DEFAULT_MAX_TOKENS, FreeModelsPaused, OpenRouterError, complete
from findajob.llm.role_runner import refused_for_no_credit, retry_max_tokens
from findajob.paths import BASE, load_env
from findajob.prep_naming import build_outreach_filename
from findajob.prep_queue import hold_line_for_credit
from findajob.profile import load_voice_samples, read_candidate_name, read_file_prefix

DB_PATH = f"{BASE}/data/pipeline.db"
CONNECTIONS = f"{BASE}/data/connections.csv"
PROFILE_PATH = f"{BASE}/candidate_context/profile.md"


def company_match(search: str, contact_company: str) -> bool:
    """Match a search-string company against a connection's company string.

    Strips common corporate suffixes (Inc, LLC, Ltd, Corp, Co, .com, .io)
    and matches with word-boundary regex in either direction. Word
    boundaries reject prefix/substring collisions: "Apple" no longer
    matches "GreenApple", "AI" no longer matches "AIRBUS" (#497). Per
    CLAUDE.md §"company_match() Discipline", blank inputs return False
    — `'' in 'anything'` is True in Python and would cause every blank-
    company row in connections.csv to false-match.
    """

    def normalize_co(s: str) -> str:
        s = s.lower().strip()
        s = re.sub(r"\b(inc|llc|ltd|corp|co|\.com|\.io)\b\.?", "", s)
        return re.sub(r"\s+", " ", s).strip()

    s = normalize_co(search)
    c = normalize_co(contact_company)
    # Guard: blank company matches nothing. '' in 'anything' is True in Python.
    if not s or not c:
        return False
    return bool(re.search(rf"\b{re.escape(s)}\b", c)) or bool(re.search(rf"\b{re.escape(c)}\b", s))


def find_contacts(company: str) -> list[dict[str, str]]:
    """Return matching contacts from connections.csv, or [] if missing/parse-fail.

    connections.csv is optional — missing file means the user has no
    LinkedIn export configured. Return empty without logging an error.
    True parse/IO failures still log via the narrowed except below.
    """
    if not os.path.exists(CONNECTIONS):
        return []
    contacts: list[dict[str, str]] = []
    try:
        with open(CONNECTIONS) as f:
            for row in csv.DictReader(f):
                if company_match(company, row.get("Company", "")):
                    contacts.append(
                        {
                            "name": f"{row['First Name']} {row['Last Name']}",
                            "first": row["First Name"],
                            "title": row.get("Position", ""),
                            "company": row.get("Company", ""),
                            "connected_on": row.get("Connected On", ""),
                            "url": row.get("URL", ""),
                        }
                    )
    except FileNotFoundError:
        return []
    except Exception as e:  # noqa: BLE001 — parse errors must surface as a log event, not crash the run
        log_event("find_contacts_error", error=str(e))
    return contacts


def rank_contacts(contacts: list[dict[str, str]], boost_terms: Collection[str] = ()) -> list[dict[str, str]]:
    """Rank contacts by a likely-relevance heuristic over their title.

    The executive, seniority, and recruiting tiers are field-neutral and stay
    hardcoded. The domain-relevance tier is operator-configurable via
    *boost_terms* (loaded from ``config/ranking_boost_terms.yaml`` by the
    caller) so the repo carries no field-specific vocabulary (#964). Pass
    lowercased terms; they are matched case-insensitively as substrings of the
    title. An empty *boost_terms* means the domain tier contributes nothing.
    """

    def score(c: dict[str, str]) -> int:
        s = 0
        title_lower = c["title"].lower()
        if any(k in title_lower for k in ["director", "vp", "vice president", "head of", "principal", "staff"]):
            s += 3
        if any(k in title_lower for k in ["senior", "lead", "manager"]):
            s += 2
        if boost_terms and any(k in title_lower for k in boost_terms):
            s += 2
        if any(k in title_lower for k in ["recruiter", "talent", "recruiting", "hr", "people"]):
            s += 1
        return s

    return sorted(contacts, key=score, reverse=True)


def _outreach_retry_limit() -> int | None:
    """The outreach cut-off retry's ``max_tokens``, or ``None`` when it cannot ask for more (#1502)."""
    return retry_max_tokens("outreach_drafter", role_max_tokens("outreach_drafter") or DEFAULT_MAX_TOKENS)


def generate_outreach(
    contact: dict[str, str],
    company: str,
    jd_text: str,
    outdir: str,
    profile_text: str,
    file_prefix: str,
    timestamp_fn: str,
    candidate_name: str,
    voice_samples: str,
    is_synthetic: bool = False,
    *,
    conn: sqlite3.Connection | None = None,
    job_id: str | None = None,
) -> str | None:
    """Call openrouter outreach_drafter role. Profile + voice samples injected as cached_prefix.

    cached_prefix (profile + voice samples) is byte-identical across all contacts in a run,
    enabling Anthropic prompt-cache hits when drafting for multiple people at the same company.
    The contact-specific text lives in the per-call prompt tail.

    When ``conn`` is provided, a cost_log row is written after a successful response.
    Cost-log failures are swallowed so they cannot break outreach drafting.
    Returns the outpath on success or None on LLM failure.
    """
    voice_section = f"VOICE SAMPLES:\n{voice_samples}\n\n" if voice_samples else ""
    cached_prefix = f"CANDIDATE PROFILE:\n{profile_text}\n\n{voice_section}---\n\n"
    mode_marker = "<<SPECULATIVE_MODE>>\n\n" if is_synthetic else ""
    prompt = (
        f"{mode_marker}"
        f"Draft a LinkedIn outreach message from {candidate_name} to {contact['name']}, "
        f"who is a {contact['title']} at {company}.\n\n"
        f"Context: {candidate_name} is exploring a role at {company}.\n\n"
        f"JD:\n{jd_text}"
    )

    # #1495: an answer cut off at max_tokens is retried once at twice the limit,
    # capped at the model's completion limit (#1502); one still cut off, or one with
    # no room for a longer retry, writes no draft: half a message is worse than none.
    limit: int | None = None
    draft = ""
    for attempt in (1, 2):
        overrides: dict[str, Any] = {"max_tokens": limit} if attempt == 2 else {}
        start = time.time()
        try:
            result = complete(
                role="outreach_drafter",
                prompt=prompt,
                cached_prefix=cached_prefix,
                pin_provider="anthropic",
                timeout_s=300 * attempt,
                job_id=job_id,
                **overrides,
            )
        except OpenRouterError as e:
            # Only prep runs this script, so its 402 holds the waiting preps like prep's own (#1523).
            if refused_for_no_credit(e):
                hold_line_for_credit(DB_PATH)
            log_event(
                "openrouter_failure",
                role="outreach_drafter",
                kind=e.kind,
                status_code=e.status_code,
                message=str(e)[:300],
            )
            # A billed failure (null content when thinking used the whole budget) still costs.
            if conn is not None and e.cost_usd is not None:
                try:
                    log_call(
                        conn,
                        job_id=job_id,
                        operation="outreach_drafter",
                        model=billed_error_model(e, "outreach_drafter"),
                        input_text=prompt,
                        output_text="",
                        latency_ms=int((time.time() - start) * 1000),
                        success=False,
                        error_message=f"{e.kind}: {str(e)[:200]}",
                        cost_usd_override=e.cost_usd,
                        input_tokens_override=e.prompt_tokens or 0,
                        output_tokens_override=e.completion_tokens or 0,
                    )
                    conn.commit()
                except Exception as log_err:  # noqa: BLE001 — cost tracking is best-effort
                    log_event(
                        "cost_log_failed", operation="outreach_drafter", error=f"{type(log_err).__name__}: {log_err}"
                    )
            if e.finish_reason == "length" and attempt == 1:
                limit = _outreach_retry_limit()
                if limit is not None:
                    log_event("role_output_truncated_retry", role="outreach_drafter", job_id=job_id, max_tokens=limit)
                    continue
            if e.finish_reason == "length":
                log_event("role_output_incomplete", role="outreach_drafter", job_id=job_id, reason="truncated")
            return None
        latency_ms = int((time.time() - start) * 1000)

        draft = result.text.strip()
        if conn is not None:
            try:
                log_call(
                    conn,
                    job_id=job_id,
                    operation="outreach_drafter",
                    model=result.model,
                    input_text=prompt,
                    output_text=result.text,
                    latency_ms=latency_ms,
                    success=True,
                    cost_usd_override=result.cost_usd,
                    input_tokens_override=result.prompt_tokens,
                    output_tokens_override=result.completion_tokens,
                )
                conn.commit()
            except Exception as e:  # noqa: BLE001 — cost tracking is best-effort
                log_event("cost_log_failed", operation="outreach_drafter", error=f"{type(e).__name__}: {e}")
        if result.finish_reason != "length":
            break
        if attempt == 1:
            limit = _outreach_retry_limit()
            if limit is not None:
                log_event("role_output_truncated_retry", role="outreach_drafter", job_id=job_id, max_tokens=limit)
                continue
        log_event("role_output_incomplete", role="outreach_drafter", job_id=job_id, reason="truncated")
        return None
    if not draft:
        log_event("role_output_incomplete", role="outreach_drafter", job_id=job_id, reason="empty")
        return None

    filename = build_outreach_filename(contact["name"], company, timestamp_fn, file_prefix)
    outpath = os.path.join(outdir, filename)
    os.makedirs(outdir, exist_ok=True)
    with open(outpath, "w") as f:
        f.write(f"TO: {contact['name']} — {contact['title']} at {contact['company']}\n")
        f.write(f"PROFILE: {contact['url']}\n")
        f.write(f"CONNECTED: {contact['connected_on']}\n\n")
        f.write("--- DRAFT ---\n\n")
        f.write(draft)
        f.write("\n\n--- END DRAFT ---\n")
        f.write("\n[ ] Reviewed  [ ] Sent  [ ] Response received\n")

    return outpath


def main() -> None:
    # Module-load side effect deferred to here so import is safe.
    load_env()

    if len(sys.argv) < 4:
        print(
            "Usage: find_contacts.py <company> <jd_text> <outdir> [file_prefix] [timestamp_fn] [is_synthetic] [job_id]"
        )
        sys.exit(1)

    company = sys.argv[1]
    jd_text = sys.argv[2]
    outdir = sys.argv[3]
    file_prefix = sys.argv[4] if len(sys.argv) > 4 else read_file_prefix()
    timestamp_fn = sys.argv[5] if len(sys.argv) > 5 else datetime.now().strftime("%Y%m%d-%H%M%S")
    is_synthetic = sys.argv[6] == "1" if len(sys.argv) > 6 else False
    job_id: str | None = sys.argv[7] if len(sys.argv) > 7 else None

    try:
        with open(PROFILE_PATH) as f:
            profile_text = f.read()
    except FileNotFoundError:
        profile_text = "[Profile not found]"

    candidate_name = read_candidate_name()
    voice_samples = load_voice_samples()
    log_event("voice_samples_loaded", caller="find_contacts", chars=len(voice_samples))

    contacts: list[dict[str, str]] = find_contacts(company)
    ranked: list[dict[str, str]] = rank_contacts(contacts, load_ranking_boost_terms())
    top: list[dict[str, str]] = ranked[:5]

    if not top:
        log_event("find_contacts", company=company, found=0)
        return

    log_event("find_contacts", company=company, found=len(contacts), drafting=len(top))

    conn = connect(DB_PATH, timeout=30)
    try:
        for contact in top:
            generate_outreach(
                contact,
                company,
                jd_text,
                outdir,
                profile_text,
                file_prefix,
                timestamp_fn,
                candidate_name,
                voice_samples,
                is_synthetic=is_synthetic,
                conn=conn,
                job_id=job_id,
            )
    except FreeModelsPaused as exc:
        # The free-model limit stopped drafting (#1355). Not a failure: tell the
        # prep orchestrator with the paused exit code so it resets the job.
        if refused_for_no_credit(exc):
            hold_line_for_credit(DB_PATH)
        log_event("find_contacts_paused", company=company, reason=exc.reason)
        print(pause_reason_line(exc.reason), file=sys.stderr)
        sys.exit(PAUSED_EXIT_CODE)
    finally:
        conn.close()

    print(f"Generated {len(top)} outreach drafts for {company}")
