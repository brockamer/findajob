# findajob

[![CI](https://github.com/brockamer/findajob/actions/workflows/ci.yml/badge.svg)](https://github.com/brockamer/findajob/actions/workflows/ci.yml)

**A job-search assistant you run yourself. Each night it reads new job listings and scores them against your background, shows you the few worth your time, and drafts the application for the ones you choose.**

> **Under active development.** Expect frequent changes, including to behaviour and documentation. Pin your install to a release tag, read the release notes in [`CHANGELOG.md`](CHANGELOG.md) before upgrading, and see [`docs/status.md`](docs/status.md) for where things stand. Issues are welcome, and pull requests are welcome for documentation and refactors; see [CONTRIBUTING.md](CONTRIBUTING.md).

A job search means hundreds of listings, most of them irrelevant; the same cover letter rewritten at midnight; and rejections that tell you nothing. findajob takes on the sorting, the tailoring and the tracking so your attention goes to the few applications worth sending.

![Next steps: what needs you, most important first](docs/screenshots/next-steps.png)

*Fictional demo data.*

---

## Who this is for

- **You use findajob in a web browser.** That includes a job seeker with no technical background using an instance that someone else runs for them. Everything you do happens in the browser. Start with the [daily workflow](docs/usage.md) and what findajob [costs](docs/getting-started/cost.md).
- **You install and run findajob**, for yourself or for other people. That takes a Linux machine with Docker, a terminal, git and SQLite. Start with the [getting-started guide](docs/getting-started/README.md) and the [Docker install guide](docs/operations/install-docker.md).

---

## What it does

- **Finds and scores jobs overnight.** Each night findajob pulls listings from the job sources you turn on and gives each one a score from 1 to 10 against your profile. Fixed rules score obvious mismatches 1 or 2 without calling the AI, such as titles you excluded and places outside your target locations. Next steps and the New list show jobs scoring 7 or more by default.
  - Sources: LinkedIn search through a RapidAPI account (Indeed and Bing are opt-in), company career pages (Greenhouse, Ashby and Lever), job-alert emails from your Gmail, a few free job boards, and any posting you paste in.
- **Drafts the application for you to finish.** Flag a job and findajob researches the company and writes a briefing with a fit analysis. Read it, then continue: findajob writes a tailored resume from your master resume, a cover letter in your voice, a recruiter-style critique of both, and outreach messages to people you know at the company (when you have uploaded your LinkedIn connections). When you mark a job Interviewing it also writes interview prep.
- **Tracks what happens next.** Each job has a page that follows it from a match through applied, interview and offer, or a pass, and Next steps lists what needs you. With Gmail connected, findajob also spots rejection emails and suggests them for you to confirm; it never changes a job on its own.
- **Records why you turn jobs down, and uses it only where you can see it.** Each time you reject a job you give a reason. Once a week findajob can propose a rule that hides job titles you keep rejecting, and a rule applies only when you approve it. A trial that also counts your interviews and offers runs in watch-only mode by default: it records what it would change and changes no score. You can switch it on for an instance, and then it ranks jobs that look like ones you passed on lower, with a tag and a one-tap undo. A page opened from Learned asks whether higher scores have led to interviews for you, and [dated results](docs/evals.md) test the learning on made-up jobs. How each step works is on one page: [find, prep, learn](docs/architecture/find-prep-learn.md).
- **Is not tied to one field.** What it looks for comes from your profile, which the onboarding interview writes from your own answers. The LinkedIn search asks for mid-senior and director level, full-time roles by default, and the Indeed and Bing searches use the US. Change the country, seniority levels and job types on the Config page in the app (`/config/`, file `search_settings.yaml`), and the places to search in your target locations ([configuration reference](docs/operations/config-reference.md#configsearch_settingsyaml)).

---

## What you will need

- **An OpenRouter account** (required). It pays for the AI calls. On the first onboarding page, **Connect OpenRouter** signs you in or creates an account and saves the key for you, so you do not copy a key by hand (on a plain `http://` address you paste a short code that OpenRouter shows you instead). A new account has no credit: add credit on OpenRouter, or try free mode. [Key walkthrough](docs/getting-started/api-keys.md).
- **A RapidAPI account** (optional). It adds LinkedIn, and optionally Indeed and Bing, searches. Without it findajob still reads company career pages and your Gmail job alerts.
- **A Gmail account** (optional). It lets findajob read your job-alert emails and notice rejection emails. [Gmail setup](docs/getting-started/gmail.md).
- **Your LinkedIn connections export** (optional). It lets findajob name people you know at a company in the outreach drafts.
- **A Gemini API key** (optional). It adds podcast audio for interview prep. It is a separate account from OpenRouter, and the audio is the one AI call that does not go through OpenRouter.
- **A phone notification topic** (optional). [Notifications](docs/getting-started/notifications.md).

Once the app is running, a first-time interview inside it, about 60 to 90 minutes of chat on your background and target role, sets findajob up for you. The next nightly run delivers your first scored shortlist.

---

## What it costs

OpenRouter bills you directly for the AI calls, and findajob adds nothing on top. A Gemini key for podcast audio, if you set one, is billed separately by Google. Most of the spend is on the applications you choose to prepare, and you can set a monthly spending limit in the app at `/settings/spend-ceiling/`. The estimates by how much you use it, and what free mode changes, are in [`docs/getting-started/cost.md`](docs/getting-started/cost.md).

**Free mode** is off by default. It runs job scoring, the briefing, the fit analysis, the tailored resume, its change review, the recruiter critique, the onboarding interview and the clean-up of your writing samples on OpenRouter's free models. They stop after a daily limit, and when that happens the work pauses and nothing fails. Free models "may keep or learn from what you send them", and findajob says so before it turns the mode on. Company research, outreach drafts, the cover letter and interview prep still need credit, so preparing a full application is not free. Switch it on or off at `/settings/models/`.

---

## Run your own

findajob runs as one Docker container: Python 3.12, FastAPI and HTMX for the web app, SQLite for the data, and a scheduler inside the container for the nightly work. The [Docker install guide](docs/operations/install-docker.md) covers the stack directory, the compose file and first start. The host must be a Linux machine, or a Linux VM on a Mac or Windows machine; Docker Desktop is not supported.

Everything personal lives in the stack's `state/` directory, never in the image or the repository:

| Under `state/` | Holds |
|---|---|
| `candidate_context/` | your profile, master resume and writing samples |
| `config/` | search and filter settings |
| `data/` | the database and `.env`, where your API keys and sign-in pair are saved |

The first-run interview writes these files for you. To set one up by hand, most files in `config/` have a template named `<file>.example` next to them; copy one to the same name without `.example`, or edit it at `/config/` in the app. [Configuration reference](docs/operations/config-reference.md).

findajob reads `state/data/.env` itself when the container starts, so `compose.yaml` does not use `env_file:`. If your `compose.yaml` still has an `env_file:` line from an older release, remove it when you upgrade to 0.40.0 or later (see [`CHANGELOG.md`](CHANGELOG.md)).

---

## Documentation

- **[Getting started](docs/getting-started/README.md)**: the setup sequence, from install to first shortlist
- **[Daily workflow](docs/usage.md)**: what to do each day, tab by tab
- **[Troubleshooting](docs/troubleshooting.md)**: symptom index and log reading
- **[Operations](docs/operations/README.md)**: the operator reference, [backup and restore](docs/operations/restore.md), and [data handling when you run an instance for someone else](docs/operations/data-handling.md)
- **[Status and direction](docs/status.md)**: where the project stands and what is next

The setup, usage and operations guides are also in a running instance at `/docs/`.

---

## For contributors

findajob is a worked example of how a multi-stage LLM pipeline holds together in production.

- **[Find, prep, learn](docs/architecture/find-prep-learn.md)**: the loop on one page, with the code for each step, which steps are code and which are AI calls, and what "learns from your rejections" means today
- **[Evals](docs/evals.md)**: the dated results of scoring the same made-up jobs with and without the learning
- **[Architecture](docs/architecture.md)**: system design, the prep pipeline's data flow and the per-stage model choices
- **[CONTRIBUTING.md](CONTRIBUTING.md)**: dev setup, commit conventions and the architectural invariants the code enforces
- **[Project board](https://github.com/users/brockamer/projects/1)**: the single source of truth for active work

---

## Privacy

The repository contains no personal data. Everything about a person lives in that instance's `state/` directory: the database, the profile and resume, the generated materials, the saved keys and the logs. Whoever runs the instance can read all of it, so if someone else runs yours, or you run one for someone else, read [Data handling for operator-run instances](docs/operations/data-handling.md).

An instance calls only the services you configure: OpenRouter and the model vendors it routes to for the AI work, RapidAPI for job search, public job boards and company career pages for listings, Gmail over IMAP if you connect it, ntfy.sh for push notifications if you set a topic, and Google Gemini for podcast audio if you set a key. Every request to OpenRouter asks it to route it only to providers that do not collect user data, except requests to free models. The web app also checks GitHub once a day for a newer release; that request sends no instance data.

- **[Issues](https://github.com/brockamer/findajob/issues)**: file a bug or request a feature
- **Security**: please do not file public issues for security bugs; see [`SECURITY.md`](SECURITY.md)

---

## License

[MIT](LICENSE).
