"""#1512: the cache of one tidied copy per posting text, and the call that fills it."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from findajob import posting_format, posting_tidy
from findajob.llm.openrouter import (
    CompletionResult,
    FreeModelsPaused,
    LLMSpendCeilingExceeded,
    OpenRouterError,
)
from tests.conftest import init_test_db
from tests.test_posting_fixtures import read

RAW = "About the role\n\nWe plan the weekly stock levels for four warehouses.\n"
MD = "## About the role\n\nWe plan the weekly stock levels for four warehouses.\n"


@pytest.fixture
def conn(tmp_path: Path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(str(db))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _job(conn: sqlite3.Connection, raw: str = RAW, *, job_id: str = "j1", synthetic: int = 0) -> str:
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, title, company, location, source, url, stage, raw_jd_text, synthetic)"
        " VALUES (?, ?, 'T', 'C', 'L', 's', '', 'scored', ?, ?)",
        (job_id, f"fp-{job_id}", raw, synthetic),
    )
    conn.commit()
    return job_id


def _row(conn: sqlite3.Connection, job_id: str = "j1") -> sqlite3.Row:
    return conn.execute(
        "SELECT raw_jd_text, jd_clean_md, jd_clean_key, synthetic FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()


# --------------------------------------------------------------------------- B6: the cache


def test_cache_key_names_the_version_and_the_stripped_text() -> None:
    key = posting_format.cache_key(RAW)
    assert key.startswith(f"{posting_format.FORMAT_VERSION}:")
    assert key == posting_format.cache_key("\n  " + RAW + "  \n")
    assert key != posting_format.cache_key(RAW + "More.")
    assert posting_format.cache_key(None) == posting_format.cache_key("")


def test_a_second_claim_for_the_same_key_fails(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    assert posting_tidy.claim(conn, "j1", key) is True
    assert posting_tidy.claim(conn, "j1", key) is False


def test_claim_is_committed_before_the_call(conn: sqlite3.Connection, tmp_path: Path) -> None:
    _job(conn)
    assert posting_tidy.claim(conn, "j1", posting_format.cache_key(RAW))
    other = sqlite3.connect(str(tmp_path / "pipeline.db"))
    try:
        assert other.execute("SELECT jd_clean_key FROM jobs WHERE id = 'j1'").fetchone()[0] == (
            posting_format.cache_key(RAW)
        )
    finally:
        other.close()


def test_store_then_cached_md_returns_the_copy(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    assert posting_tidy.claim(conn, "j1", key)
    assert posting_tidy.cached_md(_row(conn)) is None  # claimed, nothing stored yet
    assert posting_tidy.store(conn, "j1", key, MD) is True
    assert posting_tidy.cached_md(_row(conn)) == MD


def test_a_changed_posting_misses_the_cache_and_can_be_claimed_again(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    posting_tidy.claim(conn, "j1", key)
    posting_tidy.store(conn, "j1", key, MD)
    conn.execute("UPDATE jobs SET raw_jd_text = ? WHERE id = 'j1'", (RAW + "A new paragraph.\n",))
    conn.commit()
    row = _row(conn)
    assert posting_tidy.cached_md(row) is None
    assert posting_tidy.has_attempt(row) is False
    new_key = posting_format.cache_key(row["raw_jd_text"])
    assert posting_tidy.claim(conn, "j1", new_key) is True


def test_a_new_format_version_invalidates(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    posting_tidy.claim(conn, "j1", key)
    posting_tidy.store(conn, "j1", key, MD)
    assert posting_tidy.cached_md(_row(conn)) == MD
    monkeypatch.setattr(posting_format, "FORMAT_VERSION", posting_format.FORMAT_VERSION + 1)
    assert posting_tidy.cached_md(_row(conn)) is None
    assert posting_tidy.has_attempt(_row(conn)) is False
    assert posting_tidy.claim(conn, "j1", posting_format.cache_key(RAW)) is True


def test_has_attempt_is_true_for_a_claim_with_no_copy(conn: sqlite3.Connection) -> None:
    _job(conn)
    assert posting_tidy.has_attempt(_row(conn)) is False
    posting_tidy.claim(conn, "j1", posting_format.cache_key(RAW))
    assert posting_tidy.has_attempt(_row(conn)) is True


def test_release_frees_only_an_unfinished_claim_with_the_same_key(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    posting_tidy.claim(conn, "j1", key)
    assert posting_tidy.release(conn, "j1", "1:someotherkey") is False
    assert _row(conn)["jd_clean_key"] == key
    assert posting_tidy.release(conn, "j1", key) is True
    assert _row(conn)["jd_clean_key"] is None
    assert posting_tidy.claim(conn, "j1", key) is True


def test_release_never_frees_a_finished_copy(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    posting_tidy.claim(conn, "j1", key)
    posting_tidy.store(conn, "j1", key, MD)
    assert posting_tidy.release(conn, "j1", key) is False
    assert posting_tidy.cached_md(_row(conn)) == MD


def test_store_writes_only_while_the_key_is_still_ours(conn: sqlite3.Connection) -> None:
    _job(conn)
    key = posting_format.cache_key(RAW)
    assert posting_tidy.store(conn, "j1", key, MD) is False  # never claimed
    posting_tidy.claim(conn, "j1", key)
    assert posting_tidy.store(conn, "j1", "1:someotherkey", MD) is False
    assert _row(conn)["jd_clean_md"] is None
    assert posting_tidy.store(conn, "j1", key, MD) is True


# --------------------------------------------------------------------------- B8: the call

_ROLE_SRC = Path(__file__).parent.parent / "config" / "roles" / "posting_formatter.md"
_MODEL = "openrouter:deepseek/deepseek-v3.2"
_POSTING = read("fetched_page", ".txt")
_GOOD_MD = read("fetched_page", ".tidy.md")
# Words that appear in no fixture, so the output can be told from any source text.
_SECRET_WORD = "zyxwvq"


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tmp BASE with the shipped role file, an API key set, and free mode off."""
    import findajob.paths

    cfg = tmp_path / "base" / "config"
    (cfg / "roles").mkdir(parents=True)
    shutil.copy(_ROLE_SRC, cfg / "roles" / "posting_formatter.md")
    monkeypatch.setattr(findajob.paths, "BASE", tmp_path / "base")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    return tmp_path / "base"


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    monkeypatch.setattr(posting_tidy, "log_event", lambda name, **kw: out.append((name, kw)))
    return out


