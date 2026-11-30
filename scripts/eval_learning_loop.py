#!/usr/bin/env python3
# scripts/eval_learning_loop.py
"""
Score a made-up job set without the learning loop, with today's hint and with the replayed code arm (#1331).
Run manually. Prints a cost estimate and calls nothing unless --run --max-usd <dollars> is given.

Usage:
    eval_learning_loop.py                              # estimate only
    eval_learning_loop.py --rates 0.30 0.45            # estimate at the given USD per million tokens, offline
    eval_learning_loop.py --run --max-usd 20           # the paid run, with a hard spending cap

It works in its own scratch folder. The made-up data is copied there, so no instance's database, config
or notifications are touched. The folder is removed afterwards (unless --keep-scratch, a probe run or a
cap stop), and the API key is read from the process environment only.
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
