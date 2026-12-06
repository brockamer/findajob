"""#1483: speculative research folders are tracked, and recovered when missing.

A speculative research folder (``companies/<Company>_SPECULATIVE_<date>_<time>/``)
holds only ``briefing.md``. It is named by bare folder name in
``speculative_requests.briefing_folder`` and ``jobs.speculative_briefing_folder``,
never by ``jobs.prep_folder_path``. The orphan sweep, the prep-start quarantine
and the health check all read
:func:`findajob.prep.quarantine.tracked_top_level_folder_names`, so that one set
must include those names. When a folder was already tidied away,
:func:`findajob.prep.quarantine.restore_speculative_folder` brings it back
before prep pays for new research.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import audit
from findajob.notifications import health_check
from findajob.prep.quarantine import (
    quarantine_stale_prep_folders,
    restore_speculative_folder,
    tracked_top_level_folder_names,
)
from tests.conftest import init_test_db

# Reuse the real Phase A harness (fixtures are plain pytest fixtures).
from tests.test_prep_phase_split import (  # noqa: F401
    COMPANY,
    FP,
    JOB_ID,
    TITLE,
    URL,
    _fake_run_role,
    isolate_event_log,
    isolated_base,
    mocked_orchestrator,
)

SCRIPTS = Path(__file__).parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import watchdog  # noqa: E402

SPEC = "Acme_SPECULATIVE_2026-12-01_093000"
BRIEFING = "# Acme research\n\nHiring signals.\n"


@pytest.fixture(autouse=True)
def _redirect_log(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


@pytest.fixture()
def companies(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    d = tmp_path / "companies"
    d.mkdir()
    return d


def _events(tmp_path) -> list[dict]:
    p = tmp_path / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def _old(path: Path, hours: int = 3) -> None:
    ts = (datetime.now(UTC) - timedelta(hours=hours)).timestamp()
    os.utime(path, (ts, ts))


def _make_folder(parent: Path, name: str, *, briefing: str | None = BRIEFING, old: bool = True) -> Path:
    folder = parent / name
    folder.mkdir(parents=True)
    if briefing is not None:
        (folder / "briefing.md").write_text(briefing)
    if old:
        _old(folder)
    return folder


def _add_request(db, folder: str | None, status: str = "ready_for_review", briefing_md: str | None = BRIEFING) -> None:
    db.execute(
        "INSERT INTO speculative_requests (company, status, briefing_md, briefing_folder) VALUES ('Acme', ?, ?, ?)",
        (status, briefing_md, folder),
    )
    db.commit()


def _add_spec_job(db, folder: str | None, stage: str = "scored") -> None:
    jid = str(uuid.uuid4())[:8]
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, synthetic, "
        "speculative_briefing_folder) VALUES (?, ?, 'http://x', '[SPEC] Director', 'Acme', 'web_speculative', ?, 1, ?)",
        (jid, f"fp_{jid}", stage, folder),
    )
    db.commit()


# ── tracked set ────────────────────────────────────────────────────────────────


def test_tracked_set_includes_job_and_request_folders(db):
    _add_spec_job(db, "Job_SPECULATIVE_2026-12-01_000001", stage="rejected")
    _add_request(db, "Req_SPECULATIVE_2026-12-01_000002", status="ready_for_review")
    _add_request(db, "Appr_SPECULATIVE_2026-12-01_000003", status="approved")
    _add_request(db, "Trash_SPECULATIVE_2026-12-01_000004", status="trashed")
    _add_request(db, None)
    _add_request(db, "")
    names = tracked_top_level_folder_names(db)
    assert "Job_SPECULATIVE_2026-12-01_000001" in names
    assert "Req_SPECULATIVE_2026-12-01_000002" in names
    assert "Appr_SPECULATIVE_2026-12-01_000003" in names
    assert "Trash_SPECULATIVE_2026-12-01_000004" not in names
    assert "" not in names


@pytest.mark.parametrize("bad", ["../x", ".stale", ".", "..", "_applied", "a/b", "a\\b", "/abs/x", ".hidden"])
def test_unsafe_values_are_not_tracked(db, bad):
    _add_spec_job(db, bad)
    _add_request(db, bad)
    assert tracked_top_level_folder_names(db) == set()


# ── sweep ──────────────────────────────────────────────────────────────────────


def test_sweep_keeps_folder_named_by_spec_job(db, companies):
    _make_folder(companies, SPEC)
    _add_spec_job(db, SPEC)
    assert watchdog.sweep_orphan_folders(db) == 0
    assert (companies / SPEC / "briefing.md").is_file()


@pytest.mark.parametrize("status", ["ready_for_review", "approved"])
def test_sweep_keeps_folder_named_by_live_request(db, companies, status):
    _make_folder(companies, SPEC)
    _add_request(db, SPEC, status=status)
    assert watchdog.sweep_orphan_folders(db) == 0
    assert (companies / SPEC / "briefing.md").is_file()


def test_sweep_still_moves_trashed_and_unreferenced_folders(db, companies):
    trashed = "Trash_SPECULATIVE_2026-12-01_000004"
    loose = "Loose_SPECULATIVE_2026-12-01_000005"
    _make_folder(companies, trashed)
    _make_folder(companies, loose)
    _add_request(db, trashed, status="trashed")
    assert watchdog.sweep_orphan_folders(db) == 2
    assert (companies / ".stale" / trashed).is_dir()
    assert (companies / ".stale" / loose).is_dir()


# ── prep-start quarantine ──────────────────────────────────────────────────────


def test_quarantine_keeps_referenced_speculative_folder(db, companies):
    _make_folder(companies, SPEC)
    unref = _make_folder(companies, "Acme_SPECULATIVE_2026-12-02_100000")
    _add_request(db, SPEC)
    moved = quarantine_stale_prep_folders(db, str(companies), "Acme_", "Acme_Director_2026-12-06_120000")
    assert moved == [unref.name]
    assert (companies / SPEC).is_dir()


# ── health check ───────────────────────────────────────────────────────────────


def test_health_check_does_not_list_referenced_speculative_folder(db, tmp_path, monkeypatch):
    companies = tmp_path / "companies"
    companies.mkdir()
    _make_folder(companies, SPEC)
    _make_folder(companies, "Loose_SPECULATIVE_2026-12-01_000005")
    _add_request(db, SPEC)
    sent: list[str] = []
    monkeypatch.setattr(
        health_check, "recent_log_events", lambda hours=25: [{"event": "pipeline_complete"}, {"event": "watchdog_run"}]
    )
    monkeypatch.setattr(health_check, "db_connect", lambda: db)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    body = sent[0]
    assert "Loose_SPECULATIVE_2026-12-01_000005" in body  # control: an unreferenced folder is still listed
    assert SPEC not in body
    assert "1 folder(s) in companies/ with no matching DB record" in body


# ── recovery helper ────────────────────────────────────────────────────────────


def test_restore_from_stale_exact_name_content_intact(db, companies):
    _make_folder(companies / ".stale", SPEC, briefing="stale content\n")
    assert restore_speculative_folder(db, str(companies), SPEC) == "restored_from_stale"
    assert (companies / SPEC / "briefing.md").read_text() == "stale content\n"
    assert not (companies / ".stale" / SPEC).exists()


def test_restore_ignores_suffixed_stale_variant(db, companies, tmp_path):
    _make_folder(companies / ".stale", f"{SPEC}_ab12")
    assert restore_speculative_folder(db, str(companies), SPEC) == "unavailable"
    assert not (companies / SPEC).exists()
    assert (companies / ".stale" / f"{SPEC}_ab12").is_dir()


def test_restore_never_overwrites_live_folder_with_briefing(db, companies):
    live = _make_folder(companies, SPEC, briefing="live\n")
    (live / "sentinel.txt").write_text("keep")
    _make_folder(companies / ".stale", SPEC, briefing="stale\n")
    assert restore_speculative_folder(db, str(companies), SPEC) == "present"
    assert (live / "briefing.md").read_text() == "live\n"
    assert (live / "sentinel.txt").read_text() == "keep"
    assert (companies / ".stale" / SPEC / "briefing.md").read_text() == "stale\n"


def test_restore_never_overwrites_live_folder_without_briefing(db, companies):
    live = _make_folder(companies, SPEC, briefing=None)
    (live / "sentinel.txt").write_text("keep")
    _make_folder(companies / ".stale", SPEC, briefing="stale\n")
    assert restore_speculative_folder(db, str(companies), SPEC) == "present"
    assert sorted(p.name for p in live.iterdir()) == ["sentinel.txt"]
    assert (companies / ".stale" / SPEC / "briefing.md").is_file()


def test_restore_never_replaces_empty_live_directory(db, companies):
    """os.rename onto an empty directory would silently replace it on Linux."""
    live = companies / SPEC
    live.mkdir()
    inode = os.stat(live).st_ino
    _make_folder(companies / ".stale", SPEC, briefing="stale\n")
    assert restore_speculative_folder(db, str(companies), SPEC) == "present"
    assert os.stat(live).st_ino == inode
    assert list(live.iterdir()) == []
    assert (companies / ".stale" / SPEC / "briefing.md").read_text() == "stale\n"


def test_restore_treats_dangling_symlink_as_present(db, companies):
    (companies / SPEC).symlink_to(companies / "nowhere")
    _make_folder(companies / ".stale", SPEC)
    assert restore_speculative_folder(db, str(companies), SPEC) == "present"
    assert (companies / ".stale" / SPEC).is_dir()


def test_restore_treats_a_plain_file_as_present(db, companies):
    (companies / SPEC).write_text("not a folder")
    assert restore_speculative_folder(db, str(companies), SPEC) == "present"
    assert (companies / SPEC).read_text() == "not a folder"


def test_restore_rebuilds_from_db_byte_for_byte(db, companies, tmp_path):
    text = "# Title\r\n\n  indented\ttab  \n\n\nunicode — end\n\n"
    _add_request(db, SPEC, briefing_md=text)
    assert restore_speculative_folder(db, str(companies), SPEC) == "rebuilt_from_db"
    assert (companies / SPEC / "briefing.md").read_bytes() == text.encode()
    assert [e for e in _events(tmp_path) if e["event"] == "speculative_folder_restored"][-1]["source"] == "db"


def test_restore_from_stale_logs_event(db, companies, tmp_path):
    _make_folder(companies / ".stale", SPEC)
    restore_speculative_folder(db, str(companies), SPEC)
    evs = [e for e in _events(tmp_path) if e["event"] == "speculative_folder_restored"]
    assert evs and evs[-1]["folder"] == SPEC and evs[-1]["source"] == "stale"


def test_restore_unavailable_without_db_text(db, companies):
    assert restore_speculative_folder(db, str(companies), SPEC) == "unavailable"
    _add_request(db, SPEC, briefing_md="")
    assert restore_speculative_folder(db, str(companies), SPEC) == "unavailable"
    assert not (companies / SPEC).exists()


@pytest.mark.parametrize("bad", ["", ".", "..", "../x", ".stale", "_applied", "a/b", "a\\b", "/abs"])
def test_restore_invalid_name_touches_nothing(db, companies, bad):
    _add_request(db, bad)
    assert restore_speculative_folder(db, str(companies), bad) == "invalid_name"
    assert list(companies.iterdir()) == []


def test_restore_skips_stale_copy_without_briefing_and_rebuilds(db, companies, tmp_path):
    _add_request(db, SPEC, briefing_md="from db\n")
    stale = _make_folder(companies / ".stale", SPEC, briefing=None)
    (stale / "other.txt").write_text("x")
    assert restore_speculative_folder(db, str(companies), SPEC) == "rebuilt_from_db"
    assert (companies / SPEC / "briefing.md").read_text() == "from db\n"
    assert (stale / "other.txt").is_file()  # the stale copy stays where it was


def test_restore_skips_stale_copy_with_empty_briefing_and_rebuilds(db, companies):
    _add_request(db, SPEC, briefing_md="from db\n")
    stale = _make_folder(companies / ".stale", SPEC, briefing="")
    assert restore_speculative_folder(db, str(companies), SPEC) == "rebuilt_from_db"
    assert (companies / SPEC / "briefing.md").read_text() == "from db\n"
    assert (stale / "briefing.md").is_file()


def test_restore_skips_stale_copy_whose_briefing_is_a_symlink(db, companies, tmp_path):
    target = tmp_path / "real.md"
    target.write_text("elsewhere")
    stale = _make_folder(companies / ".stale", SPEC, briefing=None)
    (stale / "briefing.md").symlink_to(target)
    assert restore_speculative_folder(db, str(companies), SPEC) == "unavailable"
    assert not (companies / SPEC).exists()
    assert stale.is_dir()


def test_rebuild_leaves_no_temp_dir_behind(db, companies):
    _add_request(db, SPEC)
    assert restore_speculative_folder(db, str(companies), SPEC) == "rebuilt_from_db"
    assert sorted(p.name for p in companies.iterdir()) == [SPEC]


def test_rebuild_write_failure_leaves_nothing_behind(db, companies, monkeypatch):
    _add_request(db, SPEC)

    def _fail(fd):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", _fail)
    assert restore_speculative_folder(db, str(companies), SPEC) == "unavailable"
    assert list(companies.iterdir()) == []


def test_rebuild_does_not_replace_a_folder_that_appears_before_the_rename(db, companies, monkeypatch):
    _add_request(db, SPEC)
    real_fsync = os.fsync

    def _fsync_then_race(fd):
        real_fsync(fd)
        (companies / SPEC).mkdir()  # the live name appears while the temp folder is being built

    monkeypatch.setattr(os, "fsync", _fsync_then_race)
    assert restore_speculative_folder(db, str(companies), SPEC) == "present"
    assert list((companies / SPEC).iterdir()) == []
    assert sorted(p.name for p in companies.iterdir()) == [SPEC]


def test_rebuild_rename_failure_with_nothing_live_is_unavailable(db, companies, monkeypatch):
    _add_request(db, SPEC)

    def _failing_rename(src, dst):
        raise OSError("simulated rename failure")

    monkeypatch.setattr(os, "rename", _failing_rename)
    assert restore_speculative_folder(db, str(companies), SPEC) == "unavailable"
    assert list(companies.iterdir()) == []  # no live folder, no leftover temp folder


def test_restore_does_not_create_a_missing_companies_dir(db, tmp_path):
    missing = tmp_path / "no_companies"
    _add_request(db, SPEC)
    assert restore_speculative_folder(db, str(missing), SPEC) == "unavailable"
    assert not missing.exists()


# ── watchdog restore pass ──────────────────────────────────────────────────────


def test_watchdog_restore_pass_counts_only_restored_folders(db, companies):
    _make_folder(companies / ".stale", SPEC)
    rebuilt = "Rebuilt_SPECULATIVE_2026-12-01_000009"
    trashed = "Trash_SPECULATIVE_2026-12-01_000004"
    _add_spec_job(db, SPEC)
    _add_request(db, rebuilt)
    _add_request(db, trashed, status="trashed")
    assert watchdog.restore_referenced_speculative_folders(db) == 2
    assert (companies / SPEC / "briefing.md").is_file()
    assert (companies / rebuilt / "briefing.md").read_text() == BRIEFING
    assert not (companies / trashed).exists()
    # A second pass finds everything present.
    assert watchdog.restore_referenced_speculative_folders(db) == 0


def test_watchdog_restore_pass_survives_a_failing_names_query(db, companies, tmp_path, monkeypatch):
    def _boom(conn):
        raise sqlite3.OperationalError("no such table")

    monkeypatch.setattr(watchdog, "referenced_speculative_folder_names", _boom)
    assert watchdog.restore_referenced_speculative_folders(db) == 0
    evs = [e for e in _events(tmp_path) if e["event"] == "speculative_folder_restore_failed"]
    assert evs and evs[-1]["folder"] is None and "no such table" in evs[-1]["error"]


class _KeepOpen:
    """Forwards to the real connection but ignores close(), so main() can run on the test database."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        pass


