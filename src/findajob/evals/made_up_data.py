"""The made-up jobs, labels and scripted history of the learning-loop eval (#1331).

Everything here is invented: the candidate, the companies, the cities and the
jobs. ``evals/learning_loop/templates.yaml`` holds all the vocabulary; this module
carries none. ``generate`` turns the templates into scored jobs (``EvalJob``) and
a separate scripted history of rejections, advances and outcomes
(``ScriptedHistory``). The tracked ``jobs.jsonl`` and ``history.json`` are its
output, and a test regenerates them byte for byte.

The history's jobs are never scored. They exist only as evidence for the
learning loop, so their ids, companies and (title, company) pairs never overlap
the scored jobs.

No LLM call is made here, no instance data is read and no ``cost_log`` row is written. The generator
is pure; the only database is an in-memory one that renders the tracked hint text (``hint_text``), and
the only files touched are the tracked data under ``evals/learning_loop/``.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import random
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml

from findajob import db, profile
from findajob.cleaning import clean_title
from findajob.config_loader import _DEFAULT_SCORER_SCOPE
from findajob.db import migrate
from findajob.evals import learning_loop
from findajob.outcomes import OutcomeRecord
from findajob.paths import IMAGE_ROOT
from findajob.scoring_loop import AdvanceRecord, FeedbackHistory, RejectRecord, shadow_adjustment

__all__ = [
    "EVAL_NOW",
    "FIT_SEGMENTS",
    "JOBS_PER_FAMILY",
    "P_INTERVIEW_FIT",
    "P_INTERVIEW_POOR",
    "P_OFFER_GIVEN_INTERVIEW",
    "SEED",
    "TUNE_EVERY",
    "EvalJob",
    "MadeUpData",
    "ScriptedHistory",
    "Segment",
    "code_arm_report",
    "data_dir",
    "data_sha256",
    "generate",
    "history_for_loop",
    "load_data",
    "main",
    "write_data",
]

SEED = 1331
JOBS_PER_FAMILY = 8
TUNE_EVERY = 5  # positions 4, 9, 14, ... in each segment's seeded family order
EVAL_NOW = datetime(2026, 11, 1, tzinfo=UTC)
P_INTERVIEW_FIT = 0.25
P_INTERVIEW_POOR = 0.04
P_OFFER_GIVEN_INTERVIEW = 0.20

Segment = Literal[
    "profile_fit",
    "profile_poor",
    "adjacent",
    "other_field",
    "role_pattern",
    "company_pattern",
    "near_miss",
    "counter",
    "decoy",
    "target",
]
FIT_SEGMENTS: frozenset[str] = frozenset({"profile_fit", "near_miss", "counter", "decoy", "target"})

# The order the generator walks the segments in. It fixes the job ids and the order
# the seeded shuffles consume the random stream.
_SEGMENT_ORDER: tuple[Segment, ...] = (
    "profile_fit",
    "near_miss",
    "profile_poor",
    "adjacent",
    "other_field",
    "role_pattern",
    "company_pattern",
    "counter",
    "decoy",
    "target",
)

_JOBS_FILE = "jobs.jsonl"
_HISTORY_FILE = "history.json"
_HINT_FILE = "hint_block.txt"
_TEMPLATES_FILE = "templates.yaml"
_PROFILE_REL = Path("base") / "candidate_context" / "profile.md"

# Age ranges, in days before EVAL_NOW, for a history entry that names none.
_DEFAULT_AGE = (3, 300)
_OUTCOME_AGE = (45, 250)  # an advance with an outcome needs room for the outcome to follow it


@dataclass(frozen=True)
class EvalJob:
    id: str
    family: str
    title: str
    company: str
    location: str
    jd: str
    field: str
    segment: Segment
    split: Literal["test", "tune"]
    good_fit: bool
    outcome: Literal["offer", "interview", "no_interview"]
    target: bool


@dataclass(frozen=True)
class ScriptedHistory:
    now: datetime
    rejects: tuple[RejectRecord, ...]
    advances: tuple[AdvanceRecord, ...]
    outcomes: tuple[OutcomeRecord, ...]
    scopes: Mapping[str, str]
    titles: tuple[str, ...]  # one per distinct history job


@dataclass(frozen=True)
class MadeUpData:
    jobs: tuple[EvalJob, ...]
    history: ScriptedHistory
    profile_text: str
    candidate: str  # one phrase naming the made-up candidate, from ``templates.yaml``; the page quotes it


def data_dir() -> Path:
    return Path(IMAGE_ROOT) / "evals" / "learning_loop"


# --------------------------------------------------------------------------
# Scored jobs
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Family:
    id: str
    segment: Segment
    split: Literal["test", "tune"]
    field: str
    spec: Mapping[str, Any]  # the family's entry in templates.yaml


def _families(templates: Mapping[str, Any], seed: int) -> list[_Family]:
    shuffle_rng = random.Random(seed)
    out: list[_Family] = []
    for segment in _SEGMENT_ORDER:
        seg = templates["segments"][segment]
        specs = seg["families"]
        order = list(range(len(specs)))
        shuffle_rng.shuffle(order)
        tune = {order[p] for p in range(len(order)) if p % TUNE_EVERY == TUNE_EVERY - 1}
        for i, spec in enumerate(specs):
            out.append(
                _Family(
                    id=f"{segment}-{i + 1:02d}",
                    segment=segment,
                    split="tune" if i in tune else "test",
                    field=spec.get("field") or seg["field"],
                    spec=spec,
                )
            )
    return out


def _stem(company: str) -> str:
    return company.split(" ", 1)[0]


def _family_companies(rng: random.Random, templates: Mapping[str, Any], fam: _Family) -> list[str]:
    c = templates["companies"]
    if fam.segment == "company_pattern":
        return [c["pattern"][j % len(c["pattern"])] for j in range(JOBS_PER_FAMILY)]
    reserved = {_stem(n) for n in (*c["pattern"], *c["interest"])}
    stems = [s for s in c["stems"] if s not in reserved]
    suffixes = c["suffixes"][fam.field]
    names: list[str] = []
    if fam.segment == "profile_fit":
        names.extend(c["interest"])
    picked = rng.sample(stems, JOBS_PER_FAMILY - len(names))
    names.extend(f"{stem} {rng.choice(suffixes)}" for stem in picked)
    rng.shuffle(names)
    return names


def _location(rng: random.Random, templates: Mapping[str, Any]) -> str:
    if rng.random() < templates["remote_share"]:
        return "Remote (US)"
    return f"{rng.choice(templates['cities'])}, {rng.choice(templates['states'])}"


def _build_jd(
    rng: random.Random,
    templates: Mapping[str, Any],
    fam: _Family,
    company: str,
    location: str,
    title: str,
    listing: str,
) -> str:
    """One job description. ``listing`` is the title as the prose names the role (no employer suffix);
    ``title`` is the full scored title and heads the page."""
    field_pools = templates["fields"][fam.field]
    role = templates["roles"][fam.spec["role"]]
    fmt = {"company": company, "title": listing}
    blurb = rng.choice(field_pools["blurbs"]).format(**fmt)
    summary = rng.choice(field_pools["summaries"]).format(**fmt)
    own_duties = list(role["duties"])
    rng.shuffle(own_duties)
    generic_duties = list(field_pools["duties"])
    rng.shuffle(generic_duties)
    duties = (own_duties + generic_duties)[: rng.randint(5, 7)]
    generic_reqs = list(field_pools["requirements"])
    rng.shuffle(generic_reqs)
    reqs = (list(role["core"]) + generic_reqs)[: rng.randint(4, 6)]
    schedule = rng.choice(field_pools["schedules"])
    benefits = rng.choice(field_pools["benefits"])
    eeo = field_pools["eeo"].format(**fmt)
    lines = [
        company,
        f"{title} - {location}",
        "",
        blurb,
        "",
        "About the role",
        summary,
        "",
        "What you will do",
        *(f"- {d}" for d in duties),
        "",
        "What you bring",
        *(f"- {r}" for r in reqs),
        "",
        "Schedule and pay",
        schedule,
        f"Pay range: {role['pay']}.",
        "",
        "Benefits",
        benefits,
        "",
        eeo,
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Title variants (all vocabulary is in templates.yaml under ``title_variants``)
# --------------------------------------------------------------------------

_VARIANT_ATTEMPTS = 50


def _variant_config(templates: Mapping[str, Any], fam: _Family) -> dict[str, Any]:
    """The family's rules: the defaults, then its field, its segment, then its own ``title_variants``."""
    tv = templates["title_variants"]
    cfg: dict[str, Any] = {k: v for k, v in tv.items() if k != "fields"}
    overrides = (
        tv["fields"].get(fam.field, {}),
        templates["segments"][fam.segment].get("title_variants", {}),
        fam.spec.get("title_variants", {}),
    )
    for override in overrides:
        for key, value in override.items():
            cfg[key] = {**cfg.get(key, {}), **value} if key == "rates" else value
    return cfg


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold()))


