#!/bin/bash
# scripts/test_prep_restart.sh <image>
#
# In a real container: a prep that a container restart stopped is freed by one
# watchdog run, and a live prep is never touched (#1586). Also a prep killed
# alone while a program it started lives on.
#
# The real /app/scripts/prep_application.py runs under tests/fixtures/prep_standin.py,
# which parks it at its first AI call. No network, no secrets, made-up data.
# Removes its own container and temporary folder, and nothing else.

set -euo pipefail

IMAGE="${1:?usage: scripts/test_prep_restart.sh <image>}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STATE="$(mktemp -d -t findajob-prep-restart-XXXXXX)"
CID=""
MOUNTED=(data logs companies candidate_context)

# Run Python inside the container as the app user; the program comes on stdin.
py() { docker exec -i -u 1000:1000 "$CID" python3 - "$@"; }
in_app() { docker exec -u 1000:1000 "$CID" sh -c "$1"; }

cleanup() {
    status=$?
    if [ -n "$CID" ]; then
        if [ "$status" -ne 0 ]; then
            echo "---- container log ----"
            docker logs --tail 60 "$CID" 2>&1 || true
            echo "---- prep output, lock folder, pipeline log ----"
            in_app 'tail -n 40 /app/data/prep-*.out; ls -la /app/data/.prep-runs; tail -n 40 /app/logs/pipeline.jsonl' || true
        fi
        # The entrypoint hands the mounted folders to uid 1000: hand them back to remove them.
        docker exec -u 0 "$CID" chown -R "$(id -u):$(id -g)" "${MOUNTED[@]/#//app/}" >/dev/null 2>&1 || true
        docker rm -f "$CID" >/dev/null 2>&1 || true
    fi
    rm -rf "$STATE" 2>/dev/null || echo "note: could not remove $STATE"
}
trap cleanup EXIT

wait_for() {
    local what="$1"
    shift
    for _ in $(seq 1 240); do
        if "$@" >/dev/null 2>&1; then return 0; fi
        sleep 0.25
    done
    echo "FAIL: timed out waiting for $what"
    return 1
}

# The entrypoint has finished (database ready) once it has started the main command.
ready() { in_app 'grep -qa "^sleep.900" /proc/[0-9]*/cmdline'; }

# A job claimed three minutes ago with its running task, both numbered $1.
seed() {
    py "$1" <<'PY'
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

n = int(sys.argv[1])
started = (datetime.now(UTC) - timedelta(minutes=3)).replace(microsecond=0)
posting = "Coordinate weekly deliveries across two warehouses and lead the operations team."
db = sqlite3.connect("/app/data/pipeline.db", timeout=30)
db.execute(
    "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, stage_updated, raw_jd_text) "
    "VALUES (?, ?, 'https://x.test', 'Sr Ops', ?, 'test', 'prep_in_progress', ?, ?)",
    (f"job{n}", f"fp{n}", f"Acme {n}", started.isoformat(), posting),
)
db.execute(
    "INSERT INTO background_tasks (id, job_id, kind, started_at) VALUES (?, ?, 'prep', ?)",
    (n, f"job{n}", started.strftime("%Y-%m-%d %H:%M:%S")),
)
db.commit()
PY
}

# Start prep $1 in its own process group, as the app does, and wait until it is at its
# first AI call. A second argument makes it start a program of its own first.
start_prep() {
    py "$1" "${2:-}" <<'PY'
import os
import subprocess
import sys

n, child = sys.argv[1], sys.argv[2]
env = {**os.environ, "FINDAJOB_BG_TASK_ID": n}
if child:
    env["PREP_STANDIN_CHILD"] = "1"
argv = [sys.executable, "/standin.py", "/app/scripts/prep_application.py", "--"]
with open(f"/app/data/prep-{n}.out", "ab") as out:
    subprocess.Popen(
        [*argv, f"Acme {n}", "Sr Ops", "https://x.test", f"job{n}"],
        env=env,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=out,
    )
PY
    wait_for "prep $1 to reach its first AI call" docker exec "$CID" test -f "/app/data/standin-$1.parked"
    in_app "grep -qx locked /app/data/standin-$1.parked"
}

# expect <n> <job stage> <task status> <lock file: yes|no>
expect() {
    py "$@" <<'PY'
import os
import sqlite3
import sys

n, *wanted = sys.argv[1:]
db = sqlite3.connect("/app/data/pipeline.db", timeout=30)
got = [
    db.execute("SELECT stage FROM jobs WHERE id=?", (f"job{n}",)).fetchone()[0],
    db.execute("SELECT status FROM background_tasks WHERE id=?", (int(n),)).fetchone()[0],
    "yes" if os.path.exists(f"/app/data/.prep-runs/{n}.lock") else "no",
]
if got != wanted:
    sys.exit(f"FAIL: job{n}: expected {wanted}, got {got}")
PY
}

watchdog() { docker exec -u 1000:1000 "$CID" python3 /app/scripts/watchdog.py; }

# Kill the process whose number is in the file $1, and wait until it is gone.
kill_and_wait() {
    in_app "kill -9 \$(cat /app/data/$1)"
    wait_for "$1 to end" in_app "! kill -0 \$(cat /app/data/$1)"
}

for dir in "${MOUNTED[@]}"; do mkdir -p "$STATE/$dir"; done
printf '# Profile\n\nName: Tester\n' >"$STATE/candidate_context/profile.md"
printf '# Resume\n\nRan operations.\n' >"$STATE/candidate_context/master_resume.md"
mounts=()
for dir in "${MOUNTED[@]}"; do mounts+=(-v "$STATE/$dir:/app/$dir"); done

CID="$(docker run -d --network none -e PUID=1000 -e PGID=1000 "${mounts[@]}" \
    -v "$REPO_ROOT/tests/fixtures/prep_standin.py:/standin.py:ro" "$IMAGE" sleep 900)"
wait_for "the container to start" ready

echo "[1] a restart stops a running prep"
seed 1
start_prep 1
watchdog
expect 1 prep_in_progress running yes
docker restart -t 1 "$CID" >/dev/null
wait_for "the container to restart" ready
watchdog
expect 1 scored failed no

echo "[2] a live prep after the restart is left alone"
seed 2
start_prep 2
watchdog
expect 2 prep_in_progress running yes

echo "[3] a prep killed alone, while its program lives and after it ends"
seed 3
start_prep 3 child
kill_and_wait standin-3.pid
watchdog
expect 3 prep_in_progress running yes
kill_and_wait standin-3.child
watchdog
expect 3 scored failed no
expect 2 prep_in_progress running yes

echo "OK: a stopped prep is freed and a live one is not (${SECONDS}s)"
