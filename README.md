# findajob

**Self-hosted job search infrastructure: AI triages thousands of listings down to a handful, generates tailored materials for the ones worth applying to, and learns from every rejection.**

> **Under heavy active development (updated 2026-11-29).** Expect frequent changes, including to behaviour and documentation. Pin your install to a release tag, read the release notes before upgrading, and see [`docs/status.md`](docs/status.md) for where things stand. Issues are welcome, and pull requests are welcome for documentation and refactors; see [CONTRIBUTING.md](CONTRIBUTING.md).

The modern job search grinds people down — hundreds of listings per day, most irrelevant; the same cover letter rewritten at midnight; black-hole rejections that tell you nothing about whether you targeted wrong, wrote wrong, or got unlucky. findajob absorbs the triage, the tailoring, and the tracking so your attention goes to the few applications actually worth sending.

Pre-1.0 means active development.

**Who this is for.** Two kinds of reader. People who use an instance through its web UI, including a job seeker with no technical background using an instance someone else runs for them. And operators, who install and run instances for themselves or for other people; installing and running an instance assumes Docker, a terminal, git and SQLite, and the operator documentation assumes those skills ([Decision 37](docs/roadmap.md); the web-UI reader is [Decision 40](docs/roadmap.md)). Where the project stands, what is next and the rules every change follows: [`docs/status.md`](docs/status.md).

![Dashboard](docs/screenshots/dashboard.png)

*Fictional demo data — a cross-discipline candidate's program, operations, and customer-facing roles. The same pipeline works for every field; only your candidate profile changes.*

---

## What it does

- **Cuts the noise so you can focus.** Every morning it pulls hundreds of fresh listings, scores each one against your background, and surfaces only the handful worth your attention. Most job tools track what you applied to; this one finds the few worth applying to.
- **Writes the application for you to finish.** Flag a job and findajob researches the company and drafts a briefing; approve it and a second pass produces the full package — a tailored resume, a cover letter, and outreach drafts that name real contacts from your network.
- **Learns from your rejections.** Each job that doesn't pan out gets tagged with a reason — *Skills Mismatch*, *Geography*, *Compensation*. findajob will feed your own rejection reasons and real outcomes straight into how it scores each new job.
- **Works for any field.** It works for a social worker, teacher, accountant, software engineer, or trades professional alike. Only your profile changes.

Example: thirty days on one instance:

```
Listings ingested                8,393   ── 30-day window
Worth a look (AI-scored)           187      2.2%
Entered the prep pipeline           93      50% of those
Applications submitted              59      63% of prepped
Interviews from those 59 apps       13      22%
```

8,393 listings narrowed to 59 applications — and 13 interviews — in a month. Interview rates are unpredictable; what the system does is shrink the application volume you need to get them.

---

## What you'll need

- **An OpenRouter account** *(required)* — funds every AI call findajob makes. Pay-as-you-go, starting from $0. **Add at least $10 of credit before you begin** (that covers the onboarding interview); **$20–30 covers a typical first month.**
- **A RapidAPI account** *(optional)* — adds LinkedIn and Indeed listings to the mix. Free tier, no credit card. Skip it and findajob still pulls from company career pages and your Gmail job alerts — but most people want LinkedIn too.
- **A Gmail account** *(optional)* — lets findajob read your LinkedIn job alerts and notice rejection emails automatically.

Sign-up walkthroughs for both keys: [`docs/getting-started/api-keys.md`](docs/getting-started/api-keys.md). You paste them into the app once during setup.

---

## What it costs

Real per-call rates from the operator's instance (last 30 days):

| Item | Typical |
|---|---|
| Daily scoring (~100 listings) | $0.10–$0.40 |
| Per fully-prepped job | ~$1.10 |
| Per interview-prep run | ~$0.30 |

**Most people: ~$20–50/month in AI spend.** Full breakdown across usage levels: [`docs/getting-started/cost.md`](docs/getting-started/cost.md).

---

## Quick start

- **Self-host with Docker** — the path the maintainer runs and verifies. Runs on a box you operate, with no hosting cost beyond the machine. You handle backups, TLS, and updates. **→ [Docker install guide](docs/operations/install-docker.md)**

Once it's live, a one-time onboarding interview — a roughly hour-long chat inside the app about your background and target role — teaches findajob who you are. The next morning's triage then delivers your first scored shortlist.

---

## Documentation

- **[Getting started](docs/getting-started/README.md)** — sequenced setup guide
- **[Daily workflow](docs/usage.md)** — what to do each day, tab by tab
- **[Troubleshooting](docs/troubleshooting.md)** — symptom index and log reading

---

## For contributors

findajob runs in production on maintainer-run instances, and the codebase is a worked example of how a multi-stage LLM pipeline holds together in production.

- **[Find → prep → learn](docs/architecture/find-prep-learn.md)** — the loop on one page: each step's code, which steps are code and which are LLM calls, what "learns from your rejections" means, and the dated eval results
- **[Architecture](docs/architecture.md)** — system design, the prep pipeline's stage-by-stage data flow, and the per-stage model choices
- **[CONTRIBUTING.md](CONTRIBUTING.md)** — dev setup, commit conventions, and the architectural invariants the code enforces
- **[Project board](https://github.com/users/brockamer/projects/1)** — the single source of truth for active work

---

## Privacy

The repo contains no personal data. Candidate content lives in the stack's own `state/` directory, outside the repo. In a source checkout, the candidate files are gitignored by name. Some of it comes from `.example` templates, such as `candidate_context/profile.md.example`. Onboarding writes the rest, such as the master resume. The pre-commit hook that blocks PII is an opt-in install for each clone; see [`CONTRIBUTING.md`](CONTRIBUTING.md).

An instance calls only the services you configure: the AI provider through OpenRouter, RapidAPI for job search, Gmail over IMAP if you connect it, ntfy.sh for push notifications, and Google Gemini for podcast audio if you set a key. The dashboard also checks GitHub once a day for a newer release; that request sends no instance data. If you run an instance for someone else, read [Data handling for operator-run instances](docs/operations/data-handling.md).

- **[Issues](https://github.com/brockamer/findajob/issues)** — file a bug, request a feature, or ask a question
- **Security** — please don't file public issues for security bugs; see [`SECURITY.md`](SECURITY.md)

---

## License

[MIT](LICENSE).
