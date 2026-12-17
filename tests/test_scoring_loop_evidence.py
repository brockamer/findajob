"""Evidence and the would-score for the #1337 shadow loop (pure, no database)."""

from datetime import UTC, datetime, timedelta

import pytest

from findajob import scoring_loop as sl

NOW = datetime(2026, 11, 29, tzinfo=UTC)
SCOPES = {"Skills Mismatch": "role", "Company Not a Fit": "company", "Other": "none"}
CORPUS = [
    "Grant Writer",
    "Senior Grant Writer",
    "Charge Nurse",
    "Field Service Technician",
    "Special Education Teacher",
    "Data Analyst",
    "Program Coordinator",
]


def days_ago(n: float) -> datetime:
    return NOW - timedelta(days=n)


def rej(job_id, title, company, reason="Skills Mismatch", age=0.0):
    at = None if age is None else days_ago(age)
    return sl.RejectRecord(job_id, title, company, reason, at)


def adv(job_id, title, company, age=0.0):
    at = None if age is None else days_ago(age)
    return sl.AdvanceRecord(job_id, title, company, at)


def history(rejects=(), advances=(), target_role_text=""):
    return sl.FeedbackHistory.from_records(rejects, advances, CORPUS, SCOPES, target_role_text, NOW)


def run(rejects=(), advances=(), *, base=8, title="Grant Writer", company="Riverbend Clinic", **kw):
    target_role_text = kw.pop("target_role_text", "")
    return sl.shadow_adjustment(title, company, base, history(rejects, advances, target_role_text), **kw)


def three_rejects():
    return [
        rej("r1", "Grant Writer", "Maple Grove Schools"),
        rej("r2", "Grant Writer", "Northwind Analytics"),
        rej("r3", "Grant Writer", "Copperline Utilities"),
    ]


# ---------------------------------------------------------------- status


def test_no_history():
    r = run()
    assert r.status == "no_history"
    assert r.would_score == r.base == 8
    assert r.delta == 0
    assert r.neighbors == ()


def test_no_history_when_only_none_scope_rejects():
    r = run([rej("r1", "Grant Writer", "Maple Grove Schools", reason="Other")])
    assert r.status == "no_history"


def test_no_match_on_unrelated_title():
    r = run([rej("r1", "Charge Nurse", "Maple Grove Schools")])
    assert r.status == "no_match"
    assert r.n == 0
    assert r.delta == 0


# ---------------------------------------------------------------- role thresholds


def test_two_role_rejects_lower_by_one():
    r = run(
        [
            rej("r1", "Grant Writer", "Maple Grove Schools"),
            rej("r2", "Grant Writer", "Northwind Analytics"),
        ]
    )
    assert r.n == 2
    assert r.role_r == pytest.approx(2.0)
    assert r.delta == -1
    assert r.would_score == 7
    assert r.status == "would_lower"


def test_three_role_rejects_lower_by_two():
    r = run(three_rejects())
    assert r.n == 3
    assert r.delta == -2
    assert r.would_score == 6


def test_advance_dilutes_share_below_threshold():
    r = run(three_rejects(), [adv("a1", "Grant Writer", "Riverbend Foundation")])
    assert r.share == pytest.approx(3 / 7)
    assert r.role_a == pytest.approx(1.0)
    assert r.delta == 0
    assert r.would_score == 8
    assert r.status == "below_threshold"


def test_one_reject_is_below_threshold():
    r = run([rej("r1", "Grant Writer", "Maple Grove Schools")])
    assert r.n == 1
    assert r.delta == 0
    assert r.status == "below_threshold"


# ---------------------------------------------------------------- counting and dating


def test_repost_rejected_three_times_is_one_key():
    r = run([rej(f"r{i}", "Grant Writer", "Maple Grove Schools", age=i) for i in range(3)])
    assert r.n == 1
    assert r.delta == 0


