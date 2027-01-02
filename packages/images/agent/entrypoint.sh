#!/bin/sh
# /usr/local/bin/entrypoint.sh — runs inside the blitzlog-agent container.
#
# Single bash entrypoint that branches on $MODE:
#   autonomous: git clone target repo, install project toolchain via mise,
#               exec opencode run --agent build.
#   assisted:   start whisper-stt-shim + opencode service + telegram-bot, idle
#               until SIGTERM.
#
# The container has NO AWS credentials. The host user-data reads SSM and
# passes every secret / config as an env var or mounted file. The
# /opt/whisper-stt/models/ directory is mounted read-only from the host.
#
# opencode CLI handles SIGTERM gracefully on its own (commits pending work,
# closes session). The container's only responsibility is to forward
# signals and exit cleanly.
set -eu
# pipefail makes a pipeline's exit code reflect the first failing command,
# so the opencode exit code propagates through the tee below instead of
# tee always exiting 0.
set -o pipefail

# We do NOT globally redirect stdout/stderr — `docker logs` and the
# foreground terminal must see the entrypoint's progress. The watchdog's
# pickup file (/var/log/blitzlog/opencode.log) is written by log()
# below, which dual-writes to stderr and that file. Service processes
# (whisper-stt-shim, opencode service, telegram-bot) have their own
# per-file redirects and are unaffected.
mkdir -p /var/log/blitzlog

# Pre-create .idle as a "container is alive" marker visible from the
# host. We do NOT pre-create .shutdown — that's only created when the
# agent's shutdown tool runs assisted-shutdown.sh (as its LAST step,
# after exporting the session). The host's watchdog/watcher script
# detects .shutdown by polling for its existence.
mkdir -p /workspace/.blitzlog
touch /workspace/.idle

log() {
    local msg
    msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
    printf '%s\n' "$msg" >&2
    printf '%s\n' "$msg" >> /var/log/blitzlog/opencode.log
}

MODE="${MODE:-autonomous}"

# --- Project-side bootstrap: mise ---
#
# The mise bootstrap has two failure modes that only show up at runtime:
#
#   1. Docker's `--tmpfs` mounts a tmpfs with `noexec` unless the
#      option string says otherwise, and mise's toolchain lives on the
#      HOME tmpfs. With `noexec` in place the first `mise` call dies
#      with
#
#        /usr/local/bin/entrypoint.sh: 653: mise: Permission denied
#
#      (dash exits 126) — the container died before the agent started.
#      The tmpfs mounts now carry `exec` (see
#      packages/images/agent/container-hardening.env).
#
#   2. mise's own install script only makes the binary executable when
#      it runs as root:
#
#        if [ "$(id -u)" = "0" ]; then chown 0:0 mise/bin/mise; chmod 755 mise/bin/mise; fi
#
# install-mise.sh does the chmod itself and then verifies that the
# binary actually runs, so a broken mise fails with a diagnosable
# message instead of an exec error three lines later.
MISE_BIN=""

install_mise() {
    mise_path="$(/usr/local/bin/install-mise.sh)" || {
        log "ERROR: mise is not usable — the project toolchain cannot be installed (see the container log for the reason)."
        exit 1
    }
    MISE_BIN="$mise_path"
    export PATH="$(dirname "$MISE_BIN"):$PATH"
}

# --- Where the project's toolchain and the package caches live ------
#
# NOT under $HOME.
#
# $HOME is a tmpfs (see packages/images/agent/container-hardening.env),
# and Docker sizes an unsized tmpfs at HALF THE INSTANCE'S RAM — 2 GiB
# on a 4 GiB agent instance. The toolchain is not agent state: the rust
# toolchain alone is ~1.3 GB, the npm cache ~200 MB, and the cargo
# registry grows with every build. On the first Alicloud run all three
# filled the tmpfs and the Telegram bot's npm install died with
#
#   TAR_ENTRY_ERROR ENOSPC: no space left on device
#
# — the bot never started, the agent idled forever, and nothing in the
# log said why. The tmpfs is for the agent's STATE (its config, its
# session, its caches); the toolchain and the package caches are
# bootstrap artifacts and belong on the container's writable layer
# (the host's disk), which is where they land now.
#
# The agent's HOME therefore stays small, and the toolchain survives
# neither the container nor the instance — which is the point: it is
# rebuilt for every run, on the disk, not in RAM.
TOOLCHAIN_DIR="${BLITZLOG_TOOLCHAIN_DIR:-/blitzlog-toolchain}"

setup_toolchain_paths() {
    mkdir -p \
        "$TOOLCHAIN_DIR/mise" \
        "$TOOLCHAIN_DIR/rustup" \
        "$TOOLCHAIN_DIR/cargo" \
        "$TOOLCHAIN_DIR/npm-cache"
    export MISE_DATA_DIR="$TOOLCHAIN_DIR/mise"
    export RUSTUP_HOME="$TOOLCHAIN_DIR/rustup"
    export CARGO_HOME="$TOOLCHAIN_DIR/cargo"
    export npm_config_cache="$TOOLCHAIN_DIR/npm-cache"
    log "Toolchain and package caches live on disk under $TOOLCHAIN_DIR (not the HOME tmpfs)"
}

shutdown() {
    log "Caught signal; graceful shutdown"
    if [ -n "${SHIM_PID:-}" ]; then
        kill "$SHIM_PID" 2>/dev/null || true
    fi
    if [ -n "${BOT_PID:-}" ]; then
        kill "$BOT_PID" 2>/dev/null || true
    fi
    # The opencode service is a background daemon we did not fork, so
    # there is no PID of ours to signal. `service stop` asks it to
    # shut down and removes its registration file.
    opencode service stop >/dev/null 2>&1 || true
    exit 0
}
trap shutdown TERM INT

# --- The OpenCode service (OpenCode 2) ---
#
# OpenCode 2 is client-server: the sessions, the config, the plugins
# and the tool executions live in a background service, and every
# client (the `opencode` CLI, the telegram bot, the plugins' own CLI
# calls) attaches to it. `opencode service start` is that service, and
# it replaces the foreground `opencode serve` the entrypoint used to
# run.
#
# The port is the SERVICE's choice, not ours: the service registers
# itself with the URL it bound to, and we read that URL back. Nothing
# outside the container can reach it — no port is published — so the URL
# is an internal detail, and the codebase has no reason to carry a
# port number.
OPENCODE_SERVICE_REGISTRATION="$HOME/.local/state/opencode/service.json"
SERVICE_URL=""

# The service's own URL, or nothing when it is not running.
opencode_service_url() {
    if [ -f "$OPENCODE_SERVICE_REGISTRATION" ]; then
        url=$(jq -r '.url // empty' "$OPENCODE_SERVICE_REGISTRATION" 2>/dev/null || echo "")
        if [ -n "$url" ]; then
            printf '%s' "$url"
            return 0
        fi
    fi
    # `service status` prints the URL when the service is up and the
    # literal "stopped" when it is not.
    url=$(opencode service status 2>/dev/null | head -1)
    case "$url" in
        http://*|https://*) printf '%s' "$url"; return 0 ;;
    esac
    return 1
}

# Are the blitzlog plugins loaded?
#
# The server boots a location's services LAZILY: the first query for
# that location triggers the boot and answers before the plugins have
# registered, so this returns false on the first call and true on the
# next one. The plugin list is the server's own view of what it
# loaded — the only trustworthy signal, because a plugin that fails to
# load is SILENT.
#
# The expected ids are the plugins' own ids. An empty set would make
# this pass vacuously, so the comparison is against a fixed list.
opencode_plugins_loaded() {
    curl -fs --max-time 5 --connect-timeout 2 \
        -u "opencode:${OPENCODE_SERVER_PASSWORD}" \
        "$SERVICE_URL/api/plugin" 2>/dev/null \
    | python3 -c "
import json
import sys

EXPECTED = {
    'blitzlog.idle-watchdog',
    'blitzlog.periodic-autosave',
    'blitzlog.session-archive',
    'blitzlog.spot-watchdog',
    'blitzlog.shutdown',
}
try:
    plugins = json.load(sys.stdin).get('data', [])
except Exception:
    sys.exit(1)
active = {
    p.get('id')
    for p in plugins
    if (p.get('state') or {}).get('status') == 'active'
}
missing = EXPECTED - active
if missing:
    print('missing: ' + ', '.join(sorted(missing)), file=sys.stderr)
    sys.exit(1)
"
}

