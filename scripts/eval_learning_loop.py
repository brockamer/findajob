#!/usr/bin/env python3
# scripts/eval_learning_loop.py
"""
Score a made-up job set without the learning loop, with today's hint and with the replayed code arm (#1331).
Run manually from a checkout; the pipeline never launches it. Prints a cost estimate and makes no AI call
unless --run --max-usd <dollars> is given.

This shim sets JSP_BASE to a new scratch folder before it imports anything from findajob, because
findajob.paths reads JSP_BASE once, at import. The harness then never sees an instance's database,
config or notifications, and refuses to start if findajob points anywhere else.

Usage:
    eval_learning_loop.py                              # estimate only
    eval_learning_loop.py --rates 0.30 0.45            # estimate at the given USD per million tokens, offline
    eval_learning_loop.py --run --max-usd 20           # the paid run, with a hard spending cap
    eval_learning_loop.py --replay RESULTS.json        # recompute the learning trial from saved scores, no AI calls

A published run (and a replay) also rewrites the results page, docs/evals.md.

It works in its own scratch folder. The made-up data is copied there, so no instance's database, config
or notifications are touched. The folder is removed after a full run whose results are published, and after
an estimate. It is kept, with its path printed, for --keep-scratch, a probe run (--sample-families), a cap
stop, an aborted pass, an unpublished run, an interrupt or an error: from the first paid call it may hold
paid results. The API key is read from the process environment only.
"""

import os
import sys
import tempfile
from pathlib import Path


def main() -> int:
    # JSP_BASE must be set before ANY findajob import: findajob.paths reads it once, at import.
    if any(m == "findajob" or m.startswith("findajob.") for m in sys.modules):
        print("eval_learning_loop: findajob was imported before JSP_BASE was set; refusing", file=sys.stderr)
        return 2
    base = Path(tempfile.mkdtemp(prefix="findajob-eval-"))
    os.environ["JSP_BASE"] = str(base)
    os.environ.pop("NTFY_TOPIC", None)
    os.environ.pop("FINDAJOB_LOCATION_GATE", None)
    from findajob.evals.learning_loop import main as run  # noqa: E402, PLC0415 - must follow JSP_BASE

    return run(sys.argv[1:], base_dir=base)


if __name__ == "__main__":
    sys.exit(main())
