"""Regression tests for findajob.find_contacts — #184 / #164.

Missing connections.csv must degrade silently (no find_contacts_error event).
True parse/IO errors must still log.

Module path moved from ``scripts.find_contacts`` to ``findajob.find_contacts``
in #557 (M3+ extraction).
"""

from __future__ import annotations

import pytest


@pytest.fixture
def fc(monkeypatch, tmp_path):
    """Import find_contacts module with CONNECTIONS redirected to a tmp path."""
    from findajob import find_contacts as mod

    csv_path = tmp_path / "connections.csv"
    monkeypatch.setattr(mod, "CONNECTIONS", str(csv_path))
    return mod, csv_path


def test_missing_file_returns_empty_with_no_error_logged(fc, monkeypatch):
    mod, csv_path = fc
    assert not csv_path.exists()

    events: list[tuple] = []
    monkeypatch.setattr(mod, "log_event", lambda name, **kw: events.append((name, kw)))

    result = mod.find_contacts("Meta")

    assert result == []
    assert not any(e[0] == "find_contacts_error" for e in events), events


def test_present_file_with_match_returns_contact(fc, monkeypatch):
    mod, csv_path = fc
    csv_path.write_text(
        "First Name,Last Name,Company,Position,Connected On,URL\n"
        "Ada,Lovelace,Meta Platforms,Engineering Director,01 Jan 2020,https://example.com/ada\n"
    )

    events: list[tuple] = []
    monkeypatch.setattr(mod, "log_event", lambda name, **kw: events.append((name, kw)))

    result = mod.find_contacts("Meta")

    assert len(result) == 1
    assert result[0]["name"] == "Ada Lovelace"
    assert not any(e[0] == "find_contacts_error" for e in events)


def test_company_match_blank_guard():
    from findajob.find_contacts import company_match

    assert company_match("", "Meta") is False
    assert company_match("Meta", "") is False
    assert company_match("", "") is False


def test_company_match_legitimate_suffix_stripped():
    from findajob.find_contacts import company_match

    # Suffix-strip variants of the same company still match.
    assert company_match("Apple", "Apple Inc.") is True
    assert company_match("Apple Inc.", "Apple") is True
    assert company_match("Acme LLC", "Acme Corp") is True
    assert company_match("OpenAI", "OpenAI") is True


def test_company_match_rejects_prefix_collision():
    from findajob.find_contacts import company_match

    # The headline #497 case: substring containment was matching these.
    assert company_match("Apple", "GreenApple Inc.") is False
    assert company_match("GreenApple Inc.", "Apple") is False


def test_company_match_rejects_short_string_substring():
    from findajob.find_contacts import company_match

    # "AI" is a real 2-letter company; substring `in` was matching every
    # row containing "ai" anywhere (Airbus, Maine-based startups, …).
    assert company_match("AI", "AIRBUS Inc.") is False
    assert company_match("Open", "OpenAI") is False
    # Negative direction also rejected
    assert company_match("AIRBUS", "AI") is False


def test_company_match_handles_hyphens_and_dots_correctly():
    from findajob.find_contacts import company_match

    # Hyphens are non-word characters — \b boundaries fire around them.
    assert company_match("Coca-Cola", "Coca-Cola Company") is True
    # Dots same — but a leading "co." abbreviation should not collide.
    assert company_match("Co", "Cocacola") is False


def test_company_match_multi_word_companies():
    from findajob.find_contacts import company_match

    # Multi-word search inside larger contact name still matches.
    assert company_match("Two Sigma", "Two Sigma Investments LLC") is True
    # But isolated word from search shouldn't match unrelated multi-word company.
    assert company_match("Two", "Two Sigma") is True  # "two" is a real word in "two sigma"
    assert company_match("Sigma", "Two Sigma") is True  # "sigma" is a real word
    # And cross-word substrings rejected.
    assert company_match("woSigma", "Two Sigma") is False


def test_malformed_csv_still_logs_error(fc, monkeypatch):
    """True parse/IO errors must still surface — only FileNotFoundError is silenced."""
    mod, csv_path = fc
    # CSV missing the 'First Name' column — DictReader will yield rows but
    # row['First Name'] raises KeyError inside the loop.
    csv_path.write_text(
        "Given Name,Last Name,Company,Position,Connected On,URL\n"
        "Ada,Lovelace,Meta,Director,01 Jan 2020,https://example.com/ada\n"
    )

    events: list[tuple] = []
    monkeypatch.setattr(mod, "log_event", lambda name, **kw: events.append((name, kw)))

    result = mod.find_contacts("Meta")

    assert result == []
    assert any(e[0] == "find_contacts_error" for e in events), events


# --- rank_contacts (#964) ---------------------------------------------------
# Synthetic, field-agnostic terms only (widget/gadget) — the whole point of
# #964 is that no field-specific vocabulary lives in tracked source, tests
# included. Real domain terms live only in gitignored config.


