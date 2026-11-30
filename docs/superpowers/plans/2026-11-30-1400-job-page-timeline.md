# Plan — #1400 job page as the job's story (part of #1395, PR 2 of 9)

## Goal + scope

Add one page per job at `GET /jobs/{fingerprint}/`. It tells the job's story as steps: Found → Researched → Drafts written → Applied (or Outreach) → Interviewing → Offer or a closing step. Each document sits on the step that produced it.

- **Where the data comes from.**
  - The steps come from stored stage history (`audit_log` rows with `field_changed='stage'`). A job with no history still shows when it was found and its current step.
  - The page shows the documents, the interview prep pack (notes, study guide, flashcards, Listen), the notes with their earlier versions, and the details (Pay, People you know, Applied here before, Found on).
  - It shows every warning today's folder view shows, reworded plainly.
- **Jobs with no folder.** The page works for a job with no prep folder. The posting comes from `jobs.raw_jd_text` in the database. Nothing is fetched, and nothing on disk is read for such a job.
- **File actions.**
  - Read, Edit, Copy and Download, plus the study guide, flashcard and podcast generators, all reuse the existing `/materials/...` routes.
  - The page passes them the name `next=job`, and they come back here.
  - With no `next`, or any other value, those routes behave exactly as today.
- **No money.** The page shows no cost figure and never calls `cost_rollups`. An `assert_plain` test over every variant of the page pins its copy.

