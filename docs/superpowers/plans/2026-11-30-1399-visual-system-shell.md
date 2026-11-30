# Plan — #1399 visual system and new page shell (part of #1395)

## Goal + scope

Add the design tokens, shared component macros and new page layout that every redesigned page (#1400–#1408) builds on. Add an unlinked `/ui/` page that renders each component, for review. Existing pages do not change. Users see nothing new until the switch-over (#1406).

Not in scope: any redesigned page (#1400–#1405), switching the nav for existing pages (#1406), and dark mode switched on (#1408). The dark values are defined here but never applied.

Design reference: concept C from the #1395 stage-1 mockups (tokens: warm neutral canvas, white surfaces, deep-teal accent, good/warn/bad/violet tones, radius 6/10/16, a system font stack, a 3-bar match mark).

## Tasks

### 1. Tokens and component styles
- **Files:** create `src/findajob/web/static/ui.css`.
- **Steps:**
  - [ ] `:root` tokens: `--canvas --surface --sunk --line --line-strong --ink --ink-2 --ink-3 --accent --accent-ink --accent-soft --good(-soft) --warn(-soft) --bad(-soft) --violet(-soft) --r-s --r-m --r-l --sh-1 --sh-2 --font --mono`.
  - [ ] Dark values under `:root[data-theme="dark"]` only. Do not add a media query; #1408 adds it.
  - [ ] Component classes: `.btn` (`.primary .ghost .sm .danger`), `.pill` (tones), `.chip` (`.on`), `.card`, `.mm` match mark (`.mm0`–`.mm3`), `.step`, `.sheet`, `.toast`, `.kbd`, and the layout (`.ui-top`, `.ui-main`); phone rules at ≤ 760 px.
  - [ ] Every text/background pair is at least 4.5:1 (check the token pairs with a short script; record the numbers in the PR body).
- **Verification:** the `/ui/` page (task 3) renders every class, at 1280 px and at 390 px.
- **Commit:** `feat(web): design tokens and component styles for the redesign (#1399)`

### 2. Component macros and layout
- **Files:** create `templates/ui/_components.html` (macros) and `templates/ui/base.html` (layout).
- **Steps:**
  - [ ] Macros: `button(label, kind, href|form)`, `pill(label, tone)`, `chip(label, count, on)`, `match_mark(score)`, `step(icon, tone, title, text, actions)`, `sheet(id, title)`, `toast(message, undo_url)`.
  - [ ] `match_mark(score)` maps the relevance score: 8–10 → "Strong match" (3 bars), 7 → "Good match" (2), 5–6 → "Fair match" (1), 1–4 or none → "Weak match" (0). The label text is visible or `aria-label`; the score number is never rendered.
  - [ ] Layout `ui/base.html`: loads `ui.css`, `htmx`, `alpinejs` and `htmx_errors.js` from `static/vendor` (no Tailwind, no CDN); top bar with Next steps · All jobs · Learned · notifications bell (the same badge poll as `_nav.html`) · Setup menu; the free-mode banner and the error toast as in `base.html`; footer version.
  - [ ] Nav targets live in one list in the layout. Until each replacement lands they point at today's pages (Next steps → `/`, All jobs → `/board/dashboard`, Learned → `/board/score-check/`; Setup → Add a job `/ingest/`, Your profile and search files `/config/`, Settings `/settings/reject-reasons/`, Tools `/tools/`, Help `/docs/`), so no link is dead.
- **Verification:** `uv run pytest tests/test_web_ui_shell.py -q` (task 4).
- **Commit:** `feat(web): component macros and the new page layout (#1399)`

### 3. Sample page
- **Files:** create `src/findajob/web/routes/ui.py` (one `GET /ui/`) and `templates/ui/sample.html`; register the router in `app.py` beside the others.
- **Steps:**
  - [ ] Render every macro and state with fictional labels (match marks 0–3, every pill tone, chips on/off, a step card, a sheet, a toast).
  - [ ] GET only, so no `test_web_htmx_guard.py` entry is needed. It sits behind the same auth and onboarding guard as the other pages.
- **Commit:** `feat(web): unlinked /ui/ sample page for the redesign components (#1399)`

### 4. Tests
- **Files:** create `tests/test_web_ui_shell.py` and `tests/plain_copy.py` (a helper the later PRs reuse).
- **Steps:**
  - [ ] `/ui/` returns 200; it contains each component class; it does not load the Tailwind script; every `src`/`href` is local.
  - [ ] `match_mark` boundaries: 4→Weak, 5→Fair, 6→Fair, 7→Good, 8→Strong, 10→Strong, None→Weak; the rendered HTML has no digits from the score.
  - [ ] Every nav and Setup link in the layout resolves to a registered GET route (no 404).
  - [ ] `plain_copy.assert_plain(html)` rejects jargon (score, LLM, regex, stage, triage, fingerprint, prompt, token, model id patterns) and signed numbers in visible text. Use it on `/ui/`.
  - [ ] Existing pages unchanged: `base.html` and `_nav.html` are untouched (asserted by git diff in review, not by a test).
- **Verification:** focused run in the foreground: `uv run pytest tests/test_web_ui_shell.py -q`. CI's serial suite is the full-suite gate.
- **Commit:** `test(web): cover the redesign shell, match mark and plain copy (#1399)`

## Documentation Impact
- `docs/architecture/web-frontend.md`: new section "Redesign shell (#1395)": `ui.css` tokens, `templates/ui/` macros and layout, the `/ui/` sample page, and the rule that new pages extend `ui/base.html` and do not load Tailwind.
- `docs/architecture/file-map.md`: add `static/ui.css`, `templates/ui/*`, `routes/ui.py`, `tests/test_web_ui_shell.py` and `tests/plain_copy.py`.
- `static/vendor/VERSIONS.md`: no change (no new third-party code).
- `CHANGELOG.md` Unreleased: none (no user-visible change; the sample page is unlinked).
- README, getting-started, AGENTS.md: none.

## Verification gate
- `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/`, `uv run mypy src/findajob/`, and the focused tests above.
- `/ui/` screenshots at 1280 px and 390 px attached to the PR; contrast numbers in the PR body.
- One code review before the merge; every review finding answered.

## Self-review checklist
- Coverage: the tokens, macros, layout and sample page (the #1399 acceptance criteria) map to tasks 1, 2, 3 and 4.
- No placeholders; the match-mark cut-offs match the #1395 ruling; dark values are defined but not applied.
- No route is unsafe; no existing template is edited.
