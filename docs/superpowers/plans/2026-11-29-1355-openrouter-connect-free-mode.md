# Implementation plan: one-click OpenRouter sign-in, opt-in free mode, and daily-cap pause (#1355)

Spec (source of truth): `docs/superpowers/specs/2026-11-29-1355-openrouter-connect-free-mode.md`. Decisions D1–D8 and the builder calls are settled. This plan does not reopen them. Where the plan had to interpret the spec, the point is listed under **Interpretations for maintainer sign-off** below and recorded in the spec's "Decisions made during implementation" section (Tasks A7 and B14).

## Goal + scope

**What this builds and why.** A new instance should work on its first run without the operator copying a key by hand. PR A adds **Connect OpenRouter** to onboarding Step 1:
- a start route that makes a single-use, 10-minute PKCE verifier and `state`, kept in a small store under `data/`;
- a GET callback that checks `state`;
- a paste-the-code fallback;
- the code exchange at `POST https://openrouter.ai/api/v1/auth/keys`;
- a key check through `GET /api/v1/key`, with `GET /api/v1/credits` used only when it answers;
- saving through `findajob.onboarding.keys.save_keys`, the same path a pasted key takes;
- the no-credit sentence.

PR B adds an opt-in **free mode**:
- a vetted `config/free_models.yaml`;
- a flag file that survives restarts;
- resolver precedence: free mode, then overrides, then the role default;
- no deny for free-mode ids;
- the label-then-confirm switch in onboarding and on `/settings/models/`;
- one shared pause exception raised by the transport when the daily cap is confirmed or a vetted id is gone;
- a pause state and launch gate, and the banner;
- every free-mode caller pauses, never fails;
- a guard test that lists the callers;
- the D6 pre-launch refusal, and the resume-time text with the "tomorrow" rule.

