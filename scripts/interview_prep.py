#!/usr/bin/env python3
"""Interview-prep — entry-point shim.

Logic lives in `findajob.interview.orchestrator`. This script:
1. Takes the run lock (`findajob.prep.run_lock`, #1586) before any paid call, so
   the watchdog can fail this run's task soon after its process dies.
2. Calls `orchestrator.main()` (which reads sys.argv: company, title, job_id)
3. Logs `interview_prep_failed` on any unhandled exception before re-raising.
   A free-model pause (#1355) is not a failure: it exits with `PAUSED_EXIT_CODE`
   and logs nothing as failed (the task row is already recorded `paused`).

Launched as a detached subprocess from POST /board/jobs/{fp}/interview (see
findajob.web.routes.board_actions). Re-clicking "Interviewing" on the board
regenerates a fresh artifact with a new timestamp.
"""

import sys

from findajob.audit import log_event
from findajob.background_tasks import PAUSED_EXIT_CODE, record_own_pid
from findajob.cliargs import positional_argv
from findajob.interview.orchestrator import DB_PATH, main
from findajob.llm.openrouter import FreeModelsPaused
from findajob.prep.run_lock import hold
from findajob.restore_lock import state_job

if __name__ == "__main__":
    # Hold off while a restore swaps state (findajob.restore_lock).
    with state_job("interview-prep"):
        # Held until this process ends, so the watchdog can tell that it has (#1586).
        hold(DB_PATH)
        # The launcher's own write of it can fail, and the watchdog needs it to spare a slow run (#1585).
        record_own_pid(DB_PATH)
        try:
            main()
        except FreeModelsPaused:
            # #1355: the free-model limit stopped the run; the task is already
            # recorded paused. Not a failure, so no ``interview_prep_failed``.
            sys.exit(PAUSED_EXIT_CODE)
        except Exception as exc:
            fields = positional_argv()
            job_id = fields[2] if len(fields) > 2 else "unknown"
            company = fields[0] if len(fields) > 0 else "unknown"
            title = fields[1] if len(fields) > 1 else "unknown"
            log_event(
                "interview_prep_failed",
                job_id=job_id,
                company=company,
                title=title,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