def _relayout(rng: random.Random, cfg: Mapping[str, Any], title: str) -> str:
    """Move or bracket the trailing specialty, when the title ends in one the field lists."""
    for spec in sorted(cfg["specialties"], key=len, reverse=True):
        role = title[: -len(spec) - 1]
        if title.endswith(" " + spec) and role:
            return str(rng.choice(cfg["layouts"]).format(role=role, spec=spec))
    return title


def _swap_phrases(rng: random.Random, cfg: Mapping[str, Any], title: str) -> str:
    """Replace phrases of ``title`` by interchangeable ones; the longest phrase wins an overlap."""
    found: list[tuple[int, int, Sequence[str]]] = []
    for group in cfg["swaps"]:
        for phrase in group:
            for hit in re.finditer(rf"(?<!\w){re.escape(phrase)}(?!\w)", title):
                found.append((hit.start(), hit.end(), group))
    found.sort(key=lambda f: (f[0] - f[1], f[0]))  # longest first, then leftmost
    kept: list[tuple[int, int, Sequence[str]]] = []
    for start, end, group in found:
        if not any(start < k_end and k_start < end for k_start, k_end, _ in kept):
            kept.append((start, end, group))
    kept.sort()
    out: list[str] = []
    pos = 0
    for start, end, group in kept:
        out.append(title[pos:start])
        out.append(rng.choice(group) if rng.random() < cfg["rates"]["swap"] else title[start:end])
        pos = end
    out.append(title[pos:])
    return "".join(out)


