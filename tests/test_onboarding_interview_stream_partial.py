"""#1127: the turn-stream keepalive and the partial save of completed FILE blocks.

These tests drive ``_stream_turn`` directly with a stubbed ``complete_stream``
so they can stop the stream at a chosen point: close the generator the way
Starlette does on a dropped connection, flip the disconnect flag, or let the
fake stall to exercise the keepalive timer.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from findajob.llm.openrouter import StreamCaptured, StreamFinish, StreamUsage
from findajob.web.routes import onboarding_interview as oi

_KEEPALIVE = b": keepalive\n\n"


def _block(name: str, body: str) -> str:
    return f"<<<FILE: {name}>>>\n{body}\n<<<END FILE: {name}>>>"


_PROFILE = _block("profile.md", "profile body")
_RESUME = _block("master_resume.md", "resume body")
_COMPANIES = _block("target_companies.md", "companies body")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(path)
    try:
        from findajob.db.migrate import apply_pending

        apply_pending(conn)
    finally:
        conn.close()
    return path


@pytest.fixture
def session_id(db_path: Path) -> str:
    from findajob.onboarding.session_store import create_session

    conn = sqlite3.connect(db_path)
    try:
        return create_session(conn)
    finally:
        conn.close()


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    recorded: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(oi, "log_event", lambda event_type, **kw: recorded.append((event_type, kw)))
    monkeypatch.setattr(oi, "_keys_collected_for", lambda: ({}, ""))
    return recorded


def _usage(cost: float = 0.02) -> StreamUsage:
    return StreamUsage(prompt_tokens=100, completion_tokens=900, cached_tokens=0, cost_usd=cost)


def _captured(name: str, text: str) -> StreamCaptured:
    return StreamCaptured(type="captured", name=name, text=text, generation_id="gen-1127")


def _session(db_path: Path, session_id: str):
    from findajob.onboarding.session_store import get_session

    conn = sqlite3.connect(db_path)
    try:
        sess = get_session(conn, session_id)
    finally:
        conn.close()
    assert sess is not None
    return sess


def _cost_rows(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM cost_log").fetchone()[0])
    finally:
        conn.close()


def _turn(db_path: Path, session_id: str, *, history: list[dict] | None = None, **kw: Any) -> Iterator[bytes]:
    sess = _session(db_path, session_id)
    return oi._stream_turn(
        db_path=db_path,
        session_id=session_id,
        chat_key="sk-or-v1-test",
        message=kw.pop("message", "Yes, emit the files."),
        sess_history=list(sess.history) if history is None else history,
        sess_captured=dict(sess.captured_blocks),
        **kw,
    )


def _two_blocks_then_stall(release: threading.Event):
    """Fake complete_stream: two completed blocks, then waits like a long third block."""

    def _fake(**kwargs: Any):
        yield _captured("profile.md", _PROFILE)
        yield _captured("master_resume.md", _PROFILE + "\n" + _RESUME)
        cancelled = kwargs["is_cancelled"]
        while not cancelled() and not release.is_set():
            time.sleep(0.01)

    return _fake


# ── Keepalive ─────────────────────────────────────────────────────────────────


def test_keepalive_default_is_within_twenty_seconds() -> None:
    assert 0 < oi._KEEPALIVE_S <= 20


def test_keepalive_fills_every_gap_in_a_slow_stream(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream that is silent for many intervals still yields a frame at least every interval."""
    interval = 0.25

    def _slow(**_kw: Any):
        time.sleep(interval * 6)  # slow connect, nothing yielded
        yield _captured("profile.md", _PROFILE)
        time.sleep(interval * 6)  # long block
        yield StreamFinish(
            type="finish",
            text=_PROFILE,
            finish_reason="stop",
            usage=_usage(),
            generation_id="g",
            model="openrouter:test/interviewer",
        )

    monkeypatch.setattr(oi, "complete_stream", _slow)

    stamps: list[float] = []
    frames: list[bytes] = []
    start = time.monotonic()
    for frame in _turn(db_path, session_id, keepalive_s=interval):
        stamps.append(time.monotonic())
        frames.append(frame)

    # Time only the gaps that end in a keepalive: they measure the timer alone.
    # A gap that ends in a captured or finish frame also holds that frame's
    # database writes, which a loaded CI box can slow past any timing margin.
    gaps = [b - a for a, b in zip([start, *stamps], stamps, strict=False)]
    timer_gaps = [g for g, f in zip(gaps, frames, strict=True) if f == _KEEPALIVE]
    assert frames[0] == _KEEPALIVE
    assert max(timer_gaps) < interval * 3, timer_gaps
    # Each 6-interval stall is filled with keepalives, not left silent.
    captured_at = next(i for i, f in enumerate(frames) if f.startswith(b"event: captured"))
    assert frames[1:captured_at].count(_KEEPALIVE) >= 4, frames
    assert frames[captured_at + 1 : -1].count(_KEEPALIVE) >= 4, frames
    assert frames[-1].startswith(b"event: finish")
    # The keepalive is a comment frame: no event: or data: line a client would dispatch.
    assert b"data:" not in _KEEPALIVE and b"event:" not in _KEEPALIVE


