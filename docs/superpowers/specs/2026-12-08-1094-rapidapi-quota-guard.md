# RapidAPI quota guard (#1094) — design

Status: design, 2026-12-09. Approved approach: storage in `pipeline.db` (A). The live header
probe could not read the headers (see Header facts), so the guard is built to work without them, with the
defaults below. The headers are verified after deploy.

## Intent

Some RapidAPI plans bill every request above the monthly quota (jobs-api14 MEGA today, and any
future feed on an overage plan). Nothing in findajob stops it from calling past the quota, and the
charge shows only on the RapidAPI invoice. Several instances can share one key, so one instance
cannot see the account total from its own calls.

findajob should stop calling before the plan starts to bill extra. It should also say how much of
the plan this month has used, in one plain line for whoever runs the instance.

## Goals

- One gate in front of every billed RapidAPI request. No call site can bypass it, and a test enforces this.
- The account-level signal comes first: the quota headers on each response, which include other
  instances' usage on the same key.
- A per-instance counter is the backstop when the headers are missing or stale.
- Retries count. A retry loop cannot pass the cap.
- The guard is on by default, with no setup. Its settings are per instance and set by whoever runs
  the instance, never by the user.
- One plain notice to the user when searches pause. The details go to log events that instance
  monitoring reads, not to the user's health check.

## Non-goals

- Routing health-check traffic to a separate operator channel. That is a separate question.
- Any web page or user control for the plan, the floor or the guard (decision 2026-12-08: users
  make no technical decisions, and no page is operator-only).
