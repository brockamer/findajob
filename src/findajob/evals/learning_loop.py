"""The harness core of the #1331 learning-loop eval.

It builds a scratch base from the made-up data, renders today's feedback hint from the scripted
history, replays the learning-loop code arm, and runs one budgeted scoring pass.

Nothing here reads or writes an instance: the only database is the scratch one, which holds a
``feedback_log`` and no ``jobs`` rows (``open_scratch_db``, ``seed_feedback_log`` and ``hint_block``
touch it), and no function opens ``cost_log`` for writing. The instance spend ceiling does not apply
here; the ``--max-usd`` cap is the only limit. The estimate, the budget, ``code_arm`` and the results
builders are pure. Every scorer is injected, so a test can pass a fake and never reach the network.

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
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from findajob import audit, db, openrouter_models, paths, scoring, spend_ceiling
from findajob.classification import jd_is_usable
from findajob.db import migrate
from findajob.evals import report
from findajob.llm import model_resolver
from findajob.llm.openrouter import DEFAULT_MAX_TOKENS, CompletionResult, _read_role_file
from findajob.location_gate import target_lines
from findajob.notifications import ntfy
from findajob.profile import target_company_names
from findajob.scorer_prefilter import prefilter_score
from findajob.scoring import _feedback_clusters, format_feedback_block, score_job
from findajob.scoring_loop import LOOP_VERSION, FeedbackHistory, LoopParams, is_tier1, shadow_adjustment
from findajob.version import findajob_version

if TYPE_CHECKING:
    from findajob.evals.made_up_data import EvalJob, ScriptedHistory

Scorer = Callable[..., tuple[dict[str, object], int, CompletionResult | None]]  # score_job's shape

_BASE_SUBDIR = "base"
_ROLE_REL = Path("roles") / "job_scorer.md"
_SCHEMA_REL = Path("scoring_schema.json")
_RESULTS_SCHEMA = 1
_BUDGET_EPSILON = 1e-9  # float slack when a sum of cents is compared with the cap
CHARS_PER_TOKEN = 4
ASSUMED_OUTPUT_TOKENS = 400
_PER_MTOK = 1e6
_JD_LIMIT = 6000  # score_job sends at most this many characters of the JD
_LINE = 7
_MAX_FAILURE_PERCENT = 1  # more no-score calls than this share of the planned calls: not published
_GUARD_MESSAGE = (
    "eval_learning_loop: findajob is not pointed at the scratch folder; run it through scripts/eval_learning_loop.py"
)
EXIT_REFUSED = 2
EXIT_PRECHECK = 3
EXIT_CAP = 4


# --------------------------------------------------------------------------
# Scratch base and the old hint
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
    """The old hint (dropped from live scoring in #1391), exactly as ``scoring`` formats it from ``feedback_log``."""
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
    tier1_companies: Sequence[str] = (),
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
        r = shadow_adjustment(
            job.title,
            job.company,
            base_score,
            history,
            exclude_job_id=job.id,
            params=params,
            tier1=is_tier1(job.company, tier1_companies),
        )
        out[job.id] = CodeScore(r.would_score, r.delta, r.status)
    return out


# --------------------------------------------------------------------------
# The budgeted LLM pass
# --------------------------------------------------------------------------


MAX_CONSECUTIVE_FAILURES = 10  # a pass that fails this many calls in a row is aborted


class Budget:
    """A spend cap that never lets a call start past it.

    ``reserve()`` admits a call only when what is spent, plus every reserved call at
    ``per_call_usd``, plus this one, stays within ``max_usd``. ``within_cap()`` repeats that
    test just before a call is made. ``settle()`` frees the reservation and books the call's
    reported cost (nothing for an unbilled call).

    The cap is a bound, not a promise. A call that costs more than ``per_call_usd`` can push the
    spend past ``max_usd``, by at most ``workers`` x (real cost - ``per_call_usd``): ``run_llm_pass``
    keeps at most ``workers`` calls reserved and unsettled at once. A real response that carries no
    ``usage.cost`` is booked as $0.00 by ``findajob.llm.openrouter`` itself, so this class cannot see
    it. That gap is known and is not closed here.

    The cap counts booked cost only, and the ``workers`` bound above holds for booked cost. ``complete()``
    retries rate-limit, upstream and network errors (a read timeout counts as network) up to
    ``DEFAULT_MAX_ATTEMPTS`` times per call, and a timed-out or retried attempt may still be billed by the
    provider without ever reaching ``cost_usd``; a call that fails on every attempt books $0 unless its
    error carries usage (``scoring.score_job`` books that, see its ``billed`` result). That
    spend is possible, is not counted here, and is not bounded by ``workers``. The abort after
    ``MAX_CONSECUTIVE_FAILURES`` failures in a row and the 1% publish gate limit a sustained run of such
    failures; they do not remove the possibility.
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

    def within_cap(self) -> bool:
        """True while the spend plus every reserved call (this one included) is within the cap."""
        with self._lock:
            return self._spent + self._in_flight * self._per_call <= self._max + _BUDGET_EPSILON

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
    """One pass. A job that was never submitted has no entry in ``scores`` (``never_submitted`` counts them);
    a job whose call ran and gave no score has ``None``.

    ``stopped``: the spending cap ended the pass. ``aborted``: the pass submitted nothing more, either because
    ``MAX_CONSECUTIVE_FAILURES`` calls failed in a row or because ``too_many_failures`` is set: the failures
    so far passed ``failure_limit``, so the run can no longer be published. ``errors`` maps a job id to the
    exception type name of a raised error, or ``no_score``; it never holds message text, which may carry a key
    or a URL.
    """

    scores: dict[str, int | None]
    models: frozenset[str]
    cost_usd: float
    calls: int
    failures: int
    stopped: bool
    aborted: bool = False
    never_submitted: int = 0
    errors: dict[str, str] = dataclasses.field(default_factory=dict)
    too_many_failures: bool = False


def _score_of(score_dict: Mapping[str, object]) -> int | None:
    value = score_dict.get("relevance_score")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class _Outcome:
    ran: bool
    score: int | None = None
    completion: CompletionResult | None = None
    error: str | None = None


def run_llm_pass(
    jobs: Sequence[EvalJob],
    *,
    profile_text: str,
    feedback_block: str,
    budget: Budget,
    scorer: Scorer = score_job,
    workers: int = 4,
    on_abort: Callable[[PassResult], None] | None = None,
    failure_limit: int | None = None,
    prior_failures: int = 0,
) -> PassResult:
    """Score ``jobs`` once with ``feedback_block``, within ``budget``.

    At most ``workers`` calls are reserved and unsettled at any moment: the next job is not reserved
    until a slot frees, so ``budget`` sees real spend before it admits more. A call is reserved
    before it is submitted, re-checked against the cap just before the scorer runs (a skipped call
    counts as never submitted and sets ``stopped``), and settled with its reported ``cost_usd`` (0 when
    the scorer returns no completion). Once the cap refuses, nothing more is submitted and ``stopped``
    is True. A score that is not an int (manual review, a failure, a raised error) is recorded as None
    and counted in ``failures``; after ``MAX_CONSECUTIVE_FAILURES`` in a row the pass sets ``aborted``
    and submits nothing more. With ``failure_limit`` set, the pass also stops submitting once
    ``prior_failures`` (failures of earlier passes) plus its own failures exceed that limit, and sets
    ``too_many_failures``; the calls already in flight finish and are kept. Scores are keyed by job id, so the
    outcome does not depend on completion order.

    On any exit through an exception (a KeyboardInterrupt included) the queued calls are cancelled, the
    calls already in flight are waited for, ``on_abort`` is given what was paid for, and the exception is
    re-raised. The wait includes the retries of each in-flight call, so an interrupt can take a few
    minutes to return (up to about 3 x 60 s plus backoff).
    """
    slots = threading.BoundedSemaphore(max(1, workers))
    streak_lock = threading.Lock()
    streak = [0]
    abort = threading.Event()
    over_cap = threading.Event()
    over_limit = threading.Event()
    failed = [prior_failures]

    def work(job: EvalJob) -> _Outcome:
        completion: CompletionResult | None = None
        try:
            if abort.is_set():
                return _Outcome(ran=False)
            if not budget.within_cap():
                over_cap.set()
                return _Outcome(ran=False)
            score: int | None = None
            error: str | None = None
            try:
                score_dict, _latency, completion = scorer(
                    job.title,
                    job.company,
                    job.location,
                    job.jd,
                    candidate_profile=profile_text,
                    feedback_block=feedback_block,
                )
                score = _score_of(score_dict)
                if score is None:
                    error = "no_score"
            except Exception as exc:
                error = type(exc).__name__
            with streak_lock:
                streak[0] = 0 if score is not None else streak[0] + 1
                if streak[0] >= MAX_CONSECUTIVE_FAILURES:
                    abort.set()
                if score is None:
                    failed[0] += 1
                    if failure_limit is not None and failed[0] > failure_limit:
                        over_limit.set()
                        abort.set()
            return _Outcome(ran=True, score=score, completion=completion, error=error)
        finally:
            budget.settle(completion.cost_usd if completion is not None else None)
            slots.release()

    def collect(done: Sequence[tuple[str, _Outcome]], *, stopped: bool) -> PassResult:
        scores: dict[str, int | None] = {}
        errors: dict[str, str] = {}
        models: set[str] = set()
        cost = 0.0
        for job_id, outcome in done:
            if not outcome.ran:
                continue
            scores[job_id] = outcome.score
            if outcome.error is not None:
                errors[job_id] = outcome.error
            if outcome.completion is not None:
                models.add(outcome.completion.model)
                cost += outcome.completion.cost_usd
        return PassResult(
            scores=dict(sorted(scores.items())),
            models=frozenset(models),
            cost_usd=cost,
            calls=len(scores),
            failures=sum(v is None for v in scores.values()),
            stopped=stopped,
            aborted=abort.is_set(),
            never_submitted=len(jobs) - len(scores),
            errors=dict(sorted(errors.items())),
            too_many_failures=over_limit.is_set(),
        )

    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    futures: list[tuple[str, Future[_Outcome]]] = []
    stopped = False
    try:
        for job in jobs:
            slots.acquire()
            if abort.is_set():
                slots.release()
                break
            if not budget.reserve():
                slots.release()
                stopped = True
                break
            futures.append((job.id, pool.submit(work, job)))
        outcomes = [(job_id, future.result()) for job_id, future in futures]
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        if on_abort is not None:
            finished = [
                (job_id, f.result())
                for job_id, f in futures
                if f.done() and not f.cancelled() and f.exception() is None
            ]
            on_abort(collect(finished, stopped=stopped or over_cap.is_set()))
        raise
    pool.shutdown()
    return collect(outcomes, stopped=stopped or over_cap.is_set())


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
    # What one call can cost at most (the dearest input, and the request's whole output limit): the figure the
    # spending cap reserves per call. None when there is no price.
    worst_call_usd: float | None = None
    max_output_tokens: int | None = None


def _role_max_tokens(role_path: Path) -> int:
    """The output limit the scoring request carries: the role's ``max_tokens``, else the client default."""
    front, _body = _read_role_file(role_path)
    try:
        return int(front.get("max_tokens", DEFAULT_MAX_TOKENS))
    except (TypeError, ValueError):
        return DEFAULT_MAX_TOKENS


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
    max_output_tokens: int = DEFAULT_MAX_TOKENS,
) -> Estimate:
    """What ``passes`` scoring passes over ``jobs`` would cost. One pass carries the hint; the rest do not.

    The two-pass run is arm 1 (no hint) and arm 2 (the hint). A third pass scores arm 1 again.
    The expected figure assumes ``ASSUMED_OUTPUT_TOKENS`` a call and counts no prompt caching.
    ``worst_call_usd`` is the dearest single call at ``max_output_tokens``: the spending cap reserves it.
    """
    if passes not in (2, 3):
        raise ValueError(f"passes must be 2 or 3, not {passes}")
    target_block = _target_block()
    plain = sum(
        _call_tokens(j, profile_text=profile_text, feedback_block="", role_text=role_text, target_block=target_block)
        for j in jobs
    )
    hinted_each = [
        _call_tokens(j, profile_text=profile_text, feedback_block=hint, role_text=role_text, target_block=target_block)
        for j in jobs
    ]
    hinted = sum(hinted_each)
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
        worst_call_usd=_usd(max(hinted_each, default=0), max_output_tokens, prices),
        max_output_tokens=max_output_tokens,
    )


