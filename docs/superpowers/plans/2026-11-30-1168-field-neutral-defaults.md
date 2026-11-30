# Plan: field- and host-neutral defaults, with hash-stable built-ins (#1168)

**Issue:** #1168 (audit F24). **Related:** #1095 (retire JSearch; open), #1112 (maintainer docs; its row L406 points at a file that no longer exists), #1217 (location gate; its token sets stay separate), #1153 (precedent for splitting out work that changes the scorer's inputs), #1331 / #1337 (learning-loop eval and shadow loop: their inputs must not change).


## Foreman ruling (2026-11-30): A1 B1 C2 D1 E1 F1

This ruling overrides any text below that disagrees with it.

- **A1.** The fallback constants live in `search_settings.py`, next to the reader. The PR body says that this is how the acceptance line ("only config-driven reads") is read.
- **B1, D1, E1** as recommended.
- **C2.** `extra_trailing_countries` is NOT built. It is the one setting that re-keys places, so it moves to follow-up 3 (the re-key script) as a later option. An unknown key in the file logs `search_settings_entry_skipped`.
- **F1.** The message text of the `search_settings_unreadable` event must say plainly that the extra entries are off until the file is fixed, so repeat-spotting uses only the built-in lists. Example: "config/search_settings.yaml could not be read, so its search settings and extra matching entries are off until it is fixed; findajob is using the built-in defaults." Use the same wording in `docs/troubleshooting.md`.
- **Follow-ups:** file 1, 2 and 3. Do not file 4. For 2, first look for an existing onboarding-config issue and add to it if one exists.

## Summary

findajob hard-codes a few per-instance search choices:
- a country code for the Indeed and Bing searches;
- a seniority and job-type filter for the LinkedIn search;
- small built-in lists used by duplicate matching: abbreviations and country-level places;
- a staffing-firm list.

This plan adds one optional config file, `config/search_settings.yaml`. Its loader is `findajob.search_settings`, edited at `/config/`. The file can set those search choices and can add entries to the matching and staffing-firm lists.

With no file, every default reproduces today exactly:
- the same API parameters;
- the same `normalize` / `fingerprint` / `loose_fingerprint` output, pinned by a golden test;
- the same `is_coarse_location` answers;
- the same staffing-firm skips.

The built-in lists stay in code, frozen, because changing them would re-hash every stored job. The plan also:
- makes the ops example files neutral (`<stack-dir>`, `UTC`, no stack-manager branding);
- removes a host-specific comment;
- adds a comment to the HN hiring-post heuristic explaining why it stays as it is.