# Start the service and wait until it answers AND the plugins are up.
#
# The password goes through `service set`, because that is the only
# knob the managed service reads — OPENCODE_SERVER_PASSWORD configures
# a foreground `opencode serve`, not the service. Every `service set`
# STOPS a running service, so all of them have to happen before the
# start.
#
# The username is always "opencode" in V2; OPENCODE_SERVER_USERNAME is
# gone.
start_opencode_service() {
    opencode service set hostname 127.0.0.1 >/dev/null 2>&1 || true
    opencode service set password "$OPENCODE_SERVER_PASSWORD" >/dev/null 2>&1 || true
    opencode service start >>/var/log/blitzlog/opencode-service.log 2>&1 || true

    i=0
    while [ "$i" -lt 30 ]; do
        if SERVICE_URL="$(opencode_service_url)"; then
            # --max-time 3 caps each request at 3s; --connect-timeout 2
            # bounds the TCP handshake. Without these, a service that is
            # up (port listening) but slow traps curl forever — the
            # shell blocks in waitpid, the loop never increments i, and
            # the agent never starts. The whole loop is then hard-bounded
            # at 30 × (3 + 2) ≈ 150 s worst case instead of "forever."
            if curl -fs --max-time 3 --connect-timeout 2 \
                   -u "opencode:${OPENCODE_SERVER_PASSWORD}" \
                   -o /dev/null \
                   "$SERVICE_URL/api/info" 2>/dev/null; then
                log "opencode service is up at $SERVICE_URL (after ${i}s)"
                break
            fi
        fi
        i=$((i + 1))
        sleep 2
    done

    if [ -z "$SERVICE_URL" ]; then
        log "FATAL: the opencode service did not start"
        return 1
    fi

    # The plugins gate the run. Without them the agent has no idle
    # heartbeat (so the host's idle deadline fires under a working
    # agent), no autosave, no session archive and no shutdown tool —
    # and it would look perfectly healthy while it did all of that.
    i=0
    while [ "$i" -lt 15 ]; do
        if opencode_plugins_loaded; then
            log "opencode plugins loaded (after ${i}s)"
            return 0
        fi
        i=$((i + 1))
        sleep 2
    done

    log "FATAL: the blitzlog opencode plugins did not load — the agent would run without its idle heartbeat, autosave, session archive and shutdown tool."
    return 1
}

# The service's password. The host generates one and passes it in (the
# watchdog writes it to /etc/blitzlog.env); the local path generates one
# here. The same value authenticates every client in the container.
OPENCODE_SERVER_PASSWORD="${OPENCODE_SERVER_PASSWORD:-$(openssl rand -hex 16)}"
export OPENCODE_SERVER_PASSWORD

# --- 1. Configure git credentials ---
#
# Issue #164: the credential files are owned by the HOST and mounted
# READ-ONLY into the container; the host's token-refresh poll loop
# (issue #145) rewrites them there. The container must not be able to
# tamper with the host's copy, so in the production path we only
# POINT git and gh at the mounted files — we never write them.
#
# The local/dev path has no host-side credential mount: there the
# token arrives via $GITHUB_TOKEN and the entrypoint materialises the
# two files itself, inside its own writable HOME.
GIT_CRED_FILE="$HOME/.git-credentials.d/github"
GH_HOSTS_FILE="$HOME/.config/gh/hosts.yml"

# gh reads its config from $GH_CONFIG_DIR (default $HOME/.config/gh).
# Set it explicitly so the read-only host mount is found even if HOME
# is overridden by the caller.
export GH_CONFIG_DIR="$HOME/.config/gh"

if [ -n "${GITHUB_TOKEN:-}" ]; then
    # Capture into a local var so we can unset the env var before
    # piping the token to `gh auth login --with-token`. gh refuses
    # --with-token while GITHUB_TOKEN is set in env. After this block,
    # git uses the credential helper (not env) and gh uses its own
    # stored credentials (not env), so leaving the env vars unset is
    # safe — no code downstream reads GITHUB_TOKEN from env.
    local_token="$GITHUB_TOKEN"
    # Only materialise the credentials if the target is NOT already a
    # read-only host mount. A read-only bind mount fails the `-w` test;
    # a path that does not exist yet is ours to create.
    if [ ! -d "$HOME/.git-credentials.d" ] || [ -w "$HOME/.git-credentials.d" ]; then
        mkdir -p "$HOME/.git-credentials.d"
        printf 'https://x-access-token:%s@github.com\n' "$local_token" \
            > "$GIT_CRED_FILE"
        chmod 600 "$GIT_CRED_FILE"
    fi
    # Authenticate gh CLI for `gh issue view` etc. gh does not support
    # unauthenticated access for any repo (public or private), so
    # without this it exits non-zero and aborts the entrypoint under
    # `set -e`. We unset GITHUB_TOKEN and GH_TOKEN first because gh
    # refuses --with-token while either is set in env. Token is piped
    # via stdin to keep it out of argv. We don't restore the env vars —
    # git uses the credential helper, gh reads from its stored
    # credentials.
    #
    # If the host already mounted a hosts.yml, gh is authenticated by
    # it and we must NOT try to write to the read-only mount.
    if [ ! -f "$GH_HOSTS_FILE" ]; then
        unset GITHUB_TOKEN GH_TOKEN
        printf '%s\n' "$local_token" | gh auth login --with-token --hostname github.com >/dev/null
    fi
fi

# Point git at the credential file. In production the file is the
# host's read-only mount; in the dev path it is the file we just wrote.
#
# We deliberately do NOT use `git credential-store` here. That helper is
# not read-only in practice: after a successful authentication git
# calls the helper's `store` operation, and credential-store REWRITES
# the file under a lock. On the host's read-only mount that fails with
#
#   fatal: unable to get credential storage lock in 1000 ms: Read-only file system
#
# git ignores a helper's exit status, so the clone still succeeds — but
# every run logs a spurious "fatal:" that reads like a failed clone.
#
# The container ships a get-only helper instead
# (/usr/local/bin/blitzlog-credential-helper): it reads the host's file
# on every call — the host's token-refresh poll loop replaces that file
# (with a rename, so a read never lands on a half-written token), so
# the token is always current — and never writes it.
if [ -f "$GIT_CRED_FILE" ]; then
    git config --global credential.helper \
        '!/usr/local/bin/blitzlog-credential-helper'
fi
if [ -n "${GIT_AUTHOR_NAME:-}" ]; then
    git config --global user.name "${GIT_AUTHOR_NAME}"
    git config --global user.email "${GIT_AUTHOR_EMAIL:-}"
fi

# --- 2. Install the baked opencode plugins/tools/lib into the HOME ---
# Issue #164: the plugins (idle_watchdog, periodic_autosave,
# session_archive, spot_watchdog), the tools (shutdown) and the shared
# lib are baked into /opt/blitzlog/opencode by the Dockerfile — NOT
# under $HOME, because the container's HOME is a tmpfs and would
# shadow them. install-opencode-plugins.sh copies them into
# $HOME/.config/opencode now, before opencode starts, so they are
# present from the first startup exactly as before (no network, no
# runtime npm install). The image's smoke test calls the same script,
# so the two can never disagree about what "installed" means.
/usr/local/bin/install-opencode-plugins.sh

