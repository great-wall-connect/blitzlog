#!/bin/bash
# /usr/local/bin/watchdog.sh — HOST-SIDE lifecycle manager for the
# blitzlog-agent container on Aliyun ECS.
#
# The Alicloud analogue of
# infra/aws/packer/scripts-docker-ubuntu/watchdog.sh (issue #125).
#
# Started by the blitzlog-agent systemd unit on instance boot. The
# watchdog:
#   1. Loads the pre-baked agent image into dockerd
#   2. Starts the container with the right env vars + volume mounts
#   3. Waits for the container to exit (any reason: shutdown tool,
#      idle, opencode finished, spot interruption, etc.)
#   4. Uploads container + host logs to OSS
#   5. Uploads session artifacts the container wrote to /workspace/.blitzlog/
#   6. Releases the bot-pool lock
#   7. Terminates the ECS instance
#
# The container has NO Alicloud credentials — all OSS work happens here
# on the host, which has the ECS instance RAM role.
#
# PROVIDER-SPECIFIC SUBSTITUTIONS vs the AWS watchdog:
#   * `aws s3 cp/rm/ls`  → the `blitzlog_oss_*` library (ossutil)
#   * `S3_LOGS_BUCKET`   → `OSS_LOGS_BUCKET`
#   * `S3_LOG_PREFIX`    → `OSS_LOG_PREFIX`
#   * IMDSv2 @ 169.254.169.254 → Aliyun metadata @ 100.100.100.200
#   * `aws ssm get-parameter` → `aliyun oos GetSecretParameter`
#   * `aws ec2 terminate-instances` → `aliyun ecs DeleteInstances`
#   * IMDS egress block  → 100.100.100.200 instead of 169.254.169.254
#
# Everything else — the hardening contract, the container hardening
# flags, the volume mounts, the shutdown watcher, the log upload
# ordering, the cleanup ordering — is deliberately identical. The host
# image is single-cloud by construction, so the backend is baked in
# rather than dispatched at runtime.

set -euo pipefail

# Issue #222: `log()` is defined before anything that can fail, so the
# env-file wait and the cleanup below report through the same channel
# as the rest of the watchdog.
LOG_FILE="/var/log/backend-bootstrap.log"
log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" | tee -a "$LOG_FILE"; }

# Compute the Aliyun metadata token + region + instance id (host
# credentials come from the ECS instance RAM role).
#
# The Aliyun metadata service is the IMDSv2 equivalent at
# 100.100.100.200. The token header names differ from AWS's:
# `X-aliyun-ecs-metadata-token` (vs `X-aws-ec2-metadata-token`).
#
# Issue #222: this runs BEFORE anything that can fail, so every failure
# path below — including "the bootstrap never wrote /etc/blitzlog.env" —
# knows which instance it has to release instead of stranding it.
TOKEN=$(curl -s -X PUT 'http://100.100.100.200/latest/api/token' \
    -H 'X-aliyun-ecs-metadata-token-ttl-seconds: 60')