def test_exclude_job_id_drops_own_reject():
    rejects = [
        rej("self", "Grant Writer", "Riverbend Clinic"),
        rej("r2", "Grant Writer", "Northwind Analytics"),
    ]
    assert run(rejects).n == 2
    r = run(rejects, exclude_job_id="self")
    assert r.n == 1
    assert r.delta == 0


def test_exclude_job_id_drops_own_advance():
    r = run(
        three_rejects(),
        [adv("self", "Grant Writer", "Riverbend Clinic")],
        exclude_job_id="self",
    )
    assert r.role_a == 0.0
    assert r.delta == -2


def test_latest_act_advance_then_reject_counts_as_reject():
    r = run(
        [rej("r1", "Grant Writer", "Maple Grove Schools", age=1)],
        [adv("a1", "Grant Writer", "Maple Grove Schools", age=10)],
    )
    assert r.n == 1
    assert r.role_a == 0.0


def test_latest_act_reject_then_advance_counts_as_advance():
    r = run(
        [rej("r1", "Grant Writer", "Maple Grove Schools", age=10)],
        [adv("a1", "Grant Writer", "Maple Grove Schools", age=1)],
    )
    assert r.n == 0
    assert r.role_a > 0.0


def test_decay_at_two_half_lives():
    r = run([rej("r1", "Grant Writer", "Maple Grove Schools", age=360)])
    assert r.role_r == pytest.approx(0.25)


def test_future_record_does_not_exceed_full_weight():
    r = run([rej("r1", "Grant Writer", "Maple Grove Schools", age=-5)])
    assert r.role_r == pytest.approx(1.0)


def test_record_without_timestamp_is_skipped():
    skipped = sl.RejectRecord("r9", "Grant Writer", "Maple Grove Schools", "Skills Mismatch", None)
    r = sl.shadow_adjustment("Grant Writer", "Riverbend Clinic", 8, history([skipped]))
    assert r.status == "no_history"
    assert r.n == 0


# ---------------------------------------------------------------- target cap


def test_target_title_caps_role_drop_at_one():
    text = "Grant Writer (federal programs)\n"
    r = run(three_rejects(), target_role_text=text)
    assert r.target_role_cap is True
    assert r.delta == -1
    assert r.would_score == 7


def test_target_title_with_advance_gets_no_drop():
    text = "Grant Writer (federal programs)\n"
    r = run(three_rejects(), [adv("a1", "Grant Writer", "Riverbend Foundation")], target_role_text=text)
    assert r.target_role_cap is True
    assert r.delta == 0


def test_non_target_title_is_not_capped():
    r = run(three_rejects(), target_role_text="Charge Nurse\n")
    assert r.target_role_cap is False
    assert r.delta == -2


# ---------------------------------------------------------------- company


def _company_rejects():
    return [
        rej("c1", "Data Analyst", "Copperline Utilities", reason="Company Not a Fit"),
        rej("c2", "Charge Nurse", "Copperline Utilities", reason="Company Not a Fit"),
    ]


def test_company_rejects_lower_by_two():
    r = run(_company_rejects(), company="Copperline Utilities")
    assert r.company_c == pytest.approx(2.0)
    assert r.company_n == 2
    assert r.delta == -2
    assert r.would_score == 6


def test_company_match_is_case_and_space_insensitive():
    r = run(_company_rejects(), company="  copperline   UTILITIES ")
    assert r.company_n == 2


def test_company_advance_cancels_company_drop():
    r = run(
        _company_rejects(),
        [adv("a1", "Field Service Technician", "Copperline Utilities")],
        company="Copperline Utilities",
    )
    assert r.company_c == 0.0
    assert r.delta == 0
    assert r.status == "below_threshold"


def test_company_rejects_elsewhere_do_not_count():
    r = run(_company_rejects(), company="Riverbend Clinic")
    assert r.company_n == 0
    assert r.status == "no_match"


def test_single_company_reject_lowers_by_one_when_recent():
    # C = 1.0 >= 0.75 -> -1
    r = run(
        [rej("c1", "Data Analyst", "Copperline Utilities", reason="Company Not a Fit")],
        company="Copperline Utilities",
    )
    assert r.company_c == pytest.approx(1.0)
    assert r.delta == -1


