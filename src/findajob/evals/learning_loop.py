"""The harness core of the #1331 learning-loop eval.

It builds a scratch base from the made-up data, renders today's feedback hint from the scripted
history, replays the learning-loop code arm, and runs one budgeted scoring pass.

Nothing here reads or writes an instance: the scratch database holds a ``feedback_log`` and no
``jobs`` rows, and no function opens ``cost_log`` for writing. Every scorer is injected, so a test
can pass a fake and never reach the network.

``main`` is the command behind ``scripts/eval_learning_loop.py``. That script sets ``JSP_BASE`` to a
scratch folder before it imports anything from findajob, and ``main`` refuses to start unless findajob
really points at that folder.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from findajob import db, openrouter_models, paths, scoring
from findajob.classification import jd_is_usable
from findajob.db import migrate
from findajob.llm import model_resolver
from findajob.llm.openrouter import CompletionResult
from findajob.location_gate import target_lines
from findajob.scorer_prefilter import prefilter_score
from findajob.scoring import _feedback_clusters, format_feedback_block, score_job
from findajob.scoring_loop import LOOP_VERSION, FeedbackHistory, LoopParams, shadow_adjustment
from findajob.version import findajob_version

if TYPE_CHECKING:
    from findajob.evals.made_up_data import EvalJob, ScriptedHistory

Scorer = Callable[..., tuple[dict[str, object], int, CompletionResult | None]]  # score_job's shape

_BASE_SUBDIR = "base"
_ROLE_REL = Path("roles") / "job_scorer.md"
_SCHEMA_REL = Path("scoring_schema.json")
_BUDGET_EPSILON = 1e-9  # float slack when a sum of cents is compared with the cap
CHARS_PER_TOKEN = 4
ASSUMED_OUTPUT_TOKENS = 400
_PER_MTOK = 1e6
_JD_LIMIT = 6000  # score_job sends at most this many characters of the JD
_LINE = 7
_GUARD_MESSAGE = (
    "eval_learning_loop: findajob is not pointed at the scratch folder; run it through scripts/eval_learning_loop.py"
)
EXIT_REFUSED = 2
EXIT_PRECHECK = 3
EXIT_CAP = 4


# --------------------------------------------------------------------------
# Scratch base and today's hint
# --------------------------------------------------------------------------


def prepare_base(base_dir: Path, *, data: Path, repo_config: Path) -> None:
    """Fill an empty ``base_dir`` with the fixture base, the scorer role and the scoring schema.

    Copies ``data/base/**``, then ``repo_config/roles/job_scorer.md`` and
    ``repo_config/scoring_schema.json`` into ``config/``. Creates ``data/`` and ``logs/``. Nothing
    else is copied. Refuses a ``base_dir`` that already holds anything.
    """
    if base_dir.exists() and any(base_dir.iterdir()):
        raise ValueError(f"scratch base {base_dir} is not empty")
    base_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(data / _BASE_SUBDIR, base_dir, dirs_exist_ok=True)
    roles = base_dir / "config" / "roles"
    roles.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(repo_config / _ROLE_REL, roles / _ROLE_REL.name)
    shutil.copyfile(repo_config / _SCHEMA_REL, base_dir / "config" / _SCHEMA_REL.name)
    (base_dir / "data").mkdir(exist_ok=True)
    (base_dir / "logs").mkdir(exist_ok=True)


def open_scratch_db(base_dir: Path) -> sqlite3.Connection:
    """Open ``base_dir/data/pipeline.db`` and bring it to the head migration."""
    (base_dir / "data").mkdir(parents=True, exist_ok=True)
    conn = db.connect(base_dir / "data" / "pipeline.db")
    migrate.apply_pending(conn)
    return conn


def seed_feedback_log(conn: sqlite3.Connection, history: ScriptedHistory) -> int:
    """Insert one ``feedback_log`` row per scripted reject. Returns the row count.

    ``relevance_score`` is NULL and ``jd_excerpt`` is empty. ``created_at`` is naive UTC. No
    ``jobs`` row is inserted (``_feedback_clusters`` LEFT JOINs ``jobs``), and nothing for an
    employer rejection, which never reaches ``feedback_log``.
    """
    rows = [
        (
            r.job_id,
            r.title,
            r.company,
            None,
            r.reason,
            "",
            (r.at if r.at is not None else history.now).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        )
        for r in history.rejects
    ]
    conn.executemany(
        "INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason, jd_excerpt, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return len(rows)


def hint_block(conn: sqlite3.Connection) -> str:
    """Today's hint for the scorer, exactly as ``scoring`` builds it from ``feedback_log``."""
    return format_feedback_block(_feedback_clusters(conn))


# --------------------------------------------------------------------------
# The code arm
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CodeScore:
    score: int | None
    delta: int
    status: str


def code_arm(
    jobs: Sequence[EvalJob],
    base: Mapping[str, int | None],
    history: FeedbackHistory,
    *,
    params: LoopParams = LoopParams(),  # noqa: B008 - frozen dataclass, safe default
) -> dict[str, CodeScore]:
    """Replay the learning-loop trial over ``jobs`` from their base scores. No LLM call.

    ``shadow_adjustment`` is pure and reads the history's own fixed ``now``. A job with no base
    score has nothing to adjust and gets ``CodeScore(None, 0, "no_score")``. The labels are not read.
    """
    out: dict[str, CodeScore] = {}
    for job in jobs:
        base_score = base.get(job.id)
        if base_score is None:
            out[job.id] = CodeScore(None, 0, "no_score")
            continue
        r = shadow_adjustment(job.title, job.company, base_score, history, exclude_job_id=job.id, params=params)
        out[job.id] = CodeScore(r.would_score, r.delta, r.status)
    return out


# --------------------------------------------------------------------------
# The budgeted LLM pass
# --------------------------------------------------------------------------


class Budget:
    """A spend cap that never lets a call start past it.

    ``reserve()`` admits a call only when what is spent, plus every reserved call at
    ``per_call_usd``, plus this one, stays within ``max_usd``. ``settle()`` frees the reservation
    and books the call's reported cost (nothing for an unbilled call).
    """

    def __init__(self, *, max_usd: float, per_call_usd: float) -> None:
        self._max = max_usd
        self._per_call = per_call_usd
        self._spent = 0.0
        self._in_flight = 0
        self._lock = threading.Lock()

    def reserve(self) -> bool:
        with self._lock:
            if self._spent + (self._in_flight + 1) * self._per_call > self._max + _BUDGET_EPSILON:
                return False
            self._in_flight += 1
            return True

    def settle(self, cost_usd: float | None) -> None:
        with self._lock:
            self._in_flight -= 1
            self._spent += cost_usd or 0.0

    @property
    def spent(self) -> float:
        with self._lock:
            return self._spent

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight


@dataclass(frozen=True)
class PassResult:
    scores: dict[str, int | None]
    models: frozenset[str]
    cost_usd: float
    calls: int
    failures: int
    stopped: bool


def _score_of(score_dict: Mapping[str, object]) -> int | None:
    value = score_dict.get("relevance_score")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def run_llm_pass(
    jobs: Sequence[EvalJob],
    *,
    profile_text: str,
    feedback_block: str,
    budget: Budget,
    scorer: Scorer = score_job,
    workers: int = 4,
) -> PassResult:
    """Score ``jobs`` once with ``feedback_block``, within ``budget``.

    A call is reserved before it is submitted and settled with its reported ``cost_usd`` (0 when
    the scorer returns no completion). Once ``reserve()`` refuses, nothing more is submitted and
    ``stopped`` is True; a job never submitted has no entry in ``scores``. A score that is not an
    int (manual review, a failure, a raised error) is recorded as None and counted in ``failures``.
    Scores are keyed by job id, so the outcome does not depend on completion order.
    """

    def work(job: EvalJob) -> tuple[int | None, CompletionResult | None]:
        completion: CompletionResult | None = None
        try:
            score_dict, _latency, completion = scorer(
                job.title,
                job.company,
                job.location,
                job.jd,
                candidate_profile=profile_text,
                feedback_block=feedback_block,
            )
            return _score_of(score_dict), completion
        except Exception:
            return None, completion
        finally:
            budget.settle(completion.cost_usd if completion is not None else None)

    scores: dict[str, int | None] = {}
    models: set[str] = set()
    cost = 0.0
    calls = 0
    stopped = False
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = []
        for job in jobs:
            if not budget.reserve():
                stopped = True
                break
            calls += 1
            futures.append((job.id, pool.submit(work, job)))
        for job_id, future in futures:
            score, completion = future.result()
            scores[job_id] = score
            if completion is not None:
                models.add(completion.model)
                cost += completion.cost_usd
    return PassResult(
        scores=dict(sorted(scores.items())),
        models=frozenset(models),
        cost_usd=cost,
        calls=calls,
        failures=sum(v is None for v in scores.values()),
        stopped=stopped,
    )


# --------------------------------------------------------------------------
# The cost estimate
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Estimate:
    calls: int
    passes: int
    jobs: int
    input_tokens: int
    output_tokens: int
    usd: float | None
    model: str
    price_source: str


def _call_tokens(job: EvalJob, *, profile_text: str, feedback_block: str, role_text: str, target_block: str) -> int:
    """Input tokens of one scoring call, with the prefix and the tail built as ``score_job`` builds them."""
    effective_jd = (
        job.jd if jd_is_usable(job.jd) else "[Job description unavailable — score from title and company only]"
    )
    cached_prefix = f"CANDIDATE PROFILE:\n{profile_text}\n{target_block}{feedback_block}\n\n---\n\n"
    job_tail = (
        f"Evaluate this job posting for the candidate described above.\n"
        f"Job: {job.title} at {job.company}\n"
        f"Location: {job.location}\n"
        f"JD:\n{effective_jd[:_JD_LIMIT]}"
    )
    return math.ceil((len(role_text) + len(cached_prefix) + len(job_tail)) / CHARS_PER_TOKEN)


def _target_block() -> str:
    targets = target_lines()
    return (
        "\nTARGET LOCATIONS (config/target_locations.txt):\n" + "".join(f"- {t}\n" for t in targets) if targets else ""
    )


def _usd(input_tokens: int, output_tokens: int, prices: tuple[float, float] | None) -> float | None:
    if prices is None:
        return None
    return input_tokens * prices[0] / _PER_MTOK + output_tokens * prices[1] / _PER_MTOK


def estimate(
    jobs: Sequence[EvalJob],
    *,
    profile_text: str,
    hint: str,
    role_text: str,
    passes: int,
    model: str,
    prices: tuple[float, float] | None,
    price_source: str,
) -> Estimate:
    """What ``passes`` scoring passes over ``jobs`` would cost. One pass carries the hint; the rest do not.

    The two-pass run is arm 1 (no hint) and arm 2 (the hint). A third pass scores arm 1 again.
    Output is assumed at ``ASSUMED_OUTPUT_TOKENS`` a call, and prompt caching is not counted.
    """
    if passes not in (2, 3):
        raise ValueError(f"passes must be 2 or 3, not {passes}")
    target_block = _target_block()
    plain = sum(
        _call_tokens(j, profile_text=profile_text, feedback_block="", role_text=role_text, target_block=target_block)
        for j in jobs
    )
    hinted = sum(
        _call_tokens(j, profile_text=profile_text, feedback_block=hint, role_text=role_text, target_block=target_block)
        for j in jobs
    )
    input_tokens = hinted + (passes - 1) * plain
    calls = passes * len(jobs)
    output_tokens = calls * ASSUMED_OUTPUT_TOKENS
    return Estimate(
        calls=calls,
        passes=passes,
        jobs=len(jobs),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        usd=_usd(input_tokens, output_tokens, prices),
        model=model,
        price_source=price_source,
    )


def _max_call_usd(
    jobs: Sequence[EvalJob], *, profile_text: str, hint: str, role_text: str, prices: tuple[float, float]
) -> float:
    """The dearest single call in the run (a hinted one), so the cap never relies on an average."""
    target_block = _target_block()
    tokens = max(
        _call_tokens(j, profile_text=profile_text, feedback_block=hint, role_text=role_text, target_block=target_block)
        for j in jobs
    )
    return _usd(tokens, ASSUMED_OUTPUT_TOKENS, prices) or 0.0


_NO_PRICE = "no price is available for this model"


def estimate_text(e: Estimate, repeat: Estimate | None = None) -> str:
    """The estimate as printed: the two-pass line, the three-pass line (when given) and the way to run it."""
    price = _NO_PRICE if e.usd is None else f"about ${e.usd:.2f} at {e.price_source}"
    lines = [
        f"Estimate only, not a quote: {e.calls:,} calls to {e.model} ({e.passes} passes over {e.jobs:,} made-up "
        f"jobs), about {e.input_tokens:,} input and {e.output_tokens:,} output tokens, {price}. "
        f"Output is assumed at {ASSUMED_OUTPUT_TOKENS} tokens a call, and prompt caching is not counted. "
        "Nothing has been called."
    ]
    if repeat is not None:
        cost3 = _NO_PRICE if repeat.usd is None else f"about ${repeat.usd:.2f}"
        lines.append(f"With the extra no-history pass (--repeat-arm1): {repeat.calls:,} calls, {cost3}.")
    lines.append("To run it, add --run --max-usd <dollars>.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The command
# --------------------------------------------------------------------------

_PASS_PLAN = (("arm1", False), ("arm2", True), ("arm1_repeat", False))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sample(jobs: Sequence[EvalJob], families: int, per_family: int | None) -> list[EvalJob]:
    """``families`` test families, taken round-robin across segments in file order.

    Each family keeps its first ``per_family`` jobs (all of them when ``per_family`` is None).
    """
    by_family: dict[str, list[EvalJob]] = {}
    for job in jobs:
        if job.split == "test":
            by_family.setdefault(job.family, []).append(job)
    by_segment: dict[str, list[str]] = {}
    for family, members in by_family.items():
        by_segment.setdefault(members[0].segment, []).append(family)
    chosen: list[str] = []
    depth = 0
    while len(chosen) < families and any(depth < len(f) for f in by_segment.values()):
        for segment_families in by_segment.values():
            if depth < len(segment_families) and len(chosen) < families:
                chosen.append(segment_families[depth])
        depth += 1
    out: list[EvalJob] = []
    for family in chosen:
        members = by_family[family]
        out.extend(members if per_family is None else members[:per_family])
    return out


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eval_learning_loop.py",
        description="Score a made-up job set without and with the learning loop. Prints an estimate and calls "
        "nothing unless --run is given.",
    )
    parser.add_argument("--rates", nargs=2, type=float, metavar=("IN", "OUT"), help="USD per million tokens, offline")
    parser.add_argument("--repeat-arm1", action="store_true", help="add a third pass: arm 1 scored again")
    parser.add_argument("--run", action="store_true", help="call the LLM (needs --max-usd)")
    parser.add_argument("--max-usd", type=float, help="hard spending cap in dollars")
    parser.add_argument("--jobs-per-family", type=int, help="with --sample-families: first J jobs of each family")
    parser.add_argument("--sample-families", type=int, help="probe: only K test families (needs --run)")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--keep-scratch", action="store_true", help="keep the scratch folder")
    return parser


def _refuse(message: str, code: int) -> int:
    print(f"eval_learning_loop: {message}", file=sys.stderr)
    return code


def _guard_ok(base_dir: Path) -> bool:
    base = Path(paths.BASE).resolve()
    return (
        base == base_dir.resolve()
        and base != Path(paths.IMAGE_ROOT).resolve()
        and scoring.DB_PATH == f"{base_dir}/data/pipeline.db"
    )


def main(
    argv: Sequence[str],
    *,
    base_dir: Path,
    data_dir: Path | None = None,
    results_dir: Path | None = None,
) -> int:
    """Run the eval command. ``base_dir`` is the scratch folder findajob was pointed at.

    ``data_dir`` and ``results_dir`` are test seams; their defaults are the tracked folders.
    Exit codes: 0 done; 2 refused (guard or flags); 3 a pre-run check failed; 4 stopped at the cap.
    """
    if not _guard_ok(base_dir):
        print(_GUARD_MESSAGE, file=sys.stderr)
        return EXIT_REFUSED
    keep = False
    try:
        args = _parser().parse_args(argv)
        keep = args.keep_scratch
        sampling = args.sample_families is not None
        if args.run and args.max_usd is None:
            return _refuse("--run needs --max-usd <dollars>", EXIT_REFUSED)
        if args.max_usd is not None and not args.run:
            return _refuse("--max-usd only applies with --run", EXIT_REFUSED)
        if sampling and not args.run:
            return _refuse("--sample-families needs --run", EXIT_REFUSED)
        if args.jobs_per_family is not None and not sampling:
            return _refuse("--jobs-per-family needs --sample-families", EXIT_REFUSED)
        if (args.sample_families or 1) < 1 or (args.jobs_per_family or 1) < 1 or args.workers < 1:
            return _refuse("--sample-families, --jobs-per-family and --workers must be at least 1", EXIT_REFUSED)
        if args.rates is not None and min(args.rates) < 0:
            return _refuse("--rates must not be negative", EXIT_REFUSED)
        if args.max_usd is not None and not args.max_usd > 0:
            return _refuse("--max-usd must be more than zero", EXIT_REFUSED)

        from findajob.evals import made_up_data  # noqa: PLC0415 - made_up_data imports this module

        src = data_dir if data_dir is not None else made_up_data.data_dir()
        if not (src / "jobs.jsonl").is_file():
            return _refuse(f"no made-up data at {src}; run this from a findajob checkout", EXIT_PRECHECK)
        today = datetime.now(UTC).date().isoformat()
        out_dir = results_dir if results_dir is not None else src / "results"
        results_path = out_dir / f"{today}.json"
        if args.run and not sampling and results_path.exists():
            return _refuse(f"{results_path} already exists; it is never overwritten", EXIT_REFUSED)
        if args.run and not os.environ.get("OPENROUTER_API_KEY", "").strip():
            return _refuse("OPENROUTER_API_KEY is not set in the environment", EXIT_PRECHECK)

        prepare_base(base_dir, data=src, repo_config=Path(paths.IMAGE_ROOT) / "config")
        data = made_up_data.load_data(src)
        conn = open_scratch_db(base_dir)
        try:
            seed_feedback_log(conn, data.history)
            hint = hint_block(conn)
        finally:
            conn.close()
        if not hint.strip():
            return _refuse("the hint block is empty, so arm 2 would equal arm 1", EXIT_PRECHECK)
        hits = [
            j.id
            for j in data.jobs
            if prefilter_score(j.title, j.company, jd_is_usable(j.jd), location=j.location)[0] is not None
        ]
        if hits:
            return _refuse(
                f"{len(hits)} made-up jobs hit the prefilter (first: {hits[0]}); they would never reach the AI",
                EXIT_PRECHECK,
            )

        role_path = base_dir / "config" / "roles" / "job_scorer.md"
        role_text = role_path.read_text(encoding="utf-8")
        resolved = model_resolver.resolve("job_scorer", roles_dir=role_path.parent)
        prices: tuple[float, float] | None
        if args.rates is not None:
            prices, price_source = (args.rates[0], args.rates[1]), "the rates given with --rates"
        else:
            listed = openrouter_models.fetch_models()
            info = listed.get(resolved.api_id) if listed else None
            prices = (info.input_per_mtok, info.output_per_mtok) if info else None
            price_source = f"OpenRouter's price list on {today}"

        jobs = list(data.jobs)
        if sampling:
            jobs = _sample(jobs, args.sample_families, args.jobs_per_family)

        def estimate_for(passes: int) -> Estimate:
            return estimate(
                jobs,
                profile_text=data.profile_text,
                hint=hint,
                role_text=role_text,
                passes=passes,
                model=resolved.log_id,
                prices=prices,
                price_source=price_source,
            )

        est2, est3 = estimate_for(2), estimate_for(3)
        if not args.run:
            print(estimate_text(est2, est3))
            return 0
        if prices is None:
            return _refuse(f"{_NO_PRICE}; give --rates IN OUT", EXIT_PRECHECK)

        keep = keep or sampling
        planned = est3 if args.repeat_arm1 else est2
        code, keep_after = _run(
            args=args,
            jobs=jobs,
            data=data,
            src=src,
            hint=hint,
            role_text=role_text,
            base_dir=base_dir,
            results_path=results_path,
            planned=planned,
            per_call_usd=_max_call_usd(
                jobs, profile_text=data.profile_text, hint=hint, role_text=role_text, prices=prices
            ),
            sampling=sampling,
            today=today,
        )
        keep = keep or keep_after
        return code
    finally:
        if not keep and base_dir.exists():
            shutil.rmtree(base_dir)
        elif keep:
            print(f"Scratch folder kept: {base_dir}")


def _run(
    *,
    args: argparse.Namespace,
    jobs: Sequence[EvalJob],
    data: Any,
    src: Path,
    hint: str,
    role_text: str,
    base_dir: Path,
    results_path: Path,
    planned: Estimate,
    per_call_usd: float,
    sampling: bool,
    today: str,
) -> tuple[int, bool]:
    """The paid part: the passes, the code arms, the results file. Returns (exit code, keep the scratch)."""
    from findajob.evals import made_up_data  # noqa: PLC0415 - made_up_data imports this module

    budget = Budget(max_usd=args.max_usd, per_call_usd=per_call_usd)
    plan = [(name, hint if hinted else "") for name, hinted in _PASS_PLAN if name != "arm1_repeat" or args.repeat_arm1]
    done: dict[str, PassResult] = {}
    for name, block in plan:
        result = run_llm_pass(
            jobs,
            profile_text=data.profile_text,
            feedback_block=block,
            budget=budget,
            scorer=score_job,
            workers=args.workers,
        )
        done[name] = result
        if result.stopped:
            break
    calls = sum(r.calls for r in done.values())
    failures = sum(r.failures for r in done.values())
    actual = sum(r.cost_usd for r in done.values())
    complete = len(done) == len(plan) and not any(r.stopped for r in done.values())
    submitted = sum(len(r.scores) for r in done.values())
    never_submitted = len(plan) * len(jobs) - submitted

    def scores_of(name: str) -> dict[str, int | None]:
        return done[name].scores if name in done else {}

    arm1, arm2 = scores_of("arm1"), scores_of("arm2")
    history = made_up_data.history_for_loop(data)
    if complete or sampling:
        arm3 = code_arm(jobs, arm1, history)
        derived = code_arm(jobs, arm2, history)
    else:
        arm3, derived = {}, {}
    not_run = CodeScore(None, 0, "not_run")
    repeat = scores_of("arm1_repeat")
    rows = []
    for job in sorted(jobs, key=lambda j: j.id):
        a3, dv = arm3.get(job.id, not_run), derived.get(job.id, not_run)
        rows.append(
            {
                "id": job.id,
                "family": job.family,
                "split": job.split,
                "segment": job.segment,
                "good_fit": job.good_fit,
                "outcome": job.outcome,
                "target": job.target,
                "arm1": arm1.get(job.id),
                "arm2": arm2.get(job.id),
                "arm1_repeat": repeat.get(job.id),
                "arm3": a3.score,
                "derived": dv.score,
                "arm3_status": a3.status,
                "derived_status": dv.status,
            }
        )
    results = {
        "schema": 1,
        "written_at": datetime.now(UTC).isoformat(),
        "run_date": today,
        "llm_run_date": today,
        "replayed": False,
        "complete": complete and not sampling,
        "models": sorted({m for r in done.values() for m in r.models}),
        "role_sha256": _sha256(base_dir / "config" / "roles" / "job_scorer.md"),
        "schema_sha256": _sha256(base_dir / "config" / "scoring_schema.json"),
        "data_sha256": made_up_data.data_sha256(src),
        "app_version": findajob_version(),
        "loop_version": LOOP_VERSION,
        "loop_params": dataclasses.asdict(LoopParams()),
        "corpus_size": history.corpus_size,
        "estimate_usd": planned.usd,
        "actual_usd": actual,
        "calls": calls,
        "failures": failures,
        "repeat_arm1": bool(args.repeat_arm1),
        "jobs": rows,
    }
    text = json.dumps(results, sort_keys=True, indent=1) + "\n"
    scratch_results = base_dir / "results.json"
    if sampling or not complete:
        scratch_results.write_text(text, encoding="utf-8")
    if not complete:
        print(
            f"Stopped at the spending cap: ${actual:.4f} reported of ${args.max_usd:.2f}. "
            f"{never_submitted:,} of {len(plan) * len(jobs):,} calls were never submitted. "
            f"Partial results: {scratch_results}"
        )
        return EXIT_CAP, True
    if sampling:
        per_call = actual / calls if calls else 0.0
        print(f"Probe: {calls} calls, ${actual:.4f} reported by the provider (${per_call:.5f} a call).")
        both = [
            (a, b) for a, b in ((arm1.get(j.id), repeat.get(j.id)) for j in jobs) if a is not None and b is not None
        ]
        if args.repeat_arm1:
            flips = sum((a >= _LINE) != (b >= _LINE) for a, b in both)
            print(f"Scored twice with no history, {flips} of {len(both)} jobs landed on the other side of {_LINE}.")
        else:
            print("Scored twice with no history: not run (add --repeat-arm1).")
        print(f"{failures} calls gave no score. Results: {scratch_results}")
        return 0, True
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(text, encoding="utf-8")
    print(f"Done: {calls:,} calls, ${actual:.4f} reported by the provider, {failures} calls gave no score.")
    print(f"Results: {results_path}")
    return 0, False