INSTANCE_ID=$(curl -s -H "X-aliyun-ecs-metadata-token: $TOKEN" \
    http://100.100.100.200/latest/meta-data/instance-id)
REGION=$(curl -s -H "X-aliyun-ecs-metadata-token: $TOKEN" \
    http://100.100.100.200/latest/meta-data/region-id)
export ALIBABA_CLOUD_REGION="$REGION"

# Packer-baked signature: identifies the single agent image loaded
# into dockerd. /root/blitzlog.env is written by the Packer build
# alongside the image save step, with chmod 400 root:root. We source
# it BEFORE /etc/blitzlog.env so AGENT_IMAGE_REPO / AGENT_IMAGE_TAG
# are available when we build the docker run command.
source /root/blitzlog.env

# Issue #125: single source of truth for host-side OSS calls. Falls
# through to the caller's `log()` (defined above) for ERROR output.
source /usr/local/bin/blitzlog_oss_uploader.sh

# --- The cleanup, and the trap that guarantees it -------------------------
#
# Issue #222: the cleanup used to be plain top-level code at the end of
# the script, so it ran only when the watchdog reached the bottom. A
# `set -u` abort before `docker run` therefore uploaded no logs, left
# the Telegram bot-pool lock held, left the per-issue OOS token in
# place, and never released the ECS instance — which keeps billing.
#
# It is a function invoked from an EXIT trap now, so EVERY exit runs it:
# the normal path, a failed `docker run`, a `set -e`/`set -u` abort and
# the env-file timeout below. The trap is armed before the env file is
# read, and the body is defensive (`set +eu`) because the values it needs
# may be exactly what a failed start left unset — the one step that must
# always happen is the instance release at the end.
CONTAINER_EXIT=0
CLEANUP_DONE=0

cleanup() {
    # The normal path exits through this trap too, so run once.
    if [ "$CLEANUP_DONE" -eq 1 ]; then
        return 0
    fi
    CLEANUP_DONE=1

    # Unset vars expand to empty, and a failing step must not abort the
    # rest of the cleanup: the last step is the one that stops the
    # instance from billing.
    set +eu

    # Background helpers first: the .shutdown watcher and the deadline
    # watcher must not fire after the container is gone.
    if [ -n "${WATCHER_PID:-}" ]; then
        kill "$WATCHER_PID" 2>/dev/null || true
        wait "$WATCHER_PID" 2>/dev/null || true
    fi
    if [ -n "${DEADLINE_PID:-}" ]; then
        kill "$DEADLINE_PID" 2>/dev/null || true
        wait "$DEADLINE_PID" 2>/dev/null || true
    fi
    # Issue #201: the token-refresh poll loop has to be dead BEFORE the
    # OOS token parameter is deleted below — otherwise the loop keeps
    # reading a parameter that is on its way out and the log shows a
    # rotation that nobody can act on.
    if [ -n "${BLITZLOG_TOKEN_POLL_PID:-}" ]; then
        log "Stopping token refresh poll loop (pid=${BLITZLOG_TOKEN_POLL_PID})"
        kill "${BLITZLOG_TOKEN_POLL_PID}" 2>/dev/null || true
        # 100 ms grace period, then SIGKILL — the same escalation the
        # AWS watchdog uses (bash defers a trapped signal until the
        # running foreground command returns, so the trap can be late).
        for _ in 1 2 3 4 5; do
            if ! kill -0 "${BLITZLOG_TOKEN_POLL_PID}" 2>/dev/null; then
                break
            fi
            sleep 0.02
        done
        if kill -0 "${BLITZLOG_TOKEN_POLL_PID}" 2>/dev/null; then
            log "Token refresh poll loop did not exit on SIGTERM; sending SIGKILL"
            kill -9 "${BLITZLOG_TOKEN_POLL_PID}" 2>/dev/null || true
        fi
    fi

    # Stamp every object from this run with the same timestamp+instance
    # prefix, so all files from one ECS run sort together and never
    # overwrite each other (or a previous run's files on the same issue).
    RUN_TS=$(date -u +%Y%m%d_%H%M)
    RUN_TAG="${RUN_TS}_i${INSTANCE_ID}"

    # Defensive default for images baked before OSS_LOG_PREFIX was added to
    # the bootstrap env file. Falls back to the legacy flat env/logs/ path so
    # a mid-deploy window (new lambda, old image) doesn't produce
    # double-slash keys.
    : "${OSS_LOG_PREFIX:=${BLITZLOG_ENV}/logs}"

    # Upload container + host logs to OSS (BOTH per user request).
    for log in /var/log/blitzlog/*.log "$LOG_FILE"; do
        [ -f "$log" ] || continue
        log_name=$(basename "$log")
        log "Uploading $log_name to OSS"
        blitzlog_oss_put "${OSS_LOGS_BUCKET}" \
            "${OSS_LOG_PREFIX}/${RUN_TAG}_${log_name}" \
            "$log" || true
    done

    # Upload session artifacts the container wrote to /workspace/.blitzlog/
    for f in /workspace/.blitzlog/*; do
        [ -f "$f" ] || continue
        fname=$(basename "$f")
        log "Uploading $fname to OSS"
        blitzlog_oss_put "${SESSION_ARCHIVE_BUCKET:-${OSS_LOGS_BUCKET}}" \
            "${SESSION_ARCHIVE_PREFIX}/${RUN_TAG}_${fname}" \
            "$f" || true
    done

    # Release the bot pool lock (OSS delete) — required so the same bot can
    # be picked up by the next agent run.
    if [ -n "${TELEGRAM_BOT_NAME:-}" ] && [ -n "${TELEGRAM_SENDER_LOGIN:-}" ]; then
        log "Releasing bot pool lock for ${TELEGRAM_SENDER_LOGIN}/${TELEGRAM_BOT_NAME}"
        blitzlog_oss_rm "${OSS_LOGS_BUCKET}" \
            "bot-pool-locks/${TELEGRAM_SENDER_LOGIN}/${TELEGRAM_BOT_NAME}.json" \
            2>/dev/null || true
    fi

    # Clean up container
    sudo docker rm -f blitzlog-agent || true

    # Clean up instance-owned Alicloud state BEFORE terminating this instance.
    # Once DeleteInstances runs, the instance is shutting down and
    # subsequent API calls from this script may fail. Both cleanups are
    # idempotent.
    #
    # ORDER MATTERS: the token parameter is deleted first so a (future)
    # refresh chain cannot re-create it — the chain writes the token into
    # the OOS Parameter Store, so deleting the parameter first would leave
    # a window in which a firing iteration re-creates it — a zombie token
    # that outlives the run.
    log "Tearing down instance-owned Alicloud state"
    if [ -n "${GITHUB_TOKEN_SSM_PARAM:-}" ]; then
        log "Deleting OOS token parameter at ${GITHUB_TOKEN_SSM_PARAM#/}"
        # The failure is LOGGED, not swallowed: this parameter holds a LIVE
        # GitHub App installation token, so a denied delete leaves a
        # credential sitting in the OOS Parameter Store that nobody ever
        # rotates. It must not abort the teardown (the instance still has to
        # be released), so the error is reported and the script continues.
        if ! del_out=$(aliyun oos DeleteSecretParameter \
                --Name "${GITHUB_TOKEN_SSM_PARAM#/}" \
                --region "$REGION" 2>&1); then
            log "ERROR: failed to delete the OOS token parameter ${GITHUB_TOKEN_SSM_PARAM#/}: ${del_out}"
            log "ERROR: that parameter holds a live GitHub App installation token — delete it by hand:"
            log "ERROR:   aliyun oos DeleteSecretParameter --Name ${GITHUB_TOKEN_SSM_PARAM#/} --region ${REGION}"
        fi
    fi

    # Re-upload the host log so the TEARDOWN's own outcome reaches the
    # artifacts. The upload above runs BEFORE the token delete and the
    # instance release, so a failure in either left no trace anywhere: the
    # only record was on the instance, which the release then destroyed.
    # That is how a denied token delete went unnoticed for several runs —
    # the artifacts looked clean because they were taken too early.
    log "Uploading backend-bootstrap-teardown.log to OSS"
    blitzlog_oss_put "${OSS_LOGS_BUCKET}" \
        "${OSS_LOG_PREFIX}/${RUN_TAG}_backend-bootstrap-teardown.log" \
        "$LOG_FILE" || true

    # Release the ECS instance.
    #
    # `--InstanceId.1`, NOT `--InstanceId`: the API takes the instance ids
    # as a REPEATED parameter, and the aliyun CLI only sends `--InstanceId.1`
    # — with the bare `--InstanceId` the request goes out without the
    # parameter at all and the API answers
    #
    #   MissingParameter: The input parameter "InstanceId" that is
    #   mandatory for processing this request is not supplied.
    #
    # `--Force true` is REQUIRED, not an optimisation: DeleteInstances
    # releases an instance only when it is already Stopped, and the default
    # (Force=false) is a no-op for a Running instance. The instance is
    # Running at this point — the watchdog is releasing the box it is
    # running on. The repo's own bake-cleanup sweep uses the same shape
    # (scripts/alicloud/sweep-bake-resources.sh) and so does the provider
    # (lambda/provider/alicloud.py — `force=True`).
    #
    # The failure is LOGGED rather than swallowed. `2>/dev/null || true`
    # made this call invisible: the run would end, the artifacts would
    # upload, the bot lock would be released — and the instance would stay
    # up, billing, with nothing in the log to say why.
    if ! term_out=$(aliyun ecs DeleteInstances \
            --RegionId "$REGION" \
            --InstanceId.1 "$INSTANCE_ID" \
            --Force true 2>&1); then
        log "ERROR: failed to release ECS instance ${INSTANCE_ID}: ${term_out}"
        log "ERROR: the instance is still running and still billing — release it by hand:"
        log "ERROR:   aliyun ecs DeleteInstances --RegionId ${REGION} --InstanceId.1 ${INSTANCE_ID} --Force true"
    else
        log "Released ECS instance ${INSTANCE_ID}"
    fi
}

trap cleanup EXIT

# --- The env file ---------------------------------------------------------
#
# Issue #222: the unit is `systemctl enable`d, so systemd starts the
# watchdog at boot — possibly BEFORE the Lambda's bootstrap has written
# /etc/blitzlog.env (the bootstrap writes it last). The old
# `source /etc/blitzlog.env` then failed on a missing file and the unit
# died, leaving the bootstrap to start the watchdog a second time. Wait
# for the file instead.
ENV_FILE="/etc/blitzlog.env"
ENV_FILE_WAIT_SECS="${BLITZLOG_ENV_FILE_WAIT_SECS:-300}"
if [ ! -f "$ENV_FILE" ]; then
    log "Waiting up to ${ENV_FILE_WAIT_SECS}s for ${ENV_FILE} (the bootstrap writes it last)"
fi
waited=0
while [ ! -f "$ENV_FILE" ]; do
    if [ "$waited" -ge "$ENV_FILE_WAIT_SECS" ]; then
        log "ERROR: ${ENV_FILE} did not appear within ${ENV_FILE_WAIT_SECS}s — the bootstrap that writes it never ran, or died before reaching it."
        log "ERROR: exiting through the cleanup, which releases this instance. The bot-pool lock cannot be released without the env file."
        exit 1
    fi
    sleep 1
    waited=$((waited + 1))
done
if [ "$waited" -gt 0 ]; then
    log "Waited ${waited}s for ${ENV_FILE}"
fi

source "$ENV_FILE"

# --- The env contract -----------------------------------------------------
#
# Issue #222: a var the bootstrap does not write used to abort the
# watchdog at the COMMON_ARGS build with a bare `unbound variable` —
# before `docker run`, so no agent, and before the cleanup, so the run
# leaked the instance and the bot-pool lock. The required set fails HERE
# and by name; everything else degrades to empty and is reported.
REQUIRED_ENV_VARS=(
    MODE
    ISSUE_NUMBER
    REPO
    BLITZLOG_ENV
    OSS_LOGS_BUCKET
    OPENCODE_MODEL
)
OPTIONAL_ENV_VARS=(
    OPENCODE_API_KEY
    OPENCODE_PROMPT
    OPENCODE_BASE_URL
    OPENCODE_API_KEY_SSM_PARAM
    LOCAL_LLM_ENDPOINT
    LOCAL_LLM_MODEL
    LOCAL_LLM_API_KEY
    LOCAL_LLM_FALLBACK
    TAILSCALE_AUTH_KEY
    GIT_AUTHOR_NAME
    GIT_AUTHOR_EMAIL
    SESSION_ARCHIVE_BUCKET
    SESSION_ARCHIVE_PREFIX
    OSS_LOG_PREFIX
    STT_MODEL
    STT_LANGUAGE
    TELEGRAM_BOT_TOKEN
    TELEGRAM_BOT_NAME
    TELEGRAM_USER_ID
    TELEGRAM_SENDER_LOGIN
)

for var in "${REQUIRED_ENV_VARS[@]}"; do
    if [ -z "${!var:-}" ]; then
        log "ERROR: ${ENV_FILE} does not define ${var} (or it is empty)."
        log "ERROR: the file is written by the Lambda's bootstrap script — re-apply the Lambda (infra/alicloud/<env>) so the bootstrap and this image agree (issue #222)."
        exit 1
    fi
done
for var in "${OPTIONAL_ENV_VARS[@]}"; do
    if [ -z "${!var+set}" ]; then
        log "WARNING: ${ENV_FILE} does not define ${var}; the container gets an empty value."
    fi
done

# Issue #164: the canonical container-hardening contract (dropped
# capabilities, no-new-privileges, pids-limit, init, and the one
# documented Tailscale capability exemption). Sourced from the AMI —
# the Packer `file` provisioner uploads it and 02-systemd.sh copies it
# to /usr/local/bin/. The contract file itself is POSIX (no arrays, no
# bashisms) so the mise dev tasks can source it under /bin/sh too.
#
# `set -euo pipefail` is already in effect: if the contract file is
# missing from the AMI, this `source` fails and the watchdog aborts
# BEFORE the container starts. Fail-closed and loud — a container that
# silently ran without its hardening flags would be far worse. The EXIT
# trap (issue #222) still releases the instance.
source /usr/local/bin/container-hardening.env
export HOME=/root

# --- Host-side deadlines ------------------------------------------------
#
# The run-length cap and the idle cap are enforced on the HOST, not
# inside the container. The container-side idle watchdog is an opencode
# plugin, so it lives and dies with the opencode process: when opencode
# is OOM-killed (issue #143) the plugin dies with it, the entrypoint's
# `wait` blocks on the telegram bot, `docker run` never returns, and
# nothing is left to stop the run. A deadline that lives in the host
# survives that.
#
# The idle cap reads /workspace/.activity — a heartbeat the opencode
# idle-watchdog plugin refreshes while a session is ACTIVE. It is a
# separate file from /workspace/.idle on purpose: .idle is created
# before the container starts, so its mtime cannot distinguish "the
# agent is busy" from "the plugin has never run", and a stale .idle
# would fire the cap during the container's bootstrap. .activity only
# exists once the plugin has written it, so "the file is missing" means
# "no idle deadline yet" — the run-length cap still applies.
#
# The run-length default is the value the pre-Docker AWS flow used (a
# `timeout 7200` around the agent command), so a run cannot outlive
# its budget on this path either.
MAX_RUN_SECONDS="${BLITZLOG_MAX_RUN_SECONDS:-7200}"
IDLE_SECONDS="${BLITZLOG_IDLE_SECONDS:-3600}"

# Issue #164: expand the hardening contract into bash arrays we can
# splat into `docker run`. `read -r -a` is a bashism, which is fine —
# the watchdog is #!/bin/bash. (The contract FILE stays POSIX so the
# mise dev tasks can source it under /bin/sh.)
read -r -a HARDENING_ARGS <<<"$BLITZLOG_HARDENING_FLAGS"
read -r -a TAILSCALE_ARGS <<<"$BLITZLOG_TAILSCALE_FLAGS"
read -r -a TMPFS_ARGS <<<"$BLITZLOG_TMPFS_MOUNTS"

# Load the baked agent image
sudo docker load -i /opt/blitzlog/images/blitzlog-agent.tar.gz

# Pre-create .blitzlog (owned by host, so container's writes can't fail
# with permission denied) and .idle as a "container is alive" marker.
# We do NOT pre-create .shutdown — that's only created when the agent's
# shutdown tool runs assisted-shutdown.sh (as its LAST step, after
# exporting the session). This avoids a race against the watchdog's
# own exit-detection logic.
mkdir -p /workspace/.blitzlog
touch /workspace/.idle

# Issue #164: the container runs as a specific uid
# (BLITZLOG_CONTAINER_UID, see the hardening contract). A bind mount
# preserves the SOURCE's ownership, so the host paths the container
# writes to must be owned by that uid — otherwise the agent's first
# write fails with EACCES and the entrypoint aborts under `set -e`.
#
# The chown covers /workspace itself (the container clones the repo
# there) plus the pre-created markers above (the container re-touches
# /workspace/.idle on every start).
chown -R "$BLITZLOG_CONTAINER_UID:$BLITZLOG_CONTAINER_GID" /workspace

# Write the env file the container reads (and that shutdown.sh sources).
# Tailscale + local LLM env vars are passed through so the container
# can join a Tailnet (if TAILSCALE_AUTH_KEY is set) and point opencode
# at a local-LLM endpoint (if LOCAL_LLM_ENDPOINT is set). The container's
# entrypoint handles the actual setup; the bootstrap is just plumbing.
cat > /etc/blitzlog.env <<ENVEOF
MODE="${MODE:-assisted}"
ISSUE_NUMBER="${ISSUE_NUMBER}"
REPO="${REPO}"
BLITZLOG_ENV="${BLITZLOG_ENV}"
OSS_LOGS_BUCKET="${OSS_LOGS_BUCKET}"
SESSION_ARCHIVE_BUCKET="${SESSION_ARCHIVE_BUCKET}"
SESSION_ARCHIVE_PREFIX="${SESSION_ARCHIVE_PREFIX}"
OSS_LOG_PREFIX="${OSS_LOG_PREFIX}"
OPENCODE_API_KEY="${OPENCODE_API_KEY}"
OPENCODE_MODEL="${OPENCODE_MODEL}"
# Issue #204: the resolved base URL of a BYO / self-hosted endpoint
# (empty for a built-in provider). The container renders it as the
# provider's options.baseURL together with a models map. Re-emitted
# here because this rewrite OVERWRITES the bootstrap's write.
OPENCODE_BASE_URL="${OPENCODE_BASE_URL:-}"
# Issue #204: the server-derived secret-store path the HOST read the
# API key from. The path is not a secret (the credential is, and it
# crosses into the container as OPENCODE_API_KEY above); it is carried
# so the container can report where its credential came from.
OPENCODE_API_KEY_SSM_PARAM="${OPENCODE_API_KEY_SSM_PARAM:-}"
OPENCODE_PROMPT="${OPENCODE_PROMPT:-}"
LOCAL_LLM_ENDPOINT="${LOCAL_LLM_ENDPOINT:-}"
LOCAL_LLM_MODEL="${LOCAL_LLM_MODEL:-}"
LOCAL_LLM_API_KEY="${LOCAL_LLM_API_KEY:-}"
LOCAL_LLM_FALLBACK="${LOCAL_LLM_FALLBACK:-closed}"
TAILSCALE_AUTH_KEY="${TAILSCALE_AUTH_KEY:-}"
# Issue #218: OpenCode 2 dropped OPENCODE_SERVER_USERNAME — the
# server's username is always "opencode". The password still
# crosses the boundary; it is what the container configures the
# service with.
OPENCODE_SERVER_PASSWORD="${OPENCODE_SERVER_PASSWORD:-}"
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_USER_ID="${TELEGRAM_USER_ID:-}"
TELEGRAM_BOT_NAME="${TELEGRAM_BOT_NAME:-}"
TELEGRAM_SENDER_LOGIN="${TELEGRAM_SENDER_LOGIN:-}"
# Audit-trail identity (issue #119). The bootstrap fetched
# these from /blitzlog/users/<owner>/git-author/{name,email} and
# sourced them into scope; we re-emit them here so the
# rewrite of /etc/blitzlog.env (which overwrites the bootstrap's
# write) doesn't lose them. The container's entrypoint.sh
# reads GIT_AUTHOR_NAME / GIT_AUTHOR_EMAIL and runs
# "git config --global user.{name,email}" so agent commits
# are attributed to the operator, not root@<hostname>.
#
# Issue #222: that command used to be written with backticks, which
# bash executed on the HOST every time this unquoted heredoc was
# expanded.
GIT_AUTHOR_NAME="${GIT_AUTHOR_NAME:-}"
GIT_AUTHOR_EMAIL="${GIT_AUTHOR_EMAIL:-}"
STT_MODEL="${STT_MODEL:-base.en}"
STT_LANGUAGE="${STT_LANGUAGE:-en}"
ALIBABA_CLOUD_REGION="${REGION}"
# The host-side deadlines, re-emitted with the values this run
# actually uses. The bootstrap may have set them; the defaults above
# apply when it did not. The rewrite of /etc/blitzlog.env (which
# overwrites the bootstrap's write) must not lose them.
BLITZLOG_MAX_RUN_SECONDS="${MAX_RUN_SECONDS}"
BLITZLOG_IDLE_SECONDS="${IDLE_SECONDS}"
ENVEOF

# Issue #201: the host-side token-refresh poll loop. The Function
# Compute timer trigger re-mints the GitHub App installation token
# for every live run and overwrites it in the OOS Parameter Store
# (blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue>); the poll loop
# below re-reads that parameter every 5 min and rewrites the
# bind-mounted credential files whenever the value changes, so a run
# that outlives the token's 1 h GitHub cap keeps a working
# credential. Sourced BEFORE the initial token write below so the
# same `_bl_tokenpoll_write_*` helpers are used at startup and on
# every subsequent refresh.
source /usr/local/bin/blitzlog_token_poll.sh

# Pull the GitHub token from the OOS Parameter Store (autonomous mode
# needs it for git push).
#
# Issue #201: the token is NOT read once and forgotten any more. The
# Alicloud refresh sweep (lambda/refresh_sweep.py, driven by the FC
# timer trigger in infra/alicloud/modules/core/function_compute.tf)
# re-mints the installation token before it expires and overwrites
# the OOS parameter; the poll loop started below picks the new value
# up. Without it, a run longer than one hour lost GitHub access at
# the worst possible moment — the `git push` at the end of the task.
#
# The parameter name carries no leading slash — the Lambda hands us
# the SSM-style path (/blitzlog/<env>/ephemeral/...) and OOS names its
# parameters blitzlog/<env>/...
if [ -n "${GITHUB_TOKEN_SSM_PARAM:-}" ]; then
    OOS_TOKEN_PARAM="${GITHUB_TOKEN_SSM_PARAM#/}"
    GITHUB_TOKEN=$(_bl_tokenpoll_read_oos "$OOS_TOKEN_PARAM" "$REGION")
    if [ -n "$GITHUB_TOKEN" ]; then
        # Issue #145: pre-create the per-instance gh-config
        # bind-mount point so the path exists when docker starts
        # (the bind mount's host side must exist or docker creates
        # it as root and the container's `gh auth login` writes
        # cannot be made world-readable).
        #
        # Issue #164: the HOST is now the only writer of these two
        # files. They are mounted READ-ONLY into the container, so
        # the agent cannot tamper with the host's copy, and the
        # watchdog's poll loop overwrites them on every subsequent
        # refresh. The container-side `gh auth login` is therefore
        # only a local-dev fallback (see entrypoint.sh).
        mkdir -p "/root/gh-config/${INSTANCE_ID}"
        mkdir -p /root/.git-credentials.d
        # The library helpers are the single source of truth for
        # the credential-file shape. Using them here (and in the
        # poll loop) means a future format change ships in one
        # place, not two.
        _bl_tokenpoll_write_git_creds "$GITHUB_TOKEN" \
            /root/.git-credentials.d/github
        _bl_tokenpoll_write_gh_hosts_yml "$GITHUB_TOKEN" \
            "/root/gh-config/${INSTANCE_ID}/hosts.yml"
        git config --global credential.helper \
            'store --file /root/.git-credentials.d/github'
        # Issue #164: hand the credential files to the container's uid. A
        # bind mount preserves the source's ownership, so a root-owned
        # 0600 file would be unreadable from inside a container that
        # does not run as root. The poll loop REPLACES these files on
        # every refresh (a rename, so a reader never sees a
        # half-written token), and it copies this ownership onto the
        # replacement — a renamed file is a new inode, so the
        # ownership does not carry over by itself.
        chown -R "$BLITZLOG_CONTAINER_UID:$BLITZLOG_CONTAINER_GID" \
            /root/.git-credentials.d "/root/gh-config/${INSTANCE_ID}"
    fi

    # Issue #201: the poll loop itself. It reads the OOS parameter
    # every `BLITZLOG_TOKEN_POLL_INTERVAL` seconds (300 s by default)
    # and rewrites the credential files whenever the refresh sweep
    # has published a new token.
    #
    # The loop VERIFIES a newly observed token against this
    # repository BEFORE swapping it into the credential files: GitHub
    # occasionally issues an installation token whose per-repository
    # grant has not fully materialised, and such a token makes git
    # fail with "remote: Repository not found" against a private repo.
    # Holding it back keeps the previous (still valid) token in place
    # until the new one works. REPO is "<owner>/<repo>"; when it is
    # empty the loop cannot verify and falls back to rotating
    # unverified (the pre-verification behaviour).
    BLITZLOG_TOKEN_REPO="${REPO:-}"
    export BLITZLOG_TOKEN_REPO
    # `blitzlog_start_token_poll_loop` writes the subshell's PID to
    # the global `BLITZLOG_TOKEN_POLL_PID`. We use a global instead
    # of `$(...)` capture because bash's `wait` for a non-direct
    # child (the subshell is a grandchild of the watchdog once it
    # runs inside a function) is unreliable; killing by PID sidesteps
    # the issue. See the comment in blitzlog_token_poll.sh for the
    # rationale.
    blitzlog_start_token_poll_loop \
        "$OOS_TOKEN_PARAM" \
        "$REGION" \
        /root/.git-credentials.d/github \
        "/root/gh-config/${INSTANCE_ID}/hosts.yml" \
        "${BLITZLOG_TOKEN_POLL_INTERVAL:-300}"
    log "Started token refresh poll loop (pid=${BLITZLOG_TOKEN_POLL_PID}, interval=${BLITZLOG_TOKEN_POLL_INTERVAL:-300}s, verify_repo=${BLITZLOG_TOKEN_REPO:-none})"
fi

# Random opencode server password — written to env, then read by container
OPENCODE_SERVER_PASSWORD=$(openssl rand -hex 16)
export OPENCODE_SERVER_PASSWORD
echo "OPENCODE_SERVER_PASSWORD=$OPENCODE_SERVER_PASSWORD" >> /etc/blitzlog.env

# Start the blitzlog-agent container. /var/log/blitzlog and /workspace
# are host-mounted so the container's logs and session artifacts are
# accessible to the watchdog after the container exits.
mkdir -p /var/log/blitzlog
mkdir -p /workspace

# Issue #164: the container runs as an unprivileged uid and its rootfs
# is read-only, so every host path it writes to has to be owned by
# that uid. /var/log/blitzlog holds the container's logs (the watchdog
# uploads them to OSS after the run). /workspace was already chowned
# above, right after its marker files were created.
chown -R "$BLITZLOG_CONTAINER_UID:$BLITZLOG_CONTAINER_GID" /var/log/blitzlog

# Common env vars (passed to every container launch).
COMMON_ARGS=(
    -e "MODE=${MODE:-}"
    -e "ISSUE_NUMBER=${ISSUE_NUMBER:-}"
    -e "REPO=${REPO:-}"
    -e "OPENCODE_MODEL=${OPENCODE_MODEL:-}"
    -e "OPENCODE_BASE_URL=${OPENCODE_BASE_URL:-}"
    -e "OPENCODE_API_KEY_SSM_PARAM=${OPENCODE_API_KEY_SSM_PARAM:-}"
    -e "OPENCODE_PROMPT=${OPENCODE_PROMPT:-}"
    -e "OPENCODE_API_KEY=${OPENCODE_API_KEY:-}"
    -e "LOCAL_LLM_ENDPOINT=${LOCAL_LLM_ENDPOINT:-}"
    -e "LOCAL_LLM_MODEL=${LOCAL_LLM_MODEL:-}"
    -e "LOCAL_LLM_API_KEY=${LOCAL_LLM_API_KEY:-}"
    -e "LOCAL_LLM_FALLBACK=${LOCAL_LLM_FALLBACK:-}"
    -e "TAILSCALE_AUTH_KEY=${TAILSCALE_AUTH_KEY:-}"
    -e "OPENCODE_SERVER_PASSWORD=${OPENCODE_SERVER_PASSWORD:-}"
    -e "BLITZLOG_ENV=${BLITZLOG_ENV:-}"
    -e "OSS_LOGS_BUCKET=${OSS_LOGS_BUCKET:-}"
    -e "SESSION_ARCHIVE_BUCKET=${SESSION_ARCHIVE_BUCKET:-}"
    -e "SESSION_ARCHIVE_PREFIX=${SESSION_ARCHIVE_PREFIX:-}"
    -e "OSS_LOG_PREFIX=${OSS_LOG_PREFIX:-}"
    # Issue #164: GITHUB_TOKEN is deliberately NOT passed to the
    # container. The host owns the credential files and mounts them
    # READ-ONLY, so the agent gets its credentials without the token
    # ever appearing in the container's environment (where `docker
    # inspect` and every same-uid process could read it).
    -e "GIT_AUTHOR_NAME=${GIT_AUTHOR_NAME:-}"
    -e "GIT_AUTHOR_EMAIL=${GIT_AUTHOR_EMAIL:-}"
    # The HOST owns the shutdown deadline, so the plugin's own
    # idle-shutdown timer is switched off (0 = disabled) — two timers
    # racing would send the user two Telegram notices for one
    # shutdown. The plugin is told the host's deadline so its idle ping
    # can say how long is actually left instead of promising a time
    # that has moved. The AWS watchdog has no deadline yet (#200), so
    # there the plugin's own timer is still what stops an idle run.
    -e "BLITZLOG_IDLE_SHUTDOWN_MINUTES=0"
    -e "BLITZLOG_IDLE_DEADLINE_MINUTES=$((IDLE_SECONDS / 60))"
    # Issue #165 / #175: the container has NO Alicloud credentials BY
    # DESIGN. This makes the Aliyun SDKs refuse the instance metadata
    # service (and therefore the instance RAM role) even if the
    # network path is open — on top of the host-side iptables rule
    # that drops metadata traffic from the container's network.
    #
    # The Alicloud analogue of the AWS side's
    # `AWS_EC2_METADATA_DISABLED=true`. The Alibaba Cloud SDK
    # credential chain falls back to the instance RAM role when no
    # explicit credential is configured, so the container needs an
    # explicit switch that disables that fallback.
    -e "ALIBABA_CLOUD_ECS_METADATA_DISABLED=true"
    -e "ALIBABA_CLOUD_IMDSV1_DISABLED=true"
)

# Mode-specific env vars. We don't reference these outside the
# matching branch — `set -u` would otherwise kill the script when a
# var that isn't declared in /etc/blitzlog.env for the current mode
# is read. This is intentional: a future contributor adding a var the
# watchdog should pass gets a loud failure, not a silent empty value.
if [ "$MODE" = "assisted" ]; then
    COMMON_ARGS+=(
        -e "STT_MODEL=${STT_MODEL:-}"
        -e "STT_LANGUAGE=${STT_LANGUAGE:-}"
        -e "TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN:-}"
        -e "TELEGRAM_BOT_NAME=${TELEGRAM_BOT_NAME:-}"
        -e "TELEGRAM_USER_ID=${TELEGRAM_USER_ID:-}"
    )
fi

# Tailscale needs CAP_NET_ADMIN (to create and configure the WireGuard
# interface), CAP_NET_RAW (for `tailscale ping`'s ICMP probes) and the
# /dev/net/tun character device (for the tunnel itself).
#
# This is the ONE and ONLY relaxation of --cap-drop=ALL in the whole
# project, and it is granted ONLY when TAILSCALE_AUTH_KEY is set —
# i.e. only on runs that actually enrol in a Tailnet. Every other run
# gets --cap-drop=ALL and nothing else.
#
# The flags come from the canonical contract
# (packages/images/agent/container-hardening.env) so the dev tasks in
# mise.toml grant exactly the same exemption.
#
# Passing --device /dev/net/tun is what makes the in-container join
# actually work. Before issue #164 the capability flags were passed
# WITHOUT the device and `tailscaled` was started without
# --tun=userspace-networking, so the join could never establish a
# tunnel. The host-side counterpart is 01-system.sh, which loads the
# `tun` module and creates /dev/net/tun on the AMI.
TUNNEL_FLAGS=()
if [ -n "${TAILSCALE_AUTH_KEY:-}" ]; then
    TUNNEL_FLAGS=("${TAILSCALE_ARGS[@]}")
fi

# The graceful shutdown path. Every trigger — the agent's shutdown
# tool, the idle watchdog, the spot watchdog, and the deadlines below
# — ends up here.
#
# assisted-shutdown.sh (inside the container) exports the session,
# writes metadata.json, notifies the user on Telegram and touches
# /workspace/.shutdown, which is what the .shutdown watcher above
# watches. Running it through `docker exec` therefore produces the
# SAME convergence point as an agent-initiated shutdown: one sentinel,
# one SIGTERM, one cleanup path. The reason is passed through so the
# run's metadata.json says which deadline fired.
#
# `docker exec` needs a container that still answers. A container too
# wedged to exec into is stopped the hard way instead — the session
# archive is lost, but the instance is not.
bl_graceful_shutdown() {
    local reason="$1"
    log "Requesting the agent's shutdown (reason: ${reason})"
    timeout 60 sudo docker exec \
        -e _SHUTDOWN_REASON="$reason" \
        blitzlog-agent /usr/local/bin/assisted-shutdown.sh || true
    # The .shutdown watcher SIGTERMs the container when the helper
    # touches the sentinel. If the helper could not run — or ran but
    # did not touch it — stop the container directly.
    sudo docker kill --signal TERM blitzlog-agent 2>/dev/null || true

    # A container that ignores SIGTERM would keep `docker run` blocked
    # and the instance billing, which is the exact failure the deadline
    # exists to prevent. Give the entrypoint's TERM trap a minute to
    # archive the session and exit, then escalate.
    local waited=0
    while [ "$waited" -lt 60 ]; do
        if ! sudo docker inspect -f '{{.State.Running}}' blitzlog-agent 2>/dev/null \
            | grep -q true; then
            return 0
        fi
        sleep 1
        waited=$((waited + 1))
    done
    log "ERROR: the container ignored SIGTERM — sending SIGKILL"
    sudo docker kill --signal KILL blitzlog-agent 2>/dev/null || true
}

# Host-side .shutdown watcher. Mirrors the local mise.toml
# image-telegram-live-assisted watcher. Polls for the agent's shutdown
# signal (touched by assisted-shutdown.sh, both for the user-invoked
# shutdown tool and for spot-interrupt emergency save) and SIGTERMs the
# container — otherwise the entrypoint's TERM trap is never triggered and
# the `docker run` below blocks until Aliyun reclaims it.
(
    while [ ! -f /workspace/.shutdown ]; do
            sleep 1
    done
    log ".shutdown detected; sending SIGTERM to blitzlog-agent"
    sudo docker kill --signal TERM blitzlog-agent 2>/dev/null || true
) &
WATCHER_PID=$!

# Deadline watcher. Runs alongside the .shutdown watcher and stops the
# run when it has gone on too long, or when the agent has stopped
# doing anything.
(
    started=$SECONDS
    # The last activity timestamp we managed to read. Empty until the
    # plugin has written a readable one: the file only appears once
    # the agent has done something, and a torn read must not look like
    # an agent that has been silent since the beginning of time.
    last_active=""
    while :; do
        sleep 10
        now=$SECONDS

        if [ $((now - started)) -ge "$MAX_RUN_SECONDS" ]; then
            log "run-length cap reached (${MAX_RUN_SECONDS}s) — stopping the agent"
            bl_graceful_shutdown "run_length_cap"
            break
        fi

        # The heartbeat carries the epoch milliseconds of the last
        # agent activity, so the deadline does not depend on the mtime
        # surviving the bind mount.
        if [ -f /workspace/.activity ]; then
            raw=$(cat /workspace/.activity 2>/dev/null || echo "")
            case "$raw" in
                ''|*[!0-9]*) : ;;
                *) last_active=$raw ;;
            esac
            if [ -n "$last_active" ]; then
                idle_for=$(( now - last_active / 1000 ))
                if [ "$idle_for" -ge "$IDLE_SECONDS" ]; then
                    log "idle cap reached (${IDLE_SECONDS}s without agent activity) — stopping the agent"
                    bl_graceful_shutdown "idle_timeout"
                    break
                fi
            fi
        fi
    done
) &
DEADLINE_PID=$!

# Defense in depth: clear any stale .shutdown left over from a crashed
# previous run. watchdog.sh no longer pre-creates it, so on a fresh
# instance .shutdown only ever appears because the agent's shutdown
# tool or the spot_watchdog plugin just ran assisted-shutdown.sh.
rm -f /workspace/.shutdown

# Same for the activity heartbeat: a leftover one from an earlier run
# would make the idle deadline look already-expired the moment the
# container starts.
rm -f /workspace/.activity

# Issue #164: the credential files are owned by the HOST and mounted
# READ-ONLY (see the comment on the chown above). The container's uid
# can read them but cannot write them, so the agent cannot tamper with
# the host's copy of the token. The container's HOME is a tmpfs (see
# TMPFS_ARGS above), so the two credential paths are bind-mounted
# INSIDE it.
#
# `CONTAINER_EXIT` is initialised at the top of this script (issue
# #222) so the EXIT trap's cleanup has it even when the watchdog never
# reaches the container.

# Defense in depth (issue #175): block the instance metadata service
# from the CONTAINER's network.
#
# The container runs as root on the docker bridge, so it can reach
# 100.100.100.200 and assume the ECS instance RAM role. That role can
# read OOS parameters the container must never see — the GitHub App's
# private key and the webhook secret among them (issue #175) — so
# "the container has no Alicloud credentials" is only true while it
# cannot reach the metadata service.
#
# DOCKER-USER is only traversed by FORWARDED container traffic, so the
# HOST's own metadata access (the watchdog's token + region fetches
# above) is unaffected.
#
# This is FAIL-CLOSED. The first version of this rule was best-effort:
# it logged a warning and started the agent anyway, so a boundary that
# was not actually in force looked exactly like one that was — and the
# gap went unnoticed for a release cycle (issue #175). If the rule
# cannot be installed, the agent does not start; the cleanup path below
# still runs, so the instance is not stranded.
block_metadata_from_container() {
    if ! command -v iptables >/dev/null 2>&1; then
        log "ERROR: iptables is not available — cannot block the Aliyun metadata service from the container network"
        return 1
    fi
    if iptables -C DOCKER-USER -d 100.100.100.200 -j DROP >/dev/null 2>&1; then
        return 0
    fi
    if ! iptables -I DOCKER-USER -d 100.100.100.200 -j DROP >/dev/null 2>&1; then
        log "ERROR: could not install the DOCKER-USER rule that blocks the Aliyun metadata service from the container network"
        return 1
    fi
    return 0
}

run_agent_container() {
    sudo docker run --name blitzlog-agent \
        "${HARDENING_ARGS[@]}" \
        "${TMPFS_ARGS[@]}" \
        "${TUNNEL_FLAGS[@]}" \
        "${COMMON_ARGS[@]}" \
        -v /opt/whisper-stt/models:/opt/whisper-stt/models:ro \
        -v "/root/.git-credentials.d:${BLITZLOG_CONTAINER_HOME}/.git-credentials.d:ro" \
        -v "/root/gh-config/${INSTANCE_ID}:${BLITZLOG_CONTAINER_HOME}/.config/gh" \
        -v /workspace:/workspace \
        -v /var/log/blitzlog:/var/log/blitzlog \
        "${AGENT_IMAGE_REPO}:${AGENT_IMAGE_TAG}"
}

if block_metadata_from_container; then
    run_agent_container || CONTAINER_EXIT=$?
else
    log "ERROR: refusing to start the agent container — without the metadata block it could assume the ECS instance role and read OOS parameters it must not see (issue #175)"
    CONTAINER_EXIT=1
fi
log "Container exited with code $CONTAINER_EXIT"

# Decode known LLM-provider API errors into actionable log lines.
if [ -f /var/log/blitzlog/opencode.log ] && grep -qE "insufficient_balance|insufficient balance|\(1008\)" /var/log/blitzlog/opencode.log; then
    log "ACTIONABLE: LLM provider returned insufficient balance / HTTP 1008."
    log "ACTIONABLE: The token-plan account for $OPENCODE_MODEL has zero credits."
    log "ACTIONABLE: Top up at the provider console before retrying."
fi
if [ -f /var/log/blitzlog/opencode.log ] && grep -qE "Unauthorized|invalid_api_key|\(401\)" /var/log/blitzlog/opencode.log; then
    log "ACTIONABLE: LLM provider rejected the API key (HTTP 401)."
    log "ACTIONABLE: Rotate blitzlog/$BLITZLOG_ENV/opencode/api-key in the OOS Parameter Store and re-run terraform apply."
fi
if [ -f /var/log/blitzlog/opencode.log ] && grep -qE "rate.?limit|quota.?exceeded|too.?many.?requests|\(429\)" /var/log/blitzlog/opencode.log; then
    log "ACTIONABLE: LLM provider returned a rate-limit error (HTTP 429)."
    log "ACTIONABLE: Wait for the quota window to reset, then re-trigger."
fi

# Everything else — killing the background helpers, uploading the logs
# and the session artifacts, releasing the bot-pool lock, tearing down
# the OOS token, releasing the instance — is the `cleanup` function the
# EXIT trap runs (issue #222). Exiting here is what triggers it, so a
# failed run and a successful one leave the same state behind.
exit "$CONTAINER_EXIT"
