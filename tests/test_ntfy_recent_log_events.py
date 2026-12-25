"""recent_log_events reads the rotated logs as well as the live one (#1541, #1545).

A size rotation between the pipeline run and the next health check leaves
the run's events only in ``pipeline.jsonl.1.gz`` (or, briefly during the
rotation, ``pipeline.jsonl.1``). The health check must still see them, and
its 7-day baseline can reach into ``.2.gz`` and older. ``audit.read_events``
does the reading, also for ``board_health.events_since``.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import audit
from findajob.notifications import ntfy


def _ts(hours_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()


def _lines(events: list[dict]) -> str:
    return "".join(json.dumps(e) + "\n" for e in events)


@pytest.fixture
def log_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "pipeline.jsonl"
    monkeypatch.setattr(ntfy, "LOG_PATH", str(path))
    return path


def _write_gz(path: Path, events: list[dict], number: int = 1) -> None:
    with gzip.open(f"{path}.{number}.gz", "wt") as f:
        f.write(_lines(events))


def test_completion_only_in_rotated_gz_is_returned(log_path: Path) -> None:
    _write_gz(log_path, [{"ts": _ts(6), "event": "pipeline_complete"}])
    log_path.write_text(_lines([{"ts": _ts(1), "event": "jobs_fetched"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert "pipeline_complete" in names
    assert "jobs_fetched" in names


def test_completion_only_in_rotated_gz_with_no_live_file(log_path: Path) -> None:
    _write_gz(log_path, [{"ts": _ts(6), "event": "pipeline_complete"}])

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["pipeline_complete"]


def test_plain_dot_1_mid_rotation_is_read(log_path: Path) -> None:
    # audit._rotate renames the live file to .1 before it gzips it.
    Path(f"{log_path}.1").write_text(_lines([{"ts": _ts(6), "event": "pipeline_complete"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["pipeline_complete"]


def test_rotated_errors_inside_window_counted_outside_dropped(log_path: Path) -> None:
    _write_gz(
        log_path,
        [
            {"ts": _ts(40), "event": "old_error", "level": "error"},
            {"ts": _ts(10), "event": "new_error", "level": "error"},
        ],
    )
    log_path.write_text(_lines([{"ts": _ts(1), "event": "live_error", "level": "error"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert sorted(names) == ["live_error", "new_error"]
    assert "old_error" not in names


def test_events_returned_oldest_first(log_path: Path) -> None:
    _write_gz(log_path, [{"ts": _ts(10), "event": "rotated"}])
    log_path.write_text(_lines([{"ts": _ts(1), "event": "live"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["rotated", "live"]


def test_no_rotated_file_reads_live_only(log_path: Path) -> None:
    log_path.write_text(_lines([{"ts": _ts(1), "event": "live"}, {"ts": _ts(30), "event": "stale"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["live"]


def test_damaged_gz_does_not_hide_live_events(log_path: Path) -> None:
    Path(f"{log_path}.1.gz").write_bytes(b"not gzip at all")
    log_path.write_text(_lines([{"ts": _ts(1), "event": "live"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["live"]


def test_truncated_gz_keeps_events_read_before_the_cut(log_path: Path) -> None:
    good = gzip.compress(_lines([{"ts": _ts(5), "event": "rotated"}] * 50).encode())
    Path(f"{log_path}.1.gz").write_bytes(good[: len(good) - 8])  # drop the gzip trailer
    log_path.write_text(_lines([{"ts": _ts(1), "event": "live"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert "live" in names
    assert "rotated" in names


def test_corrupt_gz_body_does_not_hide_live_events(log_path: Path) -> None:
    # A valid header over damaged deflate data raises zlib.error, not OSError.
    body = bytearray(gzip.compress(_lines([{"ts": _ts(5), "event": "rotated", "n": i} for i in range(500)]).encode()))
    for i in range(10, 41):
        body[i] ^= 0xFF
    Path(f"{log_path}.1.gz").write_bytes(bytes(body))
    log_path.write_text(_lines([{"ts": _ts(1), "event": "live"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert "live" in names


def test_no_files_at_all(log_path: Path) -> None:
    assert ntfy.recent_log_events(hours=25) == []


def test_mid_rotation_both_files_present_reads_plain_once(log_path: Path) -> None:
    # Mid-rotation, .1 is complete and .1.gz may be half-written: read .1 only.
    Path(f"{log_path}.1").write_text(_lines([{"ts": _ts(6), "event": "pipeline_complete"}]))
    _write_gz(log_path, [{"ts": _ts(6), "event": "half_written_copy"}])

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["pipeline_complete"]


def test_non_object_json_line_is_skipped(log_path: Path) -> None:
    log_path.write_text('[1, 2]\n"text"\n' + _lines([{"ts": _ts(1), "event": "live"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["live"]


def test_health_check_no_false_warning_when_completion_only_rotated(
    log_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance (#1541): the real health check, reading the real log files."""
    import sqlite3

    from findajob.notifications import health_check

    _write_gz(log_path, [{"ts": _ts(6), "event": "pipeline_complete"}])
    log_path.write_text(_lines([{"ts": _ts(1), "event": "jobs_fetched"}]))

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    (tmp_path / "companies").mkdir()
    sent: list[str] = []
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))

    health_check.cmd_health_check()

    assert not any("pipeline_complete not seen" in body for body in sent)