_NO_PRICE = "no price is available for this model"


def _cap_minimum(worst_total: float) -> float:
    """The smallest ``--max-usd`` that can be typed and is not below ``worst_total``: rounded up to the cent.

    It can err a cent upward (never down), so the printed figure is always accepted.
    """
    return math.ceil(worst_total * 100) / 100


def estimate_text(e: Estimate, repeat: Estimate | None = None) -> str:
    """The estimate as printed: the two-pass line, the three-pass line (when given) and the way to run it."""
    price = _NO_PRICE if e.usd is None else f"about ${e.usd:.2f} at {e.price_source}"
    lines = [
        f"Estimate only, not a quote: {e.calls:,} calls to {e.model} ({e.passes} passes over {e.jobs:,} made-up "
        f"jobs), about {e.input_tokens:,} input and {e.output_tokens:,} output tokens, {price}. "
        f"Output is assumed at {ASSUMED_OUTPUT_TOKENS} tokens a call, and prompt caching is not counted. "
        "No AI call has been made."
    ]
    if repeat is not None:
        cost3 = _NO_PRICE if repeat.usd is None else f"about ${repeat.usd:.2f}"
        lines.append(f"With the extra no-history pass (--repeat-arm1): {repeat.calls:,} calls, {cost3}.")
    if e.worst_call_usd is not None and e.max_output_tokens is not None:
        total2 = _cap_minimum(e.calls * e.worst_call_usd)
        line = (
            f"Worst case: the spending cap reserves up to ${e.worst_call_usd:.4f} a call (the model may answer up to "
            f"{e.max_output_tokens:,} tokens), so --max-usd must be at least ${total2:.2f} for this run"
        )
        if repeat is not None and repeat.worst_call_usd is not None:
            line += f", or ${_cap_minimum(repeat.calls * repeat.worst_call_usd):.2f} with --repeat-arm1"
        lines.append(line + ".")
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
        description="Score a made-up job set without and with the learning loop. Prints an estimate and makes no "
        "AI call unless --run is given.",
    )
    parser.add_argument("--rates", nargs=2, type=float, metavar=("IN", "OUT"), help="USD per million tokens, offline")
    parser.add_argument("--repeat-arm1", action="store_true", help="add a third pass: arm 1 scored again")
    parser.add_argument("--run", action="store_true", help="call the LLM (needs --max-usd)")
    parser.add_argument("--max-usd", type=float, help="hard spending cap in dollars")
    parser.add_argument("--jobs-per-family", type=int, help="with --sample-families: first J jobs of each family")
    parser.add_argument("--sample-families", type=int, help="probe: only K test families (needs --run)")
    parser.add_argument(
        "--replay",
        type=Path,
        metavar="RESULTS_JSON",
        help="recompute the learning trial from a saved results file; no AI calls",
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--keep-scratch", action="store_true", help="keep the scratch folder")
    return parser


def _refuse(message: str, code: int) -> int:
    print(f"eval_learning_loop: {message}", file=sys.stderr)
    return code


def _guard_ok(base_dir: Path) -> bool:
    """findajob really points at ``base_dir``, all paths resolved.

    BASE and the image root, then the four paths a scoring run could write to: the scoring, spend-ceiling and
    notification databases (all the one scratch database file) and the audit log.
    """
    base = Path(paths.BASE).resolve()
    db_path = (base_dir / "data" / "pipeline.db").resolve()
    return (
        base == base_dir.resolve()
        and base != Path(paths.IMAGE_ROOT).resolve()
        and Path(scoring.DB_PATH).resolve() == db_path
        and Path(spend_ceiling._DB_PATH).resolve() == db_path
        and Path(ntfy.DB_PATH).resolve() == db_path
        and Path(audit.LOG_PATH).resolve() == (base_dir / "logs" / "pipeline.jsonl").resolve()
    )


def main(
    argv: Sequence[str],
    *,
    base_dir: Path,
    data_dir: Path | None = None,
    results_dir: Path | None = None,
    page_path: Path | None = None,
) -> int:
    """Run the eval command. ``base_dir`` is the scratch folder findajob was pointed at.

    ``data_dir``, ``results_dir`` and ``page_path`` are test seams; their defaults are the tracked folders and
    ``docs/evals.md``. A published run and a replay write the page; a probe, a stopped or an unpublished run does not.
    Exit codes: 0 done; 2 refused (guard or flags); 3 a pre-run check failed; 4 the run did not finish
    or was not published (stopped at the spending cap, a pass aborted after repeated failures, or too many
    calls gave no score). The partial results stay in the scratch folder.
    """
    if not _guard_ok(base_dir):
        print(_GUARD_MESSAGE, file=sys.stderr)
        return EXIT_REFUSED
    if base_dir.exists() and any(base_dir.iterdir()):
        # Never reach the cleanup below for a folder that already holds something: it is not ours.
        return _refuse(f"{base_dir} is not empty; the scratch folder must be new", EXIT_REFUSED)
    keep = False
    try:
        args = _parser().parse_args(argv)
        keep = args.keep_scratch
        sampling = args.sample_families is not None
        if args.replay is not None and (args.run or args.repeat_arm1 or args.rates is not None):
            return _refuse(
                "--replay makes no AI calls; it cannot be combined with --run, --repeat-arm1 or --rates", EXIT_REFUSED
            )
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
        if args.rates is not None and not all(math.isfinite(r) for r in args.rates):
            return _refuse("--rates must be finite numbers", EXIT_REFUSED)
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
        page = page_path if page_path is not None else Path(paths.IMAGE_ROOT) / "docs" / "evals.md"
        if args.replay is not None:
            return _replay(args.replay, src=src, out_dir=out_dir, page_path=page, today=today)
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
        tracked_hint = src / "hint_block.txt"
        if not tracked_hint.is_file() or tracked_hint.read_text(encoding="utf-8") != hint:
            return _refuse(
                "the hint built from the history is not the text in hint_block.txt, which the page cites; "
                "run python -m findajob.evals.made_up_data",
                EXIT_PRECHECK,
            )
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

        max_output_tokens = _role_max_tokens(role_path)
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
                max_output_tokens=max_output_tokens,
            )

        est2, est3 = estimate_for(2), estimate_for(3)
        if not args.run:
            print(estimate_text(est2, est3))
            return 0
        if prices is None:
            return _refuse(f"{_NO_PRICE}; give --rates IN OUT", EXIT_PRECHECK)
        if min(prices) <= 0:
            return _refuse("both rates must be above zero, or the cap cannot count the cost of a call", EXIT_PRECHECK)
        planned = est3 if args.repeat_arm1 else est2
        per_call_usd = planned.worst_call_usd or 0.0
        if per_call_usd <= 0:
            return _refuse("the worst-case cost of a call is not above zero; the cap cannot be applied", EXIT_PRECHECK)
        worst_total = _cap_minimum(planned.calls * per_call_usd)
        if args.max_usd < worst_total:
            return _refuse(
                f"--max-usd ${args.max_usd:.2f} is below the worst case for this run, ${worst_total:.2f} "
                f"({planned.calls:,} calls at up to ${per_call_usd:.4f}); the run could not finish. "
                "Raise --max-usd or run fewer passes",
                EXIT_REFUSED,
            )
        print(
            f"Run: {planned.calls:,} calls to {planned.model} ({planned.passes} passes over {planned.jobs:,} jobs), "
            f"expected cost about ${planned.usd or 0.0:.2f} at {planned.price_source}."
        )
        print(f"Spending cap: ${args.max_usd:.2f} (worst case for this run: ${worst_total:.2f}).")

        # From here a paid pass may start, so the scratch folder may hold paid results. It is removed only
        # after the results are published (a full run), never by an interrupt, an error or a cap stop.
        keep = True
        code, keep_after = _run(
            args=args,
            jobs=jobs,
            data=data,
            src=src,
            hint=hint,
            role_text=role_text,
            base_dir=base_dir,
            results_path=results_path,
            page_path=page,
            planned=planned,
            per_call_usd=per_call_usd,
            sampling=sampling,
            today=today,
        )
        keep = args.keep_scratch or sampling or keep_after
        return code
    finally:
        if not keep and base_dir.exists():
            shutil.rmtree(base_dir)
        elif keep:
            print(f"Scratch folder kept: {base_dir}")


