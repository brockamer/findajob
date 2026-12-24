# Gmail job-alert ingestion

findajob can ingest LinkedIn (and, via a configurable allowlist, other)
job-alert emails from your Gmail.

There are two entry points for the one-time setup:

- **During onboarding** — fresh stacks land at the Gmail-config gate after
  the in-app interview (after the chat-emit phase, the feed check, the
  timezone and spend-ceiling steps, and any feed-source key collection). You
  can save+verify your IMAP credentials there or click **Skip for now** to
  defer; either way you continue to the LinkedIn connections upload, which
  writes the onboarding sentinel and opens Next steps.
- **At any later time** — `/config/gmail/` on your stack is the same page
  outside the onboarding chrome. You can also re-enter the onboarding gate
  via `/onboarding/?mode=rerun` if you'd rather walk the structured flow.

The instructions below apply to both paths — the form fields and the IMAP
test mechanic are identical.

## What findajob will and won't access

> ⓘ **What findajob does — and doesn't do — with your Gmail.**

findajob reads your Gmail inbox for two purposes. It reads job-alert
emails from the senders listed for this findajob (LinkedIn by default) so it can score them
and surface them on your board. Every 30 minutes by default it also looks for rejection emails: it reads mail from a built-in list of hiring-system and employer senders, and mail from any sender that contains one of a few fixed rejection phrases. For each rejection it finds, it keeps the sender, subject, date, a short excerpt, and the company and role it names, for you to review. From job alerts it keeps each job's title, company and link. It **does not** send mail, modify labels, or move messages. Your
app password is stored only on the findajob server you use; the
findajob project never receives it. If someone else runs that
findajob for you, the password and what findajob keeps from your mail are stored on their server, and they are able to read both.

**What findajob sends to other services**

- Google receives your app password when findajob signs in to Gmail; no one else receives it.
- To look up a LinkedIn job from an alert, findajob sends the job's LinkedIn number to a job-lookup service (RapidAPI).
- For other jobs, findajob opens the link in the alert from its own server, as if the link had been clicked. Links in alert emails are often unique to you, so the sender can see that the link was opened.
- OpenRouter receives each job's title, company, location and description to score it, and again if an application is prepared for it. findajob asks OpenRouter to use only AI companies that don't keep it or train on it. If free AI models are turned on or chosen, they may keep or learn from what they receive.
- If notifications are turned on, ntfy.sh receives the company and job title in some notifications, and only the number of rejection emails found, never their content. Anyone who knows the notification topic name can read them.
- If an audio briefing is made for a job, Google's speech service receives its script.

Rejection emails themselves are not sent to any of these services.

What findajob keeps from your mail (not your app password) is included in any backup that the person who runs findajob downloads.

findajob is open source. You can audit the exact code that touches
your mailbox before granting access:

