"""A retired source in active_sources.txt is swapped for its successor when the
successor is ready, and otherwise left alone and reported to the operator (#1460)."""

from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path

import pytest

from findajob import audit
from findajob.fetchers.adapters import registry
from findajob.fetchers.adapters.registry import (
    REGISTERED_ADAPTERS,
    REPLACED_BY,
    RETIRED_ADAPTERS,
    RETIRED_SUCCESSORS,
    SkippedSource,
    plain_name,
    replace_retired_sources,
    skipped_sources,
    source_is_configured,
    successor_ready,
    swap_notices,
)

JSEARCH_NOTICE = "Google Jobs search has shut down, so findajob now searches LinkedIn instead. Nothing for you to do."


def _ok(_name: str) -> tuple[bool, str]:
    return True, ""


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[sqlite3.Connection, Path, Path]:
    """A base dir with config/, a config_changes table and a captured pipeline log."""
    base = tmp_path / "base"
    (base / "config").mkdir(parents=True)
    log = tmp_path / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE config_changes (id INTEGER PRIMARY KEY, lever TEXT, changed_by TEXT,"
        " change_summary TEXT, content_hash TEXT)"
    )
    return conn, base / "config" / "active_sources.txt", log


def _events(log: Path, name: str) -> list[dict]:
    if not log.exists():
        return []
    return [r for r in (json.loads(x) for x in log.read_text().splitlines() if x.strip()) if r["event"] == name]


def test_every_successor_maps_a_retired_name_to_a_registered_one() -> None:
    retired = {cls.name for cls in RETIRED_ADAPTERS}
    registered = {cls.name for cls in REGISTERED_ADAPTERS}
    assert set(RETIRED_SUCCESSORS) <= retired
    assert set(RETIRED_SUCCESSORS.values()) <= registered
    assert RETIRED_SUCCESSORS["jsearch"] == "jobs-api14"
    assert set(registry.SWAP_NOTICES) <= set(RETIRED_SUCCESSORS)


def test_plain_names() -> None:
    assert plain_name("jsearch") == "Google Jobs"
    assert plain_name("jobs-api14") == "Jobs API"
    assert plain_name("not-a-source") == "not-a-source"


def test_working_key_swaps_exactly_once(stack) -> None:
    conn, active, log = stack
    active.write_text("# my sources\njsearch\ngreenhouse\n")
    active.chmod(0o640)
    calls: list[str] = []

    def ready(name: str) -> tuple[bool, str]:
        calls.append(name)
        return True, ""

    assert replace_retired_sources(conn, active, ready) == [("jsearch", "jobs-api14")]
    assert replace_retired_sources(conn, active, ready) == []  # nothing left to swap

    assert calls == ["jobs-api14"]  # no key check once jsearch is gone
    assert active.read_text() == "# my sources\njobs-api14\ngreenhouse\n"
    assert stat.S_IMODE(active.stat().st_mode) == 0o640
    rows = conn.execute("SELECT lever, changed_by, change_summary, content_hash FROM config_changes").fetchall()
    assert len(rows) == 1
    assert rows[0][:2] == ("active_sources", REPLACED_BY)
    assert rows[0][2] == "Replaced retired source jsearch with jobs-api14"
    assert rows[0][3]
    assert [(e["adapter"], e["successor"]) for e in _events(log, "adapter_replaced")] == [("jsearch", "jobs-api14")]
    assert swap_notices(conn) == [JSEARCH_NOTICE]


def test_successor_already_listed_is_not_repeated(stack) -> None:
    conn, active, _ = stack
    active.write_text("jobs-api14\njsearch\njsearch\n")
    assert replace_retired_sources(conn, active, _ok) == [("jsearch", "jobs-api14")]
    assert active.read_text() == "jobs-api14\n"


@pytest.mark.parametrize("reason", ["no_key", "check_failed: RapidAPI rejected the key"])
def test_not_ready_leaves_the_file_byte_for_byte(stack, reason: str) -> None:
    conn, active, log = stack
    before = "# mine\r\njsearch\r\ngreenhouse\r\n"
    active.write_bytes(before.encode())
    mtime = active.stat().st_mtime_ns
    assert replace_retired_sources(conn, active, lambda _n: (False, reason)) == []
    assert active.read_bytes() == before.encode()
    assert active.stat().st_mtime_ns == mtime
    assert conn.execute("SELECT COUNT(*) FROM config_changes").fetchone()[0] == 0
    assert [(e["adapter"], e["reason"]) for e in _events(log, "adapter_replace_skipped")] == [("jsearch", reason)]
    assert _events(log, "adapter_replaced") == []
    assert swap_notices(conn) == []


