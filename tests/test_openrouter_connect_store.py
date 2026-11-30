"""Single-use, 10-minute sign-in state for Connect OpenRouter (#1355)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import stat
import threading
from pathlib import Path

import pytest

from findajob.onboarding import openrouter_connect as oc

CALLBACK = "https://app.example.test/onboarding/openrouter/callback"


class Clock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _store(base: Path) -> Path:
    return base / "data" / "openrouter_connect.json"


def _records(base: Path) -> dict:
    return json.loads(_store(base).read_text())


def _begin(base: Path, clock: Clock, **kw) -> oc.Pending:
    kw.setdefault("mode", "callback")
    if kw["mode"] == "callback":
        kw.setdefault("callback_url", CALLBACK)
    return oc.begin(base, now=clock, **kw)


def test_begin_returns_pkce_pair(tmp_path, clock):
    p = _begin(tmp_path, clock)
    assert re.fullmatch(r"[A-Za-z0-9\-._~]{43,128}", p.verifier)
    digest = hashlib.sha256(p.verifier.encode("ascii")).digest()
    assert p.challenge == base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert "=" not in p.challenge
    assert p.state and p.state != p.verifier


def test_begin_values_are_fresh(tmp_path, clock):
    a, b = _begin(tmp_path, clock), _begin(tmp_path, clock)
    assert a.state != b.state
    assert a.verifier != b.verifier


def test_claim_returns_verifier_once(tmp_path, clock):
    p = _begin(tmp_path, clock)
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == p.verifier
    again = oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock)
    assert again == oc.ClaimRefused("replayed")


def test_unknown_state_is_refused(tmp_path, clock):
    _begin(tmp_path, clock)
    assert oc.claim(tmp_path, "nope", mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused("unknown")
    assert oc.claim(tmp_path, "", mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused("unknown")


def test_unknown_state_with_no_store_file(tmp_path, clock):
    assert oc.claim(tmp_path, "x", mode="paste", now=clock) == oc.ClaimRefused("unknown")
    assert not _store(tmp_path).exists()


def test_claim_after_ttl_is_expired(tmp_path, clock):
    p = _begin(tmp_path, clock)
    clock.t += oc.TTL_S + 1
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused("expired")


def test_claim_after_the_clock_stepped_back_is_expired(tmp_path, clock):
    p = _begin(tmp_path, clock)
    clock.t -= 60
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused("expired")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_record_with_a_non_finite_created_at_is_expired(bad):
    rec = {"verifier": "v", "mode": "callback", "callback_url": None, "created_at": bad, "used_at": None}
    assert oc._expired(rec, 1_000_000.0) is True


def test_claim_just_inside_ttl_succeeds(tmp_path, clock):
    p = _begin(tmp_path, clock)
    clock.t += oc.TTL_S - 1
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == p.verifier


def test_expired_state_cannot_be_claimed_even_after_pruning(tmp_path, clock):
    p = _begin(tmp_path, clock)
    clock.t += oc.TTL_S + 1
    _begin(tmp_path, clock)  # a write prunes the expired record
    refused = oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock)
    assert isinstance(refused, oc.ClaimRefused)


def test_paste_record_claimed_as_callback_is_mismatched(tmp_path, clock):
    p = _begin(tmp_path, clock, mode="paste")
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused(
        "mismatched"
    )


def test_callback_record_claimed_as_paste_is_mismatched(tmp_path, clock):
    p = _begin(tmp_path, clock)
    assert oc.claim(tmp_path, p.state, mode="paste", now=clock) == oc.ClaimRefused("mismatched")


def test_different_callback_host_is_mismatched(tmp_path, clock):
    p = _begin(tmp_path, clock)
    other = "https://evil.example.test/onboarding/openrouter/callback"
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=other, now=clock) == oc.ClaimRefused("mismatched")
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=None, now=clock) == oc.ClaimRefused("replayed")


def test_mismatched_claim_uses_up_the_state(tmp_path, clock):
    p = _begin(tmp_path, clock)
    assert oc.claim(tmp_path, p.state, mode="paste", now=clock) == oc.ClaimRefused("mismatched")
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused("replayed")


def test_paste_claim_needs_no_callback(tmp_path, clock):
    p = _begin(tmp_path, clock, mode="paste")
    assert oc.claim(tmp_path, p.state, mode="paste", now=clock) == p.verifier


def test_callback_begin_requires_callback_url(tmp_path, clock):
    with pytest.raises(ValueError):
        oc.begin(tmp_path, mode="callback", callback_url=None, now=clock)
    with pytest.raises(ValueError):
        oc.begin(tmp_path, mode="bogus", callback_url=CALLBACK, now=clock)
    assert not _store(tmp_path).exists()


def test_store_file_is_private(tmp_path, clock):
    p = _begin(tmp_path, clock)
    assert stat.S_IMODE(_store(tmp_path).stat().st_mode) == 0o600
    oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock)
    assert stat.S_IMODE(_store(tmp_path).stat().st_mode) == 0o600


def test_raw_state_is_never_written(tmp_path, clock):
    p = _begin(tmp_path, clock)
    text = _store(tmp_path).read_text()
    assert p.state not in text
    key = hashlib.sha256(p.state.encode("utf-8")).hexdigest()
    rec = _records(tmp_path)[key]
    assert set(rec) == {"verifier", "mode", "callback_url", "created_at", "used_at"}
    assert rec["verifier"] == p.verifier
    assert rec["used_at"] is None


def test_claim_marks_record_used_on_disk(tmp_path, clock):
    p = _begin(tmp_path, clock)
    oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock)
    key = hashlib.sha256(p.state.encode("utf-8")).hexdigest()
    assert _records(tmp_path)[key]["used_at"] == clock.t


def test_claim_blanks_the_verifier_on_disk_and_the_tombstone_never_returns_it(tmp_path, clock):
    p = _begin(tmp_path, clock)
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == p.verifier
    assert p.verifier not in _store(tmp_path).read_text()
    key = hashlib.sha256(p.state.encode("utf-8")).hexdigest()
    assert _records(tmp_path)[key]["verifier"] == ""
    # the blanked tombstone is still a valid record: a replay says so, never returns a verifier
    for _ in range(2):
        assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused(
            "replayed"
        )


def test_mismatched_claim_also_blanks_the_verifier(tmp_path, clock):
    p = _begin(tmp_path, clock)
    assert oc.claim(tmp_path, p.state, mode="paste", now=clock) == oc.ClaimRefused("mismatched")
    assert p.verifier not in _store(tmp_path).read_text()


def test_at_most_max_pending_live_records_oldest_dropped(tmp_path, clock):
    pendings = []
    for _ in range(oc.MAX_PENDING + 1):
        pendings.append(_begin(tmp_path, clock))
        clock.t += 1
    assert len(_records(tmp_path)) == oc.MAX_PENDING
    assert oc.claim(tmp_path, pendings[0].state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused(
        "unknown"
    )
    for p in pendings[1:]:
        assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == p.verifier


def test_expired_records_and_tombstones_pruned_on_write(tmp_path, clock):
    used = _begin(tmp_path, clock)
    oc.claim(tmp_path, used.state, mode="callback", callback_url=CALLBACK, now=clock)
    _begin(tmp_path, clock)
    assert len(_records(tmp_path)) == 2  # a live record and a tombstone
    clock.t += oc.TTL_S + 1
    fresh = _begin(tmp_path, clock)
    recs = _records(tmp_path)
    assert list(recs) == [hashlib.sha256(fresh.state.encode("utf-8")).hexdigest()]


def test_tombstone_survives_until_expiry(tmp_path, clock):
    p = _begin(tmp_path, clock)
    oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock)
    clock.t += oc.TTL_S - 5
    _begin(tmp_path, clock)  # a write inside the window keeps the tombstone
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused("replayed")


def test_concurrent_claims_exactly_one_wins(tmp_path, clock):
    p = _begin(tmp_path, clock)
    n = 8
    barrier = threading.Barrier(n)
    results: list = []

    def worker() -> None:
        barrier.wait()
        r = oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock)
        results.append(r)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == n
    assert results.count(p.verifier) == 1
    assert results.count(oc.ClaimRefused("replayed")) == n - 1


@pytest.mark.parametrize("junk", ["{not json", "", "[]", '"str"', "null", "42"])
def test_corrupt_store_fails_closed(tmp_path, clock, junk):
    p = _begin(tmp_path, clock)
    _store(tmp_path).write_text(junk)
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused("unknown")
    # and a new begin recovers by replacing the file
    q = _begin(tmp_path, clock)
    assert oc.claim(tmp_path, q.state, mode="callback", callback_url=CALLBACK, now=clock) == q.verifier


def test_malformed_record_is_dropped_not_trusted(tmp_path, clock):
    p = _begin(tmp_path, clock)
    key = hashlib.sha256(p.state.encode("utf-8")).hexdigest()
    _store(tmp_path).write_text(json.dumps({key: {"verifier": 5, "mode": "callback"}}))
    assert oc.claim(tmp_path, p.state, mode="callback", callback_url=CALLBACK, now=clock) == oc.ClaimRefused("unknown")


def test_secrets_stay_out_of_repr(tmp_path, clock):
    p = _begin(tmp_path, clock)
    assert p.verifier not in repr(p)
    assert p.state not in repr(p)
