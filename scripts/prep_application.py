#!/usr/bin/env python3
"""Application-materials prep — entry-point shim.

Logic and failure recovery live in `findajob.prep.orchestrator`: `main()`
reads sys.argv (company, title, url, job_id, --phase) and, on an unhandled
error, resets the job according to the phase that was running (#1142).

Launched as a detached subprocess from the board's prep routes (see
findajob.web.routes.board_actions).
"""

from findajob.prep.orchestrator import DB_PATH, main
from findajob.prep.run_lock import hold
from findajob.restore_lock import state_job

if __name__ == "__main__":
    # Hold off while a restore swaps state (findajob.restore_lock).
    with state_job("prep"):
        # Held until this process ends, so the watchdog can tell that it has (#1586).
        hold(DB_PATH)
        main()
