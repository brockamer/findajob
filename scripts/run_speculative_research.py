#!/usr/bin/env python3
"""Detached subprocess entry: run speculative research for a request_id.

Spawned from POST /ingest/speculative as a background process. Reads the
DB, runs run_research(), exits. Idempotent on re-spawn (e.g. for
regeneration) because run_research caches briefing_md across retries.

Usage:
    python scripts/run_speculative_research.py <request_id>
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from findajob.audit import log_event
from findajob.background_tasks import PAUSED_EXIT_CODE, writeback_subprocess
from findajob.db import connect
from findajob.llm.openrouter import FreeModelsPaused
from findajob.paths import BASE, load_env
from findajob.restore_lock import state_job
from findajob.speculative.runner import run_research


def main(argv: list[str]) -> int:
    load_env()  # the OpenRouter key when run by `docker exec` (#1393)
    if len(argv) != 2 or not argv[1].isdigit():
        print("usage: run_speculative_research.py <request_id>", file=sys.stderr)
        return 2
    request_id = int(argv[1])

    db_path = Path(BASE) / "data" / "pipeline.db"
    profile = Path(BASE) / "candidate_context" / "profile.md"
    master_resume = Path(BASE) / "candidate_context" / "master_resume.md"
    companies_dir = Path(BASE) / "companies"

    # M6 writeback contract: the launcher inserted a background_tasks
    # row with status='running' before spawn; this writes back
    # succeeded/failed/paused on exit. The local try/except still catches
    # unexpected errors and stamps speculative_requests.status='failed'
    # for the operator-facing status page — both surfaces are populated.
    try:
        with writeback_subprocess(str(db_path)):
            conn = connect(db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                run_research(
                    conn=conn,
                    request_id=request_id,
                    profile_path=profile,
                    master_resume_path=master_resume,
                    companies_dir=companies_dir,
                )
            except FreeModelsPaused:
                # #1355: the free-model limit stopped the run. run_research already
                # set the request 'paused'; it must not be overwritten with 'failed'
                # below. writeback_subprocess records the task 'paused' on the way out.
                raise
            except Exception as e:
                log_event("speculative_research_uncaught_exception", request_id=request_id, error=str(e))
                # run_research best-efforts a status='failed' write on known errors;
                # this catches truly unexpected (e.g. DB connection errors) so the
                # speculative_requests row also reflects state.
                try:
                    conn.execute(
                        "UPDATE speculative_requests SET status='failed', error_message=? WHERE id=?",
                        (f"unexpected: {e}", request_id),
                    )
                    conn.commit()
                except Exception:
                    pass
                raise
            finally:
                conn.close()
    except FreeModelsPaused:
        return PAUSED_EXIT_CODE
    return 0


if __name__ == "__main__":
    # Hold off while a restore swaps state (findajob.restore_lock).
    with state_job("speculative-research"):
        sys.exit(main(sys.argv))
