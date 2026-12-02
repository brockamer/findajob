#!/usr/bin/env python3
# ~/JobSearchPipeline/scripts/manual_prep.py
"""
Read a manual job file and kick off prep_application.py.

Usage:
    python3 scripts/manual_prep.py [path_to_file]

Default file: <repo_root>/manual_job.txt

File format:
    company: CompanyName
    title: Job Title
    url: https://linkedin.com/jobs/view/...
    ---
    Full JD text below the --- separator
"""

import hashlib
import os
import signal
import subprocess
import sys
import uuid
from datetime import UTC, datetime

from findajob.actions import reset_prep_to_scored
from findajob.background_tasks import TASK_ID_ENV_VAR, record_failed, record_start
from findajob.db import connect
from findajob.paths import BASE, IMAGE_ROOT

DB_PATH = f"{BASE}/data/pipeline.db"
DEFAULT_FILE = f"{BASE}/manual_job.txt"


def parse_file(path):
    with open(path) as f:
        raw = f.read()

    if "---" not in raw:
        print("ERROR: File must contain '---' separator between header and JD text.")
        sys.exit(1)

    header, jd_text = raw.split("---", 1)
    jd_text = jd_text.strip()

    meta = {}
    for line in header.strip().splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip().lower()] = val.strip()

    for required in ("company", "title", "url"):
        if required not in meta or not meta[required]:
            print(f"ERROR: Missing required field '{required}' in header.")
            sys.exit(1)

    if len(jd_text) < 50:
        print(f"WARNING: JD text is only {len(jd_text)} chars — prep may produce weak output.")

    return meta["company"], meta["title"], meta["url"], jd_text


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_FILE
    if not os.path.exists(path):
        print(f"ERROR: File not found: {path}")
        sys.exit(1)

    company, title, url, jd_text = parse_file(path)
    job_id = f"manual-{uuid.uuid4().hex[:8]}"
    now = datetime.now(UTC).isoformat()

    # Insert into DB, already claimed: prep_application.py runs only on a
    # prep_in_progress row (#1141), and its final write is guarded on it.
    conn = connect(DB_PATH, timeout=30)
    conn.execute(
        """INSERT INTO jobs (id, fingerprint, source, title, company, url, raw_jd_text, stage, stage_updated,
                            created_at, updated_at)
        VALUES (?, ?, 'manual', ?, ?, ?, ?, 'prep_in_progress', ?, ?, ?)""",
        (job_id, hashlib.sha256(url.encode()).hexdigest()[:16], title, company, url, jd_text, now, now, now),
    )
    conn.commit()
    # A background_tasks row lets the watchdog reset the job if this run dies
    # (Ctrl-C, OOM) instead of leaving it at prep_in_progress for good. It is
    # also the run's token (#1319): the orchestrator's final write checks it.
    task_id = record_start(conn, job_id=job_id, kind="prep")

    print(f"Inserted {job_id}: {company} / {title}")
    print(f"JD length: {len(jd_text)} chars")
    print("Launching prep_application.py ...")

    # Kick off prep in its own session, as the board does, and record its PID:
    # the watchdog stops a run past the 60-minute ceiling by signalling that
    # process group, and it only signals a PID it can read from the task row.
    try:
        proc = subprocess.Popen(
            [sys.executable, f"{IMAGE_ROOT}/scripts/prep_application.py", "--", company, title, url, job_id],
            start_new_session=True,
            env={**os.environ, TASK_ID_ENV_VAR: str(task_id)},
        )
    except Exception as exc:
        # Reset while the task is still running (the guard's "task running"
        # clause), then fail it: a failed task with the job left at
        # prep_in_progress would never be reaped.
        reset_prep_to_scored(conn, job_id, reason="launch_failed", task_id=task_id, require_running=True)
        record_failed(conn, task_id, error_message=f"Popen failed: {exc}")
        conn.close()
        raise
    try:
        # Best-effort: the child is already running, so a failed backfill must not
        # fail its task (#1319); the watchdog just cannot signal a run with no PID.
        try:
            conn.execute("UPDATE background_tasks SET pid=? WHERE id=?", (proc.pid, task_id))
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"WARNING: could not record the prep PID ({exc}); the watchdog cannot stop this run")
        returncode = proc.wait()
    except KeyboardInterrupt:
        # The child leads its own session, so the terminal's Ctrl-C never reaches
        # it (nor does it when it lands during the backfill above). Stop its whole
        # group. A SIGTERMed child writes nothing back, so reset the job and fail
        # its task here, in that order: the guard needs the task still running.
        print("Interrupted: stopping prep ...")
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
        reset_prep_to_scored(conn, job_id, reason="interrupted", task_id=task_id, require_running=True)
        record_failed(conn, task_id, error_message="Interrupted (Ctrl-C)")
        conn.close()
        sys.exit(130)
    conn.close()
    sys.exit(returncode)


if __name__ == "__main__":
    main()