# --- 3. Derive model + provider config; write opencode.jsonc/json ---
# OPENCODE_MODEL is the slash-form "provider/model_id" string (e.g.
# "minimax-coding-plan/MiniMax-M3.1-Flash"). opencode parses this format
# directly. The provider prefix is extracted locally so we can register
# the API key for it. Local shell variables are used (no export) to
# avoid conflicts with opencode's environment.
#
# Local LLM support: when LOCAL_LLM_ENDPOINT is set, we emit a
# providers.local block (baseURL = the endpoint, model registered under
# providers.local.models) and skip the cloud provider entirely — mirrors
# the lambda's _write_opencode_config_script local_provider branch in
# lambda/scripts/_common.py:255-335. OPENCODE_API_KEY is intentionally
# not exported when a local LLM is configured so opencode has no cloud
# credentials to leak.
#
# We write BOTH opencode.jsonc AND opencode.json. opencode's loader
# checks opencode.jsonc first when picking its primary config path, and
# loads .jsonc LAST in its merge order — so .jsonc wins if both exist.
# Writing both is defensive: if opencode ever changes its preference,
# our config is still picked up.
opencode_model="${OPENCODE_MODEL:-}"
opencode_api_key="${OPENCODE_API_KEY:-}"
# Issue #165: the resolved base URL of a BYO / self-hosted endpoint.
# Empty for a built-in provider. When set, the provider is CUSTOM
# one, so opencode needs an explicit `models` map (see
# write_cloud_config below).
opencode_base_url="${OPENCODE_BASE_URL:-}"
opencode_provider=""
opencode_model_id=""
opencode_max_steps="${OPENCODE_AGENT_MAX_STEPS:-500}"
if [ -n "$opencode_model" ] && [ "${opencode_model#*/}" != "$opencode_model" ]; then
    opencode_provider="${opencode_model%%/*}"
    opencode_model_id="${opencode_model#*/}"
fi

# Local LLM env (mirrors _local_llm_env_block in lambda/scripts/_common.py:42-65).
# When LOCAL_LLM_ENDPOINT is set, the opencode config below emits a
# providers.local block and skips the cloud provider.
local_llm_endpoint="${LOCAL_LLM_ENDPOINT:-}"
local_llm_model="${LOCAL_LLM_MODEL:-}"
local_llm_api_key="${LOCAL_LLM_API_KEY:-}"
local_llm_fallback="${LOCAL_LLM_FALLBACK:-closed}"

# Permissions.
#
# OpenCode 2 replaced V1's `permission` map with one ordered array
# where the LAST matching rule wins. V2's built-in base policy already
# allows everything except `.env` reads, which ask — and blitzlog's
# agent runs unattended, where a rule that waits for an answer nobody
# can give is a lost run. So the array states the effective V1 posture
# explicitly instead of inheriting it.
#
# `question` is denied: it is a V2-only tool (V1 had no equivalent) and
# the container has no interactive form channel to answer it. Denying it
# keeps the V1 behaviour and turns "wait forever" into a crisp error.
#
# `external_directory` is ALLOWED for the container's scratch space
# (`/tmp/*`) and only there. It is the one permission whose absence
# cost a whole run: opencode asks before a tool touches a path outside
# the project, and an unattended run has nobody to answer — the CLI
# auto-rejects the call, the agent loses the path it was working on
# and stops (issue #241: a run that downloaded a signing certificate
# into /tmp, was auto-rejected, and exited 0 having changed nothing).
#
# The rule is deliberately narrow. The alternative — `--auto`, whose
# hidden aliases are `--yolo` and `--dangerously-skip-permissions` —
# approves every permission that is not explicitly denied, which is
# broader than this needs and hides the rules that are still missing.
# `/tmp` is the container's own tmpfs, so allowing it costs nothing:
# it holds no host state and dies with the container.
opencode_permissions='[
    { "action": "read", "resource": "*", "effect": "allow" },
    { "action": "glob", "resource": "*", "effect": "allow" },
    { "action": "grep", "resource": "*", "effect": "allow" },
    { "action": "edit", "resource": "*", "effect": "allow" },
    { "action": "shell", "resource": "*", "effect": "allow" },
    { "action": "webfetch", "resource": "*", "effect": "allow" },
    { "action": "websearch", "resource": "*", "effect": "allow" },
    { "action": "subagent", "resource": "*", "effect": "allow" },
    { "action": "external_directory", "resource": "/tmp/*", "effect": "allow" },
    { "action": "question", "resource": "*", "effect": "deny" }
  ]'

# Agent block for the build agent.
#
# The system field carries the agent's system prompt. Two parts:
#
#   1. The GitHub-auth facts. The credential in this container is a
#      GitHub App INSTALLATION token, not a user token. It has no user
#      identity, so `gh api /user` answers 403 "Resource not
#      accessible by integration" and `gh auth status` shows an empty
#      account — both are expected, and an agent that reads them as a
#      broken credential spends its run debugging a non-problem. (On
#      2026-10-27 an agent burned 40 minutes chasing exactly that,
#      and then misdiagnosed a genuinely broken git as "the app lost
#      its contents permission" and proposed re-granting permissions
#      the installation already had.) The same paragraph also tells the
#      agent what "remote: Repository not found" means on a
#      private repo — it is GitHub's way of saying "this token cannot
#      read this repo", NOT "the repo is gone" and NOT "the token
#      expired" (an expired token fails with 401 Bad credentials).
#
#   2. The shutdown-tool hint, assisted mode only (the bot needs to
#      know it can ask for shutdown). In autonomous mode the prompt is
#      omitted to keep the config minimal.
#
# Mirrors the lambda's _write_opencode_config_script in
# lambda/scripts/_common.py:455.
#
# The prompt text is interpolated into a double-quoted shell string
# below, so it must not contain " $ or a backtick.
github_auth_prompt='Your GitHub credential is a GitHub App installation token (ghs_...), scoped to the target repository only. It has no user identity, so the gh api /user endpoint returns HTTP 403 (Resource not accessible by integration) and gh auth status shows an empty account. Both are expected and do NOT mean the credential is broken. To check access, use gh api repos/OWNER/REPO for metadata and git ls-remote for contents. On a private repository, git reports remote: Repository not found when the token cannot read it; that is not the repository being deleted, and an expired token fails with 401 Bad credentials instead.'

if [ "${MODE:-autonomous}" = "assisted" ]; then
    agent_prompt=',
      "system": "'"$github_auth_prompt"' You have a shutdown tool available. Use it when the user asks to shut down or terminate the instance."'
else
    agent_prompt=',
      "system": "'"$github_auth_prompt"'"'
fi

mkdir -p "$HOME/.config/opencode"

# Render the CLOUD provider block into opencode.json.
#
# Two shapes:
#
#   * No base URL — a built-in provider. opencode resolves the model
#     id from its own catalogue, so only the API key is written.
#
#   * A base URL — a BYO / self-hosted endpoint (issue #165). The
#     provider is CUSTOM, and opencode has no catalogue of valid
#     model ids for a custom provider: without an explicit `models`
#     map it emits "Model not found: <provider>/<id>" even when the
#     endpoint is reachable and the model exists. The map key is the
#     model id (everything after the FIRST slash of the model
#     string), matching opencode's provider/model parsing.
#
# V2 splits a provider into the runtime package, the endpoint and the
# request settings: `npm` became `package`, `options` became
# `settings`, and `api` became `settings.baseURL`. A custom provider
# also needs the OpenAI-compatible runtime package, because opencode
# has no built-in catalogue entry for it.
#
# The API key written here is the RESOLVED credential for this run
# (the per-user key when the buyer supplied one, the org key
# otherwise) — the host fetched it from the resolved secret path.
write_cloud_config() {
    if [ -n "$opencode_base_url" ] && [ -n "$opencode_provider" ] && [ -n "$opencode_model_id" ]; then
        cat > "$HOME/.config/opencode/opencode.jsonc" <<OPENCODE_CFG
{
  "\$schema": "https://opencode.ai/config.json",
  "model": "${opencode_model}",
  "default_agent": "build",
  "compaction": {
    "auto": false
  },
  "agents": {
    "build": {
      "steps": ${opencode_max_steps}${agent_prompt}
    }
  },
  "permissions": ${opencode_permissions},
  "providers": {
    "${opencode_provider}": {
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "${opencode_base_url}",
        "apiKey": "${opencode_api_key}"
      },
      "models": {
        "${opencode_model_id}": {}
      }
    }
  }
}
OPENCODE_CFG
    else
        cat > "$HOME/.config/opencode/opencode.jsonc" <<OPENCODE_CFG
{
  "\$schema": "https://opencode.ai/config.json",
  "model": "${opencode_model}",
  "default_agent": "build",
  "compaction": {
    "auto": false
  },
  "agents": {
    "build": {
      "steps": ${opencode_max_steps}${agent_prompt}
    }
  },
  "permissions": ${opencode_permissions},
  "providers": {
    "${opencode_provider}": {
      "settings": {
        "apiKey": "${opencode_api_key}"
      }
    }
  }
}
OPENCODE_CFG
    fi
    cp "$HOME/.config/opencode/opencode.jsonc" "$HOME/.config/opencode/opencode.json"
}

