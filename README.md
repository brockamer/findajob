# findajob

[![CI](https://github.com/brockamer/findajob/actions/workflows/ci.yml/badge.svg)](https://github.com/brockamer/findajob/actions/workflows/ci.yml)

findajob is a job-search assistant that you run on your own machine. Each night it reads new job listings and gives each one a score against your background. It shows you the jobs worth your time. For the jobs you pick, it drafts the application.

> **Under active development.** Behavior and docs change often. Pin your install to a release tag, and read [`CHANGELOG.md`](CHANGELOG.md) before you upgrade. [`docs/status.md`](docs/status.md) tells where the project is now.

![Next steps: what needs you, most important first](docs/screenshots/next-steps.png)

*Fictional demo data.*

---

## Quick start

This gets you from an empty machine to a running findajob. Allow 15 minutes for the install and 60 to 90 minutes for the setup interview.

**You need:**

- A Linux machine with Docker Engine 24 or later and Docker Compose v2. A Linux VM on a Mac or Windows machine is also correct. Do not use Docker Desktop: its file sharing can damage the database.
- An [OpenRouter](https://openrouter.ai) account. findajob uses it for all AI work. You can make the account during setup.

**Install:**

1. Make a directory for findajob and go into it:

   ```bash
   mkdir findajob && cd findajob
   ```

2. Download the compose file and the settings file:

   ```bash
   curl -fsSL -o compose.yaml https://raw.githubusercontent.com/brockamer/findajob/main/ops/compose.yaml.example
   curl -fsSL -o .env https://raw.githubusercontent.com/brockamer/findajob/main/ops/stack.env.example
   ```

3. Open `.env` in an editor and change these values:

   | Setting | Set it to |
   |---|---|
   | `FINDAJOB_TZ` | Your timezone, for example `America/Chicago`. The nightly run starts at midnight in this timezone. |
   | `FINDAJOB_WEB_URL` | The address you will type in your browser, for example `http://192.168.1.20:8090`. |
   | `FINDAJOB_MATERIALS_BASE_URL` | The same address. |
   | `PUID`, `PGID` | The output of `id -u` and `id -g` for your normal user. Change them only if they are not `1000`. Do not use `0` (root): the container does not start. |

4. Start findajob:

   ```bash
   docker compose up -d
   ```

   The first start downloads the image and makes a `state/` directory next to `compose.yaml`.

5. Make sure it runs. This command must print `ok`:

   ```bash
   curl http://localhost:8090/healthz
   ```

6. Get the one-time setup token from the log:

   ```bash
   docker compose logs scheduler | grep FINDAJOB_SETUP_TOKEN
   ```

   Each restart makes a new token. Use the last line.

**Set up:**

7. Open your address from step 3 in a browser. The setup page opens.
8. Choose a username and a password, and paste the setup token. Your browser then asks you to sign in with them.
9. Click **Connect OpenRouter**. Sign in to OpenRouter or make an account; findajob saves the key for you. A new account has no credit. Add credit, or turn on free mode (see [What it costs](#what-it-costs)).
10. Optional: paste a RapidAPI key to add LinkedIn search. You can add it later.
11. Click **Start interview**. In a chat of 60 to 90 minutes, findajob asks about your background and the job you want. Then it writes your profile and search settings. You can close the tab and come back.
12. Follow the last setup pages: a check of your job feeds, your timezone, a monthly spending limit, Gmail and your LinkedIn connections. Go through every page until **Next steps** opens. On a page you do not need, click **Skip for now** or **Continue**: you can do it later. The nightly run starts only after the last page.

**Then wait one night.** At midnight in your timezone, findajob finds and scores its first jobs. In the morning, open your address. **Next steps** shows your first matches.

**Keep it running:**

- **Upgrade:** read [`CHANGELOG.md`](CHANGELOG.md) first. Some releases have a "Migration required" step. Then run `docker compose pull && docker compose up -d`.
- **Check the sign-in after setup, and after each restart or upgrade:** wait for the app to answer (up to two minutes), then run `docker compose exec -u 1000 scheduler python -m findajob.web.verify_auth` once (use your `PUID` for `1000`). It must exit with no error. If it fails, run `docker compose down` until you fix it. [How to wait, and what each result means](docs/operations/internet-exposure.md#verify-after-every-start). `/healthz` does not check the sign-in.
- **Back up:** open **Setup → Settings → Backup** (`/settings/backup/`). A backup does not contain your API keys.
- **Reach it from the internet:** read [Internet exposure](docs/operations/internet-exposure.md) first.
- **More detail:** the full [Docker install guide](docs/operations/install-docker.md) and the [getting-started guide](docs/getting-started/README.md).

---

## What it does

- **Finds and scores jobs each night.** findajob reads listings from the sources you turn on. It gives each job a score from 1 to 10 against your profile. Fixed rules give a score of 1 or 2 to clear mismatches, such as an excluded title or a place outside your target locations. These rules do not call the AI. By default, Next steps shows jobs with a score of 7 or more.
  - Sources: LinkedIn search through RapidAPI (Indeed and Bing are optional), company career pages (Greenhouse, Ashby and Lever), job-alert emails in your Gmail, some free job boards, and any job posting that you paste in.
- **Drafts the application.** When you pick a job, findajob researches the company. It writes a briefing and a fit analysis. If you continue, it writes a resume made for the job from your master resume, a cover letter in your voice, a recruiter-style review of both, and messages to people you know at the company. When you mark a job as an interview, it writes interview prep.
- **Tracks what happens next.** Each job has a page that follows it from match to applied, interview and offer, or to a pass. **Next steps** lists what needs you. If you connect Gmail, findajob finds rejection emails and asks you to confirm them. It never changes a job without you.
- **Learns from your decisions, where you can see it.** Each time you reject a job, you give a reason. Each week, findajob can suggest a rule that hides job titles you keep rejecting. A rule applies only after you approve it. A trial that also counts your interviews and offers is in watch-only mode by default: it records what it would change and changes no score. If you switch it on, it gives a lower rank to jobs like the ones you rejected, with a tag and a one-tap undo. [Find, prep, learn](docs/architecture/find-prep-learn.md) tells how each step works. [Evals](docs/evals.md) has dated test results.
- **Works for any field.** What findajob looks for comes from your profile, and the setup interview writes your profile from your answers. Change the country, the seniority levels and the job types on the **Config** page (`/config/`). See the [configuration reference](docs/operations/config-reference.md#configsearch_settingsyaml).

---

## What you will need

| Account | Necessary? | What it does |
|---|---|---|
| [OpenRouter](https://openrouter.ai) | Yes | Pays for all AI work. **Connect OpenRouter** on the setup page saves the key for you. On a plain `http://` address, you paste a short code from OpenRouter. [Key walkthrough](docs/getting-started/api-keys.md). |
| RapidAPI | No | Adds LinkedIn search, and optionally Indeed and Bing. Without it, findajob still reads company career pages and your Gmail job alerts. |
| Gmail | No | Lets findajob read your job-alert emails and find rejection emails. [Gmail setup](docs/getting-started/gmail.md). |
| LinkedIn connections export | No | Lets findajob name people you know at a company in the outreach drafts. |
| Google Gemini API key | No | Adds podcast audio to interview prep. This is the one AI call that does not go through OpenRouter. |
| ntfy topic | No | Sends notifications to your phone. [Notifications](docs/getting-started/notifications.md). |

---

## What it costs

OpenRouter bills you directly for the AI calls. findajob adds no charge. Google bills Gemini podcast audio separately. Most of the cost comes from the applications that you prepare. The setup interview costs $3 to $6 one time, or nothing in free mode. You can set a monthly spending limit at `/settings/spend-ceiling/`. [`docs/getting-started/cost.md`](docs/getting-started/cost.md) gives estimates by how much you use findajob.

**Free mode** is off by default. When it is on, these steps use OpenRouter's free models: job scoring, the briefing, the fit analysis, the tailored resume and its change review, the recruiter review, the setup interview and the clean-up of your writing samples. Free models stop after a daily limit. Then the work pauses and nothing fails. Free models can keep or learn from what you send them, and findajob tells you this before it turns free mode on. Company research, outreach drafts, the cover letter and interview prep still need credit, so a full application is not free. Turn free mode on or off at `/settings/models/`.

---

## Where your data lives

findajob runs as one Docker container: Python 3.12, FastAPI and HTMX for the web app, SQLite for the data, and a scheduler for the nightly work. All your personal data is in the `state/` directory of your install. None of it is in the image or in this repository.

| Under `state/` | Holds |
|---|---|
| `candidate_context/` | Your profile, master resume and writing samples |
| `config/` | Search and filter settings |
| `data/` | The database, and `.env` with your API keys and sign-in |

The setup interview writes these files. To change a setting by hand, edit it on the **Config** page (`/config/`), or see the [configuration reference](docs/operations/config-reference.md).

If your `compose.yaml` comes from a release before 0.40.0 and has an `env_file:` line, remove that line. findajob reads `state/data/.env` itself.

---

## Privacy

This repository contains no personal data. Each instance keeps its data in its own `state/` directory: the database, the profile and resume, the drafts, the saved keys and the logs. The person who runs the instance can read all of it. If someone else runs your instance, or you run one for someone else, read [Data handling for operator-run instances](docs/operations/data-handling.md).

An instance calls only the services you set up: OpenRouter and the model vendors it routes to, RapidAPI, public job boards and company career pages, Gmail over IMAP, ntfy.sh, and Google Gemini. findajob asks OpenRouter to send each request only to providers that do not collect user data. Requests to free models are the exception. Once a day, the web app checks GitHub for a newer release. That check sends no instance data.

Do not report security problems in a public issue. See [`SECURITY.md`](SECURITY.md).

---

## Documentation

- **[Getting started](docs/getting-started/README.md)**: the full setup, from install to the first shortlist
- **[Daily workflow](docs/usage.md)**: what to do each day, page by page
- **[Troubleshooting](docs/troubleshooting.md)**: symptoms and how to read the logs
- **[Operations](docs/operations/README.md)**: reference for the person who runs the instance, including [backup and restore](docs/operations/restore.md)
- **[Status](docs/status.md)**: where the project is and what comes next

A running instance also shows the setup, usage and operations guides at `/docs/`.

---

## For contributors

- **[CONTRIBUTING.md](CONTRIBUTING.md)**: development setup, commit rules, and the rules the code enforces
- **[Architecture](docs/architecture.md)**: system design, data flow and the model for each step
- **[Find, prep, learn](docs/architecture/find-prep-learn.md)**: the full loop on one page, with links to the code
- **[Project board](https://github.com/users/brockamer/projects/1)**: the list of active work
- **[Issues](https://github.com/brockamer/findajob/issues)**: report a bug or ask for a feature

---

## License

[MIT](LICENSE).
