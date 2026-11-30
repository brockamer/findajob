# Connect OpenRouter in one click, with an opt-in free mode (#1355)

Status: design approved 2026-11-29. Decisions D1–D5 are the maintainer's rulings. The rest are builder calls and are marked that way.

## Intent

A new instance should work on its first run without the operator having to sign up at OpenRouter and copy an API key by hand. First-run setup offers **Connect OpenRouter**, a sign-in that gives the app a key. It also offers an opt-in **free mode** on OpenRouter's free models, with a plain label that says what free mode costs in privacy and in limits. Paid models stay the default.

## Goals

- A first-run operator can connect OpenRouter without copying a key. The app stores the key and uses it the same way as a pasted key.
- Free mode is off by default. When the operator turns it on, the privacy label shows before any role switches. One click turns it off.
- Free mode uses only ids from a vetted list. No role can be set to a router id.
- When the free daily limit is reached, the affected work pauses. The operator sees the reason and the time it resumes. No job is marked failed.

## Non-goals

- A demo dataset or a no-key first look. That is #1333.
- Sending `data_collection: deny` on default calls. That shipped in #1354. Free mode keeps the #1169 rule unchanged: a `:free` id runs without deny and carries the privacy label.
- Per-user auth or sessions. findajob remains a single-operator app behind its perimeter.

## Anti-goals

A change that works on paper still fails this feature if it does any of these:

- It puts "OAuth", "PKCE", "429", "rate limit" or "API key" on the sign-in surface.
- It marks a job failed, or leaves failures on the board, because the free cap was reached.
- It switches any role to a free model before the operator has seen the privacy label. This covers the nightly run too.
- It uses the `openrouter/free` router or any other router id or alias.
- It loses the operator's own Models-page choices when free mode is turned on and off again.

## Constraints