def _pass_summary(result: PassResult | None, n_jobs: int) -> dict[str, Any]:
    """What the results file keeps about one pass. A pass that never started has all its jobs unsubmitted."""
    if result is None:
        return {"calls": 0, "failures": 0, "never_submitted": n_jobs, "stopped": False, "aborted": False, "ran": False}
    return {
        "calls": result.calls,
        "failures": result.failures,
        "never_submitted": result.never_submitted,
        "stopped": result.stopped,
        "aborted": result.aborted,
        "ran": True,
    }


def _write_pass(base_dir: Path, name: str, result: PassResult, *, aborted_by: str | None = None) -> None:
    """Save one pass's raw scores in the scratch folder as soon as the pass ends, before anything else runs.

    Errors are recorded as an exception type name only, never message text (it may hold a key or a URL).
    """
    raw = {
        "pass": name,
        "scores": result.scores,
        "cost_usd": result.cost_usd,
        "calls": result.calls,
        "failures": result.failures,
        "stopped": result.stopped,
        "aborted": result.aborted,
        "aborted_by": aborted_by,
        "never_submitted": result.never_submitted,
        "errors": result.errors,
        "models": sorted(result.models),
    }
    (base_dir / f"pass-{name}.json").write_text(json.dumps(raw, sort_keys=True, indent=1) + "\n", encoding="utf-8")