# ── Partial save on a dropped connection ──────────────────────────────────────


def test_closed_generator_keeps_completed_blocks(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starlette stops iterating at a yield on a dropped connection: blocks already captured stay saved."""
    release = threading.Event()
    monkeypatch.setattr(oi, "complete_stream", _two_blocks_then_stall(release))

    gen = _turn(db_path, session_id, keepalive_s=0.02)
    seen = 0
    for frame in gen:
        if frame.startswith(b"event: captured"):
            seen += 1
            if seen == 2:
                break
    # Write-ahead: the saved-files state is in place before the generator is closed.
    pending = _session(db_path, session_id).error_state
    assert pending and "2 files" in pending
    gen.close()
    release.set()

    sess = _session(db_path, session_id)
    assert set(sess.captured_blocks) == {"profile.md", "master_resume.md"}
    assert "target_companies.md" not in sess.captured_blocks
    assert [t["role"] for t in sess.history] == ["user", "assistant"]
    assert sess.history[1]["content"].endswith("<<<END FILE: master_resume.md>>>")
    assert sess.error_state and "2 files" in sess.error_state

    cancelled = [kw for name, kw in events if name == "stream_cancelled"]
    assert len(cancelled) == 1
    assert cancelled[0]["saved_blocks"] == 2
    assert cancelled[0]["generation_id"] == "gen-1127"


def test_disconnect_flag_keeps_completed_blocks(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The #743 flag path: the producer stops, the loop ends, and the saved blocks remain."""
    release = threading.Event()
    monkeypatch.setattr(oi, "complete_stream", _two_blocks_then_stall(release))
    disconnected = threading.Event()

    seen = 0
    for frame in _turn(db_path, session_id, keepalive_s=0.02, is_cancelled=disconnected.is_set):
        if frame.startswith(b"event: captured"):
            seen += 1
            if seen == 2:
                disconnected.set()

    sess = _session(db_path, session_id)
    assert set(sess.captured_blocks) == {"profile.md", "master_resume.md"}
    assert len(sess.history) == 2
    assert any(name == "stream_cancelled" for name, _ in events)


def test_next_turn_sees_the_partial_emission(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a drop, the next turn's history carries the saved blocks, and its finish adds only new ones."""
    release = threading.Event()
    monkeypatch.setattr(oi, "complete_stream", _two_blocks_then_stall(release))
    gen = _turn(db_path, session_id, keepalive_s=0.02)
    for frame in gen:
        if frame.startswith(b"event: captured") and b"master_resume" in frame:
            break
    gen.close()
    release.set()

    seen_history: list[list[dict]] = []

    def _continue(**kwargs: Any):
        seen_history.append(kwargs["history"])
        yield _captured("target_companies.md", _COMPANIES)
        yield StreamFinish(
            type="finish",
            text=_COMPANIES,
            finish_reason="stop",
            usage=_usage(),
            generation_id="g2",
            model="openrouter:test/interviewer",
        )

    monkeypatch.setattr(oi, "complete_stream", _continue)
    list(_turn(db_path, session_id, message="continue", keepalive_s=0.02))

    assert "<<<END FILE: master_resume.md>>>" in seen_history[0][-1]["content"]
    sess = _session(db_path, session_id)
    assert set(sess.captured_blocks) == {"profile.md", "master_resume.md", "target_companies.md"}
    assert [t["content"] for t in sess.history if t["role"] == "user"] == ["Yes, emit the files.", "continue"]
    assert sess.error_state is None


def test_finish_replaces_the_partial_turn_without_a_second_copy(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = _PROFILE + "\n" + _RESUME + "\n\nAll set."

    def _fake(**_kw: Any):
        yield _captured("profile.md", _PROFILE)
        yield _captured("master_resume.md", _PROFILE + "\n" + _RESUME)
        yield StreamFinish(
            type="finish",
            text=full,
            finish_reason="stop",
            usage=_usage(),
            generation_id="g",
            model="openrouter:test/interviewer",
        )

    monkeypatch.setattr(oi, "complete_stream", _fake)
    list(_turn(db_path, session_id, keepalive_s=0.02))

    sess = _session(db_path, session_id)
    assert sess.history == [
        {"role": "user", "content": "Yes, emit the files."},
        {"role": "assistant", "content": full},
    ]
    assert sess.error_state is None
    assert _cost_rows(db_path) == 1


def test_length_finish_records_cost_and_keeps_blocks(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake(**_kw: Any):
        yield _captured("profile.md", _PROFILE)
        yield StreamFinish(
            type="finish",
            text=_PROFILE + "\n<<<FILE: master_resume.md>>>\ncut",
            finish_reason="length",
            usage=_usage(0.25),
            generation_id="g",
            model="openrouter:test/interviewer",
        )

    monkeypatch.setattr(oi, "complete_stream", _fake)
    frames = list(_turn(db_path, session_id, keepalive_s=0.02))

    assert any(f.startswith(b"event: error") for f in frames)
    sess = _session(db_path, session_id)
    assert set(sess.captured_blocks) == {"profile.md"}
    assert "master_resume.md" not in sess.captured_blocks
    # The unclosed block is not saved as part of the turn.
    assert "cut" not in sess.history[1]["content"]
    assert sess.cumulative_cost_usd == pytest.approx(0.25)
    assert _cost_rows(db_path) == 1
    assert sess.error_state and "1 file " in sess.error_state


def test_drop_before_any_block_saves_nothing(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#743 contract kept: no completed block means no turn, no error state."""
    release = threading.Event()

    def _fake(**kwargs: Any):
        while not kwargs["is_cancelled"]() and not release.is_set():
            time.sleep(0.01)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(oi, "complete_stream", _fake)
    gen = _turn(db_path, session_id, keepalive_s=0.02)
    next(gen)
    next(gen)
    gen.close()
    release.set()

    sess = _session(db_path, session_id)
    assert sess.history == []
    assert sess.captured_blocks == {}
    assert sess.error_state is None
    assert [kw["saved_blocks"] for name, kw in events if name == "stream_cancelled"] == [0]


# ── Review follow-ups ─────────────────────────────────────────────────────────


def test_resume_on_another_thread_keeps_saving(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starlette resumes the generator on threadpool workers: a hop between next() calls must not break the save."""

    def _fake(**_kw: Any):
        yield _captured("profile.md", _PROFILE)
        yield StreamFinish(
            type="finish",
            text=_PROFILE,
            finish_reason="stop",
            usage=_usage(),
            generation_id="g",
            model="openrouter:test/interviewer",
        )

    monkeypatch.setattr(oi, "complete_stream", _fake)
    gen = _turn(db_path, session_id, keepalive_s=5)
    assert next(gen) == _KEEPALIVE  # opens the connection on this thread

    frames: list[bytes] = []
    errors: list[BaseException] = []

    def _drain() -> None:
        try:
            frames.extend(gen)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    worker = threading.Thread(target=_drain)
    worker.start()
    worker.join(timeout=10)

    assert errors == []
    assert not any(name == "partial_save_failed" for name, _ in events)
    assert frames[0].startswith(b"event: captured")
    assert frames[-1].startswith(b"event: finish")
    assert set(_session(db_path, session_id).captured_blocks) == {"profile.md"}


def test_failed_partial_save_does_not_end_the_stream(
    db_path: Path, session_id: str, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake(**_kw: Any):
        yield _captured("profile.md", _PROFILE)
        yield StreamFinish(
            type="finish",
            text=_PROFILE,
            finish_reason="stop",
            usage=_usage(),
            generation_id="g",
            model="openrouter:test/interviewer",
        )

    def _boom(*_a: Any, **_kw: Any):
        raise sqlite3.OperationalError("database is locked")

    real_upsert = oi.upsert_turn_pair
    calls = {"n": 0}

    def _flaky(*a: Any, **kw: Any):
        calls["n"] += 1
        if calls["n"] == 1:
            _boom()
        return real_upsert(*a, **kw)

    monkeypatch.setattr(oi, "complete_stream", _fake)
    monkeypatch.setattr(oi, "upsert_turn_pair", _flaky)
    frames = list(_turn(db_path, session_id, keepalive_s=5))

    assert frames[-1].startswith(b"event: finish")
    assert any(name == "partial_save_failed" for name, _ in events)
    sess = _session(db_path, session_id)
    assert set(sess.captured_blocks) == {"profile.md"}
    assert len(sess.history) == 2


def test_upsert_appends_when_stored_text_is_not_a_prefix(db_path: Path, session_id: str) -> None:
    """Two streams with the same message at the same position must not overwrite each other."""
    from findajob.onboarding.session_store import upsert_turn_pair

    conn = sqlite3.connect(db_path)
    try:
        _, first = upsert_turn_pair(conn, session_id, base_len=0, user_content="go", assistant_content="A-part")
        _, again = upsert_turn_pair(conn, session_id, base_len=0, user_content="go", assistant_content="A-part more")
        _, other = upsert_turn_pair(conn, session_id, base_len=0, user_content="go", assistant_content="B-part")
    finally:
        conn.close()

    assert (first, again, other) == (0, 0, 2)
    history = _session(db_path, session_id).history
    assert [t["content"] for t in history] == ["go", "A-part more", "go", "B-part"]
