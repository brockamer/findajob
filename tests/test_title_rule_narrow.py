"""#1537: which words set a flagged rule's good matches apart, and when there is no safe set."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import config_loader, title_rule_narrow
from findajob.title_rule_narrow import NoOffer, Offer, offers, pattern_word
from tests.conftest import init_test_db
from tests.title_rule_seed import seed_check, seed_decision

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=UTC)
PATTERN = r"\bdevelopment\s+director\b"
RULE = ("operator_added", PATTERN)


class Board:
    """Jobs the title rule hid, some of them checked."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.n = 0

    def job(
        self,
        title: str,
        score: int | None = None,
        *,
        rule: tuple[str, str] = RULE,
        company: str = "Example Corp",
        location: str = "Denver, CO",
        at: datetime | None = None,
        created: datetime | None = None,
        scored_by: str = "prefilter_stage1",
        relevance: int = 1,
        dupe_of: str = "",
    ) -> str:
        self.n += 1
        job_id = f"job{self.n}"
        self.conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, stage, relevance_score, "
            "scored_by, dupe_of, created_at) VALUES (?, ?, ?, ?, ?, ?, 'test', 'scored', ?, ?, ?, ?)",
            (
                job_id,
                f"fp-{job_id}",
                f"https://example.com/{job_id}",
                title,
                company,
                location,
                relevance,
                scored_by,
                dupe_of,
                (created or NOW - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        self.conn.commit()
        if score is not None:
            seed_check(self.conn, job_id, rule, score, at or NOW - timedelta(days=1))
        return job_id

    def good(self, title: str, **over: object) -> str:
        return self.job(title, 8, **over)  # type: ignore[arg-type]

    def low(self, title: str, **over: object) -> str:
        return self.job(title, 2, **over)  # type: ignore[arg-type]

    def others(self, *titles: str) -> None:
        for title in titles or ("Development Director, Events", "Development Director, Major Gifts"):
            self.job(title)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "t.db"
    init_test_db(path)
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


@pytest.fixture
def board(conn: sqlite3.Connection) -> Board:
    return Board(conn)


def offer_for(board: Board, exceptions: tuple[str, ...] = (), rule: tuple[str, str] = RULE) -> Offer | NoOffer:
    return offers(board.conn, [rule], {rule: exceptions} if exceptions else {}, now=NOW)[rule]


def words(board: Board, **kwargs: object) -> tuple[str, ...]:
    result = offer_for(board, **kwargs)  # type: ignore[arg-type]
    assert isinstance(result, Offer), result
    return result.words


def passes(offer: Offer, title: str) -> bool:
    return any(config_loader.title_pattern_matches(p, title) for p in offer.patterns)


NONE = NoOffer()


def test_the_worked_example(board: Board) -> None:
    board.good("Community Development Director")
    board.good("Community Housing Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    result = offer_for(board)
    assert isinstance(result, Offer)
    assert result.words == ("community", "housing")
    assert result.patterns == (r"\bcommunitys?\b", r"\bhousings?\b")
    assert result.id == title_rule_narrow.exceptions_id(result.patterns) and len(result.id) == 16
    for variant in (
        "Senior Community Development Director",
        "Development Director - HOUSING",
        "Development Director (communities)",
        "Development Director, Housings and Shelter",
    ):
        assert passes(result, variant) == ("communities" not in variant), variant
    assert not passes(result, "Development Director, Annual Giving")


@pytest.mark.parametrize(
    ("written", "pattern", "also"),
    [
        ("Grants", r"\bgrant(?:s)?\b", "Grant Development Director"),
        ("Grant", r"\bgrants?\b", "Grants Development Director"),
        ("Fitness", r"\bfitness\b", "Fitness Development Director II"),
        ("Gas", r"\bga(?:s)?\b", "Gas Development Director II"),
    ],
)
def test_a_final_s_is_optional(board: Board, written: str, pattern: str, also: str) -> None:
    board.good(f"{written} Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    result = offer_for(board)
    assert isinstance(result, Offer)
    assert result.patterns == (pattern,) and result.words == (written.lower(),)
    assert passes(result, also)


@pytest.mark.parametrize(
    ("written", "shorter"),
    [("News", "New"), ("Ins", "In"), ("Ors", "Or"), ("Nows", "Now"), ("Xs", "X")],
)
def test_the_s_stays_when_the_word_without_it_is_dropped_or_too_short(board: Board, written: str, shorter: str) -> None:
    board.good(f"{written} Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    result = offer_for(board)
    assert isinstance(result, Offer)
    assert result.patterns == (rf"\b{written.lower()}\b",) and result.words == (written.lower(),)
    assert pattern_word(result.patterns[0]) == written.lower()
    assert passes(result, f"{written} Development Director II")
    assert not passes(result, f"{shorter} Development Director")


def test_two_spellings_that_match_the_same_are_kept_once(board: Board) -> None:
    board.good("Grant Development Director")
    board.good("Grants Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    result = offer_for(board)
    assert isinstance(result, Offer) and result.patterns == (r"\bgrants?\b",)


@pytest.mark.parametrize(
    ("pattern", "word"),
    [
        (r"\bcommunity\b", "community"),
        (r"\bgrants?\b", "grant"),
        (r"\bgrant(?:s)?\b", "grants"),
        (r"\bfitness\b", "fitness"),
        (r"\bas\b", "as"),
        (r"\bO'Brien\b", None),
        (r"\bfood\s+bank\b", None),
        (r"community", None),
        (r"\bb2b\b", None),
    ],
)
def test_the_plain_word_is_read_back(pattern: str, word: str | None) -> None:
    assert pattern_word(pattern) == word


@pytest.mark.parametrize(
    "title",
    [
        "Development Director",
        "Development Director, Denver",
        "Example Development Director",
        "Development Director II (Remote, Full Time)",
        "B2B Development Director",
    ],
)
def test_no_offer_when_nothing_sets_the_good_title_apart(board: Board, title: str) -> None:
    board.good("Community Development Director")
    board.good(title)
    board.low("Development Director, Annual Giving")
    board.others()
    assert offer_for(board) == NONE


def test_seniority_is_offered_only_when_no_other_word_is_left(board: Board) -> None:
    board.good("Senior Community Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    assert words(board) == ("community",)
    board.good("Lead Development Director")
    assert words(board) == ("community", "lead")


def test_words_on_the_always_drop_list_are_never_offered(board: Board) -> None:
    dropped = " ".join(sorted(title_rule_narrow.ALWAYS_DROPPED))
    board.good(f"Community Development Director {dropped}")
    board.low("Development Director, Annual Giving")
    board.others()
    assert words(board) == ("community",)


def test_a_word_from_an_alternative_no_title_hit_is_never_offered(board: Board) -> None:
    rule = ("operator_added", r"\bsales|account executive\b")
    board.good("Community Sales Executive", rule=rule)
    board.low("Sales Trainee", rule=rule)
    board.others("Sales Clerk", "Sales Agent", "Sales Host")
    assert words(board, rule=rule) == ("community",)


def test_a_word_the_rule_matched_is_never_offered_even_if_not_written_in_it(board: Board) -> None:
    rule = ("operator_added", r"\bdevelop\w+\b")
    board.good("Community Developer", rule=rule)
    board.low("Development Officer, Annual Giving", rule=rule)
    board.others("Development Clerk", "Development Agent", "Development Host")
    assert words(board, rule=rule) == ("community",)


def test_a_rule_word_plus_s_is_never_offered_but_a_longer_word_is(board: Board) -> None:
    rule = ("operator_added", r"\bintern\b")
    board.good("International Intern Interns", rule=rule)
    board.low("Intern, Mailroom", rule=rule)
    board.others("Intern, Events", "Intern, Archive")
    assert words(board, rule=rule) == ("international",)


def test_a_word_from_a_low_title_is_never_offered(board: Board) -> None:
    board.good("Community Giving Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    assert words(board) == ("community",)


def test_no_offer_when_the_final_pattern_lets_a_low_title_through(board: Board) -> None:
    board.good("Grant Development Director")
    board.low("Development Director, Grants")
    board.others()
    assert offer_for(board) == NONE


def test_no_offer_without_a_low_title(board: Board) -> None:
    board.good("Community Development Director")
    board.good("Community Development Director II")
    board.others()
    assert offer_for(board) == NONE


def test_no_offer_without_another_hidden_job(board: Board) -> None:
    board.good("Community Development Director")
    low = board.low("Development Director, Annual Giving")
    board.conn.execute("UPDATE jobs SET scored_by = 'llm' WHERE id = ?", (low,))
    assert offer_for(board) == NONE


def test_the_rule_must_keep_hiding_more_than_half_of_the_other_jobs(board: Board) -> None:
    board.good("Community Development Director")
    board.good("Community Development Director II")  # the checked good ones are not counted
    board.low("Development Director, Annual Giving")
    board.job("Community Development Director III")
    assert offer_for(board) == NONE  # one of two
    board.job("Development Director, Events")
    assert words(board) == ("community",)  # one of three


@pytest.mark.parametrize(
    "not_hidden",
    [
        {"created": NOW - timedelta(days=91)},
        {"scored_by": "llm"},
        {"relevance": 2},
        {"dupe_of": "job1"},
    ],
)
def test_only_recent_title_rule_rejects_count_as_hidden(board: Board, not_hidden: dict) -> None:
    board.good("Community Development Director")
    board.low("Development Director, Annual Giving", created=NOW - timedelta(days=91))
    board.job("Development Director, Events", **not_hidden)
    board.job("Office Manager")
    assert offer_for(board) == NONE


def test_only_the_newest_hidden_jobs_of_a_rule_are_read(board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(title_rule_narrow, "HIDDEN_JOBS_READ", 1)
    board.good("Community Development Director", created=NOW - timedelta(days=5))
    board.low("Development Director, Annual Giving", created=NOW - timedelta(days=5))
    board.job("Development Director, Events", created=NOW - timedelta(days=1))
    board.job("Community Development Director III", created=NOW - timedelta(days=9))
    assert words(board) == ("community",)


def test_a_rule_that_matches_often_does_not_use_up_the_reads_of_another(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(title_rule_narrow, "HIDDEN_JOBS_READ", 2)
    often = ("operator_added", r"\bfield\s+officer\b")
    for rule, name, age in ((often, "Field Officer", 1), (RULE, "Development Director", 20)):
        when = NOW - timedelta(days=age)
        board.good(f"Community {name}", rule=rule, created=when)
        board.low(f"{name}, Annual Giving", rule=rule, created=when)
        for n in range(3):
            board.job(f"{name}, Events {n}", created=when)
    result = offers(board.conn, [often, RULE], {}, now=NOW)
    assert all(isinstance(r, Offer) for r in result.values()), result


def test_the_hidden_jobs_looked_at_are_bounded_in_total(board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    board.good("Community Development Director", created=NOW - timedelta(days=5))
    board.low("Development Director, Annual Giving", created=NOW - timedelta(days=5))
    board.job("Development Director, Events", created=NOW - timedelta(days=9))
    board.job("Office Manager", created=NOW - timedelta(days=1))
    assert words(board) == ("community",)
    # Only the newest job is looked at, and the rule does not match it.
    monkeypatch.setattr(title_rule_narrow, "HIDDEN_JOBS_SCANNED", 1, raising=False)
    assert offer_for(board) == NONE


def test_more_than_eight_words_still_give_an_offer(board: Board) -> None:
    extra = ["arts", "youth", "rural", "health", "science", "library", "museum", "theatre", "garden", "harbor"]
    for word in extra:
        board.good(f"{word.title()} Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    assert words(board) == tuple(sorted(extra))


def test_a_job_whose_latest_check_is_low_is_not_a_good_title(board: Board) -> None:
    board.good("Community Development Director")
    changed = board.job("Housing Development Director", 8, at=NOW - timedelta(days=3))
    seed_check(board.conn, changed, RULE, 2, NOW - timedelta(days=2))
    board.others()
    assert words(board) == ("community",)


def test_checks_before_the_last_decision_are_not_good_but_old_low_ones_still_count(board: Board) -> None:
    board.job("Housing Development Director", 8, at=NOW - timedelta(days=200))
    board.job("Development Director, Annual Giving", 2, at=NOW - timedelta(days=200))
    seed_decision(board.conn, RULE, "kept", NOW - timedelta(days=100))
    board.others()
    assert offer_for(board) == NONE
    board.good("Community Annual Development Director")
    assert words(board) == ("community",)


def test_an_already_narrowed_rule_offers_only_new_words(board: Board) -> None:
    board.good("Community Development Director")
    board.good("Housing Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    current = (r"\bcommunitys?\b",)
    result = offer_for(board, current)
    assert isinstance(result, Offer)
    assert result.words == ("housing",) and result.patterns == (r"\bhousings?\b",)
    assert result.id == title_rule_narrow.exceptions_id([*current, *result.patterns])
    assert result.id != title_rule_narrow.exceptions_id(result.patterns)


def test_a_job_an_exception_already_lets_through_is_not_counted_as_hidden(board: Board) -> None:
    board.good("Housing Development Director")
    board.low("Development Director, Annual Giving")
    board.job("Housing Development Director II")
    board.job("Community Development Director, Events")  # not hidden any more, so it cannot dilute the share
    assert offer_for(board, (r"\bcommunitys?\b",)) == NONE  # one of the two still hidden would pass


def test_the_offer_id_ignores_order_and_repeats() -> None:
    assert title_rule_narrow.exceptions_id(["b", "a", "b"]) == title_rule_narrow.exceptions_id(["a", "b"])


def test_a_rule_that_already_lets_every_good_title_through_says_so(board: Board) -> None:
    board.good("Community Development Director")
    board.others()
    assert offer_for(board, (r"\bcommunity\b",)) == NoOffer(already_let_through=True)


def test_a_suggested_rule_with_no_checks_has_no_offer(board: Board) -> None:
    assert offer_for(board) == NONE


def _statements(board: Board, rules: list[tuple[str, str]]) -> list[str]:
    seen: list[str] = []
    board.conn.set_trace_callback(seen.append)
    try:
        offers(board.conn, rules, {}, now=NOW)
    finally:
        board.conn.set_trace_callback(None)
    return seen


def test_the_hidden_jobs_are_not_read_when_the_words_already_fail(board: Board) -> None:
    board.good("Development Director")
    board.low("Development Director, Annual Giving")
    board.others()
    assert len(_statements(board, [RULE])) == 1


@pytest.mark.parametrize("count", [3, 60])
def test_the_number_of_statements_does_not_grow_with_the_rules(board: Board, count: int) -> None:
    rules = []
    for i in range(count):
        rule = ("operator_added", rf"\brole{'x' * i}end\b")
        title = f"role{'x' * i}end"
        board.good(f"Community {title}", rule=rule)
        board.low(f"Annual {title}", rule=rule)
        board.job(f"Events {title}")
        board.job(f"Archive {title}")
        rules.append(rule)
    assert len(_statements(board, rules)) == 2
    assert all(isinstance(r, Offer) for r in offers(board.conn, rules, {}, now=NOW).values())


def test_no_rules_reads_nothing(board: Board) -> None:
    assert _statements(board, []) == []
