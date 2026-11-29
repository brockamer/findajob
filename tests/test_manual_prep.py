"""scripts/manual_prep.py inserts a row prep_application.py will run on (#1141)."""

import sqlite3
import subprocess
import sys
from pathlib import Path

from findajob.db.migrate import apply_pending

SCRIPTS = Path(__file__).parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import manual_prep  # noqa: E402


def test_manual_prep_inserts_the_row_already_claimed(tmp_path, monkeypatch):
    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db_path)
    apply_pending(conn)
    conn.close()
    job_file = tmp_path / "job.txt"
    job_file.write_text("company: Acme\ntitle: Ops Lead\nurl: https://example.com/j/1\n---\n" + "x" * 80)
    monkeypatch.setattr(manual_prep, "DB_PATH", str(db_path))
    monkeypatch.setattr(sys, "argv", ["manual_prep.py", str(job_file)])
    launched: list[list[str]] = []
    monkeypatch.setattr(
        manual_prep.subprocess,
        "run",
        lambda cmd, **_k: launched.append(cmd) or subprocess.CompletedProcess(cmd, 0),
    )

    try:
        manual_prep.main()
    except SystemExit as exc:
        assert exc.code == 0

    conn = sqlite3.connect(db_path)
    stage = conn.execute("SELECT stage FROM jobs WHERE company='Acme'").fetchone()[0]
    tasks = conn.execute("SELECT kind, status FROM background_tasks").fetchall()
    conn.close()
    assert stage == "prep_in_progress"
    assert tasks == [("prep", "running")], "the watchdog needs a task row to reset a run that dies"
    assert launched and any(arg.endswith("prep_application.py") for arg in launched[0])
