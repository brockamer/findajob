"""Triage must not hold the write lock across a run of duplicates (#1236).

Each duplicate used to run ``INSERT OR IGNORE INTO duplicate_groups`` and
``continue`` with no commit. Python's ``sqlite3`` opens an implicit write
transaction at that INSERT, and the next commit only came when the loop
inserted a new job, so a long run of duplicates kept the write lock and
every web write in that window failed with ``database is locked``.

The probe runs on every ``fingerprint()`` call, i.e. at the top of each
loop iteration, after the previous iteration's writes. It opens a second
connection with a short timeout and tries to take the write lock.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from findajob.cleaning import fingerprint as real_fingerprint
from tests.conftest import init_test_db

_N_DUPLICATES = 250
_TITLE, _COMPANY, _LOCATION = "Product Manager", "Acme", "Remote"


class _AllDuplicatesAdapter:
    name = "fake"

    def fetch(self, queries: list[str]) -> list[dict]:
        return [
            {
                "title": _TITLE,
                "company": _COMPANY,
                "location": _LOCATION,
                "url": f"https://example.com/dup/{i}",
                "source": "manual",
            }
            for i in range(_N_DUPLICATES)
        ]


def test_dedupe_loop_releases_write_lock_between_iterations(tmp_path: Path, monkeypatch) -> None:
    from findajob.triage import orchestrator

    db = tmp_path / "pipeline.db"
    init_test_db(db)

    seed = sqlite3.connect(db)
    seed.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, stage) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'rejected')",
        (
            "seed-job",
            real_fingerprint(_TITLE, _COMPANY, _LOCATION),
            "https://example.com/seed",
            _TITLE,
            _COMPANY,
            _LOCATION,
            "manual",
        ),
    )
    seed.commit()
    seed.close()

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / ".onboarding-complete").write_text("2026-01-01T00:00:00Z\n")
    profile = tmp_path / "profile.md"
    profile.write_text("Test candidate profile.\n")

    monkeypatch.setattr(orchestrator, "BASE", str(tmp_path))
    monkeypatch.setattr(orchestrator, "DB_PATH", str(db))
    monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_AllDuplicatesAdapter()]))
    monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: "A usable job description. " * 10)
    monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])

    probes: list[str | None] = []

    def _probing_fingerprint(*args, **kwargs):
        other = sqlite3.connect(db, timeout=0.05, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
            probes.append(None)
        except sqlite3.OperationalError as exc:
            probes.append(str(exc))
        finally:
            other.close()
        return real_fingerprint(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "fingerprint", _probing_fingerprint)

    orchestrator.main()

    blocked = [p for p in probes if p is not None]
    assert len(probes) >= _N_DUPLICATES
    assert not blocked, f"{len(blocked)}/{len(probes)} loop iterations held the write lock: {blocked[0]}"

    conn = sqlite3.connect(db)
    (count,) = conn.execute("SELECT COUNT(*) FROM duplicate_groups").fetchone()
    conn.close()
    assert count == _N_DUPLICATES, "every duplicate, including the final partial batch, must be recorded"
