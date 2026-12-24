"""The real prep or interview-prep script with stand-in AI calls, parked at its first paid call (#1586).

Used by the prep lock tests and by ``scripts/test_prep_restart.sh``, which mounts it into a
container. It reaches no network. Arguments are the script's own path, then its arguments:

    python3 prep_standin.py <path>/prep_application.py -- <company> <title> <url> <job_id>

At the first model call it writes, under ``$BASE/data``, ``standin-<task id>.parked`` ("locked"
or "unlocked": whether this run's lock file was there), after ``.pid`` and, when
``PREP_STANDIN_CHILD`` is set, ``.child``: a program it started, in its process group.
"""

import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

import findajob.interview.orchestrator as interview
import findajob.prep.orchestrator as orchestrator
from findajob.paths import BASE


def _write(name: str, text: str) -> None:
    tmp = Path(BASE) / "data" / f"{name}.part"
    tmp.write_text(text)
    tmp.rename(tmp.with_suffix(""))


def _parked_model_call(*_args: object, **_kwargs: object) -> str:
    task = os.environ.get("FINDAJOB_BG_TASK_ID") or "none"
    lock = Path(BASE) / "data" / ".prep-runs" / f"{task}.lock"
    _write(f"standin-{task}.pid", str(os.getpid()))
    if os.environ.get("PREP_STANDIN_CHILD"):
        _write(f"standin-{task}.child", str(subprocess.Popen(["sleep", "600"]).pid))
    _write(f"standin-{task}.parked", "locked" if lock.is_file() else "unlocked")
    time.sleep(600)
    raise SystemExit(1)


orchestrator.run_role = _parked_model_call
orchestrator.fetch_models = lambda: {}
orchestrator.ntfy_send = lambda *a, **k: None
interview.run_role = _parked_model_call
interview.ntfy_send = lambda *a, **k: None

sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