def test_replace_skips_swap_when_key_unchecked(stack, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, active, log = stack
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    monkeypatch.setattr("findajob.onboarding.rapidapi_smoke.verify_rapidapi_key", lambda _key: (None, None))
    before = "# mine\njsearch\ngreenhouse\n"
    active.write_text(before)
    mtime = active.stat().st_mtime_ns
    assert replace_retired_sources(conn, active) == []  # the real successor_ready
    assert active.read_text() == before
    assert active.stat().st_mtime_ns == mtime
    assert [(e["adapter"], e["reason"]) for e in _events(log, "adapter_replace_skipped")] == [("jsearch", "unchecked")]
    assert _events(log, "adapter_replaced") == []


def test_no_retired_name_means_no_key_check(stack) -> None:
    conn, active, _ = stack
    active.write_text("jobs-api14\nnot-a-source\n")

    def ready(_n: str) -> tuple[bool, str]:
        raise AssertionError("no key check without a retired name")

    assert replace_retired_sources(conn, active, ready) == []


def test_absent_file_is_left_absent(stack) -> None:
    conn, active, _ = stack
    assert replace_retired_sources(conn, active, _ok) == []
    assert not active.exists()


def test_failed_write_keeps_the_file_and_logs(stack, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, active, log = stack
    active.write_text("jsearch\n")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("findajob.fetchers.adapters.registry.os.replace", boom)
    assert replace_retired_sources(conn, active, _ok) == []
    assert active.read_text() == "jsearch\n"
    assert not active.with_suffix(".txt.swap.tmp").exists()
    assert conn.execute("SELECT COUNT(*) FROM config_changes").fetchone()[0] == 0
    assert [e["phase"] for e in _events(log, "adapter_replace_failed")] == ["write"]


def test_swap_notice_goes_once_the_file_changes_again(stack) -> None:
    conn, _, _ = stack
    conn.execute(
        "INSERT INTO config_changes (lever, changed_by, change_summary) VALUES (?, ?, ?)",
        ("active_sources", REPLACED_BY, "Replaced retired source jsearch with jobs-api14"),
    )
    assert swap_notices(conn) == [JSEARCH_NOTICE]
    conn.execute(
        "INSERT INTO config_changes (lever, changed_by, change_summary) VALUES ('active_sources', 'manual', NULL)"
    )
    assert swap_notices(conn) == []


def test_successor_ready_without_a_key_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    monkeypatch.setenv("JSEARCH_API_KEY", "old-key")  # does not carry over

    def no_network(_key: str):
        raise AssertionError("no request without a key")

    monkeypatch.setattr("findajob.onboarding.rapidapi_smoke.verify_rapidapi_key", no_network)
    assert successor_ready("jobs-api14") == (False, "no_key")
    assert successor_ready("greenhouse") == (False, "no_check")


def test_successor_ready_unchecked_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    monkeypatch.setattr("findajob.onboarding.rapidapi_smoke.verify_rapidapi_key", lambda _key: (None, None))
    assert successor_ready("jobs-api14") == (False, "unchecked")


def test_successor_ready_uses_the_smoke_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    seen: list[str] = []

    def fake(key: str):
        seen.append(key)
        return (False, "not subscribed") if key == "k" else (True, None)

    monkeypatch.setattr("findajob.onboarding.rapidapi_smoke.verify_rapidapi_key", fake)
    assert successor_ready("jobs-api14") == (False, "check_failed: not subscribed")
    monkeypatch.setenv("RAPIDAPI_KEY", "good")
    assert successor_ready("jobs-api14") == (True, "")
    assert seen == ["k", "good"]


def test_skipped_sources_names_retired_and_unknown_once_in_file_order(tmp_path: Path) -> None:
    active = tmp_path / "active_sources.txt"
    active.write_text("jobs-api14\njsearch\njobs-apl4\njsearch\n")
    assert skipped_sources(active) == [
        SkippedSource(name="jsearch", retired=True, successor="jobs-api14"),
        SkippedSource(name="jobs-apl4", retired=False, successor=None),
    ]


def test_source_is_configured_follows_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    assert source_is_configured("jobs-api14") is False
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    assert source_is_configured("jobs-api14") is True
    assert source_is_configured("jsearch") is False


def test_a_raising_check_does_not_stop_triage(stack) -> None:
    conn, active, log = stack
    active.write_text("jsearch\n")

    def boom(_n: str) -> tuple[bool, str]:
        raise RuntimeError("env broke")

    assert replace_retired_sources(conn, active, boom) == []
    assert active.read_text() == "jsearch\n"
    assert [(e["phase"], e["error_type"]) for e in _events(log, "adapter_replace_failed")] == [
        ("check", "RuntimeError")
    ]


def test_check_failure_reason_is_the_first_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    long = (
        'RapidAPI rejected the request (HTTP 403 Forbidden). Response body: "You are not subscribed". '
        "This usually means one of: (1) the key is invalid"
    )
    monkeypatch.setattr("findajob.onboarding.rapidapi_smoke.verify_rapidapi_key", lambda _k: (False, long))
    assert successor_ready("jobs-api14") == (False, "check_failed: RapidAPI rejected the request (HTTP 403 Forbidden)")


def test_listed_sources_never_returns_the_defaults(tmp_path: Path) -> None:
    active = tmp_path / "active_sources.txt"
    assert registry.listed_sources(active) == []  # absent
    active.write_text("# header only\n")
    assert registry.listed_sources(active) == []
    active.write_text("# h\njsearch\n\ngreenhouse\n")
    assert registry.listed_sources(active) == ["jsearch", "greenhouse"]


def test_a_save_during_the_check_is_not_overwritten(stack) -> None:
    """Review finding: the check is a network call; a page save in that window
    must survive, and the swap applies to what is on disk after the check."""
    conn, active, _ = stack
    active.write_text("jsearch\ngreenhouse\n")

    def ready(_n: str) -> tuple[bool, str]:
        active.write_text("jsearch\nashby\n")  # the user saved meanwhile
        return True, ""

    assert replace_retired_sources(conn, active, ready) == [("jsearch", "jobs-api14")]
    assert active.read_text() == "jobs-api14\nashby\n"


def test_the_swap_waits_for_a_save_holding_the_lock(stack) -> None:
    """Codex P2: a page save between the swap's read and its write must not be
    lost. Both take active_sources_lock, so the swap reads after the save."""
    import threading
    import time

    _, active, log = stack
    # The worker runs in its own thread, so it needs a connection it may use there.
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE config_changes (id INTEGER PRIMARY KEY, lever TEXT, changed_by TEXT,"
        " change_summary TEXT, content_hash TEXT)"
    )
    active.write_text("jsearch\ngreenhouse\n")
    result: list = []
    with registry.active_sources_lock(active):
        worker = threading.Thread(target=lambda: result.append(replace_retired_sources(conn, active, _ok)))
        worker.start()
        time.sleep(0.3)
        assert worker.is_alive()  # blocked on the lock, has not written
        assert active.read_text() == "jsearch\ngreenhouse\n"
        active.write_text("jsearch\nashby\n")  # the page save, under the lock
    worker.join(timeout=5)
    assert result == [[("jsearch", "jobs-api14")]]
    assert active.read_text() == "jobs-api14\nashby\n"
    assert _events(log, "adapter_replace_failed") == []
    assert conn.execute("SELECT COUNT(*) FROM config_changes").fetchone()[0] == 1


def test_a_save_that_removed_the_retired_name_means_no_write(stack) -> None:
    conn, active, log = stack
    active.write_text("jsearch\n")

    def ready(_n: str) -> tuple[bool, str]:
        active.write_text("greenhouse\n")  # the user saved without jsearch meanwhile
        return True, ""

    assert replace_retired_sources(conn, active, ready) == []
    assert active.read_text() == "greenhouse\n"
    assert conn.execute("SELECT COUNT(*) FROM config_changes").fetchone()[0] == 0
    assert _events(log, "adapter_replaced") == []


def test_a_lock_failure_is_logged_not_raised(stack, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, active, log = stack
    active.write_text("jsearch\n")

    def no_lock(_path=None):
        raise PermissionError("read-only config dir")

    monkeypatch.setattr(registry, "active_sources_lock", no_lock)
    assert replace_retired_sources(conn, active, _ok) == []
    assert active.read_text() == "jsearch\n"
    assert [e["phase"] for e in _events(log, "adapter_replace_failed")] == ["lock"]


def test_a_lock_file_owned_by_someone_else_still_locks(tmp_path: Path) -> None:
    """Fable finding: a read-only lock file (e.g. created by a root triage) must
    not make the lock fail for the app user."""
    active = tmp_path / "active_sources.txt"
    lock_file = tmp_path / ".active_sources.txt.lock"
    lock_file.write_text("")
    lock_file.chmod(0o444)
    with registry.active_sources_lock(active):
        pass
