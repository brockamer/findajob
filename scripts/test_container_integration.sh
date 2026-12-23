#!/bin/bash
# scripts/test_container_integration.sh
#
# v0.1.1+: Fresh-install smoke test for the findajob container image.
#
# Spins up a throwaway stack with EMPTY bind mounts, provides the minimum
# realistic input (live API keys + one fixture candidate profile), runs the
# full triage-to-pipeline_complete cycle, and asserts a scored job lands in
# the DB. Proves a user can go from "clone + configure" to a working pipeline.
#
# Recommended pre-tag check. Run from any docker-equipped host before
# cutting a release tag. See docs/maintainers/release-process.md.
#
# Prereqs:
# - docker + docker compose v2 + BuildKit (the Dockerfile reads TARGETARCH, which
#   the legacy builder leaves unset; on Ubuntu's docker.io install docker-buildx)
# - findajob image available locally as ${FINDAJOB_TEST_IMAGE:-findajob:local}
#   (build with `docker build -t findajob:local .` from the repo root first)
# - A real data/.env with live API keys — either at
#   $HOME/.findajob/state/data/.env or ./data/.env
#
# Usage:
#   FINDAJOB_TEST_IMAGE=findajob:local scripts/test_container_integration.sh
#
# Expected runtime: 2–5 minutes (dominated by ~20 LLM scoring calls over
# the real network). API budget: ≤$0.10 per run.

set -euo pipefail

# ────────────────────────────────────────────────────────────────────────────
# 0. PUID/PGID guard — refuse to run as root
# ────────────────────────────────────────────────────────────────────────────
#
# The compose snippet below shells out $(id -u):$(id -g) at script-run time.
# Under `sudo` (or `sudo -E`), those resolve to 0:0, the container entrypoint
# tries `groupadd -g 0 lad`, collides with the existing root GID, and
# supercronic never starts (manifests as a 60s startup timeout downstream).
# Fail fast here with a clear diagnostic instead.

if [ "$(id -u)" -eq 0 ] || [ "$(id -g)" -eq 0 ]; then
    cat >&2 <<'EOM'
ERROR: this smoke script must NOT be run as root (uid=0 / gid=0).

The compose file embeds $(id -u):$(id -g) as PUID/PGID. Running under sudo
collapses both to 0, which collides with the container's root GID and
prevents the entrypoint from creating the unprivileged 'lad' user.

Re-invoke as your normal docker-group user, without sudo:

    scripts/test_container_integration.sh

If your account is not in the 'docker' group, add it once with
`sudo usermod -aG docker $USER` and re-login — don't sudo this script.
EOM
    exit 2
fi

# ────────────────────────────────────────────────────────────────────────────
# 1. Resolve repo root + fixture paths
# ────────────────────────────────────────────────────────────────────────────

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FIXTURES="$REPO_ROOT/tests/fixtures"

for f in smoke_profile.md smoke_jsearch_queries.txt smoke_prefilter_rules.yaml \
         smoke_in_domain_patterns.yaml smoke_target_companies.md; do
    if [ ! -f "$FIXTURES/$f" ]; then
        echo "ERROR: missing fixture $FIXTURES/$f" >&2
        exit 2
    fi
done

# ────────────────────────────────────────────────────────────────────────────
# 2. Resolve env + config inputs
# ────────────────────────────────────────────────────────────────────────────

IMAGE="${FINDAJOB_TEST_IMAGE:-findajob:local}"

# Source .env either from the standard install location or from the
# working copy — same fallback the old script used.
SRC_ENV=""
if [ -f "$HOME/.findajob/state/data/.env" ]; then
    SRC_ENV="$HOME/.findajob/state/data/.env"
elif [ -f "$REPO_ROOT/data/.env" ]; then
    SRC_ENV="$REPO_ROOT/data/.env"
else
    echo "ERROR: need data/.env with live API keys — either $HOME/.findajob/state/data/.env or $REPO_ROOT/data/.env" >&2
    exit 2
fi

# ────────────────────────────────────────────────────────────────────────────
# 3. Lay down scratch stack dir with empty bind mounts
# ────────────────────────────────────────────────────────────────────────────

SCRATCH="$(mktemp -d -t findajob-smoke-XXXXXX)"
cleanup() {
    echo "[cleanup] tearing down stack at $SCRATCH"
    if [ -d "$SCRATCH" ] && [ -f "$SCRATCH/compose.yaml" ]; then
        (cd "$SCRATCH" && docker compose down -v 2>/dev/null || true)
    fi
    # Roles files seeded by the container may be owned by root; re-own before rm.
    sudo chown -R "$(id -u):$(id -g)" "$SCRATCH" 2>/dev/null || true
    rm -rf "$SCRATCH"
}
trap cleanup EXIT