- [`src/findajob/gmail_imap.py`](https://github.com/brockamer/findajob/blob/main/src/findajob/gmail_imap.py) — IMAP client
- [`src/findajob/fetchers/adapters/gmail.py:GmailLinkedInAdapter`](https://github.com/brockamer/findajob/blob/main/src/findajob/fetchers/adapters/gmail.py)
- [`scripts/detect_rejections.py`](https://github.com/brockamer/findajob/blob/main/scripts/detect_rejections.py) — rejection reader
- [`src/findajob/rejection_detector/classifier.py`](https://github.com/brockamer/findajob/blob/main/src/findajob/rejection_detector/classifier.py) — rejection classifier

<details markdown="1">
<summary>Show full disclosure</summary>

### 1. Exact scope (what we touch)

Both readers open INBOX read-only (IMAP `LOGIN` to `imap.gmail.com:993`, then `SELECT INBOX` read-only), fetch with `FETCH (BODY.PEEK[])` so nothing is marked as read, and `LOGOUT`.

Job-alert reader (when the job search runs):

- `SEARCH (UID <last seen + 1>:* FROM "<sender>")` for each sender listed for this findajob.
- On the first connection, or after Gmail resets the mailbox's message IDs, `SEARCH (SINCE <30 days ago> FROM "<sender>")` instead.

Rejection reader (`scripts/detect_rejections.py`, every 30 minutes by default):

- `SEARCH (UID <last seen + 1>:* FROM "<domain>")` for each built-in hiring-system domain (Greenhouse, Ashby, Lever, Workday, SmartRecruiters and a few employer domains). The person who runs findajob can add domains by editing `config/gmail.json`; nobody can remove the built-in ones.
- `SEARCH (UID <last seen + 1>:* BODY "<phrase>")` for each of 7 fixed rejection phrases, with no sender filter.
- The first time it reads a mailbox (also after a reconnect or a switch to a different mailbox), and if Gmail renumbers the mailbox's messages, both searches use `SINCE <30 days ago>` instead.

The person who runs findajob can also re-run either reader by hand over a longer window: the rejection reader up to 60 days back, the job-alert reader with no limit.

That is the entire wire protocol. No `STORE`, no `COPY`, no `EXPUNGE`, no `APPEND`, no folder other than INBOX.

### 2. What we can't do

- findajob has no SMTP code path. It cannot send mail.
- findajob never calls `STORE`/`MOVE`/`EXPUNGE`. It cannot modify, label, or delete your messages.
- findajob fetches only the mail the searches above match. Gmail runs each search on its own server before anything is fetched. The rejection-phrase search matches mail from any sender.

### 3. Where your credentials live

- `config/gmail.json` on the findajob server only (chmod 600), at `state/config/gmail.json` on the host. Sent only to Google, when findajob signs in to Gmail. Never logged. Never sent to any AI model, scoring service or other outside service.
- Both `config/gmail.json` and `config/gmail_state.json` are gitignored — they cannot be accidentally committed.

### 4. How to revoke access

- **At Google (instant, total revocation):** [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) — revoke the app password you created for findajob.
- **In findajob (instant, removes this copy only):** the person who runs findajob can click *Disconnect Gmail integration* on `/config/gmail/`. Wipes both config files. Rejection records and jobs already kept stay. Google-side app password remains valid until separately revoked there.
- **Recommendation:** revoke at Google for any "I want this to stop now" scenario.

</details>

The single source of truth for this text is `src/findajob/web/templates/_gmail_disclosure.html` (the Jinja partial used by `/config/gmail/`, the onboarding gate and the setup-link page). The CI test in `tests/test_gmail_disclosure_sync.py` asserts the text above stays in sync with that partial — edits must touch both files.

## Setting up Gmail for someone else

Use this when the mailbox belongs to another person. Instead of asking for their app password, you send them a link. They open it, read the disclosure above, and enter their own Gmail address and app password. You never type it and never see it in a message, a chat or a screenshot.

The password is still stored on your findajob server, and you can read it there (`config/gmail.json`). The link keeps the password out of your hands in transit; it does not hide it from the person who runs the server. The page the owner sees says so.

- **You need a sign-in first.** A link works only while this findajob has a username and password set. The panel tells you to set one first when it has none, and a link opened on an instance without one is refused. The link page itself needs no sign-in, so without the gate anyone who could reach the instance could use it.
- **Create the link** on `/config/gmail/`, or on the Gmail step of onboarding, under **Let someone else connect their Gmail**. List the job-alert senders findajob may read, one email address per line (the same rule as the Gmail address: no spaces, quotes, backslashes, control characters or non-ASCII characters, but an apostrophe is fine; up to 20). Choose how long the link lasts: 1 day, 3 days (the default) or 7 days. Click **Create link**.
- **The link's address.** It starts with `FINDAJOB_WEB_URL` when that is set in `data/.env`. Otherwise it starts with the address you are using now. The panel shows what the link will start with. The other person must be able to open that address, so set `FINDAJOB_WEB_URL` to the one they use.
- **https only.** The link page refuses to open over plain http, because the owner's password would cross the network in the clear. The panel does not create a link whose address starts with `http://`. On a private network you can set `FINDAJOB_GMAIL_LINK_ALLOW_HTTP=1` in `data/.env` and restart findajob; the panel then shows a warning. A page opened over http with a good link is refused but the link is not used up.
- **The link is shown once.** Copy it and send it to the owner by a channel only they can read. findajob keeps a hash of the link, not the link, so it cannot show it again. If you lose it, create a new one. Treat the link like a password until it is used or has expired: anyone who holds it can enter a Gmail address and password on this instance.
- **Open it once yourself to check it loads.** Opening the page does not use the link up. Do not enter anything in it unless you mean to use it.
- **It works once.** After Google accepts the address and password, findajob saves them and the link is used up. A password Google rejects does not use it up. The link allows at most 20 tries in total, and it is cancelled once 5 rejected passwords are recorded. Creating a new link cancels any link that has not been used, and so does an in-app restore.
- **Track or cancel it** in the same panel. It shows whether the link is unused, used, expired or cancelled, when, and why a cancelled link was cancelled. **Cancel this link** stops an unused link at once.
- **A connected mailbox is replaced.** If Gmail is already connected, a link that the owner uses replaces that mailbox. Nothing changes until they use it.
- **Disconnecting.** The owner cannot disconnect from the page. They can remove the app password at [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) at any time, or ask you to click **Disconnect Gmail integration**.

findajob does not write the link or the password to any log. The access log shows the link as `/gmail-link/<redacted>`. A reverse proxy in front of findajob keeps its own log, which may hold the link until it is used or expires; see [Internet exposure](../operations/internet-exposure.md#allowlist).

## Step-by-step setup

### 1. Turn on 2-Step Verification

App passwords cannot be created without 2-Step Verification on your
Google Account. If you don't already have it on, follow Google's guide:
[Turn on 2-Step Verification](https://support.google.com/accounts/answer/185839).

### 2. Generate an app password

Go to <https://myaccount.google.com/apppasswords>. Sign in if prompted.

In the **App name** field, enter `findajob-<your-handle>` (e.g.
`findajob-myname`). Click **Create**.

Google displays a 16-character password with spaces — for example,
`abcd efgh ijkl mnop`. **Copy it now.** Google will not show it again
once you close the dialog.

### 3. Configure findajob

(After your stack is deployed:) open `/config/gmail/` on your findajob
stack. Paste your Gmail address and the 16-character app password
(letters and digits only; spaces are ignored). Click **Save**. Save runs the connection test, and within ~3 seconds
a green "Connection authorized" message appears under the buttons and
the status pill changes to **● Authorized**. A rejected app password or
an unreachable Gmail shows a red or amber message in the same place.
**Test connection** checks the saved credentials again later.

Once saved, the app password is not shown on the page again, and the
field stays blank. Leave it blank when you change other settings to
keep the saved password; paste a new one to replace it.

### 4. (Optional) Add other senders

The default sender allowlist is `jobalerts-noreply@linkedin.com`. To
pull alerts from additional sources, add their email addresses (one
per line, up to 20) and click Save again. To find a sender's exact address:
open one of their alert emails in your Gmail inbox and click
**Show details** to see the From: header.

## Account types that won't work

App passwords are not available for:

- Accounts with 2-Step Verification configured **only** with security
  keys (no fallback method).
- Google Workspace accounts where the admin has disabled app
  passwords for users.
- Accounts enrolled in **Advanced Protection**.

If yours is one of these, Gmail integration in findajob is not
available and the pipeline runs without it (Greenhouse / Ashby /
Lever direct fetches and RapidAPI LinkedIn search still cover most
ingestion volume).

## Troubleshooting

| Status pill | Likely cause | Fix |
|---|---|---|
| `● Off` | No Gmail settings are saved | Enter your address and app password and click **Save**. |
| `● Saved (not tested)` | Settings are saved but no test has given a result yet, for example because Gmail could not be reached when you saved a new address or app password | Click **Test connection**. |
| `● Login failed` | App password revoked, mistyped, or 2FA was disabled | Generate a new app password and re-save. |
| `● Connection error` | Transient network or IMAP issue | Should clear on the next triage run. Persistent errors may indicate port 993 blocked at the deploy host. |
| Status is `● Authorized` but no new jobs appear | Sender allowlist mismatch | Click into a real LinkedIn alert in your inbox; verify the From: header matches what's in the allowlist. |

## How to revoke access

See **§4 How to revoke access** in the disclosure above. Two surfaces:

1. **At Google** — instant, total revocation:
   <https://myaccount.google.com/apppasswords>.
2. **In findajob** — Disconnect button on `/config/gmail/`. Wipes both
   config files in your findajob only; Google-side app password remains
   valid until separately revoked.

## Authoritative sources

This guide was validated against:

- [Sign in with app passwords — Google Account Help](https://support.google.com/accounts/answer/185833?hl=en) (accessed 2026-04-30)
- [Add Gmail to another email client — Gmail Help](https://support.google.com/mail/answer/7126229?hl=en) (accessed 2026-04-30)
- [Choose your IMAP email client settings for Gmail](https://support.google.com/mail/answer/78892?hl=en) (accessed 2026-04-30)
