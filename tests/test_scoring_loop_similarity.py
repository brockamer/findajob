"""Title similarity for the #1337 shadow loop: tokens, IDF, cosine, neighbours."""

import math
from datetime import UTC, datetime

import pytest

from findajob import scoring_loop as sl

CORPUS = [
    "Data Analyst",
    "Senior Data Analyst",
    "Data Engineer",
    "Analytics Engineer",
    "Business Analyst",
    "Financial Analyst",
    "Technical Program Manager",
    "Technical Product Manager",
    "Program Manager",
    "Product Manager",
    "Project Manager",
    "Operations Manager",
    "Nurse Manager",
    "Charge Nurse",
    "Registered Nurse",
    "Nurse Practitioner",
    "Clinical Educator",
    "Electrician",
    "Master Electrician",
    "Maintenance Technician",
    "Field Service Technician",
    "HVAC Technician",
    "Teacher",
    "Special Education Teacher",
    "School Counselor",
    "Grant Writer",
    "Program Coordinator",
    "Operations Coordinator",
]


@pytest.fixture(scope="module")
def idf() -> dict[str, float]:
    table, n = sl.build_idf(CORPUS)
    assert n == len(CORPUS)
    return table


def _pair(a: str, b: str, idf: dict[str, float]) -> tuple[float, bool]:
    ta, tb = sl.tokenize_title(a), sl.tokenize_title(b)
    n = len(CORPUS)
    return (
        sl.cosine(ta, tb, idf, corpus_size=n),
        sl.is_neighbor(ta, tb, idf, 0.6, corpus_size=n),
    )


@pytest.mark.parametrize(
    ("a", "b", "cos", "neighbor"),
    [
        ("Senior Data Analyst", "Data Analyst", 0.74, True),
        ("Program Manager", "Technical Program Manager", 0.75, True),
        ("Technical Program Manager", "Technical Product Manager", 0.62, False),
        ("Data Analyst", "Data Engineer", 0.49, False),
        ("Nurse Manager", "Charge Nurse", 0.46, False),
        ("Manager", "Nurse Manager", 0.64, False),
        ("Electrician", "Master Electrician", 0.66, False),
    ],
)
def test_pinned_cosines_and_neighbours(a, b, cos, neighbor, idf):
    got_cos, got_nb = _pair(a, b, idf)
    assert got_cos == pytest.approx(cos, abs=0.005)
    assert got_nb is neighbor


def test_build_idf_formula():
    table, n = sl.build_idf(["Data Analyst", "Data Engineer", "Nurse"])
    assert n == 3
    # df(data) = 2, df(nurse) = 1

    assert table["data"] == pytest.approx(math.log(4 / 3) + 1)
    assert table["nurse"] == pytest.approx(math.log(4 / 2) + 1)


def test_unseen_token_has_df_zero_weight():
    table, n = sl.build_idf(["Data Analyst", "Nurse"])

    a = sl.tokenize_title("Quasar Analyst")
    b = sl.tokenize_title("Quasar")
    # An unseen token has df 0 and weighs ln(N + 1) + 1.
    w = math.log(n + 1) + 1
    expected = w * w / (math.sqrt(w * w + table["analyst"] ** 2) * math.sqrt(w * w))
    assert sl.cosine(a, b, table, corpus_size=n) == pytest.approx(expected)
    # The same weight reaches is_neighbor: {quasar} is contained in {quasar, analyst},
    # but a single-token subset must equal the other set, so it is not a neighbour.
    assert not sl.is_neighbor(a, b, table, 0.0, corpus_size=n)
    assert sl.is_neighbor(a, a, table, 1.0, corpus_size=n)


def test_corpus_size_is_required():
    table, n = sl.build_idf(["Data Analyst"])
    a = sl.tokenize_title("Data Analyst")
    with pytest.raises(TypeError):
        sl.cosine(a, a, table)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        sl.is_neighbor(a, a, table, 0.6)  # type: ignore[call-arg]


def test_non_english_letters_are_kept():
    assert sl.tokenize_title("Ingénieure Données") == frozenset({"ingénieure", "données"})


def test_digits_and_stopwords_dropped():
    assert sl.tokenize_title("Engineer 2 of the Data 3D") == frozenset({"engineer", "data", "3d"})
    assert sl.tokenize_title("2024") == frozenset()


def test_empty_sets_are_never_neighbours(idf):
    n = len(CORPUS)
    assert not sl.is_neighbor(frozenset(), frozenset(), idf, 0.6, corpus_size=n)
    assert not sl.is_neighbor(frozenset(), frozenset({"data"}), idf, 0.6, corpus_size=n)


def test_single_token_sets_neighbour_only_when_equal(idf):
    one = frozenset({"manager"})
    assert sl.is_neighbor(one, one, idf, 0.6, corpus_size=len(CORPUS))


def test_target_title_is_containment_against_a_line():
    lines = [sl.tokenize_title("Program Manager (hardware)")]
    assert sl.is_target_title(sl.tokenize_title("Program Manager"), lines)
    assert not sl.is_target_title(sl.tokenize_title("Program Director"), lines)
    assert not sl.is_target_title(frozenset(), lines)
    assert not sl.is_target_title(sl.tokenize_title("Program Manager"), [])


def test_company_matches_normalises_and_rejects_blank():
    assert sl.company_matches("  Riverbend   Clinic ", "riverbend clinic")
    assert not sl.company_matches("Riverbend Clinic", "Riverbend")
    assert not sl.company_matches("", "")
    assert not sl.company_matches("   ", "")
    assert not sl.company_matches("Northwind Analytics", "")


def test_normalize_key():
    assert sl.normalize_key("  Copperline\tUtilities  ") == "copperline utilities"


def test_parse_utc_forms():
    want = datetime(2026, 11, 29, 12, 30, 5, tzinfo=UTC)
    assert sl.parse_utc("2026-11-29 12:30:05") == want
    assert sl.parse_utc("2026-11-29T12:30:05") == want
    assert sl.parse_utc("2026-11-29T12:30:05Z") == want
    assert sl.parse_utc("2026-11-29T05:30:05-07:00") == want
    assert sl.parse_utc("2026-11-29T05:30:05-07:00").utcoffset().total_seconds() == 0


def test_parse_utc_lives_in_timeutil():
    from findajob.timeutil import parse_utc

    assert sl.parse_utc is parse_utc
    assert parse_utc("2026-11-29 12:30:05") == datetime(2026, 11, 29, 12, 30, 5, tzinfo=UTC)


def test_parse_utc_out_of_range_values_return_none():
    assert sl.parse_utc("0001-01-01T00:00:00+05:00") is None
    assert sl.parse_utc("9999-12-31T23:59:59-05:00") is None


def test_parse_utc_bad_values():
    assert sl.parse_utc("not a date") is None
    assert sl.parse_utc("") is None
    assert sl.parse_utc(None) is None