echo "[setup] scratch dir: $SCRATCH  image: $IMAGE"

mkdir -p "$SCRATCH/state"/{data,config,candidate_context,companies,logs}

# ────────────────────────────────────────────────────────────────────────────
# 4. Seed inputs into the bind mounts
# ────────────────────────────────────────────────────────────────────────────

# API keys → state/data/.env (copied from live install)
cp "$SRC_ENV" "$SCRATCH/state/data/.env"
chmod 600 "$SCRATCH/state/data/.env"

# Strip perimeter-auth env vars — the throwaway stack must be reachable
# without HTTP Basic Auth for the page assertions below. Real stacks
# gate these pages behind FINDAJOB_AUTH_USER/PASS; the smoke doesn't run
# `verify_auth` (that's a per-stack post-deploy step), so it's safe to
# drop these here. Idempotent — no-op if the source .env didn't have them.
sed -i '/^FINDAJOB_AUTH_USER=/d; /^FINDAJOB_AUTH_PASS=/d' "$SCRATCH/state/data/.env"

# Candidate profile → state/candidate_context/profile.md
cp "$FIXTURES/smoke_profile.md" "$SCRATCH/state/candidate_context/profile.md"

# Scorer config files → state/config/
cp "$FIXTURES/smoke_jsearch_queries.txt"       "$SCRATCH/state/config/jsearch_queries.txt"
cp "$FIXTURES/smoke_prefilter_rules.yaml"      "$SCRATCH/state/config/prefilter_rules.yaml"
cp "$FIXTURES/smoke_in_domain_patterns.yaml"   "$SCRATCH/state/config/in_domain_patterns.yaml"
cp "$FIXTURES/smoke_target_companies.md"      "$SCRATCH/state/config/target_companies.md"

# Empty feed_urls.txt — smoke test drives jobs via RapidAPI queries only.
# (jsearch_queries.txt is the shared query list every RapidAPI adapter reads;
# the name predates the JSearch retirement.)
: > "$SCRATCH/state/config/feed_urls.txt"

# Active-sources allow-list — must be explicit post-#681. With the sentinel
# pre-marked below, an absent active_sources.txt would resolve to "user picked
# none in onboarding" ([]), not to the 7-adapter default; the smoke would
# score zero jobs and fail. Seed the RapidAPI adapters that the smoke's
# .env + jsearch_queries.txt actually exercise (greenhouse/ashby/lever are
# orthogonal because feed_urls.txt is empty above; gmail_linkedin needs IMAP
# config we don't supply). JSearch is not seeded: its RapidAPI listing no
# longer accepts subscriptions, so a smoke that depends on it cannot pass.
cat > "$SCRATCH/state/config/active_sources.txt" <<EOF
# Seeded by scripts/test_container_integration.sh — fresh-install smoke.
jobs-api14
jobs-api14-indeed
EOF

# Pre-mark onboarding complete (#148) so /jobs/ and the other guarded pages
# don't 307-redirect to /onboarding/. The smoke seeds all seven config files by
# hand above; the interview-driven onboarding path is tested elsewhere.
: > "$SCRATCH/state/data/.onboarding-complete"

# ────────────────────────────────────────────────────────────────────────────
# 5. Write compose.yaml — mirrors ops/compose.yaml.example, overrides image
# ────────────────────────────────────────────────────────────────────────────

# The user the app runs as inside the container: compose passes it as PUID/PGID,
# and the process probe in step 15 execs as the same pair.
APP_UID=$(id -u)
APP_GID=$(id -g)

cat > "$SCRATCH/compose.yaml" <<EOF
services:
  scheduler:
    image: ${IMAGE}
    # No env_file: the image loads state/data/.env itself (#1393); step 15 checks where the key lands.
    environment:
      TZ: America/Los_Angeles
      PUID: ${APP_UID}
      PGID: ${APP_GID}
      HOME: /app
      JSP_BASE: /app
      FINDAJOB_JOBSYNC_ENABLED: "false"
      FINDAJOB_TRIAGE_TIMEOUT: "7200"
    volumes:
      - ./state/data:/app/data
      - ./state/config:/app/config
      - ./state/candidate_context:/app/candidate_context
      - ./state/companies:/app/companies
      - ./state/logs:/app/logs
    ports:
      - "127.0.0.1:${TEST_MATERIALS_PORT:-18090}:8090"
EOF

# ────────────────────────────────────────────────────────────────────────────
# 6. Bring up the stack and wait for supercronic to load cleanly
# ────────────────────────────────────────────────────────────────────────────

echo "[start] docker compose up -d"
(cd "$SCRATCH" && docker compose up -d)

EXEC="docker compose -f $SCRATCH/compose.yaml exec -T scheduler"

