"""Daily triage orchestrator — fetch, dedupe, enrich, score.

Extracted from `scripts/triage.py` in M3 (#537). Module-load side effects
(SIGTERM hijack, the scorer's model read, `load_env()`) all moved
into `main()` so this module can be imported safely from tests and other
modules without producing real I/O. The script-entry-point behavior is
preserved by `scripts/triage.py` which installs the SIGTERM handler and
calls `main()`.

`_on_sigterm` is exposed at module scope so the shim can install it.
"""

import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from findajob import actions, posting_checks, rule_files, title_rule_audit
from findajob.audit import log_event, write_audit
from findajob.classification import is_aggregator_company, is_ingest_noise_title
from findajob.cleaning import (
    fingerprint,
    is_coarse_location,
    is_degenerate_title,
    loose_fingerprint,
    normalize,
)
from findajob.config_loader import load_scorer_scopes
from findajob.cost_tracking import log_call, role_model
from findajob.db import connect
from findajob.fetchers import (
    fetch_jd,
    get_linkedin_rate_limit_stats,
    rapidapi_quota,
    rapidapi_refusal,
    reset_linkedin_rate_limit_stats,
)
from findajob.fetchers.adapters import iter_configured_adapters, log_unknown_sources, replace_retired_sources
from findajob.fetchers.adapters.base import BoardReport, BoardReporter
from findajob.fetchers.adapters.gmail import GmailLinkedInAdapter
from findajob.fetchers.board_repair import repair_dead_boards
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused
from findajob.metrics.config_changes import detect_and_record
from findajob.onboarding import is_complete as _onboarding_is_complete
from findajob.paths import BASE, load_env
from findajob.scoring import score_job, write_score
from findajob.scoring_loop import learned_adjustment_mode, recompute
from findajob.timeutil import parse_utc
from findajob.triage import company_waits
from findajob.triage.contacts import find_contacts
from findajob.triage.null_score_retry import score_null_manual_review_rows
from findajob.urlcheck import is_http_url

DB_PATH = f"{BASE}/data/pipeline.db"
PROFILE_PATH = f"{BASE}/candidate_context/profile.md"

SCORE_WORKERS = 6  # concurrent LLM scoring threads
DUPLICATE_FLUSH_BATCH = 100  # duplicate_groups rows written per commit (#1236)


def _current_profile(started_with: str) -> str:
    """The profile as it is now; the text the run started with if the file cannot be read."""
    try:
        with open(PROFILE_PATH) as f:
            return f.read()
    except OSError:
        return started_with


def _run_learning_pass(conn: sqlite3.Connection, candidate_profile: str, at: str) -> None:
    """Recompute the learned scores for this run's mode (#1391). Never raises; a failure rolls back."""
    try:
        mode = learned_adjustment_mode()
        # Callables: read only when needed (a bad scope never blocks a restore), and re-read under the
        # pass's write lock. The profile falls back to the text this run started with if the file is gone.
        recompute(
            conn,
            mode=mode,
            profile_text=lambda: _current_profile(candidate_profile),
            scopes=load_scorer_scopes,
            now=datetime.now(UTC),
            at=at,
            evidence=not (at == "start" and mode == "shadow"),
        )
    except Exception as e:  # noqa: BLE001 - the learning loop must never crash triage
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        log_event("shadow_pass_failed", at=at, error=f"{type(e).__name__}: {e}")


def _run_title_rule_audit(conn: sqlite3.Connection, candidate_profile: str, job_ids: list[str]) -> None:
    """Spot-check a few Stage-1 title rejects with the scorer (#1474). Never raises, never changes a job."""
    try:
        title_rule_audit.run_audit(conn, candidate_profile, job_ids)
    except Exception as e:  # noqa: BLE001 - the audit must never crash triage
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        log_event("title_rule_audit_error", error=f"{type(e).__name__}: {e}")