**Not in scope.**
- The demo dataset or a no-key first look (#1333).
- Sending `data_collection: deny` on default calls (shipped in #1354).
- Per-user auth or sessions.
- Changing the pasted-key smoke check (`src/findajob/onboarding/openrouter_smoke.py` stays as it is).
- Podcast TTS (`findajob.llm.tts`) calls Gemini directly and is not an OpenRouter free-mode caller.

**Two PRs off one branch line.** PR A is tasks A1–A7. It gets one Fable review: the sign-in is a security gate. PR B is tasks B1–B14. It is branched from PR A's head (or from main after PR A merges) and gets an Opus review. PR B carries the `migration-required` label (Task B3 adds migration 0019, and Task B1 ships a new config file in the image). PR A changes no schema, config, compose, crontab or mounts, so it needs no label. Each task names its review tier.

**Rules for every implementer and reviewer (state these in each dispatch).**
- Run only focused tests: `uv run pytest tests/<file> -q`, plus `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/` and `uv run mypy src/findajob/`. Do not run the full suite, mutation runs or shards locally. CI runs the full suite.
- TDD: write the failing test first, run it and see it fail, then implement.
- Delete nothing outside your own named scratch. No glob `rm`. No `git add -A`: stage files by name.
- Put no model id in `src/` (`tests/test_no_model_ids_in_src.py`). Tests use fake ids such as `vendorx/model-a:free` (keep these outside the vendor names that test's regex lists).
- Every LLM call goes through `findajob.llm.openrouter.complete()` or `complete_stream()`.
- Public repo: no hostnames, operator topology or real names in any file. Examples use `<deployment-host>`.
- Every new unsafe route is classified in `tests/test_web_htmx_guard.py`.
- Keep the middleware order: auth, then cross-site, then restore gate.
- Use the user-visible text from the spec's tables verbatim. Text this plan proposes is marked **[approved R5, 2026-11-29]**.

## Facts checked live during planning (from OpenRouter's docs, 2026-11-29)

- `GET /api/v1/key` returns `{"data": {..., "is_free_tier": bool, "limit_remaining": ..., "free_model_daily_requests": {"used", "limit", "remaining"}, ...}}`. `rate_limit` is deprecated, so ignore it. The existing `src/findajob/openrouter_credits.py` calls the older `/api/v1/auth/key`. New code uses `/api/v1/key`.
- Free-model limits: 20 requests per minute, and 50 per UTC day (1000 per day with at least 10 credits ever bought). The per-minute limit is **not** reported by `/api/v1/key`.
- The headers `X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset` come **only on the 429 error response**. Reset is in **milliseconds since the Unix epoch**. The 429 body is the same for every limit, so the body cannot tell the daily cap from the per-minute limit. A per-minute 429 can also show `Remaining: 0`, so `Remaining` alone does not confirm the daily cap.
- `GET /api/v1/credits` **needs a management key**. A normal key, such as the one the sign-in creates, gets 403. So the credits check almost never answers for a connected key, and "applies only when that endpoint answers" covers this. Treat 403 as "did not answer".
- The live `GET https://openrouter.ai/api/v1/models` could not be read during planning (the fetch returned an unusable shape). The free ids in Task B1 are therefore an **unverified proposal** that the implementer must confirm live.

## Interpretations for maintainer sign-off (recorded in the spec by A7 and B14)

1. **Start route method.** `POST /onboarding/openrouter/start` is a plain `<form>` route, listed in `PLAIN_FORM_ROUTES`, so the cross-site middleware covers it. The paste page is a GET that creates a paste-mode record. That is safe because the store is bounded (at most 16 live records) and a cross-site page cannot read the response.
2. **"Mismatched" `state`.** The record exists and is unused, but it was issued for the other mode (callback vs paste), or for a different callback host than the request's.
3. **Key check failures.** `/api/v1/key` returns 401: refuse and save nothing. Any other failure of `/key`: the key came straight from OpenRouter's exchange, so save it and show "OpenRouter is connected." with no credit sentence.
4. **D6 vs D4.** In free mode, a launch that needs a role with no vetted free id is refused with the D6 sentence **only when the account shows no credit** (`is_free_tier: true`, or a `/credits` balance at or below 0 when that endpoint answers). If the account has credit, those roles stay on paid models (D4). If the credit check cannot answer, the launch is allowed. The literal alternative, "always refuse in free mode", contradicts D4's "roles without a vetted free model stay on paid models".
5. **A busy 429 is a reason, not a separate class.** It is raised as the same shared exception with `reason="busy"`. It writes **no** pause state and opens no gate. Triage skips the job. Prep resets with no failure. **[approved R5, 2026-11-29]**: "Free models are busy right now, so nothing was lost. Try again in a few minutes."
6. **D7 (a vetted id is gone) is not persistent.** The work pauses with the D7 sentence. The existing `model_unavailable` notice still fires. No pause file is written: "try again later" means the next run or click tries again.
7. **Cap confirmation rule.** Cap means `/api/v1/key` reports `free_model_daily_requests.remaining == 0`. If `/key` does not answer, cap means the 429 headers show `X-RateLimit-Remaining == "0"` **and** `X-RateLimit-Reset` is more than 120 s away (a per-minute window resets within 60 s). Anything else, including a shape the code does not recognise, is busy.
8. **Cap detection covers every `:free` call** (free mode, or an operator override to an explicit `:free` id), as the spec says "a 429 on a `:free` call". D7 applies only to free-mode-sourced ids. An override that becomes unavailable keeps today's behaviour.
9. **Vetted list coverage.** It covers every triage and prep role (D6), plus `onboarding_interviewer` and `voice_processor`, so a free-mode first run can finish onboarding.
10. **Paused speculative requests** get a new `speculative_requests.status='paused'`, shown with the reason and the existing Regenerate button. This needs the same migration as `background_tasks.status='paused'`.

## Rulings after plan review (maintainer, 2026-11-29) — these override anything below

- **R1 — Out of credit during free-mode work.** A 402 during free-mode work stops that step with the D6 sentence ("This step needs paid models. Add credit on OpenRouter to use it."). It records no failure. B5 raises the shared pause exception with `reason="no_credit"` for a 402 on any call in free mode, and B7/B8 treat it like the other pause reasons. No new text.
- **R2 — Choosing the free ids.** The implementer proposes ids per role from the live list (B1) and puts quality samples in the PR: synthetic inputs only, one scored job, and one tailored résumé section where the role writes one. A role whose output is not usable goes on the D6 refusal list. The maintainer reviews the list in PR B.
- **R3 — Migration.** B3 is migration-required. Take the number from origin/main at build time. Add a `### Migration required` CHANGELOG entry.
- **R4 — Live checks.** The operator does A6 and B13; implementers do not. A PR does not wait on its live check to merge. Each PR's CHANGELOG/release-note entry says "live check pending" until its check is done, and no release containing that PR ships before then. The PR body has an unticked `[ ] A6 live check (operator)` or `[ ] B13 live check (operator)` box.
- **R5 — Text.** The busy, refused and failed sentences are approved verbatim. Interpretations 8 and 10 are approved.
- **Coordinator's calls (approved).** A1 extends `openrouter_credits.py`. The new sign-in routes get the same gating as `/onboarding/keys`. That they are open before auth is set is not a change from today, and Fable reviews it on PR A. B5 treats a privacy-settings refusal (`_body_says_data_policy`) on a free-mode id like D7: pause, no failure. B13 confirms what that refusal looks like.

---

# PR A — Connect OpenRouter

## Task A1 — Key-info client: `GET /api/v1/key` and `GET /api/v1/credits`
**Review tier:** Fable (part of PR A's security pass).
**Files:** extend `src/findajob/openrouter_credits.py` (the existing account client, next to `_fetch`) rather than adding a second module; create `tests/test_openrouter_key.py`. Wherever this plan says `openrouter_key.<name>`, read `openrouter_credits.<name>`. (Coordinator's call, 2026-11-29: one OpenRouter account client.)
**Steps:**
- [ ] Write the failing tests first, patching `urllib.request.urlopen`:
  - A 200 with `data.is_free_tier=true` and `free_model_daily_requests={"used":50,"limit":50,"remaining":0}` parses into `KeyInfo(is_free_tier=True, free_daily_remaining=0, free_daily_limit=50)`.
  - A 401 returns `KeyCheck(status="rejected")`.
  - A 5xx, timeout, non-JSON body or bad shape returns `KeyCheck(status="unknown")`.
  - `fetch_credit_balance` returns `total_credits - total_usage` on 200, and `None` on 403, any other error or a bad shape.
  - The `Authorization` header carries the key. The key never appears in a logged event; assert on `log_event` calls.
- [ ] Implement, stdlib only, modelled on `openrouter_credits._fetch`:
  - `KEY_URL = "https://openrouter.ai/api/v1/key"`, `CREDITS_URL = "https://openrouter.ai/api/v1/credits"`, timeout 5 s.
  - `@dataclass(frozen=True) class KeyInfo` with fields `is_free_tier: bool | None`, `free_daily_remaining: int | None`, `free_daily_limit: int | None`.
  - `class KeyCheck(NamedTuple)` with `status: Literal["ok", "rejected", "unknown"]` and `info: KeyInfo | None`.
  - `def check_key(api_key: str) -> KeyCheck` and `def fetch_credit_balance(api_key: str) -> float | None`. Neither ever raises.
  - `def has_no_credit(api_key: str, info: KeyInfo | None) -> bool | None`: returns `True` if `info.is_free_tier is True` or the balance is at or below 0; `False` if `is_free_tier is False` and the balance is `None` or above 0; `None` if neither check answered.
  - Read the field paths from one constant each (`_FREE_DAILY_FIELD = "free_model_daily_requests"`), so a live shape change is a one-line fix.
- [ ] Module docstring: name both endpoints, the management-key caveat for `/credits`, and the fail-open contract.

**Verification:** `uv run pytest tests/test_openrouter_key.py -q` passes. `uv run mypy src/findajob/` is clean.
**Commit message:**
```
feat(openrouter): read a key's free tier and free daily requests from /api/v1/key (#1355)

check_key() reads is_free_tier and free_model_daily_requests from
GET /api/v1/key. fetch_credit_balance() reads /api/v1/credits, which
answers only for management keys, so a 403 counts as "no answer".
Neither function raises. The sign-in (and later free mode) use them
in place of a paid completion.
```

## Task A2 — PKCE state store under `data/`
**Review tier:** Fable.
**Files:** create `src/findajob/onboarding/openrouter_connect.py` (store part) and `tests/test_openrouter_connect_store.py`.
**Steps:**
- [ ] Write the failing tests first, with an injected `now` clock:
  - `begin(base_root, mode="callback", callback_url=...)` returns `Pending(state, verifier, challenge)`. The verifier is 43–128 characters of `[A-Za-z0-9-._~]`. The challenge equals `base64url(sha256(verifier))` with no padding.
  - `claim(base_root, state, mode="callback", callback_url=...)`:
    - returns the verifier once;
    - a second claim gives `ClaimRefused("replayed")`;
    - an unknown state gives `"unknown"`;
    - a claim 601 s later gives `"expired"`;
    - a paste record claimed as callback, or a different callback host, gives `"mismatched"`.
  - The store file is mode `0600`.
  - At most 16 live records: the oldest is dropped.
  - Expired records and tombstones are pruned on every write.
  - Two threads claiming the same state: exactly one gets the verifier.
  - A corrupt store file reads as empty and every claim gives `"unknown"` (fail closed).
- [ ] Implement:
  - The store is `data/openrouter_connect.json`. Write it with `findajob.env_file.write_private` (atomic, `0600`) under a module `threading.Lock` (uvicorn runs one worker).
  - Records are keyed by `sha256(state)` hex, so the raw `state` is never written to disk. Each record holds `{verifier, mode, callback_url, created_at, used_at}`.
  - `state = secrets.token_urlsafe(32)`, `verifier = secrets.token_urlsafe(64)`. Constants `TTL_S = 600`, `MAX_PENDING = 16`.
  - `claim` marks the record used **before** it returns. The exchange happens after the claim, so a failed exchange still uses up the state (single use).
  - A used record stays as a tombstone until it expires, so "replayed" can be told apart from "unknown".
- [ ] Add `data/openrouter_connect.json` to `docs/architecture/data-ownership.md` (Task A7): safe to lose; no backup needed.

**Verification:** `uv run pytest tests/test_openrouter_connect_store.py -q` passes.
**Commit message:**
```
feat(onboarding): single-use, 10-minute sign-in state for Connect OpenRouter (#1355)

findajob has no sessions, so the sign-in's code verifier and state are
kept in data/openrouter_connect.json (0600, atomic, at most 16 live
records). A state can be claimed once: an unknown, used, expired or
mismatched state is refused, and the claim happens before the code is
exchanged.
```

## Task A3 — Auth URL and code exchange
**Review tier:** Fable.
**Files:** modify `src/findajob/onboarding/openrouter_connect.py`. Create `tests/test_openrouter_connect_exchange.py`.
**Steps:**
- [ ] Write the failing tests first:
  - `auth_url(pending, callback_url)` is exactly `https://openrouter.ai/auth?` plus the urlencoded `callback_url`, `code_challenge`, `code_challenge_method=S256`, `state` and `key_label=findajob`. It has **no** `limit` and **no** `expiration` (D2).
  - Paste mode (`callback_url=None`) leaves out `callback_url`.
  - `exchange(code, verifier)` POSTs JSON `{"code", "code_verifier", "code_challenge_method": "S256"}` to `https://openrouter.ai/api/v1/auth/keys` and returns the key on 200 `{"key": "sk-or-v1-..."}`.
  - 400, 403, 405, other errors, a network failure, or a key that fails `validate_openrouter_format` give `ExchangeFailed(kind)`.
  - No error message or event contains the code, the verifier or the key. Reuse `findajob.llm.openrouter.error_excerpt` for any body excerpt.
- [ ] Implement `auth_url`, `exchange` and `class ExchangeFailed(Exception)` with a `kind` of `"refused" | "unreachable" | "malformed"`. Use stdlib `urllib`, `HTTP-Referer` and `X-Title` headers as in `openrouter_smoke.py`, timeout 15 s. Strip and limit the code to 512 characters before sending.

**Verification:** `uv run pytest tests/test_openrouter_connect_exchange.py -q` passes.
**Commit message:**
```
feat(onboarding): build the OpenRouter sign-in link and exchange its code (#1355)

The link asks for a key labelled "findajob" and prefills no limit and
no expiry (D2); the operator sets those on OpenRouter. The code is
exchanged with its verifier at /api/v1/auth/keys. A refused, expired
or malformed exchange raises ExchangeFailed and returns no key.
```

## Task A4 — Routes: start, callback, paste page and paste POST
**Review tier:** Fable.
**Files:**
- Create `src/findajob/web/routes/onboarding_openrouter.py`.
- Modify `src/findajob/web/routes/__init__.py`: include the router unguarded, next to `onboarding.router`.
- Modify `tests/test_web_htmx_guard.py`: add `("POST", "/onboarding/openrouter/start")` and `("POST", "/onboarding/openrouter/paste")` to `PLAIN_FORM_ROUTES` under "<form method="post"> in templates".
- Create `tests/test_onboarding_openrouter_routes.py`.

**Routes:**
- `POST /onboarding/openrouter/start` (plain form):
  - Builds `callback_url = f"{request.url.scheme}://{request.url.netloc}/onboarding/openrouter/callback"`. Uvicorn runs with `--proxy-headers` in `ops/entrypoint.sh`, so the scheme follows the proxy.
  - Calls `begin(mode="callback")` and answers `303` to `auth_url(...)`.
- `GET /onboarding/openrouter/callback?code=&state=`:
  - Calls `claim(mode="callback", callback_url=<this request's>)`, then `exchange`, then `check_key`.
  - On `rejected`: save nothing.
  - Otherwise: `save_keys(base_root, openrouter_api_key=key)`.
  - Always answers `303` to `/onboarding/?connect=<ok|no_credit|refused|failed>`, so the code never stays in the address bar.
  - `no_credit` is used when `has_no_credit(...) is True`.
- `GET /onboarding/openrouter/paste`:
  - Calls `begin(mode="paste")`.
  - Renders `onboarding/openrouter_paste.html` with a link (`target="_blank" rel="noopener"`) to `auth_url(pending, None)`, a hidden `state` and a `code` field.
- `POST /onboarding/openrouter/paste` (plain form, fields `state` and `code`): the same as the callback, with `mode="paste"` and no callback check.

**User-facing results (query param, map of fixed sentences, never reflected):**
- `ok` → "OpenRouter is connected."
- `no_credit` → "OpenRouter is connected." plus "Your OpenRouter account has no credit yet, so add credit there or turn on free models to try findajob first." In PR A, show the "add credit" link (`https://openrouter.ai/settings/credits`) only. The "turn on free models" link arrives in B10.
- `refused` → **[approved R5, 2026-11-29]** "That sign-in link has expired or was already used, so nothing was saved. Click Connect OpenRouter to try again."
- `failed` → **[approved R5, 2026-11-29]** "OpenRouter didn't finish the sign-in, so nothing was saved. Click Connect OpenRouter to try again."

**Steps:**
- [ ] Write the failing tests first, using `TestClient(create_app(...), follow_redirects=False)` as `tests/test_web_htmx_guard.py::_build_app` does. Patch `openrouter_connect.exchange` and `openrouter_key.check_key`.
  - Start: `303` to `openrouter.ai/auth` with a challenge, and a record exists.
  - Callback success: `data/.env` holds the key, `os.environ["OPENROUTER_API_KEY"]` is set, and the response is `303 /onboarding/?connect=ok`.
  - Callback with `is_free_tier=true`: `connect=no_credit` and the key is saved.
  - A replayed `state`: refused, nothing saved, and `exchange` not called.
  - A mismatched `state` (a paste record used on the callback): refused, nothing saved.
  - An expired `state` (patch the clock): refused, nothing saved.
  - An unknown `state`: refused.
  - Exchange raises `ExchangeFailed("refused")` (the 403 case): `connect=failed`, nothing saved.
  - `check_key` gives `rejected`: nothing saved.
  - The paste path round trip works.
  - A cross-site POST to `/start` is refused by the middleware (reuse the header pattern in `tests/test_web_cross_site.py`).
  - The guard inventory test passes.
- [ ] Implement the routes as sync `def` handlers. Log `openrouter_connect_started`, `openrouter_connect_refused` (reason) and `openrouter_connect_saved` (no_credit bool), with no secrets.

**Verification:** `uv run pytest tests/test_onboarding_openrouter_routes.py tests/test_web_htmx_guard.py tests/test_web_cross_site.py -q` passes.
**Commit message:**
```
feat(onboarding): Connect OpenRouter sign-in, callback and paste-the-code fallback (#1355)

POST /onboarding/openrouter/start sends the browser to OpenRouter with
a one-time state. GET /onboarding/openrouter/callback refuses an
unknown, used, expired or mismatched state and saves nothing; on a
match it exchanges the code, checks the key with /api/v1/key and
saves it through save_keys, the same path a pasted key takes. The
paste page covers an instance whose address OpenRouter won't return
to. Both POSTs are plain forms, classified in the HTMX-guard inventory.
```

## Task A5 — Step 1 template: Connect button, fallback link, results
**Review tier:** Fable.
**Files:**
- Create `src/findajob/web/templates/onboarding/_connect_openrouter.html` and `src/findajob/web/templates/onboarding/openrouter_paste.html`.
- Modify `src/findajob/web/templates/onboarding/_keys_form.html`: include the partial above the paste form, under a "Or paste a key you already have" heading.
- Modify `src/findajob/web/routes/onboarding.py`: `onboarding_index` reads `connect: str = ""`, maps it through a fixed dict to `connect_message` and `connect_no_credit`, and passes them in the context. `_render_keys_error` passes `None`.
- Create `tests/test_onboarding_connect_render.py`.

**Approved text (verbatim):**
- Button: **Connect OpenRouter**.
- Under it: "Sign in to OpenRouter or create a free account, and findajob does the rest."
- Fallback link to `/onboarding/openrouter/paste`: "Didn't come back here? Paste the code OpenRouter shows you."

**Steps:**
- [ ] Write the failing tests first:
  - `/onboarding/` shows the three strings.
  - `?connect=ok` shows "OpenRouter is connected." in the summary branch (`keys_collected`).
  - `?connect=no_credit` shows the no-credit sentence.
  - `?connect=<anything else>` shows nothing.
  - **Banned-words test:** render `_connect_openrouter.html`, the paste page and every connect message, and assert that none contains (case-insensitive) "OAuth", "PKCE", "429", "rate limit" or "API key". The test is scoped to these surfaces because the unchanged `_keys_form.html` paste form says "API key".
- [ ] Implement. The Connect form is `method="post" action="/onboarding/openrouter/start" hx-boost="false"`, so the browser follows the 303 off-site.

**Verification:** `uv run pytest tests/test_onboarding_connect_render.py tests/test_web_onboarding_routes.py tests/test_onboarding_keys_route.py -q` passes.
**Commit message:**
```
feat(onboarding): show Connect OpenRouter in Step 1 (#1355)

Step 1 leads with "Connect OpenRouter" and a link to paste the code
OpenRouter shows. Pasting a key stays available, unchanged. The page
says "OpenRouter is connected." after a sign-in, and when the account
has no credit it says so and links to add credit.
```

## Task A6 — Live manual check (implementer, on a disposable test instance)
**Review tier:** none (a manual gate, recorded in the PR body).
**Steps:**
- [ ] On a local instance at `http://localhost:<port>`, click Connect, sign in with a test OpenRouter account, and confirm you return to `/onboarding/?connect=…` with a key saved. Delete the test key on OpenRouter afterwards.
- [ ] Confirm that OpenRouter echoes `state` on the callback. If it does not, stop and report: the fix is to put `state` in the `callback_url` query, and the reviewer must see that change.
- [ ] Try the paste path once.
- [ ] Record which address forms OpenRouter accepted (localhost yes or no; `http://<deployment-host>` yes or no), using placeholders only.

**Verification:** written into the PR body.
**Commit message:** none.

## Task A7 — PR A docs
**Review tier:** Fable (with the PR).
**Files:**
- `docs/architecture/web-frontend.md`: the four new routes and their guard classification.
- `docs/getting-started/api-keys.md`: the Connect path first, with the paste path kept.
- `docs/architecture/data-ownership.md`: `data/openrouter_connect.json`.
- `docs/architecture/file-map.md`: the new modules and templates.
- `SECURITY.md`: an onboarding item. The sign-in key is a normal user key with no limit or expiry unless the operator sets one on OpenRouter. Report a `state` bypass or a code or key in logs or URLs.
- `CHANGELOG.md` `[Unreleased]`: an entry under Added.
- The spec: add "Decisions made during implementation" with interpretations 1–3.

**Verification:** `uv run pytest tests/test_docs*.py -q` if such tests exist (`ls tests | grep -i doc`).
**Commit message:**
```
docs: Connect OpenRouter routes, key handling and sign-in state (#1355)
```

---

# PR B — Free mode and the cap pause

## Task B1 — `config/free_models.yaml`, the loader and the shipping rules
**Review tier:** Opus. The maintainer approves the id list in PR review.
**Files:**
- Create `config/free_models.yaml`.
- Modify `src/findajob/llm/model_resolver.py`: add `FREE_MODELS_FILENAME`, `load_free_models()` and `free_mode_enabled()`.
- Modify `.dockerignore`: add `!config/free_models.yaml`.
- Modify `.gitignore`: add `config/free_mode.yaml`.
- Modify `tests/conftest.py`: add an autouse `_free_mode_absent` fixture.
- Create `tests/test_free_models_list.py`.

**The file shape:**
```yaml
# Vetted free models for free mode (#1355). Shipped with the image and re-copied on start.
# Each value must be a concrete vendor/model:free id. Router ids and aliases are refused.
free_models:
  job_scorer: <id>:free
  ...
```

**Proposed ids (UNVERIFIED — for maintainer approval in PR B).** Role coverage is required for every triage and prep role (D6), plus `onboarding_interviewer` and `voice_processor` (interpretation 9). The candidates below are starting points to check, not facts:

| Role | Candidate to verify |
|---|---|
| (superseded) | The planning-time candidates above this note are gone: none of them was listed on 2026-11-29. |

**Live list, checked 2026-11-29 (keyless `GET /api/v1/models`): 10 `:free` ids.** Pick each role's id from the list as it stands at build time, not from this snapshot.

`baidu/ernie-5.5-flash-preview:free` (1,024,000 ctx), `google/gemma-4-26b-a4b-it:free` (262,144), `google/gemma-4-31b-it:free` (262,144), `liquid/lfm-3-1.7b:free` (262,144), `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` (256,000), `nvidia/nemotron-3-ultra-550b-a55b:free` (1,000,000), `nvidia/nemotron-3.5-lightning:free` (1,000,000), `nvidia/nemotron-3.5-super-vl:free` (1,000,000), `particle-ai/particle-1:free` (1,048,576), `recursive/flint-v1.0:free` (262,144).

**Quality rule (R2, pending the maintainer's ruling).** For each role, run a short quality test: one scored job, and one tailored résumé section where the role writes one, with synthetic inputs only. Put the results in the PR. A role whose output is not usable goes on the D6 refusal list; it is not forced into coverage.

**How the implementer verifies the ids live** (keyless; no job data is sent):
```
curl -s https://openrouter.ai/api/v1/models | python3 -I -c "import json,sys; d=json.load(sys.stdin)['data']; [print(m['id'], m.get('context_length')) for m in d if m['id'].endswith(':free')]"
```
Keep an id only if:
1. it appears in that list;
2. `reject_reason(id) is None` and `parse_model_id(id).free` is true;
3. its context length is at least the role's prompt size plus its `max_tokens` (`role_max_tokens()`);
4. it is not an `openrouter/…` id.

Replace any candidate that fails. Paste the command output (ids only) into the PR body. Write `# verified against /api/v1/models on <date>` in the file header. Research roles lose web search on free models; the Models page already says so (`MSG_NO_SEARCH`).

**Steps:**
- [ ] Write the failing tests first:
  - `load_free_models(config_dir=tmp)` returns `{role: id}` for valid entries.
  - It refuses (skips, with a `free_model_refused` event and the `reason`) `openrouter/free`, `~vendor/x`, `vendor/x:beta`, a non-`:free` `vendor/x`, and a role that is not in `choosable_roles()`.
  - A missing or unreadable file gives `{}` and emits one `free_models_unreadable` event per file version (reuse `_report_once`).
  - **Shipped-file test:** the real `config/free_models.yaml` loads with no refusal, and covers every role in a module constant `FREE_MODE_REQUIRED_ROLES` (defined in B5): the triage and prep roles plus `onboarding_interviewer` and `voice_processor`.
  - `.dockerignore` re-includes `config/free_models.yaml` and does **not** name `config/free_mode.yaml`. Mirror `tests/test_model_resolver.py::test_dockerignore_re_includes_do_not_name_the_override_file`.
  - `.gitignore` lists `config/free_mode.yaml`. The flag file name does not match `*.example`.
- [ ] Implement in `model_resolver.py`, keeping its "imports only paths, audit, yaml" rule:
  - `FREE_MODELS_FILENAME = "free_models.yaml"`.
  - `FREE_MODE_FILENAME = "free_mode.yaml"`, the flag file. It is written by B2.
  - The free-model loader requires `parse_model_id(v) is not None and parse_model_id(v).free`.
- [ ] Add the `conftest.py` autouse fixture `_free_mode_absent`: point `model_resolver.FREE_MODE_FILENAME` at `free_mode.absent.yaml`, and point the pause file (B4) at `tmp_path`. Add an opt-in fixture `free_mode_on(tmp_path)` that writes a tmp config dir with roles, a free list and the flag.

**Verification:** `uv run pytest tests/test_free_models_list.py tests/test_model_resolver.py -q` passes.
**Commit message:**
```
feat(models): ship a vetted list of free models, one per covered role (#1355)

config/free_models.yaml maps each role free mode covers to one
vendor/model:free id. It ships in the image (.dockerignore re-includes
it), so a release can update the list. A router id, an alias or a
non-free id is refused at load time with the Models page's
reject_reason check. The list covers every triage and prep role.
```

## Task B2 — The free-mode flag and resolver precedence
**Review tier:** Opus.
**Files:** modify `src/findajob/llm/model_resolver.py`. Extend `tests/test_model_resolver.py`.
**Steps:**
- [ ] Write the failing tests first:
  - Flag on and role in the list: `resolve()` returns `source="free_mode"` and the free id, **even with an override present**.
  - Flag on and role not in the list: the override is used, else the default.
  - Flag off: overrides and defaults are unchanged.
  - Turning the flag on and then off leaves `model_overrides.yaml` byte-identical (anti-goal: never lose the operator's choices).
  - A `roles_dir` not named `roles` reads no flag (same rule as `_locate`).
  - An unreadable flag file means off.
- [ ] Implement:
  - `ResolvedModel.source: Literal["free_mode", "override", "default"]`.
  - `free_mode_enabled(config_dir)` reads `enabled: true` from `config/free_mode.yaml`.
  - `set_free_mode(enabled: bool, *, config_dir)` writes atomically under `_write_lock` as `_write_unlocked` does, with mode `0600`. Off writes `enabled: false`; it never deletes the file.
  - In `resolve()`, before the override branch and only when `cfg is not None and raw.startswith("openrouter:")`: if the flag is on and the role is in `load_free_models(cfg)`, return the free-mode model.
  - Update the module docstring to name three inputs.

**Verification:** `uv run pytest tests/test_model_resolver.py tests/test_openrouter_model_choice.py -q` passes.
**Commit message:**
```
feat(models): free mode wins over Models-page choices while it is on (#1355)

config/free_mode.yaml is a separate setting, kept out of the image so
a restart never resets it. While it is on, a role with a vetted free
model calls that model. The operator's choices in model_overrides.yaml
are never touched and apply again when free mode is turned off.
```

## Task B3 — Migration 0019: `paused` for background tasks and speculative requests
**Review tier:** Opus. Adds the `migration-required` label.
**Files:**
- Create `src/findajob/migrations/0019_paused_status.sql`.
- Modify `tests/test_migrations_append_only.py` (`_PINNED`), the schema snapshot (`UPDATE_SCHEMA_SNAPSHOT=1 uv run pytest tests/test_schema_baseline_fresh.py`), and `tests/test_background_tasks_schema.py`.
- Modify `CHANGELOG.md`: a `### Migration required` entry.

**Steps:**
- [ ] Write the failing test first: inserting `status='paused'` into `background_tasks` and into `speculative_requests` succeeds after `apply_pending`. Today it fails the CHECK.
- [ ] Write the migration by the recipe in `src/findajob/migrations/README.md`, with `0014_rebuild_background_tasks.sql` as the model:
  - Rebuild `background_tasks` with `status IN ('running','succeeded','failed','paused')`, keeping the kind list exactly.
  - Rebuild `speculative_requests` with `'paused'` added. Copy every column by name, as in `0001_initial.sql` lines 161–179.
  - For both, carry the AUTOINCREMENT counter and recreate all four indexes.
  - No BEGIN, COMMIT or PRAGMA. Comments stay outside statements.
- [ ] Regenerate the snapshot and check that only these two tables differ. Pin the SHA-256.

**Verification:** `uv run pytest tests/test_migrations_append_only.py tests/test_schema_baseline_fresh.py tests/test_schema_baseline_legacy.py tests/test_migrations_canonical_shape.py tests/test_background_tasks_schema.py -q` passes.
**Commit message:**
```
feat(db): background tasks and speculative requests can be "paused" (#1355)

Migration 0019 rebuilds both tables to allow status='paused', so work
stopped by the free daily limit is recorded as paused, not failed.
Migration required: the container applies it on start.
```

## Task B4 — The shared pause exception, pause state and resume text
**Review tier:** Opus.
**Files:**
- Modify `src/findajob/llm/openrouter.py`: add `FreeModelsPaused` next to `LLMSpendCeilingExceeded`.
- Create `src/findajob/llm/free_mode.py` and `tests/test_free_mode_state.py`.

**Contract:**
```python
class FreeModelsPaused(Exception):
    """Raised when free-mode work must stop without failing (#1355).

    NOT a subclass of OpenRouterError (same reasoning as LLMSpendCeilingExceeded):
    a caller that swallows normal LLM errors must not swallow this.
    reason: "daily_cap" | "model_unavailable" | "busy"
    """
    def __init__(self, *, reason: str, role: str, resume_at: datetime | None = None) -> None: ...
```

`src/findajob/llm/free_mode.py` imports `openrouter` for the exception at module level. `openrouter` imports `free_mode` only inside functions, the same deferred pattern as `_check_call_gate`. The module provides:
- `PAUSE_RELPATH = "data/free_mode_pause.json"`;
- `record_pause(resume_at, role, *, base=None)`, `active_pause(now=None) -> Pause | None` (it clears itself: a `resume_at` at or before now reads as none), and `clear_pause()`;
- `next_utc_midnight(now)`;
- `message_for(exc_or_pause, *, now=None, tz=None) -> str`.

**Texts (verbatim):**
- `daily_cap`: "findajob has used today's free requests and will continue at {time}, or you can switch back to paid models now."
  - `{time}` is `resume_at` in `timeutil.local_zoneinfo()`, formatted `f"{h}:{MM} {AM/PM}"` with no leading zero ("4:00 PM").
  - It is prefixed with "tomorrow at " in place of "at " when the resume's local date is after today's local date.
- `model_unavailable`: "A free model findajob uses isn't available right now. Switch back to paid models, or try again later."
- `busy`: interpretation 5 **[proposed text]**.
- D6 refusal: "This step needs paid models. Add credit on OpenRouter to use it."

**Steps:**
- [ ] Write the failing tests first:
  - `issubclass(FreeModelsPaused, OpenRouterError)` is False.
  - `record_pause`, then `active_pause`, round trips. After `resume_at`, `active_pause()` is None.
  - With `tz="America/Los_Angeles"`, `now` = 10:00 local and resume = 16:00 local the same day: the text contains "at 4:00 PM" and not "tomorrow".
  - With resume = 16:00 local the next day: "tomorrow at 4:00 PM".
  - A resume after local midnight but the same UTC day still says "tomorrow" (the instance timezone decides).
  - A corrupt pause file reads as no pause, and emits `free_mode_pause_unreadable` once.
- [ ] Implement. Write the pause file with `env_file.write_private`.

**Verification:** `uv run pytest tests/test_free_mode_state.py -q` passes.
**Commit message:**
```
feat(llm): one shared FreeModelsPaused exception, pause state and resume text (#1355)

FreeModelsPaused is not an OpenRouterError, so code that swallows LLM
errors can't swallow it. The daily-cap pause is kept in
data/free_mode_pause.json and clears itself at the resume time. The
banner text names the resume time in the instance's timezone and says
"tomorrow" when it falls on a later local day.
```

## Task B5 — The transport: cap detection, busy, D7, the call gate and deny
**Review tier:** Opus.
**Files:**
- Modify `src/findajob/llm/openrouter.py`:
  - `_raise_for_http_error` (the 429 branch near line 1127);
  - `complete()` and `complete_stream()`;
  - `_load_role`;
  - `_provider_block`.
- Modify `src/findajob/llm/free_mode.py`: `classify_free_429`, `check_call_gate`, `FREE_MODE_REQUIRED_ROLES`.
- Create `tests/test_openrouter_free_mode.py`.

**Steps:**
- [ ] Write the failing tests first. Patch `urlopen` with an `HTTPError` that carries headers, and patch `openrouter_key.check_key`.
  1. Free-mode role, three 429s, `/key` shows `remaining=0`, header `X-RateLimit-Reset` set: `FreeModelsPaused(reason="daily_cap")` with `resume_at` from the header (ms), the pause file is written, and there were 3 attempts (the existing retry ran first).
  2. The same with no reset header: `resume_at` is the next 00:00 UTC.
  3. `/key` gives `unknown`; headers show `Remaining: "0"` and a reset 30 s away: `reason="busy"` and **no** pause file.
  4. The same with a reset 3 h away: `daily_cap`.
  5. A 429 with no headers and `/key` showing `remaining=5`: `busy`.
  6. A free-mode id unavailable (404 "no endpoints found"): `FreeModelsPaused(reason="model_unavailable")`, and `_note_model_unavailable` still called (`model_unavailable` event emitted).
  7. The same refusal for an **override** `:free` id: today's `OpenRouterError` (no D7).
  8. A pause active and a free-mode role called: raises `daily_cap` **before** any `urlopen` (the call-level gate).
  9. A pause active and a role not on `:free`: proceeds.
  10. `_provider_block`: a free-mode `:free` id gives no `data_collection: deny`; a default id still gets the deny; a `model=` keyword `:free` id still gets the deny.
  11. `complete_stream`: the daily-cap case raises `FreeModelsPaused` from the generator; it does not yield a `StreamError`.
  12. A non-free role's 429 behaves as today.
- [ ] Implement:
  - `OpenRouterError`: add `rate_limit_remaining: str | None` and `rate_limit_reset: str | None`. Set them in the 429 branch from `e.headers.get("X-RateLimit-Remaining")` and `e.headers.get("X-RateLimit-Reset")`.
  - `_load_role`: return `resolved.source` (rename the last tuple item to `source`). `_provider_block(..., deny_optional: bool)`, where `deny_optional = source in ("override", "free_mode")`. Keep the docstring rule, updated to name free mode.
  - After `_check_call_gate()` and `_load_role`, call `_check_free_pause_gate(role, model)`, a deferred import of `free_mode.check_call_gate`. It raises when `parse_model_id(model).free` and `active_pause()`.
  - On the final failure of a `:free` call:
    - `kind == "rate_limit"`: call `free_mode.classify_free_429(last_err, key, role)`, which applies interpretation 7, writes the pause on a cap, and returns the exception to raise.
    - `model_unavailable and source == "free_mode"`: call `_note_model_unavailable` first, then raise `FreeModelsPaused("model_unavailable")`.
  - Mirror the same in `complete_stream`'s final-attempt branch.
  - Log `free_mode_paused` (reason, role, resume_at) and `free_mode_busy` (role).

**Verification:** `uv run pytest tests/test_openrouter_free_mode.py tests/test_llm_openrouter.py tests/test_openrouter_stream.py tests/test_openrouter_model_choice.py tests/test_openrouter_spend_ceiling.py -q` passes.
**Commit message:**
```
feat(llm): free calls pause on the daily limit instead of failing (#1355)

A :free call still gets the usual retry for the per-minute limit. If
it is still limited and /api/v1/key (or the 429's own headers) shows
the daily count is used up, the transport records the pause and raises
FreeModelsPaused; any other leftover limit is "busy". A vetted free
model that is gone pauses too, and still sends the "model unavailable"
notice. While a pause is on, a free call stops before any request. A
free-mode id goes without data_collection: deny, as an operator's own
:free override does.
```

## Task B6 — Background-task recording: "paused", not "failed"
**Review tier:** Opus.
**Files:** modify `src/findajob/background_tasks.py` and `tests/test_background_tasks_writeback.py`.
**Steps:**
- [ ] Write the failing tests first:
  - `writeback_subprocess` with `FreeModelsPaused` raised inside records `status='paused'`, with `error_message` set to the user sentence.
  - `SystemExit(PAUSED_EXIT_CODE)` raised `from` a `FreeModelsPaused` also records `paused`.
  - `writeback_sync` does the same.
  - Other exceptions still record `failed`.
  - `record_paused` only updates `running` rows.
- [ ] Implement:
  - `PAUSED_EXIT_CODE = 4`;
  - `record_paused(conn, task_id, message)`;
  - `is_pause(exc) -> bool`: `FreeModelsPaused`, or a `SystemExit` whose code is 4, walking `__cause__`;
  - `pause_message(exc) -> str`.

  Use a deferred import of `findajob.llm.openrouter` inside the functions to avoid an import cycle. Update the module docstring (status values).

**Verification:** `uv run pytest tests/test_background_tasks_writeback.py tests/test_background_tasks.py -q` passes.
**Commit message:**
```
feat(tasks): a run stopped by the free daily limit is recorded "paused" (#1355)
```

## Task B7 — Callers, part 1: role_runner, scoring and triage
**Review tier:** Opus.
**Files:**
- `src/findajob/llm/role_runner.py`: `except (LLMSpendCeilingExceeded, FreeModelsPaused): raise`.
- `src/findajob/scoring.py`: `score_job` lets `FreeModelsPaused` propagate. It is not an `OpenRouterError`, so no `_manual_review` row is written.
- `src/findajob/triage/orchestrator.py`.
- `src/findajob/triage/null_score_retry.py`.
- `scripts/rescore_all.py`.
- Tests: `tests/test_role_runner_free_mode.py`, `tests/test_triage_free_mode.py` and `tests/test_triage_null_retry.py`.

**Steps:**
- [ ] Write the failing tests first:
  - `run_role` re-raises `FreeModelsPaused`.
  - `score_job` raises it, with no manual-review dict.
  - Triage with 5 enriched jobs, where the second raises `daily_cap`: the remaining futures are cancelled, jobs not scored stay `stage='enriched'`, no `score_status='manual_review'` row and no `score_error` count for them, one `scoring_paused` event is logged, and `score_null_manual_review_rows` is skipped.
  - A `busy` pause on one job: that job stays `enriched` (`score_skipped_busy` event), and the others are scored.
  - A pause already active at Phase 2 start: no `score_job` call, and every job stays `enriched`.
  - Null retry stops on the first pause and leaves the rest.
- [ ] Implement:
  - At the top of Phase 2 (`orchestrator.py` around line 531), call `free_mode.launch_refusal("triage")` (B9). If refused, log `scoring_paused` and skip scoring and null retry. Ingest has already run.
  - In the `as_completed` loop, add `except FreeModelsPaused as e:` **before** `except Exception` (line 563):
    - `daily_cap` or `model_unavailable`: set `paused`, cancel the pending futures, `continue`;
    - `busy`: skip the job.
  - After the loop, skip null retry when paused.
  - In `null_score_retry.py`, add the same branch before line 58's `except Exception`.
  - In `rescore_all.py`, stop on a pause and print the sentence.

**Verification:** `uv run pytest tests/test_role_runner_free_mode.py tests/test_triage_free_mode.py tests/test_triage_null_retry.py tests/test_scoring.py tests/test_role_runner_spend_ceiling.py -q` passes.
**Commit message:**
```
feat(triage): the free daily limit leaves remaining jobs unscored for the next run (#1355)

Scoring stops at the first daily-limit pause: queued jobs are not
sent, and every job not yet scored stays "enriched", so the next run
picks it up. A busy free model skips that job only. No job is marked
for manual review or counted as an error because of the free limit.
```

## Task B8 — Callers, part 2: prep, find_contacts, interview prep, speculative, discoverer, onboarding
**Review tier:** Opus.
**Files and steps** (write each test first):
- [ ] **Prep Phase A** (`src/findajob/prep/orchestrator.py`, the `except LLMSpendCeilingExceeded` near line 679). Add `except FreeModelsPaused as exc:` **first**. It calls a new `_handle_prep_pause(conn, job_id, phase="a", exc, task_id)`, which:
  - calls `reset_prep_to_scored(conn, job_id, reason=f"free_mode_{exc.reason}", task_id=task_id)`;
  - writes **no** `.failed_prep` sentinel and sends **no** `prep_failure` ntfy;
  - logs `prep_paused`;
  - sends ntfy `kind="prep_paused"` with the `message_for(exc)` text;
  - raises `SystemExit(PAUSED_EXIT_CODE) from exc`.
- [ ] **Prep Phase B** (near line 1038): the same, using `_handle_phase_b_failure`'s guarded reset to `briefing_ready`. Add a `notify=False` flag to that helper so the `prep_failure` ntfy is skipped. Then send the paused ntfy.
- [ ] **`find_contacts` subprocess** (`orchestrator.py` around line 929). Catch `subprocess.CalledProcessError` with `returncode == PAUSED_EXIT_CODE` before the generic handler. Treat it as `FreeModelsPaused(reason="daily_cap" if active_pause() else "busy", role="outreach_drafter")`.
- [ ] In `src/findajob/find_contacts.py`, the outreach `complete()` call lets `FreeModelsPaused` propagate, and `main()` catches it and calls `sys.exit(PAUSED_EXIT_CODE)`.
- [ ] **Prep `main()`**: `FreeModelsPaused` never reaches `except Exception` (it is converted to `SystemExit` inside the phases). Add a test that `_recover_from_unhandled_exception` is not called and no `prep_failed` event is logged.
- [ ] **Interview orchestrator** (`src/findajob/interview/orchestrator.py`, the `except` blocks at lines 349, 365, 515 and 584): add `except FreeModelsPaused: raise` before each catch-all. Then `writeback_subprocess` records `paused`. The `interview_prep_failed` ntfy is not sent; send `kind="interview_prep_paused"` instead. Check the materials-route podcast, study guide and flashcards (`writeback_sync`) with one test each, asserting `paused`.
- [ ] **Speculative runner** (`src/findajob/speculative/runner.py`): in both stage `try` blocks, add `except FreeModelsPaused as e:` before `except Exception`. It sets `status='paused'` and `error_message=message_for(e)` (new `_mark_paused`), logs `speculative_research_paused`, and re-raises so `run_speculative_research.py`'s writeback records `paused`. Add a `paused` branch to `src/findajob/web/templates/speculative/_status_fragment.html` showing the message and the existing Regenerate form (`post_regenerate` already allows any status except `researching`).
- [ ] **Discoverer** (`src/findajob/discoverer/runner.py`): add `except FreeModelsPaused` before the final `except Exception`. Return `RunResult(success=False, error=message_for(e), ...)` with `log_event("discovery_paused")` and **no** "discovery: unhandled error" ntfy. At the start of `run()`, call `launch_refusal("discover")` and return paused with no call.
- [ ] **Voice processor** (`src/findajob/onboarding/voice_processor.py` line 117): let `FreeModelsPaused` propagate. The injector maps it to the cap sentence through B11.
- [ ] **Onboarding interview:**
  - `interview_runner._translate` accepts `FreeModelsPaused` and returns `InterviewRunnerError(message_for(e), kind="free_paused")`.
  - `run_turn` (line 191) adds the except.
  - In `src/findajob/web/routes/onboarding_interview.py`, the pre-SSE gate near line 826 also checks `free_mode.launch_refusal("onboarding_interview")`. It returns JSON `{"detail": <sentence>}` with the same status path the 402 case uses in `static/onboarding-stream.js` (read it, and reuse the branch that shows `detail`).
  - The in-generator `except LLMSpendCeilingExceeded` near line 739 gets a sibling `except FreeModelsPaused` that yields the same SSE error with the cap sentence.
- [ ] **`analyze_feedback`**: planning grep found no LLM call in `src/findajob/analyze_feedback.py` (only config, DB and ntfy imports). There is nothing to change. The guard test (B12) catches a future call.
- Tests: extend `tests/test_prep_phase_split.py`, `tests/test_find_contacts.py`, `tests/test_speculative_runner.py`, `tests/discoverer/`, `tests/test_interview_runner_spend_ceiling.py` (as a sibling `tests/test_interview_runner_free_mode.py`) and `tests/test_onboarding_interview_stream_route.py`. Each asserts: no failed record, no failure ntfy kind, the correct reset stage, and task `status='paused'`.

**Verification:** `uv run pytest tests/test_prep_phase_split.py tests/test_find_contacts.py tests/test_speculative_runner.py tests/discoverer tests/test_interview_runner_free_mode.py tests/test_onboarding_interview_stream_route.py tests/test_onboarding_voice_processor.py -q` passes.
**Commit message:**
```
feat: every free-mode caller pauses instead of failing (#1355)

Prep resets as it does after a failure (Phase A to scored, Phase B to
briefing_ready) but writes no failure sentinel or failure notice and
records its task "paused". The contacts step reports a pause to prep
with exit code 4. Interview prep, speculative research, company
discovery, writing-style cleanup and the setup interview stop with the
cap sentence. Nothing is marked failed because of the free limit.
```

## Task B9 — The launch gate and the D6 refusal
**Review tier:** Opus.
**Files:**
- `src/findajob/llm/free_mode.py`: `KIND_ROLES`, `launch_refusal(kind, *, config_dir=None) -> str | None`.
- Every `check_launch_gate` site: `src/findajob/web/routes/board_actions.py` (lines 474, 530, 710, 844 and 999), `src/findajob/web/routes/materials.py` (698, 862, 1045 and 1113), `src/findajob/web/routes/speculative.py` (114 and 216) and `src/findajob/web/cron_dispatch.py` (53, for the `discover` slug).
- Create `tests/test_free_mode_launch_gate.py`.

**Contract:**
- `KIND_ROLES` maps each launch kind to its roles. Derive the roles from the real call sites, not memory:
  - `prep` and `prep_phase_b`: `orchestrator.py` lines 521–916 plus `outreach_drafter`;
  - `interview_prep`, `study_guide`, `flashcards`, `podcast`;
  - `speculative_research`: `candidate_led_briefing`, `speculative_roles_synth`;
  - `triage`: `job_scorer`;
  - `discover`: `company_discoverer`;
  - `onboarding_interview`.
- `launch_refusal`:
  - Returns `None` when no role in the kind resolves to a `:free` id **and** free mode is off.
  - When a pause is active and any role resolves to `:free`: returns the cap sentence. Mixed work is refused whole.
  - When free mode is on, a role in the kind is not in the vetted list, and `openrouter_key.has_no_credit(current_key, check_key(...).info) is True` (cache this for 5 min, as `openrouter_credits` does): returns the D6 sentence (interpretation 4).
  - Otherwise returns `None`.
- `FREE_MODE_REQUIRED_ROLES` = the union of the `prep`, `prep_phase_b` and `triage` roles plus `onboarding_interviewer` and `voice_processor`. B1's shipped-file test imports it.

**Steps:**
- [ ] Write the failing tests first:
  - A pause active: POST `/board/jobs/{fp}/prep` returns 409 with the cap sentence, and nothing is claimed (the stage is unchanged).
  - The same for interview, speculative and materials launches (one parametrised test each).
  - The pause expired: the gate passes.
  - "Switch back to paid models" (B10): the gate passes at once.
  - Free mode on, `interview_prep` not in the vetted list, `is_free_tier=true`: 409 with "This step needs paid models. Add credit on OpenRouter to use it."
  - The same with credit: allowed.
  - `has_no_credit` returns `None`: allowed.
- [ ] Implement. Each site calls `launch_refusal(<kind>)` right after `check_launch_gate` and raises `HTTPException(status_code=409, detail=<sentence>)`, the same response shape as the 402 spend case. Check that each site's template shows `detail` (`tests/test_routes_spend_ceiling_launch_gate.py` shows how).

**Verification:** `uv run pytest tests/test_free_mode_launch_gate.py tests/test_routes_spend_ceiling_launch_gate.py -q` passes.
**Commit message:**
```
feat: refuse new free-mode work during a pause, and paid-only steps without credit (#1355)

While the free daily limit is paused, any launch that would call a
free model is refused before it starts, whole, and shows the resume
time. In free mode on an account with no credit, a step with no vetted
free model is refused up front: "This step needs paid models. Add
credit on OpenRouter to use it."
```

## Task B10 — The switch: label, then confirm; "Switch back to paid models"
**Review tier:** Opus.
**Files:**
- Create `src/findajob/web/routes/settings_free_mode.py`. Include it in `routes/__init__.py` **without** `_guard` (it must work before onboarding completes) and without `_htmx` (plain forms).
- Create `src/findajob/web/templates/settings/free_mode.html`.
- Modify `tests/test_web_htmx_guard.py`: add `("POST", "/settings/free-mode/on")` and `("POST", "/settings/free-mode/off")` to `PLAIN_FORM_ROUTES`.
- Create `tests/test_routes_free_mode_switch.py`.

**Routes:**
- `GET /settings/free-mode/?next=<onboarding|models>` renders:
  - the heading **Use free models**;
  - the label, verbatim: "Free models may keep or learn from what you send them, and they stop after a daily limit.";
  - a confirm form posting to `/on` with a hidden `confirm=1` and `next`.
- `POST /settings/free-mode/on`:
  - Writes the flag through `set_free_mode(True)` **only** when `confirm == "1"`. Otherwise it re-renders the label page and writes nothing.
  - Records the change with `record_lever(conn, "free_mode", changed_by="free_mode_switch", ...)`, wrapped like `settings_models._record`.
  - Answers 303 to `next`.
- `POST /settings/free-mode/off` ("Switch back to paid models"): calls `set_free_mode(False)` and `clear_pause()`, records the change, and answers 303 to `next`.
- `next` is mapped through `{"onboarding": "/onboarding/", "models": "/settings/models/"}`, defaulting to `/settings/models/`. Never redirect to a raw URL.

**Steps:**
- [ ] Write the failing tests first:
  - GET shows the label, and the flag file does not exist afterwards.
  - POST `/on` without `confirm` writes nothing and shows the label.
  - With `confirm`: the flag is on, and `resolve("job_scorer")` gives `source="free_mode"`.
  - `/off` clears the flag and the pause, and overrides are unchanged.
  - `next=https://evil.example` redirects to `/settings/models/`.
  - A cross-site POST is refused.
  - **Nightly-run anti-goal:** with no confirmed flag, a triage run resolves no free ids. Assert `resolve()` for every listed role while the flag file is absent.

**Verification:** `uv run pytest tests/test_routes_free_mode_switch.py tests/test_web_htmx_guard.py tests/test_web_cross_site.py -q` passes.
**Commit message:**
```
feat(settings): turn free mode on only after the privacy label is shown (#1355)

"Use free models" shows the label first; the flag is written only when
the operator confirms. "Switch back to paid models" turns free mode
off and clears any pause at once. The operator's own Models-page
choices are untouched either way.
```

## Task B11 — Surfaces: onboarding, the Models page, the banner, and finalize with a $0 key
**Review tier:** Opus.
**Files:**
- `src/findajob/web/templates/onboarding/_connect_openrouter.html` and `_keys_form.html`: the no-credit sentence gets a "Use free models" link to `/settings/free-mode/?next=onboarding`.
- `src/findajob/web/routes/settings_models.py`, `src/findajob/web/templates/settings/models.html` and `_models_row.html`:
  - a free-mode block with **Use free models** or **Switch back to paid models**;
  - covered rows show "free mode is on" (`Row.free_mode = resolved.source == "free_mode"`);
  - `is_override` stays `source == "override"`;
  - the `MSG_FREE` warning shows on free-mode rows.
- `src/findajob/web/app.py`: add a `free_mode_banner` template global (a deferred-import wrapper, like `spend_chip_context_for_template`) that returns the cap sentence when `active_pause()`.
- `src/findajob/web/templates/base.html` (or `_nav.html`, wherever the spend banner renders): the banner with a plain form POST to `/settings/free-mode/off`.
- `src/findajob/onboarding/injector.py` line 485: when `free_mode_enabled()`, check the key with `openrouter_key.check_key(key).status != "rejected"` in place of `verify_openrouter_key` (no paid call). Otherwise keep today's check.
- Tests: `tests/test_routes_settings_models.py`, `tests/test_free_mode_banner.py`, `tests/test_onboarding_injector.py`.

**Steps:**
- [ ] Write the failing tests first:
  - The Models page with free mode on shows "free mode is on" on covered rows and not on others.
  - The banner shows the cap sentence and the button during a pause, and nothing after it.
  - **Finalize with a $0 connected key and free mode on:** `inject(...)` succeeds, `verify_openrouter_key` is not called (patch it to fail the test), and `check_key` was called.
  - With free mode off: today's behaviour (the smoke check runs).
  - The onboarding no-credit result shows the "Use free models" link.

**Verification:** `uv run pytest tests/test_routes_settings_models.py tests/test_free_mode_banner.py tests/test_onboarding_injector.py tests/test_onboarding_connect_render.py -q` passes.
**Commit message:**
```
feat(ui): free-mode switch on the Models page and in onboarding, plus the pause banner (#1355)

The Models page marks the rows free mode covers. A banner shows while
the free daily limit is paused, with "Switch back to paid models".
Finishing setup in free mode checks the key without a paid call, so a
new account with no credit can finish onboarding.
```

## Task B12 — Guard test: the list of free-mode callers
**Review tier:** Opus.
**Files:** create `tests/test_free_mode_callers.py`.
**Steps:**
- [ ] Use AST to scan `src/findajob/**/*.py` and `scripts/*.py` (excluding `scripts/diag/`) for calls to `complete`, `complete_stream`, `run_role`, `score_job`, `redact_voice_samples`, `process_voice_samples`, `run_research`, the discoverer `run` and `run_turn`. Collect `(module, function)`.
- [ ] Compare the result against a `FREE_MODE_CALLERS` dict in the test. Each entry maps the caller to the test that proves it pauses rather than fails, for example `"src/findajob/scoring.py": "tests/test_triage_free_mode.py::test_cap_leaves_jobs_enriched"`.
  - A new caller not in the dict fails, with "classify this caller: make it pause on FreeModelsPaused and name its test here".
  - A listed caller that no longer exists fails too.
- [ ] Assert that every named test node id exists (collect with `pytest --collect-only -q <file>` through `subprocess` with `sys.executable`, or check the function name by AST).
- [ ] Add a second check: every `except Exception` or `except BaseException` in a listed caller's module is preceded in the same `try` by an `except FreeModelsPaused` or `except (…FreeModelsPaused…)` handler, or by a handler for an enclosing re-raise. Keep this to the listed modules.

**Verification:** `uv run pytest tests/test_free_mode_callers.py -q` passes.
**Commit message:**
```
test: list every free-mode caller so a new one can't skip the pause (#1355)
```

## Task B13 — Live manual check (implementer, on a disposable test instance)
**Review tier:** none (recorded in the PR body).
**Steps:**
- [ ] Re-run the B1 curl and confirm every id in `config/free_models.yaml` is still listed.
- [ ] With a test account in free mode, run one onboarding interview turn and one triage scoring of 2–3 jobs. Confirm that the calls go through and that `pipeline.jsonl` shows a free id in `cost_log.model`.
- [ ] Do not try to burn the daily cap live. The cap path is covered by unit tests.
- [ ] Record the real `/api/v1/key` `free_model_daily_requests` shape (field names only) in the PR body.

**Commit message:** none.

## Task B14 — PR B docs
**Review tier:** Opus (with the PR).
**Files:**
- `docs/operations/config-reference.md`: new sections for `config/free_models.yaml` (shipped and re-copied on start) and `config/free_mode.yaml` (operator state, kept across restarts, not in the image).
- `docs/architecture/data-ownership.md`: `config/free_mode.yaml` (back up: yes) and `data/free_mode_pause.json` (safe to lose).
- `docs/architecture/models-and-paths.md`: resolver precedence (free mode, then overrides, then default) and the deny rule.
- `docs/architecture/web-frontend.md`: the `/settings/free-mode/` routes and the banner.
- `docs/architecture/board-lifecycle.md`: the prep pause reset (no failure recorded) and the `paused` task and speculative status.
- `docs/architecture/file-map.md`: the new modules and tests.
- `SECURITY.md` line 45: extend the deny exception to free-mode ids.
- `docs/operations/data-handling.md`: the privacy note, using the label sentence.
- `docs/getting-started/api-keys.md` and `docs/getting-started/cost.md`: free mode, its limits, and how to switch back.
- `CHANGELOG.md`: Added, plus `### Migration required` (migration 0019).
- The spec: add interpretations 4–10 under "Decisions made during implementation".

**Commit message:**
```
docs: free mode, the vetted list, the pause and its migration (#1355)
```

---

## Documentation Impact

| Surface | PR A | PR B |
|---|---|---|
| `README.md` | None (the quick start still points at Step 1) | None |
| `docs/getting-started/api-keys.md` | Connect OpenRouter first, paste a key second | Free mode, its daily limit, switching back |
| `docs/getting-started/cost.md` | None | Free mode costs $0, with the privacy and limit trade-off |
| `docs/architecture/web-frontend.md` | Four `/onboarding/openrouter/*` routes and their guard classes | `/settings/free-mode/*`, the banner |
| `docs/architecture/models-and-paths.md` | None | Resolver precedence; free list; deny rule |
| `docs/architecture/board-lifecycle.md` | None | Prep pause reset; `paused` statuses |
| `docs/architecture/data-ownership.md` | `data/openrouter_connect.json` | `config/free_mode.yaml`, `data/free_mode_pause.json` |
| `docs/architecture/file-map.md` | New modules and templates | New modules, migration, tests |
| `docs/operations/config-reference.md` | None (no new env var) | `free_models.yaml`, `free_mode.yaml` |
| `docs/operations/data-handling.md` | The sign-in key is stored like a pasted key | The free-mode privacy note |
| `SECURITY.md` | The sign-in key and `state` in scope | Deny exception extended to free-mode ids |
| `CHANGELOG.md` | Added: Connect OpenRouter | Added: free mode; Migration required: 0019 |
| `AGENTS.md` | None | One clause in "Cost Tracking Is Native" / Pipeline Context: free mode wins over overrides while on |
| The spec | Decisions made during implementation (1–3) | Decisions made during implementation (4–10) |
| Docstrings | `openrouter_key`, `openrouter_connect` | `model_resolver` (three inputs), `openrouter` (`FreeModelsPaused`, `_provider_block`), `background_tasks` (status values), `free_mode` |
| `data/.env.example` | None | None |

## Verification gate (before each PR opens)

**PR A**
- `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/` and `uv run mypy src/findajob/` are clean.
- Focused tests pass: `tests/test_openrouter_key.py`, `tests/test_openrouter_connect_store.py`, `tests/test_openrouter_connect_exchange.py`, `tests/test_onboarding_openrouter_routes.py`, `tests/test_onboarding_connect_render.py`, `tests/test_web_htmx_guard.py`, `tests/test_web_cross_site.py`, `tests/test_onboarding_keys_route.py`, `tests/test_web_onboarding_routes.py` and `tests/test_no_model_ids_in_src.py`.
- The PR body carries an unticked `[ ] A6 live check (operator)` box, and the CHANGELOG entry says "live check pending" (R4).
- One Fable review pass, aimed at: state single use, claim before exchange, no secret in logs or URLs, callback host check, store bounds, middleware order unchanged.
- CI runs the full suite.

**PR B**
- The same lint and type checks.
- The focused tests from B1–B12, plus `tests/test_no_model_ids_in_src.py` and `tests/test_migrations_*.py`.
- B13 is recorded, and the vetted ids are pasted for maintainer approval.
- The `migration-required` label is applied.
- Opus review.
- CI runs the full suite.
- A whole-feature acceptance pass against the spec's anti-goals:
  - grep the banned words on the sign-in surfaces (A5 test);
  - no job is marked failed on a cap (B7 and B8 tests);
  - no free id before the label is confirmed (B10 test);
  - router ids are refused (B1 test);
  - overrides survive on and off (B2 test).

## Self-review checklist

**Spec coverage map**

| Spec section | Tasks |
|---|---|
| Intent, Goals (connect without copying a key) | A1–A5 |
| How the sign-in works (steps 1–5) | A2, A3, A4 |
| D1 (return address plus paste fallback) | A4, A5 |
| D2 (`key_label=findajob` only) | A3 |
| D3 (`/api/v1/key` check, no-credit sentence, pasted key unchanged) | A1, A4, A5 |
| D4 (covers every vetted role, nightly run included, off by default) | B2, B7, B10 |
| D5 (separate setting; overrides kept; "free mode is on" rows; list approved in PR B) | B1, B2, B11 |
| D6 (coverage of triage and prep; pre-launch refusal) | B1, B9 |
| D7 (a gone id pauses; notice still fires) | B5, B8 |
| D8 (every caller pauses; task records paused; guard test) | B3, B6, B7, B8, B12 |
| Approved text table | A5, B4, B10, B11 |
| PR B Vetted list, Setting, Resolver | B1, B2 |
| Switch | B10, B11 |
| Cap detection | B5 |
| Pause state, launch gate | B4, B9 |
| Per kind of work | B7, B8 |
| Banner | B11 |
| Builder calls: busy 429 | B5, B7 |
| Builder calls: no-credit rule | A1 |
| Builder calls: gate refuses mixed work whole, off clears pause | B9, B10 |
| Builder calls: flag survives restart | B1, B2 |
| Builder calls: deny on free ids | B5 |
| Anti-goals | A5, B7, B8, B10, B1, B2 |
| Constraints (no ids in `src/`, middleware order, transport, public repo, plain text) | all tasks; A4, B10 |
| Documentation impact | A7, B14 |

**Placeholder scan.**
- The only open values are the free-model ids in B1. They are deliberately marked as an unverified proposal, with an exact live check that must replace or confirm them.
- Texts not in the spec (refused, failed, busy) are marked **[approved R5, 2026-11-29]**.
- No `TBD` or `TODO` remains.

**Type and contract consistency.**
- `FreeModelsPaused(reason, role, resume_at)` is defined in `findajob.llm.openrouter` (B4). It is used by `free_mode` (B4, B5, B9), `background_tasks.is_pause` (B6), every caller (B7, B8) and the guard (B12).
- `ResolvedModel.source` gains `"free_mode"` (B2). It is read by `_load_role` and `_provider_block` (B5) and by `settings_models` (B11). `is_override` stays `== "override"`.
- `PAUSED_EXIT_CODE = 4` (B6) is used by `find_contacts.main` and the prep `CalledProcessError` branch (B8). It does not clash with `PrepNotApplied`'s 3.
- `openrouter_key.check_key` and `has_no_credit` (A1) are used by the sign-in routes (A4), the D6 gate (B9), the injector (B11) and `classify_free_429` (B5).
- The status value `'paused'` exists in the schema (B3) before any writer uses it (B6, B8).
- `free_mode.launch_refusal(kind)` kinds match `KIND_ROLES` keys. The `background_tasks.KIND_TIMEOUT_MINUTES` keys are a subset of them.

### Critical Files for Implementation
- src/findajob/llm/openrouter.py
- src/findajob/llm/model_resolver.py
- src/findajob/web/routes/onboarding.py
- src/findajob/prep/orchestrator.py
- src/findajob/background_tasks.py
- src/findajob/triage/orchestrator.py
- tests/test_web_htmx_guard.py
