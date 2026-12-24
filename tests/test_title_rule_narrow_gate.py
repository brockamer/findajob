"""The two gates that narrow a title rule and undo it (#1537)."""

from __future__ import annotations

import os
import random
import sqlite3
import threading
import typing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import (
    config_loader,
    filter_proposals,
    paths,
    scorer_prefilter,
    title_rule_audit,
    title_rule_narrow,
    user_rules,
)
from findajob.title_rule_narrow import Offer
from findajob.user_rules import TitleRuleNarrowing
from tests.job_page_seed import client_for, make_base
from tests.title_rule_seed import seed_check

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=UTC)
DIRECTOR = r"\bdevelopment\s+director\b"
OTHER = r"\bshift\s+supervisor\b"
RULE = ("operator_added", DIRECTOR)
RULE_ID = user_rules.rule_id(*RULE)
COMMUNITY = r"\bcommunitys?\b"
GOOD_TITLE = "Community Development Director"
JD = "Plan the yearly programme with partner groups and report progress to the board each quarter."
ANSWER: dict[str, object] = {
    "relevance_score": 8,
    "interview_likelihood": 7,
    "strengths_alignment": "Ran programmes for two sites.",
    "industry_sector": "",
    "comp_estimate": "",
    "ai_notes": "Looks right",
    "score_status": "scored",
    "score_flag_reason": "",
    "remote_status": "Unknown",
    "scored_by": "llm",
    "company_tier": "unknown",
}


def rules_text(category: str = "operator_added", exceptions: tuple[str, ...] = (), extra: str = "") -> str:
    text = f"hard_rejects:\n  {category}:\n    - '{DIRECTOR}'\n    - '{OTHER}'\n{extra}"
    if exceptions:
        text += f"rule_exceptions:\n  - category: '{category}'\n    pattern: '{DIRECTOR}'\n    except:\n"
        text += "".join(f"      - '{e}'\n" for e in exceptions)
    return text