def _vary_title(rng: random.Random, cfg: Mapping[str, Any], base: str, company: str) -> tuple[str, str]:
    """One job's ``(listing, full)`` title. ``full`` adds the employer when that rule fires."""
    rates = cfg["rates"]
    title = base
    if rng.random() < rates["layout"]:
        title = _relayout(rng, cfg, title)
    title = _swap_phrases(rng, cfg, title)
    if rng.random() < rates["extra"]:
        form = rng.choice(cfg["extras"])
        if not _words(form.replace("{title}", "")) & _words(title):  # never repeat a word already there
            title = form.format(title=title)
    full = title
    if rng.random() < rates["suffix"]:
        full = rng.choice(cfg["suffix_forms"]).format(title=title, company=company)
    return title, full


def _family_titles(
    templates: Mapping[str, Any], fam: _Family, companies: Sequence[str], seed: int
) -> list[tuple[str, str]]:
    """The listing and full title of each of a family's jobs, from the family's own stream (SEED + 2)."""
    rng = random.Random(f"{seed + 2}/{fam.id}")
    cfg = _variant_config(templates, fam)
    base = str(fam.spec["title"])
    for _ in range(_VARIANT_ATTEMPTS):
        titles = [_vary_title(rng, cfg, base, company) for company in companies]
        if len({full for _, full in titles}) < 2:
            continue  # a family with one title tests nothing; draw again
        for _, full in titles:
            if clean_title(full) != full:
                raise ValueError(f"title {full!r} would be changed by clean_title; it is not a real variant")
        return titles
    raise ValueError(f"family {fam.id} gave one title in {_VARIANT_ATTEMPTS} draws; add variation to its rules")


