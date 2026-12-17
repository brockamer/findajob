"""Outcome weights in shadow_adjustment (#1338, spec 11.2 and 11.3). Pure: no database."""

from __future__ import annotations

import hashlib
import json
import random
from datetime import UTC, datetime, timedelta

import pytest

from findajob import scoring_loop as sl
from findajob.outcomes import OutcomeRecord

NOW = datetime(2026, 11, 29, tzinfo=UTC)
SCOPES = {"Skills Mismatch": "role", "Company Not a Fit": "company"}
CORPUS = [
    "Widget Program Lead",
    "Senior Widget Program Lead",
    "Gadget Analyst",
    "Sprocket Technician",
    "Field Service Technician",
    "Data Analyst",
    "Program Coordinator",
]
J = ("Widget Program Lead", "Globex", 8)
V1 = sl.LoopParams(w_interview=1, w_offer=1, w_interview_rejected=1, date_by_outcome=False)
COMPANIES = ["Initech", "Vandelay", "Hooli", "Wonka", "Umbrella", "Stark", "Wayne", "Oscorp", "Cyberdyne", "Soylent"]


def days_ago(n: float) -> datetime:
    return NOW - timedelta(days=n)


def rej(job_id, title, company, reason="Skills Mismatch", age=0.0):
    return sl.RejectRecord(job_id, title, company, reason, days_ago(age))


def adv(job_id, age, title="Widget Program Lead", company="Acme"):
    return sl.AdvanceRecord(job_id, title, company, days_ago(age))


def O(job_id, kind, age, after=False, title="Widget Program Lead", company="Acme"):  # noqa: E743
    return OutcomeRecord(job_id, title, company, kind, days_ago(age), after)


def fresh_rejects(count, title="Widget Program Lead"):
    names = [f"{c}{i}" for i, c in enumerate(COMPANIES * 2)]
    return [rej(f"r{i}", title, names[i]) for i in range(count)]


def run(rejects, advances, outcomes, *, job=J, target="", params=None, exclude=None):
    hist = sl.FeedbackHistory.from_records(rejects, advances, CORPUS, SCOPES, target, NOW, outcomes=outcomes)
    kw = {} if params is None else {"params": params}
    return sl.shadow_adjustment(job[0], job[1], job[2], hist, exclude_job_id=exclude, **kw)


def both(*a, **kw):
    return run(*a, **kw), run(*a, params=V1, **kw)


# ---- the cases of spec 11.3, as (rejects, advances, outcomes, kwargs) ----------------------------


def case_a():
    return fresh_rejects(4), [adv("a1", 360)], [O("a1", "interview", 360)], {}


def case_b():
    return fresh_rejects(13), [adv("a1", 0)], [O("a1", "interview", 0)], {}


def case_c():
    return fresh_rejects(4), [adv("a1", 540)], [O("a1", "interview", 180)], {}


def case_d():
    rejects = [
        rej("c1", "Gadget Analyst", "Acme", reason="Company Not a Fit"),
        rej("c2", "Sprocket Technician", "Acme", reason="Company Not a Fit"),
    ]
    advances = [adv("a2", 360, title="Field Service Technician")]
    outcomes = [O("a2", "interview", 360, title="Field Service Technician")]
    return rejects, advances, outcomes, {"job": ("Data Analyst", "Acme", 8)}


def case_d_interview_rejected():
    rejects, advances, outcomes, kw = case_d()
    outcomes = [*outcomes, O("a2", "employer_rejection", 300, True, title="Field Service Technician")]
    return rejects, advances, outcomes, kw


def case_e():
    rejects, advances, outcomes, kw = case_a()
    return rejects, advances, [*outcomes, O("a1", "employer_rejection", 300, True)], kw


def case_f():
    return fresh_rejects(4), [adv("a1", 360)], [O("a1", "employer_rejection", 300, False)], {}


def case_g():
    rejects, advances, outcomes, _ = case_a()
    return rejects, advances, outcomes, {"target": "Widget Program Lead\n"}