echo "[wait] supercronic read crontab"
DEADLINE=$(( $(date +%s) + 60 ))
READ_CRONTAB=0
while [ "$(date +%s)" -lt "$DEADLINE" ]; do
    if (cd "$SCRATCH" && docker compose logs scheduler 2>&1) | grep -q "read crontab"; then
        READ_CRONTAB=1
        break
    fi
    sleep 2
done

if [ "$READ_CRONTAB" -ne 1 ]; then
    echo "ERROR: supercronic did not log 'read crontab' within 60s" >&2
    (cd "$SCRATCH" && docker compose logs scheduler | tail -80) >&2
    exit 1
fi

# ────────────────────────────────────────────────────────────────────────────
# 7. Run triage.py in the foreground (tees stdout)
# ────────────────────────────────────────────────────────────────────────────

echo "[run] triage.py"
set +e
$EXEC python3 /app/scripts/triage.py
TRIAGE_EXIT=$?
set -e

if [ "$TRIAGE_EXIT" -ne 0 ]; then
    echo "ERROR: triage.py exited non-zero ($TRIAGE_EXIT)" >&2
    exit 1
fi

# ────────────────────────────────────────────────────────────────────────────
# 8. Assert pipeline_complete event with scored > 0 in pipeline.jsonl
# ────────────────────────────────────────────────────────────────────────────