def test_watchdog_main_restores_then_sweeps_and_reports_the_count(db, companies, tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "load_env", lambda *a, **k: {})
    monkeypatch.setattr(watchdog, "connect", lambda *a, **kw: _KeepOpen(db))
    _make_folder(companies / ".stale", SPEC)
    loose = _make_folder(companies, "Loose_SPECULATIVE_2026-12-01_000005")
    _add_request(db, SPEC)

    watchdog.main()

    assert (companies / SPEC / "briefing.md").read_text() == BRIEFING
    assert not (companies / ".stale" / SPEC).exists()
    assert (companies / ".stale" / loose.name).is_dir()  # the sweep still ran, after the restore
    runs = [e for e in _events(tmp_path) if e["event"] == "watchdog_run"]
    assert len(runs) == 1
    assert runs[0]["speculative_folders_restored"] == 1
    assert runs[0]["orphans_swept"] == 1


def test_watchdog_main_still_reports_when_the_restore_pass_cannot_read_names(db, companies, tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "load_env", lambda *a, **k: {})
    monkeypatch.setattr(watchdog, "connect", lambda *a, **kw: _KeepOpen(db))

    def _boom(conn):
        raise sqlite3.OperationalError("boom")

    monkeypatch.setattr(watchdog, "referenced_speculative_folder_names", _boom)
    loose = _make_folder(companies, "Loose_SPECULATIVE_2026-12-01_000005")

    watchdog.main()

    runs = [e for e in _events(tmp_path) if e["event"] == "watchdog_run"]
    assert len(runs) == 1 and runs[0]["speculative_folders_restored"] == 0
    assert (companies / ".stale" / loose.name).is_dir()


