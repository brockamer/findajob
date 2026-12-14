# Bulk actions on All jobs (#1463) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** On All jobs, the user can tick several rows, or every job in the current view, and apply one action to all of them. The actions are Later, Pass (with one reason), I withdrew, Archive and Bring back. Each job goes through its existing `request_*` gate. One plain result line follows, and the list keeps its view, search, filters and sort.

**Architecture:**
- **`findajob.actions`** gets:
  - `request_bulk(db, action, fingerprints, *, reason)`, which loops the existing gates and sorts their outcomes into four lists;
  - `BulkResult`;
  - `BULK_CAP = 500`;
  - a keyword-only `notify` on `request_reject` and `request_withdraw`, so the batch can send one notice per company after the loop.
- **`findajob.web.all_jobs`** gets `view_fingerprints(...)`: the view's own WHERE, search, filters and sort, with no paging. It resolves "Select all {n} in this view" and intersects ticked fingerprints with the view.
- **New pure module `findajob.web.all_jobs_bulk`** holds:
  - the approved words and the one count helper;
  - the action table per view;
  - the confirm rule;
  - the result-parameter encoder, validator and renderer.
- **One plain-form route, `POST /jobs/bulk`,** in `routes/all_jobs.py`. It answers 303 to the same list URL plus fixed, validated result parameters.
- **Templates:** one bulk `<form>` (the bar) above the list. Row tick boxes point at it with `form="bulk-form"`, so no form is nested (the Archived rows' Bring back forms stay as they are). A confirm `<dialog>` sits after the list.
- **`static/all_jobs.js`** (vanilla) gains the counter, Select-all, Show-more handling, the confirm and the double-submit guard. It holds no words.

**Tech Stack:** Python 3.12, FastAPI/Starlette, SQLite, Jinja2, vanilla JS (Alpine.js already loaded; not needed for the new code), pytest, ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-14-1463-bulk-actions-all-jobs.md`

## Global Constraints

- Run every command from the worktree root, `cd "$(git rev-parse --show-toplevel)"`. Prefix every pytest, python and mypy command with `PYTHONPATH=$PWD/src`, because the venv's editable install points at the main checkout. This plan writes no absolute home path, because the repo is public.
- Editable-install check, once per task: `PYTHONPATH=$PWD/src uv run python -c "import findajob.actions as a; print(a.__file__)"`. Expected: a path that ends `findajob-1463/src/findajob/actions.py`.
- Focused tests: `PYTHONPATH=$PWD/src uv run pytest <files> -q`. The full suite runs in CI or in a slot the foreman grants, never in a task.
- Lint and types: `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/`, `PYTHONPATH=$PWD/src uv run mypy src/findajob/`.
- `BULK_CAP = 500` jobs per batch. A larger selection changes nothing and shows the over-cap words.
- Confirm rule: `n > 10`, or action `pass` with `n >= 2`. These are `CONFIRM_OVER = 10` and `CONFIRM_PASS = 2` in `all_jobs_bulk`.
- Action codes: `later`, `pass`, `withdrew`, `archive`, `unarchive`. No underscores, because the copy test bans `[a-z]+_[a-z_]+` in visible text. Result code `over` is added for the cap.
- Per-view actions (spec table, exact):
  - `all`, `new`, `ready`, `check`, `fair`, `weak`: later, pass, archive
  - `later`, `backup`: pass, archive
  - `applied`, `interviewing`, `offer`: withdrew, archive
  - `you-passed`, `they-passed`, `withdrew`: archive
  - `archived`: unarchive
  - `researching`: none
- Gates: later → `request_waitlist`; pass → `request_reject(…, notify=False)`; withdrew → `request_withdraw(…, notify=False)`; archive → `request_archive`; unarchive → `request_unarchive`. The batch has no stage logic, and nothing outside a gate writes a stage, `feedback_log`, a folder or `archived_at`.
- Web is the write surface (AGENTS.md):
  - the route only maps `BulkResult` to a 303;
  - `actions` imports nothing from `findajob.web`;
  - the view→actions table and the reason check live in the web layer.
- The new unsafe route is listed in `PLAIN_FORM_ROUTES` (`tests/test_web_htmx_guard.py`) and covered by a cross-site test (`tests/test_web_cross_site.py`).
- No `hx-*` on any input, select or form; no `hx-push-url`; no history writes in JS (#1218). Third-party JS stays vendored; no new dependency.
- Copy every user-facing string verbatim from the spec's Words section. Every count with a noun goes through `all_jobs_bulk.count_words(n, one, many)`. Strings marked **NEEDS MAINTAINER APPROVAL** must not ship until approved.
- Result parameter names: `bulk`, `bulk_n`, `bulk_already`, `bulk_skipped`, `bulk_skip` (comma-joined, at most 5), `bulk_busy`. Each count param is omitted when 0 (except `bulk_n`). Never reuse `n`, `skip`, `done`, `job`, `from` or `offset`.
- Commits: `git add <exact paths>` only, never `-A` or `.`. Run `git branch --show-current` before each commit and confirm it starts with `feature/1463`. Each message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- If an existing assertion fails and this plan does not name it, stop and report it. Do not rewrite it.

## Review Focus

1. **A crafted or unknown `view` would widen the scope.** `ListState.parse` silently turns an unknown view into `all`. The route must check the raw `view` against `VIEW_IDS` *before* parsing, and answer 400. Test: `view=bogus&all=1&do=archive` gives 400 and no job is archived (Task 5).
2. **The form field limit.** Starlette's default `max_fields=1000` answers a bare 400 before route code runs. A user can reach it honestly with Show more and "Select all shown". The route reads `await request.form(max_fields=_BULK_MAX_FIELDS)`, which is 5150. Test: 1,200 `fp` fields give a 303 with `bulk=over` and no gate call (Task 5).
3. **A locked database partway through.** A gate can raise after its first write. The batch must `db.rollback()`, stop, and report the untried jobs separately from "skipped". Test: the second job's half write is gone on a second connection, `db.in_transaction` is false, and `not_tried == ("b", "c")` (Task 2).
4. **Notices.** Sent once per exact company string, blank skipped, after the loop, from a `finally`, so a mid-batch exception still sends them for jobs already changed. `notify=False` never reaches single-job callers. Tests: dedupe; a passed waitlisted job not listed; the exception path; the signature default (Tasks 1 and 2).
5. **"Select all" means exactly the list the user sees.** `view_fingerprints` must equal the concatenated `list_query` pages for every view and every sort, including `sort=applied`, whose ORDER BY uses the `applied_at` select alias. It must also respect search and filters, and never include an archived job outside Archived. Test: a parity test over all views × sorts plus a 120-row multi-page case (Task 3).

## Decisions made in this plan (append to the spec in Task 7)

- **D1 `already`** (job already in the target state, routine on All): neither changed nor skipped. The result line adds the tail `{n} were already there.` / `1 was already there.` after the changed sentence when the count is above 0 (maintainer, 2026-12-14; same tail for every action). "Moved {n} jobs to Later." counts only jobs this batch changed. If nothing changed, the line says "No jobs changed." A double submit is prevented by the form going inert after submit.
- **D2 Ticked jobs no longer in the view:** never sent to a gate. A well-formed fingerprint whose row exists but that the view no longer holds is counted as *skipped* and named ("…because they changed…"). An unknown fingerprint is dropped silently, and so is a malformed one. *(Open question Q2.)*
- **D3 Locked database:** on `sqlite3.OperationalError` whose text contains `locked` (`actions._locked`), the batch rolls back the open transaction, stops, and returns the current and remaining fingerprints as `not_tried`. Any other exception rolls back and is re-raised after the notices.
- **D4 Order:** jobs are processed in the view's sort order (select-all, and the intersection result). Skipped names follow that order, with left-the-view jobs after the gate-refused ones, in form order. At most 5 are named.
- **D5 Requests the page cannot produce get 400, no words:** unknown view; neither or both of `do` and `reason`; a `do` outside the action codes; an action the view does not offer; a Pass reason not among the user's current reason chips; a batch needing a confirm without `confirmed=1`. An honest page cannot hit the last one:
  - "Select all {n} in this view" is offered only when the view holds more than 50 rows, so the client always confirms it;
  - a ticked set only shrinks on the server, and the confirm rule only grows with n.
- **D6 Notices:** pass and withdrew notices go after the loop, one per unique non-blank company of the changed jobs, in first-seen order. They are read after the batch, so a waitlisted job the batch itself passed on is not listed.
- **D7 Archive on All of a job findajob is researching:** `request_archive` has no prep check by design (#1465), so the batch archives it while Later and Pass skip it. No check is added, because the batch has no stage logic. *(Open question Q3.)*
- **D8 The result line cannot be checked against the database** (unlike `list_result`), so a reload or Copy link repeats it until the user navigates away. Accepted; no token store. *(Q4.)*
- **D9 Screen-reader label:** each row box uses `aria-labelledby="bulk-select-word jt-{fp}"`. That combines one page-level `<span id="bulk-select-word" class="sr-only">Select</span>` with the title link (`id="jt-{fp}"`), so the accessible name is "Select {title}". An `aria-label` would repeat each title in visible text and break the exactly-once title counts in `tests/test_web_all_jobs_copy.py::test_each_story_reads_in_plain_words`.
- **D10 Confirm sentences** ride in `data-confirm` attributes on the submit buttons, with `{n}` and `{reason}` placeholders the JS fills through `textContent`. They are not in visible text. "Mark {n} jobs as withdrawn?" contains `withdrawn`, which `_check_copy`'s stage-code regex rejects in visible text. Confirms appear only at n ≥ 2, so they are always plural. "{n} selected" has no noun and "Select all {n} in this view" appears only at n ≥ 51. So no client-side pluraliser exists.

---

## Goal + scope

**Built here:**
- tick boxes on every All jobs view except Researching, including rows added by Show more;
- "Select all shown" and "Select all {n} in this view";
- a bar with `{n} selected`, the view's actions and Clear;
- a confirm before a large batch;
- one batch function over the existing gates, with a notice per company;
- `POST /jobs/bulk`;
- the result line;
- docs.

**Not in scope** (spec Non-goals):
- batch undo (each job keeps its own page's undo);
- batch Research, Write my application or interview prep;
- bulk actions on Next steps or the new-matches deck;
- any change to single-job routes beyond the default-preserving `notify` keyword.

---

## Task 1: `notify` keyword on `request_reject` and `request_withdraw`

**Files:**
- Modify: `src/findajob/actions.py` (`request_reject` ~2649, `request_withdraw` ~2716)
- Modify: `tests/test_actions_gates_transitions.py`
- Add to the commit: `docs/superpowers/specs/2026-12-14-1463-bulk-actions-all-jobs.md` (currently untracked) and `docs/superpowers/plans/2026-12-14-1463-bulk-actions-all-jobs.md`

**Steps:**
- [ ] Write the failing tests in `tests/test_actions_gates_transitions.py`. Reuse its `db`, `popen_calls`, `_job` and `_feedback_rows`, and add `import inspect`:
  ```python
  def test_reject_and_withdraw_take_a_keyword_only_notify_that_defaults_to_true() -> None:
      for gate in (actions.request_reject, actions.request_withdraw):
          p = inspect.signature(gate).parameters["notify"]
          assert p.kind is inspect.Parameter.KEYWORD_ONLY and p.default is True

  def _notices(calls): return [c for c in calls if any("notify.py" in a for a in c)]

  def test_reject_with_notify_false_rejects_writes_feedback_and_sends_nothing(db, popen_calls):
      _job(db, "scored"); _job(db, "waitlisted", fp="other")
      assert actions.request_reject(db, "fp", "Not relevant", notify=False) == ActionResult("done", stage="rejected")
      assert _feedback_rows(db) == 1 and _notices(popen_calls) == []

  def test_withdraw_with_notify_false_sends_nothing(db, popen_calls):
      _job(db, "applied"); _job(db, "waitlisted", fp="other")
      assert actions.request_withdraw(db, "fp", notify=False) == ActionResult("done", stage="withdrawn")
      assert _notices(popen_calls) == []

  def test_reject_by_default_still_sends_the_notice(db, popen_calls):
      _job(db, "scored"); _job(db, "waitlisted", fp="other")
      actions.request_reject(db, "fp", "Not relevant")
      assert len(_notices(popen_calls)) == 1
  ```
- [ ] Run them and see `TypeError` / `KeyError: 'notify'`.
- [ ] Code. The signatures become:
  - `def request_reject(db: sqlite3.Connection, fingerprint: str, reason: str | None, *, notify: bool = True) -> ActionResult`
  - `def request_withdraw(db: sqlite3.Connection, fingerprint: str, *, notify: bool = True) -> ActionResult`

  Each calls `notify_waitlist_resurface(db, job["company"])` only `if notify:`. Add one docstring sentence to each: "`notify=False` (the All jobs batch, `request_bulk`) skips the waitlist notice; the caller sends it once per company."
- [ ] Confirm every other caller still gets the default: `grep -rn "request_reject(\|request_withdraw(" src/`. The expected callers are `routes/jobs.py`, `routes/materials.py` and `routes/board_actions.py`, none passing `notify`.

**Verification:**
- `PYTHONPATH=$PWD/src uv run pytest tests/test_actions_gates_transitions.py tests/test_job_actions.py tests/test_board_actions.py -q`: all pass.
- ruff check/format and mypy: clean.

**Commit:**
```
Let the Pass and Withdrew gates skip their waitlist notice on request (#1463)

request_reject and request_withdraw take a keyword-only notify=True. The
All jobs batch passes False and sends one notice per company itself.
Every existing caller keeps the default. Adds the approved spec and the
plan.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```
(`git add src/findajob/actions.py tests/test_actions_gates_transitions.py docs/superpowers/specs/2026-12-14-1463-bulk-actions-all-jobs.md docs/superpowers/plans/2026-12-14-1463-bulk-actions-all-jobs.md`)

---

## Task 2: `request_bulk` and `BulkResult` in `findajob.actions`

**Files:**
- Modify: `src/findajob/actions.py`. Place the code after `request_unarchive`, so the gate map can name every gate.
- Create: `tests/test_actions_bulk.py`. Copy the `popen_calls`, `root`, `db` and `_job` fixture shapes from `tests/test_actions_gates_transitions.py`, with a `company` and `synthetic` parameter on `_job`.
- Modify: `docs/architecture/board-lifecycle.md`

**Steps:**
- [ ] Write the failing tests in `tests/test_actions_bulk.py`. Seed jobs `a`, `b`, `c` (company "Acme" unless stated). For tests that count gate calls, use a `recorder(monkeypatch, name, outcome="done")` helper that replaces `actions.<name>` and records `(fingerprint, args, kwargs)`.
  ```python
  @pytest.mark.parametrize(("action", "gate"), [("later", "request_waitlist"), ("pass", "request_reject"),
      ("withdrew", "request_withdraw"), ("archive", "request_archive"), ("unarchive", "request_unarchive")])
  def test_each_action_calls_its_own_gate_once_per_job(...):
      calls = recorder(monkeypatch, gate)
      result = actions.request_bulk(db, action, ["a", "b"], reason="Not relevant" if action == "pass" else None)
      assert [c[0] for c in calls] == ["a", "b"] and result.changed == ("a", "b")
      # pass: args == ("Not relevant",) and kwargs == {"notify": False}; withdrew: kwargs == {"notify": False}

  def test_a_mixed_batch_changes_the_rest_and_skips_the_refused_job(db):   # a scored, b applied, c scored
      assert actions.request_bulk(db, "later", ["a", "b", "c"]) == BulkResult(changed=("a", "c"), skipped=("b",))
      assert [_stage(db, f) for f in "abc"] == ["waitlisted", "applied", "waitlisted"]

  def test_already_counts_as_neither_changed_nor_skipped(db):              # a waitlisted, b scored
      assert actions.request_bulk(db, "later", ["a", "b"]) == BulkResult(changed=("b",), already=("a",))

  def test_an_unknown_job_is_skipped_not_raised(db):                      # a scored
      assert actions.request_bulk(db, "archive", ["nope", "a"]) == BulkResult(changed=("a",), skipped=("nope",))

  def test_a_job_findajob_is_researching_is_archived_but_not_moved_to_later(db):   # D7; a prep_in_progress + running prep task
      assert actions.request_bulk(db, "later", ["a"]).skipped == ("a",)
      assert actions.request_bulk(db, "archive", ["a"]).changed == ("a",)

  def test_duplicates_are_tried_once(monkeypatch, db):
      calls = recorder(monkeypatch, "request_archive")
      actions.request_bulk(db, "archive", ["a", "a", "b"]); assert [c[0] for c in calls] == ["a", "b"]

  def test_more_than_the_cap_raises_and_tries_nothing(monkeypatch, db):
      calls = recorder(monkeypatch, "request_archive", "not_found")
      with pytest.raises(ValueError): actions.request_bulk(db, "archive", [f"f{i}" for i in range(501)])
      assert calls == []
      assert len(actions.request_bulk(db, "archive", [f"f{i}" for i in range(500)]).skipped) == 500

  def test_bad_calls_are_refused(db):
      with pytest.raises(ValueError): actions.request_bulk(db, "delete", ["a"])
      with pytest.raises(TypeError): actions.request_bulk(db, "archive", "abc")
      for blank in (None, "", "   "):
          with pytest.raises(ValueError): actions.request_bulk(db, "pass", ["a"], reason=blank)
      db.execute("BEGIN")
      with pytest.raises(RuntimeError): actions.request_bulk(db, "archive", ["a"])

  def test_a_bulk_pass_writes_feedback_log_for_each_job_exactly_as_a_single_pass(db):
      # s, a, b scored with identical columns; c synthetic=1
      actions.request_reject(db, "s", "Not relevant")
      result = actions.request_bulk(db, "pass", ["a", "b", "c"], reason="Not relevant")
      assert result.changed == ("a", "b", "c")
      cols = "title, company, relevance_score, reject_reason, jd_excerpt"
      row = lambda fp: db.execute(f"SELECT {cols} FROM feedback_log WHERE job_id=?", (f"id_{fp}",)).fetchall()
      assert row("a") == row("b") == row("s") and len(row("a")) == 1 and row("c") == []

  def test_notices_go_once_per_company_after_the_batch(monkeypatch, db):  # a,b Acme; c Birch Lane; d company ""
      sent = []; monkeypatch.setattr(actions, "notify_waitlist_resurface", lambda conn, co: sent.append(co))
      actions.request_bulk(db, "pass", ["a", "b", "c", "d"], reason="Not relevant")
      assert sent == ["Acme", "Birch Lane"]

  def test_a_waitlisted_job_passed_in_the_same_batch_is_not_in_the_notice(db, popen_calls):  # a scored, w waitlisted, both Acme
      actions.request_bulk(db, "pass", ["a", "w"], reason="Not relevant")
      assert [c for c in popen_calls if any("notify.py" in x for x in c)] == []

  @pytest.mark.parametrize("action", ["later", "archive", "unarchive"])
  def test_actions_without_a_notice_send_none(...): ...  # recorder on notify_waitlist_resurface stays []

  def test_a_locked_database_stops_the_batch_rolls_back_and_reports_the_rest(monkeypatch, db, root):
      real = actions.request_waitlist
      def gate(conn, fp):
          if fp == "b":
              conn.execute("UPDATE jobs SET title='half' WHERE fingerprint='b'")
              raise sqlite3.OperationalError("database is locked")
          return real(conn, fp)
      monkeypatch.setattr(actions, "request_waitlist", gate)
      assert actions.request_bulk(db, "later", ["a", "b", "c"]) == BulkResult(changed=("a",), not_tried=("b", "c"))
      assert not db.in_transaction
      other = sqlite3.connect(root / "pipeline.db")
      assert other.execute("SELECT title, stage FROM jobs WHERE fingerprint='b'").fetchone() == ("Sr Ops", "scored")

  def test_another_error_rolls_back_sends_notices_for_jobs_already_changed_and_is_raised(monkeypatch, db):
      # pass on [a (Acme), b (Birch Lane)]; request_reject on b raises sqlite3.OperationalError("disk I/O error")
      # -> pytest.raises(sqlite3.OperationalError); sent == ["Acme"]; not db.in_transaction

  def test_one_event_logs_the_counts(db, root):
      actions.request_bulk(db, "later", ["a", "b"])        # a scored, b applied
      ev = [json.loads(l) for l in (root / "events.jsonl").read_text().splitlines() if '"bulk_action"' in l]
      assert len(ev) == 1 and {k: ev[0][k] for k in ("action", "changed", "already", "skipped", "not_tried")} == {
          "action": "later", "changed": 1, "already": 0, "skipped": 1, "not_tried": 0}
  ```
- [ ] Run them; expect `AttributeError: request_bulk`.
- [ ] Code (`src/findajob/actions.py`):
  - `BULK_CAP = 500`
  - `BULK_ACTIONS: tuple[str, ...] = ("later", "pass", "withdrew", "archive", "unarchive")`
  - `@dataclass(frozen=True) class BulkResult`, with fields `changed`, `already`, `skipped`, `not_tried`, each `tuple[str, ...] = ()`. Docstring: `changed` are gate `done`; `already` are gate `already`; `skipped` are every other outcome (`not_found`, `wrong_stage`, `prep_running`, `lost_race`, …); `not_tried` are the jobs not attempted because the database was locked.
  - `_BULK_GATES: dict[str, Callable[[sqlite3.Connection, str, str | None], ActionResult]]`. Each entry is a lambda that looks the gate up by module global at call time (so tests can monkeypatch it): later → `request_waitlist(db, fp)`; pass → `request_reject(db, fp, reason, notify=False)`; withdrew → `request_withdraw(db, fp, notify=False)`; archive → `request_archive(db, fp)`; unarchive → `request_unarchive(db, fp)`.
  - `def request_bulk(db: sqlite3.Connection, action: str, fingerprints: Sequence[str], *, reason: str | None = None) -> BulkResult`. Checks run in this order:
    1. unknown action → `ValueError`;
    2. `fingerprints` is a `str` or `bytes` → `TypeError`;
    3. `pass` with a blank reason → `ValueError`;
    4. dedupe, keeping order; more than `BULK_CAP` → `ValueError`;
    5. `db.in_transaction` → `RuntimeError`.

    Then it loops one gate call per fingerprint. On any exception it rolls back if `db.in_transaction`. A locked `OperationalError` (`_locked(exc)`) records `not_tried = fps[i:]` and breaks; anything else is re-raised. A `finally` calls `_bulk_notices(db, changed)` for pass and withdrew. Then it logs one `log_event("bulk_action", action=…, changed=len, already=len, skipped=len, not_tried=len)`, wrapped in try/except like `request_archive_sweep`.
  - `def _bulk_notices(db, changed: Sequence[str]) -> None`: one `SELECT fingerprint, company FROM jobs WHERE fingerprint IN (…)`, then unique non-blank companies in `changed` order, then `notify_waitlist_resurface(db, company)` for each. Each call is in try/except that logs `bulk_notice_failed` (company only). The whole body is guarded so a notice problem never hides committed writes.
  - Docstring states: no stage logic; every write is the gate's; per-job commits (a gate commits its own job); the locked rule (D3); the notice rule (D6).
- [ ] Docs, `docs/architecture/board-lifecycle.md`:
  - Under Gate functions, add a paragraph "**Bulk actions (#1463).**" covering `request_bulk`, the gate map, the four outcome lists, the cap, dedupe, the locked rule and the once-per-company notice through `notify=False`.
  - In the Archive section, say bulk Archive and Bring back on All jobs are user paths to `request_archive` and `request_unarchive`, and that Archive has no prep check (D7).
  - In the line-25 and line-39 notice mentions, add nothing (unchanged behaviour).

**Verification:**
- `PYTHONPATH=$PWD/src uv run pytest tests/test_actions_bulk.py tests/test_actions_gates_transitions.py tests/test_actions_archive.py -q`: all pass.
- ruff and mypy: clean.

**Commit:**
```
Add request_bulk: one batch over the existing job gates (#1463)

Loops request_waitlist, request_reject, request_withdraw, request_archive
or request_unarchive once per job and sorts the outcomes into changed,
already, skipped and not tried. It holds no stage logic. A locked
database rolls back the half-written job and stops. Pass and Withdrew
send one waitlist notice per company after the batch.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

---

## Task 3: `view_fingerprints`, the view's jobs without paging

**Files:**
- Modify: `src/findajob/web/all_jobs.py` (next to `list_query`)
- Modify: `tests/test_all_jobs.py` (reuse `base`, `seeded`, `_conn`, `seed_job`)

**Steps:**
- [ ] Write the failing tests:
  ```python
  def _paged(conn, state, kept):
      out, offset = [], 0
      while True:
          rows, more = all_jobs.list_query(conn, state, kept, offset)
          out += [r["fingerprint"] for r in rows]
          if not more: return out
          offset += all_jobs.PAGE_SIZE

  @pytest.mark.parametrize("view", sorted(all_jobs.VIEW_IDS))
  @pytest.mark.parametrize("sort", sorted(all_jobs.SORTS))
  def test_view_fingerprints_equal_the_pages_in_every_view_and_sort(seeded, base, view, sort):
      conn = _conn(base); kept = new_matches.kept_briefing_fingerprints(conn)
      state = all_jobs.ListState(view=view, sort=sort)
      assert all_jobs.view_fingerprints(conn, state, kept, limit=1000) == _paged(conn, state, kept)

  def test_view_fingerprints_cross_pages_and_stop_at_the_limit(base):
      # 120 scored jobs, relevance_score=3 (weak), distinct created_at
      state = all_jobs.ListState(view="weak", sort="company")
      assert all_jobs.view_fingerprints(conn, state, kept, limit=1000) == _paged(conn, state, kept)   # 120
      assert len(all_jobs.view_fingerprints(conn, state, kept, limit=101)) == 101

  def test_view_fingerprints_respect_the_search_and_filters(base): ...
      # q="porter" keeps only matching titles; people=True keeps only rows with known_contacts

  def test_only_keeps_the_given_jobs_the_view_holds_in_view_order(base):
      # a, b scored weak; x applied; z archived weak
      got = all_jobs.view_fingerprints(conn, ListState(view="weak"), kept, limit=500, only=["x", "z", "b", "a", "nope"])
      assert got == [fp for fp in all_jobs.view_fingerprints(conn, ListState(view="weak"), kept, limit=500) if fp in {"a", "b"}]
      assert all_jobs.view_fingerprints(conn, ListState(view="archived"), kept, limit=500, only=["z", "a"]) == ["z"]
      assert all_jobs.view_fingerprints(conn, ListState(view="weak"), kept, limit=500, only=[]) == []
  ```
- [ ] Code: `def view_fingerprints(db: sqlite3.Connection, state: ListState, kept: frozenset[str], *, limit: int, only: Sequence[str] | None = None) -> list[str]`.
  - Query: `SELECT jobs.fingerprint, {APPLIED_AT_SQL} AS applied_at FROM jobs WHERE ({view_sql}){extra_sql}[ AND jobs.fingerprint IN (?, …)] ORDER BY {SORTS[state.effective_sort].order_by} LIMIT ?`.
  - The `applied_at` alias is required: the `applied` sort orders by it.
  - `only=[]` returns `[]` with no query.
  - The docstring says it is the select-all and intersection source for `POST /jobs/bulk`, and that the caller passes `limit=BULK_CAP + 1` to detect an over-cap view.

**Verification:**
- `PYTHONPATH=$PWD/src uv run pytest tests/test_all_jobs.py tests/test_all_jobs_state.py -q`: all pass.
- ruff and mypy: clean.

**Commit:**
```
All jobs: read a view's whole job list for a bulk action (#1463)

view_fingerprints runs the view's own condition, search, filters and
sort with no paging, up to a limit, optionally limited to given jobs. A
test pins it equal to the paged list in every view and sort.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

---

## Task 4: `findajob.web.all_jobs_bulk`: words, rules, result parameters

**Files:**
- Create: `src/findajob/web/all_jobs_bulk.py`. It is pure: `sqlite3` only for reading titles; it imports `actions.BULK_CAP`, `return_to.parse_fingerprint`, `job_story.display_title` and `job_actions.BRING_BACK_FROM_ARCHIVE`.
- Create: `tests/test_all_jobs_bulk.py`

**Steps:**
- [ ] Write the failing tests. Pin the words as literals, not constants, so a rewording fails:
  ```python
  @pytest.mark.parametrize(("pair", "one", "many"), [
      (B.RESULT["pass"], "Passed on 1 job.", "Passed on 3 jobs."),
      (B.RESULT["later"], "Moved 1 job to Later.", "Moved 3 jobs to Later."),
      (B.RESULT["archive"], "Archived 1 job.", "Archived 3 jobs."),
      (B.RESULT["withdrew"], "Marked 1 job as withdrawn.", "Marked 3 jobs as withdrawn."),
      (B.RESULT["unarchive"], "Brought back 1 job.", "Brought back 3 jobs."),
      (B.ALREADY, "1 was already there.", "3 were already there."),
      (B.BUSY, "1 not changed because findajob is busy right now. Try again in a minute.",
       "3 not changed because findajob is busy right now. Try again in a minute.")])
  def test_count_words_has_a_singular_and_a_plural(pair, one, many):
      assert B.count_words(1, *pair) == one and B.count_words(3, *pair) == many

  def test_no_count_reads_1_jobs():
      for pair in [*B.RESULT.values(), B.BUSY, B.ALREADY]:
          for n in range(0, 13): assert "1 jobs" not in B.count_words(n, *pair) or n != 1

  def test_the_view_table_is_the_spec_table_for_all_sixteen_views():
      assert B.VIEW_ACTIONS == {**dict.fromkeys(("all","new","ready","check","fair","weak"), ("later","pass","archive")),
          **dict.fromkeys(("later","backup"), ("pass","archive")),
          **dict.fromkeys(("applied","interviewing","offer"), ("withdrew","archive")),
          **dict.fromkeys(("you-passed","they-passed","withdrew"), ("archive",)),
          "archived": ("unarchive",), "researching": ()}
      assert set(B.VIEW_ACTIONS) == set(all_jobs.VIEW_IDS)

  def test_labels_and_confirms():
      assert B.LABELS == {"later": "Later", "pass": "Pass ▾", "withdrew": "I withdrew", "archive": "Archive", "unarchive": "Bring back"}
      assert B.CONFIRM == {"pass": 'Pass on {n} jobs as "{reason}"? findajob learns from each one.',
          "later": "Move {n} jobs to Later?", "archive": "Archive {n} jobs? You can bring them back from Archived.",
          "withdrew": "Mark {n} jobs as withdrawn?", "unarchive": "Bring back {n} jobs to your lists?"}
      assert (B.YES, B.CANCEL, B.CLEAR, B.SELECT_SHOWN) == ("Yes, do it", "Cancel", "Clear", "Select all shown")
      assert B.select_all_in_view(60) == "Select all 60 in this view"

  @pytest.mark.parametrize(("action", "n", "needed"), [("later",10,False),("later",11,True),("pass",1,False),("pass",2,True),("archive",11,True),("unarchive",11,True)])
  def test_the_confirm_rule(action, n, needed): assert B.needs_confirm(action, n) is needed

  def test_result_pairs_and_parse_round_trip():
      pairs = B.result_pairs("later", changed=2, already=1, skipped=["b","c","d","e","f","g","h"], busy=0)
      assert pairs == [("bulk","later"),("bulk_n","2"),("bulk_already","1"),("bulk_skipped","7"),("bulk_skip","b,c,d,e,f")]
      assert B.parse_result(dict(pairs)).pairs() == pairs
      assert B.result_pairs("over") == [("bulk","over")]

  @pytest.mark.parametrize("params", [{"bulk":"evil","bulk_n":"1"}, {"bulk":"later"}, {"bulk":"later","bulk_n":"501"},
      {"bulk":"later","bulk_n":"-1"}, {"bulk":"later","bulk_n":"1","bulk_skipped":"abc"}])
  def test_a_crafted_result_shows_nothing(params): assert B.parse_result(params) is None

  def test_a_malformed_skip_name_is_dropped_and_names_never_exceed_the_count():
      o = B.parse_result({"bulk":"later","bulk_n":"0","bulk_skipped":"1","bulk_skip":"<x>,a,b"})
      assert o.named == ("a",)

  def test_the_line(db):   # titles "Role A".."Role G" seeded for fingerprints a..g; g synthetic "[SPEC] Role G"
      line = lambda **kw: B.bulk_line(db, B.parse_result(dict(B.result_pairs(**kw))))
      assert line(code="pass", changed=1, skipped=[], busy=0) == "Passed on 1 job."
      assert line(code="later", changed=0, skipped=[], busy=0) == "No jobs changed."
      assert line(code="later", changed=2, skipped=["a"], busy=0) == (
          "Moved 2 jobs to Later. 1 skipped because it changed or findajob is working on it: Role A.")
      assert line(code="archive", changed=0, skipped=["a","b"], busy=0) == (
          "No jobs changed. 2 skipped because they changed or findajob is working on them: Role A, Role B.")
      assert line(code="archive", changed=3, skipped=list("abcdefg"), busy=0) == (
          "Archived 3 jobs. 7 skipped because they changed or findajob is working on them: "
          "Role A, Role B, Role C, Role D, Role E… and 2 more.")
      assert line(code="over") == "You can change up to 500 jobs at once. Narrow the view and try again."
      assert line(code="later", changed=2, already=1, skipped=[], busy=0) == "Moved 2 jobs to Later. 1 was already there."
      assert line(code="later", changed=0, already=3, skipped=[], busy=0) == "No jobs changed. 3 were already there."
      assert line(code="later", changed=1, already=0, skipped=[], busy=2) == (
          "Moved 1 job to Later. 2 not changed because findajob is busy right now. Try again in a minute.")
      assert line(code="later", changed=1, already=0, skipped=[], busy=1).endswith(
          "1 not changed because findajob is busy right now. Try again in a minute.")
  ```
- [ ] Code (`src/findajob/web/all_jobs_bulk.py`). The module docstring explains D1, D2, D4, D8 and D10 in two short paragraphs.
  - `CONFIRM_OVER = 10`, `CONFIRM_PASS = 2`
  - `LABELS`, `CONFIRM` (with `{n}` and `{reason}` placeholders)
  - `YES`, `CANCEL`, `CLEAR`, `SELECT_SHOWN = "Select all shown"`, `SELECT_WORD = "Select"`, `SELECTED = "selected"` (rendered as `<span data-bulk-count>0</span> selected`)
  - `RESULT: dict[str, tuple[str, str]]` (one, many), `NO_CHANGE = "No jobs changed."`, `OVER_CAP = "You can change up to 500 jobs at once. Narrow the view and try again."`
  - `SKIPPED_ONE = "1 skipped because it changed or findajob is working on it: {title}."` and `SKIPPED_MANY = "{n} skipped because they changed or findajob is working on them: {titles}"`, where `{titles}` is joined with `", "` and then `"… and {more} more."` or `"."`
  - `BUSY: tuple[str, str]` = (`"1 not changed because findajob is busy right now. Try again in a minute."`, `"{n} not changed because findajob is busy right now. Try again in a minute."`) (approved 2026-12-14)
  - `ALREADY: tuple[str, str]` = (`"1 was already there."`, `"{n} were already there."`) (approved 2026-12-14). Line order: changed sentence (or `No jobs changed.`), already tail, skipped sentence, busy tail, joined by one space.
  - `VIEW_ACTIONS: dict[str, tuple[str, ...]]`
  - `def count_words(n: int, one: str, many: str) -> str`: the one helper, `(one if n == 1 else many).format(n=n)`
  - `def select_all_in_view(n: int) -> str`
  - `def needs_confirm(action: str, n: int) -> bool`
  - `MAX_NAMED = 5`; `RESULT_CODES = frozenset({*actions.BULK_ACTIONS, "over"})`
  - `@dataclass(frozen=True) class BulkOutcome`, with `code`, `changed`, `skipped`, `named`, `busy` and `def pairs(self) -> list[tuple[str, str]]`
  - `def result_pairs(code: str, *, changed: int = 0, already: int = 0, skipped: Sequence[str] = (), busy: int = 0) -> list[tuple[str, str]]`
  - `def parse_result(params: Mapping[str, str]) -> BulkOutcome | None`:
    - `bulk` must be in `RESULT_CODES`;
    - for every code but `over`, `bulk_n` is required;
    - each number matches `^[0-9]{1,3}\Z` and is at most `BULK_CAP`;
    - `bulk_skip` is split on `,`, each name goes through `parse_fingerprint`, and at most `min(MAX_NAMED, skipped)` are kept;
    - anything malformed gives `None`.
  - `def bulk_line(db: sqlite3.Connection, outcome: BulkOutcome) -> str`: titles come from one `SELECT fingerprint, title, synthetic FROM jobs WHERE fingerprint IN (…)` through `job_story.display_title`, in `named` order. Rows that no longer exist go to "… and {n} more". If no title can be read, the sentence ends without the colon part (approved variant S4). No request text is echoed.

**Verification:**
- `PYTHONPATH=$PWD/src uv run pytest tests/test_all_jobs_bulk.py -q`: all pass.
- ruff and mypy: clean.

**Commit:**
```
All jobs bulk: words, the view table and the result line (#1463)

One module holds the approved words and one count helper with a
singular form, the actions each view offers, the confirm rule, and the
result parameters the list reads back. The line names at most five
skipped jobs by their own titles from the database.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

---

## Task 5: `POST /jobs/bulk`, the result line and the cold-load forward

**Files:**
- Modify: `src/findajob/web/routes/all_jobs.py` (new route `jobs_bulk`, the `jobs_list` context, the cold-load redirect, the module docstring's "one unsafe route" sentence)
- Modify: `src/findajob/web/templates/all_jobs/list.html`: render `{% if bulk_line %}<div class="job-notice" role="status">{{ bulk_line }}</div>{% endif %}` next to the existing `result_line`
- Modify: `tests/test_web_htmx_guard.py`: add `("POST", "/jobs/bulk"),` under the view-prefs entry, with the comment `# All jobs bulk bar (#1463): a plain <form method="post">`
- Modify: `tests/test_web_cross_site.py`:
  - rename `test_the_job_list_has_exactly_one_unsafe_route` to `test_the_job_list_has_exactly_two_unsafe_routes`, expecting `{("POST", "/jobs/view-prefs"), ("POST", "/jobs/bulk")}`, and update its docstring;
  - add `test_the_bulk_post_rejects_cross_site`.
- Create: `tests/test_web_all_jobs_bulk.py`. Reuse `make_base`, `client_for` and `seed_job` from `tests/job_page_seed.py`, and `assert_plain` and `visible_text` from `tests/plain_copy.py`. Autouse fixtures:
  - the `_default_reasons` path patch, as in `tests/test_web_all_jobs.py`;
  - `monkeypatch.setattr(actions.subprocess, "Popen", fake)`;
  - `monkeypatch.setattr(actions, "BASE", str(base))`.

  A helper `_post(client, **fields)` posts with `follow_redirects=False`. A `spy(monkeypatch)` wraps all five gates and records the fingerprints that reach them.
- Modify: `docs/architecture/web-frontend.md`: the "The list reads only. Its one unsafe route…" sentence, plus a new **Bulk actions** bullet (route, fields, validation, result params, cold-load). Also the routes line in `docs/architecture/file-map.md` and a new line for `all_jobs_bulk.py`.

**Steps:**
- [ ] Write the failing tests in `tests/test_web_all_jobs_bulk.py`:
  ```python
  def test_a_mixed_batch_applies_the_rest_and_names_the_refused_job(base, client):
      seed_job(base, fingerprint="a", title="Role A"); seed_job(base, fingerprint="b", title="Role B", stage="applied")
      seed_job(base, fingerprint="c", title="Role C")
      r = _post(client, view="all", do="later", fp=["a", "b", "c"])
      assert r.status_code == 303
      assert r.headers["location"] == "/jobs/?view=all&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b"
      page = client.get(r.headers["location"]); assert_plain(page.text)
      assert "Moved 2 jobs to Later. 1 skipped because it changed or findajob is working on it: Role B." in visible_text(page.text)

  def test_select_all_reaches_past_the_first_page(base, client):   # 60 weak jobs
      r = _post(client, view="weak", all="1", do="archive", confirmed="1")
      assert r.headers["location"] == "/jobs/?view=weak&bulk=archive&bulk_n=60"
      assert _count(base, "archived_at IS NOT NULL") == 60

  def test_select_all_over_the_cap_changes_nothing(base, client, monkeypatch):   # 501 weak jobs via executemany
      calls = spy(monkeypatch)
      r = _post(client, view="weak", all="1", do="archive", confirmed="1")
      assert r.headers["location"] == "/jobs/?view=weak&bulk=over" and calls == []
      assert "You can change up to 500 jobs at once. Narrow the view and try again." in visible_text(client.get(r.headers["location"]).text)

  def test_more_than_500_ticked_or_1200_fields_is_over_the_cap_not_a_400(client, monkeypatch):
      calls = spy(monkeypatch)
      for n in (501, 1200):
          r = _post(client, view="all", do="archive", confirmed="1", fp=[f"f{i}" for i in range(n)])
          assert (r.status_code, r.headers["location"]) == (303, "/jobs/?view=all&bulk=over")
      assert calls == []

  def test_a_crafted_list_never_reaches_a_gate_outside_the_view(base, client, monkeypatch):
      # a, b weak scored; x applied; z archived (weak); d deleted-never-existed
      calls = spy(monkeypatch)
      r = _post(client, view="weak", do="archive", fp=["a", "a", "x", "z", "nope", "../x", "q" * 65, "b"])
      assert sorted(calls) == ["a", "b"]
      loc = r.headers["location"]; assert "bulk_n=2" in loc and "bulk_skipped=2" in loc   # x, z named (D2); nope and malformed dropped

  @pytest.mark.parametrize("fields", [
      {"view": "later", "do": "later"}, {"view": "researching", "do": "archive"},
      {"view": "archived", "do": "archive"}, {"view": "applied", "reason": "Not relevant"},
      {"view": "bogus", "do": "archive", "all": "1"}, {"view": "all"}, {"view": "all", "do": "later", "reason": "Other"},
      {"view": "all", "do": "pass"}, {"view": "all", "reason": "Not a real reason"}, {"view": "all", "reason": ""},
      {"view": "weak", "all": "1", "do": "archive"}])          # 60 weak jobs: needs a confirm, none sent
  def test_requests_the_page_cannot_send_are_refused_with_no_write(base, client, monkeypatch, fields):
      calls = spy(monkeypatch); assert _post(client, fp=["a"], **fields).status_code == 400 and calls == []

  def test_a_pass_of_two_needs_a_confirm_and_one_does_not(base, client): ...
      # reason="Not relevant", fp=[a]: 303 bulk=pass&bulk_n=1; fp=[a,b] without confirmed: 400; with confirmed="1": bulk_n=2

  def test_the_pass_reason_must_be_one_of_the_users_current_chips(base, client, tmp_path): ...
      # write config/reject_reasons.yaml with a renamed list; the old default "Geography" -> 400; a listed one -> 303

  def test_the_list_keeps_its_view_search_filters_and_sort(base, client):
      r = _post(client, view="weak", q="porter", sort="company", match="weak", show="pay", rows="compact", do="later", fp=["a"])
      assert r.headers["location"].startswith("/jobs/?view=weak&q=porter&sort=company&match=weak&show=pay&rows=compact&bulk=later")

  def test_the_result_survives_the_cold_load_redirect(base, client):
      # all_jobs.save_display(conn, "all", ("pay",), "")
      r = client.get("/jobs/?view=all&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b", follow_redirects=False)
      assert r.headers["location"] == "/jobs/?view=all&show=pay&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b"

  def test_a_crafted_result_echoes_nothing(client):
      html = client.get("/jobs/?view=all&show=&bulk=later&bulk_n=1&bulk_skipped=1&bulk_skip=%3Cscript%3E").text
      assert "<script>" not in html and "Moved 1 job to Later." in visible_text(html)   # name dropped, count kept

  def test_a_locked_batch_reports_the_jobs_it_did_not_try(base, client, monkeypatch):
      monkeypatch.setattr(actions, "request_bulk", lambda db, action, fps, reason=None: BulkResult(changed=("a",), not_tried=("b", "c")))
      assert _post(client, view="all", do="later", fp=["a", "b", "c"]).headers["location"].endswith("&bulk=later&bulk_n=1&bulk_busy=2")

  def test_post_jobs_bulk_is_not_captured_by_a_job_route(base, client):
      seed_job(base, fingerprint="bulk"); assert _post(client, view="all", do="later", fp=["bulk"]).status_code == 303
  ```
  In `tests/test_web_cross_site.py`, `test_the_bulk_post_rejects_cross_site` seeds a scored and a waitlisted job at one company, snapshots `jobs`, `audit_log` and `feedback_log`, and posts `view=all, all=1, reason="Not relevant", confirmed="1"` with `{"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}` under `patch("subprocess.Popen")`. It asserts 403, "cross-site" in the text, no `location`, an unchanged snapshot and `popen.assert_not_called()`.
- [ ] Code (`routes/all_jobs.py`):
  - `_BULK_MAX_FIELDS = MAX_OFFSET + PAGE_SIZE + 100`, which is 5150, with a comment: Show more can load 5,050 rows.
  - `_DO_CODES = frozenset({"later", "withdrew", "archive", "unarchive"})`. Pass arrives only as a `reason=` submit button.
  - `@router.post("/jobs/bulk") async def jobs_bulk(request, db=Depends(get_db)) -> Response`:
    1. `form = await request.form(max_fields=_BULK_MAX_FIELDS)`; string items only.
    2. Raw `view` not in `all_jobs.VIEW_IDS` → 400 "unknown view".
    3. `state = ListState.parse(_collapse(items))`.
    4. `do`/`reason`: exactly one is present → action; else 400.
    5. Action not in `all_jobs_bulk.VIEW_ACTIONS[state.view]` → 400.
    6. Pass: `reason in job_actions.pass_reason_chips(_reasons())`, else 400.
    7. `pairs = await run_in_threadpool(_run_bulk, db, state, action, reason, form.getlist("fp"), form.get("all") == "1", form.get("confirmed") == "1")`.
    8. `_run_bulk` raises `_NeedsConfirm` (a tiny exception) → 400.
    9. `return RedirectResponse(f"{state.url()}&{urlencode(pairs)}", status_code=303)`.
  - `_run_bulk(...) -> list[tuple[str, str]]`:
    1. `kept = kept_briefing_fingerprints(db)`.
    2. **Select-all:** `targets = view_fingerprints(db, state, kept, limit=BULK_CAP + 1)`; more than the cap → `result_pairs("over")`.
    3. **Ticks:** keep well-formed fingerprints (`parse_fingerprint`), deduped in form order; more than the cap → `over`. Then `targets = view_fingerprints(…, limit=BULK_CAP, only=fps)`. `gone` is the ticked ones not held whose row exists (one `SELECT fingerprint FROM jobs WHERE fingerprint IN …`).
    4. `needs_confirm(action, len(targets)) and not confirmed` → raise `_NeedsConfirm`.
    5. `result = actions.request_bulk(db, action, targets, reason=reason) if targets else actions.BulkResult()`.
    6. Return `result_pairs(action, changed=len(result.changed), already=len(result.already), skipped=[*result.skipped, *gone], busy=len(result.not_tried))`.
  - `jobs_list`: the cold-load redirect appends `*(o.pairs() if (o := all_jobs_bulk.parse_result(params)) else [])` after `result_pairs(...)`. The context gains `"bulk_line": all_jobs_bulk.bulk_line(db, o) if o else None`.
  - Update the module docstring and the `jobs_view_prefs` neighbourhood comment: two unsafe routes.

**Verification:**
- `PYTHONPATH=$PWD/src uv run pytest tests/test_web_all_jobs_bulk.py tests/test_web_htmx_guard.py tests/test_web_cross_site.py tests/test_web_all_jobs.py tests/test_web_all_jobs_prefs.py tests/test_web_archive.py -q`: all pass.
- ruff and mypy: clean.

**Commit:**
```
All jobs: POST /jobs/bulk applies one action to many jobs (#1463)

A plain form post. It refuses an unknown view, an action the view does
not offer and a reason that is not one of the user's. It resolves
"Select all" from the view's own state and keeps ticked jobs only when
the view holds them. Then it runs request_bulk and answers 303 to the
same list with fixed, validated result parameters, which survive the
cold-load redirect. Classified in PLAIN_FORM_ROUTES, with a cross-site
test.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

---

## Task 6: Tick boxes, the bar, Select all, the confirm and the JS

**Files:**
- Modify: `src/findajob/web/templates/all_jobs/list.html`, `_row.html` and `_rows.html` (header comments list the new context keys)
- Modify: `src/findajob/web/routes/all_jobs.py` (the `jobs_list` and `jobs_rows` contexts)
- Modify: `src/findajob/web/static/all_jobs.js`, `src/findajob/web/static/ui.css` (a few `.jbulk`, `.jtick` rules next to `.jrow`)
- Modify: `tests/test_web_all_jobs_bulk.py` (template tests), `tests/test_web_all_jobs.py` (one JS pin test)
- Modify: `docs/architecture/web-frontend.md` (Bulk actions bullet: markup and JS), `docs/architecture/file-map.md` (templates and `all_jobs.js` lines)

**Steps:**
- [ ] Write the failing tests:
  ```python
  @pytest.mark.parametrize("view", sorted(all_jobs.VIEW_IDS))
  def test_each_view_offers_exactly_its_actions(base, client, view):
      # seed one job per view (reuse the _seed_each_view shape from tests/test_web_all_jobs.py, copied locally)
      tags = _tags(client.get(f"/jobs/?view={view}&show=").text)
      dos = sorted(a["value"] for t, a in tags if t == "button" and a.get("name") == "do")
      has_pass = any(t == "button" and a.get("name") == "reason" for t, a in tags)
      offered = all_jobs_bulk.VIEW_ACTIONS[view]
      assert dos == sorted(x for x in offered if x != "pass") and has_pass == ("pass" in offered)

  def test_researching_shows_no_tick_boxes_and_no_bar(base, client):
      html = client.get("/jobs/?view=researching&show=").text
      assert 'id="bulk-form"' not in html and 'name="fp"' not in html

  def test_every_row_has_a_box_for_the_bulk_form_named_for_screen_readers(base, client):
      seed_job(base, fingerprint="a", title="Role A")
      tags = _tags(client.get("/jobs/?view=all&show=").text)
      box = next(a for t, a in tags if t == "input" and a.get("name") == "fp")
      assert (box["type"], box["value"], box["form"]) == ("checkbox", "a", "bulk-form")
      assert box["aria-labelledby"] == "bulk-select-word jt-a"
      assert any(t == "a" and a.get("id") == "jt-a" for t, a in tags)
      assert any(t == "span" and a.get("id") == "bulk-select-word" for t, a in tags)   # text "Select"

  def test_show_more_rows_carry_the_same_box(base, client):   # 51 weak jobs
      frag = client.get("/jobs/rows?view=weak&show=&offset=50", headers=HX).text
      box = next(a for t, a in _tags(frag) if t == "input" and a.get("name") == "fp")
      assert box["form"] == "bulk-form" and box["aria-labelledby"].startswith("bulk-select-word jt-")

  def test_the_bulk_form_is_not_nested_and_does_not_hold_the_list(base, client):
      # archived view with one archived job: its Bring back <form> and the bulk form both present, no <form> inside another
      html = client.get("/jobs/?view=archived&show=").text
      assert _max_form_depth(html) == 1
      form = html[html.index('id="bulk-form"'): html.index("</form>", html.index('id="bulk-form"'))]
      assert 'class="jlist"' not in form

  def test_the_form_carries_the_list_state_and_the_confirm_rule(base, client):
      html = client.get("/jobs/?view=weak&q=porter&sort=company&show=pay").text
      # hidden inputs inside bulk-form == [("view","weak"),("q","porter"),("sort","company"),("show","pay"),("confirmed","")]
      # bulk-form attrs: method="post" action="/jobs/bulk" data-confirm-over="10" data-confirm-pass="2" data-view-total="<count>"

  def test_select_all_in_this_view_shows_only_when_more_rows_exist(base, client):
      # 60 weak: visible text has "Select all shown" and "Select all 60 in this view"; an <input name="all" value="1" form="bulk-form">
      # 50 weak: "Select all shown" yes, "in this view" no

  def test_each_action_button_carries_its_approved_confirm_sentence(base, client):
      # view=all: button do=later data-confirm == "Move {n} jobs to Later?"; do=archive "Archive {n} jobs? You can bring them back from Archived."
      # each reason chip: data-confirm == 'Pass on {n} jobs as "{reason}"? findajob learns from each one.'
      # the <dialog id="bulk-confirm"> holds "Yes, do it" and "Cancel" and sits after class="jlist"

  def test_the_bar_says_how_many_are_selected_and_offers_clear(base, client):
      # visible text contains "0 selected" and "Clear"; Pass summary reads "Pass ▾"; I withdrew on view=applied; Bring back on view=archived
  ```
  In `tests/test_web_all_jobs.py`, add `test_all_jobs_js_runs_the_bulk_bar_without_words_or_history`:
  ```python
      js = _ALL_JOBS_JS.read_text()
      for needle in ("bulk-form", "event.submitter", "requestSubmit", "showModal", "htmx:afterSwap", "pageshow",
                     "data-confirm", "confirmOver", "confirmPass", "textContent", ":checked", "indeterminate"):
          assert needle in js, needle
      for sentence in ("Move ", "Archive ", "Pass on", "withdrawn", "selected", "Yes, do it"):
          assert sentence not in js, sentence
      assert "innerHTML" not in js and "pushState" not in js and "history." not in js
  ```
  The existing `test_all_jobs_js_says_copied_or_failed_…` pins stay as they are.
- [ ] Code:
  - **Context (both routes):** `bulk_actions = all_jobs_bulk.VIEW_ACTIONS[state.view]`. `jobs_list` also gets:
    - `bulk_labels`, `bulk_confirm` and `bulk_reasons = job_actions.pass_reason_chips(_reasons())`;
    - `view_total = counts[state.view]`;
    - `select_all_label = all_jobs_bulk.select_all_in_view(view_total) if more_url else ""`;
    - the confirm constants.
  - **`_row.html`:** when `bulk_actions` is set, a first child `<input class="jtick" type="checkbox" name="fp" value="{{ r.fp }}" form="bulk-form" aria-labelledby="bulk-select-word jt-{{ r.fp }}">`, and `id="jt-{{ r.fp }}"` on the title link. The `<li class="jrow…">` class string is unchanged: tests count `class="jrow"`.
  - **`list.html`, between `.jactive` and the list, only when `bulk_actions`:** `<form id="bulk-form" class="jbulk" method="post" action="/jobs/bulk" data-confirm-over="10" data-confirm-pass="2" data-view-total="{{ view_total }}">`. It contains:
    - hidden `state.pairs()` and `<input type="hidden" name="confirmed" value="">`;
    - `<span id="bulk-select-word" class="sr-only">Select</span>`;
    - a header with `<label><input type="checkbox" data-bulk-shown> Select all shown</label>`, plus, when `select_all_label`, `<label><input type="checkbox" name="all" value="1" data-bulk-all> {{ select_all_label }}</label>`;
    - the bar `<div data-bulk-bar>`, which holds:
      - `<span data-bulk-count>0</span> selected`;
      - one raw `<button class="btn sm" type="submit" name="do" value="{{ code }}" data-confirm="{{ bulk_confirm[code] }}">{{ bulk_labels[code] }}</button>` per non-pass action;
      - for pass, a `<details class="menu">` whose `<summary>` reads `Pass ▾`, with one `<button class="chip" type="submit" name="reason" value="{{ r }}" data-confirm="{{ bulk_confirm.pass }}">{{ r }}</button>` per reason;
      - `<button class="btn ghost sm" type="button" data-bulk-clear>Clear</button>`.

    Use no `button(...)` macro here: its plain branch hardcodes `type="button"`, and `form=` emits a `<form>`.
  - **After the list, before the sheet includes:** `<dialog class="sheet" id="bulk-confirm" aria-labelledby="bulk-confirm-text"><p id="bulk-confirm-text" data-bulk-question></p><div class="sheet-actions"><form method="dialog"><button class="btn sm" type="submit">Cancel</button></form><button class="btn primary sm" type="button" data-bulk-yes>Yes, do it</button></div></dialog>`. It must come after `class="jlist"`, because `_list_text` ends at the first `<dialog`.
  - **`all_jobs.js`:** a new IIFE section guarded by `var form = document.getElementById('bulk-form'); if (!form) …`.
    - Rows are `input[name="fp"][form="bulk-form"]`, always re-queried.
    - `count()` is `form.dataset.viewTotal` when `[data-bulk-all]` is checked, else the number of `:checked` rows.
    - `update()` sets `[data-bulk-count]` `textContent`, hides `[data-bulk-bar]` at 0, and sets the shown-box `checked` / `indeterminate`.
    - A document `change` listener handles three boxes:
      - a row box: unticking one clears all-mode;
      - the shown box: ticks or unticks the loaded rows, and unticking clears all-mode;
      - the all box: ticks the loaded rows.
    - `htmx:afterSwap` on `document`: in all-mode, tick the new rows, then `update()`.
    - Form `submit`:
      - the action is `'pass'` when `event.submitter.name === 'reason'`, else the submitter's value;
      - `needs = n > +form.dataset.confirmOver || (action === 'pass' && n >= +form.dataset.confirmPass)`;
      - if `needs` and `confirmed` is not `'1'`: `preventDefault()`; build the question from `submitter.dataset.confirm`, replacing `{n}` with `String(n)` and `{reason}` with `submitter.value` via `split`/`join`; set `textContent`; keep the submitter; `showModal()`;
      - otherwise `setTimeout(() => { form.inert = true; }, 0)`.
    - `[data-bulk-yes]` sets `confirmed.value = '1'`, closes the dialog and calls `form.requestSubmit(saved)`.
    - `pageshow` sets `form.inert = false`, clears `confirmed`, and runs `update()`.
    - `[data-bulk-clear]` unticks everything.
    - No words, no `innerHTML`, no history writes.

**Verification:**
- `PYTHONPATH=$PWD/src uv run pytest tests/test_web_all_jobs_bulk.py tests/test_web_all_jobs.py tests/test_web_all_jobs_copy.py tests/test_web_all_jobs_prefs.py tests/test_web_archive.py tests/test_web_vendored_assets.py -q`: all pass, with no existing assertion changed.
- ruff and mypy: clean.

**Commit:**
```
All jobs: tick boxes, Select all, the bulk bar and its confirm (#1463)

Rows on every view but Researching get a tick box tied to one bulk
form, so no form is nested, including rows Show more adds. Select all
in this view hands the choice to the server. The bar counts the
selection and asks before a large batch or a Pass of two or more. The
words are server-rendered; all_jobs.js only fills in numbers and never
writes the address bar.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

---

## Task 7: User docs, CHANGELOG and the spec's decisions

**Files:**
- Modify: `docs/usage.md` (§ All jobs, after the "Above the list…" paragraph)
- Modify: `CHANGELOG.md` (`## [Unreleased]`: add `### Added`)
- Modify: `docs/superpowers/specs/2026-12-14-1463-bulk-actions-all-jobs.md` (append "## Decisions made during implementation" with D1 to D10 from this plan, one line each)

**Steps:**
- [ ] Add to `docs/usage.md`, in plain words: tick jobs (or **Select all shown**, or **Select all {n} in this view** when the list has more than one page), then pick an action from the bar. Researching has no tick boxes.
  - Which actions each list offers, as a short table matching the Global Constraints.
  - findajob asks before more than 10 jobs, and before passing on 2 or more.
  - Up to 500 at a time.
  - A job that changed or that findajob is working on is skipped and named.
  - Passing on many jobs teaches findajob from each one.
  - Undo is per job, on its page.
- [ ] CHANGELOG `### Added`: "**All jobs can change many jobs at once.** Tick jobs, or every job in a list, then choose Later, Pass, I withdrew, Archive or Bring back. Up to 500 at a time; findajob asks first for a large batch, and a job that changed since the page loaded is skipped and named. (#1463)"
- [ ] Append the decisions to the spec.

**Verification:**
- `PYTHONPATH=$PWD/src uv run pytest tests/test_docs*.py -q`. Run it only if such files exist (`ls tests | grep -i docs`); the in-app `/docs/` viewer renders `docs/usage.md`.
- `uv run ruff check src/ scripts/ tests/`: clean.

**Commit:**
```
Docs: bulk actions on All jobs (#1463)

The usage guide, the changelog, and the spec's decisions made during
implementation.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

---

## Documentation Impact

- `docs/architecture/board-lifecycle.md` (Task 2):
  - a **Bulk actions (#1463)** paragraph under Gate functions: `request_bulk`, the gate map, the outcomes, the cap, the locked rule, the once-per-company notice via `notify=False`;
  - in § Archive, bulk Archive and Bring back as user paths, and Archive's lack of a prep check (D7).
- `docs/architecture/web-frontend.md` (Tasks 5 and 6):
  - "The list reads only. Its one unsafe route…" becomes two unsafe routes;
  - a **Bulk actions** bullet: form fields, validation and 400s, `max_fields`, select-all resolution, the result params and the cold-load forward, the markup (`form="bulk-form"`, no nesting, `aria-labelledby`), and the JS behaviour.
- `docs/architecture/file-map.md` (Tasks 5 and 6): new lines for `src/findajob/web/all_jobs_bulk.py`, `tests/test_actions_bulk.py`, `tests/test_all_jobs_bulk.py` and `tests/test_web_all_jobs_bulk.py`; updated lines for `routes/all_jobs.py` (POST /jobs/bulk), `web/all_jobs.py` (`view_fingerprints`), `templates/all_jobs/`, `static/all_jobs.js` and `actions.py` (`request_bulk`).
- `docs/usage.md` § All jobs (Task 7): how to tick, the actions per list, the confirm, the cap, skipped jobs.
- `CHANGELOG.md` `[Unreleased]` → `### Added` (Task 7). No migration, env var, config, cron or compose change, so no `migration-required` label.
- The spec (Task 7): append "Decisions made during implementation" (D1 to D10).
- In-code docstrings: `request_reject`, `request_withdraw`, `request_bulk`, `BulkResult`, `view_fingerprints`, the `all_jobs_bulk` module, and the `routes/all_jobs.py` module docstring ("one unsafe route" becomes two).
- `README.md`, `docs/getting-started/*.md`, `AGENTS.md`, `CLAUDE.local.md`: no change. The batch adds no new kind of transition and no new rule: it is another caller of the existing gates, which AGENTS.md § Web is the Write Surface already covers.

## Verification gate

1. All focused files pass in one run: `PYTHONPATH=$PWD/src uv run pytest tests/test_actions_bulk.py tests/test_actions_gates_transitions.py tests/test_actions_archive.py tests/test_all_jobs.py tests/test_all_jobs_state.py tests/test_all_jobs_bulk.py tests/test_web_all_jobs_bulk.py tests/test_web_all_jobs.py tests/test_web_all_jobs_copy.py tests/test_web_all_jobs_prefs.py tests/test_web_archive.py tests/test_web_htmx_guard.py tests/test_web_cross_site.py tests/test_job_actions.py tests/test_board_actions.py -q`
2. `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/` and `PYTHONPATH=$PWD/src uv run mypy src/findajob/`: clean.
3. The full suite runs in CI on the PR (or in a foreman-granted slot), never locally in a task.
4. Manual browser check against a throwaway base with fictional seed rows. There is no automated coverage of the counter, the confirm or Show-more ticking, because the repo has no JS runner.
   - (a) On All, tick 3 rows: "3 selected" appears. Later gives "Moved … to Later." and the list keeps its view and filters.
   - (b) On a view with 60 jobs, "Select all 60 in this view" makes the bar read "60 selected". Show more brings in rows already ticked. Archive opens the confirm with "Archive 60 jobs? You can bring them back from Archived." Cancel changes nothing; Yes, do it archives 60.
   - (c) Pass ▾ → a reason with 2 ticked opens 'Pass on 2 jobs as "…"? findajob learns from each one.'
   - (d) Researching has no boxes.
   - (e) On Archived, the per-row Bring back still works next to the bar.
   - (f) After submit the bar is inert; the browser Back button restores it.
   - (g) The address bar only ever holds `/jobs/?…`.
5. Every **NEEDS MAINTAINER APPROVAL** string is approved and pinned in `tests/test_all_jobs_bulk.py` before the PR leaves draft.

## Self-review checklist

- **Spec coverage:**
  - Intent and Goals (tick, select all, same gates, skipped named, result line, list keeps state, confirm) → Tasks 2, 3, 5, 6.
  - Anti-goals:
    - no second gate → Task 2 (gate-map test, no stage logic);
    - no crafted reach → Task 5 (crafted-list and unknown-view tests);
    - no notice flood → Task 2 (dedupe test).
  - Decision 1 (per-view actions) → Task 4 (table test) and Task 6 (each-view test).
  - Decision 2 (learning) → Task 2 (feedback_log parity).
  - Decision 3 (notices via a keyword) → Tasks 1 and 2.
  - Decision 5 (confirm) → Tasks 4, 5 and 6.
  - Decision 6 (cap) → Tasks 2, 4 and 5.
  - Decision 7 (strings, singular) → Task 4.
  - Words → Tasks 4 and 6.
  - "One route, plain form, cross-site" → Task 5.
  - "Result from fixed words and DB titles" → Tasks 4 and 5.
  - Left to the builder (no nested form, Show-more rows, locked DB) → Tasks 2 and 6.
- **Placeholder scan:** no `TBD` or `TODO`. The only open items are the NEEDS MAINTAINER APPROVAL strings and Q1 to Q4 below, which are tracked in the gate.
- **Contract consistency:**
  - action codes are identical in `actions.BULK_ACTIONS`, `all_jobs_bulk.VIEW_ACTIONS`, `_DO_CODES` (pass excluded), the template `value`s and the result `bulk` codes;
  - `BULK_CAP` is imported, never repeated;
  - the confirm thresholds come from one module and reach JS through data attributes;
  - the result params come from one encoder and one validator, used by the POST, the cold-load forward and the renderer;
  - `view_fingerprints` and `list_query` share `_BY_ID`, `_state_clauses` and `SORTS`.

## Strings that need maintainer approval, and open questions

**Maintainer rulings (2026-12-14):** S1–S4 below APPROVED as written; Q1 accepted with the `ALREADY` tail; Q2, Q3, Q4 accepted; the JS-off 400 accepted.

**Formerly NEEDS MAINTAINER APPROVAL (now approved):**
1. **Busy remainder** (D3), appended to the result line. Proposed: `{n} not changed because findajob is busy right now. Try again in a minute.` and singular `1 not changed because findajob is busy right now. Try again in a minute.` It reuses the approved archive-old wording "findajob is busy right now. Try again in a minute.". If declined, the fallback is to show the approved busy sentence alone after the changed count, which says less about which jobs.
2. **Bring back confirm.** Decision 5 needs a confirm for more than 10 jobs, and the spec has no Bring back sentence. Proposed: `Bring back {n} jobs to your lists?` The alternative is to exempt Bring back from the confirm, which needs a spec change.
3. **Skipped sentence with every title named and no "… and {n} more"** (2 to 5 jobs): `{n} skipped because they changed or findajob is working on them: {title}, {title}.` This is derived from the approved string; confirm the plain full stop.
4. **Skipped sentence when no title can be read** (rows deleted between the batch and the page): `{n} skipped because they changed or findajob is working on them.` and singular `1 skipped because it changed or findajob is working on it.` This is the approved sentence without its colon part.

**Open questions:**
- **Q1 `already`** (D1): counted as neither changed nor skipped, so "Moved 2 jobs to Later." can follow a 3-job selection where one was already in Later. Is that acceptable, or should those count as changed?
- **Q2 Ticked jobs that left the view** (D2): the plan names them as skipped. Under a stricter reading of "kept only when the view holds them" they would be dropped silently.
- **Q3 Archive on All of a job findajob is researching** (D7): the gate allows it, Later and Pass skip it. Keep this, or add a refusal to `request_archive` itself? That would be a gate change for single Archive too, so it is out of this plan.
- **Q4 The result line repeats on reload or Copy link** (D8); there is no database check possible. Acceptable?
- **No-JS users** cannot confirm, so a large batch or a Pass of 2+ answers 400 for them (D5). The redesigned pages already need JS for sheets; flagged only so it is a known choice.

---