def case_offer():
    return fresh_rejects(13), [adv("a1", 0)], [O("a1", "offer", 0)], {}


ALL_CASES = [case_a, case_b, case_c, case_d, case_d_interview_rejected, case_e, case_f, case_g, case_offer]


# ---- parameters ----------------------------------------------------------------------------------


def test_default_outcome_constants():
    p = sl.LoopParams()
    assert p.w_interview == 2.0
    assert p.w_offer == 3.0
    assert p.w_interview_rejected == 1.5
    assert p.date_by_outcome is True


@pytest.mark.parametrize("field", ["w_interview", "w_offer", "w_interview_rejected"])
def test_a_weight_below_one_is_refused(field):
    with pytest.raises(ValueError):
        sl.LoopParams(**{field: 0.5})


@pytest.mark.parametrize("field", ["w_interview", "w_offer", "w_interview_rejected"])
def test_a_nan_weight_is_refused(field):
    with pytest.raises(ValueError):
        sl.LoopParams(**{field: float("nan")})


def test_weights_of_exactly_one_are_allowed():
    assert sl.LoopParams(w_interview=1, w_offer=1, w_interview_rejected=1).w_offer == 1


# ---- the cases -----------------------------------------------------------------------------------


def test_case_a_an_old_interview_keeps_a_weighted_advance():
    new, old = both(*case_a()[:3])
    assert new.role_a == pytest.approx(0.5, abs=0.001)
    assert new.share == pytest.approx(0.667, abs=0.001)
    assert (new.delta, new.status) == (0, "below_threshold")
    assert (old.delta, old.status) == (-1, "would_lower")
    assert old.role_a == pytest.approx(0.25, abs=0.001)


def test_case_b_many_rejects_against_a_fresh_interview():
    new, old = both(*case_b()[:3])
    assert new.delta == 0
    assert old.delta == -1


def test_case_b_offer_counts_more_than_interview():
    new, _ = both(*case_offer()[:3])
    assert new.delta == 0
    assert new.share == pytest.approx(13 / (13 + 4 * 3.0), abs=0.001)


def test_case_c_the_interview_date_freshens_an_old_advance():
    new, old = both(*case_c()[:3])
    assert new.delta == 0
    assert new.share == pytest.approx(0.5, abs=0.001)
    assert old.delta == -2


def test_case_c_prime_without_dating_the_weight_alone_gives_minus_one():
    rejects, advances, outcomes, _ = case_c()
    r = run(rejects, advances, outcomes, params=sl.LoopParams(date_by_outcome=False))
    assert r.delta == -1
    assert r.share == pytest.approx(0.8, abs=0.001)


def test_case_d_an_interview_at_the_company_offsets_the_company_reject():
    rejects, advances, outcomes, kw = case_d()
    new, old = both(rejects, advances, outcomes, **kw)
    assert new.company_c == pytest.approx(0.0)
    assert new.delta == 0
    assert old.company_c == pytest.approx(1.0, abs=0.001)
    assert old.delta == -1


def test_case_d_interview_rejected_counts_less_than_interview():
    rejects, advances, outcomes, kw = case_d_interview_rejected()
    new, old = both(rejects, advances, outcomes, **kw)
    assert new.company_c == pytest.approx(0.5, abs=0.001)
    assert new.delta == 0
    assert old.delta == -1


def test_case_e_rejection_after_interview_counts_a_little_less():
    new, old = both(*case_e()[:3])
    assert new.role_a == pytest.approx(0.375, abs=0.001)
    assert new.share == pytest.approx(4 / 5.5, abs=0.001)
    assert new.delta == 0
    assert old.delta == -1


def test_case_f_a_rejection_before_any_interview_changes_nothing():
    new, old = both(*case_f()[:3])
    assert new.delta == old.delta == -1
    assert new == run(fresh_rejects(4), [adv("a1", 360)], [])