# ── prep ───────────────────────────────────────────────────────────────────────


def test_prep_reuses_briefing_restored_from_stale(isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch):  # noqa: F811
    import findajob.prep.orchestrator as orch

    db_path = isolated_base / "data" / "pipeline.db"
    stale = isolated_base / "companies" / ".stale" / SPEC
    stale.mkdir(parents=True)
    (stale / "briefing.md").write_text("# Restored research\n\nbody\n\n## Overall Recommendation: Apply\n")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text, synthetic, "
        "speculative_briefing_folder) VALUES (?, ?, ?, ?, ?, 'web_speculative', 'prep_in_progress', 'jd text', 1, ?)",
        (JOB_ID, FP, URL, TITLE, COMPANY, SPEC),
    )
    conn.commit()
    conn.close()

    roles: list[str] = []

    def _recording_run_role(role, prompt, **kw):
        roles.append(role)
        return _fake_run_role(role, prompt, **kw)

    monkeypatch.setattr(orch, "run_role", _recording_run_role)

    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert "company_researcher" not in roles
    assert (isolated_base / "companies" / SPEC / "briefing.md").is_file()
    events = [json.loads(line)["event"] for line in isolate_event_log.read_text().splitlines()]
    assert "speculative_folder_restored" in events
    assert "speculative_briefing_reused" in events
    assert "speculative_briefing_missing" not in events