def _result(text: str, *, finish: str | None = "stop", cost: float = 0.0012, model: str = _MODEL) -> CompletionResult:
    return CompletionResult(
        text=text,
        prompt_tokens=900,
        completion_tokens=400,
        cached_tokens=0,
        cost_usd=cost,
        generation_id="gen-1",
        model=model,
        finish_reason=finish,
    )


class _Fake:
    """A stand-in for ``posting_tidy.complete`` that records every request and never touches the network."""

    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.calls: list[dict] = []

    def __call__(self, role: str, prompt: str, **kw: object) -> CompletionResult:
        self.calls.append({"role": role, "prompt": prompt, **kw})
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        assert isinstance(self.outcome, CompletionResult)
        return self.outcome


def _fake(monkeypatch: pytest.MonkeyPatch, outcome: object) -> _Fake:
    fake = _Fake(outcome)
    monkeypatch.setattr(posting_tidy, "complete", fake)
    return fake


def _cost_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM cost_log ORDER BY id").fetchall()


def test_success_stores_the_markdown_and_writes_exactly_one_cost_row(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    _job(conn, _POSTING)
    fake = _fake(monkeypatch, _result(_GOOD_MD, cost=0.0021))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert out.status == "tidied"
    assert out.md == _GOOD_MD.strip()
    assert posting_tidy.cached_md(_row(conn)) == _GOOD_MD.strip()
    [call] = fake.calls
    assert call["role"] == "posting_formatter"
    assert call["timeout_s"] == 60
    assert call["prompt"] == posting_tidy.build_prompt(posting_format.source_text(_POSTING))
    [cost] = _cost_rows(conn)
    assert (cost["job_id"], cost["operation"], cost["model"]) == ("j1", "posting_formatter", _MODEL)
    assert cost["cost_usd"] == 0.0021
    assert (cost["input_tokens"], cost["output_tokens"], cost["success"]) == (900, 400, 1)
    assert [n for n, _ in events] == ["posting_tidy_done"]


def test_a_cached_copy_makes_no_call(conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _job(conn, _POSTING)
    fake = _fake(monkeypatch, _result(_GOOD_MD))
    posting_tidy.tidy_posting(conn, "j1")
    again = posting_tidy.tidy_posting(conn, "j1")
    assert again.status == "cached"
    assert again.md == _GOOD_MD.strip()
    assert len(fake.calls) == 1
    assert len(_cost_rows(conn)) == 1


def test_the_logged_model_is_the_one_the_transport_reports(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job(conn, _POSTING)
    _fake(monkeypatch, _result(_GOOD_MD, model="openrouter:vendor/other-model"))
    posting_tidy.tidy_posting(conn, "j1")
    assert _cost_rows(conn)[0]["model"] == "openrouter:vendor/other-model"


def test_a_length_cutoff_is_a_rejection_that_keeps_the_claim_and_logs_the_cost(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    _job(conn, _POSTING)
    fake = _fake(monkeypatch, _result(_GOOD_MD, finish="length"))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("rejected", "truncated")
    assert posting_tidy.cached_md(_row(conn)) is None
    assert posting_tidy.has_attempt(_row(conn)) is True
    assert len(_cost_rows(conn)) == 1
    assert posting_tidy.tidy_posting(conn, "j1").status == "skipped"
    assert len(fake.calls) == 1
    assert ("posting_tidy_rejected", {"job_id": "j1", "reason": "truncated", "kept_share": 0.0}) in events


def test_empty_output_is_a_rejection_that_keeps_the_claim(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job(conn, _POSTING)
    _fake(monkeypatch, _result("  \n"))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("rejected", "empty")
    assert posting_tidy.has_attempt(_row(conn)) is True
    assert len(_cost_rows(conn)) == 1


def test_a_guard_reject_keeps_the_claim_and_makes_no_second_request(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    _job(conn, _POSTING)
    fake = _fake(monkeypatch, _result(_GOOD_MD + f"\n\nWe also pay a bonus in {_SECRET_WORD}.\n"))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("rejected", "added_or_moved")
    assert posting_tidy.cached_md(_row(conn)) is None
    assert posting_tidy.has_attempt(_row(conn)) is True
    assert posting_tidy.tidy_posting(conn, "j1").status == "skipped"
    assert len(fake.calls) == 1
    assert len(_cost_rows(conn)) == 1
    [rejected] = [kw for n, kw in events if n == "posting_tidy_rejected"]
    assert rejected["reason"] == "added_or_moved"
    assert 0.0 < rejected["kept_share"] <= 1.0


def test_a_billed_error_writes_one_failed_cost_row_and_keeps_the_claim(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    _job(conn, _POSTING)
    err = OpenRouterError(
        "null content", kind="malformed", finish_reason="length", prompt_tokens=900, completion_tokens=8192,
        cost_usd=0.004, model="openrouter:vendor/billed-model",
    )  # fmt: skip
    fake = _fake(monkeypatch, err)
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("rejected", "malformed")
    [cost] = _cost_rows(conn)
    assert (cost["operation"], cost["model"], cost["cost_usd"], cost["success"]) == (
        "posting_formatter",
        "openrouter:vendor/billed-model",
        0.004,
        0,
    )
    assert (cost["input_tokens"], cost["output_tokens"]) == (900, 8192)
    assert posting_tidy.has_attempt(_row(conn)) is True
    assert posting_tidy.tidy_posting(conn, "j1").status == "skipped"
    assert len(fake.calls) == 1
    assert [n for n, _ in events] == ["posting_tidy_failed"]
    assert events[0][1]["kind"] == "malformed"


def test_an_unbilled_error_releases_the_claim_and_writes_no_row(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    _job(conn, _POSTING)
    _fake(monkeypatch, OpenRouterError("busy", kind="upstream"))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("released", "unbilled_error")
    assert _cost_rows(conn) == []
    assert posting_tidy.has_attempt(_row(conn)) is False
    assert ("posting_tidy_released", {"job_id": "j1", "reason": "unbilled_error"}) in events
    # a later open tries again
    fake = _fake(monkeypatch, _result(_GOOD_MD))
    assert posting_tidy.tidy_posting(conn, "j1").status == "tidied"
    assert len(fake.calls) == 1


def test_the_spend_ceiling_releases_the_claim_and_writes_no_row(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    _job(conn, _POSTING)
    _fake(monkeypatch, LLMSpendCeilingExceeded(ceiling_usd=5.0, current_sum_usd=5.5))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("released", "spend_ceiling")
    assert _cost_rows(conn) == []
    assert posting_tidy.has_attempt(_row(conn)) is False
    assert [n for n, _ in events] == ["posting_tidy_released"]


def test_a_missing_model_releases_the_claim(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    # complete() turns a ModelConfigError into this unbilled error, so it is the shape a caller sees.
    _job(conn, _POSTING)
    _fake(monkeypatch, OpenRouterError("no model", kind="config"))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert out.status == "released"
    assert _cost_rows(conn) == []
    assert posting_tidy.has_attempt(_row(conn)) is False


def test_a_timeout_or_dropped_connection_keeps_the_claim_so_a_reopen_does_not_call_again(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    _job(conn, _POSTING)
    fake = _fake(monkeypatch, OpenRouterError("timed out", kind="network"))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("rejected", "network")
    assert posting_tidy.has_attempt(_row(conn)) is True
    assert posting_tidy.tidy_posting(conn, "j1").status == "skipped"
    assert len(fake.calls) == 1
    assert [n for n, _ in events] == ["posting_tidy_failed"]


@pytest.mark.parametrize("kind", ["network", "unknown"])
def test_a_failure_that_may_have_reached_the_provider_keeps_the_claim(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list, kind: str
) -> None:
    # #1519: a connection dropped while the answer was read reaches the tidier as ``unknown``.
    _job(conn, _POSTING)
    fake = _fake(monkeypatch, OpenRouterError("dropped", kind=kind))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("rejected", kind)
    assert posting_tidy.has_attempt(_row(conn)) is True
    assert posting_tidy.tidy_posting(conn, "j1").status == "skipped"
    assert len(fake.calls) == 1


def test_a_connection_that_never_reached_the_provider_releases_the_claim(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    # #1519: a DNS failure or a refused connection sent nothing, so a later open may try again.
    _job(conn, _POSTING)
    fake = _fake(monkeypatch, OpenRouterError("refused", kind="network", request_sent=False))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("released", "unbilled_error")
    assert posting_tidy.has_attempt(_row(conn)) is False
    assert _cost_rows(conn) == []
    fake.outcome = _result(_GOOD_MD)
    assert posting_tidy.tidy_posting(conn, "j1").status == "tidied"
    assert len(fake.calls) == 2


@pytest.mark.parametrize("exc", [RuntimeError("boom"), KeyboardInterrupt()])
def test_an_unexpected_exception_releases_the_claim_and_propagates(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    _job(conn, _POSTING)
    _fake(monkeypatch, exc)
    with pytest.raises(type(exc)):
        posting_tidy.tidy_posting(conn, "j1")
    assert posting_tidy.has_attempt(_row(conn)) is False
    fake = _fake(monkeypatch, _result(_GOOD_MD))
    assert posting_tidy.tidy_posting(conn, "j1").status == "tidied"
    assert len(fake.calls) == 1


def test_a_posting_over_the_size_cap_is_not_eligible() -> None:
    at_cap = ("Plan the weekly stock counts. " * 600)[: posting_tidy.MAX_TIDY_CHARS]
    assert posting_tidy.posting_eligible(at_cap, False)
    assert not posting_tidy.posting_eligible(at_cap + " more words", False)


def test_unclosed_tags_are_stripped_in_linear_time() -> None:
    import time

    started = time.perf_counter()
    posting_format.source_text("<p " * 30000 + "<li " * 30000 + "words")
    assert time.perf_counter() - started < 0.5


def test_the_view_builds_the_source_text_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob.web import posting_view

    calls: list[int] = []
    real = posting_format.source_text
    monkeypatch.setattr(posting_format, "source_text", lambda raw: (calls.append(1), real(raw))[1])
    posting_view.build(_POSTING, None, None, False)
    assert len(calls) == 1


def test_a_free_mode_pause_keeps_the_plain_layout_and_frees_the_claim(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    _job(conn, _POSTING)
    _fake(monkeypatch, FreeModelsPaused(reason="daily_cap", role="posting_formatter"))
    out = posting_tidy.tidy_posting(conn, "j1")
    assert (out.status, out.reason) == ("released", "free_paused")
    assert out.md is None
    assert _cost_rows(conn) == []
    assert posting_tidy.has_attempt(_row(conn)) is False
    assert [n for n, _ in events] == ["posting_tidy_released"]  # no failure event
    assert not any("fail" in n for n, _ in events)


def test_free_mode_on_makes_the_clean_up_unavailable_and_no_call(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob.llm import model_resolver

    assert posting_tidy.available() is True
    monkeypatch.setattr(model_resolver, "FREE_MODE_FILENAME", "free_mode.yaml")
    (base / "config" / "free_mode.yaml").write_text("enabled: true\n", encoding="utf-8")
    assert posting_tidy.available() is False
    _job(conn, _POSTING)
    fake = _fake(monkeypatch, _result(_GOOD_MD))
    assert posting_tidy.tidy_posting(conn, "j1").status == "skipped"
    assert fake.calls == []
    assert posting_tidy.has_attempt(_row(conn)) is False


def test_no_api_key_makes_the_clean_up_unavailable(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "  ")
    assert posting_tidy.available() is False
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert posting_tidy.available() is False


def test_a_role_without_a_model_makes_the_clean_up_unavailable(base: Path) -> None:
    (base / "config" / "roles" / "posting_formatter.md").write_text("---\nlabel: x\n---\nbody\n", encoding="utf-8")
    assert posting_tidy.available() is False


@pytest.mark.parametrize(
    ("raw", "synthetic"),
    [
        (_POSTING, 1),  # a synthetic (speculative) job
        ("[No description available]", 0),  # a placeholder
        ("[ERROR fetching JD: HTTP 500\n" + "upstream said no. " * 40 + "]", 0),  # a long stand-in (#1519)
        ("Short posting. " * 5, 0),  # under 400 characters
        ("403 forbidden " + _POSTING, 0),  # not a usable posting
        ("", 0),
    ],
)
def test_an_ineligible_posting_makes_no_call(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, raw: str, synthetic: int
) -> None:
    _job(conn, raw, synthetic=synthetic)
    fake = _fake(monkeypatch, _result(_GOOD_MD))
    assert posting_tidy.posting_eligible(raw, bool(synthetic)) is False
    assert posting_tidy.tidy_posting(conn, "j1").status == "skipped"
    assert fake.calls == []
    assert posting_tidy.has_attempt(_row(conn)) is False
    assert _cost_rows(conn) == []


def test_an_unknown_job_makes_no_call(conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake(monkeypatch, _result(_GOOD_MD))
    assert posting_tidy.tidy_posting(conn, "nope").status == "skipped"
    assert fake.calls == []


def test_the_prompt_carries_the_source_text_and_nothing_else_of_the_job() -> None:
    prompt = posting_tidy.build_prompt("Line one.\nLine two.")
    assert prompt == "POSTING:\n<<<\nLine one.\nLine two.\n>>>"


def test_no_event_carries_posting_text(
    conn: sqlite3.Connection, base: Path, monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    secret_posting = _POSTING + f"\nOur code name is {_SECRET_WORD}.\n"
    for n, outcome in enumerate(
        [
            _result(_GOOD_MD),  # rejected: the posting has a line the output drops (long middle) or similar
            _result(f"{_SECRET_WORD} " * 80),  # rejected, added words
            OpenRouterError(f"echo {_SECRET_WORD}", kind="malformed", cost_usd=0.001, model=_MODEL),
            OpenRouterError(f"echo {_SECRET_WORD}", kind="network"),
            LLMSpendCeilingExceeded(ceiling_usd=1.0, current_sum_usd=2.0),
            FreeModelsPaused(reason="busy", role="posting_formatter"),
        ]
    ):
        job_id = f"j{n}"
        _job(conn, secret_posting, job_id=job_id)
        _fake(monkeypatch, outcome)
        posting_tidy.tidy_posting(conn, job_id)
    assert events
    assert _SECRET_WORD not in repr(events)
    assert "weekly stock" not in repr(events).lower()
    for row in _cost_rows(conn):
        assert _SECRET_WORD not in repr(dict(row))
