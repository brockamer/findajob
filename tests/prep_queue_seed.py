"""Shared set-up for the prep queue's pass and hold tests (#1523). Popen, ntfy and OpenRouter are faked."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

import findajob.paths
from findajob import actions, audit, config_loader, openrouter_credits, prep_queue, spend_ceiling
from findajob.llm import free_mode, model_resolver
from findajob.notifications import ntfy
from tests.conftest import init_test_db

POSTING = "Coordinate weekly deliveries across two warehouses and lead the operations team."
PAID_ID = "vendorx/paid-model"
FREE_ID = "vendorx/model-a:free"
STAGE = {"research": "scored", "write": "briefing_ready", "redo": "materials_drafted", "bring_back": "waitlisted"}


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def assert_write_lock_free(path: Path) -> None:
    """Raises "database is locked" when any connection holds the write lock."""
    probe = sqlite3.connect(path, timeout=0)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.rollback()
    finally:
        probe.close()


@dataclass
class World:
    """One temporary instance: its database, budget, credit, and what it launched and sent."""

    base: Path
    db: sqlite3.Connection
    launched: list[str] = field(default_factory=list)
    notices: list[tuple[str, str, str]] = field(default_factory=list)
    """``(kind, title, body)``"""
    lock_errors: list[str] = field(default_factory=list)
    """Outward calls made while the write lock was held."""
    no_credit: bool | None = None
    limit_remaining: float | None = None
    """What is left of the key's own spending limit; ``None`` when it has none."""
    credit_checks: int = 0
    popen_error: Exception | None = None
    cost_per_launch: float = 0.0

    @property
    def path(self) -> Path:
        return self.base / "pipeline.db"

    def outward(self, name: str) -> None:
        try:
            assert_write_lock_free(self.path)
        except sqlite3.OperationalError:
            self.lock_errors.append(name)

    def job(self, job_id: str, stage: str = "scored", *, jd: str | None = POSTING, folder: str | None = None) -> None:
        """``folder`` is made under ``companies/`` with a briefing in it."""
        path = self.base / "companies" / folder if folder else None
        if path is not None:
            path.mkdir(parents=True)
            (path / "Tester Briefing - Acme - Sr Ops - 20260513-120000.md").write_text("# Briefing\n\nBody.")
        self.db.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, raw_jd_text) "
            "VALUES (?, ?, 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, ?)",
            (job_id, f"fp_{job_id}", stage, str(path) if path else None, jd),
        )
        self.db.commit()

    def enqueue(
        self,
        job_id: str,
        action: str = "research",
        *,
        hold: str | None = None,
        agreed: prep_queue.Agreed = "all",
    ) -> None:
        """``agreed`` is for a Redo only."""
        assert prep_queue.add(self.db, job_id, action, self.stage(job_id), agreed if action == "redo" else None)
        self.db.execute("UPDATE prep_queue SET hold_reason=? WHERE job_id=?", (hold, job_id))
        self.db.commit()

    def waiting(self, *job_ids: str, action: str = "research", hold: str | None = None) -> None:
        """Jobs at the stage ``action`` starts from, each with a row at the back of the queue."""
        for job_id in job_ids:
            self.job(job_id, STAGE[action])
            self.enqueue(job_id, action, hold=hold)

    def task(self, job_id: str, status: str, *, minutes_ago: float = 1, kind: str = "prep") -> None:
        ended = None if status == "running" else f"-{minutes_ago * 60:.0f} seconds"
        self.db.execute(
            "INSERT INTO background_tasks (job_id, kind, status, finished_at) VALUES (?, ?, ?, datetime('now', ?))",
            (job_id, kind, status, ended),
        )
        self.db.commit()

    def running(self, *job_ids: str) -> None:
        for job_id in job_ids:
            self.job(job_id, "prep_in_progress")
            self.task(job_id, "running")

    def finish_all(self) -> None:
        """Every running prep succeeds and frees its slot."""
        self.db.execute(
            "UPDATE background_tasks SET status='succeeded', finished_at=datetime('now') WHERE status='running'"
        )
        self.db.execute("UPDATE jobs SET stage='briefing_ready' WHERE stage='prep_in_progress'")
        self.db.commit()

    def forget_tasks(self) -> None:
        """Ten minutes pass: no finished run is recent any more."""
        self.db.execute("UPDATE background_tasks SET finished_at=datetime(finished_at, '-11 minutes')")
        self.db.commit()

    def drop_trigger(self) -> None:
        self.db.execute("DROP TRIGGER prep_queue_leave")
        self.db.commit()

    def stage(self, job_id: str) -> str:
        return self.db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()[0]

    def queue(self) -> dict[str, str | None]:
        """job id -> hold reason, in queue order."""
        return {r.job_id: r.hold_reason for r in prep_queue.rows(self.db)}

    def queue_id(self, job_id: str) -> int:
        row = prep_queue.entry(self.db, job_id)
        assert row is not None
        return row.id

    def budget(self, dollars: float | None) -> None:
        path = self.base / "spend_ceiling.txt"
        path.unlink(missing_ok=True)
        if dollars is not None:
            path.write_text(f"{dollars:.2f}")

    def spend(self, dollars: float) -> None:
        conn = connect(self.path)
        conn.execute(
            "INSERT INTO cost_log (operation, model, cost_usd, logged_at) VALUES ('t', 'm', ?, ?)",
            (dollars, datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        conn.close()

    def next_month(self) -> None:
        """What was spent becomes an earlier month's."""
        self.db.execute("UPDATE cost_log SET logged_at = datetime(logged_at, '-40 days')")
        self.db.commit()

    def credit(self, no_credit: bool | None) -> None:
        """What OpenRouter answers from now on; ``None`` is no answer."""
        self.no_credit = no_credit
        free_mode._reset_credit_cache_for_tests()

    def warm_credit(self) -> None:
        """Ask once now, so that a test that holds the write lock makes no credit check under it."""
        free_mode._key_has_no_credit()

    def unwritable_log(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every ``log_event`` raises, whoever calls it."""
        monkeypatch.setattr(audit, "LOG_PATH", str(self.base / "companies"))

    def free_mode(self, roles: Iterable[str]) -> None:
        """Turn free mode on, with a free model for ``roles`` only."""
        cfg = self.base / "config"
        lines = ["free_models:"] + [f"  {role}: {FREE_ID}" for role in sorted(roles)]
        (cfg / "free_models.yaml").write_text("\n".join(lines) + "\n")
        model_resolver.set_free_mode(True, config_dir=cfg)

    def events(self, name: str) -> list[dict]:
        log = self.base / "events.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        return [e for e in map(json.loads, lines) if e["event"] == name]


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.setattr(findajob.paths, "BASE", str(tmp_path))
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", tmp_path / "spend_ceiling.txt")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
    (tmp_path / "companies").mkdir()
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    for role in free_mode.KIND_ROLES["prep"]:
        (roles / f"{role}.md").write_text(f"---\nmodel: openrouter:{PAID_ID}\n---\nBODY\n")
    init_test_db(tmp_path / "pipeline.db")
    free_mode._reset_credit_cache_for_tests()
    spend_ceiling._alerts_fired.clear()
    made = World(tmp_path, connect(tmp_path / "pipeline.db"))

    class _FakePopen:
        pid = 99999

        def __init__(self, args: list[str], **_kw: object) -> None:
            made.outward("popen")
            if made.popen_error is not None:
                raise made.popen_error
            made.launched.append(args[-1])
            if made.cost_per_launch:
                made.spend(made.cost_per_launch)

    def _send(title: str, body: str, *_a: object, kind: str = "send_raw", **_kw: object) -> None:
        made.outward(f"notice {kind}")
        made.notices.append((kind, title, body))

    def _check_key(_key: str) -> openrouter_credits.KeyCheck:
        made.outward("credit check")
        made.credit_checks += 1
        if made.no_credit is None:
            return openrouter_credits.KeyCheck(status="unknown", info=None)
        info = openrouter_credits.KeyInfo(made.no_credit, None, None, made.limit_remaining)
        return openrouter_credits.KeyCheck(status="ok", info=info)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(ntfy, "send", _send)
    monkeypatch.setattr(openrouter_credits, "check_key", _check_key)
    monkeypatch.setattr(openrouter_credits, "fetch_credit_balance", lambda _key: None)
    yield made
    made.db.close()
    free_mode._reset_credit_cache_for_tests()
    spend_ceiling._alerts_fired.clear()
    assert made.lock_errors == []