def _jobs(templates: Mapping[str, Any], families: Sequence[_Family], seed: int) -> list[EvalJob]:
    jobs: list[EvalJob] = []
    for fam in families:
        rng = random.Random(f"{seed}/{fam.id}")
        companies = _family_companies(rng, templates, fam)
        titles = _family_titles(templates, fam, companies, seed)
        seen: set[tuple[str, str]] = set()
        for company, (listing, full) in zip(companies, titles, strict=True):
            location = _location(rng, templates)
            for _ in range(20):  # one family never lists the same company and place twice
                if (company, location) not in seen:
                    break
                location = _location(rng, templates)
            seen.add((company, location))
            jobs.append(
                EvalJob(
                    id=f"job-{len(jobs) + 1:04d}",
                    family=fam.id,
                    title=full,
                    company=company,
                    location=location,
                    jd=_build_jd(rng, templates, fam, company, location, full, listing),
                    field=fam.field,
                    segment=fam.segment,
                    split=fam.split,
                    good_fit=fam.segment in FIT_SEGMENTS,
                    outcome="no_interview",
                    target=fam.segment == "target",
                )
            )
    return jobs


def _draw_outcomes(jobs: Sequence[EvalJob], seed: int) -> list[EvalJob]:
    rng = random.Random(seed + 1)
    out: list[EvalJob] = []
    for job in sorted(jobs, key=lambda j: j.id):
        p = P_INTERVIEW_FIT if job.good_fit else P_INTERVIEW_POOR
        outcome: Literal["offer", "interview", "no_interview"] = "no_interview"
        if rng.random() < p:
            outcome = "offer" if rng.random() < P_OFFER_GIVEN_INTERVIEW else "interview"
        out.append(replace(job, outcome=outcome))
    return out


# --------------------------------------------------------------------------
# Scripted history
# --------------------------------------------------------------------------


def _history_entries(
    templates: Mapping[str, Any], families: Sequence[_Family]
) -> list[tuple[_Family | None, Mapping[str, Any]]]:
    """Every scripted record in order: per family, then the unattached extras."""
    entries: list[tuple[_Family | None, Mapping[str, Any]]] = []
    for fam in families:
        seg_rules = templates["segments"][fam.segment].get("history", {})
        for entry in (*seg_rules.get("per_family", []), *fam.spec.get("history", [])):
            entries.append((fam, entry))
    for entry in templates.get("history", {}).get("extra", []):
        entries.append((None, entry))
    return entries


def _entry_title(fam: _Family | None, entry: Mapping[str, Any]) -> str:
    spec = entry.get("title", "exact")
    if spec in ("exact", "short"):
        if fam is None:
            raise ValueError(f"history entry {dict(entry)!r} has no family to take a title from")
        if spec == "short" and "short" not in fam.spec:
            raise ValueError(f"family {fam.spec['title']!r} has no 'short' title")
        return str(fam.spec["title"] if spec == "exact" else fam.spec["short"])
    return str(spec)


