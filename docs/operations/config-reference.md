# Configuration

Reference for the files that configure one instance: the candidate's profile and resume, the job-search config, and the secrets. The candidate is whoever the instance searches for, the operator or a person the operator runs it for; "your" in the sections below means that candidate. Edit the files in the app (next section) or on disk under the stack's `state/` directory ([Path differences under Docker](#path-differences-under-docker)).

---

## Editing in the app

Two kinds of editor, both on the instance's web port. A changed file under `config/` is read on the next run, with no restart; the table below notes the exceptions.

- **`/config/`** is a raw text editor for an allowlist of files, grouped as Candidate context, Search config, Role prompts and Tool prompts. A save writes the file whole. A save also records a `config_changes` row for each file the change history tracks (the profile, the resume, the scorer and prep role prompts, and the main search-config files) whose content differs from its last recorded version. Role and tool prompts are re-seeded from the image on every container start, so an edit to them lasts until the next start. Gmail has its own page, `/config/gmail/`.
- **`/settings/*`** are structured pages for settings where a raw edit is easy to get wrong; each checks its input before it saves.

| Page | Edits |
|---|---|
| `/settings/models/` | the model each role calls |
| `/settings/free-mode/` | free mode on or off |
| `/settings/active-sources/` | which job sources run |
| `/settings/feed-urls/` | verifies `feed_urls.txt` (editing stays in `/config/`) |
| `/settings/excluded-employers/` | `excluded_employers.yaml` |
| `/settings/reject-reasons/` | `reject_reasons.yaml` |
| `/settings/spend-ceiling/` | `spend_ceiling.txt` |
| `/settings/timezone/` | `data/timezone` (applies after a restart) |
| `/settings/connections/` | `data/connections.csv` upload and removal |
| `/settings/gemini/` | `GEMINI_API_KEY` in `data/.env` |
| `/settings/backup/` | the backup download |

---

## candidate_context/profile.md

Your candidate profile. Injected directly into scoring, resume tailoring, cover letter, and outreach prompts. Not passed through RAG.

**Key sections to include:**
- Identity (name, location, email, LinkedIn)
- Target role (what kind of jobs you're looking for)
- What makes you unusual (2–3 sentences on your differentiated background)
- Core competencies
- Career summary
- Employer history (most recent first, with 1-line descriptions)
- Target companies (this is what drives the Tier 1 scoring boost)
- What to emphasize
- Things to avoid mentioning

**Target company list:** Put the target companies in a section headed `## Target Companies` or `## Target Companies / Organizations`. The `job_scorer` role reads the whole profile and finds the section by its meaning, not an exact heading, and scores an in-domain role at a listed company at least 6 (a profile exclusion or the location cap still wins). The company discoverer looks for a `##` heading named (in any case) `Target Companies / Organizations`, `Target Companies/Organizations`, `Target Companies` or `Target Organizations`, and treats its list as companies to exclude from new finds. Make the list explicit and unambiguous.

**Internally-branded team names:** If you have employer-specific programs or teams with ambiguous abbreviations, spell them out completely in the profile. Add an explanation line like:
```
Note: "XYZ Labs" = [full name and what it is] — not a geographic reference.
```

---

## candidate_context/master_resume.md

Your complete, unabridged resume in Markdown. This is the source of truth for the resume tailor — it will never invent experience not present here.

**Include everything:**
- All jobs, all date ranges, all titles
- All metrics you might want to use (even ones you'd normally leave off)
- All skills, certifications, education
- Contact info exactly as you want it to appear in tailored resumes

The resume tailor selects and reorders content from this file — it doesn't add content that isn't here.

Tailored resumes include your Education section whenever this file has one. To leave it off, say so in `profile.md` under `## Employer Formatting Rules` or `## Things to Avoid Mentioning`. When this file has no Education section, the tailored resume has none either: if the tailor adds one anyway with nothing but `[MISSING: ...]` flags in it, prep removes it and logs `resume_education_invented_removed`.

**Material that must never go on a submitted resume** — peer quotes, for example — can stay in this file for the cover letter, outreach and interview prep. Mark its section: put the words "not for submitted resumes" in the section's heading or on the first line under it, for example:

```markdown
## Selected Quotes
*(For interview prep, cover letters, and outreach — not for submitted resumes)*
```

The section runs to the next heading of the same or higher level, so its sub-sections are covered too. The resume tailor and the resume change report never see a marked section; the cover letter, outreach and interview prep still use it. As a second check, a tailored resume that contains six or more consecutive words from a marked section gets a red warning on its materials page and a "Fix before sending" item in its review checklist. A reworded version of marked text is not detected. The words anywhere else in the file mark nothing, and prep logs `master_resume_marker_unrecognized` when it finds them there. That includes a line directly under the file's title: it would cover the whole resume, so it is ignored.

---

## config/jsearch_queries.txt

> **Note:** `config/jsearch_queries.txt`, `config/feed_urls.txt`, and
> `candidate_context/linkedin-alerts.md` are now emitted by the
> onboarding interview (#283) based on your sub-phase 3g selection.
> Manual editing of these files remains supported — re-running
> onboarding overwrites them, but backs up the prior content under
> `.backups/{UTC-stamp}/`.

> **Which sources use this file.** The queries in this file are read by the
> three RapidAPI search adapters: `jobs-api14`, `jobs-api14-indeed` and
> `jobs-api14-bing`. They only run if their name is among the active
> sources. The onboarding picker writes `config/active_sources.txt` for new
> stacks; to turn a source on or off later, tick the checkbox at
> `/settings/active-sources/`. When `active_sources.txt` is absent before
> onboarding finishes, the default list applies:
> `jobs-api14`, `jobs-api14-indeed`, `greenhouse`, `ashby`, `lever` and
> `gmail`. After onboarding finishes, a missing `active_sources.txt` means
> no adapters run. A file that is present but lists no names (the Active
> sources page saved with nothing ticked, or onboarding with no source
> picked) means nothing is searched.

LinkedIn and Indeed search queries. One per line. Blank lines and `#` comments ignored.

**Critical rules:**
- 3–4 word natural phrases only
- Keyword-stuffed strings (5+ words) return zero LinkedIn results
- Test each query manually in LinkedIn before adding
- 8–12 queries is a good ceiling; more is diminishing returns

**Good examples:**
```
backend software engineer
clinical social worker
high school math teacher
hospital nurse manager
```

**Bad examples (too long, keyword-stuffed):**
```
senior backend software engineer Python cloud platform
licensed clinical social worker LCSW behavioral health outpatient
```

---

## config/feed_urls.txt

Career-board URLs — one per line, optionally followed by `  # Company Name`. Each
fetcher picks out the URLs on its own host; a bare slug with no URL is ignored.

| Board | URL form |
|---|---|
| Greenhouse | `https://boards.greenhouse.io/{slug}` |
| Lever | `https://jobs.lever.co/{slug}` |
| Ashby | `https://jobs.ashbyhq.com/{slug}` |
| Workday | `https://{tenant}.wd{N}.myworkdayjobs.com/{site}`, or with a language segment before the site (`/en-US/{site}`) |
| Gem | `https://jobs.gem.com/{slug}` |

Greenhouse, Lever and Ashby run by default. Workday and Gem boards are fetched only
once their source is ticked at `/settings/active-sources/`.

For a Greenhouse URL the pipeline fetches
`https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true`.

To find a company's board URL:
1. Go to their jobs page
2. Copy the URL when its host is one of those above
3. Test a Greenhouse slug: `curl https://boards-api.greenhouse.io/v1/boards/{slug}/jobs | head -c 200`

Companies on another applicant-tracking system have no feed here — use LinkedIn/Indeed search for them instead.

**findajob may rewrite a dead line by itself.** When a Greenhouse, Lever or Ashby board answers 404 on a triage
run, findajob looks for the company's new board on those three providers. It switches the line only when exactly one
live board carries the company's own name, and it keeps the line's `# Company` comment (a line with no comment gets
the provider's name for the company). A lookup in which any request gets no answer (a timeout, a 5xx, any status
but 200 and 404) changes nothing and is tried again on the next run, unless two boards already carry the company's
name: that is `ambiguous`, nothing is switched, and it is alerted. Each switch adds a `config_changes` row with
`changed_by='board_repair'` (lever `feed_urls`) and the next daily health check sends one `NOTE` naming the old and
the new address. To undo a switch, put the old line back: findajob does not repeat a switch you undid, and sends
one `WARN` for the dead board instead (unless another board verifies). A board findajob cannot repair (nothing
found, a name that does not match, two matches, or Workday and Gem, which have no address to look up) also gets one
`WARN`, once, and again only after the board has answered and died again, or its line was removed and later added
back. A board dead for 7 days or more whose latest lookup is still `unreachable` gets the `WARN` too.

**What the switch trusts.** findajob accepts a new board because the provider reports the company's name for it, and
the board's owner sets that name. Someone who registers a board under the same name on another provider, after the
old board died, could be switched to, and their postings would show under that company. This is the same trust
findajob places in a board address it guesses from a company name. The `NOTE` names every switch, and undoing it
sticks. Read the `NOTE`s and check that a moved board belongs to the company. The `NOTE` and `WARN` go to this
instance's `NTFY_TOPIC` and its in-app notifications, so whoever reads that topic is the one who sees them.

---

## config/target_locations.txt

Where the candidate can work — one place per line. Onboarding writes it from the
geography answer; edit it at `/config/`. Template: `config/target_locations.txt.example`.

```
Denver, CO
Boulder, CO
Remote
```

Accepted forms: `Remote`, `City, ST`, `City, Country` (country name in full),
`United States`. Blank lines and `#` comments are ignored.

The file has two uses:

1. **Fetching.** The RapidAPI feeds search these places. With no places
   listed, they search the whole United States. The Indeed and Bing searches also send a country code;
   see [`search_settings.yaml`](#configsearch_settingsyaml).
2. **Scoring (#1217).** The prefilter's location gate (`findajob.location_gate`)
   scores a posting 2, without an LLM call, when its location names a US state, a
   country or a non-US region (`EMEA`, `APAC`, …) that the file does not cover.
   The board shows Flag reason `location_mismatch`. The scorer prompt also gets the
   list, and the scorer caps an out-of-area role at 3.

The gate compares US states and countries, never cities (one exception, with no places
listed, is below), and every doubtful reading passes to the scorer. Because of this:

- A posting in a listed state but another city passes the gate. The scorer decides.
- A posting the gate cannot place passes: a city name alone (`Dublin`), `See posting`,
  blank, or a coarse value (`United States`, `Remote`).
- A world region (`Worldwide`, `Global`, `Anywhere`) passes. A region that covers the
  US (`Americas`, `North America`) passes when the list includes the US.
- A two-letter code is a US state only after a comma (`Austin, TX`) and only when the
  list includes the US. `LA` alone, `SF / LA` and `IN-OFFICE` name no state.
- A posting with several locations passes if any of them is covered. That includes the
  other places an Ashby, Lever, Workday or Gem board lists for the job (`jobs.other_locations`,
  #1637): the gate reads each place on its own and scores the job 2 only when none passes.
  findajob stores up to 200 other places for a job; a job whose list was longer
  passes, and so does one with a place name over 200 characters. The scorer prompt names them too.
- A remote posting passes if it is in a listed country. `Remote - India` against a
  US list scores 2.
- **A commute area that crosses a state line needs one line per state.** A metro on
  a state border with one line rejects postings on the other side of the border.
- A list with only `Remote` names no state or country, so the gate is off. Add a
  line for your country. A `United States` line lets any US state through.
- **A line in another form turns the gate off** — a city alone (`Bay Area`), a
  region (`Remote - Europe`), a province (`Vancouver, BC`), or `Anywhere`. The gate
  cannot know the whole area, so it does not guess. Triage logs one
  `location_gate_off` event in `logs/pipeline.jsonl` that names the line.

**With no places listed** (no file, an empty one, or only comments) the gate uses the
United States, the same default as the searches (#1475). The list itself stays empty, so
the scorer prompt names no target location. A posting that names a foreign place
still passes to the scorer when it may be in the US too:

- it names a US city from a short built-in list: `San Francisco, London, UK`;
- it offers another place the gate does not know, set apart by `/`, `;`, `|`, `&`, `+`, a
  bullet, a line break, "or" or "and": `Vancouver, Canada / Springfield`;
- another name follows a complete city and country: `London, United Kingdom, Springfield`.

A city that is not on the list and comes before the foreign place, with only a comma,
a dash, a colon or a bracket between them, is not noticed: `Springfield, London, UK` counts as the United Kingdom.
The list leaves out most names shared with places abroad, such as Portland. It never rejects a
posting, and it is not used when places are listed.

With no places listed, the gate stays off when the search country is not surely `us`:
`search.country` in [`search_settings.yaml`](#configsearch_settingsyaml) names another
country or is not a country code, the file cannot be read, its `search` part is not in the
expected form, or it names no country and has a key findajob does not know. The page for
this file at `/config/` says whether the gate runs.

The gate is always off when `FINDAJOB_LOCATION_GATE=off` is
set in `data/.env`. With the switch off, the scorer still gets the list and still
caps an out-of-area role at 3. Jobs scored before a change keep their scores until
they are re-scored (`scripts/rescore_all.py` applies the gate); new jobs get it from
the next triage run.

---

## config/search_settings.yaml

Optional. Edit it at `/config/`; template `config/search_settings.yaml.example`. With no file, findajob searches and compares jobs exactly as it always has: copying the template unchanged gives the same behaviour, because every value in it is the default. The file is not created for you.

```yaml
search:
  country: us
  experience_levels: [midSenior, director]
  employment_types: [fulltime]
duplicate_matching:
  extra_abbreviations: {}
  extra_country_level_places: []
extra_staffing_firms: []
```

| Key | Effect | Default |
|---|---|---|
| `search.country` | Two-letter country code (`us`, `ca`, `gb`) that the Indeed and Bing searches send. Put the code in quotes when it could read as yes/no: write `country: "no"` for Norway, because a bare `no` is read as false and skipped. | `us` |
| `search.experience_levels` | Seniority levels the LinkedIn search asks for, spelled as the job service spells them. `[]` sends no seniority filter, so every level comes back. | `midSenior`, `director` |
| `search.employment_types` | Job types the LinkedIn search asks for. `[]` sends no job-type filter. | `fulltime` |
| `duplicate_matching.extra_abbreviations` | Short form to words, for example `coord: coordinator`. The short form is one word of letters and digits. findajob spells it out before comparing titles, companies and places. | none |
| `duplicate_matching.extra_country_level_places` | Places as broad as a country, for example `germany`. A posting at such a place is matched with the same job anywhere else, as `United States` already is. A line such as `Berlin, Germany` stays a city and is not a country-level place. | none |
| `extra_staffing_firms` | Company names that start with one of these are skipped at triage, because the real employer is hidden. The entry is matched as the start of the name, so write the firm's full name: a short entry such as `the` would skip every company whose name starts with it. | none |

Rules:

- **The lists add, never remove.** The built-in short forms, country-level places and staffing firms stay in code. An entry that repeats a built-in short form is skipped, because changing a built-in would change how every stored job is compared. An entry whose short form is a word the built-ins spell out (for example `engineer`) is accepted, but it changes the comparison for every title that contains that word.
- **A change applies from the next run.** `findajob` reads the file again when it changes, with no restart. Jobs already on your board keep the comparison they were stored with, so a job you already have may be ingested once more if it is posted again under a different link. Added entries change the comparison only for titles, companies or places that contain them.
- **A list with entries, none of them valid, keeps the default.** `experience_levels: [Senior-Level]` does not widen the search to every level; only an empty list `[]` does.
- **An unreadable file turns the file off.** If the YAML cannot be parsed, or the top level is not a mapping, findajob uses the built-in defaults and logs `search_settings_unreadable` once. Jobs ingested while the file is broken are compared with the built-in lists only. A single bad entry is skipped on its own and logs `search_settings_entry_skipped`, as does a key the file does not know. See [troubleshooting](../troubleshooting.md).
- **Scope.** The Indeed and Bing searches take their country from `search.country`; the places they search still come from `target_locations.txt`. The location gate (`findajob.location_gate`) reads only `search.country`, and only when no places are listed (#1475). Changes to the file appear in the change history on `/config/`.

---

## config/target_companies.md

A tiered list of target employers; template `config/target_companies.md.example`. Only a `## Tier 1` section is read (the heading match ignores case, and text after `Tier 1` is allowed, as in `## Tier 1 — Active Focus`). Its bullets, or the first cell of each table row, become the names that the health check compares with job companies, by case-insensitive substring, to flag target-company jobs scored 3–6 in the last 7 days. Other sections are for the reader. The scorer does not read this file; it reads the target company list in `profile.md`. With no file or no `## Tier 1` section, the health check prints a warning and skips that check.

---

## Other config files

Other config files that no other section of this page covers. All are optional, and most have a `config/<name>.example` template in the repo. A missing file means the feature is off or its default applies.

| File | Read by | Edit in the app |
|---|---|---|
| `prefilter_rules.yaml` | Stage 1 title hard rejects, and the health check's overlap warning; see [config/prefilter_rules.yaml](#configprefilter_rulesyaml) | `/config/` |
| `in_domain_patterns.yaml` | Stage 2 of the prefilter: in-domain and poison title patterns for a job with no usable JD | `/config/` |
| `excluded_employers.yaml` | the prefilter's company rejection | `/settings/excluded-employers/`, `/config/` |
| `reject_reasons.yaml` | the reject-reason list, and which reasons the feedback analysis treats as title misses | `/settings/reject-reasons/` only |
| `spend_ceiling.txt` | the monthly LLM spend ceiling, in USD; `off` or no file means none | `/settings/spend-ceiling/`, `/config/` |
| `company_aliases.yaml` | the matcher that ties a rejection email to a job | `/config/` |
| `ranking_boost_terms.yaml` | the outreach contact ranker's domain boost | `/config/` |
| `title_signal_keywords.yaml` | the title keywords the feedback analysis tracks | `/config/` |
| `critique_theme_stopwords.yaml` | words the critique review leaves out of its recurring themes | `/config/` |
| `search_settings.yaml` | the country and seniority the job searches ask for, and extra entries for the duplicate-matching and staffing-firm lists; see [config/search_settings.yaml](#configsearch_settingsyaml) | `/config/` |
| `business_sector_employers_reference.md` | nothing at run time; onboarding writes it as a reference of employer categories | `/config/` |
| `companies_of_interest.txt` | the scorer's `company_tier` stamp (`findajob.tiers.resolve_tier`), one company name per line: an exact line match ignoring case gives `'tier1'`, else `'other'`, and `'unknown'` with no file. Nothing reads `company_tier` today | none; edit on disk |
| `algora_orgs.txt` | the `algora-bounties` source, one org slug per line; it runs only when ticked at `/settings/active-sources/` | none; edit on disk |
| `data/timezone` | the container's timezone, read at start | `/settings/timezone/` |

---

## config/prefilter_rules.yaml

The Stage 1 title rules: a job whose title matches one scores 1 with no LLM call. Patterns are regular expressions and ignore case. `config/prefilter_rules.yaml.example` shows the shape. A missing file means no title is rejected.

| Key | Holds | Applies to |
|---|---|---|
| `hard_rejects` | category → list of title patterns (the rules) | each rule rejects what it matches |
| `context_suppressors` | list of patterns | every rule: a matching title is not rejected |
| `rule_exceptions` | list of entries, each with `category`, `pattern` (the rule, as written under `hard_rejects`) and `except` (a list of patterns) | the one rule it names |

```yaml
rule_exceptions:
  - category: 'operator_added'
    pattern: '\bprogram\s+director\b'
    except:
      - '\bgrants?\b'
```

- A title that matches a rule's exception is not rejected by that rule. Any other rule that matches it still rejects it.
- findajob writes this key when you choose **Show only the ones like the good matches** on a flagged rule, and clears it with **Hide those jobs too**. You can also edit it by hand.
- Two entries for one rule merge. An entry for a rule that is not in the file does nothing. Removing a rule drops its entry, and a rule added again starts with none.
- A missing key in an entry, a wrong type or a pattern that does not compile makes the whole file unreadable, as a bad suppressor does.
- Other keys in an entry are ignored and kept when findajob rewrites the file. The log gets `rule_exceptions_unknown_key` with their names.
- **Rolling back the image.** A version without `rule_exceptions` loads the file, ignores the key and hides everything the rule matches. If that version then adds or removes a rule, the exceptions are lost; otherwise they work again after the next upgrade. Jobs already restored keep their scores.

---

## config/model_overrides.yaml

The model you chose for each role. `/settings/models/` writes it; do not edit it by hand, and it is not in the raw `/config/` editor. The file does not exist until your first save.

```yaml
overrides:
  some_role: vendor/model-id
```

A role not listed uses the `model:` line in its role file. `overrides: {}` means no overrides, and **Undo** on the page removes the role's entry; the file is never deleted. Every call reads it fresh, so a change applies to the next call without a restart. Rules for what the page accepts, the data-policy setting sent on every call (`provider.data_collection`, a request-body field), and the events are in [`docs/architecture/models-and-paths.md`](../architecture/models-and-paths.md#how-a-roles-model-is-resolved).

- **Written by the page.** Each save writes a temporary file `config/model_overrides.yaml.<random>.tmp` in the same directory and renames it over the real file, so a failed write leaves the old file whole. The file is mode `0600`. The directory must be writable by the user the container runs as; if it is not, the page says nothing was changed.
- **Gitignored and not in the image.** The image carries no copy and the entrypoint seeds none, so a container start or an image upgrade never overwrites or removes your choices.
- **Travels in backups.** `/settings/backup/` includes it with the rest of `config/`; the leftover `.tmp` file of an interrupted save is left out. A restore replaces `config/` with the backup's, so restoring a backup made before you chose a model, or one that holds no such file, puts every role back on its default.
- **Rolling back the image.** An image from before this file existed does not read it and runs every role on its default. The file stays on disk and applies again after you upgrade.
- **Unreadable file.** If the file cannot be read or parsed, every role uses its default, the page shows a banner, and `pipeline.jsonl` gets `model_overrides_unreadable`. The next save on the page replaces the file.
- **Provenance.** Each save or clear adds a `config_changes` row for the lever `model_overrides`.

---

## config/free_models.yaml

Shipped config: the vetted free models that free mode uses, one id per role. The image carries the file, and the entrypoint re-seeds it on every start and an in-app restore re-seeds it after the restore, so a local edit does not last and a new release brings an updated list. It is not in the raw `/config/` editor and not a place for your own choices; use `/settings/models/` for those.

```yaml
free_models:      # role -> the free model that role calls while free mode is on
  some_role: vendor/model-id:free
paid_only: [some_role]      # required roles with no usable free model
fallbacks:        # role -> a second free model, tried when the first is unavailable
  some_role: vendor/other-model-id:free
reasoning_off: [some_role]  # roles whose free call is sent with reasoning turned off
```

Every id must be a concrete `vendor/model:free` id. A router or alias id (`openrouter/free`, a `~` alias), a variant other than `:free` and a non-free id are refused when the file is read: that entry is skipped and `pipeline.jsonl` gets `free_model_refused`. A missing or unreadable file reads as an empty list, so no role resolves to a free id (`free_models_unreadable`). The file is read only while free mode is on. Which roles a launch needs, what happens to those with no free model and the rest of the rules: [`docs/architecture/models-and-paths.md`](../architecture/models-and-paths.md#free-mode).

---

## config/free_mode.yaml

The free-mode switch. `/settings/free-mode/` writes it; do not edit it by hand, and it is not in the raw `/config/` editor. The file does not exist until the first switch.

```yaml
enabled: false
```

`enabled: true` is on and anything else, including a missing, unreadable or malformed file, is off. While it is on, each role in `free_models.yaml` calls its free model ahead of your own choices in `config/model_overrides.yaml`, which free mode never changes. **Switch back to paid models** writes `enabled: false` and clears the daily-limit pause (`data/free_mode_pause.json`); the file is never deleted. Every call reads the file fresh, so a switch applies to the next call without a restart.

- **Written by the page.** Each switch writes a temporary file in the same directory and renames it over the real file, so a failed write leaves the old file whole. The file is mode `0600`, and the directory must be writable by the user the container runs as.
- **Gitignored and not in the image.** The image carries no copy and the entrypoint seeds none, so a container start or an image upgrade never resets your setting.
- **Travels in backups.** `/settings/backup/` includes it with the rest of `config/`. A restore replaces `config/` with the backup's, so restoring a backup that holds no such file turns free mode off.
- **Rolling back the image.** An image from before free mode does not read the file and runs every role on its paid model. The file stays on disk and applies again after you upgrade.
- **Provenance.** Each switch adds a `config_changes` row for the lever `free_mode`.

---

## config/search_pause.json

The search pause. `/settings/pause/` writes it; do not edit it by hand, and it is not in the raw `/config/` editor. The file does not exist while the search runs.

```json
{"paused_since": "2026-12-05T18:30:00+00:00"}
```

A file that is present means the search is paused; **Resume search** deletes it. While it is present the scheduled search, company discovery and the reminders and summaries skip their runs (`triage_skipped_paused` and the like in `logs/pipeline.jsonl`); the watchdog, rejection-email scanning and the health check keep running. A file that exists but cannot be read (bad JSON, a missing or future date, not a regular file) counts as paused with no date, and the morning health check WARNs about it, naming the file, each day until it is fixed. Remove it as the app user, or press Pause and then Resume on the page, to clear it.

- **Written only by the web.** Pause writes a temporary file and renames it over the real one, mode `0600`; the config directory must be writable by the container's user.
- **Gitignored and not in the image.** A container start or an image upgrade never changes it.
- **Travels in backups.** A restore replaces `config/` with the backup's, so a backup taken while paused restores paused and one with no file restores running; Next steps says which right after a restore that changes it.

## config/model_pricing.yaml

Shipped config: the rates of the models findajob calls outside OpenRouter. Today that is one, podcast audio (`findajob.llm.tts`, which calls Gemini directly). OpenRouter models have no entry: their prices come from OpenRouter's response and its public model list. The image carries the file, and the entrypoint re-seeds it on every start and an in-app restore re-seeds it after the restore, so a local edit does not last and a backup's older copy does not outlive the restore.

```yaml
direct_models:
  podcast_tts:
    name: Display name shown on /settings/models/
    provider: gemini
    model: id sent to the provider
    input_per_mtok: USD per million input tokens
    output_per_mtok: USD per million output tokens
```

Every entry holds those five fields; the strings must not be blank and each rate must be a finite number of 0 or more. A missing file, the old `default:`/`models:` shape, a missing entry or a bad field makes podcast generation fail with "Podcasts aren't available right now." before any request is sent, and the Models page shows the same sentence in its "Podcast voices" row. Cost for a podcast is computed from the token counts Gemini reports and these rates. The file is read on every call, so a change applies without a restart. Details: [`docs/architecture/models-and-paths.md`](../architecture/models-and-paths.md#models-called-outside-openrouter).

---

## config/paths.env

Binary path overrides for your platform. Only needed if your binaries are in non-standard locations.

```bash
PANDOC=/usr/bin/pandoc           # Linux default
```

Linux defaults are already built into `src/findajob/paths.py`. If everything is in the expected locations, you can skip this file.

This file describes the machine findajob runs on, so a restore never takes it from a backup: the instance keeps its own.

---

## Choosing your job-search service

During onboarding, **Section 3h** of the interview recommends jobs-api14 (LinkedIn) as
the RapidAPI feed. Other feeds are added or switched later at `/settings/active-sources/`.
`config/rapidapi_feeds.yaml` supplies the sign-up copy that the feed-config form shows
for each feed; its `classes:` table is validated on load but nothing acts on it.

At the end of the interview, the injector writes `config/active_sources.txt` with the
chosen adapter slug (e.g. `jobs-api14` or `jobs-api14-indeed`). The feed-config form at
`/onboarding/feed-config/{session_id}` then collects the per-feed API key and runs a
live connection test against every query in `config/jsearch_queries.txt`.

**To change your active source after onboarding:** visit `/onboarding/?mode=rerun`.
Section 3h re-runs the picker; the new choice overwrites `config/active_sources.txt`.
If you pick no source, the file is rewritten with no source names, so nothing is
searched until you tick a source at `/settings/active-sources/`. The earlier file
is kept under `.backups/{UTC-stamp}/`.

See `docs/getting-started/api-keys.md` for per-feed sign-up walkthroughs.

---

## data/.env

API keys and secrets. `data/.env.example` is the template. The block below also lists variables that file does not carry (`FINDAJOB_WATCHTOWER_HTTP_URL` and `FINDAJOB_WATCHTOWER_HTTP_TOKEN`, read by `findajob.web.watchtower`).

findajob loads only the settings it knows from this file: the ones in this section, the per-job `FINDAJOB_<JOB>_SCHEDULE` and `FINDAJOB_<JOB>_ENABLED` overrides, `FINDAJOB_TRIAGE_TIMEOUT`, `FINDAJOB_DETECT_REJECTIONS_TIMEOUT`, `FINDAJOB_INTERNAL_PORT` and `TZ`. The full list is `src/findajob/env_settings.py`. Any other line is skipped, and so is a schedule, on/off switch, timeout, port, time zone or Watchtower address findajob cannot use; the default then applies. The container log says at start-up which settings it skipped and never shows a value. A line whose name does not look like a setting is mentioned without its name, in case it is a pasted key. Put any other variable the container needs, such as `HTTPS_PROXY`, in the `environment:` block of `compose.yaml`.

```bash
OPENROUTER_API_KEY=sk-or-...
RAPIDAPI_KEY=...        # canonical key for all RapidAPI feeds (optional; set by onboarding picker)
# JOBS_API14_KEY=...   # legacy per-adapter fallback — still works; RAPIDAPI_KEY preferred (#414)
# FINDAJOB_RAPIDAPI_GUARD=on                 # off stops refusals; counting continues (default on; a blank value means the default) #1094
# FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE=yes   # no for a plan that stops at its quota instead of billing extra (default yes; blank = default) #1094
# FINDAJOB_RAPIDAPI_FLOOR_PERCENT=5          # share of the plan's monthly limit kept unused, an integer from 0 to 100 (default 5; blank = default) #1094
# FINDAJOB_RAPIDAPI_MONTHLY_LIMIT=           # the plan's monthly limit, a positive integer, used only when RapidAPI sends none (default unset, built-in 150; blank = unset) #1094
NTFY_TOPIC=your-topic-name
# GEMINI_API_KEY=...   # Google AI API key for podcast generation (optional; enables interview-prep podcasts #870)
# OPENROUTER_CREDIT_AMBER_USD=5   # AI credit counts as getting low below this (default $5); Spending marks the credit figure and Next steps shows a card  #665
# OPENROUTER_CREDIT_RED_USD=1     # AI credit counts as nearly gone below this (default $1)  #665
# FINDAJOB_WEB_URL=https://findajob.example   # the address you type into a browser to reach this instance; notification links, the Connect OpenRouter return address and the Gmail setup link use it (an http(s) address with no user info, query or fragment; unset or invalid keeps the request-derived return address) #1413
# FINDAJOB_GMAIL_LINK_ALLOW_HTTP=1                     # lets a Gmail setup link open over plain http; private networks only (default: https only) #1077
# FINDAJOB_WATCHTOWER_HTTP_URL=http://watchtower:8080  # Watchtower HTTP API base URL (optional; enables the "Update now" button on the Next steps update card #1017)
# FINDAJOB_WATCHTOWER_HTTP_TOKEN=...                   # Watchtower HTTP API token (optional; required with FINDAJOB_WATCHTOWER_HTTP_URL; no spaces: an unusable token logs watchtower_token_unusable)
# FINDAJOB_BRIEFING_READY_WINDOW_DAYS=14               # days a briefing waits for Write my application / Pass before the job returns to scored (default 14; 0 = never) #1222
# FINDAJOB_LOCATION_GATE=off                           # turns the scoring location gate off and keeps config/target_locations.txt (default on; with no places listed it uses the United States) #1217 #1475
# FINDAJOB_LEARNED_ADJUSTMENT=on                       # shadow (default): the learning trial records what it would score and changes nothing; on: it lowers scores; off: it stops and puts lowered scores back (any other value counts as off and logs learned_adjustment_invalid; restart after a change) #1337 #1391
# FINDAJOB_CLASSIC_PAGES=1                            # temporary rollback switch: the old home, board and materials pages render at their own addresses instead of redirecting to the new pages (default off; #1407 removes it) #1406
```

The four `FINDAJOB_RAPIDAPI_*` settings (#1094) set the RapidAPI quota guard (see [`models-and-paths.md`](../architecture/models-and-paths.md#rapidapi-quota-guard)). A blank value means the default, the same as an unset variable. A value findajob cannot read falls back to that setting's safe default and logs `rapidapi_quota_setting_invalid` (`setting`, `value`) once per process. Only `FINDAJOB_RAPIDAPI_GUARD=off` turns refusals off; no other value, readable or not, does. With the guard off findajob still counts requests, so the usage events stay accurate.

`FINDAJOB_GMAIL_LINK_ALLOW_HTTP` (#1077) applies to the Gmail setup link (see [Setting up Gmail for someone else](../getting-started/gmail.md#setting-up-gmail-for-someone-else)). By default the link page opens only over https, and the panel at `/config/gmail/` does not create a link whose address starts with `http://`. Set it to `1`, `true` or `yes`, and restart findajob, to allow http. Do it only when the owner is on the same private network, because their app password then crosses the network unencrypted. The panel shows a warning while it is on. Unset or any other value keeps the https rule.

`FINDAJOB_CLASSIC_PAGES` (#1406) is a temporary rollback switch. By default the old home, board and materials pages answer a page request with a redirect to the redesigned page (Next steps, or All jobs with the matching view, or the job page). Set it to `1` and restart findajob, and each old page renders again at its own address. Then open `/board/dashboard` for the board or `/materials/` for the drafts; the top bar does not link to them. Any other value, or unset, keeps the redirects. Pages and fragments that the new pages still use are not redirected. The switch and the old pages are removed in #1407.

`FINDAJOB_LEARNED_ADJUSTMENT` (#1337, #1391) sets what the learning trial does with a would-score. `shadow` (the default, also an empty value) records it and changes no score, so an upgrade alone changes nothing. `on` applies it: a job that looks like jobs you passed on is ranked lower, shows the tag `Ranked lower: looks like jobs you passed on` and offers a `No, this one's fine` button. After a web action that changes the trial's evidence (Undo Pass, a changed reject reason, "No, this one's fine", re-adding a job you passed on, or saving the reject-reasons page), the tap answers at once and the other jobs' scores catch up a short time later. During an in-app restore the re-rank waits and runs after it. `off` skips the pass and puts any lowered score back. Set it in `data/.env` and **restart the stack**, then wait for the app to answer and run `python -m findajob.web.verify_auth` inside the running container once, as in [Verify after every start](internet-exposure.md#verify-after-every-start) (if it exits non-zero, take the stack down). The web process reads the file only when it starts, while the scheduled jobs and scripts read it on every run, so without a restart the two disagree about the mode (the tag still follows each job's own row). A job whose company is in the profile's Target Companies section is never lowered below 6. A job you acted on while it was lowered (moved past `scored`, or tapped "No, this one's fine") keeps its score; it is not raised or lowered by a later pass. One tap of "No, this one's fine" reaches further than its own job: it counts like moving that job forward, so it usually also puts back the other jobs that were lowered for having a similar title, and it outweighs many similar jobs you passed on. Undoing a pass on a similar job works a little at a time: a lowered job comes back only as far as the other jobs you passed on still allow. The Tier 1 floor cannot change how many jobs each way scores right in `docs/evals.md`. The only count on that page it can change is the target-title "Scored lower (by any amount)" count, and it can only reduce it. The published run (2026-12-17) includes the floor.

**Rolling back from `on`.** An image from before `on` existed reads `on` as an unknown value, counts it as `off` and does not put lowered scores back, which would leave lowered jobs with no tag and no undo. So roll back in this order:

1. Set `FINDAJOB_LEARNED_ADJUSTMENT=off` in `data/.env`.
2. Restart the stack. Wait for the app to answer, then run `python -m findajob.web.verify_auth` inside the running container once, as in [Verify after every start](internet-exposure.md#verify-after-every-start). If it exits non-zero, take the stack down.
3. Run `docker compose exec -u 1000 scheduler python3 scripts/recompute_learned_scores.py` (see [`scripts.md`](../architecture/scripts.md#recompute_learned_scorespy)) and check that it prints `Still ranked lower: 0`. In `off` it needs neither the profile nor valid reject-reason scopes. If it does not print 0, stop and do not swap the image.
4. Swap the image tag and bring the stack up again.
5. Wait for the app to answer again, then run `python -m findajob.web.verify_auth` inside the running container once, the same way. If it exits non-zero, take the stack down.

Run `verify_auth` after every restart or `up -d` in this sequence, not only the last one.

Protect this file: `chmod 600 data/.env`

Design details for the in-app onboarding interview live in operator-private notes.

Every LLM call goes through `findajob.llm.openrouter.complete()`. The
wrapper writes a `cost_log` row per call with `cost_usd` populated directly
from OpenRouter's `response.usage.cost` — no heuristic, no calibration. LLM
access uses the single `OPENROUTER_API_KEY` credential, with one exception:
podcast text-to-speech (`findajob.llm.tts`) calls Gemini directly with
`GEMINI_API_KEY`.

---

## Path differences under Docker

When running from the `ghcr.io/brockamer/findajob` image, user-editable files
live under your stack's `state/` directory rather than the repo root.
The pipeline itself sees them at `/app/…` inside the container via bind mounts:

| What | Native host path | Docker host path | In-container path |
|---|---|---|---|
| API keys | `data/.env` | `state/data/.env` | `/app/data/.env` |
| Personal config | `config/*.yaml\|.txt\|.json` | `state/config/*` | `/app/config/*` |
| Candidate profile | `candidate_context/profile.md` | `state/candidate_context/profile.md` | `/app/candidate_context/profile.md` |

`JSP_BUNDLED_CONFIG` names the directory that holds the image's shipped config. It defaults to `/opt/findajob/bundled-config`, where the image puts it, and is normally unset. An in-app restore copies that directory over `config/` (the same copy the entrypoint makes at start), and does nothing when the directory does not exist, as on a source checkout. Set the variable only to point a test at another directory.

Where this doc says "edit `data/.env`" or "place file in `config/`," Docker
users should substitute the corresponding `state/…` path on the host. Content
and format are identical.

---

## CLAUDE.local.md

Personal context for Claude Code sessions. Created from `CLAUDE.local.md.example`. Never committed to git.

Include:
- Your name and a brief bio
- Platform-specific tool paths (so Claude Code doesn't give you wrong commands)
- Your ntfy topic
- Any project-specific abbreviations that Claude might misinterpret
- Your personal target company list

Claude Code loads `CLAUDE.local.md` from the repo root alongside `CLAUDE.md`.

---

## Voice Samples

Place writing samples in `candidate_context/voice_samples/` as `.md` or `.txt` files (files named `README*` are skipped). The cover letter writer and the outreach drafter read them for voice calibration.

Good samples:
- Cover letters you've written and sent
- Application essays
- Professional blog posts or emails that sound like you

Add 3–5 minimum. Don't overthink the naming.

---

## data/connections.csv (optional)

A LinkedIn connections export used to match warm contacts at target companies and
generate outreach drafts during prep.

- **Optional.** If the file is absent, `find_contacts()` returns no matches silently
  — no error is logged and prep runs normally without the outreach step.
- To enable, export your LinkedIn connections via **Settings → Data privacy → Get a
  copy of your data → Connections** on LinkedIn, then save the resulting CSV to
  `data/connections.csv`. Onboarding's LinkedIn step walks the same procedure
  inside the in-app flow.

---

## Pre-commit PII hook (strongly recommended)

This repo is public and domain-agnostic. A local pre-commit hook
blocks accidental commits of personal identifiers (your name, employer history, ntfy topic, etc.).

The hook lives at `.git/hooks/pre-commit` — **not tracked by git**, so each clone of the
repo must install its own.

**Install:**
```bash
cp docs/getting-started/pre-commit-hook.example.sh .git/hooks/pre-commit
chmod +x .git/hooks/pre-commit
```

**Configure:** Open `.git/hooks/pre-commit` and edit the `PATTERNS` array with your real
identifiers. Categories to add:
- Your first/last name and nicknames
- Email username (the part before `@`)
- Phone number (if ever a risk of leaking)
- Employer names from your career history
- Personal service handles (ntfy topic)

**Test:** Create a dummy file with one of your patterns, stage it, and attempt a commit.
The hook should block it. Then unstage and delete the file.

**When it fires:** Fix the issue (move personal content to gitignored config files, or
redact) and retry the commit. Do NOT use `--no-verify` to bypass except in emergencies —
it defeats the whole purpose.

**Diagnostic output:** As of #314, every hook run prints a one-line stderr summary
(`pre-commit: PII scan: N patterns × M added lines`). If a commit lands without that
line appearing — check `git config core.hooksPath`, that the hook is executable, and
whether `--no-verify` was passed. The line is the canary for silent-fail conditions.

### CI-side defense (defense-in-depth, #314)

The local hook can fail silently (wrong git env, `--no-verify` slip, malformed
PATTERNS). The `.github/workflows/pii-scan.yml` workflow scans every PR diff against
the same patterns from a GitHub Secret, so a defect in the local hook doesn't leave
the repo unprotected.

**Install (one-time):** copy your local PATTERNS array into a GitHub Secret named
`PII_PATTERNS_REGEX`. One regex per line, no quotes, no shell escaping:

```bash
# Extract the pattern strings from the PATTERNS array only (comment and blank lines skip):
sed -n '/^PATTERNS=(/,/^)/p' .git/hooks/pre-commit \
  | grep -E '^\s*"' \
  | sed -E 's/^\s*"//;s/"\s*$//;s/\\\\/\\/g' > /tmp/pii-patterns.txt
wc -l < /tmp/pii-patterns.txt   # must equal the number of active entries in PATTERNS
gh secret set PII_PATTERNS_REGEX < /tmp/pii-patterns.txt
rm /tmp/pii-patterns.txt
```

Two details in that recipe matter:

- **Only the PATTERNS block.** The hook's `SECRET_PATHS` array uses the same quoted-line
  format. A plain `grep` over the whole hook also captures those file paths
  (`data/.env`, `config/gmail.json`, …), turns them into patterns, and fails every PR
  that merely mentions one of them.
- **Backslashes are unescaped.** The hook stores each pattern inside bash double quotes,
  where `"docker\\.lan"` means the regex `docker\.lan`. The workflow reads the secret line
  by line and hands each line to `grep -E` unchanged, so a `\\.` left in the secret never
  matches. The last `sed` expression turns `\\` into `\`; a pattern written `\.` in the
  hook passes through unchanged.

**When unset:** on a same-repository pull request the workflow fails — a missing secret
there is a misconfiguration. GitHub passes no Actions secrets to a pull request from a
fork or to a run Dependabot triggers; for those the workflow passes, writes a job summary
saying the scan did not run, and the maintainer scans the diff locally before merging
([`docs/maintainers/fork-pull-requests.md`](../maintainers/fork-pull-requests.md), #1223).

**When set and any pattern matches:** the workflow fails the PR check; the matched
pattern is printed in the run log (the matched line itself is NOT printed to avoid
leaking the PII to public CI logs). Find the line locally, fix, push.

**Updating patterns:** when you add new PII patterns to the local hook, re-run
the install command above to push the updated list to the secret. If you also keep a
Dependabot copy so that Dependabot pull requests are scanned in CI (see
[`fork-pull-requests.md`](../maintainers/fork-pull-requests.md)), update it at the same
time: run the same recipe with `gh secret set PII_PATTERNS_REGEX --app dependabot`.
The two copies are separate secrets, and nothing keeps them in step.

**Private operator patterns (beyond standard PII).** You may keep additional private
patterns operator-side — for example, personal workflow-discipline terms you never want
surfacing in the public tree. Add them to **both** your local `PATTERNS` array and the
`PII_PATTERNS_REGEX` secret, so they're caught per-clone *and* in CI. By convention the
specifics of such patterns stay operator-side and are **not** enumerated in this tracked
doc — the same rule as the `<operator-domain>` / `<deployment-host>` placeholders.

The rule for domain-specific content in tracked files is `AGENTS.md` § PII and Domain-Neutrality.

## Rotating API keys on a deployed stack

All 19 role files in `config/roles/` name an `openrouter:` model, so every
role depends on `OPENROUTER_API_KEY`. Rotating it cleanly on a running stack:

1. Generate a new key in the OpenRouter dashboard and note both the
   old and new values.
2. Edit your stack's `<stack-dir>/state/data/.env` and replace the
   `OPENROUTER_API_KEY=…` line.
3. Recreate the container so the OpenRouter wrapper picks up the new value:
   `docker compose up -d --force-recreate` from the stack directory.
4. Verify with a smoke call:
   `docker compose exec -u 1000 scheduler python3 -m findajob.env_exec -- python3 -c "from findajob.llm.openrouter import complete; print(complete(role='job_scorer', prompt='say hello', max_tokens=8).text)"`
   (use your `PUID` for `1000`; `env_exec` loads `data/.env`, which a plain `docker compose exec` does not see).
   If the call succeeds, revoke the old key in the OpenRouter dashboard.

`GOOGLE_API_KEY` was removed in v0.19.0 (#455); RAG infrastructure
(including the Gemini embedding client) was retired. `ANTHROPIC_API_KEY` and
`PERPLEXITY_API_KEY` were retired in v0.4.0 — both providers are
reached through OpenRouter now. Keep rotations staggered — don't
revoke the old key until the new one has served at least one live
pipeline run without error.

---

## Pre-commit hook patterns

Each clone runs its own `.git/hooks/pre-commit` to block accidental PII commits. The Gmail credential files need no pattern of their own. The shipped hook's `SECRET_PATHS` array (`docs/getting-started/pre-commit-hook.example.sh`) refuses any commit that stages `config/gmail.json`, `config/gmail_state.json`, `config/gmail_token.json` or `config/gmail_oauth_client.json`. It checks paths, not content, so a document that mentions `config/gmail.json` does not trip it.

If your hook was installed before `SECRET_PATHS` existed, copy the shipped hook again and carry your `PATTERNS` entries across. Every one of these files is also in `.gitignore`. The hook is defense-in-depth for the case where someone runs `git add -f`.