if [ -n "${OPENCODE_CONFIG_JSON:-}" ]; then
    # Lambda pre-rendered the config (production path) — use verbatim
    printf '%s' "$OPENCODE_CONFIG_JSON" > "$HOME/.config/opencode/opencode.jsonc"
else
    # Fallback: render from env vars (local test path). Mirrors the
    # lambda's _write_opencode_config_script structure (default_agent,
    # compaction, agents.build.steps, providers).
    if [ -n "$local_llm_endpoint" ]; then
        # Local LLM path — emit providers.local, omit the cloud
        # provider entirely. The model id may contain a slash
        # (e.g. "qwen/qwen3.8-27b"); opencode's model parser uses
        # the FIRST slash as provider/model separator, so a model
        # like that parses as (provider=local, model=qwen/qwen3.8-27b)
        # and we must register it under the exact same key in
        # providers.models for opencode to find it. We shell-escape
        # the model id by wrapping in double quotes (the heredoc
        # already escapes the value).
        log "Configuring opencode for local LLM: $local_llm_endpoint (model=$local_llm_model)"
        if [ -n "$local_llm_api_key" ]; then
            cat > "$HOME/.config/opencode/opencode.jsonc" <<OPENCODE_CFG
{
  "\$schema": "https://opencode.ai/config.json",
  "model": "${local_llm_model}",
  "default_agent": "build",
  "compaction": {
    "auto": false
  },
  "agents": {
    "build": {
      "steps": ${opencode_max_steps}${agent_prompt}
    }
  },
  "permissions": ${opencode_permissions},
  "providers": {
    "local": {
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "${local_llm_endpoint}",
        "apiKey": "${local_llm_api_key}"
      },
      "models": {
        "${local_llm_model}": {}
      }
    }
  }
}
OPENCODE_CFG
        else
            cat > "$HOME/.config/opencode/opencode.jsonc" <<OPENCODE_CFG
{
  "\$schema": "https://opencode.ai/config.json",
  "model": "${local_llm_model}",
  "default_agent": "build",
  "compaction": {
    "auto": false
  },
  "agents": {
    "build": {
      "steps": ${opencode_max_steps}${agent_prompt}
    }
  },
  "permissions": ${opencode_permissions},
  "providers": {
    "local": {
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "${local_llm_endpoint}"
      },
      "models": {
        "${local_llm_model}": {}
      }
    }
  }
}
OPENCODE_CFG
        fi
        cp "$HOME/.config/opencode/opencode.jsonc" "$HOME/.config/opencode/opencode.json"
    elif [ -n "$opencode_provider" ] && [ -n "$opencode_api_key" ]; then
        write_cloud_config
    elif [ -n "$opencode_model" ]; then
        cat > "$HOME/.config/opencode/opencode.jsonc" <<OPENCODE_CFG
{
  "\$schema": "https://opencode.ai/config.json",
  "model": "${opencode_model}",
  "default_agent": "build",
  "compaction": {
    "auto": false
  },
  "agents": {
    "build": {
      "steps": ${opencode_max_steps}${agent_prompt}
    }
  },
  "permissions": ${opencode_permissions}
}
OPENCODE_CFG
        cp "$HOME/.config/opencode/opencode.jsonc" "$HOME/.config/opencode/opencode.json"
    fi
    # Mirrors the local-LLM "Configuring opencode for local LLM: ..."
    # log on line 167 so the cloud-success path has the same operator
    # diagnostic. Lands in /var/log/blitzlog/opencode.log (bind-mounted
    # to the host) so future "is the config there?" questions have a
    # definitive answer in the logs.
    #
    # `printf '%.8s'` is POSIX — ${var:0:8} is bash-only and fails
    # with "bad substitution" under /bin/sh on the python:3.12-slim
    # runtime image (where /bin/sh -> dash). See PR #89.
    api_key_prefix=$(printf '%.8s' "${OPENCODE_API_KEY:-}")
    log "Wrote $HOME/.config/opencode/opencode.json: model=$opencode_model, provider=$opencode_provider, api_key_prefix=${api_key_prefix}..."
fi

# --- 3.5 (optional): join Tailscale Tailnet if TAILSCALE_AUTH_KEY is set ---
# Lets the container reach endpoints on a private Tailnet (e.g., a
# local LLM at 100.x.y.z). The tailscale binary is in the image
# unconditionally (see Dockerfile); the connection is opt-in via env.
#
# Issue #164: this is the ONLY Tailnet enrolment path in the project.
# The Lambda bootstrap used to install and join Tailscale on the EC2
# host (the old `_install_tailscale_script`); that is gone, so the
# container is where the join happens. The run therefore has to carry
# the capability exemption (NET_ADMIN + NET_RAW) and the /dev/net/tun
# device — see packages/images/agent/container-hardening.env for the
# canonical flag list. Before #164 the capabilities were passed
# WITHOUT the device, so the join could never establish a tunnel: it
# logged "WARNING: tailscale up failed" and the local-LLM preflight
# fell back to cloud.
if [ -n "${TAILSCALE_AUTH_KEY:-}" ]; then
    log "TAILSCALE_AUTH_KEY set; starting tailscaled and joining Tailnet..."
    # Issue #164: tailscaled's state file and control socket live under
    # /tmp, which is a tmpfs — so the daemon's state never lands in the
    # container's writable layer. Both the daemon and the `tailscale`
    # CLI are pointed at the same socket.
    TAILSCALE_DIR="/tmp/tailscale"
    TAILSCALE_SOCKET="$TAILSCALE_DIR/tailscaled.sock"
    mkdir -p "$TAILSCALE_DIR"
    chmod 700 "$TAILSCALE_DIR"
    tailscaled --state="$TAILSCALE_DIR/tailscaled.state" \
        --socket="$TAILSCALE_SOCKET" >>/var/log/blitzlog/tailscaled.log 2>&1 &
    TAILSCALED_PID=$!
    # tailscale up is what authenticates and flips the daemon from
    # NeedsLogin to Running. Call it FIRST, then wait for the state to
    # settle. (Earlier we had this inverted and the loop timed out
    # before we ever called tailscale up — the daemon stayed at
    # NeedsLogin and never authenticated.)
    TSC_HOSTNAME="blitzlog-agent-${ISSUE_NUMBER:-local}-$(date +%s)"
    if tailscale --socket="$TAILSCALE_SOCKET" up --authkey="$TAILSCALE_AUTH_KEY" \
            --hostname="$TSC_HOSTNAME" \
            --accept-routes=false >>/var/log/blitzlog/tailscaled.log 2>&1; then
        for i in $(seq 1 30); do
            STATE=$(tailscale --socket="$TAILSCALE_SOCKET" status --json 2>/dev/null \
                | python3 -c "import sys,json; print(json.load(sys.stdin).get('BackendState',''))" 2>/dev/null || echo "")
            if [ "$STATE" = "Running" ]; then break; fi
            sleep 2
        done
        TAILSCALE_IP=$(tailscale --socket="$TAILSCALE_SOCKET" ip -4 2>/dev/null | head -1 || echo "")
        log "Tailscale connected: hostname=$TSC_HOSTNAME, ip=$TAILSCALE_IP"
    else
        log "WARNING: tailscale up failed; local-LLM preflight will likely fail if endpoint is on the Tailnet"
    fi
