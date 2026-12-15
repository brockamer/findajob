"""recent_log_events reads the newest rotated log as well as the live one (#1541).

A size rotation between the pipeline run and the next health check leaves
the run's events only in ``pipeline.jsonl.1.gz`` (or, briefly during the
rotation, ``pipeline.jsonl.1``). The health check must still see them.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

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


def _write_gz(path: Path, events: list[dict]) -> None:
    with gzip.open(f"{path}.1.gz", "wt") as f:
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


def test_no_files_at_all(log_path: Path) -> None:
    assert ntfy.recent_log_events(hours=25) == []


def test_mid_rotation_both_files_present_reads_plain_once(log_path: Path) -> None:
    # Mid-rotation, .1 is complete and .1.gz may be half-written: read .1 only.
    events = [{"ts": _ts(6), "event": "pipeline_complete"}]
    Path(f"{log_path}.1").write_text(_lines(events))
    _write_gz(log_path, events)

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["pipeline_complete"]


def test_non_object_json_line_is_skipped(log_path: Path) -> None:
    log_path.write_text('[1, 2]\n"text"\n' + _lines([{"ts": _ts(1), "event": "live"}]))

    names = [e["event"] for e in ntfy.recent_log_events(hours=25)]

    assert names == ["live"]
