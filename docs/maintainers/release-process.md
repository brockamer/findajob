# Release Process

How tagged releases of the findajob Docker image reach GHCR.

Two GitHub Actions workflows do the mechanical work once a tag is pushed:

- [`.github/workflows/build-image.yml`](../../.github/workflows/build-image.yml) builds a
  multi-arch image (linux/amd64 + linux/arm64) and pushes it to GHCR.
- [`.github/workflows/create-release.yml`](../../.github/workflows/create-release.yml)
  generates a GitHub Release page with auto-generated notes, prepending an
  "Action required before upgrade" section that surfaces any PRs labeled
  `migration-required` in the range. The range is the commits between the previous
  version tag and the new one, never a date, so a maintenance release cut in between
  hides nothing (#1434). A PR that shipped early through a separate backport PR is
  listed again by the next release from `main`. If the PR query fails, the workflow
  stops before it creates the release; re-run it.

Everything in this doc assumes those two workflows remain in place. If they
change, update this doc in the same commit.

---

## Version scheme

Semver. Until `1.0`, all `0.x` releases are unstable:

- **Minor bump** (`0.27.0` → `0.28.0`): may need action on upgrade — schema
  migration, removed config key, compose-file change, anything that forces the
  user to act before pulling the new image. The release notes say which: `create-release.yml` puts an "Action required before
  upgrade" section at the top when a merged PR since the last tag carries the
  `migration-required` label, and by convention the CHANGELOG entry says "No migration required"
  when none is needed.
- **Patch bump** (`0.27.0` → `0.27.1`): fixes and small user-facing changes.
  No action is needed on upgrade; users on `:latest` can pull and restart
  without reading anything.

### Image tag taxonomy

Set by `build-image.yml`:

| Tag | Type | Pushed on | Purpose |
|-----|------|-----------|---------|
| `:latest` | moving | a `v*.*.*` tag push, only when it is the highest plain release (not a `-rc` tag, not an older-series patch) | recommended pin for all deployments |
| `:edge` | moving | every `main` push | unreleased work; trying changes before they ship |
| `:main-<sha>` | immutable | every `main` push | bisecting, precise pinning |
| `:vX.Y.Z` | immutable | `v*.*.*` tag push | audit trail for a specific release |
| `:pr-<N>` | moving | a pull request into `main` from the same repository (a fork's PR is built, not pushed) | trying a PR's image before merge |
| `:vX.Y` | moving | a plain `vX.Y.Z` tag push (not a `-rc` tag) | freeze on a specific minor series |

A tag build skips the build cache, so a release always installs the current versions of the system packages the
Dockerfile adds. `main` and pull request builds use the cache, so `:edge`, `:main-<sha>` and `:pr-<N>` can carry
older ones (#1593).

---

## Pre-tag checklist

Before tagging, confirm:

1. **CHANGELOG is ready.** The `[Unreleased]` block in `CHANGELOG.md` has an
   entry for every PR merged since the last tag. Enumerate with:

   ```bash
   git fetch origin --tags
   git log --format='%h %s' <last-tag>..origin/main
   ```

   For a maintenance release, use the release branch instead of `origin/main`.
   Do not list them by merge date: after a maintenance release, the last tag is
   newer than PRs that only `main` has. A few titles end with the issue number
   instead of the PR number; `gh pr list --state merged --search <commit>` finds
   the PR.

   Cross-reference against `[Unreleased]`. Any PR without a CHANGELOG entry
   should either get one or be deliberately omitted as internal-only.

2. **`migration-required` labels applied.** Walk each merged PR in the range
   and check for triggers (see [§ migration-required criteria](#migration-required-criteria)
   below). Late labels are fine — the release-notes generator queries labels at
   release time.

3. **CHANGELOG cross-reference links correct.** The `[Unreleased]` comparator
   at the bottom of the file should point at `compare/<last-tag>...HEAD`.

4. **Smoke test green (recommended).** The fresh-install smoke at
   `scripts/test_container_integration.sh` proves the image boots on empty mounts
   and completes a triage cycle. Run on any docker-equipped host:

   ```bash
   docker build -t findajob:local .
   FINDAJOB_TEST_IMAGE=findajob:local scripts/test_container_integration.sh
   ```

   Takes 2–5 minutes, costs ≤$0.10 in API budget. Requires live API keys in
   `data/.env` (or `$HOME/.findajob/state/data/.env`). Triage needs only
   `OPENROUTER_API_KEY` and `RAPIDAPI_KEY`; use keys dedicated to testing, not a
   production instance's. Do not run as root. The build needs BuildKit, because
   the Dockerfile reads `TARGETARCH` and the legacy builder leaves it unset. On
   Ubuntu's `docker.io` package, install `docker-buildx` as well.

5. **Transparency invariants green** (if the release touches Gmail/IMAP code):

   ```bash
   uv run pytest tests/test_transparency_invariants.py -v
   ```

---

## CHANGELOG workflow

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

When cutting `vX.Y.Z`:

1. Rename `## [Unreleased]` to `## [X.Y.Z] — YYYY-MM-DD`. Group entries by
   category: `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`, `Security`.
   Every entry references its PR with `(#NNN)`.

2. Insert a fresh empty `## [Unreleased]` block above the newly-named version.

3. At the bottom of the file, add the version link:
   `[X.Y.Z]: https://github.com/<owner>/findajob/releases/tag/vX.Y.Z`.
   Update the `[Unreleased]` line to compare against the new tag.

4. Commit: `docs: move [Unreleased] → [X.Y.Z] in CHANGELOG`.

5. Wait for the commit to land on `main` before tagging. The tag should point at the commit whose CHANGELOG describes
   itself.

---

## Tag cut

After the CHANGELOG commit is on `main`:

```bash
VERSION=X.Y.Z
git fetch origin
git checkout main && git pull
grep -c "## \[${VERSION}\]" CHANGELOG.md   # expect: 1
git tag "v${VERSION}"
git push origin "v${VERSION}"
```

That push triggers both workflows: `build-image.yml` pushes the image tags,
`create-release.yml` generates the GitHub Release. `:latest` moves with the
tag push only when this is the highest plain `vX.Y.Z` release; the job output
of the "Move :latest" step states the decision and the reason.

---

## Maintenance branches

Use a maintenance branch only for a security fix while `main` is under a release hold (it carries changes that cannot ship yet). Branch `release/X.Y.x` from the last tag `vX.Y.Z`, make the smallest fix there (for a dependency alert, a lock-only `uv lock --upgrade-package`), add a `## [X.Y.Z+1]` CHANGELOG entry, and open a PR into the branch: `ci.yml` and `pii-scan.yml` run on `release/**` as they do on `main`. After merge, tag `vX.Y.Z+1` on the branch tip. The tag push builds `:vX.Y.Z+1` and `:vX.Y`. It moves `:latest` only if `vX.Y.Z+1` is the highest release; a patch on an older series does not. A tag push runs `build-image.yml` from the tagged commit, so a branch cut from a tag older than #1378 must carry the current `build-image.yml` and `.github/scripts/image_tags.sh` before you tag it: the older workflow moves `:latest` on every tag push. If such a tag was pushed anyway, run **Retag latest** with the highest release afterwards. Land the same fix on `main` in its own PR, and copy the `[X.Y.Z+1]` entry into `main`'s CHANGELOG there.

---

## Post-tag verification

Within ~10 minutes of the tag push:

1. Confirm the release workflow succeeded:
   ```bash
   gh run list --workflow=create-release.yml --limit 1
   ```

2. Confirm the image build workflow succeeded:
   ```bash
   gh run list --workflow=build-image.yml --limit 1
   ```

3. Confirm the image is pullable:
   ```bash
   docker pull ghcr.io/<owner>/findajob:v${VERSION}
   ```

4. If any PRs in the range were labeled `migration-required`, confirm the
   "Action required before upgrade" section appears in the GitHub Release page.

If any step fails, re-run the failing workflow from the GitHub Actions UI or
move to [§ Rollback](#rollback).

---

## Deploying to your instance

The release is complete once the tagged image is on GHCR. Deploy it with
`docker compose pull && docker compose up -d`; see
[`docs/operations/install-docker.md`](../operations/install-docker.md).

After deploying, verify the auth gate:
```bash
python -m findajob.web.verify_auth
```

If `verify_auth` exits non-zero, the deployment is broken until it passes.
See `AGENTS.md` § "Auth Gate Must Be Verified Post-Deploy" for exit codes.

---

## Rollback

If a regression is found after a release ships:

1. Identify the last-known-good immutable tag (e.g. `v0.27.10`).

2. Re-point `:latest` to the good tag with the **Retag latest** workflow
   (`retag-latest.yml`). It copies the existing multi-arch image by digest, so
   amd64 and arm64 both follow and nothing is rebuilt. It refuses any tag that
   is not a plain `vX.Y.Z` release with a published image:
   ```bash
   gh workflow run retag-latest.yml -R <owner>/findajob -f tag=v<GOOD>
   ```
   The Actions tab (**Retag latest** > **Run workflow**) does the same.
   Wait for any running tag build first: a release build moves `:latest` at its
   end and would undo the retag. Do not re-run an image build from before #1378
   either; that version of `build-image.yml` moves `:latest` on every run.

3. Redeploy your instance(s) against the restored `:latest`.

4. The broken `:vX.Y.Z` immutable tag stays — it's the audit trail.

5. Fix forward on `main`, cut a patch release once the pre-tag smoke clears.

---

## `migration-required` criteria

Apply the `migration-required` label at PR-open time when the PR contains any of:

- **SQLite schema changes** — new tables, columns, indexes, type changes, dropped columns.
- **New required env keys** — a key in `state/data/.env` the pipeline depends on.
  Optional overrides defaulting off are not triggers.
- **Config file moves or renames** — breaking existing stacks' `state/config/` layout.
- **Crontab schedule changes** — genuine shift in timer behavior, not a bugfix to a
  broken cronline.
- **Bind-mount layout changes** in `ops/compose.yaml.example`.
- **Changes requiring `docker compose down` before `pull && up -d`** — network
  config changes, service removal/re-add.

The label drives the "Action required" section at the top of the GitHub Release
notes. Mislabeling is low-stakes — the label is editable post-merge.

---

## Install templates

`ops/compose.yaml.example` defaults to `:latest`.
Fresh users following the install docs land on the newest release. No per-release template maintenance is required.
