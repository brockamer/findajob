"""A new time zone applies while findajob runs (#1134): the web process, the crontab and the signal.

A real process named ``supercronic`` stands in for the scheduler, and a small script for its ``-test``. The
real supercronic is checked in a container by ``scripts/test_timezone_live.sh``.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.paths import load_env
from findajob.timeutil import local_tz
from findajob.web import live_zone
from findajob.web.app import create_app
from findajob.web.live_zone import LiveZone, crontab_with_zone
from tests.conftest import init_test_db

CRONTAB = "# rendered\n\nPYTHONUNBUFFERED=1\n\n# triage: nightly\n30 0 * * *   python3 /app/scripts/triage.py\n"
# Named supercronic, its last argument a crontab: on SIGUSR2 it copies what it would read, and ends.
_STANDIN = 'trap \'cp "$1" "$1.read"; exit 0\' USR2; : > "$1.ready"; while :; do sleep 0.05; done'


@pytest.fixture(autouse=True)
def _utc_and_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))


@pytest.fixture()
def base(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture()
def crontab(tmp_path: Path) -> Path:
    path = tmp_path / "crontab"
    path.write_text(CRONTAB, encoding="utf-8")
    return path


def _program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    """``supercronic`` on the PATH, for the check of the copy."""
    folder = tmp_path / "bin"
    folder.mkdir(exist_ok=True)
    (folder / "supercronic").write_text("#!/bin/sh\n" + body, encoding="utf-8")
    (folder / "supercronic").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture()
def scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crontab: Path) -> Iterator[subprocess.Popen[bytes]]:
    _program(tmp_path, monkeypatch, '[ "$1" = -test ] && grep -q "^CRON_TZ=" "$2"\n')
    proc = subprocess.Popen(["supercronic", "-c", _STANDIN, "x", str(crontab)], executable="/bin/sh")
    try:
        _wait(Path(f"{crontab}.ready").exists)
        monkeypatch.setattr(os, "getppid", lambda: proc.pid)
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _wait(done) -> None:  # noqa: ANN001
    for _ in range(200):
        if done():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


def _pick(base: Path, zone: str) -> None:
    (base / "data" / "timezone").write_text(zone + "\n", encoding="utf-8")


def _events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# ── the crontab ──────────────────────────────────────────────────────────────


def test_only_the_two_zone_lines_are_added_and_replaced() -> None:
    once = crontab_with_zone(CRONTAB, "Asia/Tokyo")
    assert once == "CRON_TZ=Asia/Tokyo\nTZ=Asia/Tokyo\n" + CRONTAB
    assert crontab_with_zone(once, "Europe/Berlin") == "CRON_TZ=Europe/Berlin\nTZ=Europe/Berlin\n" + CRONTAB


# ── both processes follow ────────────────────────────────────────────────────


def test_the_web_process_and_the_scheduler_take_the_zone(
    base: Path, crontab: Path, scheduler: subprocess.Popen[bytes]
) -> None:
    zone = LiveZone(base)
    _pick(base, "Etc/GMT-9")
    assert zone.changed()
    zone.sync()
    assert local_tz() == "Etc/GMT-9"
    ahead = datetime.now() - datetime.now(UTC).replace(tzinfo=None)
    assert round(ahead.total_seconds() / 3600) == 9  # a plain now() follows too
    assert scheduler.wait(timeout=10) == 0
    assert Path(f"{crontab}.read").read_text() == crontab_with_zone(CRONTAB, "Etc/GMT-9")
    assert zone.schedule_follows() and not zone.changed()
    assert [e["event"] for e in _events(base)] == ["timezone_applied", "timezone_schedule_applied"]


def test_the_boot_zone_in_the_file_does_nothing(
    base: Path, monkeypatch: pytest.MonkeyPatch, crontab: Path, scheduler: subprocess.Popen[bytes]
) -> None:
    _pick(base, "UTC")
    LiveZone(base).sync()
    assert crontab.read_text() == CRONTAB and scheduler.poll() is None and _events(base) == []


@pytest.mark.parametrize("text", [None, "", "# none\n", "Not/AZone\n", "Europe\n"])
def test_a_missing_or_bad_file_changes_nothing(base: Path, text: str | None) -> None:
    if text is not None:
        (base / "data" / "timezone").write_text(text, encoding="utf-8")
    zone = LiveZone(base)
    zone.sync()
    assert local_tz() == "UTC" and zone.schedule_follows()


def test_each_version_of_the_file_gets_one_attempt(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    told: list[str] = []
    zone = LiveZone(base)
    monkeypatch.setattr(zone, "_tell_scheduler", told.append)
    for pick in ("Asia/Tokyo", "Europe/Berlin"):
        _pick(base, pick)
        zone.sync()
        zone.sync()
    assert told == ["Asia/Tokyo", "Europe/Berlin"]


# ── the scheduler cannot follow ──────────────────────────────────────────────


def _pending(base: Path, zone: LiveZone) -> str:
    """Pick a zone: the web process takes it, the schedule does not. Returns the logged reason."""
    _pick(base, "Asia/Tokyo")
    zone.sync()
    assert local_tz() == "Asia/Tokyo" and not zone.schedule_follows()
    (event,) = [e for e in _events(base) if e["event"] == "timezone_schedule_pending"]
    assert (event["zone"], event["still"]) == ("Asia/Tokyo", "UTC")
    return event["reason"]


def test_a_parent_that_is_not_supercronic_gets_no_signal(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kills: list[object] = []
    monkeypatch.setattr(live_zone.os, "kill", lambda *a: kills.append(a))
    assert _pending(base, LiveZone(base)) == "no_scheduler"
    assert kills == []


def test_a_crontab_supercronic_refuses_is_never_written_or_signalled(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crontab: Path, scheduler: subprocess.Popen[bytes]
) -> None:
    _program(tmp_path, monkeypatch, "exit 1\n")
    assert _pending(base, LiveZone(base)) == "crontab_refused"
    assert crontab.read_text() == CRONTAB and scheduler.poll() is None


def test_a_crontab_that_cannot_be_written_is_not_signalled(
    base: Path, monkeypatch: pytest.MonkeyPatch, crontab: Path, scheduler: subprocess.Popen[bytes]
) -> None:
    really_open = Path.open

    def _read_only(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> IO[Any]:
        if self == crontab and mode != "r":
            raise PermissionError
        return really_open(self, mode, *args, **kwargs)

    zone = LiveZone(base)
    _pick(base, "Asia/Tokyo")
    monkeypatch.setattr(Path, "open", _read_only)
    zone.sync()
    assert not zone.schedule_follows() and scheduler.poll() is None
    assert _events(base)[-1]["reason"] == "crontab_not_written"
    assert crontab.read_text() == CRONTAB


def test_a_shorter_zone_leaves_nothing_of_the_longer_one(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crontab: Path, scheduler: subprocess.Popen[bytes]
) -> None:
    _program(tmp_path, monkeypatch, "exit 0\n")
    crontab.write_text(crontab_with_zone(CRONTAB, "America/Argentina/Buenos_Aires"), encoding="utf-8")
    zone = LiveZone(base)
    _pick(base, "Asia/Tokyo")
    zone.sync()
    assert scheduler.wait(timeout=10) == 0
    assert crontab.read_text().rstrip("\n") == crontab_with_zone(CRONTAB, "Asia/Tokyo").rstrip("\n")


def test_saving_again_after_a_failure_tries_again(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crontab: Path, scheduler: subprocess.Popen[bytes]
) -> None:
    _program(tmp_path, monkeypatch, "exit 1\n")
    zone = LiveZone(base)
    _pending(base, zone)
    _program(tmp_path, monkeypatch, "exit 0\n")
    (base / "data" / "timezone").unlink()
    _pick(base, "Asia/Tokyo")
    os.utime(base / "data" / "timezone", (1, 1))  # another version of the file, whatever the clock's step
    zone.sync()
    assert zone.schedule_follows() and scheduler.wait(timeout=10) == 0


def test_an_unexpected_error_never_reaches_the_page(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(_zone: str) -> None:
        raise RuntimeError

    zone = LiveZone(base)
    monkeypatch.setattr(zone, "_tell_scheduler", _broken)
    _pick(base, "Asia/Tokyo")
    zone.sync()
    assert _events(base)[-1] == {**_events(base)[-1], "event": "timezone_apply_failed", "error": "RuntimeError"}


# ── every request looks ──────────────────────────────────────────────────────


def test_a_file_changed_by_anything_applies_at_the_next_request(base: Path) -> None:
    init_test_db(base / "pipeline.db")
    (base / "companies").mkdir()
    client = TestClient(create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base))
    _pick(base, "Asia/Tokyo")
    client.get("/healthz")
    assert local_tz() == "UTC"
    client.get("/about/")
    assert local_tz() == "Asia/Tokyo"


def test_a_zone_line_in_the_settings_file_does_not_undo_the_pick(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every scheduled job, and the first notification the web app sends, loads ``data/.env``."""
    env = base / "data" / ".env"
    env.write_text("TZ=America/New_York\nNTFY_TOPIC=example-topic\n", encoding="utf-8")
    monkeypatch.setenv("NTFY_TOPIC", "")
    (base / "data" / "timezone").write_text("Europe/Berlin\n", encoding="utf-8")
    LiveZone(base).sync()

    assert load_env(str(env)) == {"NTFY_TOPIC": "example-topic"}
    assert local_tz() == "Europe/Berlin"

    monkeypatch.delenv("TZ")
    load_env(str(env))
    assert local_tz() == "America/New_York"  # nothing else names a zone
