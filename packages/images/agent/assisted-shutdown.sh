#!/bin/bash
# /usr/local/bin/assisted-shutdown.sh — CONTAINER-SIDE shutdown helper.
#
# Runs INSIDE the blitzlog-agent container when the user (via Telegram
# bot / shutdown plugin) or the host (via watchdog detecting idle) asks
# the agent to stop. This script:
#   1. Exports the current opencode session to /workspace/.blitzlog/
#   2. Writes a metadata.json with session id / branch / commit / shutdown
#      reason
#   3. Notifies the user via Telegram
#   4. Touches /workspace/.shutdown — the host's watchdog polls for this
#      to do AWS-dependent cleanup (S3 upload, lock release, EC2 terminate)
#
# The container has NO AWS credentials — S3 uploads happen on the host
# after the container exits.

set -euo pipefail

SHUTDOWN_REASON="${_SHUTDOWN_REASON:-unknown}"
mkdir -p /workspace/.blitzlog

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1"; }

log "Container assisted-shutdown initiated: $SHUTDOWN_REASON"

# The sentinel is written from a trap, not as the last line of the
# script.
#
# Everything between here and the end is best-effort — an opencode call
# that fails, a session that cannot be listed — and a failure in any of
# them used to abort the script BEFORE the sentinel was written. The
# agent would then report a successful shutdown and nothing would
# happen: the host's watcher never sees the sentinel, so the container
# keeps running and the instance keeps billing.
#
# The trap also covers the case where this script is killed part-way
# through: the sentinel is the signal, and losing it loses the run's
# exit.
_shutdown_signal_sent=0
signal_shutdown() {
    if [ "$_shutdown_signal_sent" = "1" ]; then
        return 0
    fi
    _shutdown_signal_sent=1
    if ! touch /workspace/.shutdown; then
        log "WARNING: could not write /workspace/.shutdown — the host will not stop the container"
        return 0
    fi
    log "Container exit pending; host will upload artifacts and terminate."
}
trap signal_shutdown EXIT

# The opencode CLI talks to the running server, and `timeout` bounds
# it: a wedged CLI would hang here forever, and because the sentinel is
# written last, a hang means the shutdown never happens at all. The
# archive is best-effort — the shutdown proceeds either way.
#
# The host's `docker exec` is bounded at 60 s, so this must stay
# comfortably below that.
#
# The session list is scoped to the PROJECT, and the project is the
# repository the agent worked in. This script does not run there by
# default: the plugin's cwd is the opencode service's (the agent's
# HOME) and the host's `docker exec` cwd is /workspace — so the list
# comes back empty, the session is never found, and the transcript is
# never written. (Under OpenCode 1 the server ran from the repository,
# which is why this used to work.)
CLI_TIMEOUT="${_SHUTDOWN_CLI_TIMEOUT:-30}"
REPO_DIR="${_SHUTDOWN_REPO_DIR:-/workspace/repo}"
SESSION_ID=$(
    cd "$REPO_DIR" 2>/dev/null || cd /workspace 2>/dev/null || true
    timeout "$CLI_TIMEOUT" opencode session list --format json -n 1 2>/dev/null \
    | python3 -c "import sys,json; print(json.load(sys.stdin)[0]['id'])" 2>/dev/null || echo ""
)
if [ -n "$SESSION_ID" ]; then
    # V2 moved the export under the session subcommand.
    (cd "$REPO_DIR" 2>/dev/null || cd /workspace 2>/dev/null || true
     timeout "$CLI_TIMEOUT" opencode session export "$SESSION_ID") \
        > "/workspace/.blitzlog/session-archive-${SESSION_ID}.json" 2>/dev/null || true
    BRANCH=$(git -C /workspace/repo branch --show-current 2>/dev/null || echo "")
    COMMIT=$(git -C /workspace/repo rev-parse HEAD 2>/dev/null || echo "")
    python3 -c "import json; print(json.dumps({'sessionId': '$SESSION_ID', 'branch': '$BRANCH', 'commit': '$COMMIT', 'timestamp': $(date +%s000), 'shutdownReason': '$SHUTDOWN_REASON'}))" > "/workspace/.blitzlog/metadata.json" 2>/dev/null || true
    log "Session $SESSION_ID exported to /workspace/.blitzlog/"
else
    log "WARNING: no active session found to export"
fi

# Notify the user via Telegram (container has telegram bot creds).
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_USER_ID:-}" ]; then
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="${TELEGRAM_USER_ID}" \
        -d text="Assisted agent shutting down (reason: ${SHUTDOWN_REASON}). Session archived; host will finalize." \
        >/dev/null 2>&1 || true
fi