def test_case_f_prime_without_the_advance_it_would_be_minus_two():
    assert run(fresh_rejects(4), [], [O("a1", "employer_rejection", 300, False)]).delta == -2


def test_case_g_a_target_title_is_inert_either_way():
    rejects, advances, outcomes, kw = case_g()
    new, old = both(rejects, advances, outcomes, **kw)
    assert new.delta == old.delta == 0
    assert new.target_role_cap


# ---- precedence, ignoring, excluding -------------------------------------------------------------


def _h_inputs(operator_reject_age):
    rejects = [*fresh_rejects(3), rej("r9", "Widget Program Lead", "Acme", age=operator_reject_age)]
    return rejects, [adv("a1", 30)], [O("a1", "interview", 10)]


def test_redating_can_let_an_interview_win_over_an_older_repost_reject():
    new, old = both(*_h_inputs(20))
    assert new.n == 3
    assert new.delta == 0
    assert old.n == 4
    assert old.delta == -2


def test_the_operators_later_reject_still_wins():
    new, old = both(*_h_inputs(5))
    assert new.n == old.n == 4


def test_an_outcome_with_no_advance_is_ignored():
    rejects = fresh_rejects(4)
    advances = [adv("a1", 360)]
    base = run(rejects, advances, [])
    assert run(rejects, advances, [O("ghost", "interview", 0), O("ghost", "offer", 0)]) == base


def test_exclude_job_id_drops_the_jobs_outcomes_too():
    rejects, advances, outcomes, _ = case_a()
    excluded = run(rejects, advances, outcomes, exclude="a1")
    assert excluded == run(rejects, [], [])
    assert excluded.role_a == 0


def test_a_newer_plain_repost_does_not_hide_an_older_interview():
    advances = [adv("a1", 5), adv("a2", 60)]
    outcomes = [O("a2", "interview", 50)]
    r = run(fresh_rejects(2), advances, outcomes)
    assert r.role_a == pytest.approx(2.0 * 0.5 ** (5 / 180.0), abs=0.001)


def test_same_time_advances_with_different_levels_are_deterministic():
    advances = [adv("a1", 30), adv("a2", 30)]
    outcomes = [O("a1", "interview", 30), O("a2", "offer", 30)]
    first = run(fresh_rejects(2), advances, outcomes)
    second = run(fresh_rejects(2), advances[::-1], outcomes[::-1])
    assert first == second
    assert first.role_a == pytest.approx(3.0 * 0.5 ** (30 / 180.0), abs=0.001)


def test_equal_weights_with_different_levels_still_tie_break_the_same_way():
    p = sl.LoopParams(w_interview=1.5)
    advances = [adv("a1", 30), adv("a2", 30)]
    outcomes = [O("a1", "interview", 30), O("a2", "employer_rejection", 30, True)]
    first = run(fresh_rejects(2), advances, outcomes, params=p)
    second = run(fresh_rejects(2), advances[::-1], outcomes[::-1], params=p)
    assert first == second


@pytest.mark.parametrize("case", ALL_CASES, ids=lambda c: c.__name__)
def test_outcome_weights_never_lower_more_than_v1(case):
    rejects, advances, outcomes, kw = case()
    new, old = both(rejects, advances, outcomes, **kw)
    assert new.delta >= old.delta


# ---- digest, evidence and version (Task 5) -------------------------------------------------------


def test_loop_version_is_outcome_v1():
    assert sl.LOOP_VERSION == "outcome-v2"
    rejects, advances, outcomes, _ = case_a()
    assert run(rejects, advances, outcomes).evidence(NOW, mode="shadow")["v"] == "outcome-v2"


def test_an_interview_changes_the_digest_even_when_the_delta_does_not():
    rejects, advances, outcomes, kw = case_g()
    with_interview = run(rejects, advances, outcomes, **kw)
    without = run(rejects, advances, [], **kw)
    assert with_interview.delta == without.delta == 0
    assert with_interview.key_digest != without.key_digest