def _history(templates: Mapping[str, Any], families: Sequence[_Family], seed: int) -> ScriptedHistory:
    rng = random.Random(f"{seed}/history")
    c = templates["companies"]
    hist_stems = c["history_stems"]
    scopes = dict(_DEFAULT_SCORER_SCOPE)
    rejects: list[RejectRecord] = []
    advances: list[AdvanceRecord] = []
    outcomes: list[OutcomeRecord] = []
    titles: list[str] = []
    pairs: set[tuple[str, str]] = set()
    cap = EVAL_NOW - timedelta(days=1)

    def when(days_before_now: int) -> datetime:
        return EVAL_NOW - timedelta(days=days_before_now, hours=rng.randint(1, 23))

    def later(start: datetime, lo: int, hi: int) -> datetime:
        at = start + timedelta(days=rng.randint(lo, hi), hours=rng.randint(0, 23))
        if at > cap:
            raise ValueError("a scripted outcome falls after the fixed now; give its advance a greater age")
        return at

    for n, (fam, entry) in enumerate(_history_entries(templates, families)):
        job_id = f"hist-{n + 1:03d}"
        title = _entry_title(fam, entry)
        company_ref = entry.get("company")
        if company_ref is not None:
            company = c["pattern"][int(str(company_ref).lstrip("@"))]
        else:
            field = entry.get("field") or (fam.field if fam is not None else None)
            if field is None:
                raise ValueError(f"history entry {dict(entry)!r} needs a family, a company or a field")
            suffixes = c["suffixes"][field]
            company = f"{hist_stems[n % len(hist_stems)]} {suffixes[(n // len(hist_stems)) % len(suffixes)]}"
        if (title, company) in pairs:
            raise ValueError(f"history repeats the pair {title!r} at {company!r}")
        pairs.add((title, company))
        titles.append(title)
        has_outcome = entry.get("outcome", "none") != "none" or entry.get("rejected") is not None
        lo, hi = entry.get("age") or (_OUTCOME_AGE if has_outcome else _DEFAULT_AGE)
        at = when(rng.randint(lo, hi))
        kind = entry["kind"]
        if kind == "reject":
            reason = entry["reason"]
            if isinstance(reason, list):
                reason = rng.choice(reason)
            if reason not in scopes:
                raise ValueError(f"history reason {reason!r} is not one of the shipped labels")
            rejects.append(RejectRecord(job_id, title, company, reason, at))
            continue
        if kind != "advance":
            raise ValueError(f"unknown history kind {kind!r}")
        advances.append(AdvanceRecord(job_id, title, company, at))
        stage = entry.get("outcome", "none")
        last = at
        if stage in ("interview", "offer"):
            last = later(at, 5, 20)
            outcomes.append(OutcomeRecord(job_id, title, company, "interview", last))
        if stage == "offer":
            last = later(last, 7, 15)
            outcomes.append(OutcomeRecord(job_id, title, company, "offer", last))
        rejected = entry.get("rejected")
        if rejected == "before":
            if stage != "none":
                raise ValueError("a rejection 'before' an interview needs an advance with no interview")
            outcomes.append(OutcomeRecord(job_id, title, company, "employer_rejection", later(at, 3, 14), False))
        elif rejected == "after":
            if stage == "none":
                raise ValueError("a rejection 'after' an interview needs an interview record")
            outcomes.append(OutcomeRecord(job_id, title, company, "employer_rejection", later(last, 7, 25), True))

    return ScriptedHistory(
        now=EVAL_NOW,
        rejects=tuple(rejects),
        advances=tuple(advances),
        outcomes=tuple(sorted(outcomes, key=lambda o: (o.job_id, o.kind))),
        scopes=scopes,
        titles=tuple(titles),
    )


def generate(templates: Mapping[str, Any], *, seed: int = SEED) -> tuple[tuple[EvalJob, ...], ScriptedHistory]:
    """Turn the templates into scored jobs and a scripted history. Deterministic."""
    families = _families(templates, seed)
    jobs = _draw_outcomes(_jobs(templates, families, seed), seed)
    history = _history(templates, families, seed)
    scored_pairs = {(j.title, j.company) for j in jobs}
    records: list[RejectRecord | AdvanceRecord] = [*history.rejects, *history.advances]
    for rec in records:
        if (rec.title, rec.company) in scored_pairs:
            raise ValueError(f"history record {rec.job_id} repeats a scored job's title and company")
    return tuple(jobs), history


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------


