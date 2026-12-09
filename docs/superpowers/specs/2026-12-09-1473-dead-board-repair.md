# Dead company boards: repair automatically, or tell the operator once (#1473)

Status: design approved 2026-12-09 (foreman rulings recorded on #1473 `## Decisions`).

## Intent

A company job board in `config/feed_urls.txt` can stop answering, for example because the company moved to
another ATS or renamed its board. Today triage logs a 404, and the daily health check adds
"N job boards not found" every day. That is one ntfy push and one bell row a day, and nobody repairs the board.
Meanwhile the company silently drops out of the user's jobs.

Repairing a board is technical work, and the user makes no technical decisions. findajob repairs what it can by
itself. It tells whoever runs the stack about the rest once. The user sees at most one plain line, with nothing to do.

## Goals

- When a Greenhouse, Lever or Ashby board answers 404 on a triage run, findajob looks for the board's current
  address. If it finds **exactly one** live board whose provider-reported name is the line's company, it
  switches the line and records the change.
- A board findajob cannot repair gets **one** operator line in the health check. It is not repeated while the
  board stays dead. A board that recovers (answers, is removed or is repaired) and later dies again alerts once
  more.
- The user sees one plain line per down board on Settings → Feed URLs, and nothing else.
- The slug resolver is a shared module that #1139 (onboarding slug resolution) reuses.

## Non-goals

- Workday and Gem boards: alert only. They have no slug to guess. Retrying a Workday 422 on other `wdN` pods is
  #1534 (blocked by this issue).
- An operator-only notification channel. The health check is the operator's channel, as in #1460, even though
  its rows also reach the bell.
- Onboarding's slug guessing, the feed-check repair panel and the inline-comment defect. Those stay in #1139.
- Greenhouse EU boards (`boards.eu.greenhouse.io`) as repair *targets*. A dead EU line is still detected and alerted.

## Anti-goals (a failure even if it works)

- Switching to **another company's** board. A wrong switch puts another company's jobs under this company's
  name. When the evidence is not certain, findajob does not switch.
- Asking the user to do anything, or showing the user a technical term (slug, 404, ATS, URL).
- Any request on the paid RapidAPI path, and any cost to the triage run beyond a bounded number of public GETs.
- Losing an edit the operator made to `feed_urls.txt` while triage was resolving.

## Approaches considered

1. **Shared resolver built here, run in triage (picked).** Triage already knows which boards answered 404. One
   step after the fetch resolves up to 5 of them, rewrites the line, and records the result in a small table that
   the health check reads. #1139 reuses the resolver. This matches #1460, where triage swaps a retired source,
   the health check tells the operator, and the Settings page tells the user.
2. **Resolve inside the daily health check.** This keeps triage untouched, but a repaired board waits a day longer,
   and network repair work goes into a reporting job. Rejected.
3. **Alert only, and leave self-repair to #1139.** This fails the issue's first criterion and the foreman's
   "automatic for users" direction. Rejected.

Throttle state: a DB table (migration 0027). `pipeline.jsonl` cannot hold this state. It rotates at 5 MB, and
`recent_log_events` reads only the current file, so a rotation would re-send the alert.

## Design

### 1. Shared detection: `findajob.fetchers.board_health`

Move the dead-board rule out of `notifications/health_check.py` (`_detect_dead_slugs`) into a new module. The rule
itself does not change (#983, #1458): `<ats>_fetch_skip` with a `slug` and `status == 404`; `workday_cxs_list_skip`
with a string `tenant` and status 404/422; `gem_board_not_found` with a `slug`. One change: the Workday result keeps the
`site`, which the event already carries, so the board can be mapped back to its line.

The module also defines "answered": `greenhouse_fetch`, `lever_fetch`, `ashby_fetch` and `gem_fetch` with that `slug`,
and `workday_cxs_fetch` with that `tenant` and `site`. A transient outcome (429, 5xx, timeout, `*_fetch_error`) is
neither dead nor answered.

It maps each board to its `feed_urls.txt` line by parsing the file with each adapter's own `_SLUG_RE` (the
`feed_probe` no-drift rule). The key of a board is the **URL part of its line as written** (the text before `#`,
stripped). One slug can be listed on several lines, for example `boards.` and `job-boards.greenhouse.io/acme`, while
the adapter fetches only the first. The board then maps to the **first** matching line, the one the adapter fetched.
*(Builder-check call.)*

**Company.** The line's inline comment is the company when it is non-empty and
`feed_probe.is_plausible_company_name` accepts it. Otherwise the line has **no stated company**. Uncommented lines
are common: Greenhouse takes the company from its API, so a Greenhouse line needs no comment. Such a line is still
resolved, in the narrower slug-only mode of §2. *(Builder-check call.)*

### 2. Shared resolver: `findajob.fetchers.board_resolver`

`resolve(company: str | None, dead_kind: str, dead_slug: str) -> Resolution`. It never raises. Every network failure is an
outcome. It uses only public ATS endpoints and no API keys.

- **Candidates.** The resolver builds them deterministically from the company name. It lowercases the name, splits it on
  non-alphanumerics, and drops legal suffixes (`inc llc ltd corp corporation co company plc gmbh`). Then it forms the
  joined form (`acmerobotics`) and the hyphenated form (`acme-robotics`). Each form is repeated without one trailing
  descriptor (`technologies technology labs ai hq group holdings`). The dead slug itself is a candidate too, because a
  company that moved ATS often keeps its slug. Each candidate must match `^[a-z0-9][a-z0-9-]{0,62}$`. Candidates
  are de-duplicated, and at most 6 are kept.
- **Probe.** Each candidate is probed on Greenhouse, Lever and Ashby, except the exact dead `(kind, slug)`. That is at
  most 18 GETs per board. The GETs run in parallel with `feed_probe`'s User-Agent, an 8 s timeout and `stream=True`
  liveness, and reuse `feed_probe`'s endpoint templates from the adapters. Live means HTTP 200.
- **Identity (verified live 2026-12-09).** For each live candidate, fetch the provider's own name for the board:
  - Greenhouse: `GET https://boards-api.greenhouse.io/v1/boards/{slug}` → JSON `name`.
  - Lever: `GET https://jobs.lever.co/{slug}` → HTML `<title>`.
  - Ashby: `GET https://jobs.ashbyhq.com/{slug}` → HTML `<title>`, without a trailing ` Jobs`. A missing Ashby board
    answers 404 with the title `Jobs`, so a non-200 page is never evidence.

  A candidate is **verified** when the provider name and the identity key are **equal after normalization**:
  lowercase, legal suffixes dropped, every non-alphanumeric removed (`Acme Robotics, Inc.` → `acmerobotics`).
  The identity key is the stated company when the line has one. Otherwise it is the dead slug, normalized the same
  way. This is stricter than `company_match()`'s containment test on purpose: "Acme" must not verify "Acme Bank".
  A false "no match" costs only an alert.
- **Slug-only mode (no stated company).** The only candidates are the dead slug itself and its hyphen and no-hyphen
  forms. The verified provider name becomes the company for the rewritten line and for the operator NOTE.
- **Outcome.** Exactly one verified board → `repaired(kind, slug, url, name)`, where `name` is the provider's name.
  No live candidate → `none_found`. Live candidates but none verified → `unverified`. Two or more verified →
  `ambiguous`. Only HTTP 200 and 404 count as answers (R2/R3): an exception, a 429, a 5xx or any other status on a
  liveness request, and an exception or a non-200/404 status on a live candidate's name page, make the lookup
  `unreachable`, unless two boards already verify (then `ambiguous`: the order is ambiguous first). A name page that
  answers 200 with no usable name, or with an unsafe one, is a board that does not verify (`unverified`). The
  resolver switches only when exactly one board verifies and no request failed. The resolver logs one `board_resolve` event per board, with the
  outcome and the request count. It never logs the company name, and the event has no `error`, `exception` or
  `failed` key, because the health check counts any event with one of those keys as an error.

### 3. Triage step: `findajob.fetchers.board_repair.repair_dead_boards(conn, run_started_at)`

This runs once in `triage/orchestrator.py` after the fetch loop and before scoring. It runs only when the run was not
offline. It fails soft: any exception logs `board_repair_failed` with a phase, and triage goes on.

1. Read this run's events from `pipeline.jsonl` (`ts >= run_started_at`), and work out the dead and answered boards
   with §1.
2. Update `dead_boards` (§4):
   - Insert a row for each dead board not in the table yet. The row is keyed by the board's **first** line.
   - Set `last_dead_at` on the rows that are already there, and refresh their `company` from the current line
     (R5). A repaired row keeps the company recorded with its move.
   - Delete the rows whose board answered this run.
   - Delete the rows whose address is no longer a board's first `feed_urls.txt` line, except repaired rows that are
     still waiting for their NOTE (`repaired_to` set). A line removed and later added back is a fresh row.
   - A board that 404s in one fetch attempt and answers in a later attempt of the same run counts as answered.
3. Pick at most **5** Greenhouse, Lever or Ashby rows to resolve: rows never tried first, then the oldest
   `last_resolve_at`. Resolve them in turn, then set `last_resolve_at` and `resolve_outcome` (a resolve that raised
   still sets `last_resolve_at`, so it cannot starve the cap). Targets the operator undid (U1) are not tried. Workday and Gem
   rows are never resolved: their `resolve_outcome` is `unsupported`, set on insert.
4. For each `repaired` outcome, rewrite the line under a sidecar lock
   (`config/.feed_urls.txt.lock`, the same pattern as `active_sources_lock`). Re-read the file under the lock. If the
   line's URL part is no longer the dead address, skip. Otherwise replace only that line with
   `<new url>  # <company>`. Keep the old comment text when there was one; otherwise use the verified provider name,
   so `jobs.company` keeps a real name on a Lever or Ashby target. Keep every other line and the file mode, and write
   to its own temp name, then `os.replace`. **If the new board is already listed** (same kind and slug on another
   line), drop the dead line instead of writing a duplicate. Any later lines with the same dead (kind, slug) are
   dropped too, because the adapter never fetched them. *(Builder-check call.)* After the write, call
   `metrics.config_changes.record_lever("feed_urls", changed_by="board_repair", change_summary="Moved <company>'s job
   board from <old> to <new>")`, and log a `board_repaired` event with `old`, `new` and `company`. Set
   `repaired_to`, `repaired_at` and `company` on the row. The health check deletes the row after it sends the NOTE (§5).
5. The `/config/` editor save and the onboarding injector's write of `feed_urls.txt` take the same lock around their
   writes. A browser copy that is already stale can still overwrite a repair. That is accepted. findajob reads a
   stale save that puts the old line back as an undo (Wording rulings, item 3): it does not repair the board again,
   and the operator WARN goes out once.

New repair URLs: `https://boards.greenhouse.io/{slug}`, `https://jobs.lever.co/{slug}`, `https://jobs.ashbyhq.com/{slug}`.

### 4. Table: migration `0027_dead_boards.sql`

```sql
CREATE TABLE dead_boards (
    address         TEXT PRIMARY KEY,   -- URL part of the feed_urls.txt line, as written
    kind            TEXT NOT NULL,      -- greenhouse | lever | ashby | workday | gem
    company         TEXT,               -- inline comment when plausible, else NULL
    first_dead_at   TEXT NOT NULL,      -- naive UTC 'YYYY-MM-DD HH:MM:SS'
    last_dead_at    TEXT NOT NULL,
    last_resolve_at TEXT,
    resolve_outcome TEXT,               -- none_found | unverified | ambiguous | unreachable | unsupported
    alerted_at      TEXT,               -- set when the health check sent the operator WARN
    repaired_to     TEXT,               -- new address, set by a repair; the row waits for the NOTE
    repaired_at     TEXT
);
```

The repaired NOTE is sent from these columns, not from `pipeline.jsonl` events. The NOTE is sent once whatever
the log does: a rotation, a manual triage, or a second health-check run. *(Builder-check call.)*

The comments go outside the statement in the real file (migrations README). Follow the README checklist: update the
schema snapshot, pin the SHA, add a CHANGELOG `### Migration required` entry, and put the `migration-required` label on
the PR. A row exists only while the board is dead and still listed, so "recovered then dead again" is a fresh row with
`alerted_at` NULL. That gives the alert-once rule without any extra state.

### 5. Health check (operator lines)

The daily `_dead_slug_warning` line is **removed**. In its place:

- **(a) Repaired.** For each `dead_boards` row with `repaired_to` set, the approved words, verbatim. Delete the row
  after `send()` returns a row id:
  `NOTE: findajob moved Acme's job board to its new address, https://jobs.ashbyhq.com/acme (it was https://jobs.lever.co/acme). To undo it, put the old line back in config/feed_urls.txt.`
- **(b) Not repairable.** For each `dead_boards` row with `alerted_at` NULL, `repaired_to` NULL, and a
  `resolve_outcome` of `none_found`, `unverified`, `ambiguous` or `unsupported`, whose address is still listed, the
  approved words, verbatim. An `unreachable` outcome (a network problem) does not use up the one alert. That row
  waits for a run that got answers, except that a board dead for 7 days or more whose latest lookup is still
  `unreachable` gets the WARN once (R4). *(Builder-check call.)*
  `WARN: Acme's job board at https://jobs.lever.co/acme was not found, and findajob couldn't find a new address for it, so no jobs from Acme come in. Correct or remove the line in config/feed_urls.txt.`
  When `send()` returns a row id, set `alerted_at` on those rows. A row waiting behind the cap of 5 (`resolve_outcome` NULL)
  is not alerted yet.
- When the line has no stated company, the approved variant (Wording rulings, item 1) is used.
- Because of this, a stack whose only issue is a board that has already been alerted sends no health check at all.

### 6. User line: Settings → Feed URLs

`settings/feed_urls.html` shows the approved line for each `dead_boards` row with `repaired_to` NULL whose address
is still listed. Repaired rows show nothing:

`findajob can't reach Acme's job board right now, so jobs from Acme may not show up for a while.`

There is no button, no Next steps card and no bell row. A row with no stated company shows no user line (Wording rulings,
item 2).

## Constraints

- All network calls are public ATS GETs. No `RAPIDAPI_KEY`, no `rapidapi_quota`, and no LLM call.
- Bounded cost per run: at most 5 boards × (18 liveness GETs + up to 18 name GETs), parallel, 8 s timeouts.
- The resolver and the repair step never raise into triage. A failed health-check section never stops the health check.
- No instance, host, client or business detail appears in code, tests, docs or this spec.

## Testing (acceptance)

- Resolver, with the provider responses mocked: one verified board → `repaired`; a live board whose name differs →
  `unverified` ("Acme" vs "Acme Bank"); two verified boards → `ambiguous`, even when another request failed; any failed request, or a status other
  than 200 or 404, with no second verified board → `unreachable`; a move the operator undid is never a candidate;
  slug-only mode verifies against the slug and probes only the slug forms; an Ashby 404 page titled `Jobs` never
  verifies. The candidate generator keeps only safe slugs.
- Repair step: a recorded auto-repair (line rewritten, other lines and mode kept, one `config_changes` row with
  `board_repair`, `board_repaired` event, row marked `repaired_to`). A line edited during resolve is not overwritten.
  A target already listed drops the dead line. A cap of 5 with 6 dead boards. Workday and Gem are never resolved.
  A 404 followed by an answer in the same run clears the row.
- Health check: an unrepairable board alerts once, and on the next day it does not alert again. A board that answers
  clears its row, then dies again and alerts once more. A board waiting behind the cap is not alerted, and neither is
  an `unreachable` board dead for less than 7 days; a board dead for 7 days or more whose latest lookup is still
  `unreachable` alerts once. The clock is `first_dead_at`, not the first `unreachable`: a board dead 8 days that
  waited behind the cap and got its first `unreachable` today alerts at once. The repaired NOTE has the approved words, is sent once, and a second health-check run does not repeat it.
  The old daily line is gone. The existing #983/#1458 detection tests move with the rule.
- Settings → Feed URLs shows the user line for a down board and nothing after a repair (route-level test).

## Left to the builder

The exact module split inside `fetchers/` and the helper names. How `run_started_at` is captured. The order of the
health-check lines. The exact descriptor and suffix lists (keep them small and documented). Whether the parallel probe
reuses `feed_probe`'s executor helper.

## Documentation impact

- `docs/architecture/models-and-paths.md` or `scripts.md` (whichever describes the triage steps): the repair step.
- `docs/architecture/data-ownership.md`: the new `dead_boards` table (safe to lose; it rebuilds from the next run).
- `docs/architecture/file-map.md`: the new modules.
- `docs/operations/config-reference.md` § `config/feed_urls.txt`: findajob may rewrite a dead line by itself, and
  a `board_repair` row appears in config changes.
- `docs/architecture/web-frontend.md`: the Feed URLs page shows the down line, if it lists that page's content.
- `CHANGELOG.md`: an `[Unreleased]` entry plus `### Migration required` for 0027.
- `docs/superpowers/specs/` (this file); #1139 should cite `board_resolver` when it is planned.

## Wording rulings (foreman, 2026-12-09)

1. Operator WARN for a line with no stated company that could not be repaired (§5), approved verbatim:
   `WARN: The job board at https://boards.greenhouse.io/acme was not found, and findajob couldn't find a new address
   for it, so no jobs from it come in. Correct or remove the line in config/feed_urls.txt.`
   A repaired line always has a name, the provider's, so the NOTE needs no variant.
2. User line for that same case (§6): **show nothing.** A line that can't say which company tells the user nothing
   they can use.
3. **An undone repair is never repeated (U1).** Every `board_repair` row in `config_changes` stores `{"old": <old
   address>, "new": <new url>}` as JSON in the existing, so far unused, `diff_summary` column. When a dead address is
   listed again, the operator has put the old line back. findajob then drops every earlier target from that address
   from the resolver's candidates, so the target never counts toward "exactly one". If nothing else verifies, WARN (b)
   goes out once, with its approved words. findajob adds no new column or table for this, and never parses the summary
   text. A test fixes the JSON format.

## Decisions made during implementation

- **Workday "answered".** A Workday board answers only on `workday_cxs_fetch` with its tenant and site; the `workday_cxs_fetch` (count 0) that follows a `workday_cxs_list_skip` in one attempt does not count, so a dead Workday board stays dead.
- **Answered anywhere in the run wins.** A board that 404s in one attempt and answers in a later one is answered, whatever the order of the events.
- **Unknown name means `unreachable`.** A live candidate whose name page raised an exception or answered with a status other than 200 or 404 leaves its identity unknown: findajob never switches, and the lookup is `unreachable`, even when another candidate verified. A name page that answered 200 but holds no `<title>` or no safe name is a known board that does not verify (`unverified`, which is alerted).
- **R2/R3: 200 and 404 are the only answers.** Any other status, a timeout or a 5xx on any request makes the lookup `unreachable`: no switch, no alert, tried again next run. The one exception to that order is two verified boards: that outcome is `ambiguous` (alerted), checked first. The resolver switches only when exactly one board verifies and no request failed.
- **R4: the 7-day unreachable alert.** A board dead for 7 days or more whose latest lookup is still `unreachable` gets the WARN once.
- **R5: the current-line company.** The identity key and the recorded company come from the current feed line, and `record_dead` refreshes the stored company.
- **U1: the stale-save note.** A repair stores `{"old","new"}` JSON in `config_changes.diff_summary`. findajob never repeats a repair the operator undid by putting the old line back. A stale `/config/` save that reverts a repair counts as an undo: no re-repair, and the WARN goes out once. This replaces "repairs it again" in §3 item 5.
- **Provider-name sanitization.** HTML entities in a provider name are decoded first (`html.unescape`), and then the name is checked: one that holds a `#`, a line break or any other control, format or line/paragraph-separator character (Unicode `Cc` other than space and tab, `Cf`, `Zl`, `Zp`), or that is not a plausible company name (a URL, more than 50 characters or more than 6 words), is never written to `feed_urls.txt` or a NOTE, and its candidate counts as unverified. An entity that decodes to `#` or a line break is caught by the check after decoding.
- **`prune` never deletes a repaired row.** A row with `repaired_to` set waits for the health check's NOTE. Every other row is kept only while its address is currently a board's first `feed_urls.txt` line.
- **A resolver that raised still touches its row.** `last_resolve_at` is set, so a board that always fails cannot starve the cap of 5.
- **A repaired row keeps its recorded company.** `record_dead` refreshes the company of an unrepaired row only, so the NOTE names the company the move recorded.
- **The hook runs after the drift scan.** Triage runs the repair after the fetch loop and the drift scan, and only when the run was not offline.
- **The health-check section skips silently on database errors, and a feed-file problem only stops the WARNs.** A missing table or an unreadable database skips the section. A missing or unreadable `feed_urls.txt` lists nothing, so the NOTEs still go out and no WARN does; a bad byte in it is replaced on read and spoils only the line it is on. None of these stops the health check.
- **A `/config/` lock failure saves unlocked, with no event.** The editor save goes ahead as it did before the lock existed; no new event name is logged.
- **The switch trusts the provider's board name (accepted risk, foreman ruling S1, 2026-12-09).** The name that verifies a board is set by the board's owner. A board registered under the same name on another provider after the old board died could be switched to, and its postings would show under that company. findajob accepts this. It is the same trust it already places in a board address guessed from a company name (#1139). An attack needs someone who targets one instance and pays the provider for the slug. The switch needs exactly one verified board, the `NOTE` names it, and undoing it sticks (U1). Two-run confirmation and operator confirmation were considered and not taken: the first barely slows a patient squatter and delays every repair a day; the second gives up automatic repair. The `NOTE` reaches whoever reads the instance's `NTFY_TOPIC` and its in-app notifications.