def test_a_different_level_changes_the_digest():
    rejects, advances, _, kw = case_g()
    interview = run(rejects, advances, [O("a1", "interview", 360)], **kw)
    offer = run(rejects, advances, [O("a1", "offer", 360)], **kw)
    assert interview.key_digest != offer.key_digest


def test_a_re_dated_outcome_of_the_same_level_changes_the_digest():
    """#1409: an interview undone and entered again later keeps its level but not its date."""
    rejects, advances, _, kw = case_g()
    first = run(rejects, advances, [O("a1", "interview", 100)], **kw)
    again = run(rejects, advances, [O("a1", "interview", 50)], **kw)
    assert first.key_digest != again.key_digest


def test_a_re_dated_outcome_on_the_same_day_changes_the_digest():
    """Codex on #1412: undone and entered again hours later, on the same UTC date."""
    rejects, advances, _, kw = case_g()
    first = run(rejects, advances, [O("a1", "interview", 100.0)], **kw)
    again = run(rejects, advances, [O("a1", "interview", 99.9)], **kw)
    assert first.key_digest != again.key_digest


def test_the_same_outcome_keeps_the_digest():
    rejects, advances, _, kw = case_g()
    a = run(rejects, advances, [O("a1", "interview", 100)], **kw)
    b = run(rejects, advances, [O("a1", "interview", 100)], **kw)
    assert a.key_digest == b.key_digest


def test_a_plain_advance_digest_is_the_reject_v1_form():
    # An advance with no level contributes the same digest entry as before #1338.
    r = run(fresh_rejects(1), [adv("a1", 5)], [])
    expected = sorted(
        [
            "advance|widget program lead|acme",
            *(f"reject|widget program lead|{c.casefold()}0|Skills Mismatch" for c in COMPANIES[:1]),
        ]
    )
    assert r.key_digest == hashlib.sha256(json.dumps(expected).encode()).hexdigest()[:16]


def test_neighbor_outcome_is_the_level_for_advances_and_none_for_rejects():
    rejects, advances, outcomes, _ = case_a()
    r = run(rejects, advances, outcomes)
    by_kind = {(nb.kind, nb.outcome) for nb in r.neighbors}
    assert ("advance", "interview") in by_kind
    assert {nb.outcome for nb in r.neighbors if nb.kind == "reject"} == {None}
    assert all(nb.kind in ("reject", "advance") for nb in r.neighbors)


def test_evidence_emits_the_neighbor_outcome():
    rejects, advances, outcomes, _ = case_a()
    ev = run(rejects, advances, outcomes).evidence(NOW, mode="shadow")
    assert all(set(nb) == {"title", "company", "reason", "kind", "age_days", "outcome"} for nb in ev["neighbors"])
    assert [nb["outcome"] for nb in ev["neighbors"] if nb["kind"] == "advance"] == ["interview"]
    assert {nb["outcome"] for nb in ev["neighbors"] if nb["kind"] == "reject"} == {None}


def test_a_plain_advance_has_no_outcome_in_the_evidence():
    ev = run(fresh_rejects(2), [adv("a1", 5)], []).evidence(NOW, mode="shadow")
    assert [nb["outcome"] for nb in ev["neighbors"] if nb["kind"] == "advance"] == [None]


def test_the_winning_key_reports_the_level_it_carries():
    advances = [adv("a1", 5), adv("a2", 60)]
    r = run(fresh_rejects(2), advances, [O("a2", "interview", 50)])
    assert [nb.outcome for nb in r.neighbors if nb.kind == "advance"] == ["interview"]


def test_same_time_advances_report_the_highest_level():
    advances = [adv("a1", 30), adv("a2", 30)]
    outcomes = [O("a1", "interview", 30), O("a2", "offer", 30)]
    for adv_order, out_order in ((1, 1), (-1, -1)):
        r = run(fresh_rejects(2), advances[::adv_order], outcomes[::out_order])
        assert [nb.outcome for nb in r.neighbors if nb.kind == "advance"] == ["offer"]