def test_prep_continues_when_recovery_raises(isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch):  # noqa: F811
    import findajob.prep.orchestrator as orch

    db_path = isolated_base / "data" / "pipeline.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text, synthetic, "
        "speculative_briefing_folder) VALUES (?, ?, ?, ?, ?, 'web_speculative', 'prep_in_progress', 'jd text', 1, ?)",
        (JOB_ID, FP, URL, TITLE, COMPANY, SPEC),
    )
    conn.commit()
    conn.close()

    def _boom(*a, **kw):
        raise RuntimeError("recovery blew up")

    monkeypatch.setattr(orch, "restore_speculative_folder", _boom)
    roles: list[str] = []
    monkeypatch.setattr(orch, "run_role", lambda role, p, **kw: roles.append(role) or _fake_run_role(role, p, **kw))

    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert "company_researcher" in roles  # existing fallback still runs
    events = [json.loads(line)["event"] for line in isolate_event_log.read_text().splitlines()]
    assert "speculative_folder_restore_failed" in events
    assert "speculative_briefing_missing" in events


def _seed_spec_job(base, folder):
    conn = sqlite3.connect(base / "data" / "pipeline.db")
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text, synthetic, "
        "speculative_briefing_folder) VALUES (?, ?, ?, ?, ?, 'web_speculative', 'prep_in_progress', 'jd text', 1, ?)",
        (JOB_ID, FP, URL, TITLE, COMPANY, folder),
    )
    conn.commit()
    conn.close()


