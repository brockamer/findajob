<!--
Thanks for sending a PR. A few notes before you submit:

- See CONTRIBUTING.md for dev setup and commit conventions, and AGENTS.md for the
  architectural invariants.
- For a large change, open an issue first.
- Changes to authentication, secrets, backup, restore and cost paths are made by the
  maintainer only. Open an issue for those instead of a PR (see docs/status.md,
  Contributions).
- Run `uv run pytest tests/ -q -n 2`, `uv run ruff check src/ scripts/ tests/`,
  `uv run ruff format --check src/ scripts/ tests/` and `uv run mypy src/findajob/`
  before opening the PR.
-->

## Summary

<!-- 1-3 sentences: what does this PR do, and why. -->

## Type of change

<!-- Mark all that apply. -->

- [ ] `feat` — new functionality
- [ ] `fix` — bug fix
- [ ] `docs` — documentation only
- [ ] `test` — test changes only
- [ ] `refactor` — code restructure with no behavior change
- [ ] `chore` — tooling, dependencies, build config

## Migration impact

<!--
Mark migration required if this PR adds or removes a schema column, changes the
config layout, changes the compose template, edits scheduled-jobs.yaml, changes
bind mounts, adds a required env key, or needs `docker compose down` before
`pull && up -d`. The release notes surface it for operators.
-->

- [ ] **Migration required** — see the list above
- [ ] No migration impact

If migration required, the CHANGELOG entry **must** include a `### Migration required` line describing the operator action.

## Docs

<!-- Same-PR docs rule (CONTRIBUTING.md § Keeping the docs current). The
docs-drift check warns when you change code but not its doc. Tick one. -->

- [ ] I updated the docs this change touches:
- [ ] No doc needs a change, because:

## Tests

<!-- Required for: new POST handler, new actions helper, schema change, new
adapter, change to complete()/cost_rollups, dedup/cleaning helpers, or any
known-repeat-bug boundary. Otherwise encouraged but not gated. -->

- [ ] Tests added or updated for the changed behavior
- [ ] `uv run pytest tests/ -q -n 2` passes locally
- [ ] `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/` and `uv run mypy src/findajob/` are clean

## Acceptance criteria

<!-- If this PR closes an issue, copy its acceptance criteria here and check them off. -->

- [ ] AC #1
- [ ] AC #2

## Linked issues

Closes #

## Notes for reviewer

<!-- Anything specific to call out, alternatives considered, or follow-ups. -->