**Not in scope:**
- The country pattern in `clean_company` (`src/findajob/cleaning.py:132-142`). It changes the stored company name, which the scorer reads (follow-up 1 below).
- Onboarding writing `search_settings.yaml` for new stacks (follow-up 2).
- A tool to re-hash stored jobs after an operator adds entries (follow-up 3, only if wanted).
- Changing the HN hiring-post signals (follow-up 4, only if Decision D2 is chosen).
- `jsearch.py` (see the #1095 note).
- The location gate token sets (`src/findajob/location_gate.py`, #1217). They are untouched by design.

**One PR. No schema change. No `migration-required` label** (reasoning under Documentation Impact).

## Drift found while planning (send to the foreman)

- **`fly.toml` no longer exists.** The `fly.toml:19` row is dropped from scope.
- **The systemd text is already gone.** `grep -rniE 'systemd' src` returns nothing today. The `orchestrator.py:57-64,165` and `health_check.py:143,161-162` rows are dropped from scope.
- **Line numbers have shifted since the audit.**
  - `jsearch.py` `"country": "us"` is at `:206`, not `:205`.
  - `jobs_api14.py` `experienceLevels` is at `:209`.
  - Indeed `countryCode` is at `:182`; Bing at `:223`.
  - `ops/stack.env.example` timezone is at `:17`, not `:18-23`.
- **Extra `countryCode` hits for the acceptance grep.** Beyond the parameter lines, the grep also matches a docstring at `jobs_api14_indeed.py:8` and comments at `jobs_api14_indeed.py:176` and `jobs_api14_bing.py:215`. Task 4 rewords them.
- **An extra hard-coded LinkedIn filter.** `jobs_api14.py:208` hard-codes `"employmentTypes": "fulltime"`, which the issue did not list. It is the same kind of filter (it locks out part-time and contract seekers). See Decision E.
- **Stale comment in `classification.py`.** `classification.py:54` says staffing-firm filtering also runs "at prep-trigger time (board_actions.py)". It does not: the only caller is `src/findajob/triage/orchestrator.py:339`, and `board_actions.py:48` imports only `is_synthetic_job`. `is_valid_company` (`classification.py:79`) has no caller in `src` or `scripts`. Task 6 fixes the comment only; the dead function is left alone.
- **Deleted file referenced by #1112.** `docs/maintainers/generalization.md`, cited by #1112 row L406 for the hard-coded `experienceLevels`, no longer exists. This PR closes the substance of L406. Note that on #1112.
- **Same class of host-specific text, not in the issue:**
  - a deployment path in the docstring at `src/findajob/web/verify_auth.py:20`;
  - "<stack-manager> stack's" at `docs/operations/config-reference.md:371`;
  - the documented default timezone at `docs/getting-started/README.md:49`.

  Included in scope (Tasks 9 and 10): each is a one-line change.
- **Field vocabulary leaks into places (cosmetic, hash-stable).** The built-in `dc` → `data center` rule also rewrites places: `"Washington, DC"` normalizes to `washington data center`. Both sides of every comparison get the same rewrite, so matching is unaffected. Changing it would re-hash every DC-area job, so it stays (Decision B).

## Decisions needed

**A. Search defaults when no file exists (`country`, `experience_levels`, `employment_types`)**
- **A1 (recommended).** The code fallback reproduces today: country `us`, levels `midSenior` + `director`, type `fulltime`. A stack that does nothing sends identical API requests.
  - Cost: `grep midSenior src` still matches one line, the fallback constant in `search_settings.py`. The acceptance line "returns only config-driven reads" is read as "the parameter is read from config, and the fallback for a missing file lives next to the reader". The PR body says so explicitly.
- **A2.** Neutral code defaults: no seniority filter, no job-type filter, and a country derived from `target_locations.txt`.
  - Every stack without a file starts fetching a different set of jobs on the next run. That means more junior and executive rows, more scoring spend, and a different set reaching the scorer and the #1331 eval.
  - Breaks the "default = today" rule. Not recommended.
- **A3.** Neutral code defaults, plus a one-time entrypoint step that writes today's values into every existing stack's `config/search_settings.yaml`.
  - This is seeding a file into each client stack. It also needs a way to tell new stacks from old ones (e.g. the onboarding sentinel), and a restore of an old backup would drop the file.
  - Not recommended now. If neutral defaults are wanted for new stacks, the cleaner path is follow-up 2: onboarding writes the file from the candidate's answers.

**B. The built-in abbreviation and staffing-firm lists**
- **B1 (recommended).** Freeze the built-in lists in code, unchanged (`cleaning.py:7-24`, `classification.py:56-68`). The new file can only add entries.
  - With no file, hashes and skips are unchanged.
  - An added entry changes hashes only for titles, companies or places containing that word. That holds only on the stack that added it, and only for jobs ingested after the edit.
  - Honest limit: the field-flavoured built-ins (the hardware, software, data-center, manufacturing, program and infrastructure short forms) stay in tracked code. They are relabelled as frozen matching vocabulary, not search targeting. They filter nothing; they only make two spellings of one title compare equal.
- **B2.** Move the field-specific entries to a shipped, re-seeded config file.
  - Hashes would then depend on that file being present. A failed seed, a hand deletion or an older image would silently re-hash, creating new duplicates. Not recommended.
- **B3.** Remove the field-specific entries and re-fingerprint every stored row in a migration.
  - Rows that collide after re-hashing would need merging, `dupe_of` would shift, and with it the shadow loop's inputs (`scoring_loop.py:624`, `outcomes.py:39`). Not recommended.
- **B4.** Change nothing and add no config; document why only. Hash-safe, but leaves no per-instance extension.

**C. Opt-in trailing-country stripping (`extra_trailing_countries`)**

`normalize_location` strips only a US/Canada/UK suffix (`cleaning.py:42-44`). A non-US stack therefore keys `"Berlin, Germany"` and `"Berlin"` differently.
- **C1 (recommended).** Include the key. Using it changes strict fingerprints for places ending in that country, with the same caveat as B1, and is documented the same way. Unused, nothing changes. A fresh non-US stack benefits from day one.
- **C2.** Leave it out. Only `extra_country_level_places` ships; it changes no hash.

**D. `"engineer"` in the HN hiring-post signals (`hn_firebase.py:230`)**

`_looks_like_job` needs any 2 of 9 signals to treat a top-level comment in a "Who is hiring" thread as a job post. It is a post detector on a tech-heavy board, not a title filter. Every match still goes through the normal prefilter and scorer.
- **D1 (recommended).** Keep the signal. Add a comment saying why, and that it must never become a title filter. The opt-in `hn-firebase` source keeps ingesting exactly what it does today.
- **D2.** Replace it with neutral signals (e.g. job-type words). This changes which HN comments are ingested on stacks that enabled the source, so it becomes a separate follow-up with a before/after count.

**E. Include `employment_types`?** The same lock as the seniority filter sits at `jobs_api14.py:208`.
- **E1 (recommended).** Include it in the same `search:` section, defaulting to `fulltime`. That is 3 lines and 2 tests.
- **E2.** Leave it for a follow-up.

**F. A file that cannot be read**
- **F1 (recommended).** If the YAML is unreadable or the wrong shape, everything uses the built-in defaults and the loader logs `search_settings_unreadable` once per file version. A single bad entry is skipped and logs `search_settings_entry_skipped`.
  - Consequence: on a stack that had added matching entries, jobs ingested while the file is broken are keyed with the defaults. This is documented.
- **F2.** Keep the last readable version in memory. That state is lost at the next process start, so triage and the web process could disagree.
- **F3.** Raise an error. The board would show a 500 error, because the company-history column calls `normalize`.

## Decisions made in planning (no foreman input needed)

- **One file.** `config/search_settings.yaml` holds all keys, read by a new small module, `src/findajob/search_settings.py`. It reuses existing patterns rather than adding a config system:
  - the `/config/` allowlist (`src/findajob/web/config_files.py:24-58`);
  - gitignored live file plus tracked `.example` (`.gitignore:60-68`);
  - the mtime-keyed reread from `llm/model_resolver.py:319-345`;
  - once-per-file-version events, as `free_model_refused` does;
  - `log_event`, as `location_gate.py:55` does.
- **Why a config file and not an env var.** The `JOBS_API14_MAX_PAGES` precedent (`jobs_api14.py:51-65`, `data/.env.example:36`) is a quota knob. Country and seniority are candidate-specific search choices, like `target_locations.txt`: editable at `/config/`, applied on the next run without a restart, and a natural thing for onboarding to write later.
- **Re-read on every call, cached by `(st_mtime_ns, st_size)`.** The web process (manual ingest, board company history) and the triage subprocess then always agree on the matching rules after an edit. Cost is one `stat` per `normalize` call, a few µs, and the absent-file path is one `FileNotFoundError`.
- **The file is not added to `config_seed._SEED_PAIRS`** (`src/findajob/config_seed.py:21`). Absence is the intended default; nothing is seeded into stacks.
- **Added as a `config_changes` lever** (`search_settings`, in `src/findajob/metrics/config_changes.py:23-40`), so the learning-loop eval can see when the set of fetched jobs changed. `detect_and_record` skips absent files (`config_changes.py:70-73`), so an upgrade with no file records nothing.
- **Added abbreviations are single tokens** (`^[a-z0-9]+$`), matched as `\b<token>\b` after the built-ins run. A token equal to a built-in one is skipped with an event, because overriding a built-in would re-hash every title that uses it.

## Rules for every task

- Do NOT run the full test suite, mutation runs or test shards locally; CI's serial suite is the gate. Run focused tests only (`uv run pytest tests/<file>.py -q`), in the foreground.
- The worktree is `<worktree>`, branch `feature/1168-move-field-and-host-specific-defaults-out-of-code`, based on `origin/main` `1617123`. It has no `.venv`. Either run `uv sync --extra dev` inside the worktree once, or prefix every test command with `PYTHONPATH=<worktree>/src`. Before the first test, run `uv run python -c "import findajob; print(findajob.__file__)"` and stop if the path is not under `<worktree>/src/`.
- Never `git add -A`; add files by name. Use only synthetic, cross-field examples in any text. Do not name staffing firms, container users, hosts or deployment paths in new text; refer to existing ones by file:line.
- Commits use conventional messages and end with the attribution lines your session supplies.

## Code shape (contract shared by all tasks)

`src/findajob/search_settings.py` imports only `yaml`, `findajob.audit.log_event` and `findajob.paths.BASE`. It must never import `findajob.cleaning`, because `cleaning` imports it.

```python
_SETTINGS_PATH = Path(BASE) / "config" / "search_settings.yaml"   # test seam

_DEFAULT_COUNTRY = "us"
_DEFAULT_EXPERIENCE_LEVELS: tuple[str, ...] = ("midSenior", "director")   # Decision A1
_DEFAULT_EMPLOYMENT_TYPES: tuple[str, ...] = ("fulltime",)               # Decision E1

@dataclass(frozen=True)
class SearchSettings:
    country: str = _DEFAULT_COUNTRY
    experience_levels: tuple[str, ...] = _DEFAULT_EXPERIENCE_LEVELS   # () -> param omitted
    employment_types: tuple[str, ...] = _DEFAULT_EMPLOYMENT_TYPES     # () -> param omitted
    extra_abbreviations: tuple[tuple[str, str], ...] = ()             # file order kept
    extra_country_level_places: tuple[str, ...] = ()
    extra_staffing_firms: tuple[str, ...] = ()
    version: tuple[int, int] = (0, 0)                                 # (mtime_ns, size); (0, 0) = no file

DEFAULT = SearchSettings()
def load() -> SearchSettings          # cached per version; absent/empty/comment-only file -> DEFAULT
def _reset_cache() -> None            # tests
```

File shape (YAML):

```yaml
search:
  country: us                       # ^[a-z]{2}$ after strip+lower
  experience_levels: [midSenior, director]   # list of ^[A-Za-z]+$; [] allowed
  employment_types: [fulltime]               # same rules
duplicate_matching:
  extra_abbreviations: {}           # token (^[a-z0-9]+$) -> words (^[a-z0-9 ]+$), lowercased
  extra_country_level_places: []    # non-empty strings
extra_staffing_firms: []            # non-empty strings, lowercased, matched as a prefix like the built-ins
```

- A missing section or key takes its default.
- A key present with the wrong type takes its default and logs `search_settings_entry_skipped` (`key`, `reason`). A bad element inside a list or mapping is skipped the same way.
- A YAML parse error, or a top level that is not a mapping, gives `DEFAULT` with `search_settings_unreadable` (`error`), keyed by `version` as `free_models_unreadable` is.

`src/findajob/cleaning.py`:
- `ABBREVIATIONS`, `_LOC_TRAILING_COUNTRY_RE` and `_COARSE_LOCATION_TOKENS` keep their names and their exact values.
- A new private `_vocab()` returns compiled extras, cached on `SearchSettings.version`:
  - extra abbreviation patterns, skipping tokens in `_BUILTIN_ABBREVIATION_TOKENS` (a literal frozenset of the 16 built-in tokens, pinned by a test against `ABBREVIATIONS`);
  - the extra coarse tokens.
- **Recursion hazard.** The extra coarse tokens are normalized with the same pipeline as incoming places. Build them with private helpers `_normalize_with(text, extra_abbrevs)` and `_normalize_location_with(loc, extra_abbrevs)`. Never call the public `normalize()` / `normalize_location()` inside `_vocab()`.
- `normalize(text)`: the built-in loop runs exactly as today, then the extra patterns in file order, then the two existing `re.sub` lines.
- `normalize_location(loc)`: `_LOC_WORK_MODE_RE`, then `_LOC_TRAILING_COUNTRY_RE`, then `normalize` (with extras). No extra trailing-country stripping (Decision C2).
- `is_coarse_location(loc)`: `n in _COARSE_LOCATION_TOKENS or n in vocab.coarse`.

`src/findajob/classification.py`: `is_aggregator_company` checks `AGGREGATOR_PREFIXES + search_settings.load().extra_staffing_firms` with `startswith`, exactly as today.

## Tasks

### Task 1: golden test for matching keys (characterization; passes on unmodified main)

**Files:** create `tests/test_cleaning_golden.py`.

**Steps**
- [ ] Confirm nothing has changed yet: `git diff --quiet origin/main -- src/findajob/cleaning.py && echo clean`. Expect `clean`.
- [ ] Re-capture the values from current code with no venv and no bytecode, and compare them with the table below. **If any value differs, stop and report.** Do not edit the table to match.

  ```bash
  python3 -B - <<'EOF'
  import importlib.util
  spec = importlib.util.spec_from_file_location("c", "src/findajob/cleaning.py")
  c = importlib.util.module_from_spec(spec); spec.loader.exec_module(c)
  CASES = [...]  # paste the 16 (title, company, location) tuples from the table
  for t, co, l in CASES:
      print(repr((t, co, l)), c.fingerprint(t, co, l), c.loose_fingerprint(t, co))
  EOF
  ```

- [ ] Write the test, parametrized over the table. It asserts `fingerprint`, `loose_fingerprint`, `normalize(title)`, `normalize(company)` and `normalize_location(location)` as literals. A second parametrized test pins the `is_coarse_location` table.
- [ ] Add `test_builtin_lists_frozen`. It pins `len(ABBREVIATIONS) == 16`, the exact key list in order, `_COARSE_LOCATION_TOKENS` as a literal frozenset, and `_LOC_TRAILING_COUNTRY_RE.pattern` as a literal string. It carries a comment: "changing any built-in re-hashes every stored job; see AGENTS.md Two-Tier Dedup".

**Verification:** `uv run pytest tests/test_cleaning_golden.py -q`. Expect all tests to pass on unmodified code.

**Commit:** `test(cleaning): pin fingerprint golden values before #1168`

### Task 2: characterization tests for adapter parameters

**Files:** `tests/test_jobs_api14_adapter.py`, `tests/test_jobs_api14_indeed_adapter.py`, `tests/test_jobs_api14_bing_adapter.py`.

**Steps**
- [ ] `test_params_default_exact` in each file. LinkedIn: `JobsApi14Adapter()._params("q", "week", "Anytown, ST")` equals the full dict from `jobs_api14.py:203-210` as written today, with keys `query`, `location`, `datePosted`, `employmentTypes`, `experienceLevels`. Indeed and Bing: the full dict from `jobs_api14_indeed.py:178-183` and `jobs_api14_bing.py:220-225`.

**Verification:** `uv run pytest tests/test_jobs_api14_adapter.py tests/test_jobs_api14_indeed_adapter.py tests/test_jobs_api14_bing_adapter.py -q`. Expect a pass on unmodified code.

**Commit:** `test(adapters): pin jobs-api14 request parameters before #1168`

### Task 3: `findajob.search_settings` loader

**Files:** create `src/findajob/search_settings.py` and `tests/test_search_settings.py`. Modify `tests/conftest.py`. Create the empty marker path `tests/fixtures/search_settings.absent.yaml`: it must NOT exist; only reference it as a path.

**Steps (failing test first)**
- [ ] In `tests/conftest.py`, add an autouse fixture `_search_settings_absent`, modelled on `_location_gate_off` (`tests/conftest.py:92-104`). It monkeypatches `search_settings._SETTINGS_PATH` to `FIXTURES / "search_settings.absent.yaml"` and calls `search_settings._reset_cache()` before and after. This stops a developer's own config file from changing matching keys anywhere in the suite.
- [ ] Tests, each pointing `_SETTINGS_PATH` at a tmp file:
  - absent, empty and comment-only files give `DEFAULT`;
  - a full valid file is parsed;
  - `experience_levels: []` gives `()`;
  - `country: "USA"` is skipped with an event and the default is kept;
  - a list given as a string is skipped;
  - abbreviation key `"r n"` is skipped;
  - a non-mapping top level gives `DEFAULT` plus `search_settings_unreadable`;
  - bad YAML gives the same;
  - events fire once per version: two `load()` calls log one event, and a rewrite logs again;
  - a rewrite of the same length within the same mtime is picked up after `_reset_cache()` (documents the cache key).

  Capture events by monkeypatching `search_settings.log_event`.
- [ ] Implement to the contract above. Docstring states: no file means today's behaviour; added entries re-key matching for new jobs only; malformed file means defaults (Decision F1).

**Verification:** `uv run pytest tests/test_search_settings.py -q`, then `uv run pytest tests/test_cleaning_golden.py -q` (still passes).

**Commit:** `feat(config): optional config/search_settings.yaml loader (#1168)`

### Task 4: adapters read `country`, `experience_levels` and `employment_types`

**Files:** `src/findajob/fetchers/adapters/jobs_api14.py`, `jobs_api14_indeed.py`, `jobs_api14_bing.py`, and their three test files.

**Steps (failing test first)**
- [ ] Tests:
  - with a file setting `country: ca`, Indeed and Bing `_params` carry `countryCode == "ca"`;
  - LinkedIn with `experience_levels: [director]` sends `"director"`;
  - with `[]`, the `experienceLevels` key is absent; the same for `employment_types` (E1);
  - the Task 2 exact-dict tests still pass unchanged (no file).
- [ ] Implement. Read `search_settings.load()` inside `_params`:
  - LinkedIn: `"experienceLevels": ";".join(levels)` only when `levels` is non-empty, and the same rule for `employmentTypes`.
  - Indeed and Bing: `"countryCode": settings.country`.
- [ ] Reword the docstring at `jobs_api14_indeed.py:8` and the comments at `jobs_api14_indeed.py:176` and `jobs_api14_bing.py:215` to "countryCode from config/search_settings.yaml (default us)".
- [ ] Do NOT touch `jsearch.py` (see the #1095 note).

**Verification:** the three adapter test files, plus `grep -rniE 'systemd|midSenior|countryCode' src`. Expect exactly:
- the `"countryCode": settings.country` lines in the Indeed and Bing adapters, plus reworded comments that name the config file;
- one `midSenior` line, the `_DEFAULT_EXPERIENCE_LEVELS` fallback in `search_settings.py` (Decision A1);
- no `systemd` hit.

**Commit:** `feat(adapters): search country and seniority from config/search_settings.yaml (#1168)`

### Task 5: matching extras in `cleaning.py`

**Files:** `src/findajob/cleaning.py`, `tests/test_cleaning_golden.py`, `tests/test_cleaning.py`.

**Steps (failing test first)**
- [ ] Golden variants in `tests/test_cleaning_golden.py`: rerun the whole golden table and the coarse table with the settings file pointed at each of these, and assert identical literals:
  - (a) an empty file;
  - (b) a comment-only file;
  - (c) a file with only a `search:` section;
  - (d) a file with `duplicate_matching:` keys holding empty lists and maps;
  - (e) an unreadable file (F1).
- [ ] Opt-in tests in `tests/test_cleaning.py`:
  - `extra_abbreviations: {coord: coordinator}` makes `normalize("Program Coord")` equal `normalize("Program Coordinator")`;
  - golden rows without the token keep their literal hashes (blast radius);
  - a built-in token (`dir: directory`) is skipped with an event, and `normalize("Dir of Sales")` is unchanged;
  - `extra_country_level_places: [Germany]` makes `is_coarse_location("Germany")` and `is_coarse_location("germany ")` true, while `"Berlin, Germany"` stays false;
  - every row of the golden coarse table keeps its value under that file;
  - a file containing an `extra_trailing_countries` key is ignored for that key and logs `search_settings_entry_skipped` (unknown key; Decision C2).
- [ ] Rule 2 guard (`tests/test_cleaning.py`): `inspect.getsource(findajob.location_gate)` contains neither `search_settings` nor `cleaning`. `git diff origin/main -- src/findajob/location_gate.py` stays empty.
- [ ] Implement to the contract, keeping the built-in loop byte-identical. Reword the comment at `cleaning.py:49-53` to be neutral, e.g. "acceptable when remote roles are not split by country; an instance that needs the split adds no coarse places". Add a comment above `ABBREVIATIONS` saying the list is frozen and why.

**Verification:** `uv run pytest tests/test_cleaning_golden.py tests/test_cleaning.py tests/test_triage_dedup_tier2.py tests/test_ingest.py -q`.

**Commit:** `feat(cleaning): per-instance additions to duplicate-matching lists, built-ins frozen (#1168)`

### Task 6: extra staffing firms

**Files:** `src/findajob/classification.py`, `tests/test_classification.py`.

**Steps (failing test first)**
- [ ] Tests:
  - with no file, the existing parametrized cases in `tests/test_classification.py:45-64` and `tests/test_utils.py:126-164` are unchanged;
  - `extra_staffing_firms: ["Example Staffing"]` makes `is_aggregator_company("example staffing group")` true;
  - blank entries are skipped.
- [ ] Implement. Fix the stale comment at `classification.py:50-54` to name only the ingest-time caller (`triage/orchestrator.py:339`).

**Verification:** `uv run pytest tests/test_classification.py tests/test_utils.py -q`.

**Commit:** `feat(classification): per-instance staffing-firm names (#1168)`

### Task 7: config surfaces

**Files:**
- `src/findajob/web/config_files.py`, `tests/test_web_config_files_allowlist.py`;
- `.gitignore`;
- `config/search_settings.yaml.example` (new);
- `src/findajob/metrics/config_changes.py`, `tests/test_config_drift_detector.py`.

**Steps (failing test first)**
- [ ] Add `config/search_settings.yaml` to the allowlisted params in `tests/test_web_config_files_allowlist.py:40`. Assert `_LEVERS["search_settings"] == "config/search_settings.yaml"`. Assert `config_seed._SEED_PAIRS` does not name it.
- [ ] Add the allowlist entry under "Search config" with a `# #1168` comment. Add the `.gitignore` line next to `config/critique_theme_stopwords.yaml` (`.gitignore:68`). Add the lever.
- [ ] Write `config/search_settings.yaml.example` with the plain-language header below. Copying it unchanged must give today's behaviour, because every value shown is the default. Add a test that loads the `.example` through `search_settings` and asserts it equals `DEFAULT` apart from `version`.

**Verification:** `uv run pytest tests/test_web_config_files_allowlist.py tests/test_config_drift_detector.py tests/test_config_seed.py tests/test_search_settings.py -q`.

**Commit:** `feat(config): search_settings.yaml in /config/ editor, example and change history (#1168)`

### Task 8: HN hiring-post signal (Decision D1)

**Files:** `src/findajob/fetchers/adapters/hn_firebase.py` (comment only).

**Steps**
- [ ] Above the `signals` list at `hn_firebase.py:229-230`, add a comment. It should say:
  - the list decides whether a top-level comment in an HN hiring thread is a job post, and needs two hits;
  - `engineer` is one signal on a tech-heavy board, not a title filter;
  - findajob never filters titles by field words;
  - changing the list changes which posts this source ingests.

**Verification:** `uv run pytest tests/test_hn_firebase_adapter.py -q`. The existing tests at `:117-127` must pass unchanged.

**Commit:** `docs(hn): explain the hiring-post signal list (#1168)`

### Task 9: host-neutral examples and comments

**Files:**
- `ops/compose.yaml.example`, `ops/stack.env.example`;
- `src/findajob/discoverer/writer.py`, `src/findajob/web/verify_auth.py`;
- `tests/test_ops_examples.py` (new).

**Steps (failing test first)**
- [ ] `tests/test_ops_examples.py`:
  - no file in `ops/*.example`, `config/*.example` or `data/.env.example` matches `(^|[^\w.])/(opt|home|srv|mnt|Users)/`. In-container `/app/...` paths are allowed;
  - none of those files contains the stack-manager product name;
  - `ops/compose.yaml.example` contains `${FINDAJOB_TZ:-UTC}`;
  - `ops/stack.env.example` contains `FINDAJOB_TZ=UTC`.
- [ ] Edits:
  - `compose.yaml.example:2-3`: "Copy to your stack directory as `<stack-dir>/compose.yaml` and edit the adjacent `.env`."
  - `compose.yaml.example:21`: default `UTC`.
  - `stack.env.example:2`: "Copy to `<stack-dir>/.env`. Docker Compose reads it automatically."
  - `stack.env.example:16-17`: the example list may stay; value `UTC`.
  - `stack.env.example:20`: "…so bind-mounted files stay editable on the host."
  - `writer.py:22-25`: end the sentence at "…even when the writer ran as a different user (e.g., a manual `docker exec` as root)", with no user name.
  - `verify_auth.py:20`: "`cd <stack-dir> && docker compose down`".
- [ ] Check `scripts/test_container_integration.sh:160-185`. It sets its own `TZ` and needs no change; say so in the PR.

**Verification:** `uv run pytest tests/test_ops_examples.py tests/test_render_crontab.py -q`. Then `grep -rn "America/New_York" ops`: expect a hit only in the example list on `stack.env.example:16`.

**Commit:** `chore(ops): neutral stack path and UTC default in examples (#1168)`

### Task 10: documentation

Use the file list in Documentation Impact below. No tests. Commit: `docs: search_settings.yaml and neutral examples (#1168)`.

## The plain-language header for `config/search_settings.yaml.example`

```yaml
# config/search_settings.yaml — optional. Edit it at /config/.
# With no file, findajob searches and matches jobs exactly as it always has.
#
# search — what the LinkedIn, Indeed and Bing job searches ask for.
#   country            two-letter country code the Indeed and Bing searches use (default: us)
#   experience_levels  seniority levels for the LinkedIn search, spelled as the job
#                      service spells them (default: midSenior, director).
#                      [] asks for every level.
#   employment_types   job types for the LinkedIn search (default: fulltime).
#                      [] asks for every type.
#
# duplicate_matching — findajob spots the same job posted twice by comparing the
# title, company and place after spelling out common short forms. These lists ADD
# to the built-in ones; they cannot remove or change a built-in.
#   Changing them changes how jobs are compared from the next run on. Jobs already
#   on your board keep the old comparison, so a job you already have may show up
#   once more if it is posted again under a different link.
#   extra_abbreviations         short form -> words, e.g.  coord: coordinator
#                                                         rn: registered nurse
#                                                         acct: accountant
#   extra_country_level_places  places as broad as a country, e.g. germany, australia.
#                               A posting there is matched with the same job elsewhere.
#
# extra_staffing_firms — postings whose company name starts with one of these are
# skipped, because the real employer is hidden.

search:
  country: us
  experience_levels: [midSenior, director]
  employment_types: [fulltime]
duplicate_matching:
  extra_abbreviations: {}
  extra_country_level_places: []
extra_staffing_firms: []
```

No other UI text changes. The `/config/` editor lists the file by name, as it does the other optional files.

## Golden-test specification

- **Source of truth:** `src/findajob/cleaning.py` at `origin/main` `1617123`, captured with the Task 1 snippet. The values below were computed that way during planning; the implementer re-captures them and stops on any mismatch.
- **Assertions per row:** `fingerprint(t, c, l)`, `loose_fingerprint(t, c)`, `normalize(t)`, `normalize(c)` and `normalize_location(l)`.
- **When the test must pass:**
  - Task 1: on unmodified code;
  - after Task 5: with no file, plus variants (a)–(e) in Task 5;
  - in CI.

| title | company | location | fingerprint | loose_fingerprint | normalize(title) | normalize_location |
|---|---|---|---|---|---|---|
| `Sr. Mgr, Ops` | `Example Health Partners` | `Springfield, IL (Hybrid)` | `32147711e57c2279` | `dc6c81301a6f4a9d` | `senior manager operations` | `springfield il` |
| `Jr Dir of Mfg` | `Acme Widgets Inc.` | `Remote, US` | `57b6f705fdfd0251` | `e1bcf24fa76cca6c` | `junior director of manufacturing` | `remote` |
| `SVP Eng` | `Northwind Traders` | `Toronto, Canada` | `ca2ed5573aa9a306` | `078fd3913c3112c8` | `senior vice president engineer` | `toronto` |
| `VP, HW & SW Engr` | `Contoso Ltd` | `United States` | `268dd49a373f71d6` | `8edac6fbbac98960` | `vice president hardware software engineer` | `united states` |
| `TPM - DC Infra` | `Fabrikam` | `` | `94ec05bf04b0f6b1` | `fefd8ebde47287e1` | `technical program manager data center infrastructure` | `` |
| `Pgm Coordinator` | `Riverside School District` | `London, United Kingdom` | `defda4099c0052a5` | `3ad21135016cea5b` | `program coordinator` | `london` |
| `Registered Nurse (RN) ICU` | `Example Medical Center` | `Austin, TX, USA` | `049740216e5bbe65` | `e06e1361978470fc` | `registered nurse rn icu` | `austin tx` |
| `Clinical Social Worker` | `Community Services Org` | `Remote` | `8992397cb9b6a201` | `7feb8f8f9a4996ab` | `clinical social worker` | `remote` |
| `High School Math Teacher` | `Lakeside Unified` | `Portland, OR (On-site)` | `f3562d3ba56f2bf8` | `01306508e84ea120` | `high school math teacher` | `portland or` |
| `Sous Chef` | `Bistro Example` | `Berlin, Germany` | `fbc2dcbe01f4c8bb` | `89fecb1821fb17a5` | `sous chef` | `berlin germany` |
| `Électricien de maintenance` | `Société Exemple` | `Lyon, France` | `b19c58f2de8e22d1` | `3f6fbcdafaf4551a` | `lectricien de maintenance` | `lyon france` |
| `Senior Accountant` | `Example CPA LLP` | `EU` | `4235dc77247ed2c3` | `63e558e958c1927f` | `senior accountant` | `eu` |
| `Policy Analyst` | `Example Ops Collective` | `Washington, DC` | `1d9919510c0d1e89` | `b71c747f5c1b8c5f` | `policy analyst` | `washington data center` |
| `Mgr. of Volunteer Programs` | `` | `Leeds, UK` | `309ed16052d276d3` | `63c470d357a3e19a` | `manager of volunteer programs` | `leeds` |
| `Dir. Eng. Infra.` | `Example Mfg Co` | `Denver, CO, United States` | `ba328ea9ed8a3804` | `18bd431898f9bd95` | `director engineer infrastructure` | `denver co` |
| `Warehouse Associate` | `Example Logistics` | `Reno, NV (Remote)` | `601a1f9f44549b2c` | `fb92622cadd44c0a` | `warehouse associate` | `reno nv` |

- **Pinned `normalize(company)` values to include:**
  - `Acme Widgets Inc.` → `acme widgets inc`
  - `Société Exemple` → `soci t exemple`
  - `Example Ops Collective` → `example operations collective`
  - `Example Mfg Co` → `example manufacturing co`
  - `` → ``
  - every other company is its lowercase form

  Re-capture the 14th and 15th `normalize(title)` values with the snippet; they were not printed during planning.

**`is_coarse_location` table, all pinned:**
- **True:** `""`, `US`, `usa`, `United States`, `Canada`, `UK`, `United Kingdom`, `EU`, `Europe`, `Remote`, `Remote (Remote)`, `Remote, Canada`.
- **False:** `Germany`, `Berlin, Germany`, `Barstow, TX`, `Worldwide`, `India`, `Remote - India`.

## Scorer and materials inputs: trace result

**Result: zero change to scorer or materials inputs under the default setup.** One adjacent item would change scorer input and is left out (follow-up 1).

- **Scorer prompt.** `score_job` builds its prompt from the stored row's `title`, `company`, `location` and JD (`src/findajob/scoring.py:161-217`). The caller passes `row["title"]`, `row["company"]` and `row["location"]` from the database (`src/findajob/triage/orchestrator.py:564-575`).
  - Stored title and company are `clean_title` / `clean_company` output, never `normalize` output. The adapters import only those two (e.g. `jobs_api14.py:12`).
  - The target-locations block comes from `location_gate.target_lines` (`scoring.py:18,206-209`). The feedback block reads raw `feedback_log` titles (`scoring.py:83-103`).
- **Prefilter and location gate.** `scorer_prefilter.py` does not import `cleaning`. `location_gate.py` imports only `audit` and `paths` (`location_gate.py:55-56`). Neither is touched.
- **Where `normalize` and fingerprints are used:** dedup keys and comparisons only.
  - `orchestrator.py:140-168` (title swap), `:350-369` (both tiers), `:426-458` (company swap), `:502-515` (advanced-stage repost check);
  - `ingest.py:151-161`, `speculative/approver.py:78`, `scripts/backfill_linkedin_titles.py:89-101`;
  - the board's company-history column (`web/company_history.py:38`, used by `web/routes/board.py:267,579,1072,1164` and `board_actions.py:296`), display only, never sent to a model.
- **Indirect path into the learning loop.** Dedup sets `dupe_of`. The shadow loop and outcomes read only rows with an empty `dupe_of` (`scoring_loop.py:624`, `outcomes.py:39`).
  - With no file, hashes are identical (golden test), so `dupe_of` is assigned identically and the loop's input set is unchanged.
  - With added matching entries, an operator can change which reposts are marked duplicate on their own stack. That is documented as an opt-in consequence.
- **Staffing-firm skip** runs before insert (`orchestrator.py:339-347`). With no file the skipped set is unchanged; with added names, fewer rows reach the scorer, which is the intended opt-in effect. No surviving job's input changes.
- **Adapter parameters** decide which postings are fetched, not what any posting contains. With no file the requests are identical (Task 2 tests).
- **Materials and prep.** These read the stored title, company and JD from the database (AGENTS.md "JD at Prep Time"). Nothing under `src/findajob/prep/` imports `cleaning` or `classification`.
- **Left out because it would change scorer input:** `clean_company`'s trailing-country split (`cleaning.py:132-142`) handles US/Canada/UK only, and its output is the stored company name that the scorer and materials read. Making it neutral is follow-up 1, to be measured like the #1153 split.

## Note to post on #1095 (draft)

> #1168 leaves `src/findajob/fetchers/adapters/jsearch.py` as it is, including its hard-coded `"country": "us"` (`jsearch.py:206`). Once this issue unregisters `JSearchAdapter`, that line is unreachable: `iter_configured_adapters()` only runs registered classes. Until then it is reachable only on stacks that still list `jsearch`, and those stacks already get a 403 on every run because the listing no longer accepts subscriptions, so changing the country there would have no effect. #1168 adds `config/search_settings.yaml` with a `search.country` key, read by the jobs-api14 Indeed and Bing adapters. If JSearch is ever re-registered, its `_params` should read `search_settings.load().country` the same way. Please mention that in the module docstring this issue adds.

**Meanwhile (#1095 not landed):** JSearch stays registered and in `_DEFAULT_ACTIVE_SOURCES` (`registry.py:34,67-75`). Stacks that run it keep sending `country=us`, exactly as today. The `countryCode` acceptance grep does not match `jsearch.py`.

## Documentation Impact

- **`docs/operations/config-reference.md`**
  - New section `## config/search_settings.yaml`: what each key does, defaults, the "adds only, cannot remove a built-in" rule, the "changes how jobs are compared from the next run; jobs already on your board keep the old comparison" warning, and the malformed-file behaviour (F1). It also notes that the Indeed and Bing searches use `search.country`, while the location list still comes from `target_locations.txt`, and that the location gate does not read this file.
  - One row in "Other config files".
  - In the `target_locations.txt` "Fetching" paragraph, add: "The Indeed and Bing searches also send a country code; see `search_settings.yaml`."
  - Line 371: replace "your <stack-manager> stack's" with "your stack's".
  - The `data/.env` block is unchanged (no env var added).
- **`docs/troubleshooting.md`:** add `search_settings_unreadable` and `search_settings_entry_skipped`, next to the `location_gate_off` paragraph (`:83`).
- **`docs/getting-started/README.md:49`:** "default `America/New_York`" becomes "default `UTC`".
- **`docs/operations/install-docker.md`:** re-read lines 50-75 and change any wording that implies a US-East default. The stack-manager mention stays as an optional tool (`:10`, `:189`, `:425`).
- **`docs/architecture/file-map.md`**
  - Add `src/findajob/search_settings.py` and `config/search_settings.yaml`, in the config block near `:126-129`.
  - Update the `cleaning.py` line (`:17`) to "normalize/fingerprint with frozen built-in lists plus optional additions from config/search_settings.yaml".
- **`docs/architecture/models-and-paths.md:161`:** the job-ingestion row mentions that country and seniority come from `config/search_settings.yaml`.
- **`docs/architecture/data-ownership.md:10`:** add `search_settings.yaml` to the operator-curated `config/` list.
- **`AGENTS.md`, Two-Tier Dedup (`:174-185`):** add one sentence. "The built-in lists in `findajob.cleaning` (`ABBREVIATIONS`, `_COARSE_LOCATION_TOKENS`, `_LOC_TRAILING_COUNTRY_RE`) are frozen: changing one re-hashes every stored job. Per-instance additions go in `config/search_settings.yaml`, and `tests/test_cleaning_golden.py` pins the built-in hashes."
- **`CHANGELOG.md`:** an `[Unreleased]` entry (below).
- **In-code docstrings:** `search_settings.py` (new), `cleaning.py`, `classification.py`, the three adapter docstrings and comments, `hn_firebase.py`, `writer.py`, `verify_auth.py`.
- **Examples:** `config/search_settings.yaml.example` (new), `ops/compose.yaml.example`, `ops/stack.env.example`. `data/.env.example` is unchanged.
- **Specs:** none; no spec covers this area.
- **Issue comments after merge:** post the #1095 note. Note on #1112 that row L406 is resolved by this PR and that `generalization.md` no longer exists.
- **`migration-required`:** no label. There is no schema change, no required env key, and no renamed or moved config file. The new file is optional with a code default equal to today. Existing stacks keep their own copied `compose.yaml` and `.env`, so the template's timezone default reaches only new installs, and onboarding's `data/timezone` still wins (`ops/entrypoint.sh:137-146`).

**Proposed CHANGELOG line** (`### Added`):

- **Per-instance search country, seniority and matching lists** (#1168): a new optional `config/search_settings.yaml`, edited at `/config/`, sets the country the Indeed and Bing searches use, the seniority levels and job types the LinkedIn search asks for, and adds your own short forms, country-wide place names and staffing firms to the built-in lists used to spot repeat postings and skip recruiter listings. With no file, everything works exactly as before. The example `compose.yaml` and `.env` now use `<stack-dir>` and a `UTC` default timezone. No `migration-required`.

There is no Migration required bullet: no operator action is needed.

## Verification gate (before the PR opens)

- Focused tests:

  ```bash
  uv run pytest tests/test_cleaning_golden.py tests/test_cleaning.py tests/test_search_settings.py \
    tests/test_classification.py tests/test_utils.py tests/test_jobs_api14_adapter.py \
    tests/test_jobs_api14_indeed_adapter.py tests/test_jobs_api14_bing_adapter.py \
    tests/test_hn_firebase_adapter.py tests/test_web_config_files_allowlist.py \
    tests/test_config_drift_detector.py tests/test_config_seed.py tests/test_ops_examples.py \
    tests/test_triage_dedup_tier2.py tests/test_ingest.py tests/test_render_crontab.py -q
  ```

  All must pass.
- `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/` and `uv run mypy src/findajob/` must be clean.
- `git diff origin/main -- src/findajob/location_gate.py src/findajob/fetchers/adapters/jsearch.py src/findajob/scoring.py src/findajob/scorer_prefilter.py` must be empty.
- `grep -rniE 'systemd|midSenior|countryCode' src` gives exactly the lines listed in Task 4.
- `grep -rnE '/(opt|home|srv|mnt|Users)/' ops/*.example config/*.example data/.env.example` gives no output.
- The golden test passes with no file and with every Task 5 variant.
- CI's serial suite is the final gate.

## Self-review checklist

- **Coverage of the issue's scope:**

  | Issue item | Covered by |
  |---|---|
  | adapter country | Task 4 |
  | experienceLevels | Task 4 (and E1) |
  | jsearch | #1095 note |
  | abbreviations | Task 5 (B1) |
  | coarse tokens | Task 5 (trailing countries: C2, deferred) |
  | staffing list | Task 6 |
  | HN signal | Task 8 (D1) |
  | compose/env examples | Task 9 |
  | writer comment | Task 9 |
  | `fly.toml`, systemd | dropped (drift) |
  | acceptance grep | Task 4 verification |
  | no absolute paths in examples | Task 9 test |

- **Foreman rules:**
  - Rule 1: Tasks 1 and 5 golden test; B1; F1 documented.
  - Rule 2: location-gate guard in Task 5, and the coarse-table invariance test.
  - Rule 3: trace section, with `clean_company` split out.
  - Rule 4: #1095 note.
  - Rule 5: synthetic examples only; paths as `<worktree>` / `<stack-dir>`.
- **Placeholder scan:** no TBD/TODO. The two `normalize(title)` values not printed during planning are re-captured in Task 1 by command, not guessed.
- **Contract consistency:** `search_settings.load()`, `SearchSettings` field names, the YAML keys and the event names `search_settings_unreadable` / `search_settings_entry_skipped` are identical in Tasks 3–7, the example file and the docs.

## Follow-ups to file (generic issues)

1. Make `clean_company`'s trailing-country split field- and country-neutral. It changes the stored company, which the scorer and materials read, so it needs a before/after measurement (pattern of #1153).
2. Onboarding writes `config/search_settings.yaml` (country, seniority) from the interview answers, so new stacks get candidate-specific search settings without changing existing stacks.
3. Optional: a script to re-key stored jobs after an operator changes `duplicate_matching`. Only if duplicate reposts after such edits prove to be a real problem.
4. Only if Decision D2 is chosen: neutral HN hiring-post signals, with a count of ingested posts before and after.

### Critical Files for Implementation
- src/findajob/cleaning.py
- src/findajob/search_settings.py (new)
- src/findajob/fetchers/adapters/jobs_api14.py (plus jobs_api14_indeed.py and jobs_api14_bing.py)
- src/findajob/classification.py
- tests/test_cleaning_golden.py (new) and tests/conftest.py