def _record_posting_checks(
    conn: sqlite3.Connection, reports: list[BoardReport], rows: list[dict], run_at: datetime | None
) -> dict[str, str | None]:
    """Record which stored postings each board still lists (#1485). Never raises; a failure rolls back.

    Returns ``RunCounts.listed``, or nothing when the step failed or did not run.
    """
    if not reports or run_at is None:
        return {}
    try:
        counts = posting_checks.record_run(conn, reports, rows, run_at=run_at)
        boards = {r.board for r in reports}
        incomplete = {r.board for r in reports if not r.complete}
        recorded = asdict(counts)
        del recorded["listed"]
        log_event(
            "posting_checks_recorded",
            **recorded,
            boards=len(boards),
            boards_complete=len(boards - incomplete),
        )
    except Exception as e:  # noqa: BLE001 - recording must never crash triage
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        log_event("posting_checks_error", error=f"{type(e).__name__}: {e}")
        return {}
    return counts.listed


def _bring_back_posted_again(conn: sqlite3.Connection, listed: dict[str, str | None], run_at: datetime | None) -> None:
    """Bring back closed jobs that are listed again (#1485). Never raises; the next run tries again."""
    if not listed or run_at is None:
        return
    try:
        if actions.bring_back_posted_again(conn, listed, run_at).outcome == "busy":
            log_event("posted_again_error", error="database busy")
    except Exception as e:  # noqa: BLE001 - must never crash triage
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        log_event("posted_again_error", error=f"{type(e).__name__}: {e}")


def _flush_duplicate_groups(conn: sqlite3.Connection, pending: list[tuple[str, str]]) -> None:
    """Write buffered ``duplicate_groups`` rows in one transaction and commit.

    The ingest loop buffers duplicates instead of writing one per iteration
    with no commit: an implicit write transaction left open across a long
    run of duplicates held the SQLite write lock past the web app's busy
    timeout (#1236). ``duplicate_groups`` is a write-only log, so deferring
    the rows changes no reader; a killed run loses at most one batch (100 rows).
    """
    if not pending:
        return
    conn.executemany(
        "INSERT OR IGNORE INTO duplicate_groups (canonical_fingerprint, duplicate_job_id) VALUES (?, ?)",
        pending,
    )
    conn.commit()
    pending.clear()


