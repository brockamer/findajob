# Data handling for operator-run instances

This page is for the person who runs a findajob instance. It matters most when
you run one for someone else. It says where an instance keeps data, what
leaves the host, who can reach it, and how to remove it.

One instance serves one person. An operator may run instances for other
people; that means one instance per person, each with its own `state/`
directory and its own keys.
See Decision 37(c) in [`../roadmap.md`](../roadmap.md). Separating the keys is
the operator's job, and the code does not enforce it. The steps are in
[Multi-tenant hosts](install-docker.md).

## Who controls what

| Party | Controls |
|---|---|
| Operator | The host, the `state/` directory, every API key in `state/data/.env`, the sign-in pair, and the backups. |
| Data owner | Their own materials and decisions. They hold no technical control unless the operator hands over the sign-in pair. They may connect their own Gmail through a single-use setup link, so the operator does not handle the app password. Once saved, it is stored on the operator's host, and the operator can read it. |
| findajob project | Nothing at run time. The code has no telemetry and no phone-home. |

When the operator and the data owner are different people, the operator
decides what the instance sends out. Agree this with the data owner before
you start.

## Where the data lives

Everything is under the stack's `state/` directory. Nothing personal is in the
image or the repository.

| Path under `state/` | Holds |
|---|---|
| `data/pipeline.db` | Jobs, scores, notes, notifications, the audit log, the onboarding interview |
| `data/.env` | API keys, the notification topic, the sign-in pair. Mode 0600. findajob loads it at start-up, so the keys are not in the container's environment config (`docker inspect`). This is the only place API keys are stored. A key made with **Connect OpenRouter** is stored here, like a pasted key. |
| `candidate_context/` | Profile, master resume, writing samples |
| `companies/` | Briefings, tailored resumes, cover letters and other prep output |
| `config/` | Personal settings. `gmail.json` holds the Gmail app password if Gmail is connected. `free_mode.yaml` records whether free mode is on. `search_pause.json` records whether the search is paused. |
| `logs/`, `.backups/` | Run logs and local backup files |

## What leaves the host

Only the services you configure are called. Each row is a separate recipient.

| Recipient | Used for | What it receives |
|---|---|---|
| OpenRouter, and the model vendors it routes to | Every AI task: scoring, briefings, cover letters, resume tailoring, outreach, interview prep, company research, the onboarding interview | Profile, master resume, writing samples, job descriptions, contact names and companies for outreach, and the data owner's interview answers |
| Google Gemini (direct) | Podcast audio, only when a Gemini key is set | The podcast script text, built from the job and briefing content |
| RapidAPI | Job search, and looking up a LinkedIn job found in a job-alert email | Search terms and locations. When Gmail is connected, also the LinkedIn job numbers in job-alert emails. |
| Public job boards and company career APIs | Fetching job listings | The search term, company name or board identifier. No candidate content. |
| Gmail over IMAP | Job-alert ingestion and rejection detection, only when Gmail is connected | The app password. The scan uses read-only commands and nothing is sent back. |
| Sites that job-alert links point to | Fetching the description of a job found in an alert that is not from LinkedIn | A request from the host to the link in the alert, as if it had been clicked. Links in alert emails are often unique to the recipient, so the site can see that this one was opened. |
| ntfy.sh | Push notifications | The notification text, sent to a topic name that works as a shared secret |
| GitHub | Update check | A request for the latest release. No instance data. |

Every OpenRouter completion request asks OpenRouter to route it only to providers that
OpenRouter lists as not collecting user data (`data_collection: deny`). This is
OpenRouter's routing filter, not a retention guarantee; findajob does not request
zero-data-retention routing. The one
exception is a free (`:free`) model: one chosen on the Models page, or one of
the free models that free mode uses. The Models page warns about the first.
Free mode shows this label before it turns on: "Free models may keep or learn
from what you send them, and they stop after a daily limit." While free mode
is on, the steps in the shipped list (`config/free_models.yaml`) send their
text to free models without the setting. The other steps still use paid
models with the setting. **Switch back to paid models** turns free mode off. How long OpenRouter, the model vendors and Google keep a request is set by
their own terms and by the account settings of the key. Review those settings
for each key before you use it for a client.

## Who can reach the instance

- One HTTP Basic pair protects the web UI. The operator and the data owner
  share it if both sign in. There are no per-person accounts.
- The audit log field `changed_by` records which code path made a change. It
  does not record which person did. It cannot tell the operator's action from
  the data owner's.
- Anyone who can sign in can download a backup. A backup holds the candidate
  materials and the database. It holds no credentials. See
  [Restore from backup](restore.md#credentials-are-not-in-a-backup).
- A Gmail setup link opens one page without the sign-in. It works only while a sign-in pair is set, only once, and it can do nothing but save a Gmail address and app password for this instance. The operator creates it at `/config/gmail/` and can cancel it there. See [Setting up Gmail for someone else](../getting-started/gmail.md#setting-up-gmail-for-someone-else).
- If you expose the instance to the internet, follow
  [`internet-exposure.md`](internet-exposure.md).

## Removing an instance

When the data owner leaves, do all of these:

1. Stop the stack: `docker compose down`.
2. Delete the whole `state/` directory. This removes the database, the
   materials, the keys, the logs and the local backups.
3. Delete every backup file you copied elsewhere.
4. Delete the instance's OpenRouter key and its RapidAPI and Gemini keys at
   the provider. Revoke the Gmail app password in the Google account.
5. Unsubscribe the notification topic in the ntfy app and stop using the topic.
6. Remove the image and any reverse-proxy entry for the instance.

Data already sent to a provider stays under that provider's retention rules.
Deleting the instance's key does not delete it there.
