# Contributing to findajob

If you want to *use* findajob, start with the [Quick start](README.md#quick-start), not this file.

**Who the project is for.** Two kinds of reader: people who use an instance through its web UI, and operators who install and run instances for themselves or for other people. The web UI must work for the first without a terminal. Installing and running an instance assumes Docker, a terminal, git and SQLite, and operator documentation assumes those skills ([Decision 37](docs/roadmap.md); the web-UI reader is [Decision 40](docs/roadmap.md)). Operator documentation is judged against the operator: accurate and current beats approachable. Pages a web-UI user sees must be plain and work without a terminal.

**New here?** Read [`docs/architecture.md`](docs/architecture.md) first — it walks the system design, the prep pipeline's stage-by-stage data flow, the data model, and the rationale behind the key design choices. It's the fastest way to understand how the whole thing fits together before you touch code.

Architectural invariants and implementation guardrails live in [`AGENTS.md`](AGENTS.md); task-specific reference is in [`docs/architecture/`](docs/architecture/).
Where the project stands, what is next and the standing rules every change follows are one page: [`docs/status.md`](docs/status.md). Board conventions live at [`docs/project-board.md`](docs/project-board.md) and the [GitHub project board](https://github.com/users/brockamer/projects/1); the numbered decision log is [`docs/roadmap.md`](docs/roadmap.md).

---

## Reporting bugs and proposing features

File an issue on [GitHub Issues](https://github.com/brockamer/findajob/issues). Include what you tried, what you expected, what happened (paste relevant `pipeline.jsonl` lines for runtime errors), and your image tag. Don't paste API keys, real names, or anything from `data/.env` or `candidate_context/` — the repo and issues are public.

Issues here are about the product, not about any one running instance. Keep them generic: no host names, instance names, people or business detail. The maintainer tracks instance-specific and maintainer-operational work in a private tracker; when that work needs a product change, it arrives here as a generic issue, and links run private → public only.

---

## Dev setup

```bash
git clone https://github.com/brockamer/findajob.git
cd findajob
uv sync --extra dev                              # install findajob (editable) + dev deps
uv run ruff check src/ scripts/ tests/           # lint
uv run ruff format --check src/ scripts/ tests/  # format check
uv run mypy src/findajob/                        # type check (a required CI gate)
uv run pytest tests/ -q -n 2                     # full test suite, in parallel
```

**Pre-commit hook (PII protection).** Install on each clone — the hook is not tracked because patterns include personal identifiers:

```bash
cp docs/getting-started/pre-commit-hook.example.sh .git/hooks/pre-commit
chmod +x .git/hooks/pre-commit
```

CI runs `.github/workflows/pii-scan.yml` on pull requests into `main` and `release/**` only. It scans the lines the pull request adds against the same patterns the hook uses, which the maintainer stores in the `PII_PATTERNS_REGEX` secret. A commit pushed straight to `main` gets no CI scan, so for those commits the local hook is the only check; keep it installed. On a pull request from a fork the CI scan cannot run (no secrets), so the maintainer runs it locally — see [`docs/maintainers/fork-pull-requests.md`](docs/maintainers/fork-pull-requests.md).

---

## Commit conventions

[Conventional Commits](https://www.conventionalcommits.org/) prefixes: `feat`, `fix`, `docs`, `test`, `refactor`, `chore`. Scope goes in parentheses: `feat(scorer):`. The body should describe the **why**. Reference issue numbers (`#123`). A PR adds its CHANGELOG entry under `[Unreleased]` in the same PR. A docs-only commit straight to `main` needs no entry unless it changes something an operator or user does.

---

## Pull requests

**When to PR vs. commit to main:**

| Change type | Flow |
|---|---|
| Docs, comment edits, board conventions | Commit to `main` |
| Code touching pipeline behavior | Feature branch → PR |
| `migration-required` changes (schema, config, compose, crontab, mounts) | PR — required for release notes |

**Branch off `origin/main`** (local `main` drifts via squash-merge):

```bash
git fetch && git checkout -b feat/<n>-<description> origin/main
```

**Pre-PR checklist:**
- [ ] `uv run pytest tests/ -q -n 2` passes.
- [ ] `ruff check` and `ruff format --check` on `src/ scripts/ tests/` are clean.
- [ ] `uv run mypy src/findajob/` is clean (CI fails the build on it).
- [ ] Docs updated in the same PR if a documented surface changed.
- [ ] `### Migration required` entry in CHANGELOG if applicable.
- [ ] `migration-required` label added to the PR if applicable. See [`docs/maintainers/release-process.md`](docs/maintainers/release-process.md) for criteria.

### Keeping the docs current

A change and its docs ship in the same PR. Two small checks help:

- **The PR template** has a Docs section. Tick one box: name the docs you updated, or give one line on why no doc needs a change.
- **The `docs-drift` workflow** (`.github/workflows/docs-drift.yml`) reads `.github/docs-map.txt`, which maps code paths to the doc that describes them. When a PR changes a mapped path but not its doc, the workflow writes a warning that names the doc. It never fails the build. If the doc needs no change, say so in the PR and merge.

When you add a reference doc or move code to a new area, add a line to `.github/docs-map.txt`. Keep it in step with AGENTS.md § Key File Locations.

**Outside pull requests** are welcome for documentation and refactors. Changes to authentication, secrets, backup, restore and cost paths are made by the maintainer only; open an issue for those instead (see [`docs/status.md`](docs/status.md#contributions)). **Pull requests from forks** are accepted on those terms. Their CI builds the image but pushes no `pr-<N>` tag, and the PII scan cannot run, because GitHub gives a fork's pull request no write token and no secrets. The maintainer scans the diff locally before merging: see [`docs/maintainers/fork-pull-requests.md`](docs/maintainers/fork-pull-requests.md).
