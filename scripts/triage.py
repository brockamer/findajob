#!/usr/bin/env python3
"""Daily triage pipeline — entry-point shim.

Logic lives in `findajob.triage.orchestrator`. This script:
1. Installs the SIGTERM handler (so a triage timeout logs a termination event)
2. Parses CLI flags
3. Calls `orchestrator.main(...)` and converts any unhandled exception into
   a `pipeline_crash` log event before re-raising.

Keeping this surface ≤50 LOC is a soft architectural rule (CLAUDE.md). All
behavior beyond entry-point glue belongs in `findajob.triage.*`.
"""

import argparse
import signal
import traceback

from findajob.audit import cron_event_span, log_event
from findajob.restore_lock import state_job
from findajob.search_pause import exit_if_paused
from findajob.triage.orchestrator import _on_sigterm, main

if __name__ == "__main__":
    # Hold off while a restore swaps state (findajob.restore_lock).
    with state_job("triage"):
        exit_if_paused("triage")  # before cron_event_span: a SystemExit inside it would log failed
        signal.signal(signal.SIGTERM, _on_sigterm)
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--gmail-since-days",
            type=int,
            default=None,
            metavar="N",
            help="fetch Gmail messages from the past N days instead of incrementally (diagnostic/backfill)",
        )
        args = parser.parse_args()
        try:
            with cron_event_span("triage"):
                main(gmail_since_days=args.gmail_since_days)
        except Exception as e:
            log_event("pipeline_crash", error=str(e), traceback=traceback.format_exc())
            raise
