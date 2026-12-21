import sqlite3

import pytest

from findajob.web import all_jobs
from findajob.web import all_jobs_bulk as B


@pytest.fixture
def db():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (fingerprint TEXT, title TEXT, synthetic INTEGER)")
    for fp in "abcdefg":
        synthetic = fp == "g"
        title = ("[SPEC] " if synthetic else "") + f"Role {fp.upper()}"
        con.execute("INSERT INTO jobs VALUES (?,?,?)", (fp, title, int(synthetic)))
    return con


@pytest.mark.parametrize(
    ("pair", "one", "many"),
    [
        (B.RESULT["pass"], "Passed on 1 job.", "Passed on 3 jobs."),
        (B.RESULT["later"], "Moved 1 job to Later.", "Moved 3 jobs to Later."),
        (B.RESULT["archive"], "Archived 1 job.", "Archived 3 jobs."),
        (B.RESULT["withdrew"], "Marked 1 job as withdrawn.", "Marked 3 jobs as withdrawn."),
        (B.RESULT["unarchive"], "Brought back 1 job.", "Brought back 3 jobs."),
        (B.RESULT["applied"], "Marked 1 job as applied.", "Marked 3 jobs as applied."),
        (B.ALREADY, "1 was already there.", "3 were already there."),
        (
            B.BUSY,
            "1 not changed because findajob is busy right now. Try again in a minute.",
            "3 not changed because findajob is busy right now. Try again in a minute.",
        ),
    ],
)
def test_count_words_has_a_singular_and_a_plural(pair, one, many):
    assert B.count_words(1, *pair) == one and B.count_words(3, *pair) == many


def test_no_count_reads_1_jobs():
    for pair in [*B.RESULT.values(), B.BUSY, B.ALREADY]:
        for n in range(0, 13):
            assert "1 jobs" not in B.count_words(n, *pair) or n != 1


def test_the_view_table_is_the_spec_table_for_all_sixteen_views():
    assert B.VIEW_ACTIONS == {
        **dict.fromkeys(("all", "ready"), ("applied", "later", "pass", "archive")),
        **dict.fromkeys(("new", "check", "fair", "weak"), ("later", "pass", "archive")),
        **dict.fromkeys(("later", "backup"), ("pass", "archive")),
        **dict.fromkeys(("applied", "interviewing", "offer"), ("withdrew", "archive")),
        **dict.fromkeys(("you-passed", "they-passed", "withdrew"), ("archive",)),
        "archived": ("unarchive",),
        "researching": (),
    }
    assert set(B.VIEW_ACTIONS) == set(all_jobs.VIEW_IDS)


def test_labels_and_confirms():
    assert B.LABELS == {
        "later": "Later",
        "pass": "Pass ▾",
        "withdrew": "I withdrew",
        "archive": "Archive",
        "unarchive": "Bring back",
        "applied": "I applied",
    }
    assert B.CONFIRM == {
        "pass": 'Pass on {n} jobs as "{reason}"? findajob learns from each one.',
        "later": "Move {n} jobs to Later?",
        "archive": "Archive {n} jobs? You can bring them back from Archived.",
        "withdrew": "Mark {n} jobs as withdrawn?",
        "unarchive": "Bring back {n} jobs to your lists?",
        "applied": "Mark {n} jobs as applied?",
    }
    assert (B.YES, B.CANCEL, B.CLEAR, B.SELECT_SHOWN) == ("Yes, do it", "Cancel", "Clear", "Select all shown")
    assert B.select_all_in_view(60) == "Select all 60 in this view"


@pytest.mark.parametrize(
    ("action", "n", "needed"),
    [
        ("later", 10, False),
        ("later", 11, True),
        ("pass", 1, False),
        ("pass", 2, True),
        ("archive", 11, True),
        ("unarchive", 11, True),
    ],
)
def test_the_confirm_rule(action, n, needed):
    assert B.needs_confirm(action, n) is needed


def test_result_pairs_and_parse_round_trip():
    pairs = B.result_pairs("later", changed=2, already=1, skipped=["b", "c", "d", "e", "f", "g", "h"], busy=0)
    assert pairs == [
        ("bulk", "later"),
        ("bulk_n", "2"),
        ("bulk_already", "1"),
        ("bulk_skipped", "7"),
        ("bulk_skip", "b,c,d,e,f"),
    ]
    assert B.parse_result(dict(pairs)).pairs() == pairs
    assert B.result_pairs("over") == [("bulk", "over")]


@pytest.mark.parametrize(
    "params",
    [
        {"bulk": "evil", "bulk_n": "1"},
        {"bulk": "later"},
        {"bulk": "later", "bulk_n": "501"},
        {"bulk": "later", "bulk_n": "-1"},
        {"bulk": "later", "bulk_n": "1", "bulk_skipped": "abc"},
    ],
)
def test_a_crafted_result_shows_nothing(params):
    assert B.parse_result(params) is None


