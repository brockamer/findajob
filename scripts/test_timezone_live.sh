#!/bin/bash
# scripts/test_timezone_live.sh <image>
#
# In a real container: a time zone saved in Settings moves the schedule and the
# jobs without a restart, also while a job is running (#1134).
#
# The image's own start command runs, with a schedule of small test jobs mounted
# over the real one. Jobs named after a zone run only in the hour it is there now,
# so one that runs proves which zone the schedule uses. No network, no secrets.
# Removes its own container and temporary folder, and nothing else.
#
# LIVE_ZONE_PY=<file> puts that file in place of findajob/web/live_zone.py. CI uses
# it to see this script fail when no signal is sent.

set -euo pipefail

IMAGE="${1:?usage: scripts/test_timezone_live.sh <image>}"
STATE="$(mktemp -d -t findajob-timezone-live-XXXXXX)"
CID=""

in_app() { docker exec -u 1000:1000 "$CID" sh -c "$1"; }

cleanup() {
    status=$?
    if [ -n "$CID" ]; then
        if [ "$status" -ne 0 ]; then
            echo "---- container log ----"
            docker logs --tail 80 "$CID" 2>&1 || true
            echo "---- crontab, job output, event log ----"
            in_app 'cat /app/crontab; tail -n 5 /app/data/*.out; tail -n 20 /app/logs/pipeline.jsonl' || true
        fi
        docker exec -u 0 "$CID" chown -R "$(id -u):$(id -g)" /app/data >/dev/null 2>&1 || true
        docker rm -f "$CID" >/dev/null 2>&1 || true
    fi
    rm -rf "$STATE" 2>/dev/null || echo "note: could not remove $STATE"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $1"
    exit 1
}

wait_for() {
    local what="$1"
    shift
    for _ in $(seq 1 240); do
        if "$@" >/dev/null 2>&1; then return 0; fi
        sleep 0.25
    done
    fail "timed out waiting for $what"
}

# The hour it is now $1 hours east of UTC, and the next one in case it turns.
hours() {
    local h
    h=$((10#$(date -u +%H) + $1))
    echo "$((h % 24)),$(((h + 1) % 24))"
}

reads() { docker logs "$CID" 2>&1 | grep -c "read crontab" || true; }
reads_are() { [ "$(reads)" -eq "$1" ]; }
runs() { in_app "[ -s /app/data/$1.out ]"; }

# Save zone $1 in Settings, as the page does, and print the answer as plain text.
save() {
    docker exec -i -u 1000:1000 "$CID" python3 - "$1" <<'PY'
import base64
import re
import sys
import urllib.parse
import urllib.request

request = urllib.request.Request(
    "http://127.0.0.1:8090/settings/timezone/",
    data=urllib.parse.urlencode({"timezone": sys.argv[1]}).encode(),
    headers={"HX-Request": "true", "Authorization": "Basic " + base64.b64encode(b"tester:tester-pass-1").decode()},
)
with urllib.request.urlopen(request, timeout=20) as answer:
    text = re.sub(r"<[^>]+>", " ", answer.read().decode())
print(" ".join(text.split()).replace(" .", "."))
PY
}

mkdir -p "$STATE/data"
touch "$STATE/data/.onboarding-complete"
cat >"$STATE/jobs.yaml" <<EOF
jobs:
  utc:
    schedule: "*/2 * $(hours 0) * * * *"
    command: 'echo "\$TZ" >> /app/data/utc.out'
  east5:
    schedule: "*/2 * $(hours 5) * * * *"
    command: 'echo "\$TZ" >> /app/data/east5.out'
  east10:
    schedule: "*/2 * $(hours 10) * * * *"
    command: 'echo "\$TZ" >> /app/data/east10.out'
  slow:
    schedule: "*/2 * * * * * *"
    command: 'if [ -f /app/data/hold ]; then rm /app/data/hold; echo begin >> /app/data/slow.out; sleep 12; echo end >> /app/data/slow.out; fi'
EOF

swap=()
if [ -n "${LIVE_ZONE_PY:-}" ]; then
    swap=(-v "$(realpath "$LIVE_ZONE_PY"):/app/src/findajob/web/live_zone.py:ro")
fi

CID="$(docker run -d --network none -e PUID=1000 -e PGID=1000 -e TZ=UTC \
    -e FINDAJOB_AUTH_USER=tester -e FINDAJOB_AUTH_PASS=tester-pass-1 \
    ${swap[@]+"${swap[@]}"} \
    -v "$STATE/data:/app/data" -v "$STATE/jobs.yaml:/app/scheduled-jobs.yaml:ro" "$IMAGE")"
wait_for "the web app" in_app 'python3 -c "import urllib.request as u; u.urlopen(\"http://127.0.0.1:8090/healthz\", timeout=2)"'
wait_for "a job in the first zone" runs utc
in_app '[ ! -e /app/data/east5.out ] && [ ! -e /app/data/east10.out ]' || fail "a job of another zone ran before the change"
STARTED="$(docker inspect -f '{{.State.StartedAt}}' "$CID")"

echo "[1] a new zone with no job running"
ANSWER="$(save Etc/GMT-5)"
echo "    $ANSWER"
[[ "$ANSWER" == *"Saved. findajob now uses Etc/GMT-5."* ]] || fail "the page does not say the zone is in use"
wait_for "supercronic to read the crontab again" reads_are 2
wait_for "a job in the new zone" runs east5
in_app 'sort -u /app/data/east5.out | grep -qx Etc/GMT-5' || fail "the job itself has another zone"
LAST="$(in_app 'wc -l < /app/data/utc.out')"
sleep 5
[ "$(in_app 'wc -l < /app/data/utc.out')" -eq "$LAST" ] || fail "the old zone's job still runs"

echo "[2] a new zone while a job runs"
in_app 'touch /app/data/hold'
wait_for "the slow job to begin" runs slow
ANSWER="$(save Etc/GMT-10)"
echo "    $ANSWER"
[[ "$ANSWER" == *"Saved. findajob now uses Etc/GMT-10."* ]] || fail "the page does not say the zone is in use"
sleep 3
in_app '! grep -q end /app/data/slow.out && [ ! -e /app/data/east10.out ]' || fail "the reload did not wait for the running job"
wait_for "the slow job to end by itself" in_app 'grep -qx end /app/data/slow.out'
wait_for "supercronic to read the crontab a third time" reads_are 3
wait_for "a job in the second new zone" runs east10
in_app 'sort -u /app/data/east10.out | grep -qx Etc/GMT-10' || fail "the job itself has another zone"

echo "[3] nothing restarted, and a restart keeps the zone"
[ "$(docker inspect -f '{{.State.StartedAt}}' "$CID")" = "$STARTED" ] || fail "the container restarted"
docker restart -t 1 "$CID" >/dev/null
in_app 'rm -f /app/data/east10.out'
wait_for "a job in the same zone after the restart" runs east10

echo "OK: the schedule follows a new time zone without a restart (${SECONDS}s)"
