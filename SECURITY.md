# Security Policy

## Supported versions

findajob ships as a Docker image (`ghcr.io/brockamer/findajob`). Fixes land on `main` and reach these tags:

| Tag | What it is | Receives security fixes? |
|-----|------------|--------------------------|
| `:latest` | Moving; the newest release | Yes, when the release that carries the fix is published |
| `:edge` | Moving; rebuilt on every push to `main` | Yes, as soon as the fix merges |
| `:vX.Y` | Moving alias for the newest patch release in a minor series | Yes, when a patch release in that series is cut |
| `:vX.Y.Z` | Immutable; one release | No. Move to a newer release to pick up a fix |
| `:main-<sha>` | Immutable; one `main` commit | No |

Only the current minor series gets patch releases. If you run an older minor, upgrade to the current release before you report: the issue may already be fixed. The [release notes](CHANGELOG.md) list each release's security fixes.

## Reporting a vulnerability

**Please do not file a public GitHub issue for security-relevant bugs.**

Use [GitHub's private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability) on this repository: the **Security** tab → **Report a vulnerability**. This opens a private advisory thread visible only to the maintainer.

Include:
- A short description of the vulnerability and its impact.
- A reproducer (commands, sample inputs, or a minimal compose stack that demonstrates the issue).
- The image tag and stack configuration where you observed it.

### Response timeline

- **Acknowledgement**: within 7 days of report.
- **Triage and severity assessment**: within 14 days.
- **Fix or mitigation**: aimed for within 30 days for high-severity issues; longer for low-severity. The advisory thread tracks progress.
- **Disclosure**: coordinated with the reporter; default 90-day window from acknowledgement before public disclosure.

findajob is maintained by one maintainer and security is a top priority (see [`docs/status.md`](docs/status.md)); timelines are best-effort. If you need a faster response for a high-severity issue, say so in the report and I'll prioritize.

## Scope

### In scope

The following surfaces are intended to be hardened. Vulnerabilities here will be triaged and patched:

- **Basic-auth gate** (`findajob.web.auth`). The gate enforces HTTP Basic Auth on every path but the [allowlist](docs/operations/internet-exposure.md#allowlist) when a `FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS` pair is set ([setup](docs/operations/internet-exposure.md)). Issues to report: bypasses, timing oracles, missing protection on a route that should be gated, header injection.
- **Cross-site request check and restore gate** (`findajob.web.middleware`). The cross-site check rejects state-changing requests a browser marks as cross-site, whether or not auth is set; the restore gate answers `503` while an in-app restore runs. See [`docs/operations/internet-exposure.md`](docs/operations/internet-exposure.md). Issues to report: a state-changing request that passes the cross-site check from another site, or a request that reaches the app during a restore.
- **State write surface** (`findajob.web.routes.board_actions` + `findajob.actions`). Every state transition runs through these. Issues to report: unauthenticated state mutation, SQL injection, CSRF on state-changing POST handlers, race conditions that corrupt state.
- **LLM and TTS transport.** Two code paths call a model provider: `findajob.llm.openrouter.complete` (every LLM role, with `OPENROUTER_API_KEY`) and `findajob.llm.tts` (podcast audio, direct to Google's Gemini API with `GEMINI_API_KEY`). Every OpenRouter call sends `provider.data_collection = "deny"`, so OpenRouter routes it only to providers it lists as not collecting user data. That is a routing filter based on OpenRouter's own best knowledge of provider policies, not a retention guarantee: OpenRouter's documentation does not say whether it excludes providers that keep prompts to detect abuse, and retention control needs OpenRouter's zero-data-retention routing, which findajob does not request; the one exception is an explicit `:free` id the operator chose, either on the Models page or by turning on free mode (the vetted ids in `config/free_models.yaml`), which the Models page and the free-mode label warn about. A router id (`openrouter/free` or any `openrouter/` id) and a `~` alias are refused everywhere, and the free list is read only for concrete `vendor/model:free` ids. Issues to report: credential leakage in logs, URLs or responses; request smuggling; an OpenRouter call that goes without the deny outside that exception; a free id resolving before the operator has confirmed the free-mode label. The Models settings page and the prep cost projection also make one keyless `GET` to OpenRouter's public model list, which sends no credential and no job data.
- **Pre-commit PII protection**. The `.git/hooks/pre-commit` hook (template at `docs/getting-started/pre-commit-hook.example.sh`) and the CI counterpart at `.github/workflows/pii-scan.yml` are designed to keep personal data out of the public repo. Issues to report: bypasses, false negatives on the documented PATTERNS, or CI workflow injection.
- **Onboarding flow** (`findajob.onboarding.*`, `findajob.web.routes.onboarding_*`). The flow collects API keys and writes them to `data/.env`. Issues to report: leakage to the browser/templates/logs, race conditions during the atomic-write/backup path, sentinel-write bypass that leaves a half-onboarded stack accessible.
- **Connect OpenRouter sign-in** (`findajob.onboarding.openrouter_connect`, `findajob.web.routes.onboarding_openrouter`). The sign-in gives the app a normal OpenRouter key, labelled "findajob", with no spending limit and no expiry unless the operator sets one on OpenRouter's own page; the app does not set either. Issues to report: a `state` bypass (an unknown, used, expired or mismatched `state` that saves a key or reaches the code exchange), or a sign-in code, code verifier, `state` or key in a log, a URL or a response. The reverse proxy or uvicorn access log records the callback's request line, which includes the one-time sign-in code and `state`; both are single-use, and the code is useless without the verifier kept in `data/openrouter_connect.json` (mode 0600).

### Out of scope

These are residual risks acknowledged by the design but not project vulnerabilities to patch:

- **Prompt injection sourced from job descriptions.** The pipeline ingests JD text from third-party job boards and feeds it to LLM roles (scorer, briefing writer, resume tailor, cover letter writer). A malicious JD could attempt to inject instructions into a downstream prompt. The LLM transport doesn't try to defend against this; the impact is bounded to the operator's own pipeline output (a bad cover letter, a misleading briefing) — not other users, not the host system, not API key exposure. Operators who're worried can review prep materials before submission, which is the recommended workflow anyway.
- **Operator deployment topology.** How the stack is reverse-proxied, what perimeter VPN sits in front of it, how backups are exfiltrated — these are operator decisions documented in operator-private notes. Vulnerabilities in third-party services (NAS firmware, VPN products, reverse-proxy products) should be reported to those vendors, not here.
- **Third-party API key abuse.** API keys live in the operator's `data/.env`. If a key is exfiltrated by malware on the operator's host, that's an endpoint-security issue, not a findajob issue.
- **Known CVEs in declared dependencies.** Dependabot alerts are on for the Python dependencies in `uv.lock`. Dependabot opens version-update pull requests only for the pinned GitHub Actions (`.github/dependabot.yml`); Python dependency updates are made by hand. Do report supply-chain-attack patterns, such as a typosquatted name in `pyproject.toml` or a malicious upstream release.

### Operator responsibilities

These properties hold only while the operator keeps them. findajob does not enforce them in code.

- **One set of API keys per instance.** Give each instance its own `OPENROUTER_API_KEY`, `RAPIDAPI_KEY` and (if set) `GEMINI_API_KEY`. Never copy `data/.env`, or a `state/` directory or backup that contains it, from one instance to another. Instances that share a key share its usage, its spend and its exposure: a leak from one is a leak from all. The [operations guide](docs/operations/install-docker.md#multi-tenant-hosts-one-set-of-api-keys-per-instance) has a command that checks for shared keys without printing them. A code path that leaks a key is still in scope under the LLM transport and onboarding items above.

## Disclosure history

Published advisories are listed under **Security → Advisories** on this repository.

| Advisory | Published | Summary |
|----------|-----------|---------|
| [GHSA-f2hw-x3f5-q3g8](https://github.com/brockamer/findajob/security/advisories/GHSA-f2hw-x3f5-q3g8) | 2026-09-16 | Restore upload endpoint had no authorization check while Basic Auth was unset |
| [GHSA-g6h9-8qj6-96vc](https://github.com/brockamer/findajob/security/advisories/GHSA-g6h9-8qj6-96vc) | 2026-09-16 | Restore rollback never restored `data/`, so any failed restore destroyed it |
