"""The setup-token proof for a restore upload: issue, verify and cookie reading."""

from __future__ import annotations

import pytest

from findajob.web import restore_proof

TOKEN = "current-setup-token"
NOW = 1_000_000.0


def test_an_issued_proof_verifies_and_is_reusable() -> None:
    proof = restore_proof.issue(TOKEN, now=NOW)
    assert restore_proof.verify(TOKEN, proof, now=NOW)
    assert restore_proof.verify(TOKEN, proof, now=NOW + restore_proof.LIFETIME_SECONDS - 1)


def test_the_proof_does_not_hold_the_token() -> None:
    assert TOKEN not in restore_proof.issue(TOKEN, now=NOW)


@pytest.mark.parametrize(
    ("issued_at", "why"),
    [(NOW - restore_proof.LIFETIME_SECONDS, "expired"), (NOW + 60, "too far ahead")],
)
def test_a_proof_outside_its_lifetime_is_refused_unless_time_is_skipped(issued_at: float, why: str) -> None:
    proof = restore_proof.issue(TOKEN, now=issued_at)
    assert not restore_proof.verify(TOKEN, proof, now=NOW), why
    assert restore_proof.verify(TOKEN, proof, now=NOW, check_time=False), why


@pytest.mark.parametrize("check_time", [True, False])
def test_a_proof_signed_with_another_token_is_refused(check_time: bool) -> None:
    proof = restore_proof.issue("previous-setup-token", now=NOW)
    assert not restore_proof.verify(TOKEN, proof, now=NOW, check_time=check_time)


@pytest.mark.parametrize("check_time", [True, False])
def test_nothing_verifies_while_no_token_is_configured(check_time: bool) -> None:
    proof = restore_proof.issue("", now=NOW)
    assert not restore_proof.verify("", proof, now=NOW, check_time=check_time)


def _resigned(expiry: str) -> str:
    """A proof whose MAC is right for whatever stands in the expiry place."""
    return f"{expiry}.{restore_proof._mac(TOKEN, expiry)}"


@pytest.mark.parametrize(
    "value",
    [
        "",
        ".",
        "no-dot",
        "1000900.",
        "1000900." + "0" * 64,
        "1000900.é",
        _resigned(""),
        _resigned("+1000900"),
        _resigned(" 1000900"),
        _resigned("1000900.5"),
        _resigned("0000001000900"),  # 13 characters
        _resigned("١٠٠٠٩٠٠"),  # digits, but not ASCII ones
    ],
)
def test_a_forged_or_malformed_value_is_refused(value: str) -> None:
    assert not restore_proof.verify(TOKEN, value, now=NOW, check_time=False)


def test_a_changed_expiry_breaks_the_mac() -> None:
    expiry, mac = restore_proof.issue(TOKEN, now=NOW).split(".")
    assert not restore_proof.verify(TOKEN, f"{int(expiry) + 1}.{mac}", now=NOW, check_time=False)


@pytest.mark.parametrize("name", ["findajob_restore", "__Secure-findajob_restore"])
def test_any_cookie_that_verifies_is_enough(name: str) -> None:
    good = restore_proof.issue(TOKEN, now=NOW)
    headers = [
        (b"cookie", b"findajob_restore=stale; other=1"),
        (b"cookie", f"{name}={good}; findajob_restore=also-stale".encode()),
    ]
    assert restore_proof.has_proof(headers, TOKEN, now=NOW)


def test_a_proof_under_another_cookie_name_is_ignored() -> None:
    good = restore_proof.issue(TOKEN, now=NOW)
    assert not restore_proof.has_proof([(b"cookie", f"other={good}".encode())], TOKEN, now=NOW)
