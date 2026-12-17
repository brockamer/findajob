"""Tests for the made-up data of the #1331 learning-loop eval.

Every test loads the tracked files through ``load_data()``. None makes an LLM call.
"""

from __future__ import annotations

import collections
import os
import re
import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from findajob import config_loader, location_gate, scorer_prefilter, scoring_loop
from findajob.cleaning import clean_title
from findajob.config_loader import _DEFAULT_SCORER_SCOPE
from findajob.evals import made_up_data as m
from findajob.scoring_loop import is_neighbor, is_target_title, shadow_adjustment, tokenize_title

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "evals" / "learning_loop"
TEMPLATES = DATA_DIR / "templates.yaml"

SEGMENT_FAMILIES = {
    "profile_fit": 26,
    "near_miss": 12,
    "profile_poor": 19,
    "adjacent": 19,
    "other_field": 47,
    "role_pattern": 19,
    "company_pattern": 8,
    "counter": 14,
    "decoy": 11,
    "target": 15,
}


def _base_specs(templates: dict) -> dict[str, dict]:
    """Family id to its entry in templates.yaml. The entry's `title` is the family's base title."""
    return {
        f"{segment}-{i + 1:02d}": spec
        for segment, body in templates["segments"].items()
        for i, spec in enumerate(body["families"])
    }


def _base_segments(templates: dict) -> dict[str, str]:
    """Base title to segment. History records are stated against base titles."""
    out = {spec["title"]: fam.rsplit("-", 1)[0] for fam, spec in _base_specs(templates).items()}
    assert len(out) == len(_base_specs(templates)), "two families share a base title"
    return out