def test_non_string_ts_is_skipped_and_live_still_read(log_path: Path) -> None:
    _write_gz(log_path, [{"ts": None, "event": "null_ts"}, {"ts": 123, "event": "int_ts"}])
    log_path.write_text(_lines([{"ts": _ts(1), "event": "live"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["live"]


def test_rotation_during_the_read_rereads(log_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A rotation between reading .1.gz and the live file must not hide the run."""
    _write_gz(log_path, [{"ts": _ts(30), "event": "older_rotated"}])
    log_path.write_text(_lines([{"ts": _ts(6), "event": "pipeline_complete"}]))

    real_keep = audit._keep_since
    calls = {"n": 0}

    def rotate_after_first(lines, since, events):
        reached = real_keep(lines, since, events)
        calls["n"] += 1
        if calls["n"] == 1:
            audit._rotate(str(log_path))  # the real rotator: live -> .1.gz
            log_path.write_text(_lines([{"ts": _ts(0), "event": "after_rotation"}]))
        return reached

    monkeypatch.setattr(audit, "_keep_since", rotate_after_first)

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["pipeline_complete", "after_rotation"]


# ── older rotated files (#1545) ──────────────────────────────────────────


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names of the rotated files a read opens, in order."""
    names: list[str] = []
    real_open = gzip.open

    def recording(name, *args, **kwargs):
        names.append(str(name).rsplit("jsonl", 1)[1])
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(audit.gzip, "open", recording)
    return names


def _three_files(path: Path) -> None:
    """Live: today. ``.1.gz``: days 2 to 4. ``.2.gz``: days 5 to 9. ``.3.gz``: day 12."""
    path.write_text(_lines([{"ts": _ts(30), "event": "live_old"}, {"ts": _ts(1), "event": "live"}]))
    _write_gz(path, [{"ts": _ts(24 * d), "event": f"day{d}"} for d in (4, 3, 2)], 1)
    _write_gz(path, [{"ts": _ts(24 * d), "event": f"day{d}"} for d in (9, 6, 5)], 2)
    _write_gz(path, [{"ts": _ts(24 * 12), "event": "day12"}], 3)


def test_a_week_reaches_into_the_second_rotated_file_and_no_further(log_path: Path, opened: list[str]) -> None:
    _three_files(log_path)
    opened.clear()

    names = [e["event"] for e in ntfy.recent_log_events(hours=24 * 7)]

    assert names == ["day6", "day5", "day4", "day3", "day2", "live_old", "live"]
    assert opened == [".1.gz", ".2.gz"]


def test_a_day_opens_no_rotated_file_when_the_live_one_reaches_back(log_path: Path, opened: list[str]) -> None:
    _three_files(log_path)
    opened.clear()

    assert [e["event"] for e in ntfy.recent_log_events(hours=25)] == ["live"]
    assert opened == []


def test_a_missing_or_damaged_file_does_not_end_the_search(log_path: Path) -> None:
    log_path.write_text(_lines([{"ts": _ts(1), "event": "live"}]))
    Path(f"{log_path}.2.gz").write_bytes(b"not gzip at all")
    _write_gz(log_path, [{"ts": _ts(24 * 8), "event": "too_old"}, {"ts": _ts(24 * 5), "event": "day5"}], 3)

    assert [e["event"] for e in ntfy.recent_log_events(hours=24 * 7)] == ["day5", "live"]


def test_all_six_rotated_files_are_within_reach(log_path: Path) -> None:
    for number in range(1, audit._BACKUP_COUNT + 1):
        _write_gz(log_path, [{"ts": _ts(24 * number), "event": f"file{number}"}], number)

    names = [e["event"] for e in ntfy.recent_log_events(hours=24 * 7)]

    assert names == ["file6", "file5", "file4", "file3", "file2", "file1"]


def test_moving_any_rotated_file_changes_the_rotation_mark(log_path: Path) -> None:
    """``_rotate`` moves the oldest files first, so a read during those moves must be repeated too."""
    for number in (1, 2, 3):
        _write_gz(log_path, [{"ts": _ts(24 * number), "event": f"file{number}"}], number)
    before = audit._rotation_mark(str(log_path))
    assert audit._rotation_mark(str(log_path)) == before
    Path(f"{log_path}.3.gz").replace(f"{log_path}.4.gz")
    assert audit._rotation_mark(str(log_path)) != before


def test_only_the_events_inside_the_window_are_kept(log_path: Path) -> None:
    """The reader drops an older event as it reads its line, so it never holds a whole file."""
    held: list[dict] = []
    lines = _lines([{"ts": _ts(40), "event": "old"}, {"ts": _ts(2), "event": "new"}]).splitlines()
    sizes = []

    def watched():
        for line in lines:
            yield line
            sizes.append(len(held))

    assert audit._keep_since(watched(), _ts(25), held) is True
    assert sizes == [0, 1]