def data_counts(data: Any) -> dict[str, int]:
    """What the page says about the made-up data that the results rows do not carry."""
    history = data.history
    kinds = Counter(o.kind for o in history.outcomes)
    return {
        "fields": len({j.field for j in data.jobs}),
        "rejects": len(history.rejects),
        "advances": len(history.advances),
        "interviews": kinds["interview"],
        "offers": kinds["offer"],
        "employer_rejections": kinds["employer_rejection"],
    }


def build_results(
    header: Mapping[str, Any],
    *,
    jobs: Sequence[EvalJob],
    data: Any,
    history: FeedbackHistory,
    arm1: Mapping[str, int | None],
    arm2: Mapping[str, int | None],
    repeat: Mapping[str, int | None],
    params: LoopParams = LoopParams(),  # noqa: B008 - frozen dataclass, safe default
    tier1_companies: Sequence[str] = (),
) -> dict[str, Any]:
    """The results file's content: ``header`` plus the trial's record and one row per job, sorted by id.

    Pure. The two code arms are computed here from ``arm1`` and ``arm2`` under ``params``, so a run and a
    replay build their results the same way. A job missing from ``arm1`` (or ``arm2``) never ran: its
    status is ``not_run``, which is not the same as a call that gave no score (a ``None`` entry).
    """
    not_run = CodeScore(None, 0, "not_run")
    arm3 = {
        k: (v if k in arm1 else not_run)
        for k, v in code_arm(jobs, arm1, history, params=params, tier1_companies=tier1_companies).items()
    }
    derived = {
        k: (v if k in arm2 else not_run)
        for k, v in code_arm(jobs, arm2, history, params=params, tier1_companies=tier1_companies).items()
    }
    rows = []
    for job in sorted(jobs, key=lambda j: j.id):
        a3, dv = arm3[job.id], derived[job.id]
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
    return {
        **header,
        "loop_version": LOOP_VERSION,
        "loop_params": dataclasses.asdict(params),
        "corpus_size": history.corpus_size,
        "data_counts": data_counts(data),
        "candidate": data.candidate,
        "jobs": rows,
    }