fi

# --- 3.6 (optional): local LLM preflight ---
# If LOCAL_LLM_ENDPOINT is set, probe the endpoint before launching
# opencode. Mirrors the lambda's _preflight_local_llm_script in
# lambda/scripts/_common.py:340-475. Behavior differs by mode:
#   autonomous: 10x retry @ 30s; exit 1 on failure (no Telegram, no
#              fallback — the run is unrecoverable).
#   assisted:   5x retry @ 30s; send Telegram prompt with retry/cloud/
#              abort options. If LOCAL_LLM_FALLBACK=cloud and a cloud
#              key is set, the cloud option rewrites opencode.json to
#              use the cloud provider.
preflight_local_llm() {
    local endpoint="${LOCAL_LLM_ENDPOINT}"
    local max_retries="${LOCAL_LLM_MAX_RETRIES:-10}"
    log "Preflight: probing local LLM at $endpoint (mode=${MODE})"

    local attempt
    for attempt in $(seq 1 "$max_retries"); do
        # Probe /health and /v1/models in turn. Auth header is only
        # added when LOCAL_LLM_API_KEY is non-empty (the array form
        # `local auth_args=(...)` is bash-only — POSIX sh doesn't allow
        # empty array assignments, so we duplicate the curl calls
        # below instead).
        if [ -n "${LOCAL_LLM_API_KEY:-}" ]; then
            if curl -sf -m 10 -H "Authorization: Bearer ${LOCAL_LLM_API_KEY}" "$endpoint/health" >/dev/null 2>&1 \
            || curl -sf -m 10 -H "Authorization: Bearer ${LOCAL_LLM_API_KEY}" "$endpoint/v1/models" >/dev/null 2>&1; then
                log "Local LLM reachable (attempt $attempt/$max_retries)"
                return 0
            fi
        else
            if curl -sf -m 10 "$endpoint/health" >/dev/null 2>&1 \
            || curl -sf -m 10 "$endpoint/v1/models" >/dev/null 2>&1; then
                log "Local LLM reachable (attempt $attempt/$max_retries)"
                return 0
            fi
        fi
        log "Local LLM probe failed (attempt $attempt/$max_retries), sleeping 30s..."
        sleep 30
    done

    log "ACTIONABLE: Local LLM unreachable after $max_retries attempts (~$((max_retries / 2)) min)"

    if [ "${MODE}" = "autonomous" ]; then
        log "ACTIONABLE: Autonomous mode aborting — local LLM unreachable."
        exit 1
    fi

    # Assisted: notify user via Telegram, optionally fall back to cloud.
    local bot_token="${TELEGRAM_BOT_TOKEN:-}"
    local user_id="${TELEGRAM_USER_ID:-}"
    if [ -z "$bot_token" ] || [ -z "$user_id" ]; then
        log "ACTIONABLE: Telegram credentials missing; aborting."
        exit 1
    fi

    local reply_markup
    local has_cloud_key="false"
    if [ -n "${OPENCODE_API_KEY:-}" ]; then has_cloud_key="true"; fi
    if [ "${LOCAL_LLM_FALLBACK:-closed}" = "cloud" ] && [ "$has_cloud_key" = "true" ]; then
        reply_markup='{"inline_keyboard":[[{"text":"Use cloud fallback","callback_data":"cloud"},{"text":"Retry","callback_data":"retry"},{"text":"Abort","callback_data":"abort"}]]}'
    else
        reply_markup='{"inline_keyboard":[[{"text":"Retry","callback_data":"retry"},{"text":"Abort","callback_data":"abort"}]]}'
    fi

    local text="Local LLM unreachable after $((max_retries / 2)) min. The agent cannot reach your local endpoint. Pick an action:"
    if ! curl -sf -X POST "https://api.telegram.org/bot${bot_token}/sendMessage" \
        -d "chat_id=${user_id}" \
        --data-urlencode "text=$text" \
        --data-urlencode "reply_markup=$reply_markup" >/dev/null; then
        log "ACTIONABLE: Failed to send Telegram prompt; aborting."
        exit 1
    fi

    log "Sent Telegram prompt; waiting up to 10 min for user reply..."
    local callback=""
    local waited=0
    while [ -z "$callback" ] && [ "$waited" -lt 600 ]; do
        callback=$(curl -sf "https://api.telegram.org/bot${bot_token}/getUpdates?offset=-1&timeout=30" 2>/dev/null \
            | python3 -c "import sys,json
data=json.load(sys.stdin).get('result', [])
for u in data:
    cb=u.get('callback_query',{})
    if cb.get('data') in ('cloud','retry','abort'): print(cb['data']); break" 2>/dev/null || echo "")
        if [ -z "$callback" ]; then
            waited=$((waited + 30))
        fi
    done

    case "$callback" in
        cloud)
            if [ "$has_cloud_key" = "true" ]; then
                log "User chose cloud fallback; switching inference to cloud"
                # Re-emit the cloud opencode.json (with the RESOLVED
                # credential, plus the baseURL + models map when the
                # run uses a BYO endpoint).
                #
                # Nothing has to be restarted: the preflight runs BEFORE
                # the service starts, so there is no server to bounce —
                # and OpenCode 2 reloads a changed config by itself
                # anyway. (V1 restarted a foreground server here, which
                # meant starting a SECOND one when the assisted branch
                # reached its own serve call.)
                write_cloud_config
                curl -s -X POST "https://api.telegram.org/bot${bot_token}/sendMessage" \
                    -d chat_id="${user_id}" \
                    -d text="Switched to cloud fallback (user request). Inference now going to ${opencode_model}." || true
                log "Cloud fallback active (config rewritten; the service starts with the cloud provider)"
            else
                log "User chose cloud but OPENCODE_API_KEY is unset; aborting"
                /usr/local/bin/assisted-shutdown.sh
                exit 1
            fi
            ;;
        retry)
            log "User chose retry; re-probing local LLM"
            return 1  # signal caller to retry
            ;;
        abort|*)
            log "User chose abort (or no response); shutting down"
            /usr/local/bin/assisted-shutdown.sh
            exit 1
            ;;
    esac
    return 0
}

if [ -n "${LOCAL_LLM_ENDPOINT:-}" ]; then
    # Retry the preflight + Telegram prompt loop indefinitely in assisted
    # mode (user can retry via Telegram); abort in autonomous on the
    # first failure.
    if [ "${MODE}" = "autonomous" ]; then
        preflight_local_llm || exit 1
    else
        # Assisted: retry on user "retry" callback
        until preflight_local_llm; do :; done
    fi
fi

# --- 4 + 5 (assisted mode only): verify whisper model + start shim ---
# The whisper-stt-shim is only used by the telegram bot for voice-message
# transcription. Autonomous mode runs opencode directly and never talks
# to the shim, so we skip both the model-mount check and the shim
# startup. The shim's binary and the bundled ggml models stay in the
# image (the Dockerfile always installs them) — they're just not run.
if [ "$MODE" = "assisted" ]; then
    MODEL_FILE="ggml-${STT_MODEL:-base.en}.bin"
    if [ ! -f "/opt/whisper-stt/models/$MODEL_FILE" ]; then
        log "ERROR: whisper model $MODEL_FILE not mounted from host"
        exit 1
    fi
    export WHISPER_MODEL="/opt/whisper-stt/models/$MODEL_FILE"
    export WHISPER_LANGUAGE="${STT_LANGUAGE:-en}"

    log "Starting whisper-stt-shim..."
    mkdir -p /var/log
    python3 /opt/whisper-stt/server.py >>/var/log/blitzlog/whisper-stt-shim.log 2>&1 &
    SHIM_PID=$!
    i=0
    while [ "$i" -lt 30 ]; do
        if wget -q -O - http://127.0.0.1:7878/healthz >/dev/null 2>&1 \
            || curl -fs http://127.0.0.1:7878/healthz >/dev/null 2>&1; then
            break
        fi
        i=$((i + 1))
        sleep 1
    done
    log "whisper-stt-shim ready (after ${i}s)"
