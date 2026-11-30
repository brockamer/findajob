# Status

One page on where findajob stands, who it is for, what is next and the rules every change follows. The numbered decisions behind each statement are in [`roadmap.md`](roadmap.md); the live work is on the [project board](https://github.com/users/brockamer/projects/1). If this page and an issue disagree, this page wins; if this page and `roadmap.md` disagree, fix this page.

## Direction

findajob is actively developed. Its priorities are set by the instances its maintainer runs; self-hosters get the same code, the same image and the same releases (Decision 40). The code stays public. Work that comes from a maintainer-run instance is filed here in general terms, with no instance detail, or tracked privately.

## Who it is for

- **People who use an instance through its web UI.** This includes a job seeker with no technical background using an instance someone else runs for them. The web UI is built for that reader: onboarding, the board and every page a user sees must work without a terminal (Decision 40).
- **Operators who install and run instances**, for themselves or for other people. Installing and running an instance assumes Docker, a terminal, git and SQLite (Decision 37). Documentation for operators assumes those skills.

## Security

Security is a top priority. Defects in authentication, secrets, backup, restore and cost paths come before other work. Fixes are disclosed after the release that carries them, in neutral words, through a GitHub security advisory where one applies ([`SECURITY.md`](../SECURITY.md)).

## Releases

A release is a tag cut from `main`. Every release carries notes and, when an upgrade needs action, the upgrade steps; the notes carry an "Action required before upgrade" section when it does, and the CHANGELOG entry says "No migration required" when it does not. There is no fixed schedule. Pre-1.0, a minor bump may need action on upgrade; a patch release carries fixes and may carry small user-facing changes.

## Contributions

Outside pull requests are welcome for documentation and refactors. Changes to authentication, secrets, backup, restore and cost paths are made by the maintainer only; open an issue for those instead. See [`CONTRIBUTING.md`](../CONTRIBUTING.md).

## Roadmap

**findajob measurably learns from your rejections.** It finds jobs, prepares the application, and learns from every job you turn down and every outcome you record, and the roadmap is to build that loop properly and show it with numbers (Decision 40). Three milestones, in order. Each closes when its done-test passes; none has a date.

### M1. True Front Door
Every public page is true, and the one Docker install path works as written. **Done when:** a reader who follows the README and the Docker install guide reaches a running instance with no step that is false, the hosted-install docs are gone, and the web UI shows the version it runs.

### M2. Measured Loop
Build the learning loop properly, then prove it. Your reject reasons and your real outcomes (interviews, offers and employer rejections) feed how each new job is scored, and the scores are checked against those outcomes. **Done when:** the scorer uses your reject reasons and your outcomes through a documented mechanism, not only a prompt hint; a calibration report shows whether a higher score predicts an interview; and a dated results page reports the scorer on a fixed, made-up job set before and after the loop, with a scripted, made-up history of rejections and outcomes, reproduced by one documented command. No real job search is used. A manual audit of the application materials (#877) is recorded before the prep-role prompts are rewritten (#1153), so that change is measured too.

### M3. Security You Can Read
Security is something a reader can check. **Done when:** a threat-model page states what is reachable before sign-in, what protects the candidate data, and what leaves an instance, next to the list of published advisories; and a mailbox owner can enter their Gmail app password through a single-use, expiring link without the operator seeing it (#1077), shipped after the threat model and with its own security review.

**Ongoing, outside the milestones.** Onboarding and board improvements, and fixes reported by people using an instance, continue under the Rulings below.

**Showcase.** A built-in demo dataset with real screenshots, and one architecture page on find → prep → learn that carries the M2 numbers. It is published only after a pending history and detail review is settled. A comparison with a similar open-source tool is done (#1237); findajob makes no claim about how it compares to other tools.

## Next

In order. Each step says what it unblocks.

### Correct the install reference
Correct the Docker install and operations reference (#1105). The hosted-install documentation is already removed (#1103). Unblocks: an operator who follows the docs lands on the one supported path.

### Correct the documentation
Correct the remaining reference docs (#1104, #1110); the audit of false claims on `main` is done (#1323). Unblocks: people and agents reading only true documentation.

### Prune the backlog
Keep the open issues that the roadmap, security or users of an instance need; close the rest as not planned. The list is proposed first and closed only after maintainer approval. Unblocks: a board that holds only planned work.

### M1, then M2 and M3
The milestones under Roadmap above. The first two steps here are M1's first items.

## Rulings

Standing rules that bind every change. A change that cannot meet one is reshaped, not waved through.

- **Security and user-reported defects go first.** Security defects come before everything else. Issues labelled `feedback` + `external-report` come before other non-security work; bugs are High, polish Medium. Their fix PRs write `Refs #N`, and the issue closes only after the fix is checked where it was reported.
- **A merge to `main` reaches no instance.** It builds and pushes an image. Instances pin a release tag and are upgraded by their operator: back up, bump the tag, `compose pull && up -d`, then `python -m findajob.web.verify_auth` must exit 0, with a stated rollback. No merges land between the CHANGELOG cut and the tag.
- **Schema, config, crontab, mount and compose changes carry `migration-required`** and a CHANGELOG `### Migration required` entry. Migrations are append-only numbered files under `src/findajob/migrations/`; never edit one that shipped. A CHECK, type or column change ships as a numbered rebuild migration (see [`src/findajob/migrations/README.md`](../src/findajob/migrations/README.md)).
- **Pre-PR checklist** ([CONTRIBUTING.md](../CONTRIBUTING.md)): branch off `origin/main`; `uv run ruff check` and `ruff format --check` on `src/ scripts/ tests/`; `uv run mypy src/findajob/`; `uv run pytest tests/`; a CHANGELOG line under `[Unreleased]`; `Closes #N` once per issue in the PR body.
- **Docs change in the same PR as the code.** A change updates every doc it makes wrong; a doc that no longer applies is deleted, not kept; `architecture/file-map.md` is updated when files are added, renamed or retired. The reference doc for each area is listed in [`AGENTS.md`](../AGENTS.md).
- **No personal, instance, client or host detail in tracked files.** Real names, employers, hostnames, deployment paths, infra product names and single-career-field vocabulary stay in gitignored config. CI's PII scan on the pull-request diff is the check of record; a fork PR is scanned by the maintainer locally before merge.
- **Every unsafe web route is classified.** `require_htmx` or an entry in `PLAIN_FORM_ROUTES`; the inventory test fails until it is. The cross-site middleware stays inside the auth gate.
- **Hard rejects are code, not prompts.** Boolean classification never relies on an LLM instruction alone. Every LLM call goes through `findajob.llm.openrouter.complete()`, and cost is only the provider's reported figure.
- **The web is the write surface.** Every stage transition is a POST handler calling `findajob.actions`; SQLite is the single source of truth; no transition logic in the watchdog or any out-of-band path.
- **Deletions are complete.** Retiring a feature deletes its code, tests, docs and config example together.

## Out of scope

A self-serve hosted sign-up or one-click cloud deploy. Per-user identity or roles inside one instance: serving several people means one instance per person, each with its own data, credentials and keys (Decision 37(c)). Alternative LLM providers: every model call goes through OpenRouter.