def _dt(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _history_json(history: ScriptedHistory) -> dict[str, Any]:
    return {
        "now": history.now.isoformat(),
        "scopes": dict(history.scopes),
        "titles": list(history.titles),
        "rejects": [
            {"job_id": r.job_id, "title": r.title, "company": r.company, "reason": r.reason, "at": _dt(r.at)}
            for r in history.rejects
        ],
        "advances": [
            {"job_id": a.job_id, "title": a.title, "company": a.company, "at": _dt(a.at)} for a in history.advances
        ],
        "outcomes": [
            {
                "job_id": o.job_id,
                "title": o.title,
                "company": o.company,
                "kind": o.kind,
                "at": _dt(o.at),
                "after_interview": o.after_interview,
            }
            for o in history.outcomes
        ],
    }


def _jobs_text(jobs: Sequence[EvalJob]) -> str:
    return "".join(json.dumps(asdict(j), sort_keys=True) + "\n" for j in sorted(jobs, key=lambda j: j.id))


def _history_text(history: ScriptedHistory) -> str:
    return json.dumps(_history_json(history), sort_keys=True, indent=1) + "\n"


def write_data(jobs: Sequence[EvalJob], history: ScriptedHistory, out_dir: Path) -> None:
    """Write ``jobs.jsonl`` (sorted by id) and ``history.json`` into ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / _JOBS_FILE).write_text(_jobs_text(jobs), encoding="utf-8")
    (out_dir / _HISTORY_FILE).write_text(_history_text(history), encoding="utf-8")


def _parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def hint_text(history: ScriptedHistory) -> str:
    """Today's feedback hint for the scripted history, built on an in-memory database."""
    conn = db.connect(":memory:")
    try:
        migrate.apply_pending(conn)
        learning_loop.seed_feedback_log(conn, history)
        return learning_loop.hint_block(conn)
    finally:
        conn.close()


def load_data(src_dir: Path | None = None) -> MadeUpData:
    """Load the tracked jobs, history and fixture profile."""
    src = src_dir if src_dir is not None else data_dir()
    jobs = tuple(
        EvalJob(**json.loads(line)) for line in (src / _JOBS_FILE).read_text(encoding="utf-8").splitlines() if line
    )
    raw = json.loads((src / _HISTORY_FILE).read_text(encoding="utf-8"))
    history = ScriptedHistory(
        now=datetime.fromisoformat(raw["now"]),
        rejects=tuple(
            RejectRecord(r["job_id"], r["title"], r["company"], r["reason"], _parse_dt(r["at"])) for r in raw["rejects"]
        ),
        advances=tuple(
            AdvanceRecord(a["job_id"], a["title"], a["company"], _parse_dt(a["at"])) for a in raw["advances"]
        ),
        outcomes=tuple(
            OutcomeRecord(o["job_id"], o["title"], o["company"], o["kind"], _parse_dt(o["at"]), o["after_interview"])
            for o in raw["outcomes"]
        ),
        scopes=raw["scopes"],
        titles=tuple(raw["titles"]),
    )
    templates = yaml.safe_load((src / _TEMPLATES_FILE).read_text(encoding="utf-8"))
    return MadeUpData(
        jobs=jobs,
        history=history,
        profile_text=(src / _PROFILE_REL).read_text(encoding="utf-8"),
        candidate=str(templates["candidate"]).strip(),
    )


def history_for_loop(data: MadeUpData) -> FeedbackHistory:
    """The history as the learning loop reads it, with the scored titles in the IDF corpus."""
    return FeedbackHistory.from_records(
        data.history.rejects,
        data.history.advances,
        corpus_titles=[j.title for j in data.jobs] + list(data.history.titles),
        scopes=data.history.scopes,
        target_role_text=profile.target_role_text(data.profile_text),
        now=data.history.now,
        outcomes=data.history.outcomes,
    )


def data_sha256(src_dir: Path | None = None) -> str:
    """Hash of the jobs, the history, the hint block (when it exists) and every file under ``base/``."""
    src = src_dir if src_dir is not None else data_dir()
    rels = [Path(_JOBS_FILE), Path(_HISTORY_FILE), Path(_HINT_FILE)]
    rels = [r for r in rels if (src / r).is_file()]
    rels += [p.relative_to(src) for p in (src / "base").rglob("*") if p.is_file()]
    digest = hashlib.sha256()
    for rel in sorted(rels, key=lambda r: r.as_posix()):
        digest.update(rel.as_posix().encode() + b"\0" + (src / rel).read_bytes() + b"\0")
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Code-arm report (a measuring aid, not a test)
# --------------------------------------------------------------------------


def code_arm_report(data: MadeUpData, base_score: int) -> str:
    """How far the no-LLM code arm reaches each segment at one base score.

    For every segment: the jobs whose delta is -2, -1, 0 or above 0, then how many families had 0, 1, ... 8 of
    their 8 jobs moved (delta not 0). It measures and decides nothing; no bar is checked here.
    """
    history = history_for_loop(data)
    deltas: dict[str, dict[str, int]] = {}
    for job in data.jobs:
        deltas.setdefault(job.segment, {})[job.id] = shadow_adjustment(
            job.title, job.company, base_score, history, exclude_job_id=job.id
        ).delta
    families: dict[str, list[EvalJob]] = {}
    for job in data.jobs:
        families.setdefault(job.family, []).append(job)
    lines = [f"code arm at base score {base_score}"]
    for segment in _SEGMENT_ORDER:
        by_job = deltas.get(segment)
        if by_job is None:
            continue
        values = list(by_job.values())
        n_fams = sum(1 for fam in families.values() if fam[0].segment == segment)
        lines.append(
            f"{segment}: {len(values)} jobs in {n_fams} families; "
            f"delta -2: {sum(v == -2 for v in values)}, -1: {sum(v == -1 for v in values)}, "
            f"0: {sum(v == 0 for v in values)}, >0: {sum(v > 0 for v in values)}"
        )
        moved = collections.Counter(
            sum(by_job[j.id] != 0 for j in fam) for fam in families.values() if fam[0].segment == segment
        )
        lines.append("  families by jobs moved (0..8): " + " ".join(f"{k}:{moved.get(k, 0)}" for k in range(9)))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m findajob.evals.made_up_data",
        description="Regenerate the tracked made-up data from templates.yaml, or check that it is current.",
    )
    parser.add_argument("--check", action="store_true", help="write nothing; exit 1 if the tracked files differ")
    parser.add_argument(
        "--code-arm-report",
        action="store_true",
        help="write nothing; print how far the no-LLM code arm reaches each segment, at base score 8 and 7",
    )
    args = parser.parse_args(argv)

    src = data_dir()
    if args.code_arm_report:
        data = load_data(src)
        print("\n\n".join(code_arm_report(data, base) for base in (8, 7)))
        return 0
    templates_path = src / _TEMPLATES_FILE
    if not templates_path.is_file():
        print(f"made_up_data: {templates_path} is missing", file=sys.stderr)
        return 3
    jobs, history = generate(yaml.safe_load(templates_path.read_text(encoding="utf-8")))
    if not args.check:
        write_data(jobs, history, src)
        (src / _HINT_FILE).write_text(hint_text(history), encoding="utf-8")
        print(f"wrote {len(jobs)} jobs, {len(history.titles)} history jobs and the hint block to {src}")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        write_data(jobs, history, Path(tmp))
        (Path(tmp) / _HINT_FILE).write_text(hint_text(history), encoding="utf-8")
        stale = [
            name
            for name in (_JOBS_FILE, _HISTORY_FILE, _HINT_FILE)
            if not (src / name).is_file() or (src / name).read_bytes() != (Path(tmp) / name).read_bytes()
        ]
    if stale:
        print(
            f"made_up_data: out of date: {', '.join(stale)}; run python -m findajob.evals.made_up_data", file=sys.stderr
        )
        return 1
    print("made_up_data: tracked files match templates.yaml")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