# ---------------------------------------------------------------- caps and floors


def _both_minus_two():
    return three_rejects() + [
        rej("c1", "Data Analyst", "Riverbend Clinic", reason="Company Not a Fit"),
        rej("c2", "Charge Nurse", "Riverbend Clinic", reason="Company Not a Fit"),
    ]


def test_total_drop_capped_at_two():
    r = run(_both_minus_two())
    assert r.delta == -2
    assert r.would_score == 6


@pytest.mark.parametrize("base,expected", [(3, 2), (2, 2), (1, 1)])
def test_floor(base, expected):
    r = run(_both_minus_two(), base=base)
    assert r.would_score == expected
    assert r.delta == expected - base


def test_high_score_keeps_floor_seven():
    r = run(_both_minus_two(), base=9, params=sl.LoopParams(max_total_drop=5))
    assert r.would_score == 7
    assert r.delta == -2


# ---------------------------------------------------------------- ignored reasons


def test_none_scope_and_unknown_reasons_contribute_nothing():
    rejects = [
        rej("r1", "Grant Writer", "Maple Grove Schools", reason="Other"),
        rej("r2", "Grant Writer", "Northwind Analytics", reason="Unheard Of Label"),
        rej("r3", "Grant Writer", "Copperline Utilities", reason="Other"),
    ]
    r = run(rejects)
    assert r.n == 0
    assert r.company_n == 0
    assert r.delta == 0
    assert r.status == "no_history"


# ---------------------------------------------------------------- neighbours, digest, evidence


def test_neighbors_rejects_first_then_advances_and_capped():
    rejects = [rej(f"r{i}", "Grant Writer", f"Company {i}", age=i) for i in range(1, 8)]
    r = run(rejects, [adv("a1", "Grant Writer", "Riverbend Foundation", age=0.5)])
    assert len(r.neighbors) == 5
    # an advance never displaces a reject, however young it is
    assert [n.kind for n in r.neighbors] == ["reject"] * 5
    assert [n.age_days for n in r.neighbors] == [1, 2, 3, 4, 5]
    assert all(n.reason == "Skills Mismatch" for n in r.neighbors)


def test_neighbors_advances_follow_the_rejects_youngest_first():
    rejects = [rej(f"r{i}", "Grant Writer", f"Company {i}", age=10 * i) for i in range(1, 3)]
    advances = [adv("a1", "Grant Writer", "Riverbend Foundation", age=9), adv("a2", "Grant Writer", "Eastgate", age=3)]
    r = run(rejects, advances)
    assert [n.kind for n in r.neighbors] == ["reject", "reject", "advance", "advance"]
    assert [n.age_days for n in r.neighbors] == [10, 20, 3, 9]
    assert all(n.reason is None for n in r.neighbors if n.kind == "advance")


def test_advance_in_role_and_company_evidence_appears_once():
    r = run(
        [rej("c1", "Data Analyst", "Copperline Utilities", reason="Company Not a Fit")],
        [adv("a1", "Grant Writer", "Copperline Utilities", age=2)],
        company="Copperline Utilities",
    )
    advances = [n for n in r.neighbors if n.kind == "advance"]
    assert len(advances) == 1
    assert r.role_a > 0.0


def test_deterministic_and_digest_changes_with_evidence():
    rejects = three_rejects()
    a = run(rejects)
    b = run(list(reversed(rejects)))
    assert a == b
    assert len(a.key_digest) == 16
    c = run(rejects[:2])
    assert c.key_digest != a.key_digest


def test_digest_changes_when_only_a_reject_reason_changes():
    scopes = {**SCOPES, "Not relevant": "role"}

    def digest(reason):
        rejects = [
            rej("r1", "Grant Writer", "Maple Grove Schools", reason=reason),
            rej("r2", "Grant Writer", "Northwind Analytics"),
        ]
        hist = sl.FeedbackHistory.from_records(rejects, (), CORPUS, scopes, "", NOW)
        return sl.shadow_adjustment("Grant Writer", "Riverbend Clinic", 8, hist).key_digest

    assert digest("Skills Mismatch") != digest("Not relevant")
    assert digest("Skills Mismatch") == digest("Skills Mismatch")


