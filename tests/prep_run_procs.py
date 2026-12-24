"""One temporary instance with real prep processes, for the tests of the prep run lock (#1586)."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tests.conftest import init_test_db

REPO_ROOT = Path(__file__).resolve().parents[1]
PREP_SCRIPT = REPO_ROOT / "scripts" / "prep_application.py"
INTERVIEW_SCRIPT = REPO_ROOT / "scripts" / "interview_prep.py"
STANDIN = REPO_ROOT / "tests" / "fixtures" / "prep_standin.py"
POSTING = "Coordinate weekly deliveries across two warehouses and lead the operations team."


def wait_until(check: Callable[[], bool], seconds: float = 30.0) -> None:
    """Poll until ``check`` is true. The limit is generous: it only bounds a broken run."""
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


class PrepWorld:
    def __init__(self, base: Path) -> None:
        self.base = base
        for name in ("data", "logs", "candidate_context", "companies", "config"):
            (base / name).mkdir()
        (base / "candidate_context" / "profile.md").write_text("# Profile\n\nName: Tester\n")
        (base / "candidate_context" / "master_resume.md").write_text("# Resume\n\nRan operations.\n")
        self.db_path = str(base / "data" / "pipeline.db")
        init_test_db(Path(self.db_path))
        self.db = sqlite3.connect(self.db_path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.log_path = base / "logs" / "pipeline.jsonl"
        self.procs: list[subprocess.Popen[bytes]] = []
        self._seeded = 0

    def seed(
        self, *, stage: str = "prep_in_progress", kind: str = "prep", minutes_ago: float = 3, pid: int | None = None
    ) -> tuple[str, int]:
        """A claimed job and its running task, as a launcher leaves them: claim first, then the task row."""
        self._seeded += 1
        job_id = f"job{self._seeded}"
        started = datetime.now(UTC) - timedelta(minutes=minutes_ago)
        self.db.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, stage_updated, raw_jd_text) "
            "VALUES (?, ?, 'https://x.test', 'Sr Ops', ?, 'test', ?, ?, ?)",
            (job_id, f"fp_{job_id}", f"Acme {job_id}", stage, started.replace(microsecond=0).isoformat(), POSTING),
        )
        cur = self.db.execute(
            "INSERT INTO background_tasks (job_id, kind, started_at, pid) VALUES (?, ?, ?, ?)",
            (job_id, kind, started.strftime("%Y-%m-%d %H:%M:%S"), pid),
        )
        self.db.commit()
        assert cur.lastrowid is not None
        return job_id, cur.lastrowid

    def start_prep(
        self, job_id: str, task_id: int, *, child: bool = False, task_env: bool = True
    ) -> subprocess.Popen[bytes]:
        """The real prep script in its own process group, parked at its first model call."""
        args = [str(PREP_SCRIPT), "--", f"Acme {job_id}", "Sr Ops", "https://x.test", job_id]
        return self._start(args, task_id, child=child, task_env=task_env)

    def start_interview(self, job_id: str, task_id: int) -> subprocess.Popen[bytes]:
        """The real interview-prep script, parked at its first model call. The job gets a briefing first."""
        folder = self.base / "companies" / f"Acme_{job_id}"
        folder.mkdir()
        (folder / "briefing.md").write_text("# Briefing\n\nBody.")
        self.db.execute(
            "UPDATE jobs SET prep_folder_path=?, raw_jd_text=? WHERE id=?", (str(folder), POSTING * 10, job_id)
        )
        self.db.commit()
        args = [str(INTERVIEW_SCRIPT), "--", f"Acme {job_id}", "Sr Ops", job_id]
        return self._start(args, task_id)

    def _start(
        self, args: list[str], task_id: int, *, child: bool = False, task_env: bool = True
    ) -> subprocess.Popen[bytes]:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        env["JSP_BASE"] = str(self.base)
        env.pop("FINDAJOB_BG_TASK_ID", None)
        env.pop("PREP_STANDIN_CHILD", None)
        if task_env:
            env["FINDAJOB_BG_TASK_ID"] = str(task_id)
        if child:
            env["PREP_STANDIN_CHILD"] = "1"
        with (self.base / "logs" / "prep.out").open("ab") as out:
            proc = subprocess.Popen(
                [sys.executable, str(STANDIN), *args], env=env, start_new_session=True, stdout=out, stderr=out
            )
        self.procs.append(proc)
        name = f"standin-{task_id if task_env else 'none'}.parked"
        wait_until(lambda: (self.base / "data" / name).exists() or proc.poll() is not None)
        assert proc.poll() is None, (self.base / "logs" / "prep.out").read_text()
        return proc

    def parked_note(self, task_id: int | str) -> str:
        return (self.base / "data" / f"standin-{task_id}.parked").read_text()

    def child_pid(self, task_id: int) -> int:
        return int((self.base / "data" / f"standin-{task_id}.child").read_text())

    def lock_file(self, task_id: int) -> Path:
        return self.base / "data" / ".prep-runs" / f"{task_id}.lock"

    def task(self, task_id: int) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM background_tasks WHERE id=?", (task_id,)).fetchone()

    def stage(self, job_id: str) -> str:
        return self.db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()[0]

    def events(self, name: str) -> list[dict]:
        if not self.log_path.exists():
            return []
        rows = [json.loads(line) for line in self.log_path.read_text().splitlines() if line.strip()]
        return [row for row in rows if row["event"] == name]

    @staticmethod
    def group_alive(pgid: int) -> bool:
        """True while a process of the group runs (an exited one that nobody has reaped does not count)."""
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / "stat").read_text().rpartition(")")[2].split()
            except (OSError, ValueError):
                continue
            if fields[2] == str(pgid) and fields[0] != "Z":
                return True
        return False

    def close(self) -> None:
        for proc in self.procs:
            # Each prep leads its own group, so this reaches its programs and never the test run.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=10)
        self.db.close()