echo "[assert] pipeline_complete event with scored > 0"
JSONL_SCORED=$($EXEC python3 -c "
import json, sys
scored = 0
found = False
try:
    with open('/app/logs/pipeline.jsonl') as fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get('event') == 'pipeline_complete':
                found = True
                scored = int(ev.get('scored', 0))
except FileNotFoundError:
    print('ERROR: /app/logs/pipeline.jsonl not found', file=sys.stderr)
    sys.exit(1)
if not found:
    print('ERROR: no pipeline_complete event in pipeline.jsonl', file=sys.stderr)
    sys.exit(1)
print(scored)
") || { echo "ERROR: pipeline.jsonl check failed" >&2; exit 1; }

if [ "$JSONL_SCORED" -lt 1 ]; then
    echo "ERROR: pipeline_complete event had scored=$JSONL_SCORED (expected >= 1)" >&2
    exit 1
fi
echo "  pipeline_complete.scored = $JSONL_SCORED"

# ────────────────────────────────────────────────────────────────────────────
# 9. Assert jobs table has rows in stage scored or manual_review
# ────────────────────────────────────────────────────────────────────────────

echo "[assert] jobs table has scored/manual_review rows"
JOB_COUNT=$($EXEC sqlite3 /app/data/pipeline.db \
    "SELECT COUNT(*) FROM jobs WHERE stage IN ('scored','manual_review');" | tr -d '[:space:]')

if [ -z "$JOB_COUNT" ] || [ "$JOB_COUNT" -lt 1 ]; then
    echo "ERROR: jobs table has 0 scored/manual_review rows (expected >= 1)" >&2
    exit 1
fi
echo "  jobs(scored|manual_review) = $JOB_COUNT"

# ────────────────────────────────────────────────────────────────────────────
# 12. Assert cost_log has rows (confirms #117 schema fold)
# ────────────────────────────────────────────────────────────────────────────

echo "[assert] cost_log has rows (schema fold)"
COST_COUNT=$($EXEC sqlite3 /app/data/pipeline.db \
    "SELECT COUNT(*) FROM cost_log;" | tr -d '[:space:]')

if [ -z "$COST_COUNT" ] || [ "$COST_COUNT" -lt 1 ]; then
    echo "ERROR: cost_log has 0 rows (expected >= 1 — #117 fold not working)" >&2
    exit 1
fi
echo "  cost_log rows = $COST_COUNT"

# ────────────────────────────────────────────────────────────────────────────
# 14. Web app smoke
# ────────────────────────────────────────────────────────────────────────────

echo "[assert] web app smoke"
VIEWER_PORT="${TEST_MATERIALS_PORT:-18090}"

HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:${VIEWER_PORT}/healthz" || echo "FAIL")
if [ "$HTTP_CODE" != "200" ]; then
    echo "ERROR: /healthz returned $HTTP_CODE (expected 200)" >&2
    exit 1
fi
echo "  /healthz: 200 OK"

# ────────────────────────────────────────────────────────────────────────────
# 15. data/.env is loaded by the app, not by Compose (#1393) — key NAMES only
# ────────────────────────────────────────────────────────────────────────────

echo "[assert] OPENROUTER_API_KEY is in the app processes, not in the container config"
CID=$(cd "$SCRATCH" && docker compose ps -q scheduler)
IN_CONFIG=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$CID" | grep -c '^OPENROUTER_API_KEY=' || true)
# Count the key in the environ of uvicorn and supercronic. The search strings are built
# at run time so this probe's own command line never matches them. It runs as the app's
# user: a container's root has no CAP_SYS_PTRACE, so it cannot read another uid's environ.
# Prints "<web> <cron>", then the processes it could not read. Never an environment value.
PROBE=$(docker compose -f "$SCRATCH/compose.yaml" exec -T -u "$APP_UID:$APP_GID" scheduler python3 -c "
import os
web, cron = 'uvi' + 'corn', 'super' + 'cronic'
found, unread = {}, []
for pid in os.listdir('/proc'):
    if not pid.isdigit() or int(pid) == os.getpid():
        continue
    name, kind = '?', None
    try:
        cmd = open(f'/proc/{pid}/cmdline', 'rb').read().split(b'\\0')
        name = os.path.basename(cmd[0].decode(errors='replace'))
        kind = 'cron' if name == cron else 'web' if any(web.encode() in c for c in cmd) else None
        env = open(f'/proc/{pid}/environ', 'rb').read().split(b'\\0')
    except OSError as exc:
        unread.append(f'{kind or name}[pid {pid}] {type(exc).__name__}')
        continue
    if kind:
        found[kind] = found.get(kind, False) or any(e.startswith(b'OPENROUTER_API_KEY=') for e in env)
print(int(found.get('web', False)), int(found.get('cron', False)))
print(', '.join(unread) or 'none')
")
IN_PROCS="${PROBE%%$'\n'*}"
UNREAD="${PROBE#*$'\n'}"
IN_EXEC=$($EXEC sh -c 'env | grep -c "^OPENROUTER_API_KEY=" || true')
echo "  config=$IN_CONFIG web,cron=$IN_PROCS plain-exec=$IN_EXEC"
if [ "$IN_CONFIG" != "0" ] || [ "$IN_PROCS" != "1 1" ] || [ "$IN_EXEC" != "0" ]; then
    echo "ERROR: expected config=0 web,cron=1 1 plain-exec=0" >&2
    echo "  processes the probe could not read: $UNREAD" >&2
    exit 1
fi

# The page that replaced /materials/ (#1583): All jobs, on its "Ready for you"
# chip. Redirects are not followed, so an onboarding or moved-page answer fails.
# The heading is on that page even with no jobs; the test below checks that it is
# not on Next steps, a 404 or the onboarding page.
# tests/test_container_smoke_page_check.py reads these two values.
PAGE_PATH='/jobs/?view=ready'
PAGE_TEXT='<h1>All jobs</h1>'
# [page-check]
PAGE_URL="http://localhost:${VIEWER_PORT}${PAGE_PATH}"
PAGE_CURL=0
PAGE_REPLY=$(curl -s -w '\n%{http_code} %{redirect_url}' "$PAGE_URL") || PAGE_CURL=$?
PAGE_STATUS="${PAGE_REPLY##*$'\n'}"
PAGE_BODY="${PAGE_REPLY%$'\n'*}"
if [ "$PAGE_CURL" -ne 0 ] || [ "${PAGE_STATUS%% *}" != "200" ] || [[ "$PAGE_BODY" != *"$PAGE_TEXT"* ]]; then
    echo "ERROR: GET $PAGE_URL: curl exit $PAGE_CURL, answered '$PAGE_STATUS'; expected exit 0 and 200 with '$PAGE_TEXT'. Body starts:" >&2
    head -n 15 <<<"$PAGE_BODY" >&2
    exit 1
fi
echo "  ${PAGE_PATH}: 200 with '${PAGE_TEXT}'"
# [/page-check]

# /docs/ must be reachable — regression guard for #224: docs/ was not baked
# into the image in v0.3.1, so the slug routes 404'd post-deploy.
# Slug list mirrors a representative subset of findajob.web.routes.docs._PAGES;
# `setup/*` was renamed to `getting-started/*` in the May-8 docs cleanup
# (#499–#503) and this list followed in v0.22.
for slug in "" usage troubleshooting getting-started operations/install-docker getting-started/api-keys getting-started/cost; do
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:${VIEWER_PORT}/docs/${slug}" || echo "FAIL")
    if [ "$HTTP_CODE" != "200" ]; then
        echo "ERROR: /docs/${slug} returned $HTTP_CODE (expected 200)" >&2
        exit 1
    fi
done
echo "  /docs/ + slug routes: 200 OK"

if (cd "$SCRATCH" && docker compose exec -T scheduler which rclone >/dev/null 2>&1); then
    echo "ERROR: rclone is still in the image" >&2
    exit 1
fi
echo "  rclone absent from image"

# ────────────────────────────────────────────────────────────────────────────
# 16. Done — cleanup runs on EXIT
# ────────────────────────────────────────────────────────────────────────────

echo
echo "✅  Fresh-install smoke passed."
echo "    Stack dir (auto-cleaned): $SCRATCH"
