# Notifications

Push notifications via [ntfy.sh](https://ntfy.sh) — free, open source, cross-platform.

## Setup

1. Go to <https://ntfy.sh> and pick a topic name (e.g. `yourname-jobsearch`).
   - Topics are public by default — choose something non-guessable.
   - findajob sends to ntfy.sh only. There is no setting for a self-hosted ntfy server.
2. Install the ntfy app on your phone (iOS and Android available).
3. Subscribe to your topic in the app.
4. Add to `data/.env` (the onboarding interview can also set this for you):
   ```bash
   NTFY_TOPIC=your-topic-name
   ```
   Replace `your-topic-name` with your own topic. After a hand edit, restart
   the stack with `docker compose up -d --force-recreate`.
5. Test:
   ```bash
   docker compose exec -u 1000 scheduler python3 /app/scripts/notify.py daily-stats   # your PUID for 1000
   ```

With no topic set, nothing is sent to ntfy: every notification still shows
on `/notifications/` in the app. The placeholder values `your-ntfy-topic` and
`your-topic-name` count as no topic. When you tell the setup interview that you
don't want notifications, it writes `your-ntfy-topic`.

While the search is paused (Settings → Pause search), the apply reminder, the daily stats and the weekly feedback review are not sent. The health check keeps running and stays quiet about the search it isn't running.

For the list of notification types, schedules, and how to add new ones, see
[`../operations/README.md#notifications`](../operations/README.md#notifications).