def _render_page(results: Mapping[str, Any]) -> str:
    return report.render_page(results, report.summarize(results))


def _write_page(text: str, page_path: Path) -> None:
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text(text, encoding="utf-8")


_REPLAY_REBUILT = frozenset({"loop_version", "loop_params", "corpus_size", "data_counts", "candidate", "jobs"})


def _replay(path: Path, *, src: Path, out_dir: Path, page_path: Path, today: str) -> int:
    """Recompute the code arms from a saved full run's scores, with today's settings and the tracked history.

    Makes no AI call and reads no key. Keeps ``llm_run_date`` and the saved scores; writes
    ``<today>-replay.json`` beside the other results and the page. Refuses a run that was not published,
    and a run made on other made-up data than the tracked data, whose scores would not match the history.
    """
    from findajob.evals import made_up_data  # noqa: PLC0415 - made_up_data imports this module

    if not path.is_file():
        return _refuse(f"{path} is not a file", EXIT_PRECHECK)
    saved = json.loads(path.read_text(encoding="utf-8"))
    if saved.get("schema") != _RESULTS_SCHEMA or not saved.get("complete"):
        return _refuse(f"{path} is not a published full run; only one can be replayed", EXIT_PRECHECK)
    data = made_up_data.load_data(src)
    if saved.get("data_sha256") != made_up_data.data_sha256(src):
        return _refuse(
            f"{path} was scored on other made-up data than the tracked data; its scores do not fit this history",
            EXIT_PRECHECK,
        )
    out_path = out_dir / f"{today}-replay.json"
    if out_path.exists():
        return _refuse(f"{out_path} already exists; it is never overwritten", EXIT_REFUSED)
    rows = saved["jobs"]
    wanted = {r["id"] for r in rows}
    jobs = [j for j in data.jobs if j.id in wanted]
    if len(jobs) != len(wanted):
        return _refuse(f"{path} names jobs that are not in the tracked made-up data", EXIT_PRECHECK)
    header = {k: v for k, v in saved.items() if k not in _REPLAY_REBUILT}
    header.update(written_at=datetime.now(UTC).isoformat(), run_date=today, replayed=True)
    results = build_results(
        header,
        jobs=jobs,
        data=data,
        history=made_up_data.history_for_loop(data),
        arm1={r["id"]: r["arm1"] for r in rows},
        arm2={r["id"]: r["arm2"] for r in rows},
        repeat={r["id"]: r["arm1_repeat"] for r in rows},
        tier1_companies=target_company_names(data.profile_text),
    )
    page_text = _render_page(results)  # render first, so a failure leaves neither file
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, sort_keys=True, indent=1) + "\n", encoding="utf-8")
    _write_page(page_text, page_path)
    print(f"Replayed {len(rows):,} jobs with no AI calls. Results: {out_path}")
    print(f"Page: {page_path}")
    return 0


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
    page_path: Path,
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
    planned_calls = len(plan) * len(jobs)
    # The publish gate allows this many no-score calls. A probe is never published and reports its own rate.
    failure_limit = None if sampling else planned_calls * _MAX_FAILURE_PERCENT // 100
    for name, block in plan:
        partial: list[PassResult] = []
        try:
            result = run_llm_pass(
                jobs,
                profile_text=data.profile_text,
                feedback_block=block,
                budget=budget,
                scorer=score_job,
                workers=args.workers,
                on_abort=partial.append,
                failure_limit=failure_limit,
                prior_failures=sum(r.failures for r in done.values()),
            )
        except BaseException as exc:
            # An interrupt or an error: keep what was paid for before it propagates.
            if partial:
                _write_pass(base_dir, name, partial[0], aborted_by=type(exc).__name__)
            raise
        done[name] = result
        _write_pass(base_dir, name, result)
        if result.stopped or result.aborted:
            break
    calls = sum(r.calls for r in done.values())
    failures = sum(r.failures for r in done.values())
    actual = sum(r.cost_usd for r in done.values())
    never_submitted = sum(done[n].never_submitted if n in done else len(jobs) for n, _ in plan)
    ran_fully = len(done) == len(plan) and all(
        not r.stopped and not r.aborted and r.never_submitted == 0 for r in done.values()
    )
    publishable = ran_fully and not sampling and failures * 100 <= planned_calls * _MAX_FAILURE_PERCENT

    def scores_of(name: str) -> dict[str, int | None]:
        return done[name].scores if name in done else {}

    arm1, arm2 = scores_of("arm1"), scores_of("arm2")
    history = made_up_data.history_for_loop(data)
    repeat = scores_of("arm1_repeat")
    header = {
        "schema": _RESULTS_SCHEMA,
        "written_at": datetime.now(UTC).isoformat(),
        "run_date": today,
        "llm_run_date": today,
        "replayed": False,
        "complete": publishable,
        "models": sorted({m for r in done.values() for m in r.models}),
        "role_sha256": _sha256(base_dir / "config" / "roles" / "job_scorer.md"),
        "schema_sha256": _sha256(base_dir / "config" / "scoring_schema.json"),
        "data_sha256": made_up_data.data_sha256(src),
        "app_version": findajob_version(),
        "estimate_usd": planned.usd,
        "actual_usd": actual,
        "calls": calls,
        "failures": failures,
        "repeat_arm1": bool(args.repeat_arm1),
        "passes": {name: _pass_summary(done.get(name), len(jobs)) for name, _ in plan},
    }
    results = build_results(
        header,
        jobs=jobs,
        data=data,
        history=history,
        arm1=arm1,
        arm2=arm2,
        repeat=repeat,
        tier1_companies=target_company_names(data.profile_text),
    )
    text = json.dumps(results, sort_keys=True, indent=1) + "\n"
    # Kept before anything else can fail, so a paid run's assembled results survive a render error. It goes
    # with the scratch folder after a published run.
    scratch_results = base_dir / "results.json"
    scratch_results.write_text(text, encoding="utf-8")
    if not ran_fully:
        if any(r.too_many_failures for r in done.values()):
            why = (
                f"Stopped: more than {_MAX_FAILURE_PERCENT}% of the planned calls gave no score "
                f"({failures:,} of {planned_calls:,}), so the results could not be published."
            )
        elif any(r.aborted for r in done.values()):
            why = f"Aborted: {MAX_CONSECUTIVE_FAILURES} calls failed in a row."
        else:
            why = f"Stopped at the spending cap: ${actual:.4f} reported of ${args.max_usd:.2f}."
        print(
            f"{why} {never_submitted:,} of {planned_calls:,} calls were never submitted. "
            f"Partial results (not published): {scratch_results}"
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
    if not publishable:
        print(
            f"Results not published: {failures:,} of {planned_calls:,} calls gave no score, "
            f"which is more than {_MAX_FAILURE_PERCENT}%. Results: {scratch_results}"
        )
        return EXIT_CAP, True
    # Render first: a page that cannot be rendered must not leave a published results file without its page.
    page_text = _render_page(results)
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(text, encoding="utf-8")
    _write_page(page_text, page_path)
    print(f"Done: {calls:,} calls, ${actual:.4f} reported by the provider, {failures} calls gave no score.")
    print(f"Results: {results_path}")
    print(f"Page: {page_path}")
    return 0, False