fi

# The project's toolchain and the package caches go on the disk, not
# on the RAM-backed HOME tmpfs — see setup_toolchain_paths.
setup_toolchain_paths

if [ "$MODE" = "autonomous" ]; then
    # --- Autonomous: clone, install toolchain, run agent ---
    log "Autonomous mode: cloning ${REPO:-<unknown-repo>}"
    cd /workspace
    git clone "https://github.com/${REPO}.git" repo
    cd repo

    # The commit the agent starts from, and the time it started.
    #
    # Both answer the same question — "did the agent make anything?" —
    # from the repository rather than from the agent's own account of
    # what it did. The base commit is what the tree is compared
    # against; the epoch is what separates the commits the agent made
    # during the run from the ones it inherited. An agent that branches
    # off another base (issue #241 branched off `epic/install`) brings
    # that base's history with it, and those commits are older than
    # the run — they are not the agent's output.
    BASE_COMMIT=$(git rev-parse HEAD 2>/dev/null || echo "")
    CLONE_EPOCH=$(date +%s)
    log "Base commit: ${BASE_COMMIT:-unknown} (epoch ${CLONE_EPOCH})"

    # Project-side bootstrap (mirrors the current _install_toolchain_script)
    if [ -f mise.toml ] || [ -f .tool-versions ]; then
        install_mise
        "$MISE_BIN" trust 2>/dev/null || true
        "$MISE_BIN" install -y
        if "$MISE_BIN" tasks --name-only 2>/dev/null | grep -qx bootstrap; then
            "$MISE_BIN" run bootstrap
        fi
    fi

    # The service owns the session, the plugins and the tool executions;
    # `opencode run` attaches to it. Starting it here (rather than
    # letting the CLI start a private one) is what lets the plugins'
    # own `opencode session export` calls reach the same server that
    # holds the session.
    cd /workspace/repo
    log "Starting the opencode service"
    if ! start_opencode_service; then
        exit 1
    fi

    log "Launching opencode run --agent build"
    # Tee opencode's stdout+stderr to a host-visible log file
    # (/var/log/blitzlog/opencode-run.log → /tmp/blitzlog-logs/ on the
    # host) while still streaming live to the user's terminal. We run
    # opencode in a subshell that writes its exit code to a sentinel
    # file under /tmp, so we capture opencode's exit (not tee's) without
    # relying on bash-only ${PIPESTATUS[0]} — POSIX-clean under /bin/sh
    # on python:3.12-slim (where /bin/sh -> dash). The trailing `|| true`
    # suppresses `set -e`'s abort when opencode fails (pipefail makes
    # the pipeline's exit = opencode's); the sentinel is the source of
    # truth for opencode's exit. See PR #89.
    EXIT=0
    rm -f /tmp/blitzlog-opencode-exit
    (
        OPENCODE_NONINTERACTIVE=1 opencode run --agent build "${OPENCODE_PROMPT:-}"
        echo "$?" > /tmp/blitzlog-opencode-exit
    ) 2>&1 | tee /var/log/blitzlog/opencode-run.log || true
    EXIT=$(cat /tmp/blitzlog-opencode-exit 2>/dev/null || echo 0)
    rm -f /tmp/blitzlog-opencode-exit
    EXIT="${EXIT:-0}"
    log "opencode exited with $EXIT"

    # --- Final WIP save -------------------------------------------------
    # Work-loss prevention for autonomous runs: the watchdog terminates
    # the EC2 instance ~60 s after the container exits. If the agent
    # finished with uncommitted changes (or never committed at all),
    # those changes die with the instance unless we capture them here.
    #
    # Gate: only autosave when the working tree is dirty OR no PR exists
    # for the current branch. The `gh pr view` call is wrapped in `if`
    # so the script's `set -eu` doesn't trip on a missing-PR exit code
    # — when the gate can't be evaluated, we fail safe to "autosave".
    cd /workspace/repo 2>/dev/null || { log "WARN: /workspace/repo gone; skipping final autosave"; exit "$EXIT"; }
    CURRENT_BRANCH=$(git branch --show-current)
    WIP=$(git status --porcelain)
    HAS_PR=false
    if gh pr view "$CURRENT_BRANCH" >/dev/null 2>&1; then
        HAS_PR=true
    fi
    if [ -n "$WIP" ] || [ "$HAS_PR" = "false" ]; then
        ISSUE_TAG="${ISSUE_NUMBER:-unknown}"
        log "Final autosave to autosave/issue-${ISSUE_TAG} (wip=${WIP:+yes} pr=${HAS_PR})"
        git add -A
        git commit --no-verify -m "autosave: end-of-run WIP for issue #${ISSUE_TAG}" || true
        git branch -f "autosave/issue-${ISSUE_TAG}" HEAD
        git push --force --no-verify origin "autosave/issue-${ISSUE_TAG}" || \
            log "WARN: autosave push failed (WIP recovered via session_archive's working-tree.patch)"
    else
        log "PR open for ${CURRENT_BRANCH}; WIP fully captured, skipping final autosave"
    fi
    # --- End final WIP save ---------------------------------------------

    # --- Did the run deliver anything? --------------------------------
    #
    # Issue #250: `opencode run` exits 0 even when the agent did
    # nothing at all, and the host read that as a clean run — the
    # final autosave created a branch at the unchanged base commit
    # and the instance was terminated as if the work had been done.
    # Issue #241 is the proof: the agent was auto-rejected on a
    # permission prompt that nobody could answer, gave up, and the run
    # "succeeded" with no commit and no PR.
    #
    # So the run's OUTPUT is measured, not its exit code. A run that
    # produced no commit of the agent's own and opened no PR is a
    # FAILED run: the reason is named in the log, on the issue, and in
    # the exit code the host sees.
    #
    # The commits the agent made are the ones made DURING the run.
    # The autosave checkpoints (the periodic plugin's and the final
    # save's) commit what the agent left uncommitted, so they carry
    # the agent's work without being its output — counting them would
    # turn "the agent did nothing" into "the agent committed
    # something" and hide the very failure this measures.
    AGENT_COMMITS=0
    if [ -n "$BASE_COMMIT" ] && [ -n "$CLONE_EPOCH" ]; then
        AGENT_COMMITS=$(git log --since="@$CLONE_EPOCH" --all --format='%s' 2>/dev/null \
            | awk '!/^autosave: / { n++ } END { print n + 0 }') || AGENT_COMMITS=0
    fi

    # A PR is the deliverable (see AGENTS.md): the agent opens it from
    # the branch it worked on. Every local branch is checked, not just
    # the current one — an agent that worked on a branch and left it
    # behind still delivered.
    PR_FOUND=false
    for branch in $(git for-each-ref --format='%(refname:short)' refs/heads/ 2>/dev/null); do
        [ -n "$branch" ] || continue
        if gh pr view "$branch" >/dev/null 2>&1; then
            PR_FOUND=true
            break
        fi
    done

    if [ "$AGENT_COMMITS" -gt 0 ] && [ "$PR_FOUND" = "false" ]; then
        # The work exists but nothing was proposed for review. The
        # issue's bar for a FAILED run is "no commit AND no PR", so
        # this is a warning rather than a failure — but it is still
        # not a clean success, and the operator has to see it.
        log "WARN: the agent committed $AGENT_COMMITS commit(s) but opened no PR — the work is on autosave/issue-${ISSUE_TAG:-unknown}, not up for review"
    fi

    if [ "$AGENT_COMMITS" -eq 0 ] && [ "$PR_FOUND" = "false" ]; then
        # The reason, in the operator's words. The run log names the
        # tool calls that were refused: in an unattended run a refused
        # call is not something the agent can route around, it is the
        # end of its path (issue #241).
        REJECTED=$(grep -c "auto-rejecting" /var/log/blitzlog/opencode-run.log 2>/dev/null) || REJECTED=0
        REJECTED_DETAIL=$(grep -m 1 "permission requested:" /var/log/blitzlog/opencode-run.log 2>/dev/null \
            | sed 's/.*permission requested: //; s/; auto-rejecting.*//') || REJECTED_DETAIL=""
        REASON="the agent produced no commit and opened no PR"
        if [ "${REJECTED:-0}" -gt 0 ]; then
            REASON="$REASON; ${REJECTED} permission prompt(s) were auto-rejected because nobody is there to answer them"
            if [ -n "$REJECTED_DETAIL" ]; then
                REASON="$REASON ($REJECTED_DETAIL)"
            fi
        fi
        if [ -n "$WIP" ]; then
            REASON="$REASON; the agent's uncommitted work was preserved on autosave/issue-${ISSUE_TAG:-unknown}"
        fi
        log "FATAL: the autonomous run delivered nothing — $REASON"
        log "FATAL: the run log is /var/log/blitzlog/opencode-run.log; the agent's own summary is in the session archive"

        # The operator looks at the issue, not at the run log: say it
        # there. A comment that cannot be posted is logged and does not
        # mask the failure itself.
        if [ -n "${ISSUE_NUMBER:-}" ]; then
            COMMENT="The autonomous run for this issue **failed**: ${REASON}.