- The retired JSearch adapter. It is unregistered, and triage swaps it for jobs-api14.
- Watching upstream plan or price changes (#1521).

## Anti-goals (a failure even if it works)

- A search stops halfway and leaves jobs with no description that nothing fills in later.
- A stale "paused" state blocks a new key, or blocks the onboarding key check for a new key.
- The guard, once paused, can never learn that the quota has reset, because it has stopped calling.
- A guard error (for example, the database is locked) crashes triage or stops the non-RapidAPI sources.
- The user sees technical words (RapidAPI, quota, header, floor) or is asked to decide something.

## What exists today

Every billed RapidAPI request, found by the `x-rapidapi-key` header:

| Call site | Endpoint | Retries |
|---|---|---|
| `fetchers/adapters/jobs_api14.py` `fetch` / `_call_with_retry` | `/v2/linkedin/search`, up to `JOBS_API14_MAX_PAGES` pages per query | one retry on 429 |
| `jobs_api14.py` `live_test` | same, one page per query | none |
| `fetchers/adapters/jobs_api14_indeed.py` `fetch` / `live_test` | `/v2/indeed/search` (full job text in the row) | one retry on 429 |
| `fetchers/adapters/jobs_api14_bing.py` `fetch` / `live_test` | `/v2/bing/search` (18 rows a page) **and** `/v2/bing/get` per row | one retry on 429 |
| `fetchers/__init__.py` `fetch_linkedin_job_data` | `/v2/linkedin/get`, one per new LinkedIn row: both `jobsapi_linkedin` (search) and `gmail_linkedin` (job-alert email) rows | one retry on 429 |
| `onboarding/rapidapi_smoke.py` | key check at onboarding | — |
| `scripts/backfill_jd.py`, `scripts/backfill_linkedin_titles.py` | `/v2/linkedin/get` (manual scripts) | — |

All three feeds use one host (`jobs-api14.p.rapidapi.com`) and share one quota per account
(`docs/getting-started/api-keys.md`). When a LinkedIn get fails, triage stores the job with the
placeholder `[LinkedIn JD unavailable — …]`. No scheduled job fills it in later. `backfill_jd.py`
is manual.

The LLM spend ceiling (`findajob.spend_ceiling`) solves the same problem for OpenRouter and is the pattern here. It
checks before each call, sends alerts deduped per month through the `notifications` table, and
fails closed. One difference: it reads a total after each call, while this guard must *reserve*
each request before sending it, because a request cap is exact and calls can run at the same time.

## Header facts

RapidAPI's documentation says the gateway adds `x-ratelimit-requests-limit`,
`x-ratelimit-requests-remaining` ("before you reach the limit … when this reaches zero, you will
begin experiencing overage charges") and `x-ratelimit-requests-reset` (seconds until the quota
resets) to every response.

**Live probe, 2026-12-09.** One jobs-api14 search with the only key available returned **HTTP 401**
from the RapidAPI gateway (`X-RapidAPI-Proxy-Response` present). The key was refused for
jobs-api14, and the response had no `X-RateLimit-*` headers. So nothing is verified live: not
which headers are sent, not whether `reset` is present, not whether any header shows the plan type,
and not whether `remaining` is per account or per app.

**Consequence (decision 2026-12-09):** the guard must work fully without headers, and must use
them when they appear. Verification moves to after deploy. The `rapidapi_quota_usage` event records
the header values the gate saw, and the first such event on an instance with a working key settles
the facts, which are then recorded on #1094. The gate must record headers from any response that
has them, including 4xx responses. A 401 or 403 response reaches the snapshot code without error
and changes nothing when it has no quota headers.

Outcomes of that first live reading that would need a follow-up:
- **No quota headers at all:** the guard is counter-only and cannot see other instances' use of a
  shared key. The re-open point then falls back to the calendar month. If the plan's period does not
  follow the calendar month, a fifth setting (the plan's reset day) is needed.
- **Headers that differ by endpoint** (search vs get, or LinkedIn vs Bing vs Indeed): one snapshot
  row per host and key is the wrong shape. It becomes one per host, key and endpoint group.

## Approaches considered

- **A — `pipeline.db` table (chosen).** One new table, migration `0025`. The reservation is one atomic
  `UPDATE`, so triage and a web key test running at the same time cannot both pass the cap. It is
  backed up and restored with the rest of the state. It needs the `migration-required` label.
- B — JSON file in `data/`. No migration, but it needs locking across processes and adds a second
  home for state. Rejected.
- C — count events in `pipeline.jsonl`. No storage, but a log is not a reliable counter, and reading
  it before each call is slow. Rejected.

## Design

### The gate

One module, `findajob.fetchers.rapidapi_quota`, owns every billed request. Call sites do not call
`requests.get` for a RapidAPI host. They call one function from the gate (the shape is the
builder's call; for example `rapidapi_get(url, *, headers, params, timeout, purpose, headroom=1)`). The function:

1. **Reserves before sending.** It runs one conditional `UPDATE` that succeeds only when the
   request fits (rules below), and increments this period's count. If the reservation fails, nothing
   is sent, and the caller gets a distinct result or exception (`RapidAPIQuotaPaused`) that it treats
   like "no rows" for this call.
2. **Sends** the request.
3. **Records the headers** from the response (any status, including 429 and 403). It overwrites the
   stored snapshot with the header values, because they are authoritative and include other
   instances' usage. Until the next response, each reservation lowers the stored `remaining` by one.
4. **A retry is a second call through the gate**, with its own reservation. A retry loop therefore
   stops at the cap.

An **inventory test** fails when any module in `src/` or `scripts/` sends a RapidAPI request
other than through the gate (for example, it scans for the host string or the `x-rapidapi-key`
header outside the gate module, with a short explicit allowlist). It follows the same idea as
`PLAIN_FORM_ROUTES`.

### State (migration 0025)

One table, one row per API host and key fingerprint. The builder chooses the exact columns. It must hold:

- `host` (for example `jobs-api14.p.rapidapi.com`) and `key_fp`: a short SHA-256 prefix of the key,
  never the key itself. A different key fingerprint is a different quota. A new key never inherits
  a paused state, so the onboarding key check for a new key is never blocked.
- the last header values seen: `limit`, `remaining`, `reset_at` (absolute UTC, worked out from the
  reset seconds when present), and `seen_at`;
- the time of the last successful (2xx) response for this key fingerprint (for the paused key check);
- the per-instance count for the current period, and the period key it belongs to;
- when the pause was first announced for the period, so the notice is sent once.

No new `notifications.kind` CHECK exists (`notifications.kind` is free text). New kinds are added
to `NOTIFICATION_KINDS` in `notifications/ntfy.py`.

### When a request fits

The settings below are per instance (see Settings).

- **Guard off** (`FINDAJOB_RAPIDAPI_GUARD=off`): always fits. The count and headers are still recorded for the usage line.
- **Plan does not bill overage** (setting, or header detection if the probe shows a reliable signal):
  always fits. The provider stops the calls itself (a 429 at the quota). The count and headers are still recorded.
- **Otherwise (default):** `floor = ceil(limit × FLOOR_PERCENT / 100)`.
  - With **fresh headers** (a snapshot for this key whose `reset_at` has not passed; with no
    `reset_at`, a snapshot from the current calendar month in the stack's time zone): the request
    fits when `remaining − headroom ≥ floor`.
  - With **stale or absent headers**: the request fits when `count_this_period + headroom ≤ cap`,
    where `cap = known_limit − floor`. `known_limit` is the last header `limit` for this key, or
    else `FINDAJOB_RAPIDAPI_MONTHLY_LIMIT`, or else a conservative built-in default of 150 (the
    BASIC plan, the smallest; decision 2026-12-09). A plan bigger than BASIC sends its real limit on the first response, so
    this default matters only when headers never arrive.
- **Headroom and owed descriptions (my call, after the builder check).** Triage runs every
  adapter's `fetch()` first (`triage/orchestrator.py` ~L254). Only then does the per-row loop call
  `fetch_jd` (~L427), which makes each LinkedIn get. So when a LinkedIn search page is checked, the
  gets for earlier pages have not run yet. The gate keeps a process-local count of **descriptions
  still owed** in the current run:
  - a LinkedIn search that returns K rows adds K;
  - the orchestrator adds the number of `gmail_linkedin` rows right after the Gmail fetch;
  - each `/v2/linkedin/get` that passes the gate pays one off (the count never goes below zero).
  A search fits only when `remaining − (1 + page_rows + owed) ≥ floor`, or under the counter rule
  `count + 1 + page_rows + owed ≤ cap`. `page_rows` is 10 for a LinkedIn search, 18 for a Bing search
  and 0 for Indeed (its rows carry the full text). Bing's gets run straight after each Bing page, so
  Bing needs no owed count. The reservation itself counts only the one call; the rest is a check
  that enough room is left. Dedup makes the owed count an over-estimate, which errs on the safe side.
- **A get that does not fit** (for example a Gmail row that arrives after the searches have used the
  room) keeps today's `[LinkedIn JD unavailable …]` placeholder. The guard's log events count such
  rows for the period.

### Un-pausing

A paused guard sends no requests, so it gets no new headers. It opens again when the period
turns: at `reset_at` when the provider gave one, or else at the turn of the calendar month in the
stack's time zone. At that point the snapshot is stale and the counter belongs to the old period, so the
next request fits under the counter rule. Its response brings fresh headers.

### Key checks and searches tests while paused (my call, after the builder check)

- **The onboarding key check** (`verify_rapidapi_key` in `onboarding/rapidapi_smoke.py`, returns
  `(ok, message)` today; used by `web/routes/onboarding.py` ~L389 and by the #1460 source swap,
  `registry.py` ~L308). A key whose gate is not paused is checked normally, through the gate. When the
  gate is paused for that key, the check makes no call and has two outcomes (decision 2026-12-09):
  - **A successful (2xx) response from that same key fingerprint in the current period is on
    record:** the answer is "the key works". The table stores the time of the last 2xx response for
    the fingerprint, and "current period" uses the same boundary as un-pausing.
  - **No such success:** the answer is **unchecked**. It is neither OK nor failed, because a
    subscription can lapse between periods (a 401 seen live on 2026-12-09). Onboarding saves the
    key with no error and no "works" message. The #1460 source swap treats unchecked as *not ready*
    and does not swap this run. The builder chooses how to express the third outcome (for example a
    small result type, or a separate pre-check the two callers make). Both callers and their tests
    change with it.
- **The feed setup page's search test** (`live_test` on each adapter,
  `web/routes/onboarding_feed_config.py`): when paused, it makes no call and shows one plain sentence
  instead of an error. **Approved wording (2026-12-08), use verbatim:** `One of the job search
  services is paused until <date> so it isn't charged extra. Nothing for you to do.` `<date>` is
  formatted as in the user notice.

### Keeping the existing health check quiet during a pause (my call, after the builder check)

The guard adds no health-check line, but some existing checks would fire on their own:

- The dead-feed check (`notifications/health_check.py` ~L424) skips a RapidAPI source when a
  `rapidapi_quota_guard_tripped` event falls in its window, because the zero came from the pause.
- The error rule (~L394) matches any event whose name contains "error", or that has an `error` /
  `exception` / `failed` key. No guard event uses those names or keys.
- `fetch_linkedin_job_data` handles a pause explicitly, before its broad `except`, and logs nothing
  per row. Today's `linkedin_get_error` would fire once per refused row.

### Failure mode

A gate fault (database locked or unavailable, an unexpected value) counts as *does not fit* for
that request. This fails closed for RapidAPI only. The gate logs `rapidapi_quota_guard_fault`
(not "error", for the health-check reason above) and raises nothing past the call site's existing
handling. Triage continues with every other source. A test pins this.

### Events and notices

- `rapidapi_quota_guard_tripped`: the first request in a period that does not fit. It logs
  `host`, `purpose`, the decision rule (headers or counter), `remaining` or `count`, and `limit`. It
  never logs the key or its fingerprint.
- Later refusals in the same period log a lower-volume event (for example a per-run summary).
  This is the builder's call; nothing should log once per refused row.
- **User notice:** one plain ntfy per period at the first trip, new kind `rapidapi_quota_paused`.
  It has no numbers, no technical words and nothing to do. **Approved wording (2026-12-08), use
  verbatim:**
  - Title: `A job search service is paused`
  - Body: `findajob has paused one of its job search services until <date> so it isn't charged extra. Nothing for you to do.`
  - `<date>` is the day the guard opens again, in the stack's time zone, written as month name and
    day (for example "January 3"). It is always a real date: the provider's reset time, or else the
    first of next month.
  - The wording stays true on an instance whose only source is the paused one.
- **Nothing else reaches the user** (decision 2026-12-08). The daily health check and the in-app
  notification list go to the instance's one ntfy topic, which can be the user's. So the guard adds
  **no** line to either. Instance monitoring outside findajob reads the operator detail as log events
  (numbers only; never the key or its fingerprint):
  - `rapidapi_quota_usage`: at most once a day (for example at the end of triage). It logs `host`,
    `period`, `count` (this instance), and `limit`, `remaining` and `reset_at` from the last headers
    when known, plus `plan_bills_overage`.
  - `rapidapi_quota_warning`: once per period, when used reaches 80% of the limit, only where the
    plan bills overage. It carries the same fields.
  - `rapidapi_quota_guard_tripped` (above) includes the reset date and the number of LinkedIn
    rows stored without a description this period, so far.
  - Operator-only routing (an operator topic) is #1482 and is not built here.

### Settings (per instance, environment; set by whoever runs the instance)

| Variable | Default | Meaning |
|---|---|---|
| `FINDAJOB_RAPIDAPI_GUARD` | `on` | `off` turns refusals off. Counting continues. |
| `FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE` | `yes` | `no` for a hard-limited plan: the floor does not apply. Header detection overrides it if the probe shows a reliable signal. |
| `FINDAJOB_RAPIDAPI_FLOOR_PERCENT` | 5 | Share of the plan's limit kept unused. |
| `FINDAJOB_RAPIDAPI_MONTHLY_LIMIT` | unset | The plan's monthly limit, used only when the headers do not give one. |

An unreadable value is treated as the safe default and logged. It never turns the guard off.

## Left to the builder

The gate's function signature; table and column names; how the call sites map
`RapidAPIQuotaPaused` onto their existing "no rows" paths; the per-run refusal summary; where
the daily `rapidapi_quota_usage` event is written.

## Documentation impact

- `docs/getting-started/api-keys.md`: the plan table shows which plans bill overage. A short section
  says what findajob does near the limit, plus the four settings.
- `docs/operations/config-reference.md` and `data/.env.example`: the four variables.
- `docs/architecture/models-and-paths.md` (fetchers) or the file map: the gate module, and the
  rule that every RapidAPI request goes through it.
- `docs/architecture/file-map.md`: the new module, migration and test.
- `AGENTS.md` § Source Adapters: one line saying a new RapidAPI adapter calls through the gate.
- `CHANGELOG.md`: `[Unreleased]` entry plus `### Migration required` (migration 0025, new optional env vars).

## Decisions made during implementation

Points the spec left to the builder, and rulings made while building.

- **D1. Atomic reservation.** Each reservation is one `BEGIN IMMEDIATE` write transaction (load, roll the period, decide, save, commit); SQLite's write lock serialises it across processes.
- **D2. Period.** The row stores `period_end`, the latest header reset or the first instant of next month in the stack's time zone; the count resets only when `now >= period_end`, so a jittery computed reset never resets it early.
- **D3. Need.** A search needs `1 + page_rows + owed`; a get, `live_test` or `key_check` needs 1; a retry reserves as usual but never pays off an owed description.
- **D4. Guard off, or a plan that does not bill overage.** The request always fits, even on a database fault; the fault is logged and that request goes uncounted.
- **D5. Fault.** `RapidAPIQuotaPaused(reopens_on=None)` is raised with no notice and no tripped event; the fault event is logged once per process per phase and the run summary counts faults.
- **D6. Per-run summary.** `emit_run_summary()` runs at the end of triage and of both backfill scripts, and writes `rapidapi_quota_refused` when anything was refused and `rapidapi_quota_usage` once per local day per row of the current key; the dead-feed check is quiet when either the tripped event or a summary in its window records a pause.
- **D7. Key check.** `verify_rapidapi_key` returns `tuple[bool | None, str | None]`, where `(None, None)` means unchecked, so existing two-tuple fakes stay valid and both callers test `is False` and `is None`.
- **D8. Feed page.** A paused `live_test` returns the new bucket `"paused"` with `ok=True` and `paused_until`; the route saves the key to `.env` when at least one query already succeeded (`per_query` is non-empty) and neither saves it nor removes it from the process environment when the pause came before any query; a fault returns bucket `"server"`.
- **D9. Rows without a description.** The count of LinkedIn rows stored without a description is the number of refused `linkedin_get` reservations with `retry=False` this period (`period_unfilled`).
- **D10. The key check's transport.** `rapidapi_smoke` moves from `urllib` to the gate (`requests`); every message is unchanged except the network-failure parenthesis, which shows `type(e).__name__` instead of urllib's `reason`.
- **F1. Notification badge.** The in-app notification list shows the approved title, `A job search service is paused`, as the badge label, so no new copy is added; a shorter label needs sign-off.
- **F2. Swap-skip wording.** `successor_ready` returns reason `unchecked`; the health check has no branch for it and falls back to its existing "triage has not tried yet" wording, so no new health-check text is added.
- **F3. A 200 that reports an error.** A 200 whose body says `hasError: true` counts as a 2xx success, as the spec says literally, so while paused the key check says "works" for that key; a test pins this.
- **F4. Gmail runs after the searches.** `REGISTERED_ADAPTERS` runs Gmail after the jobs-api14 searches.
- **A `rapidapi_quota_refused` summary and the dead-feed check.** The summary quiets the dead-feed check only when it carries `reopens_on` (a real pause); a fault-only run leaves `reopens_on` empty, so a guard that cannot count is still flagged. `rapidapi_quota_guard_tripped` always quiets it.
- **The Gmail LinkedIn owed count.** It is added as the spec says, but in today's adapter order no RapidAPI search runs after the Gmail fetch, so it reserves nothing; a late Gmail get that no longer fits keeps the placeholder.
- **Event logging never raises.** The gate's event logging cannot fail a request: a log write failure cannot lose a billed response or a refusal.
- **Decided in review: a paused feed-page test saves a proven key.** A search test that pauses after its first query has proven the key, so the page saves it (D8); a pause before any query leaves the key unsaved.
- **Known limitation.** During a pause, a Gmail LinkedIn row whose company is blank cannot be resolved by the refused get, so triage rejects it as "company unresolvable", the same as on any other failed get today; the "keeps the placeholder" rule above holds only for rows that have a company. Follow-up #1529 owns the fix.