def test_evidence_with_outcomes_is_json_serialisable():
    rejects, advances, outcomes, _ = case_e()
    json.dumps(run(rejects, advances, outcomes).evidence(NOW, mode="shadow"))


# ---- rejects keep their neighbour slots (review of #1338) -----------------------------------------


def _slot_case():
    """J at Acme, two company rejects there, three role rejects elsewhere, and an old advance with a fresh interview."""
    rejects = [
        rej("c1", "Gadget Analyst", "Acme", reason="Company Not a Fit", age=10),
        rej("c2", "Sprocket Technician", "Acme", reason="Company Not a Fit", age=20),
        rej("r0", "Widget Program Lead", "Initech", age=30),
        rej("r1", "Widget Program Lead", "Hooli", age=40),
        rej("r2", "Widget Program Lead", "Wonka", age=50),
    ]
    advances = [adv("a1", 200, company="Stark")]
    outcomes = [O("a1", "interview", 1, company="Stark")]
    return rejects, advances, outcomes


def _reject_slots(result):
    return [(nb.title, nb.company, nb.reason, nb.age_days) for nb in result.neighbors if nb.kind == "reject"]


def test_a_redated_advance_does_not_push_a_reject_out_of_the_neighbours():
    new, old = both(*_slot_case(), job=("Widget Program Lead", "Acme", 8))
    assert _reject_slots(new) == _reject_slots(old)
    assert len(_reject_slots(new)) == 5
    reasons = [r[2] for r in _reject_slots(new)]
    assert sl._most_common(reasons) == "Skills Mismatch"
    assert sl._most_common(reasons) == sl._most_common(r[2] for r in _reject_slots(old))
    # the advance still counts in the numbers and the digest, only the display list drops it
    assert new.role_a > old.role_a


def test_rejects_come_first_in_the_neighbours_then_advances_youngest_first():
    rejects = [rej("r0", "Widget Program Lead", "Initech", age=300), rej("r1", "Widget Program Lead", "Hooli", age=310)]
    advances = [adv("a1", 5, company="Stark"), adv("a2", 2, title="Senior Widget Program Lead", company="Wayne")]
    result = run(rejects, advances, [], job=("Widget Program Lead", "Acme", 8))
    assert [nb.kind for nb in result.neighbors] == ["reject", "reject", "advance", "advance"]
    assert [nb.age_days for nb in result.neighbors] == [300, 310, 2, 5]


def test_the_cap_cuts_advances_before_rejects():
    rejects = [rej(f"r{i}", "Widget Program Lead", f"Co{i}", age=100 + i) for i in range(5)]
    result = run(rejects, [adv("a1", 1, company="Stark")], [], job=("Widget Program Lead", "Acme", 8))
    assert [nb.kind for nb in result.neighbors] == ["reject"] * 5


def test_the_digest_still_covers_every_contributing_act():
    rejects, advances, outcomes = _slot_case()
    with_adv = run(rejects, advances, outcomes, job=("Widget Program Lead", "Acme", 8))
    without = run(rejects, [], [], job=("Widget Program Lead", "Acme", 8))
    assert with_adv.key_digest != without.key_digest


# ---- _outcome_levels is independent of record order ----------------------------------------------


def _levels(outcomes):
    return sl._outcome_levels(outcomes, sl.LoopParams())


def test_repeated_kind_keeps_the_earliest_dated_record_in_either_order():
    old, new = O("a1", "interview", 5), O("a1", "interview", 1)
    assert _levels([old, new]) == _levels([new, old])
    assert _levels([new, old])["a1"][2] == days_ago(5)


def test_a_dated_record_beats_an_undated_one_in_either_order():
    undated = OutcomeRecord("a1", "t", "c", "interview", None)
    dated = O("a1", "interview", 3)
    assert _levels([undated, dated]) == _levels([dated, undated])
    assert _levels([undated, dated])["a1"][2] == days_ago(3)