def _existing_job(conn: sqlite3.Connection, job: dict, fp: str, lfp: str) -> sqlite3.Row | None:
    """The stored job this row duplicates, or None (Two-Tier Dedup)."""
    existing = conn.execute("SELECT id FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()

    # Fallback: URL-based dedup catches jobs whose fingerprint changed
    # due to cleaning rule updates (same URL, different fingerprint).
    if not existing and job.get("url"):
        existing = conn.execute("SELECT id FROM jobs WHERE url = ?", (job["url"],)).fetchone()

    # Tier 2 (#182 Bug C): cross-source syndication. When incoming OR any
    # existing same-(company,title) row has a coarse location, treat as
    # duplicate so the same req posted to Greenhouse ("US") and LinkedIn
    # ("Barstow, TX") dedupes. Distinct-city reqs (site managers in
    # different cities) still produce distinct strict fingerprints and
    # never reach this branch.
    if not existing:
        incoming_coarse = is_coarse_location(job.get("location", ""))
        loose_matches = conn.execute("SELECT id, location FROM jobs WHERE loose_fingerprint = ?", (lfp,)).fetchall()
        for row in loose_matches:
            if incoming_coarse or is_coarse_location(row["location"] or ""):
                existing = row
                log_event(
                    "dedupe_loose_match",
                    title=job["title"][:80],
                    company=job.get("company", "")[:80],
                    incoming_location=job.get("location", "")[:80],
                    existing_location=(row["location"] or "")[:80],
                )
                break
    return existing


def _buffer_duplicate(conn: sqlite3.Connection, pending: list[tuple[str, str]], fp: str, url: str) -> None:
    """Buffer one ``duplicate_groups`` row; flush a full batch."""
    # #1236: buffer, never leave a write open between iterations.
    pending.append((fp, url))
    if len(pending) >= DUPLICATE_FLUSH_BATCH:
        _flush_duplicate_groups(conn, pending)


# ── Signal handler: log a termination event before exiting ───────────────────
# The `timeout ${FINDAJOB_TRIAGE_TIMEOUT:-7200}` wrapper around triage in
# ops/scheduled-jobs.yaml sends SIGTERM when the run exceeds the limit.
# Without this handler the process dies silently and pipeline_complete never
# fires, causing notify.py health-check to miss a real failure.
#
# The handler is installed by the script entry point (scripts/triage.py), not
# at module import — keeps this module safely importable from tests.
def _on_sigterm(signum, frame):
    log_event(
        "pipeline_terminated",
        signal="SIGTERM",
        note="Received SIGTERM — likely the triage timeout (FINDAJOB_TRIAGE_TIMEOUT) or a manual stop.",
    )
    sys.exit(143)  # 128 + SIGTERM(15)


def _resolve_degenerate_linkedin_title(conn: sqlite3.Connection, job: dict, job_id: str, now: str) -> bool:
    """Swap in `_linkedin_title` when the stored gmail_linkedin title is degenerate (#656).

    The Android share-flow leaves the bare URL as email-anchor text; the iOS
    variant can leave the company name. `fetch_jd` cached the real title
    from the LinkedIn API response — apply it when degeneracy is detected,
    recompute fingerprint/loose_fingerprint, and re-check for collisions
    against rows that already carry the real title.

    Returns True iff this row was marked as a duplicate (caller should
    `continue` to the next job). Returns False when the row was left as-is
    (no degeneracy, no cached title, no source mismatch) OR when the title
    was successfully autofixed without colliding with an existing row.
    """
    if job.get("source") != "gmail_linkedin":
        return False
    cached_title = job.get("_linkedin_title")
    if not cached_title:
        return False
    if not is_degenerate_title(job["title"], job.get("company", ""), job.get("url", "")):
        return False

    old_title = job["title"]
    job["title"] = cached_title
    new_fp = fingerprint(job["title"], job.get("company", ""), job.get("location", ""))
    new_lfp = loose_fingerprint(job["title"], job.get("company", ""))
    existing = conn.execute("SELECT id FROM jobs WHERE fingerprint = ? AND id != ?", (new_fp, job_id)).fetchone()
    if not existing:
        incoming_coarse = is_coarse_location(job.get("location", ""))
        loose_matches = conn.execute(
            "SELECT id, location FROM jobs WHERE loose_fingerprint = ? AND id != ?",
            (new_lfp, job_id),
        ).fetchall()
        for row in loose_matches:
            if incoming_coarse or is_coarse_location(row["location"] or ""):
                existing = row
                break
    if existing:
        conn.execute(
            "UPDATE jobs SET dupe_of=?, stage=?, stage_updated=?, updated_at=? WHERE id=?",
            (existing["id"], "rejected", now, now, job_id),
        )
        conn.commit()
        write_audit(conn, job_id, "stage", "discovered", "rejected")
        log_event(
            "dupe_after_title_resolution",
            job_id=job_id,
            title=job["title"],
            old_title=old_title,
            dupe_of=existing["id"],
        )
        return True
    conn.execute(
        "UPDATE jobs SET title=?, fingerprint=?, loose_fingerprint=? WHERE id=?",
        (job["title"], new_fp, new_lfp, job_id),
    )
    conn.commit()
    log_event(
        "linkedin_title_autofix",
        job_id=job_id,
        old_title=old_title,
        new_title=job["title"],
    )
    return False


# ── Main Pipeline ──
def main(gmail_since_days: int | None = None):
    # Module-load side effects deferred to here so import is safe:
    load_env()

    # Don't crash on stacks where the operator hasn't completed onboarding —
    # cron fires every day regardless. Sentinel-driven no-op keeps
    # pipeline.jsonl clean (was: pipeline_crash on missing profile.md every
    # tick, see #371).
    if not _onboarding_is_complete(Path(BASE)):
        log_event("triage_skipped", reason="not_onboarded")
        return

    # The run's start in log_event's ts format; the board repair reads this run's fetch outcomes
    # from pipeline.jsonl from here on (#1473).
    run_started_at = datetime.now(UTC).isoformat()
    log_event("pipeline_started")
    reset_linkedin_rate_limit_stats()
    rapidapi_quota.reset_run_state()
    rapidapi_refusal.reset()

    if os.path.exists(DB_PATH):
        shutil.copy2(DB_PATH, f"{DB_PATH}.bak")

    conn = connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")

    with open(PROFILE_PATH) as f:
        candidate_profile = f.read()

    # Learned scores: restore or apply before this run's fetch and scoring (#1391).
    _run_learning_pass(conn, candidate_profile, "start")

    # ── Fetch with retry ──────────────────────────────────────────────────
    # The triage runs once daily. If DNS or network is down at run time,
    # all sources return 0 jobs and the day is lost. Retry up to 3 times
    # with 2-minute gaps (well within the default 7200s triage timeout).
    MAX_FETCH_ATTEMPTS = 3
    FETCH_RETRY_DELAY = 120  # seconds

    # A retired source whose successor is ready is swapped for it first
    # (#1460); any other stale name (a retired source that could not be
    # swapped, a typo) gets one log line per run, not one per fetch attempt (#1095).
    replace_retired_sources(conn)
    log_unknown_sources()

    # Waiting LinkedIn alert rows each get one LinkedIn get this run (#1529); count them as owed
    # before any search, and only once: the fetch loop below can run more than one attempt.
    rapidapi_quota.add_owed_descriptions(company_waits.count_waiting(conn))

    # True once the last connectivity probe found the network down. A run that
    # ends the retries this way scores nothing: every call would fail and turn
    # its leftover enriched rows into null-score manual_review rows (#1459).
    network_down = False

    for attempt in range(1, MAX_FETCH_ATTEMPTS + 1):
        # Single fetch path: registry iteration only (#410.5). Every adapter
        # gets the same `queries` list — board-feed adapters ignore it via
        # `del queries`, RapidAPI ones consume it. Per-adapter constructor
        # args (e.g. gmail since_days) are handled by swapping the instance
        # inline, NOT by leaking kwargs into iter_configured_adapters().
        queries_path = Path(f"{BASE}/config/jsearch_queries.txt")
        queries = (
            [
                line.strip()
                for line in queries_path.read_text().splitlines()
                if line.strip() and not line.startswith("#")
            ]
            if queries_path.exists()
            else []
        )
        raw_jobs: list[dict] = []
        board_reports: list[BoardReport] = []
        adapter_counts: dict[str, int] = {}
        failed_adapters: list[str] = []
        for adapter in iter_configured_adapters():
            if adapter.name == "gmail" and gmail_since_days is not None:
                # Diagnostic / backfill run — swap to a since_days-aware instance.
                # The default-constructed gmail from iter_configured_adapters()
                # uses incremental UID fetch; this path is only triggered by
                # the --gmail-since-days CLI flag. type: ignore mirrors the
                # same Protocol-vs-ClassVar shim used in REGISTERED_ADAPTERS.
                adapter = GmailLinkedInAdapter(since_days=gmail_since_days)  # type: ignore[assignment]
            # One source failing must not cost the day's run (#1140): log it
            # and move on, so the other sources' rows still get scored.
            try:
                rows = adapter.fetch(queries)
            except Exception as exc:
                failed_adapters.append(adapter.name)
                log_event(
                    "adapter_failed",
                    adapter=adapter.name,
                    phase="fetch",
                    error_type=type(exc).__name__,
                    error=str(exc)[:500],
                    attempt=attempt,
                )
                continue
            if adapter.name == "gmail":
                # Counts the descriptions still owed, so a RapidAPI search that runs after this fetch leaves
                # room for them. Today's adapter order runs no search after Gmail, so a get that no longer
                # fits keeps the "[LinkedIn JD unavailable ...]" placeholder (the accepted case).
                rapidapi_quota.add_owed_descriptions(sum(1 for r in rows if r.get("source") == "gmail_linkedin"))
            raw_jobs.extend(rows)
            if isinstance(adapter, BoardReporter):
                board_reports.extend(adapter.board_reports)
            adapter_counts[adapter.name] = len(rows)

        # Only add the key when a source failed. health_check counts any
        # event with a key named exactly "failed" as an error event.
        fetched_extra: dict[str, object] = {"failed_adapters": failed_adapters} if failed_adapters else {}
        log_event(
            "jobs_fetched",
            count=len(raw_jobs),
            adapters=adapter_counts,
            attempt=attempt,
            **fetched_extra,
        )

        if raw_jobs or attempt == MAX_FETCH_ATTEMPTS:
            break

        # Zero jobs — probe connectivity before retrying
        try:
            probe = subprocess.run(
                ["curl", "-s", "--max-time", "5", "-o", "/dev/null", "-w", "%{http_code}", "https://google.com"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            online = probe.stdout.strip().startswith(("2", "3"))
        except Exception:
            online = False
        network_down = not online

        if online:
            # Network is up but still 0 jobs — genuine empty day, stop retrying
            log_event("fetch_retry_skipped", reason="network_up_but_zero_jobs", attempt=attempt)
            break

        log_event(
            "fetch_retry", attempt=attempt, next_attempt_in=FETCH_RETRY_DELAY, reason="zero_jobs_and_network_down"
        )
        time.sleep(FETCH_RETRY_DELAY)

    # Zero fetched jobs does not end the run: Phase 2 scores every enriched row,
    # including ones a paused, crashed or timed-out earlier run left behind, and
    # the null-score retry runs after it, under the same gates (#1459). Only a
    # run that gave up because the network was down leaves them for the next run.
    offline = not raw_jobs and network_down

    # Blank-company LinkedIn alert rows still waiting for their company (#1529), read once here:
    # a row that starts waiting during this run is not asked again in it. They go after the fresh
    # rows, so a slow retry pass can never cost the day's alerts, and a fresh alert that carries
    # the company clears its waiting copy before that copy spends a get. They are not fetched
    # rows, so jobs_fetched (logged above) never counts them. Offline, a get would only spend
    # quota on a timeout, so they wait for the next run.
    waiting = [] if offline else company_waits.waiting_jobs(conn)
    # Set when a retry's get fails for the account (account_error, refused, or no outcome): the
    # other waiting rows are left as they are until the next run instead of each spending a get.
    retries_stopped = False
    # url -> fingerprint of a blank-company row that resolved to a duplicate this run
    resolved_dupes: dict[str, str] = {}

    try:
        detect_and_record(conn, changed_by="manual", change_summary="pre-triage drift scan")
    except Exception:
        pass

    # A dead company job board line is moved to its new address, or recorded for the health check
    # (#1473). After the drift scan, so a manual edit made before the run is recorded as manual first.
    # Offline, every board looks dead, so nothing is judged. repair_dead_boards never raises; the
    # guard is a second wall for a bug in it.
    if not offline:
        try:
            repair_dead_boards(conn, run_started_at, base=Path(BASE))
        except Exception as exc:
            log_event("board_repair_failed", phase="run", error_type=type(exc).__name__, error=str(exc)[:500])

    new_count = 0
    dupe_count = 0
    scored_count = 0
    noise_count = 0
    pending_duplicates: list[tuple[str, str]] = []

    for job in [*raw_jobs, *waiting]:
        # A retry row whose waits row is gone (a fresh alert this run stored or absorbed it) is
        # skipped with no write; so is every retry after an account failure.
        if job.get("_wait_retry") and (retries_stopped or not company_waits.is_waiting(conn, job["url"])):
            continue
        # A waiting row (#1529) that a filter below now stops would never settle or age out;
        # each such branch drops its waits row (the delete commits).
        if not job.get("title") or not job.get("url"):
            if job.get("_wait_retry"):
                company_waits.remove(conn, job.get("url", ""))
            continue
        if not is_http_url(job["url"]):
            if job.get("_wait_retry"):
                company_waits.remove(conn, job["url"])
            log_event(
                "ingest_skipped",
                reason="non_http_url",
                title=job.get("title", "")[:80],
                company=job.get("company", "")[:80],
            )
            noise_count += 1
            continue

        # ── Ingest noise filters ──
        # 1. LinkedIn "Jobs similar to" recommendations-carousel items.
        #    These aren't real jobs — the API returned a UI element.
        if is_ingest_noise_title(job.get("title", "")):
            if job.get("_wait_retry"):
                company_waits.remove(conn, job["url"])
            log_event(
                "ingest_skipped",
                reason="jobs_similar_to",
                title=job.get("title", "")[:80],
                company=job.get("company", "")[:80],
            )
            noise_count += 1
            continue
        # 2. Aggregator / recruiter wrappers (Jobs via Dice, Robert Half, etc.).
        #    The "company" is the board, not the actual employer — unactionable.
        if is_aggregator_company(job.get("company", "")):
            log_event(
                "ingest_skipped",
                reason="aggregator_company",
                title=job.get("title", "")[:80],
                company=job.get("company", "")[:80],
            )
            noise_count += 1
            continue

        fp = fingerprint(job["title"], job.get("company", ""), job.get("location", ""))
        lfp = loose_fingerprint(job["title"], job.get("company", ""))
        if _existing_job(conn, job, fp, lfp):
            # A retry row, or a fresh LinkedIn alert with a company, that is a duplicate also ends
            # any wait for its URL (the delete commits).
            if job.get("_wait_retry") or (job.get("source") == "gmail_linkedin" and job.get("company")):
                company_waits.remove(conn, job["url"])
            _buffer_duplicate(conn, pending_duplicates, fp, job.get("url", ""))
            dupe_count += 1
            continue

        # A LinkedIn alert row with no company (#1529): ask LinkedIn for it before storing anything.
        # Resolved: dedup again with the real company. Otherwise the row waits in linkedin_company_waits
        # (no jobs row) or, past its limits or with no job id, is rejected by company_waits.
        jd_text: str | None = None
        if job.get("source") == "gmail_linkedin" and not job.get("company"):
            if job["url"] in resolved_dupes:
                _buffer_duplicate(conn, pending_duplicates, resolved_dupes[job["url"]], job["url"])
                dupe_count += 1
                continue
            verdict = company_waits.settle(conn, job, fetch_jd)
            # Only a get that ran can stop the pass: a retry rejected before its get, or one whose
            # waits row is gone, has no outcome and says nothing about the account.
            if (
                job.get("_wait_retry")
                and "_prefetched_jd" in job
                and job.get("_linkedin_outcome") in (None, "account_error", "refused")
            ):
                retries_stopped = True
            if verdict != "resolved":
                continue
            jd_text = job.pop("_prefetched_jd")
            fp = fingerprint(job["title"], job["company"], job.get("location", ""))
            lfp = loose_fingerprint(job["title"], job["company"])
            if _existing_job(conn, job, fp, lfp):
                if job.get("_wait_retry"):
                    company_waits.remove(conn, job["url"])
                resolved_dupes[job["url"]] = fp
                _buffer_duplicate(conn, pending_duplicates, fp, job["url"])
                dupe_count += 1
                continue

        job_id = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()

        conn.execute(
            """
            INSERT INTO jobs (
                id, fingerprint, loose_fingerprint, url, title, company,
                location, source, stage, stage_updated, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?, ?)
        """,
            (
                job_id,
                fp,
                lfp,
                job["url"],
                job["title"],
                job.get("company", ""),
                job.get("location", ""),
                job.get("source", "rss"),
                now,
                now,
            ),
        )
        if job.get("source") == "gmail_linkedin":
            # Any LinkedIn alert insert clears a waiting row for its URL, retried or not (#1529), in the
            # insert's commit: a fresh alert that arrives with a company must not leave the URL waiting.
            company_waits.remove(conn, job["url"], commit=False)
        conn.commit()
        write_audit(conn, job_id, "stage", None, "discovered")
        new_count += 1

        # A resolved blank-company row already has its JD from its one get (#1529).
        if jd_text is None:
            jd_text = fetch_jd(job)

        # Title-degeneracy resolution for gmail_linkedin (#656).
        if _resolve_degenerate_linkedin_title(conn, job, job_id, now):
            dupe_count += 1
            continue

        contacts = find_contacts(job.get("company", ""))
        known_contacts = ", ".join(contacts[:3])

        conn.execute(
            """
            UPDATE jobs SET raw_jd_text=?, known_contacts=?,
                   stage='enriched', stage_updated=?, updated_at=?
            WHERE id=?
        """,
            (jd_text, known_contacts, now, now, job_id),
        )
        conn.commit()
        write_audit(conn, job_id, "stage", "discovered", "enriched")

        # Fuzzy dedup: if an existing job with the same normalized title+company
        # is already at an advanced stage, mark this one as a duplicate.  Catches
        # reposts from different sources whose location text differs (different
        # fingerprints but same role).
        norm_title = normalize(job.get("title", ""))
        norm_company = normalize(job.get("company", ""))
        if norm_title and norm_company:
            advanced = conn.execute(
                """
                SELECT id FROM jobs
                WHERE id != ? AND (dupe_of = '' OR dupe_of IS NULL)
                  AND stage IN ('materials_drafted', 'applied', 'interview', 'offer')
                ORDER BY stage, rowid
            """,
                (job_id,),
            ).fetchall()
            for adv in advanced:
                adv_row = conn.execute("SELECT title, company FROM jobs WHERE id=?", (adv["id"],)).fetchone()
                if normalize(adv_row["title"]) == norm_title and normalize(adv_row["company"]) == norm_company:
                    conn.execute(
                        "UPDATE jobs SET dupe_of=?, stage='rejected', stage_updated=?, updated_at=? WHERE id=?",
                        (adv["id"], now, now, job_id),
                    )
                    conn.commit()
                    write_audit(conn, job_id, "stage", "enriched", "rejected")
                    log_event(
                        "dupe_advanced_stage",
                        job_id=job_id,
                        title=job["title"],
                        company=job["company"],
                        dupe_of=adv["id"],
                    )
                    dupe_count += 1
                    break

    _flush_duplicate_groups(conn, pending_duplicates)

    # Offline, a board list says nothing about what has closed.
    if not offline:
        run_at = parse_utc(run_started_at)
        listed = _record_posting_checks(conn, board_reports, raw_jobs, run_at)
        _bring_back_posted_again(conn, listed, run_at)

    # ── Phase 2: Parallel scoring ──────────────────────────────────────────
    # Collect all enriched jobs (newly ingested + orphans from prior crashed runs)
    # and score them concurrently. ThreadPoolExecutor is sufficient because each
    # worker spends its time blocked on an OpenRouter HTTP call.
    to_score = conn.execute("""
        SELECT id, title, company, location, raw_jd_text FROM jobs
        WHERE stage = 'enriched'
          AND (dupe_of = '' OR dupe_of IS NULL)
    """).fetchall()

    # A free-mode pause already in force (or a free-only account with no credit for a
    # paid-only role) leaves every enriched job as it is. The cron and web triggers
    # gate the launch too; this gate covers the scheduler-driven daily run. Ingest
    # has already run. Nothing is marked failed (#1355).
    refusal = None if offline else free_mode.launch_refusal("triage")
    paused = refusal is not None
    # A rule file the scorer cannot use fails every job, so nothing is scored: the jobs stay 'enriched'
    # and the first run after the fix takes them. Skipping only the bad entry could hide good jobs (#1420).
    unusable = () if offline else rule_files.broken()
    if offline:
        log_event("scoring_skipped", reason="network_down", remaining=len(to_score))
    elif unusable:
        files = [p.file for p in unusable]
        log_event("scoring_skipped", reason="rules_unreadable", remaining=len(to_score), files=files)
        print(f"  Scoring skipped: can't read {' or '.join(files)}", flush=True)
    elif refusal is not None:
        log_event(
            "scoring_paused",
            reason="no_credit" if refusal == free_mode.D6_SENTENCE else "daily_cap",
            remaining=len(to_score),
            message=refusal,
        )
        print(f"  Scoring skipped: {refusal}", flush=True)

    title_rejects: list[str] = []
    if to_score and not paused and not offline and not unusable:
        score_total = len(to_score)
        log_event("scoring_started", total=score_total, workers=SCORE_WORKERS)
        score_errors = 0

        def _score_worker(row):
            """Score a single job. Returns (job_id, scored, latency_ms, completion)."""
            return (
                row["id"],
                *score_job(
                    row["title"],
                    row["company"] or "",
                    row["location"] or "",
                    row["raw_jd_text"] or "",
                    candidate_profile,
                ),
            )

        with ThreadPoolExecutor(max_workers=SCORE_WORKERS) as executor:
            futures = {executor.submit(_score_worker, row): row for row in to_score}

            for i, future in enumerate(as_completed(futures), 1):
                row = futures[future]
                if future.cancelled():
                    continue
                try:
                    job_id, scored, latency_ms, completion = future.result()
                except FreeModelsPaused as e:
                    # Not a failure and not a scorer error: the job keeps stage
                    # 'enriched' and the next run picks it up (#1355).
                    if e.reason == "busy":
                        log_event("score_skipped_busy", job_id=row["id"], reason=e.reason)
                        print(f"  [{i}/{score_total}] BUSY {row['title'][:40]} @ {row['company'] or '?'}", flush=True)
                        continue
                    if not paused:
                        paused = True
                        for pending in futures:
                            pending.cancel()
                        log_event("scoring_paused", reason=e.reason, job_id=row["id"], message=free_mode.message_for(e))
                        print(f"  [{i}/{score_total}] PAUSED: {free_mode.message_for(e)}", flush=True)
                    continue
                except Exception as e:
                    log_event("score_error", job_id=row["id"], error=str(e))
                    score_errors += 1
                    print(f"  [{i}/{score_total}] ERROR {row['title'][:40]} @ {row['company'] or '?'}: {e}", flush=True)
                    continue

                stage = write_score(conn, job_id, scored)
                conn.commit()
                if title_rule_audit.is_title_reject(scored, completion):
                    title_rejects.append(job_id)
                write_audit(conn, job_id, "stage", "enriched", stage)
                scored_count += 1

                # cost_usd_override + token overrides come from response.usage when
                # the LLM was actually called (#470). All three travel together so
                # the row is fully API-authoritative on the wrapper path. A
                # no-completion hit (prefilter reject, pre-response scorer error)
                # logs an explicit zero rather than a heuristic estimate (#1145) —
                # log_call requires a real value and can never fall back silently.
                # The model is the one the transport reported sending (#1169); only a
                # row with no call at all reads the role file.
                scoring_input = (row["raw_jd_text"] or "") + candidate_profile
                scoring_output = str(scored)
                log_call(
                    conn,
                    job_id=job_id,
                    operation="score",
                    model=completion.model if completion is not None else role_model("job_scorer"),
                    input_text=scoring_input,
                    output_text=scoring_output,
                    latency_ms=latency_ms,
                    success=True,
                    cost_usd_override=(completion.cost_usd if completion is not None else 0.0),
                    input_tokens_override=(completion.prompt_tokens if completion is not None else 0),
                    output_tokens_override=(completion.completion_tokens if completion is not None else 0),
                )
                conn.commit()

                print(
                    f"  [{i}/{score_total}] score={scored.get('relevance_score')} "
                    f"{row['title'][:40]} @ {row['company'] or '?'} [{latency_ms}ms]",
                    flush=True,
                )

        log_event("scoring_complete", total=score_total, scored=scored_count, errors=score_errors)

    if not paused and not offline and not unusable:
        rescored = score_null_manual_review_rows(conn, candidate_profile)
        if rescored:
            log_event("null_score_retry_complete", rescored=rescored)
        _run_title_rule_audit(conn, candidate_profile, title_rejects)

    _run_learning_pass(conn, candidate_profile, "end")

    conn.close()

    linkedin_429_stats = get_linkedin_rate_limit_stats()
    if linkedin_429_stats["count"] > 0:
        log_event(
            "linkedin_rate_limited",
            count=linkedin_429_stats["count"],
            total_wait=linkedin_429_stats["total_wait"],
        )

    rapidapi_quota.emit_run_summary()

    log_event(
        "pipeline_complete",
        new=new_count,
        dupes=dupe_count,
        scored=scored_count,
        noise_skipped=noise_count,
    )
