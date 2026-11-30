"""The harness core of the #1331 learning-loop eval.

It builds a scratch base from the made-up data, renders today's feedback hint from the scripted
history, replays the learning-loop code arm, and runs one budgeted scoring pass.

Nothing here reads or writes an instance: the scratch database holds a ``feedback_log`` and no
``jobs`` rows, and no function opens ``cost_log`` for writing. Every scorer is injected, so a test
can pass a fake and never reach the network.
"""

from __future__ import annotations

import shutil
import sqlite3
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING

from findajob import db
from findajob.db import migrate
from findajob.llm.openrouter import CompletionResult
from findajob.scoring import _feedback_clusters, format_feedback_block, score_job
from findajob.scoring_loop import FeedbackHistory, LoopParams, shadow_adjustment

if TYPE_CHECKING:
    from findajob.evals.made_up_data import EvalJob, ScriptedHistory

Scorer = Callable[..., tuple[dict[str, object], int, CompletionResult | None]]  # score_job's shape

_BASE_SUBDIR = "base"
_ROLE_REL = Path("roles") / "job_scorer.md"
_SCHEMA_REL = Path("scoring_schema.json")
_BUDGET_EPSILON = 1e-9  # float slack when a sum of cents is compared with the cap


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