def test_rank_contacts_field_neutral_tiers_order():
    from findajob.find_contacts import rank_contacts

    contacts = [
        {"name": "P", "title": "Analyst"},  # 0
        {"name": "R", "title": "Technical Recruiter"},  # +1 recruiting
        {"name": "S", "title": "Senior Analyst"},  # +2 seniority
        {"name": "V", "title": "VP of Sales"},  # +3 executive
    ]
    ranked = rank_contacts(contacts, boost_terms=())
    assert [c["name"] for c in ranked] == ["V", "S", "R", "P"]


def test_rank_contacts_domain_boost_from_injected_terms():
    from findajob.find_contacts import rank_contacts

    contacts = [
        {"name": "A", "title": "Analyst"},  # 0
        {"name": "W", "title": "Widget Engineer"},  # +2 (widget in boost_terms)
    ]
    ranked = rank_contacts(contacts, boost_terms={"widget"})
    assert [c["name"] for c in ranked] == ["W", "A"]


def test_rank_contacts_empty_terms_gives_no_domain_boost():
    from findajob.find_contacts import rank_contacts

    contacts = [
        {"name": "A", "title": "Analyst"},  # 0
        {"name": "W", "title": "Widget Engineer"},  # 0 — no boost terms configured
    ]
    ranked = rank_contacts(contacts, boost_terms=())
    # Both score 0; stable sort preserves input order.
    assert [c["name"] for c in ranked] == ["A", "W"]


def test_rank_contacts_boost_match_is_case_insensitive():
    from findajob.find_contacts import rank_contacts

    contacts = [
        {"name": "A", "title": "Analyst"},
        {"name": "G", "title": "GADGET ARCHITECT"},  # uppercase title
    ]
    ranked = rank_contacts(contacts, boost_terms={"gadget"})  # lowercased term
    assert ranked[0]["name"] == "G"


# ── free-mode pause (#1355) ────────────────────────────────────────────────

_CONTACT = {
    "name": "Ada Lovelace",
    "title": "Director",
    "company": "Meta",
    "url": "https://example.com/ada",
    "connected_on": "01 Jan 2020",
}


def _paused(reason: str = "daily_cap"):
    from findajob.llm.openrouter import FreeModelsPaused

    return FreeModelsPaused(reason=reason, role="outreach_drafter")


def test_generate_outreach_lets_a_free_pause_propagate(fc, monkeypatch, tmp_path):
    """FreeModelsPaused is not an OpenRouterError, so the per-contact handler that
    logs and returns None must not swallow it: the run has to stop."""
    mod, _ = fc

    def _raise(**_kwargs):
        raise _paused()

    monkeypatch.setattr(mod, "complete", _raise)
    events: list[tuple] = []
    monkeypatch.setattr(mod, "log_event", lambda name, **kw: events.append((name, kw)))

    from findajob.llm.openrouter import FreeModelsPaused

    with pytest.raises(FreeModelsPaused):
        mod.generate_outreach(_CONTACT, "Meta", "jd", str(tmp_path), "profile", "TST", "ts", "Pat", "")
    assert not any(e[0] == "openrouter_failure" for e in events), events


def _run_main(mod, monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "load_env", lambda: None)
    monkeypatch.setattr(mod, "PROFILE_PATH", str(tmp_path / "missing-profile.md"))
    monkeypatch.setattr(mod, "read_candidate_name", lambda: "Pat")
    monkeypatch.setattr(mod, "load_voice_samples", lambda: "")
    monkeypatch.setattr(mod, "load_ranking_boost_terms", lambda: [])
    monkeypatch.setattr(mod, "find_contacts", lambda company: [dict(_CONTACT)])
    import sqlite3

    monkeypatch.setattr(mod, "connect", lambda *a, **k: sqlite3.connect(":memory:"))
    monkeypatch.setattr("sys.argv", ["find_contacts.py", "Meta", "jd", str(tmp_path), "TST", "ts", "0", "job-1"])
    mod.main()


def test_main_exits_with_the_paused_code_when_outreach_pauses(fc, monkeypatch, tmp_path, capsys):
    mod, _ = fc
    from findajob.background_tasks import PAUSED_EXIT_CODE

    def _raise(*_a, **_kw):
        raise _paused()

    monkeypatch.setattr(mod, "generate_outreach", _raise)

    with pytest.raises(SystemExit) as excinfo:
        _run_main(mod, monkeypatch, tmp_path)

    assert excinfo.value.code == PAUSED_EXIT_CODE == 4
    from findajob.background_tasks import pause_reason_from_stderr

    assert pause_reason_from_stderr(capsys.readouterr().err) == _paused().reason


def test_main_still_exits_zero_when_outreach_fails_without_a_pause(fc, monkeypatch, tmp_path):
    """A plain LLM error stays a logged skip, as before."""
    mod, _ = fc
    monkeypatch.setattr(mod, "generate_outreach", lambda *a, **kw: None)

    _run_main(mod, monkeypatch, tmp_path)  # returns normally
