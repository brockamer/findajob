#!/usr/bin/env python3
# scripts/rescore_all.py
"""
Re-score jobs in the DB that have JD text.
Useful after switching scorer model or updating the job_scorer role prompt.
Run manually — not a scheduled job.

Usage:
    rescore_all.py                    # rescore every job in scored/manual_review/enriched
    rescore_all.py --stage enriched   # only rescore jobs in a specific stage
    rescore_all.py --min-score 7      # only rescore jobs currently scored >=7
    rescore_all.py --min-score 7 --limit 40
    rescore_all.py --dry-run          # report what would be rescored, no LLM calls
    rescore_all.py --include-operator # also rescore operator-set and operator-acted jobs (skipped by default)
"""

import argparse
import sqlite3
import sys
import time

from findajob import rule_files
from findajob.audit import log_event, write_audit
from findajob.cost_tracking import log_call, role_model
from findajob.db import connect
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused
from findajob.paths import BASE, load_env
from findajob.score_basis import BASE_SCORE_SQL
from findajob.scoring import score_job, write_score
from findajob.scoring_loop import no_operator_stage_clause

DB_PATH = f"{BASE}/data/pipeline.db"
PROFILE_PATH = f"{BASE}/candidate_context/profile.md"

load_env()


def main():
    parser = argparse.ArgumentParser(description="Rescore jobs in the pipeline DB.")
    parser.add_argument(
        "--min-score", type=int, default=None, help="Only rescore jobs with current relevance_score >= this value"
    )
    parser.add_argument("--limit", type=int, default=None, help="Stop after rescoring this many jobs")
    parser.add_argument(
        "--stage",
        type=str,
        default=None,
        help="Only rescore jobs in this stage (scored, manual_review, enriched)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report what would be rescored without making LLM calls")
    parser.add_argument(
        "--include-operator",
        action="store_true",
        help=(
            "Also rescore jobs whose score the operator set (scored_by='operator') and jobs the operator "
            "acted on (a stage change past scored). Both are skipped by default, which keeps the "
            "frozen shadow values of acted-on rows"
        ),
    )
    args = parser.parse_args()

    conn = connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")

    # Fetch jobs that have JD text and are in a re-scoreable stage.
    # Exclude jobs that have progressed past scoring (applied, interviewing, etc.) —
    # overwriting their stage would corrupt the pipeline state.
    valid_stages = ("scored", "manual_review", "enriched")
    if args.stage:
        if args.stage not in valid_stages:
            print(f"Error: --stage must be one of {valid_stages}")
            sys.exit(1)
        stage_filter = "AND stage = ?"
        params = [args.stage]
    else:
        stage_filter = f"AND stage IN {valid_stages}"
        params = []

    query = f"""
        SELECT id, title, company, location, raw_jd_text, stage, score_status, relevance_score
        FROM jobs
        WHERE raw_jd_text IS NOT NULL AND raw_jd_text != ''
          {stage_filter}
    """
    if args.min_score is not None:
        query += f" AND {BASE_SCORE_SQL('jobs')} >= ?"
        params.append(args.min_score)
    if not args.include_operator:
        query += " AND COALESCE(scored_by, '') != 'operator'"
        query += f" AND {no_operator_stage_clause('jobs')}"
    query += f" ORDER BY {BASE_SCORE_SQL('jobs')} DESC, created_at DESC"
    if args.limit is not None:
        query += " LIMIT ?"
        params.append(args.limit)

    rows = conn.execute(query, params).fetchall()

    with open(PROFILE_PATH) as f:
        candidate_profile = f.read()

    total = len(rows)
    filter_desc = []
    if args.min_score is not None:
        filter_desc.append(f"min_score={args.min_score}")
    if args.limit is not None:
        filter_desc.append(f"limit={args.limit}")
    if args.dry_run:
        filter_desc.append("DRY RUN")
    filter_str = f" ({', '.join(filter_desc)})" if filter_desc else ""
    print(f"Jobs to rescore: {total}{filter_str}")

    if args.dry_run:
        print()
        print("Would rescore:")
        for r in rows[:20]:
            print(f"  [{r['relevance_score']}] {r['title'][:50]} @ {r['company']}")
        if total > 20:
            print(f"  ... (+{total - 20} more)")
        conn.close()
        return

    if unusable := rule_files.broken():
        conn.close()
        print(f"Error: findajob can't read {' or '.join(p.file for p in unusable)}, so no job can be scored.")
        sys.exit(1)

    log_event("rescore_started", total=total, min_score=args.min_score, limit=args.limit)

    scored_count = 0
    manual_count = 0
    error_count = 0
    prefilter_count = 0
    paused = False

    for i, row in enumerate(rows, 1):
        job_id = row["id"]
        title = row["title"]
        company = row["company"] or ""
        location = row["location"] or ""
        jd_text = row["raw_jd_text"]
        old_stage = row["stage"]

        print(f"[{i}/{total}] {title} @ {company}", flush=True)

        try:
            scored, latency_ms, completion = score_job(title, company, location, jd_text, candidate_profile)
        except FreeModelsPaused as e:
            # Not a failure (#1355): the job keeps its stage and score. A busy
            # model skips this job; any other pause ends the run with exit code 0.
            print(f"  {free_mode.message_for(e)}", flush=True)
            if e.reason == "busy":
                log_event("score_skipped_busy", job_id=job_id, reason=e.reason)
                continue
            log_event("scoring_paused", reason=e.reason, job_id=job_id, operation="rescore")
            paused = True
            break
        except Exception as e:
            print(f"  ERROR: {e}")
            log_event("rescore_error", job_id=job_id, error=str(e))
            error_count += 1
            continue

        new_stage = write_score(conn, job_id, scored)
        conn.commit()

        if old_stage != new_stage:
            write_audit(conn, job_id, "stage", old_stage, new_stage)

        # cost_usd_override + token overrides come from response.usage when
        # the LLM was actually called (#470). All three travel together so the
        # row is fully API-authoritative on the wrapper path. A no-completion
        # hit (prefilter reject, pre-response scorer error) logs an explicit
        # zero rather than a heuristic estimate (#1145) — log_call requires a
        # real value and can never fall back silently.
        scoring_input = (jd_text or "") + candidate_profile
        scoring_output = str(scored)
        log_call(
            conn,
            job_id=job_id,
            operation="rescore",
            model=completion.model if completion is not None else role_model("job_scorer"),
            input_text=scoring_input,
            output_text=scoring_output,
            latency_ms=latency_ms,
            success=True,
            cost_usd_override=(completion.cost_usd if completion is not None else 0.0),
            input_tokens_override=(completion.prompt_tokens if completion is not None else 0),
            output_tokens_override=(completion.completion_tokens if completion is not None else 0),
        )
        conn.commit()

        score = scored.get("relevance_score")
        prefiltered = latency_ms == 0
        if prefiltered:
            prefilter_count += 1
        print(f"  score={score} stage={new_stage} [{latency_ms}ms]{'  [prefilter]' if prefiltered else ''}", flush=True)

        if new_stage == "manual_review":
            manual_count += 1
        else:
            scored_count += 1

        if not prefiltered:
            time.sleep(0.3)  # Rate limit only applies to LLM calls

    conn.close()

    if paused:
        print("Stopped early: the remaining jobs were not rescored. Run this again later.")
    print(
        f"\nDone. scored={scored_count} manual_review={manual_count} errors={error_count} prefiltered={prefilter_count}"
    )
    log_event(
        "rescore_complete",
        total=total,
        scored=scored_count,
        manual_review=manual_count,
        errors=error_count,
        prefiltered=prefilter_count,
    )

    print("Done.")


if __name__ == "__main__":
    main()