@pytest.fixture(scope="module")
def templates() -> dict:
    return yaml.safe_load(TEMPLATES.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def data() -> m.MadeUpData:
    return m.load_data()


@pytest.fixture(scope="module")
def loop_history(data: m.MadeUpData) -> scoring_loop.FeedbackHistory:
    return m.history_for_loop(data)


def test_tracked_data_is_regenerated_exactly(templates: dict, tmp_path: Path) -> None:
    jobs, history = m.generate(templates)
    m.write_data(jobs, history, tmp_path)
    for name in ("jobs.jsonl", "history.json"):
        assert (tmp_path / name).read_bytes() == (DATA_DIR / name).read_bytes(), name
    env = {**os.environ, "PYTHONPATH": str(Path(m.__file__).resolve().parents[2])}
    done = subprocess.run(
        [sys.executable, "-m", "findajob.evals.made_up_data", "--check"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr


def test_check_flags_a_stale_file(templates: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs, history = m.generate(templates)
    m.write_data(jobs, history, tmp_path)
    (tmp_path / "templates.yaml").write_text(TEMPLATES.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "jobs.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(m, "data_dir", lambda: tmp_path)
    assert m.main(["--check"]) == 1


def test_check_covers_the_hint_block(templates: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs, history = m.generate(templates)
    m.write_data(jobs, history, tmp_path)
    (tmp_path / "templates.yaml").write_text(TEMPLATES.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "hint_block.txt").write_text(m.hint_text(history), encoding="utf-8")
    monkeypatch.setattr(m, "data_dir", lambda: tmp_path)
    assert m.main(["--check"]) == 0
    (tmp_path / "hint_block.txt").write_text("\nstale", encoding="utf-8")
    assert m.main(["--check"]) == 1


def test_split_sizes(data: m.MadeUpData) -> None:
    families: dict[str, list[m.EvalJob]] = collections.defaultdict(list)
    for job in data.jobs:
        families[job.family].append(job)
    assert len(families) == 190
    assert len(data.jobs) == 1520
    assert {len(v) for v in families.values()} == {m.JOBS_PER_FAMILY}
    splits = {f: {j.split for j in v} for f, v in families.items()}
    assert all(len(s) == 1 for s in splits.values()), "a family spans both splits"
    test_fams = [f for f, s in splits.items() if s == {"test"}]
    tune_fams = [f for f, s in splits.items() if s == {"tune"}]
    assert (len(test_fams), len(tune_fams)) == (157, 33)
    assert sum(len(families[f]) for f in test_fams) == 1256
    assert sum(len(families[f]) for f in tune_fams) == 264
    for segment in SEGMENT_FAMILIES:
        seen = {next(iter(splits[f])) for f, v in families.items() if v[0].segment == segment}
        assert seen == {"test", "tune"}, segment


def test_segment_counts_and_fields(data: m.MadeUpData) -> None:
    by_segment: dict[str, set[str]] = collections.defaultdict(set)
    fields_by_family: dict[str, set[str]] = collections.defaultdict(set)
    for job in data.jobs:
        by_segment[job.segment].add(job.family)
        fields_by_family[job.family].add(job.field)
    assert {s: len(f) for s, f in by_segment.items()} == SEGMENT_FAMILIES
    assert all(len(f) == 1 for f in fields_by_family.values())
    nursing = {f for f, v in fields_by_family.items() if v == {"nursing"}}
    assert len(nursing) == 124
    assert {j.field for j in data.jobs} == {
        "nursing",
        "allied_health",
        "education",
        "skilled_trades",
        "data_analytics",
        "nonprofit",
    }
    other = [j for j in data.jobs if j.segment == "other_field"]
    assert collections.Counter(j.field for j in other) == {
        "education": 96,
        "skilled_trades": 96,
        "data_analytics": 96,
        "nonprofit": 88,
    }


def test_labels_follow_segments(data: m.MadeUpData) -> None:
    assert all(j.good_fit == (j.segment in m.FIT_SEGMENTS) for j in data.jobs)
    assert m.FIT_SEGMENTS == {"profile_fit", "near_miss", "counter", "decoy", "target"}


def test_outcome_rates(data: m.MadeUpData) -> None:
    fit = [j for j in data.jobs if j.good_fit]
    poor = [j for j in data.jobs if not j.good_fit]
    fit_interviews = [j for j in fit if j.outcome in ("interview", "offer")]
    poor_interviews = [j for j in poor if j.outcome in ("interview", "offer")]
    assert 0.20 <= len(fit_interviews) / len(fit) <= 0.30
    assert 0.02 <= len(poor_interviews) / len(poor) <= 0.07
    offers = [j for j in data.jobs if j.outcome == "offer"]
    interviews = [j for j in data.jobs if j.outcome in ("interview", "offer")]
    assert 0 < len(offers) < len(interviews)
    assert 0.12 <= len(offers) / len(interviews) <= 0.32
    assert {j.outcome for j in data.jobs} == {"offer", "interview", "no_interview"}


def test_corpus_title_count(data: m.MadeUpData, loop_history: scoring_loop.FeedbackHistory) -> None:
    assert loop_history.corpus_size >= 1520 + len(data.history.titles)
    assert len({j.title for j in data.jobs}) >= 500
    assert len({tokenize_title(j.title) for j in data.jobs}) >= 400


def test_distinct_titles(data: m.MadeUpData) -> None:
    """Spec 5.2: at least 500 DISTINCT scored titles, and the loop's matcher must see 400 distinct token sets.

    The loop reads a title as a set of tokens, so word order alone adds strings but no token sets.
    """
    strings = {j.title for j in data.jobs}
    token_sets = {tokenize_title(j.title) for j in data.jobs}
    assert len(strings) >= 500, len(strings)
    assert len(token_sets) >= 400, len(token_sets)
    by_family: dict[str, set[str]] = collections.defaultdict(set)
    for job in data.jobs:
        by_family[job.family].add(job.title)
    assert len(by_family) == 190
    assert min(len(v) for v in by_family.values()) >= 2


def test_no_title_is_shared_across_families(data: m.MadeUpData) -> None:
    owner: dict[str, str] = {}
    for job in data.jobs:
        assert owner.setdefault(job.title, job.family) == job.family, job.title


def test_titles_survive_clean_title(data: m.MadeUpData) -> None:
    for job in data.jobs:
        assert clean_title(job.title) == job.title, job.title


def test_employer_suffix_names_the_jobs_own_company(data: m.MadeUpData, templates: dict) -> None:
    stems = set(templates["companies"]["stems"]) | set(templates["companies"]["history_stems"])
    with_employer = 0
    for job in data.jobs:
        in_title = {s for s in stems if re.search(rf"\b{s}\b", job.title)}
        if in_title:
            with_employer += 1
            assert in_title == {job.company.partition(" ")[0]}, job.title
            assert job.company in job.title, job.title
    assert with_employer > 0


def test_no_variant_drops_or_adds_a_level(data: m.MadeUpData, templates: dict) -> None:
    """A variant never changes the fit label: no level word on a fit family; a poor family keeps its level."""
    level_words = {
        "senior", "director", "chief", "vice", "vp", "cno", "junior", "assistant", "intern", "aide",
        "student", "graduate", "residency", "practitioner", "np", "crna", "cnm", "lpn", "cna", "anesthetist", "midwife",
    }  # fmt: skip
    for job in data.jobs:
        if job.segment in m.FIT_SEGMENTS:
            assert not level_words & set(re.findall(r"\w+", job.title.casefold())), job.title
    groups = [g for g in templates["title_variants"]["fields"]["nursing"]["swaps"]]
    specs = _base_specs(templates)
    for job in data.jobs:
        if job.segment != "profile_poor":
            continue
        base = specs[job.family]["title"]
        hits = [p for g in groups for p in g if re.search(rf"(?<!\w){re.escape(p)}(?!\w)", base)]
        role_phrase = max(hits, key=len)
        group = next(g for g in groups if role_phrase in g)
        assert any(p.casefold() in job.title.casefold() for p in group), (job.title, role_phrase)


def test_history_jobs_are_separate(data: m.MadeUpData) -> None:
    history_ids = {r.job_id for r in data.history.rejects} | {a.job_id for a in data.history.advances}
    assert history_ids
    assert history_ids.isdisjoint({j.id for j in data.jobs})
    scored_pairs = {(j.title, j.company) for j in data.jobs}
    for rec in (*data.history.rejects, *data.history.advances):
        assert (rec.title, rec.company) not in scored_pairs, rec
    assert len(history_ids) == len(data.history.titles)


def test_every_outcome_has_an_advance(data: m.MadeUpData) -> None:
    advance_ids = {a.job_id for a in data.history.advances}
    interview_ids = {o.job_id for o in data.history.outcomes if o.kind == "interview"}
    assert data.history.outcomes
    for o in data.history.outcomes:
        assert o.job_id in advance_ids, o
        assert o.at is not None and o.at <= data.history.now
        if o.kind == "employer_rejection" and o.after_interview:
            assert o.job_id in interview_ids, o
    offers = {o.job_id for o in data.history.outcomes if o.kind == "offer"}
    assert offers <= interview_ids


def test_history_matches_the_brief(data: m.MadeUpData, templates: dict) -> None:
    h = data.history
    scope = h.scopes
    segment_of = _base_segments(templates)  # history titles are the families' base titles
    assert len(h.rejects) == 205
    assert len(h.advances) == 30
    assert len(h.titles) == 235
    outcomes = collections.Counter(o.kind for o in h.outcomes)
    assert outcomes == {"interview": 8, "offer": 1, "employer_rejection": 12}
    rejections = [o for o in h.outcomes if o.kind == "employer_rejection"]
    assert sum(o.after_interview for o in rejections) == 4
    # Four role-pattern rejects per family title, two near-miss rejects, none on an advance title.
    role_pattern_titles = {t for t, seg in segment_of.items() if seg == "role_pattern"}
    near_miss_titles = {t for t, seg in segment_of.items() if seg == "near_miss"}
    assert len(role_pattern_titles) == 19 and len(near_miss_titles) == 12
    exact = collections.Counter(r.title for r in h.rejects if r.title in role_pattern_titles)
    assert set(exact.values()) == {2}  # two exact and two shorter titles per family
    assert sum(exact.values()) == 38
    near_miss_rejects = [
        r for r in h.rejects if r.reason == "Skills Mismatch" and segment_of.get(r.title) == "near_miss"
    ]
    assert len(near_miss_rejects) == 12
    assert not [a for a in h.advances if segment_of.get(a.title) == "near_miss"]
    # "Company Not a Fit": three distinct titles at each of the two pattern companies.
    company_rejects = [r for r in h.rejects if r.reason == "Company Not a Fit"]
    assert len(company_rejects) == 6
    for company in templates["companies"]["pattern"]:
        assert len({r.title for r in company_rejects if r.company == company}) == 3
    # No-scope rejects: about 43, at least 20 on the base titles of profile_fit and near_miss families.
    none_rejects = [r for r in h.rejects if scope[r.reason] == "none"]
    assert len(none_rejects) == 43
    near = [r for r in none_rejects if segment_of.get(r.title) in ("profile_fit", "near_miss")]
    assert len(near) >= 20
    assert (
        collections.Counter(r.reason for r in h.rejects if segment_of.get(r.title) == "other_field")["Not relevant"]
        == 20
    )
    assert all(r.at is not None and 3 <= (h.now - r.at).days <= 300 for r in h.rejects)


def test_scopes_are_the_shipped_defaults(data: m.MadeUpData) -> None:
    assert dict(data.history.scopes) == _DEFAULT_SCORER_SCOPE
    assert {r.reason for r in data.history.rejects} <= set(_DEFAULT_SCORER_SCOPE)


def test_target_titles(data: m.MadeUpData, loop_history: scoring_loop.FeedbackHistory) -> None:
    assert loop_history.target_lines
    for job in data.jobs:
        hit = is_target_title(tokenize_title(job.title), loop_history.target_lines)
        assert hit == (job.segment == "target"), job.title
        assert job.target == hit, job.title


def _deltas(data: m.MadeUpData, loop_history: scoring_loop.FeedbackHistory, base: int) -> dict[str, list[int]]:
    out: dict[str, list[int]] = collections.defaultdict(list)
    for job in data.jobs:
        res = shadow_adjustment(job.title, job.company, base, loop_history, exclude_job_id=job.id)
        out[job.segment].append(res.delta)
    return out


def _share(values: list[int], pred) -> float:
    return sum(1 for v in values if pred(v)) / len(values)


def test_code_arm_reaches_the_pattern_jobs(data: m.MadeUpData, loop_history: scoring_loop.FeedbackHistory) -> None:
    # The bars sit just under the values measured on the distinct-title corpus (2026-11-30).
    for base in (8, 7):
        d = _deltas(data, loop_history, base)
        # Target titles sit inside a profile target line, so the code never adjusts them. By construction.
        assert set(d["target"]) == {0}, base
        role = d["role_pattern"]
        share = _share(role, lambda v: v != 0)
        assert share >= 0.55, f"role_pattern nonzero at base {base}: {share:.3f} (measured 88/152)"
        share = _share(role, lambda v: v == -2)
        assert share >= 0.35, f"role_pattern at -2 at base {base}: {share:.3f} (measured 60/152)"
        share = _share(d["company_pattern"], lambda v: v == -2)
        assert share >= 0.95, f"company_pattern at -2 at base {base}: {share:.3f} (measured 64/64)"
        share = _share(d["near_miss"], lambda v: v != 0)
        assert share >= 0.45, f"near_miss nonzero at base {base}: {share:.3f} (measured 47/96)"
        for segment in ("profile_fit", "counter", "decoy"):
            share = _share(d[segment], lambda v: v == 0)
            assert share >= 0.98, f"{segment} at delta 0 at base {base}: {share:.3f} (measured 100%)"


def test_code_arm_report_counts_every_job(data: m.MadeUpData) -> None:
    """The reporting helper is a measuring aid: it accounts for every job and family it is given."""
    sample = tuple(j for j in data.jobs if j.family in {"role_pattern-01", "target-01"})
    assert len(sample) == 2 * m.JOBS_PER_FAMILY
    text = m.code_arm_report(replace(data, jobs=sample), 8)
    assert text.splitlines()[0] == "code arm at base score 8"
    assert "role_pattern: 8 jobs in 1 families" in text and "target: 8 jobs in 1 families" in text
    for line in text.splitlines():
        if "jobs in" in line:
            counts = [int(x) for x in re.findall(r"(?:-2|-1|0|>0): (\d+)", line)]
            assert sum(counts) == 8, line
        if "families by jobs moved" in line:
            assert sum(int(x.split(":")[1]) for x in line.split(": ", 1)[1].split()) == 1, line


def test_code_arm_uses_history_now(data: m.MadeUpData, loop_history: scoring_loop.FeedbackHistory, monkeypatch) -> None:
    assert loop_history.now == m.EVAL_NOW
    sample = [j for j in data.jobs if j.segment in ("role_pattern", "near_miss", "target", "profile_fit")][::40]
    before = [shadow_adjustment(j.title, j.company, 8, loop_history, exclude_job_id=j.id) for j in sample]

    class _Clock:
        @staticmethod
        def now(*args, **kwargs):
            return datetime(2030, 1, 1, tzinfo=m.EVAL_NOW.tzinfo)

        @staticmethod
        def utcnow():
            raise AssertionError("the loop read the wall clock")

    monkeypatch.setattr(scoring_loop, "datetime", _Clock)
    after = [shadow_adjustment(j.title, j.company, 8, loop_history, exclude_job_id=j.id) for j in sample]
    assert before == after


def test_neighbour_design_is_what_the_templates_intend(
    data: m.MadeUpData, loop_history: scoring_loop.FeedbackHistory, templates: dict
) -> None:
    """Re-proved on the distinct-title corpus (the IDF changed): history is stated against base titles.

    Near-miss history titles are neighbours of their family's base title, each role-pattern family keeps a
    shorter neighbour of its base title, and no decoy (base or scored title) touches any history title.
    """
    h = loop_history
    records = [r.title for r in data.history.rejects] + [a.title for a in data.history.advances]

    def neighbours(title: str) -> set[str]:
        tokens = tokenize_title(title)
        return {t for t in records if is_neighbor(tokens, tokenize_title(t), h.idf, 0.6, corpus_size=h.corpus_size)}

    specs = _base_specs(templates)
    for fam, spec in specs.items():
        if fam.startswith("decoy-"):
            assert not neighbours(spec["title"]), spec["title"]
    for job in data.jobs:
        if job.segment == "decoy":
            assert not neighbours(job.title), job.title
    role_pattern = {fam: spec for fam, spec in specs.items() if fam.startswith("role_pattern-")}
    assert len(role_pattern) == 19
    for spec in role_pattern.values():
        own = neighbours(spec["title"])
        assert any(tokenize_title(t) < tokenize_title(spec["title"]) for t in own), spec["title"]
    near_miss = {fam: spec for fam, spec in specs.items() if fam.startswith("near_miss-")}
    assert len(near_miss) == 12
    for spec in near_miss.values():
        both = {t for t in (spec["title"], spec["short"]) if t in neighbours(spec["title"])}
        assert both == {spec["title"], spec["short"]}, spec["title"]


@pytest.fixture
def fixture_config(monkeypatch: pytest.MonkeyPatch) -> None:
    base = DATA_DIR / "base" / "config"
    monkeypatch.setattr(config_loader, "_RULES_PATH", base / "prefilter_rules.yaml")
    monkeypatch.setattr(location_gate, "_TARGET_LOCATIONS_PATH", base / "target_locations.txt")
    monkeypatch.setattr(scorer_prefilter, "load_excluded_employers", lambda: (frozenset(), None))
    monkeypatch.delenv("FINDAJOB_LOCATION_GATE", raising=False)
    config_loader._reset_cache()
    yield
    config_loader._reset_cache()


def test_no_scored_job_hits_the_prefilter(data: m.MadeUpData, fixture_config: None) -> None:
    for job in data.jobs:
        got = scorer_prefilter.prefilter_score(job.title, job.company, True, location=job.location)
        assert got == (None, None), (job.title, job.location)


def test_made_up_names_only(data: m.MadeUpData, templates: dict) -> None:
    c = templates["companies"]
    stems = set(c["stems"])
    for job in data.jobs:
        stem, _, suffix = job.company.partition(" ")
        assert stem in stems, job.company
        assert suffix in c["suffixes"][job.field], job.company
        if job.location != "Remote (US)":
            city, _, state = job.location.partition(", ")
            assert city in templates["cities"] and state in templates["states"], job.location
        assert not re.search(r"[\w.]+@\w|https?://|\(\d{3}\)\s?\d{3}", job.jd), job.id
    history_stems = set(c["history_stems"]) | stems
    for rec in (*data.history.rejects, *data.history.advances):
        assert rec.company.partition(" ")[0] in history_stems, rec.company
    assert set(c["history_stems"]).isdisjoint(stems)
    assert set(c["pattern"]) | set(c["interest"]) <= {
        f"{s} {x}" for s in stems for v in c["suffixes"].values() for x in v
    }
    name_line = next(line for line in data.profile_text.splitlines() if line.startswith("Name:"))
    assert name_line == "Name: Alex Example (fictional)"


def test_reserved_companies_stay_in_their_segments(data: m.MadeUpData, templates: dict) -> None:
    pattern = set(templates["companies"]["pattern"])
    interest = set(templates["companies"]["interest"])
    for job in data.jobs:
        assert (job.company in pattern) == (job.segment == "company_pattern"), job.id
        if job.company in interest:
            assert job.segment == "profile_fit", job.id
    fit_families = {j.family for j in data.jobs if j.segment == "profile_fit"}
    for family in fit_families:
        assert {j.company for j in data.jobs if j.family == family} >= interest
    others = collections.Counter((j.family, j.company) for j in data.jobs if j.segment != "company_pattern")
    assert max(others.values()) == 1, "a family lists one company twice"


def test_jd_lengths(data: m.MadeUpData, templates: dict) -> None:
    for job in data.jobs:
        assert 1200 <= len(job.jd) <= 6000, (job.id, len(job.jd))
        assert job.title in job.jd and job.company in job.jd, job.id
    all_stems = set(templates["companies"]["stems"]) | set(templates["companies"]["history_stems"])
    for job in data.jobs:
        own = job.company.partition(" ")[0]
        mentioned = [stem for stem in all_stems - {own} if stem in job.jd]
        assert not mentioned, (job.id, mentioned)


def test_no_family_title_in_code(templates: dict) -> None:
    titles = {f["title"] for seg in templates["segments"].values() for f in seg["families"]}
    titles |= {f["short"] for seg in templates["segments"].values() for f in seg["families"] if "short" in f}
    assert len(titles) > 150
    # The title variation vocabulary lives in templates.yaml too: no phrase of it is a literal in the code.
    tv = templates["title_variants"]
    blocks = [
        tv,
        *tv["fields"].values(),
        *(s["title_variants"] for s in templates["segments"].values() if "title_variants" in s),
    ]
    phrases: set[str] = set()
    for block in blocks:
        for key in ("specialties", "extras", "layouts", "suffix_forms"):
            phrases |= set(block.get(key, []))
        for group in block.get("swaps", []):
            phrases |= set(group)
    assert len(phrases) > 150
    for path in sorted((REPO_ROOT / "src" / "findajob" / "evals").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for title in titles:
            assert title not in text, f"{title!r} appears in {path.name}"
        for phrase in phrases:
            assert f'"{phrase}"' not in text and f"'{phrase}'" not in text, f"{phrase!r} appears in {path.name}"


def test_tracked_files_are_not_ignored() -> None:
    rel = [
        "evals/learning_loop/README.md",
        "evals/learning_loop/templates.yaml",
        "evals/learning_loop/jobs.jsonl",
        "evals/learning_loop/hint_block.txt",
        "evals/learning_loop/history.json",
        "evals/learning_loop/base/candidate_context/profile.md",
        "evals/learning_loop/base/config/prefilter_rules.yaml",
        "evals/learning_loop/base/config/target_locations.txt",
        "evals/learning_loop/base/config/companies_of_interest.txt",
    ]
    for r in rel:
        assert (REPO_ROOT / r).is_file(), r
    done = subprocess.run(["git", "check-ignore", *rel], cwd=REPO_ROOT, capture_output=True, text=True)
    assert done.stdout.strip() == "", f"ignored: {done.stdout}"
    assert done.returncode == 1


def test_data_hash_covers_the_inputs(tmp_path: Path) -> None:
    import shutil

    shutil.copytree(DATA_DIR, tmp_path / "ll", ignore=shutil.ignore_patterns("templates.yaml"))
    first = m.data_sha256(tmp_path / "ll")
    assert first == m.data_sha256(tmp_path / "ll")
    assert first == m.data_sha256(DATA_DIR)  # templates.yaml is not part of the hash
    profile = tmp_path / "ll" / "base" / "candidate_context" / "profile.md"
    profile.write_text(profile.read_text(encoding="utf-8") + "\nx\n", encoding="utf-8")
    assert m.data_sha256(tmp_path / "ll") != first


def test_a_history_entry_with_no_field_is_refused(templates: dict) -> None:
    """The code names no field: an unattached entry says which suffix list its company uses."""
    broken = {**templates, "history": {"extra": [{"kind": "reject", "title": "X Y", "reason": "Other"}]}}
    with pytest.raises(ValueError, match="needs a family, a company or a field"):
        m.generate(broken)


def test_the_made_up_profile_lists_the_three_target_companies_and_the_floor_can_fire() -> None:
    from findajob.profile import target_company_names

    data = m.load_data()
    names = target_company_names(data.profile_text)
    assert names == ["Kelmaris Health System", "Wrenvick Regional Hospital", "Delvorrin Healthcare"]
    assert [
        ln.strip()
        for ln in (DATA_DIR / "base/config/companies_of_interest.txt").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ] == names
    assert any(scoring_loop.is_tier1(j.company, names) for j in data.jobs)
