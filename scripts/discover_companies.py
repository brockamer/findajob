#!/usr/bin/env python3
"""scripts/discover_companies.py — entry point for the weekly discovery cron.

Calls findajob.discoverer.run(base_root) and exits 0/1 by RunResult.success.
A run the free-model limit stopped (RunResult.paused, #1355) is not a failure:
it prints the reason and exits 0, as triage does.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from findajob.audit import cron_event_span, log_event
from findajob.discoverer import run as run_discovery
from findajob.onboarding import is_complete as _onboarding_is_complete
from findajob.paths import BASE, load_env
from findajob.restore_lock import state_job
from findajob.search_pause import exit_if_paused


def main() -> int:
    with cron_event_span("discover"):
        parser = argparse.ArgumentParser(description="Discover companies for the candidate profile.")
        parser.add_argument(
            "--profile",
            type=Path,
            default=None,
            help="Path to profile.md (default: BASE/candidate_context/profile.md)",
        )
        parser.add_argument(
            "--ntfy",
            dest="ntfy",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Enable ntfy alerts on failure / cost-threshold breach (default: enabled).",
        )
        args = parser.parse_args()
        load_env()  # keys and DISCOVERY_COST_THRESHOLD_USD when run by `docker exec` (#1393)
        base_root = Path(BASE)
        if not _onboarding_is_complete(base_root):
            log_event("discovery_skipped", reason="not_onboarded")
            return 0
        result = run_discovery(base_root, profile_path=args.profile, ntfy_enabled=args.ntfy)
        if result.success:
            print(f"discovery: wrote {result.count} companies (cost={result.cost_usd or 'unknown'})")
            return 0
        if result.paused:
            print(f"discovery: paused — {result.error}")
            return 0
        print(f"discovery: FAILED — {result.error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # Hold off while a restore swaps state (findajob.restore_lock).
    with state_job("discover-companies"):
        exit_if_paused("discover")  # before main() opens the cron span
        sys.exit(main())