- branch: \`${CURRENT_BRANCH:-unknown}\`
- commits by the agent: ${AGENT_COMMITS}
- pull request: none
- opencode exit code: ${EXIT}
- run log: \`opencode-run.log\` in the run's S3 log prefix

Nothing was delivered, so there is no PR to review. If the agent left work behind it is preserved on \`autosave/issue-${ISSUE_TAG:-unknown}\`."
            gh issue comment "$ISSUE_NUMBER" --body "$COMMENT" >/dev/null 2>&1 \
                || log "WARN: could not comment on issue #${ISSUE_NUMBER} — the failure is in the log and in the exit code"
        fi

        # The host reads the exit code: 0 here means "the agent did
        # nothing", which is not a success.
        if [ "$EXIT" -eq 0 ]; then
            EXIT=1
        fi
    fi

    exit "$EXIT"
else
    # --- Assisted: long-running opencode service + telegram-bot ---
    log "Assisted mode: cloning ${REPO:-<unknown-repo>}"
    # Bot config dir holds settings.json (auto-select below) and .env
    # (bot startup below). Both write paths need the dir to exist.
    mkdir -p "$HOME/.config/opencode-telegram-bot"
    cd /workspace
    if [ ! -d repo/.git ]; then
        git clone "https://github.com/${REPO}.git" repo
    else
        log "Workspace already cloned; skipping"
        cd repo
        git fetch origin 2>/dev/null || true
    fi
    cd repo

    # Project-side bootstrap (mirrors autonomous mode and main's pre-docker
    # bootstrap). mise installs the toolchain pinned in mise.toml so
    # /workspace/repo can be developed with the same tooling locally.
    if [ -f mise.toml ] || [ -f .tool-versions ]; then
        install_mise
        "$MISE_BIN" trust 2>/dev/null || true
        "$MISE_BIN" install -y
        if "$MISE_BIN" tasks --name-only 2>/dev/null | grep -qx bootstrap; then
            "$MISE_BIN" run bootstrap
        fi
    fi

    # The service owns the session, the plugins and the tool executions;
    # the bot and the CLI attach to it. Run it from /workspace/repo so
    # the project it serves is the agent's repository (matches main's
    # pre-docker flow).
    cd /workspace/repo
    log "Assisted mode: starting the opencode service"
    if ! start_opencode_service; then
        exit 1
    fi

    # Model config for the bot is derived locally from OPENCODE_MODEL
    # earlier (see block 3). The bot receives OPENCODE_MODEL_ID and
    # OPENCODE_MODEL_PROVIDER via the `setsid env ...` line below —
    # we deliberately do NOT export them globally so opencode (running
    # in this same shell) does not pick them up.

    # Auto-select project (and session if resuming) in the bot's settings.
    # Matches main's pre-docker-refactor flow: the bootstrap queried the
    # server for a project whose root matches /workspace, and wrote
    # $HOME/.config/opencode-telegram-bot/settings.json so the bot
    # pre-selects the project when it starts (no /projects prompt
    # required from the user).
    log "Auto-selecting project and session in bot settings..."
    PROJECT_JSON=$(curl -sf -u "opencode:${OPENCODE_SERVER_PASSWORD}" "$SERVICE_URL/api/project" 2>/dev/null | python3 -c "
import sys, json
data = json.load(sys.stdin)
for p in data if isinstance(data, list) else [data]:
    # V2 calls the project root 'canonical'; V1 called it 'worktree'.
    root = p.get('canonical') or p.get('worktree') or ''
    if root.startswith('/workspace'):
        print(json.dumps({'id': p['id'], 'worktree': root, 'name': p.get('name') or root}))
        break
" 2>/dev/null || echo "")

    if [ -n "$PROJECT_JSON" ]; then
        if [ "${OPENCODE_RESUMED:-}" = "true" ] && [ -f /tmp/session-import.json ]; then
            # Resume requires an active session ID; the host bootstrap
            # downloaded the session JSON to /tmp before this container
            # started (this file is on the host's /tmp, NOT mounted — see
            # the follow-up to also mount /tmp or move the file).
            RESTORE_SESSION_ID=$(python3 -c "import json; print(json.load(open('/tmp/session-import.json')).get('id',''))" 2>/dev/null || echo "")
            if [ -n "$RESTORE_SESSION_ID" ]; then
                SESSION_TITLE=$(curl -sf -u "opencode:${OPENCODE_SERVER_PASSWORD}" "$SERVICE_URL/api/session/${RESTORE_SESSION_ID}" 2>/dev/null | python3 -c "
import sys, json
# V2 wraps the session in a 'data' envelope and reports its directory
# under 'location'.
d = json.load(sys.stdin).get('data', {})
print(json.dumps({'id': d.get('id',''), 'title': d.get('title',''), 'directory': (d.get('location') or {}).get('directory','')}))
" 2>/dev/null || echo "")
                if [ -n "$SESSION_TITLE" ]; then
                    cat > "$HOME/.config/opencode-telegram-bot/settings.json" <<SETTINGS_EOF
{"currentProject": $PROJECT_JSON, "currentSession": $SESSION_TITLE}
SETTINGS_EOF
                    log "Project and session pre-selected (resumed)"
                else
                    cat > "$HOME/.config/opencode-telegram-bot/settings.json" <<SETTINGS_EOF
{"currentProject": $PROJECT_JSON}
SETTINGS_EOF
                    log "Project pre-selected (new session); session resume unavailable"
                fi
            else
                cat > "$HOME/.config/opencode-telegram-bot/settings.json" <<SETTINGS_EOF
{"currentProject": $PROJECT_JSON}
SETTINGS_EOF
                log "Project pre-selected (new session); resume session ID missing"
            fi
        else
            cat > "$HOME/.config/opencode-telegram-bot/settings.json" <<SETTINGS_EOF
{"currentProject": $PROJECT_JSON}
SETTINGS_EOF
            log "Project pre-selected (new session)"
        fi
    else
        log "WARNING: Could not auto-select project, user will need /projects"
    fi

    # --- Telegram bot (setsid + uses the env vars set above) ---
    log "Starting telegram bot"

    # --- Write bot's persistent .env at the default location ---
    # The bot's getInstalledAppHome() returns ~/.config/opencode-telegram-bot
    # on Linux (no APPDATA / XDG_CONFIG_HOME override). Writing here lets
    # the bot find its config without OPENCODE_TELEGRAM_HOME. The bot's
    # startup validation reads this file directly via dotenv.parse(), so
    # we must seed it before launching — setsid env vars alone are NOT
    # enough to skip the setup wizard.
    bot_env_dir="$HOME/.config/opencode-telegram-bot"
    mkdir -p "$bot_env_dir"
    # When LOCAL_LLM_ENDPOINT is set, the bot should ask opencode for the
    # local provider/model — not whatever OPENCODE_MODEL says (which is
    # typically a cloud model). Override provider/model_id accordingly.
    if [ -n "${LOCAL_LLM_ENDPOINT:-}" ]; then
        bot_provider="local"
        bot_model_id="${LOCAL_LLM_MODEL:-}"
    else
        bot_provider="${opencode_provider:-}"
        bot_model_id="${opencode_model_id:-}"
    fi
    {
        printf 'TELEGRAM_BOT_TOKEN=%s\n' "${TELEGRAM_BOT_TOKEN:-}"
        printf 'TELEGRAM_ALLOWED_USER_ID=%s\n' "${TELEGRAM_USER_ID:-}"
        printf 'OPENCODE_API_URL=%s\n' "$SERVICE_URL"
        printf 'OPENCODE_SERVER_VERSION=v2\n'
        printf 'OPENCODE_SERVER_MODE=service\n'
        printf 'OPENCODE_SERVER_USERNAME=opencode\n'
        printf 'OPENCODE_SERVER_PASSWORD=%s\n' "${OPENCODE_SERVER_PASSWORD:-}"
        printf 'OPENCODE_MODEL_PROVIDER=%s\n' "${bot_provider}"
        printf 'OPENCODE_MODEL_ID=%s\n' "${bot_model_id}"
        printf 'STT_API_URL=http://127.0.0.1:7878/v1\n'
        printf 'STT_API_KEY=%s\n' "${STT_API_KEY:-local-dev-not-validated}"
        printf 'STT_MODEL=%s\n' "${STT_MODEL:-tiny.en}"
        printf 'STT_LANGUAGE=%s\n' "${STT_LANGUAGE:-en}"
        printf 'BOT_LOCALE=%s\n' "${BOT_LOCALE:-en}"
    } > "$bot_env_dir/.env"
    chmod 600 "$bot_env_dir/.env"
    log "Wrote bot config to $bot_env_dir/.env"

    # The Dockerfile installs @grinev/opencode-telegram-bot globally via
    # `npm install -g`, so the binary is already on PATH. The old pre-warm
    # called `npx ... status` to populate the npx cache, but `status` runs
    # an interactive / long-poll health check that never returns during
    # pre-launch (it reports "Service status: stopped" and then waits
    # indefinitely). Just verify the binary is on PATH instead — instant
    # and matches the actual contract.
    log "Checking for opencode-telegram-bot binary..."
    PRE_WARM_EXIT=0
    if ! command -v opencode-telegram >/dev/null 2>&1; then
        PRE_WARM_EXIT=1
        log "WARNING: opencode-telegram-bot binary not on PATH; bot start will likely fail"
    fi

    # Fetch the issue title for the Telegram notification body. gh is in
    # the container runtime image (added in commit c7bfcc4). The
    # OPENCODE_ISSUE_TITLE env override is provided for local testing
    # (when `gh` may be rate-limited or unauthenticated) and any other
    # deployment that already knows the title upstream.
    ISSUE_TITLE="${OPENCODE_ISSUE_TITLE:-}"
    if [ -z "$ISSUE_TITLE" ]; then
        if ISSUE_TITLE=$(gh issue view "$ISSUE_NUMBER" --repo "$REPO" --json title --jq .title 2>/dev/null); then
            :
        else
            log "WARNING: gh issue view failed (gh may need 'gh auth login' or GH_TOKEN); using 'unknown'"
            ISSUE_TITLE="unknown"
        fi
    fi

    # Build the resume-status suffix for the notification (matches main).
    RESUME_STATUS=""
    if [ "${OPENCODE_RESUMED:-}" = "true" ] && [ -n "${OPENCODE_RESUMED_TITLE:-}" ]; then
        RESUME_STATUS="\n\nResumed session: ${OPENCODE_RESUMED_TITLE}"
    fi

    # Send a proactive "agent ready" notification to the user's Telegram
    # chat. Matches the pre-docker-refactor behavior from main: the
    # bootstrap issued this curl right before starting the bot. Moving it
    # to the entrypoint keeps the behavior identical because the
    # container has the same env vars (TELEGRAM_BOT_TOKEN, TELEGRAM_USER_ID,
    # TELEGRAM_BOT_NAME, OPENCODE_RESUMED_*) the bootstrap used to have.
    log "Sending Telegram ready notification"
    if [ "${PRE_WARM_EXIT:-0}" -ne 0 ]; then
        curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d chat_id="${TELEGRAM_USER_ID}" \
            -d parse_mode="Markdown" \
            -d text="Assisted agent cannot be started [Bot: ${TELEGRAM_BOT_NAME}]

Repo: ${REPO}
[Issue #${ISSUE_NUMBER}: ${ISSUE_TITLE}](https://github.com/${REPO}/issues/${ISSUE_NUMBER})
Mode: Assisted (interactive via Telegram)${RESUME_STATUS}" \
            || true
    else
        curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d chat_id="${TELEGRAM_USER_ID}" \
            -d parse_mode="Markdown" \
            -d text="Assisted agent ready [Bot: ${TELEGRAM_BOT_NAME}]

Repo: ${REPO}
[Issue #${ISSUE_NUMBER}: ${ISSUE_TITLE}](https://github.com/${REPO}/issues/${ISSUE_NUMBER})
Mode: Assisted (interactive via Telegram)${RESUME_STATUS}

Connect to this bot to start working on the task." \
            || true
    fi

    # setsid gives the bot its own process group (independent of the
    # entrypoint shell's controlling terminal). The bot inherits the
    # parent shell's env (TELEGRAM_BOT_TOKEN, STT_*, etc. from
    # --env-file) and reads everything else from $bot_env_dir/.env.
    #
    # The IMAGE's binary, not `npx @latest`: the Dockerfile installs
    # the bot globally at a pinned version (OPENCODE_TELEGRAM_BOT_VERSION),
    # so running the image's binary is what that pin is FOR — and it
    # costs no download. The old `npx -y @grinev/opencode-telegram-bot@latest`
    # re-downloaded the package into the npx cache on every start:
    # slow, and a RAM hog (the npx cache lives under $HOME, i.e. the
    # HOME tmpfs). The npx path stays as the fallback for an image
    # whose global install is missing.
    if command -v opencode-telegram >/dev/null 2>&1; then
        log "Starting telegram bot (image binary: $(command -v opencode-telegram))"
        setsid opencode-telegram start >>/var/log/blitzlog/telegram-bot.log 2>&1 &
    else
        log "Starting telegram bot via npx (no image binary on PATH)"
        setsid npx -y @grinev/opencode-telegram-bot@latest start >>/var/log/blitzlog/telegram-bot.log 2>&1 &
    fi
    BOT_PID=$!

    # A dead bot is an idle agent: the run waits for a Telegram message
    # that nobody can send. The first Alicloud run failed exactly that
    # way — the bot's install died with ENOSPC, the entrypoint moved on,
    # and the log said "All services running". So watch the bot for a
    # moment and say so loudly if it is gone.
    i=0
    while [ "$i" -lt 15 ]; do
        if ! kill -0 "$BOT_PID" 2>/dev/null; then
            log "ERROR: the telegram bot exited immediately — the agent is idle and unreachable."
            log "ERROR: last lines of /var/log/blitzlog/telegram-bot.log:"
            tail -20 /var/log/blitzlog/telegram-bot.log 2>/dev/null | while IFS= read -r line; do
                log "  $line"
            done
            break
        fi
        i=$((i + 1))
        sleep 2
    done
    if [ "$i" -ge 15 ]; then
        log "Telegram bot alive after ${i}s"
    fi

    log "All services running; idle until SIGTERM"
    wait "$SHIM_PID" "$BOT_PID"
fi