**Not in scope:**
- **Linking to the page.** Nothing links to it until the switch-over (#1406). #1406 also retires `templates/materials/folder.html` and its inline flashcard script.
- **Every state-changing action, which belongs to #1401.** This covers Continue, Pass/Reject, I applied / I sent it, Regenerate and Re-run interview prep. It also covers the refusal sentences ("findajob is already preparing 3 jobs…", budget used up, free limit) and the briefing gate's cost sentence.
- **Editing notes.** The page shows notes read-only (see Open questions).
- **Posted date.** #1135 owns it. This page says "Found", never "posted".
- **Dark mode** (#1408).

There are no migrations, and no new unsafe routes are needed.

**Design decisions this plan fixes:**

- **Route home.** The page lives in a new `src/findajob/web/routes/jobs.py`, included in `routes/__init__.py` with `dependencies=_guard`, like `ui.router`.
  - The existing `GET /jobs/{fingerprint}/jd` stays in `materials.py`. The two cannot collide, because `{fingerprint}` never matches a `/`.
  - `/jobs/{fp}` with no trailing slash matches no route, so Starlette's slash redirect sends it to `/jobs/{fp}/`. Task 5 tests this.
  - `get_db` is imported from `findajob.web.routes.materials`, as every other route module does.
- **The `next=job` contract.** A new module `src/findajob/web/return_to.py` holds the name and the URL it maps to. The server never redirects to a URL taken from the request.
- **Module layout.** Three plain modules, no FastAPI, each testable alone:
  - `return_to.py`: the name map.
  - `job_story.py`: stage labels, history replay, dates, header and detail wording.
  - `job_documents.py`: maps folder files to documents per step, and is the only place that lists the folder.
  - `routes/jobs.py` puts them together.
  - Import direction: `job_documents` imports `_classify_file` and `_HIDE_FROM_VIEW_RE` from `materials`. `materials` imports `return_to` at the top of the module and `job_documents` only inside `file_serve`, so there is no import cycle.
- **No link from an old page to the new one** is added in this PR, so no `hx-boost="false"` is needed now. Links from the new page:
  - The new layout sets no `hx-boost`.
  - The read view (Task 2) also uses `ui/base.html`, so "Back to the job" is new-to-new.
  - "Applied here before" links point at `/jobs/{fp}/`.
- **Test fixtures.** `tests/conftest.py` has no shared db, app or client fixture; it has only `init_test_db`, `seed_stored_keys` and autouse fixtures.
  - Every new test file uses the per-file pattern from `tests/test_web_ui_shell.py`:
    - `init_test_db(tmp_path / "pipeline.db")`, then `(tmp_path / "companies").mkdir()` and `mark_complete(tmp_path)`.
    - Then `create_app(companies_root=..., db_path=..., base_root=tmp_path)` and a `TestClient`.
    - Then `monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))`.
  - Task 5 adds `tests/job_page_seed.py`, a plain helper module like `tests/plain_copy.py`, for seeding rows. Tasks 6–8 reuse it.
- **Fixture data** is fictional. Examples: "Operations Coordinator" at "Lakeside Supply", Springfield, Hybrid; "Grant Writer" at "Northwind Analytics". Postings and notes avoid the words `assert_plain` rejects ("score", "prompt", "token", …), because user and employer text is part of the page that `assert_plain` reads.

## Tasks

### 1. `next=job` on the three generate routes
- **Files:**
  - create `src/findajob/web/return_to.py`
  - modify `src/findajob/web/routes/materials.py`: `generate_podcast_from_materials`, `_launch_study_artifact`, `generate_study_guide_from_materials`, `generate_flashcards_from_materials`
  - create `tests/test_materials_return_to_job.py`
- **Steps:**
  - [ ] Write the failing tests first (see Verification).
  - [ ] `return_to.py`: `JOB_PAGE = "job"`; `wants_job_page(next_name: str | None) -> bool` (true only for `"job"`); `job_page_url(fingerprint: str) -> str` returns `f"/jobs/{quote(fingerprint, safe='')}/"`. The docstring says `next` is a name, never a URL, and any other value means "no next" (the same rule as `settings_free_mode.NEXT_TARGETS`).
  - [ ] In `materials.py` add `_back(fingerprint, next_name, *, param="", code="", old_anchor="", job_anchor="") -> str`.
    - With no job `next`, it returns byte-for-byte today's strings: `/materials/{fp}?{param}={code}`, or `/materials/{fp}{old_anchor}` (for example `#podcasts`, `#study-materials`).
    - With `next=job`, it returns `job_page_url(fp)`, plus `?{param}={code}` when there is a code, plus `#{job_anchor}`.
    - Job anchors: podcast `#listen`; study guide and flashcards `#interview`.
  - [ ] Route every `RedirectResponse` in the podcast handler and in `_launch_study_artifact` through `_back`. That covers already_generating, spend_ceiling, free_mode_refused, missing_artifacts, `free_paused_<reason>`, podcasts_unavailable or generation_failed, and success.
    - Add `next: str = Form("")` to the three handlers.
    - Add a keyword `next_name: str = ""` to `_launch_study_artifact`.
    - Leave the 400, 404 and 409 `HTTPException`s unchanged.
  - [ ] No change to `regenerate`, `rerun-interview-prep`, `continue-prep` or `reject`; those go with #1401.
- **Verification:** `uv run pytest tests/test_materials_return_to_job.py tests/test_materials_study_artifacts.py tests/test_materials_podcast_route.py tests/test_web_htmx_guard.py -q`. All pass, and the old test files are unedited.
  - New tests, for each of `podcast/deep_dive`, `study-guide` and `flashcards` (generators patched as `test_materials_study_artifacts.py` patches them):
    - absent `next`: `Location` equals today's string exactly;
    - `next=job`: `Location == "/jobs/fp/#…"`;
    - `next=https://elsewhere.test/` and `next=/jobs/x/`: `Location` equals today's string, and `"elsewhere"` is not in it.
  - Error paths with `next=job`: `spend_ceiling` gives `/jobs/fp/?study_materials_error=spend_ceiling#interview`; `missing_artifacts` gives the podcast equivalent with `#listen`.
  - The HTMX-guard inventory is unchanged, because these routes are already in `PLAIN_FORM_ROUTES`.
- **Commit:** `feat(web): materials generate routes can return to the job page (#1400)`

### 2. Read view and plain save message for `next=job`
- **Files:**
  - modify `materials.py`: `file_serve`, `edit_save`
  - create `src/findajob/web/job_documents.py` (part 1)
  - create `templates/jobs/read.html` and `templates/jobs/_save_result.html`
  - modify `static/ui.css` (append a `/* --- job page --- */` section with `.doc-body` prose rules and `.doc-text { white-space: pre-wrap }`; tokens only)
  - extend `tests/test_materials_return_to_job.py`
- **Steps:**
  - [ ] `job_documents.py` part 1: `DOC_KINDS: dict[str, tuple[str, str, str]]` maps each `_GROUP_RULES` label to `(step, key, user label)`:

    | `_GROUP_RULES` label | step | key | user label |
    |---|---|---|---|
    | Job Description | researched | posting | "The posting" |
    | Briefing | researched | briefing | "Briefing" |
    | Briefing (speculative) | researched | briefing | "Briefing" |
    | Resume | drafts | resume | "Your resume" |
    | Resume Changes | drafts | resume_changes | "What changed in your resume" |
    | Cover Letter | drafts | cover | "Cover letter" |
    | Outreach | drafts | outreach | "Outreach notes" |
    | Recruiter Critique | drafts | critique | "Recruiter's critique" |
    | Review Checklist | drafts | checklist | "Before you send" |
    | Interview Prep | interviewing | interview_notes | "Interview notes" |
    | Study Guide | interviewing | study_guide | "Study guide" |
    | Flashcards | interviewing | flashcards | "Flashcards" |

    Also add `document_label(filename) -> str`, which falls back to `"Other files"` for the Other group.
  - [ ] `file_serve` gets `next: str = ""` as a query parameter.
    - `raw=1` still wins.
    - When `wants_job_page(next)` and the extension is `.md` or `.txt`, render `jobs/read.html` with: the label (`document_label`, imported inside the function), the job's display title and company (one `SELECT title, company, synthetic`), `back_url=job_page_url(fp)`, and either `body_html=render_markdown(text)` (`.md`) or `body_text` (`.txt`).
    - Binaries and an absent or unknown `next`: unchanged.
  - [ ] `read.html` extends `ui/base.html`:
    - `button("Back to the job", "ghost", href=back_url)`;
    - `<h1>{label}</h1>`;
    - the line `{title} at {company}`;
    - the body in `.card.pad.doc-body`, or `<pre class="doc-text">` for text.
  - [ ] `edit_save` gets `next: str = Form("")`. With `next=job` it renders `jobs/_save_result.html`:
    - success: `Saved.`
    - Word export failed: `Saved. The Word copy could not be updated, so save again to try once more.`
    - The partial has no filename, no "UTC", no "pandoc", and no Tailwind classes (use `.save-ok` / `.save-err` from ui.css).
    - Without `next`: unchanged (`tests/test_materials_edit.py` pins "Saved " and the filename).
- **Verification:** `uv run pytest tests/test_materials_return_to_job.py tests/test_materials_edit.py tests/test_materials_grouping.py -q`. New tests:
  - `GET /materials/fp/<resume>.md?next=job` returns 200, contains `/static/ui.css` and `href="/jobs/fp/"`, does not contain `cdn.tailwindcss`, and passes `assert_plain`.
  - A `.txt` outreach file with `next=job` renders inside the page.
  - Without `next`, and with `next=evil`: today's response (no `ui.css`; `.txt` returns `text/plain`).
  - `?raw=1&next=job` returns `text/plain`.
  - Save with `next=job` contains "Saved.", and contains neither the filename nor "UTC".
  - With `render_md_to_docx` patched to raise `CalledProcessError`: the response has the plain sentence and no "pandoc".
- **Commit:** `feat(web): plain read view and save message for files opened from the job page (#1400)`

### 3. Story builder: stage labels, history replay, dates, header and detail wording
- **Files:** create `src/findajob/web/job_story.py` and `tests/test_job_story.py`.
- **Contract, used by Tasks 5–8. Keep these names exactly.**
  - `STAGES: tuple[str, ...]`: all 16 values of the `0017_rebuild_jobs.sql` CHECK list.
  - `status_pill(stage, *, synthetic=False, dupe=False, has_briefing=False, drafting=False) -> tuple[str, str]` returns (label, tone). It covers every value in `STAGES` and never returns a raw code:
    - `discovered`, `enriched`, `scored` and `manual_review` give "New" (tone `""`).
    - `scored` with `has_briefing` gives "Briefing ready" (`accent`).
    - `prep_in_progress` gives "Researching…" (`accent`), or "Writing drafts…" when `drafting`.
    - `briefing_ready` gives "Briefing ready" (`accent`).
    - `materials_drafted` gives "Drafts ready" (`accent`).
    - `applied` and `response_received` give "Applied" (`good`), or "Outreach" when `synthetic`.
    - `interview` gives "Interviewing" (`violet`).
    - `offer` gives "Offer" (`good`).
    - `rejected` gives "You passed" (`""`), or "Already listed" when `dupe`.
    - `not_selected` gives "They passed" (`""`).
    - `withdrawn` gives "Withdrew" (`""`).
    - `waitlisted` gives "Later" (`warn`).
    - `withdrawn_fallback` gives "Backup" (`""`).
    - An unknown stage gives "New".
  - `StageChange(stage: str, at: datetime | None, changed_by: str | None)` is a frozen dataclass.
  - `load_stage_history(db, job_id) -> list[StageChange]` runs `SELECT new_value, changed_at, changed_by FROM audit_log WHERE job_id=? AND field_changed='stage' ORDER BY changed_at, id`.
    - It parses timestamps with `timeutil.parse_utc`, which reads both the audit log's space format and the `jobs` table's ISO-T format. Do not use `utc_str_to_local_date`, which reads only the space format.
  - `reached_milestones(history, *, current_stage, stage_updated, has_briefing, has_drafts, has_interview_pack) -> dict[str, datetime | None]`. Keys are in story order (`researched`, `drafts`, `applied`, `interviewing`, `offer`). Rule:
    1. Positions: `briefing_ready` is 1, `materials_drafted` is 2, `applied`/`response_received` is 3, `interview` is 4, `offer` is 5. `discovered`/`enriched`/`scored`/`manual_review` are 0.
    2. Replay the history in order:
       - A forward stage at position p drops every milestone above p. If p > 0, it then sets milestone p to that row's time, so the latest entry wins.
       - `prep_in_progress` drops positions 2 and up (Regenerate).
       - Closed stages (`rejected`, `not_selected`, `withdrawn`, `withdrawn_fallback`, `waitlisted`) change nothing.
    3. Documents fill gaps without a date: `has_briefing` adds 1, `has_drafts` adds 2, `has_interview_pack` adds 4.
    4. The current stage's own milestone is always present. With no row for it, its date is `parse_utc(stage_updated)`.
    5. `not_selected`, `withdrawn` and `withdrawn_fallback` add `applied` without a date when it is missing.
    6. Milestones below the current one that have neither a row nor documents are not invented.
  - `end_step(history, current_stage, stage_updated, *, synthetic, dupe, reject_reason) -> tuple[str, datetime | None, str] | None`. For the closed stages it returns (label from `status_pill`, the latest row into the current stage or else `stage_updated`, the reason sentence); otherwise `None`.
  - `format_day(dt, *, tz=None, today=None) -> str`. It converts with `local_zoneinfo(tz)` and writes `f"{d:%b} {d.day}"`, adding `f", {d.year}"` when the year is not `today`'s year (default `today_local(tz)`). It returns `""` for `None`.
  - `display_title(title, synthetic)` strips a leading `"[SPEC] "` when `synthetic`.
  - `where_line(company, location, remote_status)` joins the non-empty parts with `" · "`. It maps remote status Remote to "Remote", Hybrid to "Hybrid" and Onsite to "On-site", and drops Unknown or blank.
  - `why_it_matched(strengths_alignment, ai_notes, *, synthetic) -> str`.
    - It returns `strengths_alignment`, or `ai_notes` for synthetic rows.
    - It returns `""` when the text starts with one of the machine-written prefixes in `_MACHINE_EXPLANATIONS`: "Hard reject", "Excluded employer", "Location mismatch", "Title is directionally in-domain", "LLM failed".
  - `found_on(source) -> str` uses `_FOUND_ON`, with keys for every `source_label` in `fetchers.adapters.registry.REGISTERED_ADAPTERS`, plus `gmail_linkedin`, `gmail_indeed`, `gmail_ziprecruiter`, `gmail_google`, `gmail_unknown`, `web_manual` and `web_speculative`. Anything else gives "A job site".
  - `Step(key, title, text, current: bool, documents: list, extra: dict)` is a dataclass.
  - `build_steps(*, created_at, why, milestones, end, synthetic, sent_on: date | None, docs_by_step: Mapping[str, list] = {}, tz=None, today=None) -> list[Step]`.
    - Titles: "Found {day}" with text `why`; "Researched {day}"; "Drafts written {day}"; "Applied {day}" ("Outreach {day}" when synthetic); "Interviewing {day}"; "Offer {day}"; for the end step, "{label} {day}" with the reason as text. A step with no date drops " {day}".
    - Applied text: "Sent on {day}. Edits here don't change what they received." The date is `sent_on` if given, else the applied date. With neither, only the second sentence.
    - The last step has `current=True`.
- **Steps:**
  - [ ] Tests first:
    - **pill:** parametrized over every stage in `STAGES`, plus the synthetic, dupe, has-briefing and drafting variants. The label is never the code, has no `_`, and `plain_copy_problems(label) == []`.
    - **replay scenarios:**
      - (a) no history, `scored`: no milestones;
      - (b) the full path with rows: each date is that row's time;
      - (c) apply, then un-apply to `materials_drafted`: no `applied`;
      - (d) apply, un-apply, apply again: the latest time wins;
      - (e) `applied` with no history and `has_briefing=True`, `has_drafts=False`: researched (no date) and applied (`stage_updated`), no drafts;
      - (f) `not_selected` with no history: applied is present and the end step reads "They passed";
      - (g) regenerate (`materials_drafted` → `prep_in_progress` → `briefing_ready`): drafts dropped;
      - (h) un-interview with the pack kept: interviewing has no date.
    - **dates:**
      - `"2026-03-10T14:00:00+00:00"` and `"2026-03-10 14:00:00"` both give "Mar 10";
      - `"2026-03-10 03:30:00"` with `tz="America/Los_Angeles"` gives "Mar 9";
      - a prior year gives "Mar 10, 2025".
    - **other:**
      - `display_title` strips "[SPEC] " only when synthetic;
      - `where_line` covers the remote mapping and blanks;
      - `why_it_matched` drops each machine prefix;
      - `found_on` has a non-fallback entry for every registered adapter's `source_label` (iterate the registry), and the fallback for `"zzz"`;
      - every `Step.title` and `Step.text` produced in the scenarios passes `plain_copy_problems`.
  - [ ] Implement until green.
- **Verification:** `uv run pytest tests/test_job_story.py -q`.
- **Commit:** `feat(web): job story builder: stage labels, history replay and dates (#1400)`

### 4. Documents from a prep folder
- **Files:** extend `src/findajob/web/job_documents.py` and create `tests/test_job_documents.py`.
- **Contract, used by Tasks 5–7:**
  - `list_folder(folder: Path) -> list[tuple[str, float]]` returns (name, mtime) for regular files. It is the only directory read in the module, and tests patch it.
  - `Document(key, label, read_name: str | None, download_name: str | None, editable_md: bool, recipient: str | None, earlier: tuple[str, ...], extra_downloads: tuple[tuple[str, str], ...])` is a frozen dataclass.
  - `documents_by_step(files) -> dict[str, list[Document]]` returns the keys `researched`, `drafts`, `interviewing` and `other`. Rules:
    - Skip names that match `_HIDE_FROM_VIEW_RE`, names that start with `.`, and names that start with `NOT_SELECTED_`.
    - Classify with `_classify_file` and look the label up in `DOC_KINDS`.
    - Key each file by (group, recipient via `_OUTREACH_RECIPIENT_RE`, stem). Outreach gives one document per recipient, sorted by recipient.
    - The newest stem (largest mtime in the group and recipient) is the document. Older stems go to `earlier` as their `.md`/`.txt` names, newest first.
    - `read_name` is the stem's `.md`, else its `.txt`. `download_name` is the stem's `.docx`, else `read_name`.
    - Flashcards: `read_name=None`, `download_name` is the `.apkg`, and `extra_downloads=(("Download for Quizlet", <csv>),)` when a `.csv` exists.
    - `editable_md` is true when `read_name` ends `.md`, the group is not Other, and the name is not `briefing.md` (`edit_save` does not resolve speculative folders).
    - Other files become one document each, labelled with the file name, `editable_md=False`.
    - Order within a step follows the `DOC_KINDS` order.
  - `has_kind(docs_by_step, step) -> bool`.
  - `latest_flashcards(files, folder) -> list | None` reads the newest `" Flashcards - *.json"`, with the same parse and error handling as `folder_view`.
- **Steps:**
  - [ ] Tests on a `tmp_path` folder and on plain name lists. The folder holds a JD, briefing md and docx, resume md and docx, two resume stems, resume changes, cover, outreach to two recipients, critique, checklist, interview prep, a study guide, flashcards (apkg, csv, json), a podcast mp3, `.bak`, `.applied-2026-03-12.md`, `.failed_prep` and `NOT_SELECTED_x_2026-03-01.txt`. Assert:
    - each step's keys and order, and the read and download names;
    - hidden files are absent;
    - `briefing.md` is not editable;
    - the flashcard extras are present;
    - every label passes `plain_copy_problems`.
  - [ ] Implement until green.
- **Verification:** `uv run pytest tests/test_job_documents.py -q`.
- **Commit:** `feat(web): group a job's files into documents per step (#1400)`

### 5. Route and page: header, steps, posting, details, notes (works with no folder)
- **Files:**
  - create `src/findajob/web/routes/jobs.py`
  - modify `src/findajob/web/routes/__init__.py`: import `jobs`; `router.include_router(jobs.router, dependencies=_guard)`
  - create `templates/jobs/job.html` and `templates/jobs/_learned.html`
  - append job-page classes to `static/ui.css` (`.story`, `.story-step` with `[aria-current="step"]`, `.doc-row`, `.posting`, `.details`, `.notes`)
  - create `tests/job_page_seed.py` and `tests/test_web_job_page.py`
- **`tests/job_page_seed.py` (reused by Tasks 6–8):**
  - `make_base(tmp_path, monkeypatch) -> Path` and `client_for(base) -> TestClient`.
  - `seed_job(base, *, fingerprint="fp", stage="scored", synthetic=0, prep_folder_path=None, **cols) -> str` inserts a row with fictional defaults and returns the id. Defaults:
    - title "Operations Coordinator", company "Lakeside Supply", location "Springfield", remote_status "Hybrid";
    - url `https://jobs.example.test/1`, source `greenhouse_json`;
    - raw_jd_text "Coordinate weekly deliveries…";
    - relevance_score 8, strengths_alignment "Ran shipping for two sites.";
    - created_at `2026-03-10T14:00:00+00:00`, comp_estimate `""`.
  - `add_stage(base, job_id, new, at="2026-03-12 15:00:00", old=None, changed_by=None)`, `add_note_version(base, job_id, text, at)`, `make_folder(base, name, files) -> Path`, `seed_cost(base, job_id, usd=0.4321)`.
- **Route `GET /jobs/{fingerprint}/`:**
  - [ ] One `SELECT` of the needed columns: id, fingerprint, title, company, location, remote_status, url, source, raw_jd_text, relevance_score, strengths_alignment, ai_notes, comp_estimate, known_contacts, stage, stage_updated, created_at, synthetic, dupe_of, reject_reason, user_notes, prep_folder_path, speculative_briefing_folder, shadow_evidence. 404 when there is no row.
  - [ ] Folder: only when `prep_folder_path` is set, or the row is `synthetic` with `speculative_briefing_folder`, call `_resolve_folder_with_speculative_fallback`.
    - `prep_folder = resolve_folder(...)` tells whether it is a real prep folder (for edits).
    - With neither column set, no filesystem call is made.
  - [ ] `has_briefing` comes from the documents. `drafting` is true when `stage == "prep_in_progress"` and `find_active_for_subject(db, id, "prep_phase_b")` exists. `dupe` is `bool(dupe_of)`.
  - [ ] Steps: `load_stage_history` → `reached_milestones` → `end_step` → `build_steps(..., sent_on=None)`. Task 6 fills `sent_on`.
  - [ ] Posting: `raw_jd_text`, attached to the Researched step when present, else to Found, as the document "The posting".
    - Read is a `<details>` holding an autoescaped `<pre class="posting">`.
    - Copy copies the `<pre>` text.
    - There is no Edit and no Download here.
    - An empty posting reads "No description saved for this job."
  - [ ] Header:
    - `pill(label, tone)`, `match_mark(relevance_score)`;
    - `<h1>` with `display_title`;
    - `where_line`;
    - `button("Open the posting", "ghost", href=url, attrs={"target": "_blank", "rel": "noopener noreferrer"})`, only when `urlcheck.is_http_url(url)`.
  - [ ] Learned note, in the new partial `_learned.html`: `turned_down_summary(read_evidence(shadow_evidence))` when `learned_adjustment_mode() == "shadow"`. It shows "Similar to {n} job(s) you passed on." and `<details><summary>Why?</summary>` with up to three "{title} at {company}".
  - [ ] Details `<dl>`, a row omitted when empty unless noted:
    - "Pay";
    - "People you know";
    - "Applied here before": always shown, using `history_for_row(row, fetch_company_history(db))`. "No", or "Yes" with a list of "{title}: {status}" linking to `/jobs/{fp}/`;
    - "Found on".
  - [ ] Notes: `user_notes` (or "No notes yet."), plus `<details><summary>Earlier versions</summary>` from `notes_history` (newest first), each "{format_day} {text}". Read-only.
  - [ ] No import of `findajob.cost_rollups` in `routes/jobs.py`.
- **Verification:** `uv run pytest tests/test_web_job_page.py -q`. Tests:
  - No folder (`stage="scored"`, no history):
    - 200; contains "Found Mar 10", the why text, the posting, "Open the posting" with its href, "Strong match", "Lakeside Supply · Springfield · Hybrid", and "New";
    - does not contain "posted" (case-insensitive, visible text), "8/10", or `\b8\b` in the visible text;
    - passes `assert_plain`.
    - Patch `findajob.web.job_documents.list_folder` and `socket.socket.connect` to raise: still 200.
  - 404 for an unknown fingerprint.
  - `/jobs/fp` redirects (307/308) to `/jobs/fp/`.
  - `/jobs/fp/jd` still returns the old JD page.
  - Mixed timestamp formats with `TZ=America/Los_Angeles`: the page shows the local day.
  - Money: `seed_cost(0.4321)`, with `per_job_breakdown` patched to raise. The page is 200, and "0.4321", "$" and "Cost" are absent.
  - Pay is shown when set.
  - "Applied here before": "No"; then "Yes" with a link to `/jobs/fp2/`.
  - "Found on" shows the mapped name.
  - Notes show the current text and the earlier versions with word dates.
  - Synthetic `stage="applied"`, url `speculative://Lakeside/0/1`, title "[SPEC] Grant Writer": no "Open the posting", no "[SPEC]", pill "Outreach", step "Outreach Mar 12".
  - Learned: with shadow evidence, "Similar to 3 jobs you passed on." and "Why?"; with `FINDAJOB_LEARNED_ADJUSTMENT=off`, neither.
- **Commit:** `feat(web): job page with the job's story, posting, details and notes (#1400)`

### 6. Documents on their steps, file actions, warnings
- **Files:**
  - modify `routes/jobs.py` and `templates/jobs/job.html`
  - create `templates/jobs/_doc.html` (macro `doc_row(doc, fingerprint, can_edit)`) and `static/job_page.js`
  - extend `tests/test_web_job_page.py`
- **Steps:**
  - [ ] The route passes:
    - `docs_by_step` to `build_steps`;
    - `sent_on = date.fromisoformat(_latest_applied_date(folder))` for post-applied stages, when a snapshot exists;
    - `marked = _marked_content_warnings(folder, request.app.state.base_root)`, only when there is a folder;
    - `can_edit = prep_folder is not None and stage != "prep_in_progress"`;
    - `other_files`.
    - When a JD file exists, the posting gets `download_name`. When the DB posting is empty but the JD file exists, Read links to the file view.
  - [ ] `doc_row` per document:
    - Read: `/materials/{fp}/{read_name|urlencode}?next=job`.
    - Edit, only when `can_edit and doc.editable_md`: an Alpine inline editor like `folder.html`'s. It loads `?raw=1`. Its `hx-post="/materials/{fp}/files/{name|urlencode}"` form has a hidden `next=job`, a textarea, Save / Cancel ("Saving…" while busy) and a result span.
    - Copy: `Copy — paste into Google Docs` (fetches `?raw=1` into the clipboard; shows "Copied" for 2 s).
    - Download: a blob download of `download_name` (as in `folder.html`, for the #327 proxy reason), "Downloading…" while busy.
    - `extra_downloads` as extra Download buttons.
    - Outreach rows read "Outreach notes for {recipient}".
    - `earlier` versions in `<details><summary>Earlier versions</summary>` with Read links.
  - [ ] `static/job_page.js` defines `window.jobPage = { copyUrl, copyText, download }` (and Task 7's `flashcardViewer`). Failure messages: "Copy didn't work." / "Download didn't work." It is loaded with a plain `<script src="/static/job_page.js"></script>` at the top of the content block, without `defer`, so it runs before the layout's deferred Alpine.
  - [ ] Warnings, in a `role="alert"` card above the steps:
    - Marked text: "Remove marked text before you send this resume." Under it, today's sentence about the master resume's "not for submitted resumes" sections, then the lines, with the document label in place of the file name.
    - "No documents yet." when a folder exists but has no documents.
    - The learned note is in Task 5. The post-applied notice is the Applied step text. The Google Docs helper is the Copy label.
  - [ ] "Other files" section, only when non-empty: Read for `.md`/`.txt`, Download otherwise, never Edit.
  - [ ] Not ported: the cost breakdown (dropped), and the briefing-gate, Regenerate and interview re-run panels (#1401).
- **Verification:** `uv run pytest tests/test_web_job_page.py -q`. Tests:
  - Drafts variant:
    - steps "Researched Mar 11" (Briefing, The posting) and "Drafts written Mar 12" (all six labels, in order);
    - Read href `?next=job`; Copy label exact; Download targets the `.docx`;
    - Edit form `hx-post` with a hidden `next=job`;
    - no "UTC", no sizes, no `.md` file names in the visible text;
    - `assert_plain`.
  - `prep_in_progress`: no Edit, pill "Researching…"; with a running `prep_phase_b` task, "Writing drafts…".
  - Synthetic with a speculative `briefing.md`: Read, no Edit.
  - Marked-text warning present for a marked resume, absent for a clean one.
  - Applied with `.applied-2026-03-12.md`: "Sent on Mar 12. Edits here don't change what they received."
  - Earlier versions and Other files are listed; `.failed_prep` and `NOT_SELECTED_*` are absent.
- **Commit:** `feat(web): documents, file actions and warnings on the job page (#1400)`

### 7. Interview prep pack: notes, study guide, flashcards, Listen
- **Files:** modify `routes/jobs.py` and `templates/jobs/job.html`; extend `static/job_page.js` and `tests/test_web_job_page.py`.
- **Steps:**
  - [ ] The Interviewing step (`id="interview"`) shows when reached. It holds, in order: "Interview notes", "Study guide", "Flashcards", "Listen" (`id="listen"`).
  - [ ] While an `interview_prep` task is running: "findajob is writing your interview notes."
  - [ ] Study guide and flashcards (stage `interview`, folder present), using `_build_study_materials_context`:
    - a plain POST form with a hidden `next=job`;
    - labels "Write the study guide" / "Write it again" and "Make flashcards" / "Make them again", or "Being made…" while generating;
    - the flashcard viewer ("Study here"), moved into `job_page.js` as `flashcardViewer(cards)`, with the words "Question", "Answer", "Shuffle", "Full screen", "Back", "Next", "All topics".
  - [ ] Listen: one row per `_build_podcast_context` entry, using only `format_label`, `filename`, `exists` and `generating`. Never `description`, `size` or `mtime`: no minutes, sizes or times.
    - An existing episode: `<audio controls preload="metadata">` plus Download.
    - Generate form (when `GEMINI_API_KEY` is set) with a hidden `next=job`: "Make this episode" / "Make it again" / "Being made…".
    - **Placement (foreman ruling, 2026-11-30: nothing is dropped silently).** Listen (`id="listen"`) is one block attached to the job's **current** step (the step with `current=True`). It shows when a folder exists, the job has reached Researched (or later), and either an episode exists or a key is set. On an Interviewing job the current step is Interviewing, so Listen sits in the prep pack there. On a closed job it sits on the closing step. It never shows on a Found-only job. It adds no new copy beyond the strings listed above.
  - [ ] Notices for `?study_materials_error=` and `?podcast_error=`. Only fixed codes map to text; any other value shows nothing and is never echoed.
    - `already_generating`: "This is already being made. Give it a minute."
    - `spend_ceiling`: "Your monthly budget is used up."
    - `generation_failed`: "That didn't work. Try again later."
    - `missing_artifacts`: "Your briefing and interview notes need to be ready first. If the notes are still being written, try again in a minute."
    - `podcasts_unavailable`: "Listening isn't available right now."
    - `free_mode_refused` and `free_paused_<reason>`: reuse `materials._free_mode_notice`. When the refusal has lifted, nothing shows.
- **Verification:** `uv run pytest tests/test_web_job_page.py tests/test_materials_study_artifacts.py tests/test_materials_podcast_route.py -q`. Tests:
  - Interviewing with the full pack and `GEMINI_API_KEY` set:
    - labels, form actions and the hidden `next` are present;
    - `<audio` is present;
    - the visible text matches neither `\bmin\b|minute|~\d` nor `MB|KB|UTC`;
    - `assert_plain`.
  - Each fixed code renders its sentence. `?podcast_error=<b>zzz</b>` does not render "zzz".
  - The free-mode notice shows only while free mode is on.
  - End to end: a POST with `next=job` lands on `/jobs/fp/` with 200.
  - No key and no mp3: no Listen.
  - Placement: a `materials_drafted` job with a key set shows Listen on the Drafts written step (the current step); a `rejected` job with an mp3 shows it on the closing step; a Found-only `scored` job with a key shows no Listen.
- **Commit:** `feat(web): interview prep pack on the job page (#1400)`

### 8. Copy pin across every variant
- **Files:** create `tests/test_web_job_page_copy.py`, using only `tests/job_page_seed.py` and `tests/plain_copy.py`.
- **Steps:**
  - [ ] Parametrize over the variants:
    - found only, no folder;
    - briefing ready;
    - scored with a kept briefing;
    - prep in progress;
    - drafts ready;
    - applied with a snapshot;
    - interviewing with the full pack;
    - offer;
    - synthetic outreach;
    - rejected;
    - rejected duplicate;
    - not selected;
    - withdrawn;
    - backup;
    - later.
  - [ ] For each: 200; `assert_plain(html)`; the expected pill is on the page; and the visible text has:
    - no `"$"`;
    - no `posted`;
    - no `UTC`;
    - no "Cost";
    - no raw stage code (case-sensitive word match over `job_story.STAGES`);
    - no `\b8\b`;
    - no `/materials/`;
    - no `\bmin\b`.
  - [ ] Regression: `/materials/fp` with a `cost_log` row still renders "LLM Cost Breakdown" and still uses `base.html` (no `ui.css`).
- **Verification:** `uv run pytest tests/test_web_job_page_copy.py -q`.
- **Commit:** `test(web): pin the job page's plain copy across every job state (#1400)`

### 9. Documentation
- **Files:** `docs/architecture/web-frontend.md`, `docs/architecture/file-map.md`, `docs/architecture/board-lifecycle.md`.
- **Steps:** apply the Documentation Impact list below.
- **Verification:** `git diff --stat` shows only these docs, and the links resolve.
- **Commit:** `docs: the job page, next=job and the new modules (#1400)`

## Documentation Impact
- **`docs/architecture/web-frontend.md`:**
  - New subsection "Job page (#1400)" under "Redesign shell (#1395)", covering:
    - `GET /jobs/{fp}/` (`routes/jobs.py`; guarded; GET only, so no HTMX-guard entry) and its sections;
    - the history replay rule;
    - the stage-to-label map;
    - the no-folder rule;
    - the no-money rule;
    - the `next=job` contract (`return_to.py`; a name only; the read view and save message variants; the anchors `#interview` and `#listen`);
    - that the page is unlinked until #1406.
  - Amend "Free mode surfaces → Refused launches": the podcast and study routes return to `/jobs/{fp}/` when the form carries `next=job`.
  - Amend the "What findajob is learning" paragraph to mention the job page's "passed on" note.
- **`docs/architecture/file-map.md`:**
  - Add `web/return_to.py`, `web/job_story.py`, `web/job_documents.py`, `web/routes/jobs.py`, `templates/jobs/*`, `static/job_page.js`, `tests/job_page_seed.py` and the new test files.
  - Extend the `routes/materials.py` line with the `next=job` behaviour.
- **`docs/architecture/board-lifecycle.md`:** no transition changes. In the "Generate study guide" and "Generate flashcards" rows, add "with `next=job`, redirects to `/jobs/{fp}/#interview` instead". Add one sentence under Stages saying the job page reads stage history from `audit_log` without writing it.
- **`CHANGELOG.md`:** none. No user can reach the page until #1406 links it, and the changed routes behave differently only when `next=job` is sent. #1406 carries the user-facing entry.
- **README, `docs/getting-started/*`, `AGENTS.md`, `static/vendor/VERSIONS.md`:** none.

## Verification gate
- `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/`, `uv run mypy src/findajob/`.
- Focused tests, in the foreground: `uv run pytest tests/test_materials_return_to_job.py tests/test_job_story.py tests/test_job_documents.py tests/test_web_job_page.py tests/test_web_job_page_copy.py tests/test_materials_edit.py tests/test_materials_study_artifacts.py tests/test_materials_podcast_route.py tests/test_materials_learned_note.py tests/test_materials_marked_content_banner.py tests/test_materials_folder_banner.py tests/test_web_htmx_guard.py tests/test_web_ui_shell.py -q`. CI's serial suite is the full gate.
- Screenshots at 1280 px and 390 px of the no-folder, drafts, interviewing and outreach variants, from fictional seeded jobs.
- `git diff origin/main -- src/findajob/web/templates/materials/ src/findajob/web/templates/base.html src/findajob/web/templates/_nav.html` is empty.
- One code review before the merge, with every finding answered.

## Self-review checklist
- **Coverage:**
  - timeline and the no-history case: Tasks 3 and 5;
  - documents and file actions: Tasks 2, 4 and 6;
  - interview pack: Task 7;
  - notes and details: Task 5;
  - every folder-view warning: Tasks 5–7;
  - no folder: Task 5;
  - reuse of the materials routes and the return here: Tasks 1, 2, 6 and 7;
  - `/materials/{fp}` unchanged: Tasks 1, 2 and 8;
  - no money: Tasks 5 and 8;
  - copy pinned: Task 8.
- **Cross-task names:** `return_to.*` (Task 1), `job_documents.DOC_KINDS` and `document_label` (Task 2), `job_documents.list_folder`, `documents_by_step`, `Document`, `has_kind` and `latest_flashcards` (Task 4), `job_story.*` (Task 3), `tests/job_page_seed.py` (Task 5), and the anchors `#interview` / `#listen` (Tasks 1 and 7).
- No placeholders, no new unsafe route, no migration, and no `cost_rollups` import in the new code.

## Foreman rulings (2026-11-30)
- **New copy:** approved as written, with two changes:
  - "Found on" for `web_speculative` reads **"You found it through outreach"**.
  - "Download for Quizlet" stays, because today's flashcard text already names Quizlet. Do not add any other brand name.
- **Pay:** shown. "No money" means no cost figure, and Pay is job information.
- **Listen:** shown wherever an episode exists or can be made, from Researched on, on the current step (Task 7). It is not narrowed to Interviewing.
- **Notes:** read-only here. Editing comes with #1401; the page is unlinked until #1406.
- **Refusal notices** for the generate buttons ship in this PR.

## Open questions and risks
1. #1401 may reword the codes-to-text map for the generate refusals.
2. Pay (`comp_estimate`) can hold "$". The no-money rule is about cost, and the `cost_log` test proves it.
3. Notes are read-only here. Editing goes to #1401.
4. (Resolved: Listen placement, see the rulings.)
5. History gaps: jobs prepped before `briefing_ready` existed, manual adds, reaper resets, and `--phase=all` Phase B runs while the row is at `briefing_ready`.
6. "Why it matched", postings and notes are shown as written. `assert_plain` checks only the fixtures.
7. A new document type lands in "Other files" until `DOC_KINDS` lists it.
8. `job_page.js` must load without `defer` in the content block until a head block exists.
9. The flashcard viewer is duplicated between `folder.html` and `job_page.js` until #1406.