def test_a_tie_on_time_resolves_the_same_in_either_order():
    a = OutcomeRecord("a1", "t", "c", "employer_rejection", days_ago(2), False)
    b = OutcomeRecord("a1", "t", "c", "employer_rejection", days_ago(2), True)
    interview = O("a1", "interview", 9)
    assert _levels([a, b, interview]) == _levels([b, a, interview]) == _levels([interview, b, a])
    assert _levels([a, b, interview])["a1"][0] == "interview_rejected"


# ---- seeded property test: never lower than V1, and independent of record order ----------------

PROP_TITLES = ["Widget Program Lead", "Senior Widget Program Lead", "Widget Lead", "Gadget Analyst", "Data Analyst"]
PROP_COMPANIES = ["Acme", "Globex", "Initech", "Hooli", "Wonka", "Stark", "Wayne", "Oscorp", "Soylent", "Umbrella"]
PROP_SCOPES = {"S": "role", "C": "company", "N": "none"}
PROP_REASONS = "SSSCN"  # mostly role scope, so some histories are heavy enough to lower a score
PROP_AGES = [0, 5, 10, 20, 30, 60, 200, 400, 540]
PROP_ADVANCE_AGES = [100, 200, 300, 400, 540]


def _random_history(rng):
    rejects = [
        sl.RejectRecord(
            f"r{i}",
            rng.choice(PROP_TITLES),
            rng.choice(PROP_COMPANIES),
            rng.choice(PROP_REASONS),
            days_ago(rng.choice(PROP_AGES)),
        )
        for i in range(rng.randint(0, 14) + rng.choice([0, 0, 6]))
    ]
    advances = [
        sl.AdvanceRecord(
            f"a{i}", rng.choice(PROP_TITLES), rng.choice(PROP_COMPANIES), days_ago(rng.choice(PROP_ADVANCE_AGES))
        )
        for i in range(rng.randint(0, 4))
    ]
    outcomes: dict[tuple[str, str], OutcomeRecord] = {}
    for _ in range(rng.randint(0, 6)):
        job_id = f"a{rng.randint(0, 5)}"
        kind = rng.choice(["interview", "offer", "employer_rejection"])
        at = None if rng.random() < 0.2 else days_ago(rng.choice([0, 3, 10, 30, 100, 300, 600]))
        outcomes.setdefault((job_id, kind), OutcomeRecord(job_id, "x", "y", kind, at, rng.random() < 0.5))
    return rejects, advances, list(outcomes.values())


def _prop_history(rejects, advances, outcomes, target):
    return sl.FeedbackHistory.from_records(rejects, advances, PROP_TITLES, PROP_SCOPES, target, NOW, outcomes=outcomes)


def _comparable(r):
    return (r.delta, r.status, r.key_digest, round(r.role_a, 9), round(r.company_c, 9), r.neighbors)


def test_property_never_lower_than_v1_and_independent_of_record_order():
    rng = random.Random(1338)
    for _ in range(200):
        rejects, advances, outcomes = _random_history(rng)
        target = rng.choice(["", "Widget Lead\n"])
        job = (rng.choice(PROP_TITLES), rng.choice(PROP_COMPANIES), rng.choice([6, 7, 8, 9, 10]))
        exclude = rng.choice([None, "a0", "r0"])
        ctx = (job, target, exclude, rejects, advances, outcomes)

        hist = _prop_history(rejects, advances, outcomes, target)
        default = sl.shadow_adjustment(*job, hist, exclude_job_id=exclude)
        v1 = sl.shadow_adjustment(*job, hist, exclude_job_id=exclude, params=V1)
        assert default.delta >= v1.delta, ctx

        shuffled = [list(x) for x in (rejects, advances, outcomes)]
        for lst in shuffled:
            rng.shuffle(lst)
        again = sl.shadow_adjustment(*job, _prop_history(*shuffled, target), exclude_job_id=exclude)
        assert _comparable(again) == _comparable(default), ctx
        assert (again.role_a, again.company_c) == pytest.approx((default.role_a, default.company_c)), ctx
