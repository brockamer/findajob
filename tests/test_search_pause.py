"""findajob.search_pause: the state file, fail-closed reading, and the skip record (#1467)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import audit, search_pause

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _log_path(tmp_path, monkeypatch):
    """Every test here writes events to tmp_path, never the real logs/pipeline.jsonl."""
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))


@pytest.fixture
def events(tmp_path):
    log = tmp_path / "events.jsonl"

    def read() -> list[dict]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    return read


@pytest.fixture
def base(tmp_path) -> Path:
    b = tmp_path / "base"
    (b / "config").mkdir(parents=True)
    return b


def _file(base: Path) -> Path:
    return base / "config" / "search_pause.json"


def test_missing_file_means_not_paused(base, events):
    st = search_pause.state(base)
    assert st == search_pause.PauseState(False, None)
    assert search_pause.is_paused(base) is False
    assert events() == []


def test_pause_writes_a_private_file_and_logs(base, events):
    st = search_pause.pause(base, now=NOW)
    assert st.paused and st.since == NOW
    assert json.loads(_file(base).read_text()) == {"paused_since": NOW.isoformat()}
    assert _file(base).read_text().endswith("\n")
    assert (os.stat(_file(base)).st_mode & 0o777) == 0o600
    assert [e["event"] for e in events()] == ["search_paused"]
    assert events()[0]["paused_since"] == NOW.isoformat()


def test_a_second_pause_keeps_the_first_since(base, events):
    search_pause.pause(base, now=NOW)
    again = search_pause.pause(base, now=NOW + timedelta(hours=3))
    assert again.since == NOW
    assert json.loads(_file(base).read_text())["paused_since"] == NOW.isoformat()
    assert [e["event"] for e in events()] == ["search_paused"]


def test_a_naive_timestamp_reads_as_utc(base):
    _file(base).write_text(json.dumps({"paused_since": "2026-12-01T08:00:00"}))
    st = search_pause.state(base, now=NOW)
    assert st.paused and not st.unreadable
    assert st.since == datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


def test_resume_returns_the_old_since_and_removes_the_file(base, events):
    search_pause.pause(base, now=NOW)
    assert search_pause.resume(base) == search_pause.ResumeResult("resumed", NOW)
    assert not _file(base).exists()
    assert search_pause.is_paused(base) is False
    assert [e["event"] for e in events()] == ["search_paused", "search_resumed"]
    assert events()[-1]["paused_since"] == NOW.isoformat()


def test_resume_when_not_paused_says_so_and_logs_nothing(base, events):
    assert search_pause.resume(base) == search_pause.ResumeResult("not_paused")
    assert events() == []


def _bad_json(p: Path) -> None:
    p.write_text("{not json")


def _a_list(p: Path) -> None:
    p.write_text("[1, 2]")


def _missing_key(p: Path) -> None:
    p.write_text("{}")


def _bad_timestamp(p: Path) -> None:
    p.write_text(json.dumps({"paused_since": "yesterday-ish"}))


def _future(p: Path) -> None:
    p.write_text(json.dumps({"paused_since": (datetime.now(UTC) + timedelta(days=2)).isoformat()}))


def _non_utf8(p: Path) -> None:
    p.write_bytes(b"\xff\xfe\x00bad")


def _a_directory(p: Path) -> None:
    p.mkdir()


def _dangling_symlink(p: Path) -> None:
    p.symlink_to(p.parent / "nowhere.json")


def _fifo(p: Path) -> None:
    os.mkfifo(p)


def _symlink_to_fifo(p: Path) -> None:
    os.mkfifo(p.parent / "pipe")
    p.symlink_to(p.parent / "pipe")


def _symlink_to_directory(p: Path) -> None:
    (p.parent / "adir").mkdir()
    p.symlink_to(p.parent / "adir")


@pytest.mark.parametrize(
    "damage",
    [
        _bad_json,
        _a_list,
        _missing_key,
        _bad_timestamp,
        _future,
        _non_utf8,
        _a_directory,
        _dangling_symlink,
        _fifo,
        _symlink_to_fifo,
        _symlink_to_directory,
    ],
)
def test_an_unreadable_file_counts_as_paused_and_reports_once(base, events, damage):
    damage(_file(base))
    for _ in range(3):
        st = search_pause.state(base)
        assert st == search_pause.PauseState(True, None, unreadable=True)
    assert [e["event"] for e in events()] == ["search_pause_unreadable"]


def test_a_valid_symlinked_file_reads_with_its_date(base):
    real = _file(base).parent / "real.json"
    real.write_text(json.dumps({"paused_since": NOW.isoformat()}))
    _file(base).symlink_to(real)
    assert search_pause.state(base, now=NOW) == search_pause.PauseState(True, NOW)


def test_a_symlink_target_deleted_mid_read_stays_paused(base, events, monkeypatch):
    """The link is still there, so something is there: fail closed (not the resume race)."""
    real = _file(base).parent / "real.json"
    real.write_text(json.dumps({"paused_since": NOW.isoformat()}))
    _file(base).symlink_to(real)
    original = Path.read_text

    def _vanish(self: Path, *a, **kw):
        if self == _file(base):
            real.unlink()
        return original(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _vanish)
    assert search_pause.state(base, now=NOW) == search_pause.PauseState(True, None, unreadable=True)


def test_the_unreadable_event_repeats_after_the_file_changes(base, events):
    _bad_json(_file(base))
    search_pause.state(base)
    _file(base).write_text("{still not json")
    os.utime(_file(base), ns=(1, 1))
    search_pause.state(base)
    assert [e["event"] for e in events()] == ["search_pause_unreadable"] * 2


def test_resume_clears_an_unreadable_file(base, events):
    _bad_json(_file(base))
    assert search_pause.resume(base) == search_pause.ResumeResult("resumed", None)
    assert not _file(base).exists()
    assert search_pause.is_paused(base) is False
    assert events()[-1] == {**events()[-1], "event": "search_resumed", "paused_since": None}


def test_pause_replaces_an_unreadable_file(base):
    _bad_json(_file(base))
    st = search_pause.pause(base, now=NOW)
    assert st.since == NOW and not st.unreadable
    assert search_pause.state(base, now=NOW).since == NOW


def test_exit_if_paused_returns_when_not_paused(base, events):
    search_pause.exit_if_paused("triage", base=base)
    assert events() == []


def test_exit_if_paused_skips_and_closes_the_span(base, events, capsys):
    search_pause.pause(base, now=NOW)
    with pytest.raises(SystemExit) as exc:
        search_pause.exit_if_paused("notify-apply", base=base)
    assert exc.value.code == 0
    assert "notify-apply: skipped, the search is paused" in capsys.readouterr().out
    after = events()[1:]  # after search_paused
    assert [e["event"] for e in after] == ["notify_apply_skipped_paused", "cron_finished"]
    assert after[0]["paused_since"] == NOW.isoformat()
    assert after[1]["cron"] == "notify-apply" and after[1]["status"] == "skipped_paused"


def test_exit_if_paused_with_an_unreadable_file_logs_no_date(base, events):
    _bad_json(_file(base))
    with pytest.raises(SystemExit):
        search_pause.exit_if_paused("triage", base=base)
    skip = [e for e in events() if e["event"] == "triage_skipped_paused"]
    assert skip and skip[0]["paused_since"] is None


@pytest.mark.parametrize("slug", ["watchdog", "detect-rejections", "notify-health", "nonsense"])
def test_exit_if_paused_refuses_a_slug_that_never_pauses(base, slug):
    search_pause.pause(base, now=NOW)
    with pytest.raises(ValueError):
        search_pause.exit_if_paused(slug, base=base)


def test_skip_events_carry_no_error_shaped_keys(base, events):
    """The health check counts an error/exception/failed key, or 'error' in a name, as an error (F10)."""
    search_pause.pause(base, now=NOW)
    for slug in sorted(search_pause.PAUSED_JOBS):
        with pytest.raises(SystemExit):
            search_pause.exit_if_paused(slug, base=base)
    search_pause.resume(base)
    for ev in events():
        assert "error" not in ev["event"]
        assert not {"error", "exception", "failed"} & set(ev)


def test_skip_event_names():
    assert search_pause.skip_event("notify-apply") == "notify_apply_skipped_paused"
    assert {search_pause.skip_event(s) for s in search_pause.PAUSED_JOBS} == {
        "triage_skipped_paused",
        "discover_skipped_paused",
        "notify_apply_skipped_paused",
        "notify_stats_skipped_paused",
        "notify_feedback_skipped_paused",
    }


def test_the_default_base_is_isolated_from_the_real_config(tmp_path):
    """No base given: conftest points the pause at tmp_path, never the real BASE."""
    assert search_pause._pause_path(None).is_relative_to(tmp_path)


def test_the_unreadable_event_carries_no_error_shaped_key(base, events):
    """The health check counts an error/exception/failed key or 'error' in a name as an error."""
    _bad_json(_file(base))
    search_pause.state(base)
    ev = events()[0]
    assert ev["event"] == "search_pause_unreadable" and ev["reason"] == "JSONDecodeError"
    assert "error" not in ev["event"]
    assert not {"error", "exception", "failed"} & set(ev)


def test_a_resume_that_races_the_read_is_not_paused(base, events, monkeypatch):
    search_pause.pause(base, now=NOW)
    real = Path.read_text

    def racing(self, *a, **k):
        if self.name == "search_pause.json":
            self.unlink()
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", racing)
    assert search_pause.state(base, now=NOW) == search_pause.PauseState(False, None)
    assert [e["event"] for e in events()] == ["search_paused"]


def test_state_never_raises_when_the_log_is_unwritable(base, tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, so the logs dir cannot be made")
    monkeypatch.setattr(audit, "LOG_PATH", str(blocker / "logs" / "pipeline.jsonl"))
    _bad_json(_file(base))
    assert search_pause.state(base) == search_pause.PauseState(True, None, unreadable=True)
    # not remembered as reported, so it is retried once the log works
    assert search_pause._reported == set()


def test_resume_that_cannot_remove_the_path_does_not_raise(base, events):
    d = _file(base)
    d.mkdir()
    (d / "inner").write_text("x")
    assert search_pause.resume(base) == search_pause.ResumeResult("failed")
    assert d.is_dir()
    assert search_pause.is_paused(base) is True
    failed = [e for e in events() if e["event"] == "search_pause_resume_failed"]
    assert len(failed) == 1 and "reason" in failed[0]
    assert not {"error", "exception", "failed"} & set(failed[0])
    assert not any(e["event"] == "search_resumed" for e in events())


def test_resume_does_not_raise_when_the_log_write_fails(base, events, monkeypatch):
    _file(base).write_text(json.dumps({"paused_since": "2026-12-01T00:00:00+00:00"}))

    def _boom(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(search_pause, "log_event", _boom)
    assert search_pause.resume(base).outcome == "resumed"
    assert search_pause.is_paused(base) is False