class Bench:
    """A rules file and a board on which the rule has one good match, one low one and two unchecked jobs."""

    def __init__(self, base: Path, conn: sqlite3.Connection) -> None:
        self.base = base
        self.conn = conn
        self.path = base / "config" / "prefilter_rules.yaml"

    def rules(self, text: str) -> None:
        self.path.write_text(text)
        config_loader._reset_cache()

    def job(
        self,
        job_id: str,
        title: str,
        score: int | None = None,
        *,
        rule: tuple[str, str] = RULE,
        stage: str = "scored",
        company: str = "Example Corp",
        at: datetime = NOW - timedelta(days=1),
    ) -> None:
        self.conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, source, title, company, location, raw_jd_text, stage, "
            "relevance_score, scored_by, ai_notes, created_at) "
            "VALUES (?, ?, ?, 'test', ?, ?, 'Springfield', ?, ?, 1, 'prefilter_stage1', ?, '2026-03-16 09:00:00')",
            (
                job_id,
                f"fp-{job_id}",
                f"https://jobs.example.test/{job_id}",
                title,
                company,
                JD,
                stage,
                scorer_prefilter.TITLE_REJECT_NOTE_PREFIX + " a rule",
            ),
        )
        self.conn.commit()
        if score is not None:
            seed_check(self.conn, job_id, rule, score, at, result={**ANSWER, "relevance_score": score})

    def board(self, rule: tuple[str, str] = RULE) -> None:
        self.job("low", "Development Director, Annual Giving", 2, rule=rule)
        self.job("o1", "Development Director, Events")
        self.job("o2", "Development Director, Major Gifts")
        self.job("good", GOOD_TITLE, 8, rule=rule)

    def seen(self, rule: tuple[str, str] = RULE) -> str:
        offer = title_rule_narrow.offers(self.conn, [rule], config_loader.load_rule_exceptions(), now=NOW)[rule]
        assert isinstance(offer, Offer), offer
        return offer.id

    def narrow(self, seen: str | None = None, rule: tuple[str, str] = RULE) -> TitleRuleNarrowing:
        wanted = self.seen(rule) if seen is None else seen
        result = user_rules.request_narrow_title_rule(self.conn, user_rules.rule_id(*rule), wanted, now=NOW)
        assert not self.conn.in_transaction
        return result

    def clear(self, now: datetime = NOW) -> str:
        result = user_rules.request_clear_title_rule_exceptions(self.conn, RULE_ID, now=now)
        assert not self.conn.in_transaction
        return result

    def exceptions(self) -> tuple[str, ...]:
        return config_loader.load_rule_exceptions().get(RULE, ())

    def score(self, job_id: str = "good") -> tuple[object, ...]:
        return tuple(
            self.conn.execute("SELECT relevance_score, scored_by FROM jobs WHERE id = ?", (job_id,)).fetchone()
        )

    def rows(self) -> list[tuple[str, str]]:
        return [
            tuple(r) for r in self.conn.execute("SELECT changed_by, change_summary FROM config_changes ORDER BY id")
        ]

    def decisions(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT decision FROM title_rule_decisions ORDER BY id")]

    def events(self) -> str:
        log = self.base / "events.jsonl"
        return log.read_text() if log.exists() else ""

    def state(self) -> tuple[object, ...]:
        """Everything a gate may change."""
        jobs = [tuple(r) for r in self.conn.execute("SELECT * FROM jobs ORDER BY id")]
        audits = self.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        return self.path.read_bytes(), jobs, audits, self.decisions(), self.rows()


def hidden(title: str) -> bool:
    """What the live check says now, with whatever rules are loaded."""
    return scorer_prefilter.prefilter_score(title, "Example Corp", True, location="Springfield")[0] is not None


HIDDEN = (1, "prefilter_stage1")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(paths, "BASE", str(tmp_path))
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", tmp_path / "excluded_employers.yaml")
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def bench(base: Path) -> typing.Iterator[Bench]:
    c = sqlite3.connect(base / "pipeline.db", timeout=0.1)
    c.row_factory = sqlite3.Row
    b = Bench(base, c)
    b.rules(rules_text())
    b.board()
    yield b
    c.close()
    config_loader._reset_cache()


@pytest.fixture()
def locked(base: Path, bench: Bench) -> typing.Iterator[None]:
    holder = sqlite3.connect(base / "pipeline.db")
    holder.execute("BEGIN IMMEDIATE")
    yield
    holder.rollback()
    holder.close()


# ── narrowing ─────────────────────────────────────────────────────────────────


def test_narrowing_writes_the_exception_and_brings_the_good_match_back(bench: Bench) -> None:
    assert hidden(GOOD_TITLE)  # the rules are cached before the gate runs
    assert bench.narrow() == TitleRuleNarrowing("done", 1)
    assert bench.exceptions() == (COMMUNITY,)
    assert bench.score() == (8, "llm")
    assert [bench.score(j) for j in ("low", "o1", "o2")] == [HIDDEN] * 3
    assert bench.decisions() == ["kept"]
    [(changed_by, summary)] = bench.rows()
    assert changed_by == "user_rule_narrow" and DIRECTOR in summary and "community" in summary
    assert [tuple(r) for r in bench.conn.execute("SELECT old_value, new_value, changed_by FROM audit_log")] == [
        ("1", "8", "title_rule_restore")
    ]
    assert not hidden(GOOD_TITLE) and hidden("Development Director, Events")


def test_a_rule_already_narrowed_keeps_its_exceptions(bench: Bench) -> None:
    bench.rules(rules_text(exceptions=("grant ",)))  # written by hand, with a space the setter would strip
    seen = bench.seen()
    assert bench.narrow(seen) == TitleRuleNarrowing("done", 1)
    assert bench.exceptions() == ("grant ", COMMUNITY)
    assert bench.narrow(seen) == TitleRuleNarrowing("done", 0)


@pytest.mark.parametrize("by", ["rule", "employer"])
def test_a_job_something_else_hides_stays_hidden(bench: Bench, by: str) -> None:
    if by == "rule":
        bench.rules(rules_text(extra="  spam:\n    - '\\bcommunity\\s+development\\b'\n"))
    else:
        (bench.base / "excluded_employers.yaml").write_text('exact:\n  - "Example Corp"\n')
    assert bench.narrow() == TitleRuleNarrowing("done", 0)
    assert bench.exceptions() == (COMMUNITY,) and bench.score() == HIDDEN


def test_a_job_the_user_acted_on_and_the_feedback_are_untouched(bench: Bench) -> None:
    bench.conn.execute("UPDATE jobs SET stage = 'rejected' WHERE id = 'good'")
    bench.conn.commit()
    assert bench.narrow() == TitleRuleNarrowing("done", 0)
    assert bench.score() == HIDDEN
    assert bench.conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0
    assert bench.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


@pytest.mark.parametrize("seen", ["", "0" * 16, "not an id", title_rule_narrow.exceptions_id(())])
def test_a_stale_or_made_up_offer_changes_nothing(bench: Bench, seen: str) -> None:
    before = bench.state()
    assert bench.narrow(seen) == TitleRuleNarrowing("changed")
    assert bench.state() == before


def test_an_offer_that_changed_since_the_page_opened_changes_nothing(bench: Bench) -> None:
    seen = bench.seen()
    bench.job("good2", "Housing Development Director", 9)
    before = bench.state()
    assert bench.narrow(seen) == TitleRuleNarrowing("changed")
    assert bench.state() == before


def test_the_gate_never_trusts_the_page_cache(bench: Bench) -> None:
    offer = title_rule_narrow.page_offers(bench.conn, [RULE], {}, now=NOW)[RULE]
    assert isinstance(offer, Offer)
    bench.conn.execute("UPDATE jobs SET scored_by = 'llm' WHERE id IN ('low', 'o1', 'o2')")
    bench.conn.commit()  # nothing else is hidden now, which the page does not know yet
    assert title_rule_narrow.page_offers(bench.conn, [RULE], {}, now=NOW)[RULE] == offer
    assert bench.narrow(offer.id) == TitleRuleNarrowing("changed")
    # The answer says that the page is up to date now, so it must be.
    assert title_rule_narrow.page_offers(bench.conn, [RULE], {}, now=NOW)[RULE] != offer


def test_only_a_change_that_was_not_saved_keeps_the_page_cache(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    cleared: list[int] = []
    monkeypatch.setattr(title_rule_narrow, "clear_page_cache", lambda: cleared.append(1))
    seen = bench.seen()
    gone = user_rules.rule_id("operator_added", "nothing")
    bench.narrow("0" * 16)
    bench.narrow(seen)
    bench.clear()
    user_rules.request_narrow_title_rule(bench.conn, gone, seen)
    user_rules.request_clear_title_rule_exceptions(bench.conn, gone)
    assert len(cleared) == 5
    bench.rules("hard_rejects: [\n")
    assert bench.narrow(seen).status == "not_saved" and bench.clear() == "not_saved"
    assert len(cleared) == 5


def test_a_second_click_is_done_with_nothing_restored(bench: Bench) -> None:
    seen = bench.seen()
    assert bench.narrow(seen) == TitleRuleNarrowing("done", 1)
    before = bench.state()
    assert bench.narrow(seen) == TitleRuleNarrowing("done", 0)
    assert bench.state() == before


def test_a_rule_that_is_not_there_is_gone(bench: Bench) -> None:
    before = bench.state()
    gone = user_rules.rule_id("operator_added", "nothing")
    assert user_rules.request_narrow_title_rule(bench.conn, gone, "0" * 16) == TitleRuleNarrowing("gone")
    assert user_rules.request_clear_title_rule_exceptions(bench.conn, gone) == "gone"
    assert not bench.conn.in_transaction and bench.state() == before


def test_an_unreadable_rules_file_is_not_saved(bench: Bench) -> None:
    seen = bench.seen()
    for text in ("hard_rejects: [\n", rules_text(exceptions=("(",))):
        bench.rules(text)
        assert bench.narrow(seen) == TitleRuleNarrowing("not_saved")
        assert bench.clear() == "not_saved"
        assert bench.path.read_text() == text


# ── failures ──────────────────────────────────────────────────────────────────


def test_a_locked_database_is_not_saved_and_the_file_is_untouched(bench: Bench, request: pytest.FixtureRequest) -> None:
    seen = bench.seen()
    bench.rules(rules_text(exceptions=(r"\bgrants?\b",)))
    before = bench.path.read_bytes()
    request.getfixturevalue("locked")
    assert bench.narrow(seen) == TitleRuleNarrowing("not_saved")
    assert bench.clear() == "not_saved"
    assert bench.path.read_bytes() == before


def test_a_write_error_is_not_saved(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = bench.seen()
    bench.rules(rules_text(exceptions=(r"\bgrants?\b",)))
    seen = bench.seen()
    before = bench.state()

    def boom(*_args: object) -> typing.NoReturn:
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", boom)
    assert bench.narrow(seen) == TitleRuleNarrowing("not_saved")
    assert bench.clear() == "not_saved"
    assert bench.state() == before


def _fail_after_the_file_write(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    real = title_rule_audit.record_decision

    def boom(*args: typing.Any, **kwargs: typing.Any) -> None:
        hidden(GOOD_TITLE)  # another thread loads the rules as they are on disk at this moment
        real(*args, **kwargs)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(title_rule_audit, step, boom)


@pytest.mark.parametrize("current", [(), (r"\bgrants?\b", "x*")])
def test_a_failed_narrowing_puts_the_old_exceptions_back(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, current: tuple[str, ...]
) -> None:
    # "x*" matches everything, so with it the rule would have no offer: the offer is made up here.
    bench.rules(rules_text(exceptions=current))
    offer = Offer(("community",), (COMMUNITY,), title_rule_narrow.exceptions_id((*current, COMMUNITY)))
    monkeypatch.setattr(title_rule_narrow, "offers", lambda *_a, **_kw: {RULE: offer})
    _fail_after_the_file_write(monkeypatch, "record_decision")
    was_hidden = hidden(GOOD_TITLE)
    assert bench.narrow(offer.id) == TitleRuleNarrowing("not_saved")
    assert bench.exceptions() == current
    assert hidden(GOOD_TITLE) is was_hidden  # the loaded rules match the file again
    assert bench.score() == HIDDEN and bench.decisions() == [] and bench.rows() == []
    assert "title_rule_narrow_failed" in bench.events() and "put_back_failed" not in bench.events()


def test_a_failed_undo_puts_the_exceptions_back(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    current = (COMMUNITY, "lead|")  # the second is one the setter would refuse as new
    bench.rules(rules_text(exceptions=current))
    _fail_after_the_file_write(monkeypatch, "record_decision")
    assert bench.clear() == "not_saved"
    assert bench.exceptions() == current
    assert not hidden(GOOD_TITLE)
    assert bench.decisions() == [] and bench.rows() == []


def test_a_put_back_that_fails_too_is_logged_with_the_lost_exceptions(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.rules(rules_text(exceptions=(COMMUNITY,)))
    real = config_loader.set_title_rule_exceptions
    calls: list[int] = []

    def only_once(*args: typing.Any, **kwargs: typing.Any) -> None:
        calls.append(1)
        if len(calls) > 1:
            raise OSError("disk")
        real(*args, **kwargs)

    monkeypatch.setattr(config_loader, "set_title_rule_exceptions", only_once)
    _fail_after_the_file_write(monkeypatch, "record_decision")
    assert bench.clear() == "not_saved"
    assert "title_rule_put_back_failed" in bench.events() and "communitys" in bench.events()
    assert hidden(GOOD_TITLE)  # the loaded rules still match the file


def test_a_good_match_that_cannot_be_checked_stops_the_narrowing(bench: Bench) -> None:
    """Recording the decision would retire the checks, and the good match could never come back."""
    (bench.base / "excluded_employers.yaml").write_text("exact: 5\n")
    config_loader._reset_cache()
    before = bench.state()
    assert bench.narrow() == TitleRuleNarrowing("not_saved")
    assert bench.exceptions() == () and bench.state()[1:] == before[1:]


def _fail_the_history_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> typing.NoReturn:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(user_rules, "record_lever", boom)


def test_a_narrowing_without_its_history_row_is_not_saved(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = bench.seen()
    before = bench.state()
    _fail_the_history_row(monkeypatch)
    assert bench.narrow(seen) == TitleRuleNarrowing("not_saved")
    assert bench.exceptions() == () and bench.state()[1:] == before[1:]


def test_an_undo_without_its_history_row_is_not_saved_and_logs_the_exceptions(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.rules(rules_text(exceptions=("by hand",)))
    before = bench.state()
    _fail_the_history_row(monkeypatch)
    assert bench.clear() == "not_saved"
    assert bench.exceptions() == ("by hand",) and bench.state()[1:] == before[1:]
    assert "by hand" in bench.events()


@pytest.mark.parametrize("gate", ["narrow", "clear"])
def test_the_time_is_taken_once_the_lock_is_held(bench: Bench, monkeypatch: pytest.MonkeyPatch, gate: str) -> None:
    if gate == "clear":
        bench.rules(rules_text(exceptions=(COMMUNITY,)))
    seen = bench.seen() if gate == "narrow" else ""
    real = user_rules._begin
    clock = [NOW]

    class Clock(datetime):
        @classmethod
        def now(cls, tz: typing.Any = None) -> datetime:  # type: ignore[override]
            return clock[0]

    def waited(conn: sqlite3.Connection) -> None:
        real(conn)
        clock[0] = NOW + timedelta(seconds=30)

    monkeypatch.setattr(user_rules, "datetime", Clock)
    monkeypatch.setattr(user_rules, "_begin", waited)
    if gate == "narrow":
        assert user_rules.request_narrow_title_rule(bench.conn, RULE_ID, seen).status == "done"
    else:
        assert user_rules.request_clear_title_rule_exceptions(bench.conn, RULE_ID) == "done"
    [(decided,)] = bench.conn.execute("SELECT decided_at FROM title_rule_decisions")
    assert decided == title_rule_audit.stamp(NOW + timedelta(seconds=30))


@pytest.mark.parametrize("gate", ["narrow", "clear", "keep"])
def test_a_gate_refuses_an_open_transaction_and_leaves_it_alone(bench: Bench, gate: str) -> None:
    bench.rules(rules_text(exceptions=(r"\bgrants?\b",)))
    seen = bench.seen()
    before = bench.path.read_bytes()
    bench.conn.execute("UPDATE jobs SET company = 'Mine' WHERE id = 'o1'")
    with pytest.raises(RuntimeError):
        if gate == "narrow":
            user_rules.request_narrow_title_rule(bench.conn, RULE_ID, seen, now=NOW)
        elif gate == "clear":
            user_rules.request_clear_title_rule_exceptions(bench.conn, RULE_ID, now=NOW)
        else:
            user_rules.request_keep_title_rule(bench.conn, RULE_ID)
    assert bench.conn.in_transaction and bench.path.read_bytes() == before
    bench.conn.commit()
    assert bench.conn.execute("SELECT company FROM jobs WHERE id = 'o1'").fetchone()[0] == "Mine"


# ── a narrowing that was cut off ──────────────────────────────────────────────


class Killed(BaseException):
    """The process ends here."""


def _cut_off(bench: Bench, how: str) -> str:
    """The file is narrowed, but nothing was restored or recorded. The offer that was clicked."""
    seen = bench.seen()
    real = config_loader.set_title_rule_exceptions
    calls: list[int] = []

    def write(*args: typing.Any, **kwargs: typing.Any) -> None:
        calls.append(1)
        if len(calls) > 1:
            raise OSError("disk")  # the put-back
        real(*args, **kwargs)
        if how == "killed":
            raise Killed

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config_loader, "set_title_rule_exceptions", write)
        if how == "killed":
            with pytest.raises(Killed):
                bench.narrow(seen)
        else:
            _fail_after_the_file_write(mp, "record_decision")
            assert bench.narrow(seen).status == "not_saved"
    config_loader._reset_cache()  # a new process
    assert not bench.conn.in_transaction
    assert bench.exceptions() == (COMMUNITY,)
    assert bench.score() == HIDDEN and bench.decisions() == [] and bench.rows() == []
    return seen


@pytest.mark.parametrize("how", ["killed", "put back failed"])
def test_a_retry_finishes_a_narrowing_that_was_cut_off(bench: Bench, how: str) -> None:
    seen = _cut_off(bench, how)
    assert bench.narrow(seen) == TitleRuleNarrowing("done", 1)
    assert bench.score() == (8, "llm") and bench.decisions() == ["kept"]
    [(changed_by, summary)] = bench.rows()
    assert changed_by == "user_rule_narrow" and "community" in summary
    before = bench.state()
    assert bench.narrow(seen) == TitleRuleNarrowing("done", 0)
    assert bench.state() == before


def test_a_retry_that_fails_again_leaves_the_rest_to_do(bench: Bench) -> None:
    seen = _cut_off(bench, "killed")
    with pytest.MonkeyPatch.context() as mp:
        _fail_after_the_file_write(mp, "record_decision")
        assert bench.narrow(seen) == TitleRuleNarrowing("not_saved")
    assert bench.exceptions() == (COMMUNITY,) and bench.score() == HIDDEN and bench.decisions() == []
    assert bench.narrow(seen) == TitleRuleNarrowing("done", 1)


def test_an_old_page_does_not_retire_new_good_matches(bench: Bench) -> None:
    seen = bench.seen()
    assert bench.narrow(seen).status == "done"
    bench.job("new", "Housing Development Director", 9, at=NOW + timedelta(hours=1))
    before = bench.state()
    assert bench.narrow(seen) == TitleRuleNarrowing("done", 0)
    assert bench.state() == before


def test_a_retry_with_a_new_good_match_the_words_do_not_cover_is_changed(bench: Bench) -> None:
    """Finishing would record ``kept``, and that would retire the new good match unseen."""
    seen = _cut_off(bench, "killed")
    bench.job("new", "Housing Development Director", 9)
    before = bench.state()
    assert bench.narrow(seen) == TitleRuleNarrowing("changed")
    assert bench.state() == before
    assert bench.narrow() == TitleRuleNarrowing("done", 2)  # the new offer brings both back


def _everything_but_decisions(bench: Bench) -> tuple[object, ...]:
    file, jobs, audits, _decisions, rows = bench.state()
    return file, jobs, audits, rows


def _checks_are_retired(bench: Bench) -> bool:
    return not any(c.since_decision for c in title_rule_audit.latest_checks(bench.conn)[RULE])


@pytest.mark.parametrize("how", ["killed", "put back failed"])
def test_keeping_a_rule_whose_narrowing_was_cut_off_changes_no_job(bench: Bench, how: str) -> None:
    _cut_off(bench, how)
    bench.job("new", "Housing Development Director", 9)
    before = _everything_but_decisions(bench)
    assert user_rules.request_keep_title_rule(bench.conn, RULE_ID) == "done"
    assert not bench.conn.in_transaction
    assert _everything_but_decisions(bench) == before
    assert bench.score() == HIDDEN and bench.decisions() == ["kept"] and _checks_are_retired(bench)


@pytest.mark.parametrize("how", ["killed", "put back failed"])
def test_removing_a_rule_whose_narrowing_was_cut_off_brings_the_good_match_back(bench: Bench, how: str) -> None:
    _cut_off(bench, how)
    assert user_rules.request_remove_title_rule(bench.conn, RULE_ID).restored == 1
    assert bench.score() == (8, "llm")


@pytest.mark.parametrize("exceptions", [(), (COMMUNITY,)])
def test_keep_only_records_the_decision(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, exceptions: tuple[str, ...]
) -> None:
    bench.rules(rules_text(exceptions=exceptions))
    monkeypatch.setattr(title_rule_audit, "after_rule_narrowed", lambda *_a, **_kw: pytest.fail("restored"))
    before = _everything_but_decisions(bench)
    assert user_rules.request_keep_title_rule(bench.conn, RULE_ID) == "done"
    assert not bench.conn.in_transaction
    assert _everything_but_decisions(bench) == before
    assert bench.decisions() == ["kept"] and _checks_are_retired(bench)


@pytest.mark.parametrize("exceptions", [(), (COMMUNITY,)])
def test_keep_on_a_locked_database_is_not_saved(
    bench: Bench, request: pytest.FixtureRequest, exceptions: tuple[str, ...]
) -> None:
    bench.rules(rules_text(exceptions=exceptions))
    request.getfixturevalue("locked")
    assert user_rules.request_keep_title_rule(bench.conn, RULE_ID) == "not_saved"
    assert not bench.conn.in_transaction
    assert bench.decisions() == []


def test_keep_answers_not_saved_when_the_rules_file_cannot_be_read(bench: Bench) -> None:
    bench.rules("hard_rejects: [")
    assert user_rules.request_keep_title_rule(bench.conn, RULE_ID) == "not_saved"
    assert bench.decisions() == []


# ── undo ──────────────────────────────────────────────────────────────────────


def test_undo_hides_new_matches_again_and_leaves_restored_jobs(bench: Bench) -> None:
    bench.rules(rules_text(exceptions=(r"\bO''Brien\b",)))  # one more, written by hand
    bench.narrow()
    assert not hidden(GOOD_TITLE)
    assert bench.clear() == "done"
    assert bench.exceptions() == () and hidden(GOOD_TITLE)
    assert bench.score() == (8, "llm")
    assert bench.decisions() == ["kept", "kept"]
    changed_by, summary = bench.rows()[-1]
    assert changed_by == "user_rule_narrow_undo"
    assert DIRECTOR in summary and COMMUNITY in summary and r"\bO''Brien\b" in summary


def test_undo_on_a_rule_without_exceptions_is_done_and_changes_nothing(bench: Bench) -> None:
    before = bench.state()
    assert bench.clear() == "done"
    assert bench.state() == before


def test_after_undo_the_rule_is_picked_for_checks_again(bench: Bench) -> None:
    bench.narrow()
    for i in range(title_rule_audit.REST_AFTER_CHECKS):
        bench.job(f"n{i}", f"Development Director, Region {i}", 2, at=NOW + timedelta(days=1))
    bench.job("next", GOOD_TITLE + " II")
    later = NOW + timedelta(days=2)

    def picked() -> list[str]:
        candidate = title_rule_audit.Candidate("next", GOOD_TITLE + " II", "Example Corp", "", JD, RULE)
        counts = title_rule_audit.rule_counts(bench.conn, now=later)
        return [c.job_id for c in title_rule_audit.pick([candidate], counts, 5, random.Random(1))]

    assert picked() == []  # resting
    assert bench.clear(now=later) == "done"
    assert picked() == ["next"]


# ── with the other paths that touch a rule ────────────────────────────────────


def _hide(bench: Bench, pattern: str) -> str:
    client = client_for(bench.base)
    return client.post(
        "/jobs/fp-o1/hide-like-this", data={"choice": "title", "pattern": pattern}, follow_redirects=False
    ).headers["location"]


@pytest.mark.parametrize("padded", [False, True])
def test_hide_jobs_like_this_with_a_narrowed_rule_clears_its_exceptions(bench: Bench, padded: bool) -> None:
    text = rules_text(exceptions=(COMMUNITY,))
    bench.rules(text.replace(f"    - '{DIRECTOR}'", f"    - ' {DIRECTOR}'", 1) if padded else text)
    assert "done=hidden" in _hide(bench, DIRECTOR)
    assert bench.exceptions() == () and hidden(GOOD_TITLE)
    assert bench.rows()[0][0] == "user_rule_narrow_undo"


def test_hide_jobs_like_this_leaves_other_rules_exceptions_alone(bench: Bench) -> None:
    bench.rules(rules_text(exceptions=(COMMUNITY,)))
    assert "done=hidden" in _hide(bench, OTHER)
    assert "done=hidden" in _hide(bench, r"\bline\s+cook\b")
    assert bench.exceptions() == (COMMUNITY,)


def test_hide_jobs_like_this_says_so_when_the_exceptions_cannot_be_cleared(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.rules(rules_text(exceptions=(COMMUNITY,)))
    monkeypatch.setattr(user_rules, "request_clear_title_rule_exceptions", lambda *_a, **_kw: "not_saved")
    assert "action_error=hide_failed" in _hide(bench, DIRECTOR)


def test_hide_jobs_like_this_needs_no_database_lock_for_a_rule_without_exceptions(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(user_rules, "request_clear_title_rule_exceptions", lambda *_a, **_kw: pytest.fail("called"))
    assert "done=hidden" in _hide(bench, DIRECTOR)


def test_removing_a_narrowed_rule_drops_its_exceptions(bench: Bench) -> None:
    bench.narrow()
    assert user_rules.request_remove_title_rule(bench.conn, RULE_ID).status == "done"
    assert "rule_exceptions" not in bench.path.read_text()


def test_a_suggested_rule_keeps_its_proposal_and_its_undo(base: Path, bench: Bench) -> None:
    auto = ("auto_added", DIRECTOR)
    bench.conn.execute("DELETE FROM jobs")
    bench.conn.execute("DELETE FROM title_rule_checks")
    bench.rules(rules_text("auto_added"))
    bench.board(auto)
    cur = bench.conn.execute(
        "INSERT INTO filter_proposals (pattern, pattern_norm, category, status) VALUES (?, ?, 'auto_added', 'applied')",
        (DIRECTOR, DIRECTOR),
    )
    bench.conn.commit()
    assert cur.lastrowid is not None

    def status() -> str:
        return str(bench.conn.execute("SELECT status FROM filter_proposals").fetchone()[0])

    assert bench.narrow(rule=auto) == TitleRuleNarrowing("done", 1)
    assert status() == "applied" and config_loader.load_rule_exceptions() == {auto: (COMMUNITY,)}
    assert filter_proposals.revert_proposal(bench.conn, cur.lastrowid) is True
    assert status() == "reverted"
    assert DIRECTOR not in bench.path.read_text() and "rule_exceptions" not in bench.path.read_text()


# ── locks ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("gate", ["narrow", "clear"])
def test_the_file_lock_comes_after_the_database_lock_and_covers_the_whole_change(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    bench.rules(rules_text(exceptions=(r"\bgrants?\b",)))
    seen = bench.seen()
    order: list[str] = []

    class Lock:
        depth = 0  # the writer takes it again inside the gate

        def __enter__(self) -> None:
            assert bench.conn.in_transaction, "the file lock was taken without the database lock"
            if self.depth == 0:
                order.append("file")
            self.depth += 1

        def __exit__(self, *_exc: object) -> None:
            self.depth -= 1
            if self.depth == 0:
                order.append("released")

    real_record, real_lever = title_rule_audit.record_decision, user_rules.record_lever

    def decision(*args: typing.Any, **kwargs: typing.Any) -> None:
        order.append("decision")
        real_record(*args, **kwargs)

    def lever(*args: typing.Any, **kwargs: typing.Any) -> None:
        assert bench.conn.in_transaction  # one step with the change it records
        order.append("history")
        real_lever(*args, **kwargs)

    monkeypatch.setattr(config_loader, "_RULES_WRITE_LOCK", Lock())
    monkeypatch.setattr(title_rule_audit, "record_decision", decision)
    monkeypatch.setattr(user_rules, "record_lever", lever)
    assert (bench.narrow(seen).status if gate == "narrow" else bench.clear()) == "done"
    assert order == ["file", "decision", "history", "released"]


def test_a_rule_added_during_a_narrowing_is_not_lost(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = bench.seen()
    real = title_rule_audit.after_rule_narrowed
    added = threading.Thread(target=config_loader.add_prefilter_title_pattern, args=(r"\bline\s+cook\b",))
    waited: list[bool] = []

    def slow(*args: typing.Any, **kwargs: typing.Any) -> int:
        added.start()
        added.join(0.3)
        waited.append(added.is_alive())
        return real(*args, **kwargs)

    monkeypatch.setattr(title_rule_audit, "after_rule_narrowed", slow)
    assert bench.narrow(seen).status == "done"
    added.join(10)
    assert waited == [True]
    assert bench.exceptions() == (COMMUNITY,) and r"line\s+cook" in bench.path.read_text()