def _run_phase_a_recording_roles(orch, monkeypatch):
    roles: list[str] = []
    monkeypatch.setattr(orch, "run_role", lambda role, p, **kw: roles.append(role) or _fake_run_role(role, p, **kw))
    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    return roles


def test_prep_falls_back_without_reading_a_path_for_an_invalid_folder_name(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
):
    import findajob.prep.orchestrator as orch

    (isolated_base / "x").mkdir()
    (isolated_base / "x" / "briefing.md").write_text("# outside\n\n## Overall Recommendation: Apply\n")
    _seed_spec_job(isolated_base, "../x")

    roles = _run_phase_a_recording_roles(orch, monkeypatch)

    assert "company_researcher" in roles
    events = [json.loads(line) for line in isolate_event_log.read_text().splitlines()]
    missing = [e for e in events if e["event"] == "speculative_briefing_missing"]
    assert missing and missing[0]["reason"] == "invalid_name"
    assert "speculative_briefing_reused" not in [e["event"] for e in events]


def test_prep_falls_back_when_the_referenced_path_is_a_plain_file(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
):
    import findajob.prep.orchestrator as orch

    (isolated_base / "companies" / SPEC).write_text("not a folder")
    _seed_spec_job(isolated_base, SPEC)

    roles = _run_phase_a_recording_roles(orch, monkeypatch)

    assert "company_researcher" in roles
    assert (isolated_base / "companies" / SPEC).read_text() == "not a folder"
    events = [json.loads(line)["event"] for line in isolate_event_log.read_text().splitlines()]
    assert "speculative_briefing_missing" in events