- There are no model ids in `src/` (#1169). The vetted free list ships in `config/`.
- The middleware order is auth → cross-site → restore gate. Every new unsafe route must be classified for the HTMX guard (`tests/test_web_htmx_guard.py`).
- Every LLM call goes through `findajob.llm.openrouter.complete()`.
- The public repo holds no operator topology. Examples use placeholders.
- Where the code changes user-visible text, the text must say what the change means for the user in plain words.

## How OpenRouter's sign-in works

From openrouter.ai/docs/guides/overview/auth/oauth, read 2026-11-29:

1. The app makes a random `code_verifier` and sends the browser to `https://openrouter.ai/auth?callback_url=…&code_challenge=<base64url(sha256(verifier))>&code_challenge_method=S256`. It can also send `state`, `key_label`, `limit` and `expiration`.
2. The user signs in or signs up. OpenRouter redirects to `callback_url?code=…&state=…`.
3. The app sends `POST https://openrouter.ai/api/v1/auth/keys` with `{code, code_verifier, code_challenge_method: "S256"}`. The response is `{key}`. Errors are 400 (wrong method), 403 (wrong code or verifier, or an expired code) and 405. A code is valid for 10 minutes and works once.
4. The key is a normal user key. It has no spend limit and no expiry unless the app prefills them.
5. The docs promise only `localhost` callbacks, on any port. They say nothing about LAN or VPN hostnames and they recommend https. With no `callback_url`, OpenRouter shows the code on screen and the user pastes it into the app.

## Approaches considered (D1)

- **(a) Return to the instance's own address, with a paste-the-code fallback on the same page.** This works whether or not OpenRouter accepts the instance's address. **Chosen.**
- (b) Paste-code only. This is the simplest, but every user has to copy a code.
- (c) Return address only. It breaks if OpenRouter refuses a LAN http callback.

## Decisions (maintainer, 2026-11-29)

- **D1** — approach (a), above.
- **D2** — Prefill only `key_label=findajob`. Prefill no limit and no expiry. The user sets those on OpenRouter's own page.
- **D3** — Check a connected key with `GET /api/v1/key` instead of a paid completion. A fresh sign-up has $0 credit, so the current paid smoke check would fail on it. When the account has no credit, say so and offer two ways forward: add credit, or turn on free models. A pasted key keeps today's check.
- **D4** — When free mode is on, it covers every role that has a vetted free model, the nightly run included. Roles without a vetted free model stay on paid models. Free mode is off by default, so "paid is the default" stays true. Conditions: the privacy label shows before ANY role switches, and the cap pause never marks a job failed. (This is the maintainer's reading of the operator's "Option A", listed in the operator's digest for a possible overrule.)
- **D5** — Free mode is a separate setting in `config/`. When it is on, the vetted free id wins for each covered role. The operator's own Models-page overrides (`config/model_overrides.yaml`) are kept unchanged and apply again when free mode is turned off. The Models page shows "free mode is on" on the rows it covers. The vetted list is researched at build time, and the maintainer approves it in PR B.

## What the user sees (approved text)

| Where | Text |
|---|---|
| Sign-in button | **Connect OpenRouter** |
| Under the button | Sign in to OpenRouter or create a free account, and findajob does the rest. |
| Fallback link | Didn't come back here? Paste the code OpenRouter shows you. |
| Success | OpenRouter is connected. |
| Account has no credit | Your OpenRouter account has no credit yet, so add credit there or turn on free models to try findajob first. |
| Free switch | **Use free models** |
| Label shown before free mode takes effect (b34 text, verbatim) | Free models may keep or learn from what you send them, and they stop after a daily limit. |
| Off button | **Switch back to paid models** |
| Cap reached (banner, and the reason on paused work) | findajob has used today's free requests and will continue at 4:00 PM, or you can switch back to paid models now. |

Cap-reached rule: when the resume time is on a later local day, the text says "tomorrow at 4:00 PM". Times use the instance's timezone.

## Design

### PR A — Connect OpenRouter

- **Start route.** This route makes the verifier and the `state`. It keeps them server-side, single use, for 10 minutes. findajob has no sessions, so they go in a small store under `data/` (builder's call on the exact form). The route then redirects to OpenRouter with `callback_url` set to the instance's own callback URL, taken from the request's own scheme and host.
- **Callback route (GET).** The cross-site middleware does not cover a GET. `state` is the forgery check instead: an unknown, used, expired or mismatched `state` is refused and nothing is saved. On a match, the route exchanges the code, checks the key with `GET /api/v1/key` (D3) and saves it through `findajob.onboarding.keys.save_keys`, the same path a pasted key takes.
- **Paste-code route.** This route accepts a code that the user copied from OpenRouter's no-callback page, then exchanges and saves it the same way. For this mode the start route must also offer a no-callback link, which needs its own verifier. The paste route is a POST and is classified for the HTMX guard.
- **No-credit result.** When `/api/v1/key` shows no credit, the key is still saved and the page shows the no-credit sentence. The "turn on free models" option links to the free switch. That switch arrives in PR B; until then the page offers only "add credit".
- **Pasting a key** stays available, unchanged.
- **Tests:** the callback succeeds; a replayed `state` is refused; a mismatched `state` is refused; an expired `state` is refused; an exchange error (403) shows a plain message and saves nothing; the paste-code path works; the route inventory classifies every new route.
- **Review:** Fable, one pass (this is a security gate).

### PR B — free mode and the cap pause

- **Vetted list.** `config/free_models.yaml` maps each role to a specific `vendor/model:free` id. A router id or alias is refused at load time, with the same `reject_reason` check the Models page uses.
- **Setting.** A free-mode flag in `config/`. It is separate from `model_overrides.yaml`.
- **Resolver.** `findajob.llm.model_resolver` checks free mode first, for roles in the vetted list. Overrides and role defaults follow, unchanged. A free id goes without `data_collection: deny`, per the #1169 rule.
- **Switch.** It shows the label, and the operator must confirm before the flag is written. It appears in onboarding (next to the no-credit message) and on `/settings/models/`. The off button clears the flag.
- **Cap detection.** A 429 on a `:free` call first gets the existing retry, which covers the per-minute limit. If the limit is still hit and the response headers or `/api/v1/key` show that the daily remaining count is 0, the call raises a new pause exception. This exception does not subclass `OpenRouterError`, so a caller that swallows normal LLM errors cannot swallow it. The pattern is the same as `LLMSpendCeilingExceeded`. The resume time is `X-RateLimit-Reset` when present, otherwise the next 00:00 UTC, shown in local time.
- **Pause state.** The resume time is recorded (builder's call on where). A launch gate, like `spend_ceiling.check_launch_gate`, refuses new free-mode work before it calls the API and shows the reason. The gate clears itself at the resume time.
- **Per kind of work:**
  - Triage leaves the remaining jobs unscored, and the next run picks them up.
  - Prep resets as it does for a prep failure (Phase A goes back to `scored`, Phase B to `briefing_ready`), but records no failure and shows the cap reason.
  - The onboarding interview shows the cap sentence.
  - No job is marked failed in any of these cases.
- **Banner.** The cap sentence, with a "Switch back to paid models" button.
- **Tests:** the switch shows the label before the flag is written; the router id is refused; a daily cap pauses each kind of work without recording a failure; "tomorrow" appears when the resume time falls on the next day; the launch gate refuses during a pause and clears afterwards.
- **Review:** Opus.

## Decisions from the builder check (maintainer, 2026-11-29)

- **D6 — Roles with no free model.** The vetted list must cover every role that triage and prep call. A role with no good free model is refused before its work starts, so nothing starts and nothing fails. Text: "This step needs paid models. Add credit on OpenRouter to use it."
- **D7 — A vetted free id goes away.** The work pauses. It does not fail, and it never falls back to a paid model without asking, because that would change the privacy terms. The existing "model unavailable" notice still fires. Text: "A free model findajob uses isn't available right now. Switch back to paid models, or try again later."
- **D8 — Every free-mode caller pauses.** This covers triage, prep, the onboarding interview, interview prep, speculative research, the company discoverer, contacts, voice and feedback analysis. They all pause through one shared exception that the transport raises. A background task records "paused", not "failed". A guard test lists the free-mode callers, so a new caller cannot get past it.

## Decisions from plan review (maintainer, 2026-11-29)

- **R1** — A 402 during free-mode work stops that step with the D6 sentence and records no failure. `/api/v1/credits` needs a management key, so a connected key can only report `is_free_tier`, and an account spent down to $0 is caught at call time.
- **R2** — The implementer proposes free ids per role from the live list, with quality samples in PR B. A role with no usable free model goes on the D6 refusal list.
- **R3** — "Paused" needs a migration that rebuilds `background_tasks` and `speculative_requests`. It is migration-required.
- **R4** — The operator does the live sign-in check (PR A) and the live free-mode check (PR B). PRs merge without waiting for them. No release containing either PR ships until its check is done, and the release notes say "live check pending" until then.
- **R5** — Approved text: busy, "Free models are busy right now, so nothing was lost. Try again in a few minutes."; sign-in refused, "That sign-in link has expired or was already used, so nothing was saved. Click Connect OpenRouter to try again."; sign-in failed, "OpenRouter didn't finish the sign-in, so nothing was saved. Click Connect OpenRouter to try again." Cap detection covers every `:free` call, but only free-mode ids get the D7 pause. A paused speculative request shows its reason and the existing Regenerate button.
- A privacy-settings refusal on a free-mode id is handled like D7.

## Builder calls (from the builder check, 2026-11-29)

- **A busy 429 is not a cap.** When a `:free` call still gets a 429 after the existing retry and nothing shows the daily remaining count is 0, the call counts as busy. The job is skipped and left for the next run. No failure is recorded and no pause starts.
- **"No credit" means either of these:** `GET /api/v1/key` reports `is_free_tier: true`, or `GET /api/v1/credits` reports a balance at or below 0. The credits check applies only when that endpoint answers.
- **The gate during a pause.** The launch gate refuses any launch that uses a free-mode role. Mixed work is refused whole, so a prep never stops halfway. "Switch back to paid models" clears the pause at once.
- **The free-mode flag survives a restart.** The flag file stays out of the tracked config that `ops/entrypoint.sh` copies again on every start. A restart must not reset it. `free_models.yaml` is in the copied set, so a new release brings an updated list.
- **Deny on free ids.** `_provider_block` skips deny only for a `:free` id that comes from an operator override. It must skip deny for a free-mode id in the same way.

## Decisions made during implementation (PR A)

Interpretations the plan set out for sign-off, and calls made while building PR A. The code and tests follow them.

1. **Start route method.** `POST /onboarding/openrouter/start` is a plain `<form>` route, listed in `PLAIN_FORM_ROUTES`, so the cross-site middleware covers it. The paste page is a GET that creates a paste-mode record. That is safe because the store is bounded (at most 16 live records) and a cross-site page cannot read the response.
2. **"Mismatched" `state`.** The record exists and is unused, but it was issued for the other mode (callback vs paste), or for a different callback address than the request's (the stored callback address is not exactly the request's). A mismatched claim burns the state, as a replayed one does.
3. **Key check failures.** `GET /api/v1/key` returns 401: refuse and save nothing. Any other failure of that check: the key came straight from OpenRouter's exchange, so save it and show "OpenRouter is connected." with no credit sentence.
4. **Unsendable or unstorable keys.** The key check never sends a key containing whitespace or a control character; it answers "unknown". A key that cannot be stored as one `data/.env` line ends in "failed" with nothing saved.
5. **A refusal with a key already saved.** The Connect button is offered again under the refusal sentence, because the saved-key summary has no such button.
6. **The paste page is served `Cache-Control: no-store`.** It carries a live single-use `state`.
7. **Events.** `openrouter_connect_started` (mode), `openrouter_connect_refused` (reason, mode), `openrouter_connect_saved` (no_credit, mode) and `openrouter_connect_failed` (stage, kind, mode). None carries the code, the verifier, the `state` or the key.
8. **The `?connect=` outcome.** Every answer to a request that carries a code is a 303 to `/onboarding/?connect=<ok|no_credit|refused|failed>`. The value only selects a fixed sentence and is never echoed; a success value shows only when a key is saved.

## Decisions made during implementation (PR B)

Interpretations the plan set out for sign-off (its items 4-10, numbered here 9-15 so they follow PR A's list), and calls made while building PR B. The code and tests follow them.

9. **D6 versus D4 (plan 4).** In free mode, a launch that needs a role with no vetted free id (one in `paid_only:`, or one the list does not name) is refused with the D6 sentence only when the account shows no credit: `GET /api/v1/key` reports `is_free_tier`, or `GET /api/v1/credits` reports a balance at or below 0 when that endpoint answers. With credit, those roles stay on paid models (D4). A credit check that cannot answer allows the launch. The verdict is cached for five minutes. The refusal is `free_mode.launch_refusal(kind)`, and `KIND_ROLES` maps each launch kind to the roles it calls. Mixed work is refused whole.
10. **Busy is a reason, not a class (plan 5).** A busy 429 is `FreeModelsPaused(reason="busy")`. It writes no pause state and opens no gate. Triage skips that job, and prep resets with no failure.
11. **D7 is not persistent (plan 6).** A vanished free-mode id, or a privacy-settings refusal of one, pauses the work with the D7 sentence and writes no pause file. The existing `model_unavailable` notice still fires. A role's `fallbacks:` id is tried once first, with the normal retry policy, so the fallback is one more model and not a loop.
12. **Cap confirmation (plan 7).** The cap is `/api/v1/key` reporting `free_model_daily_requests.remaining == 0`. When `/key` gives no count, it is a 429 with `X-RateLimit-Remaining: 0` whose `X-RateLimit-Reset` is more than 120 s away. Anything else is busy. A confirmed cap whose reset is under 120 s away, or absent, resumes at the next 00:00 UTC, because a reset that close is the per-minute window. The call-level pause gate logs no `free_mode_paused` event: the pause is already known.
13. **Cap detection covers every `:free` call (plan 8).** Free mode, and an operator override to an explicit `:free` id, both get cap and busy handling. Only a free-mode id gets D7 and the fallback. A 402 becomes `no_credit` only while free mode is on, and then for any id.
14. **Vetted list coverage (plan 9).** `config/free_models.yaml` answers for every role in `FREE_MODE_REQUIRED_ROLES`: each is in `free_models:` or in `paid_only:`. The list covers `onboarding_interviewer` and `voice_processor`, so a free-mode first run can finish onboarding. Finalize with free mode on checks the key with `GET /api/v1/key`, not a paid completion, so an account with no credit can finish. `reasoning_off:` lists roles whose free call is sent with reasoning off. The ids are not repeated in the docs.
15. **Paused speculative requests (plan 10).** `speculative_requests.status='paused'` carries the sentence in `error_message`. The status page shows "Research paused" with the reason, **Retry** and **Trash**, not a button named Regenerate: Retry posts to the same regenerate route. Migration 0019 rebuilds `background_tasks` and `speculative_requests` in one transaction for the whole file.
16. **Flag and pause files.** `config/free_mode.yaml` is written atomically at mode `0600` and is never deleted: off writes `enabled: false`. It is gitignored and out of the image, so a restart cannot reset it. A backup carries it with `config/`. `data/free_mode_pause.json` is written when a cap is confirmed and cleared by switching back, and an expired one reads as no pause.
17. **The pause banner (B11 ruling).** It shows only while free mode is on and a pause is in force. A pause with free mode off came from the operator's own `:free` override, which the banner's button cannot remove.
18. **Free-mode rows on the Models page (B11 ruling).** A covered row shows the free model and "free mode is on", and has no **Change** button. A save of the row's own free id writes nothing, so a free id never enters `model_overrides.yaml`.
19. **Interviewing on a refusal (B9 ruling).** `POST /board/jobs/{fp}/interview` records the Interviewing stage, skips interview prep and toasts "Stage changed to Interviewing. <sentence>". The stage change is a record, not LLM work.
20. **A refusal's toast.** A refused launch answers 409 with the sentence in `detail`, and the header `X-Findajob-Toast-Detail: 1` tells `htmx_errors.js` to show it. Other 409s keep the generic toast.
21. **Exit codes and kinds (B6, B8).** A run the pause stops exits 4 (`PAUSED_EXIT_CODE`) from `find_contacts`, interview prep and speculative research, and the background task is recorded `paused`. The company discoverer exits 0. `rescore_all.py` stops at the first non-busy pause and exits 0. Two notification kinds are new: `prep_paused` ("Prep paused") and `interview_prep_paused` ("Interview prep paused").

## Left to the builder

- The storage form for the PKCE state and for the pause state.
- The exact route paths, which follow the existing `/onboarding/` and `/settings/` groups.
- How the cap exception reaches the triage loop and the prep orchestrator, following the spend-ceiling sites (`role_runner`, `prep/orchestrator`, `onboarding/interview_runner`, `web/routes/onboarding_interview`).
- The vetted free model ids. They are proposed in PR B for maintainer approval.

## Documentation impact

Onboarding and getting-started docs, `docs/architecture/web-frontend.md` (new routes), `docs/operations/config-reference.md` (the free-mode setting and `free_models.yaml`), `SECURITY.md` and the privacy notes (free mode, the sign-in key), and `CHANGELOG.md`. A config file shipped with the image may need the `migration-required` label; the builder confirms this against CONTRIBUTING.md.
