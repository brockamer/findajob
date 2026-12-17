#!/usr/bin/env python3
"""Recompute learned scores once, by hand (#1391).

Applies the current learned-adjustment mode to every eligible job: in ``on``
it lowers scores, in ``shadow`` or ``off`` it puts lowered scores back.
``--dry-run`` works on an in-memory copy and writes nothing.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import UTC, datetime

from findajob.config_loader import load_scorer_scopes
from findajob.db import connect
from findajob.paths import BASE, load_env
from findajob.restore_lock import state_job
from findajob.scoring_loop import learned_adjustment_mode, recompute

DB_PATH = f"{BASE}/data/pipeline.db"
PROFILE_PATH = f"{BASE}/candidate_context/profile.md"


def _read_profile() -> str:
    with open(PROFILE_PATH) as f:
        return f.read()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="show the result and write nothing")
    args = parser.parse_args(argv)
    load_env()
    mode = learned_adjustment_mode()
    try:
        conn = connect(DB_PATH, ro=args.dry_run, timeout=30)
        target: sqlite3.Connection | None = None
        try:
            target = conn
            if args.dry_run:
                target = connect(":memory:")
                conn.backup(target)
            # The profile and scopes are read only when the pass needs them: a restore never does.
            summary = recompute(
                target,
                mode=mode,
                profile_text=_read_profile,
                scopes=load_scorer_scopes,
                now=datetime.now(UTC),
                at="command",
                log=not args.dry_run,
            )
        finally:
            if target is not None and target is not conn:
                target.close()
            conn.close()
    except Exception as e:  # noqa: BLE001 - report plainly, exit 1
        print(f"Could not recompute learned scores: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    prefix = "Dry run, nothing saved. " if args.dry_run else ""
    print(
        f"{prefix}Ranked lower: {summary.ranked_lower}. Put back: {summary.restored}. "
        f"Still ranked lower: {summary.lowered}."
    )
    return 0


if __name__ == "__main__":
    # Hold off while a restore swaps state (findajob.restore_lock).
    with state_job("recompute-learned-scores"):
        sys.exit(main())