def test_evidence_shape_and_rounding():
    r = run(three_rejects(), [adv("a1", "Grant Writer", "Riverbend Foundation")])
    ev = r.evidence(NOW, mode="shadow")
    assert list(ev) == [
        "v",
        "mode",
        "status",
        "base",
        "would_score",
        "delta",
        "role",
        "tier1_floor",
        "company",
        "neighbors",
        "corpus_size",
        "key_digest",
        "computed_at",
    ]
    assert ev["v"] == "outcome-v2" == sl.LOOP_VERSION
    assert ev["mode"] == "shadow"
    assert ev["status"] == "below_threshold"
    assert ev["role"] == {"R": 3.0, "A": 1.0, "share": 0.429, "n": 3, "target_role_cap": False}
    assert ev["company"] == {"C": 0.0, "n": 0}
    assert ev["corpus_size"] == len(CORPUS)
    assert ev["computed_at"] == NOW.isoformat()
    assert len(ev["neighbors"]) == 4
    assert set(ev["neighbors"][0]) == {"title", "company", "reason", "kind", "age_days", "outcome"}


def test_evidence_is_json_serialisable():
    import json

    json.dumps(run(three_rejects()).evidence(NOW, mode="shadow"))


def test_from_records_builds_target_lines_and_idf():
    h = history(target_role_text="Grant Writer\n\n   \n(and) 2024\nCharge Nurse\n")
    assert h.corpus_size == len(CORPUS)
    assert frozenset({"grant", "writer"}) in h.target_lines
    assert frozenset({"charge", "nurse"}) in h.target_lines
    assert all(line for line in h.target_lines)
    assert h.now == NOW


# ---------------------------------------------------------------- Tier 1 floor (#1391)


def _tier1_two_drop(base, tier1):
    rejects = [rej(f"r{i}", "Grant Writer", f"Co{i}") for i in range(3)]
    return run(rejects, base=base, tier1=tier1)


def test_tier1_base_7_floors_at_6():
    r = _tier1_two_drop(7, True)
    assert r.would_score == 6 and r.tier1_floor is True
    assert r.delta == -1 and r.status == "would_lower"


def test_tier1_base_8_floors_at_6():
    assert _tier1_two_drop(8, True).would_score == 6


def test_tier1_base_5_stays_5():
    r = _tier1_two_drop(5, True)
    assert r.would_score == 5 and r.tier1_floor is True
    assert r.status == "below_threshold" and r.delta == 0


def test_non_tier1_base_7_drops_to_5():
    r = _tier1_two_drop(7, False)
    assert r.would_score == 5 and r.tier1_floor is False


def test_tier1_default_off_keeps_v1_equivalence():
    assert (
        _tier1_two_drop(7, False).would_score
        == run([rej(f"r{i}", "Grant Writer", f"Co{i}") for i in range(3)], base=7).would_score
    )


def test_evidence_writes_mode_and_flag():
    ev = _tier1_two_drop(7, True).evidence(NOW, mode="on")
    assert ev["mode"] == "on" and ev["tier1_floor"] is True


def test_is_tier1_matching():
    assert sl.is_tier1("Acme Inc", ["Acme"])
    assert not sl.is_tier1("GreenApple", ["Apple"])
    assert not sl.is_tier1("", ["Acme"])
    assert not sl.is_tier1("  ", ["Acme"])
    assert not sl.is_tier1("Acme", [])
    assert not sl.is_tier1("Acme", [""])


def test_is_tier1_matches_an_identical_name_that_ends_in_punctuation():
    assert sl.is_tier1("Mason Works!", ["Mason Works!"])
    assert sl.is_tier1("  mason   WORKS! ", ["Mason Works!"])  # casefold and whitespace only
    assert not sl.is_tier1("Stonemason Works!", ["Mason Works!"])