def test_a_malformed_skip_name_is_dropped_and_names_never_exceed_the_count():
    o = B.parse_result({"bulk": "later", "bulk_n": "0", "bulk_skipped": "1", "bulk_skip": "<x>,a,b"})
    assert o.named == ("a",)


def test_the_line(db):
    def line(**kw):
        return B.bulk_line(db, B.parse_result(dict(B.result_pairs(**kw))))

    assert line(code="pass", changed=1, skipped=[], busy=0) == "Passed on 1 job."
    assert line(code="later", changed=0, skipped=[], busy=0) == "No jobs changed."
    assert line(code="later", changed=2, skipped=["a"], busy=0) == (
        "Moved 2 jobs to Later. 1 skipped because it changed or findajob is working on it: Role A."
    )
    assert line(code="archive", changed=0, skipped=["a", "b"], busy=0) == (
        "No jobs changed. 2 skipped because they changed or findajob is working on them: Role A, Role B."
    )
    assert line(code="archive", changed=3, skipped=list("abcdefg"), busy=0) == (
        "Archived 3 jobs. 7 skipped because they changed or findajob is working on them: "
        "Role A, Role B, Role C, Role D, Role E… and 2 more."
    )
    assert line(code="over") == "You can change up to 500 jobs at once. Narrow the view and try again."
    assert line(code="later", changed=2, already=1, skipped=[], busy=0) == "Moved 2 jobs to Later. 1 was already there."
    assert line(code="later", changed=0, already=3, skipped=[], busy=0) == "No jobs changed. 3 were already there."
    assert line(code="later", changed=1, already=0, skipped=[], busy=2) == (
        "Moved 1 job to Later. 2 not changed because findajob is busy right now. Try again in a minute."
    )
    assert line(code="later", changed=1, already=0, skipped=[], busy=1).endswith(
        "1 not changed because findajob is busy right now. Try again in a minute."
    )


def test_a_synthetic_title_loses_its_prefix_and_missing_rows_fall_into_more(db):
    out = B.parse_result({"bulk": "later", "bulk_n": "0", "bulk_skipped": "2", "bulk_skip": "g,zz"})
    assert B.bulk_line(db, out) == (
        "No jobs changed. 2 skipped because they changed or findajob is working on them: Role G… and 1 more."
    )


def test_no_readable_title_drops_the_colon_part(db):
    out = B.parse_result({"bulk": "later", "bulk_n": "0", "bulk_skipped": "1", "bulk_skip": "zz"})
    assert B.bulk_line(db, out) == "No jobs changed. 1 skipped because it changed or findajob is working on it."


def test_a_long_crafted_skip_list_yields_at_most_five_names():
    skip = ",".join(["a", "b", "c", "d", "e", "f", "g"]) + "," * 1000
    o = B.parse_result({"bulk": "later", "bulk_n": "0", "bulk_skipped": "9", "bulk_skip": skip})
    assert o.named == ("a", "b", "c", "d", "e")
    o = B.parse_result({"bulk": "later", "bulk_n": "0", "bulk_skipped": "9", "bulk_skip": "," * 1000 + "a"})
    assert len(o.named) <= 5


def test_duplicate_skip_names_are_dropped_in_order():
    o = B.parse_result({"bulk": "later", "bulk_n": "0", "bulk_skipped": "3", "bulk_skip": "a,a,b"})
    assert o.named == ("a", "b")


def test_the_changed_code_round_trips_and_has_its_line() -> None:
    assert B.result_pairs("changed") == [("bulk", "changed")]
    outcome = B.parse_result({"bulk": "changed"})
    assert outcome is not None and outcome.code == "changed"
    assert B.LIST_CHANGED == "Nothing was done. The list has changed since you opened it. Check it and try again."


def test_the_list_digest_ignores_order_and_sees_a_new_job() -> None:
    assert B.list_digest(["b", "a"]) == B.list_digest(["a", "b"])
    assert B.list_digest(["a", "b"]) != B.list_digest(["a", "b", "c"])
    assert len(B.list_digest([])) == 16


def test_an_applied_batch_has_its_own_skip_sentence(db):
    """#1560: only "I applied" says "can't be marked as applied right now"; the other actions keep theirs."""
    one = B.BulkOutcome("applied", changed=1, skipped=1, named=("a",))
    assert B.bulk_line(db, one) == (
        "Marked 1 job as applied. 1 skipped because it can't be marked as applied right now: Role A."
    )
    many = B.BulkOutcome("applied", changed=1, skipped=7, named=tuple("abcde"))
    assert B.bulk_line(db, many) == (
        "Marked 1 job as applied. 7 skipped because they can't be marked as applied right now: "
        "Role A, Role B, Role C, Role D, Role E… and 2 more."
    )
    unnamed = B.BulkOutcome("applied", changed=0, skipped=2)
    assert B.bulk_line(db, unnamed) == "No jobs changed. 2 skipped because they can't be marked as applied right now."
    later = B.BulkOutcome("later", changed=1, skipped=1, named=("a",))
    assert "changed or findajob is working on it" in B.bulk_line(db, later)
