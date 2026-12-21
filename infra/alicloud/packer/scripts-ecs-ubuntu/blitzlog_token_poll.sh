#!/bin/bash
# infra/alicloud/packer/scripts-ecs-ubuntu/blitzlog_token_poll.sh
#
# Issue #201 — host-side token-refresh poll loop (Alicloud).
#
# GitHub App installation tokens are capped to 1 h regardless of the
# requested `expires_at` (issue #145's empirical confirmation), and
# the Alicloud host budgets are LONGER than that: the run-length cap
# is `BLITZLOG_MAX_RUN_SECONDS=7200` (2 h) and the idle cap is
# `BLITZLOG_IDLE_SECONDS=3600` (1 h). So a run that outlives the
# token dies at the worst moment — the `git push` at the end of the
# task answers `401 Bad credentials` and the work is only saved if
# the periodic autosave had already pushed a checkpoint.
#
# The Alicloud re-mint side lives in the Function Compute function
# (`lambda/refresh_sweep.py`): a timer trigger fires it every few
# minutes, it re-mints the installation token for every live run and
# overwrites the OOS Parameter Store entry
# (blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue>).
#
# This library is sourced by watchdog.sh. The poll loop:
#   * re-reads the OOS parameter every 5 min
#   * if the value differs from the last seen value, replaces the
#     bind-mounted credential files atomically (a rename, not an
#     in-place rewrite — see _bl_tokenpoll_commit) and announces the
#     swap only once BOTH files hold the new token
#   * logs the observed token's iat/exp, and says so LOUDLY when that
#     token is expired or about to expire — the symptom of a dead
#     refresh sweep (if the FC timer trigger stops firing, the value
#     in OOS simply stops changing, and the only symptom is this
#     loop's log line. Without it, a dead sweep and a healthy one
#     are indistinguishable in the instance log.)
#   * exits when the watchdog SIGTERMs it (the watchdog's container
#     loop is the only consumer; once the container exits the watchdog
#     kills the poll subshell and proceeds to upload logs + release
#     the instance)
#
# Exit semantics: the loop never exits on its own. SIGTERM is the only
# exit path. `trap 'exit 0' TERM` is the only signal handler.
#
# WHY A SEPARATE COPY AND NOT THE AWS LIBRARY. The AWS library reads
# SSM (`aws ssm get-parameter`); this one reads OOS
# (`aliyun oos GetSecretParameter`). The two CLIs differ in the flag
# names, in the JSON envelope and in the credential chain, so the read
# is the only part that could not be shared — the verification, the
# logging and the credential-file swap are deliberately identical to
# the AWS behaviour so an operator who knows one knows the other.

# Public API — called by watchdog.sh:
#   blitzlog_start_token_poll_loop <param_name> <region> <git_creds_path> <gh_hosts_yml_path> [poll_interval_seconds]
#
# The repository the token must be able to read is taken from the
# `BLITZLOG_TOKEN_REPO` env var ("<owner>/<repo>"). When it is unset
# the loop cannot verify a token and applies whatever OOS holds (the
# pre-verification behaviour) — see _bl_tokenpoll_token_usable.
#
# Sourcing: `source /usr/local/bin/blitzlog_token_poll.sh` from
# watchdog.sh. All other entry points are private.

# --- internals ---------------------------------------------------------

# _bl_tokenpoll_log <msg>
#   Forward to the caller's `log()` (defined in watchdog.sh). Falls
#   back to stderr if `log` is not defined (e.g. when this library is
#   exercised from a unit test).
#
#   NOTE: this writes to STDOUT (via the caller's `log()`, which tees
#   to the watchdog's log file and to stdout). That is deliberate — the
#   watchdog's log file is where an operator looks. It is also why no
#   caller may wrap a function that logs in a `$(...)` command
#   substitution: the captured stdout would swallow the log line into
#   the captured value. See _bl_tokenpoll_sync_token below.
_bl_tokenpoll_log() {
    if declare -F log >/dev/null 2>&1; then
        log "$1"
    else
        printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >&2
    fi
}

# _bl_tokenpoll_token_times <token>
#   Echo "<iat> <exp>" (epoch seconds) for a GitHub App installation
#   token, or "unknown unknown" if the token is not a decodable JWT.
#   Purely for observability — the token's `exp` is what says whether
#   the refresh sweep actually rotated it.
_bl_tokenpoll_token_times() {
    local token="${1:-}"
    if [ -z "$token" ]; then
        echo "unknown unknown"
        return 0
    fi
    printf '%s' "$token" | cut -d. -f2 2>/dev/null | tr '_-' '/+' \
        | base64 -d 2>/dev/null \
        | python3 -c 'import sys,json
try:
    d = json.load(sys.stdin)
    print(int(d.get("iat", 0)), int(d.get("exp", 0)))
except Exception:
    print("unknown unknown")' 2>/dev/null || echo "unknown unknown"
}

# _bl_tokenpoll_read_oos <param_name> <region>
#   Read a Secret parameter from the Aliyun OOS Parameter Store.
#   Echoes the value on stdout, empty string on any error (so the
#   loop doesn't trip `set -e` on a transient OOS hiccup). The
#   function writes the value with `CreateSecretParameter`, so it is
#   an encrypted parameter and `--WithDecryption true` is required.
#
#   The parameter name carries NO leading slash: the Lambda hands the
#   watchdog the SSM-style path (/blitzlog/<env>/ephemeral/...) and
#   OOS names its parameters blitzlog/<env>/... — the same mapping
#   the Alicloud provider's `_oos_name()` does.
_bl_tokenpoll_read_oos() {
    local param_name="$1" region="$2"
    aliyun oos GetSecretParameter \
        --Name "$param_name" \
        --WithDecryption true \
        --region "$region" 2>/dev/null \
        | python3 -c "import sys,json; print(json.load(sys.stdin)['Parameter']['Value'])" 2>/dev/null || echo ""
}

# _bl_tokenpoll_token_usable <token> <repo>
#   Can this installation token actually read <repo> with git?
#
#   WHY THIS EXISTS. GitHub occasionally issues an installation token
#   whose per-repository grant has not fully materialised: the token
#   authenticates fine and can read repo metadata and pull requests,
#   but the `contents` grant is missing. Against a PRIVATE repository
#   git-over-HTTPS then answers 404 "Repository not found" — GitHub's
#   way of saying "you cannot read this repo" — which reads exactly
#   like the repository had been deleted, and sent an agent chasing
#   the wrong cause for 40 minutes on 2026-10-27. The same token
#   started working ~20 min later with byte-identical credentials on
#   disk, so the gap was GitHub-side, not ours.
#
#   The probe hits the exact endpoint and uses the exact credential
#   shape that `git` itself uses for a fetch:
#
#     GET https://github.com/<owner>/<repo>.git/info/refs?service=git-upload-pack
#     Authorization: Basic base64("x-access-token:<token>")
#
#   A 200 means git can read the repo. Anything else (404 = no access,
#   401 = bad credentials, 000 = network failure) means "not usable
#   yet".
#
#   Echoes the HTTP status on stdout so the caller can log it.
#   Returns 0 when usable, 1 when not.
_bl_tokenpoll_token_usable() {
    local token="${1:-}" repo="${2:-}"
    if [ -z "$token" ] || [ -z "$repo" ]; then
        echo "000"
        return 1
    fi
    local code
    code=$(curl -s --max-time 15 -o /dev/null -w '%{http_code}' \
        -u "x-access-token:${token}" \
        "https://github.com/${repo}.git/info/refs?service=git-upload-pack" \
        2>/dev/null) || code="000"
    echo "${code:-000}"
    [ "$code" = "200" ]
}

# _bl_tokenpoll_git_creds_content <token>
#   The exact content of the git-credential-store file. Single-sourced
#   so the format the container's credential helper parses cannot drift
#   between the writers.
_bl_tokenpoll_git_creds_content() {
    printf 'https://x-access-token:%s@github.com\n' "$1"
}

# _bl_tokenpoll_gh_hosts_content <token>
#   The exact content of the gh CLI hosts file. The format mirrors
#   what `gh auth login --with-token --hostname github.com` produces.
#
#   We deliberately write only `oauth_token` (not `user` /
#   `git_protocol` / etc.); `gh` re-fetches the user lazily on the
#   first API call, and the only field the agent ever consults is
#   the token. If a future `gh` upgrade starts demanding a static
#   `user` field, this is the line to extend.
_bl_tokenpoll_gh_hosts_content() {
    printf 'github.com:\n    oauth_token: %s\n    git_protocol: https\n' "$1"
}

# _bl_tokenpoll_stage_path <dest_path>
#   Print the path of the staging file that replaces <dest_path>.
#
#   The staging file lives in the SAME directory as the destination so
#   that the replacement is a rename(2) — atomic — rather than a copy,
#   which is not. It is dot-prefixed so `ls` does not show it and the
#   readers of these directories ignore it (`git credential-store`
#   reads `github`, `gh` reads `hosts.yml`).
_bl_tokenpoll_stage_path() {
    local dest="$1"
    printf '%s/.%s.blitzlog-tmp\n' "$(dirname "$dest")" "$(basename "$dest")"
}

# _bl_tokenpoll_stage <dest_path>
#   Write the standard input into the staging file for <dest_path>.
#   Returns non-zero if the staging file could not be written.
_bl_tokenpoll_stage() {
    local dest="$1" staged dir
    staged="$(_bl_tokenpoll_stage_path "$dest")"
    dir="$(dirname "$staged")"
    mkdir -p "$dir" || return 1
    # umask 077: the staged file holds the token, and it must not be
    # world-readable — not even for the moment between this write and
    # the chmod that _bl_tokenpoll_commit applies.
    ( umask 077 && cat > "$staged" ) || return 1
    return 0
}

# _bl_tokenpoll_commit <dest_path> [mode]
#   Replace <dest_path> with its staging file, atomically.
#
#   WHY A RENAME AND NOT AN IN-PLACE WRITE. `printf > "$dest"`
#   truncates the file and only then writes it, so a reader that
#   opens the file in that window sees an EMPTY (or half-written)
#   credential. The container reads these files on every `git push`
#   and every `gh` call, and a read that lands in the window fails
#   with "could not read Username for 'https://github.com'" — a
#   failure the agent cannot explain, because the host log shows a
#   perfectly healthy rotation (issue #227). `mv` within a directory
#   is a rename(2): the reader sees either the whole old file or the
#   whole new one, never a fragment.
#
#   THE TRAP. A renamed file is a NEW INODE, so the ownership and the
#   mode of the file it replaces do NOT carry over — the staging file
#   was created by root, and a root-owned 0600 credential file is
#   unreadable from inside a container that does not run as root
#   (issue #164): the token would stop working entirely. `chown
#   --reference` copies the destination's owner across, and the mode
#   is either copied too (no explicit mode) or set outright (the git
#   credential file is always 0600).
_bl_tokenpoll_commit() {
    local dest="$1" mode="${2:-}" staged
    staged="$(_bl_tokenpoll_stage_path "$dest")"
    if [ ! -f "$staged" ]; then
        _bl_tokenpoll_log "ERROR: the staging file for ${dest} is missing; the file was not replaced"
        return 1
    fi
    if [ -e "$dest" ]; then
        if ! chown --reference="$dest" "$staged"; then
            _bl_tokenpoll_log "ERROR: could not copy the ownership of ${dest} onto the staging file (chown --reference needs GNU coreutils); the file was not replaced"
            rm -f "$staged"
            return 1
        fi
        if [ -z "$mode" ] && ! chmod --reference="$dest" "$staged"; then
            # The staging file is 0600 and the container's uid owns it
            # after the chown above, so it can always read it — not
            # worth losing the rotation over.
            _bl_tokenpoll_log "WARNING: could not copy the mode of ${dest} onto the staging file; keeping the staging file's own mode"
        fi
    fi
    if [ -n "$mode" ]; then
        if ! chmod "$mode" "$staged"; then
            _bl_tokenpoll_log "ERROR: could not set mode ${mode} on the staging file for ${dest}; the file was not replaced"
            rm -f "$staged"
            return 1
        fi
    fi
    if ! mv -f "$staged" "$dest"; then
        _bl_tokenpoll_log "ERROR: could not replace ${dest} with its staging file"
        rm -f "$staged"
        return 1
    fi
    return 0
}

# _bl_tokenpoll_write_git_creds <token> <git_creds_path>
#   Replace the git-credential-store file with <token>. The git
#   credential helper re-reads the file on every `git push`, so this
#   single replacement is enough — no in-container code changes, no
#   inotify, no signals.
_bl_tokenpoll_write_git_creds() {
    local token="$1" path="$2"
    _bl_tokenpoll_git_creds_content "$token" | _bl_tokenpoll_stage "$path" || return 1
    _bl_tokenpoll_commit "$path" 600
}

# _bl_tokenpoll_write_gh_hosts_yml <token> <gh_hosts_yml_path>
#   Replace the gh CLI hosts file with <token>. `gh` re-reads on every
#   invocation, so the next `gh` command picks up the new token
#   without a process restart.
_bl_tokenpoll_write_gh_hosts_yml() {
    local token="$1" path="$2"
    _bl_tokenpoll_gh_hosts_content "$token" | _bl_tokenpoll_stage "$path" || return 1
    _bl_tokenpoll_commit "$path"
}

# _bl_tokenpoll_swap_credentials <token> <git_creds_path> <gh_hosts_yml_path>
#   Replace BOTH credential files with <token>, and only then let the
#   caller say so.
#
#   WHY NOT JUST CALL THE TWO WRITERS. The two files are the
#   container's ONLY view of the credential: `git push` reads the git
#   credential file, `gh` reads the hosts file. POSIX cannot replace
#   two files in one atomic step, so the contract offered here is:
#
#     * each file is replaced by a rename(2), so a reader sees the
#       whole old file or the whole new one — never the empty or
#       half-written file an in-place rewrite exposes it to;
#     * both replacements happen back-to-back, so the window in which
#       the two files disagree is two rename(2) calls rather than two
#       truncate+write sequences;
#     * the caller announces the swap only after this function
#       returns, so an observer that reacts to the announcement — the
#       operator reading the instance log, a test waiting for the
#       swap — sees BOTH files holding the new token.
#
#   Both files are staged BEFORE the first replacement, so the only
#   work between the two renames is the second rename.
_bl_tokenpoll_swap_credentials() {
    local token="$1" git_creds="$2" gh_hosts="$3"

    _bl_tokenpoll_git_creds_content "$token" \
        | _bl_tokenpoll_stage "$git_creds" || return 1
    _bl_tokenpoll_gh_hosts_content "$token" \
        | _bl_tokenpoll_stage "$gh_hosts" || return 1

    _bl_tokenpoll_commit "$git_creds" 600 || return 1
    _bl_tokenpoll_commit "$gh_hosts" || return 1
    return 0
}

# _bl_tokenpoll_sync_token <current> <git_creds_path> <gh_hosts_yml_path> <repo>
#   Make the bind-mounted credential files hold <current> — but ONLY
#   once <current> is actually usable for git on <repo>.
#
#   WHY THE VERIFICATION. GitHub occasionally issues an installation
#   token whose per-repository grant has not fully materialised: the
#   token authenticates, but the `contents` grant is missing, so git
#   against a private repo fails with "remote: Repository not
#   found". Swapping such a token in would take the agent's GitHub
#   access away for as long as the grant takes to settle. Instead we
#   hold it back and keep the PREVIOUS token — which is still valid,
#   because the sweep mints its replacement 30 min before the current
#   one expires (REFRESH_HEADROOM_SECONDS in lambda/refresh_sweep.py)
#   — and re-probe on
#   every tick until the new token works.
#
#   Side effects: replaces the credential files when the token is
#   usable; sets the GLOBALS BLITZLOG_TOKEN_APPLIED (the token now in
#   the files) and BLITZLOG_TOKEN_PENDING (a token seen but not yet
#   usable). Nothing is echoed on stdout.
#
#   The swap is atomic per file and announced only once both files
#   hold the new token — see _bl_tokenpoll_swap_credentials. A failed
#   swap leaves the previous token in place and returns 1, so the next
#   tick retries it.
#
#   WHY GLOBALS instead of echoing the value: the previous shape was
#
#       last="$(_bl_tokenpoll_rewrite_if_changed "$current" "$last" ...)"
#
#   and the caller's `log()` writes to STDOUT, so the command
#   substitution captured the log line TOO. `last` became
#
#       "[2026-10-26 12:03:04] Token change detected; ...\n<token>"
#
#   which can never equal `current` — so the loop concluded "the token
#   changed" on EVERY tick, rewrote both credential files every 5
#   minutes, and logged "Token change detected" every 5 minutes. The
#   log was pure noise: it looked like a stream of rotations while the
#   token in OOS never actually changed. The comment in the watchdog
#   and in docs/WATCHDOG_TOKEN_REFRESH.md both promise that this line
#   fires "exactly once (on the genuine rotation), not on every 5-min
#   tick" — it did not, and no test caught it because the unit tests
#   either omit `log()` (so the fallback writes to stderr) or define it
#   as a file writer, while the real watchdog's `log()` writes to
#   stdout.
#
#   A global has no such coupling: the log line goes to stdout, the
#   remembered value goes to a variable.
_bl_tokenpoll_sync_token() {
    local current="$1" git_creds="$2" gh_hosts="$3" repo="$4"

    if [ -z "$current" ]; then
        # Empty OOS read (transient OOS hiccup, RAM role churn, etc.).
        # Keep the last known good value; the bind mount is untouched.
        return 0
    fi
    if [ "$current" = "$BLITZLOG_TOKEN_APPLIED" ]; then
        # Already in the files — nothing to do. This is the common
        # case (5-minute ticks, 30-minute rotations).
        BLITZLOG_TOKEN_PENDING=""
        return 0
    fi

    # Was this the token we were already holding back?
    local was_pending="no"
    if [ "$current" = "$BLITZLOG_TOKEN_PENDING" ]; then
        was_pending="yes"
    fi

    if [ -n "$repo" ]; then
        local code
        # `|| true` is load-bearing: `_bl_tokenpoll_token_usable`
        # returns 1 for an unusable token, an assignment takes the
        # command substitution's exit status, and the watchdog runs
        # `set -euo pipefail` — which the loop's subshell inherits. A
        # bare `code=$(...)` therefore kills the whole poll loop on the
        # first token GitHub has not finished granting, silently, and
        # the credential files keep the old token until it expires.
        # `code` is already set by the substitution; only the exit
        # status is being discarded.
        code=$(_bl_tokenpoll_token_usable "$current" "$repo") || true
        if [ "$code" != "200" ]; then
            # Not usable yet. Say so ONCE per token (not on every
            # tick — the probe runs every 5 min and the log would be
            # noise), and keep the previous token in the files.
            if [ "$was_pending" = "no" ]; then
                _bl_tokenpoll_log "Token change detected, but the new token is not yet usable for git (probe=$code); keeping the previous token until it is usable"
            fi
            BLITZLOG_TOKEN_PENDING="$current"
            return 1
        fi
    fi

    if [ "$was_pending" = "yes" ]; then
        # The token we were holding back now works.
        _bl_tokenpoll_log "The token is now usable for git; rewriting credential files"
    elif [ -z "$BLITZLOG_TOKEN_APPLIED" ]; then
        # First observation of this run: the credential files may
        # not exist yet (fresh instance), so this is an
        # initialisation, not a rotation.
        _bl_tokenpoll_log "Initialising credential files from OOS"
    else
        _bl_tokenpoll_log "Token change detected; rewriting credential files"
    fi

    if ! _bl_tokenpoll_swap_credentials "$current" "$git_creds" "$gh_hosts"; then
        # The previous token stays in the files. It is still valid —
        # the sweep mints the replacement 30 min before the current
        # one expires — so the agent keeps working while the next
        # tick retries the swap.
        _bl_tokenpoll_log "ERROR: failed to rewrite the credential files; keeping the previous token and retrying on the next tick"
        return 1
    fi

    # The announcement comes AFTER both files hold the new token: an
    # observer that reacts to it sees a consistent pair, never one
    # file on the new token and the other on the old one.
    _bl_tokenpoll_log "Credential files updated: git credential + gh hosts now hold the new token"
    BLITZLOG_TOKEN_APPLIED="$current"
    BLITZLOG_TOKEN_PENDING=""
    return 0
}

# _bl_tokenpoll_log_token_state <token>
#   Log the observed token's `iat` / `exp` and — when the token is
#   already expired, or close to it — say so loudly.
#
#   The refresh sweep (issue #201) can die silently: if the FC timer
#   trigger stops firing, the value in OOS simply stops changing, and
#   the only symptom was the poll loop's (always-firing) "Token change
#   detected" line. That made a
#   dead sweep indistinguishable from a healthy one in the instance
#   log. Logging the token's own expiry turns "the sweep is dead" into
#   something an operator can see in the instance log.
#
#   WHAT THIS DOES NOT SAY. The "the sweep is not refreshing it"
#   wording used to be emitted whenever the observed token was within
#   15 min of expiry — which, with the old 50-min rotation interval,
#   was TRUE OF EVERY HEALTHY RUN: the token was minted 50 min before
#   expiry and only lived 60 min, so the last 10 min of every cycle
#   tripped the warning. It fired twice an hour on a perfectly healthy
#   chain (observed at 06:40:54, 07:31:03, 08:21:10, 08:26:11 and
#   09:16:19 on 2026-10-27) and told the agent and the operator that
#   the chain was dead while it was rotating normally. A warning that
#   is always on is not a warning.
#
#   The sweep mints its replacement with 30 min of headroom
#   (REFRESH_HEADROOM_SECONDS in lambda/refresh_sweep.py), so
#   "expiring soon" is genuinely anomalous and the "expiring soon"
#   branch below is a safety net rather than the normal state. The
#   wording is deliberately factual: the poll loop cannot know whether
#   the sweep is alive, only what the token in front of it says.
_bl_tokenpoll_log_token_state() {
    local token="${1:-}"
    local now="" exp="" iat=""
    now=$(date +%s)
    read -r iat exp < <(_bl_tokenpoll_token_times "$token") || true
    if [ -z "$exp" ] || [ "$exp" = "unknown" ] || [ "$exp" = "0" ]; then
        _bl_tokenpoll_log "Observed OOS token: expiry unknown (not a decodable JWT)"
        return 0
    fi
    if [ "$exp" -le "$now" ]; then
        _bl_tokenpoll_log "ACTIONABLE: the token in OOS EXPIRED $(($now - exp))s ago (exp=$(date -u -d "@$exp" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "$exp")). The agent has lost GitHub access. The issue-#201 refresh sweep has not rotated this token (iat=$(date -u -d "@$iat" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "$iat")) — check the Function Compute timer's log and the OOS parameter."
    elif [ "$exp" -le "$((now + 900))" ]; then
        _bl_tokenpoll_log "the token in OOS expires in $(($exp - now))s (exp=$(date -u -d "@$exp" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "$exp")); the next rotation is due. The sweep mints with 30 min of headroom, so a token this close to expiry means the sweep has not rotated it."
    else
        _bl_tokenpoll_log "Observed OOS token: iat=$(date -u -d "@$iat" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "$iat") exp=$(date -u -d "@$exp" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "$exp") (expires in $(($exp - now))s)"
    fi
}

# --- public API --------------------------------------------------------

# blitzlog_start_token_poll_loop <param_name> <region> <git_creds_path> <gh_hosts_yml_path> [poll_interval_seconds]
#   Spawn the background poll loop. Returns immediately; the loop
#   runs in a subshell with `trap 'exit 0' TERM` so the watchdog can
#   kill it cleanly. The subshell's PID is written to the global
#   `BLITZLOG_TOKEN_POLL_PID` so the caller can `kill` and `wait` it
#   from its own process tree.
#
#   **Why a global instead of `printf`?**
#   `$!` is the PID of the most-recent backgrounded process in the
#   *current* shell. The caller wants to `wait` for the subshell
#   from the outer script, but `wait` from a shell for a non-direct
#   child is unreliable when the subshell was spawned from a
#   function called via `$(...)` — bash's `wait` only reaps direct
#   children, so the backgrounded subshell becomes a "grandchild"
#   that the outer shell cannot reap. Storing the PID in a global
#   variable the outer shell can see, and `kill`ing that PID
#   directly, sidesteps the `wait` problem: the subshell's
#   `trap 'exit 0' TERM` fires, the subshell exits, and the outer
#   shell's `wait` is no longer needed. (If the caller does want to
#   reap the subshell, it can do so via `kill -0 $PID` until
#   non-zero, then `wait` for ANY background process — but the
#   watchdog's typical flow is "kill and proceed".)
blitzlog_start_token_poll_loop() {
    local param_name="$1" region="$2" git_creds="$3" gh_hosts="$4"
    local poll_interval="${5:-300}"
    # The repository the token must be able to read. Used to verify a
    # newly observed token BEFORE it is swapped into the credential
    # files (see _bl_tokenpoll_sync_token). Unset => no verification
    # (the pre-verification behaviour).
    local repo="${BLITZLOG_TOKEN_REPO:-}"

    if [ -z "$repo" ]; then
        # Warn ONCE, at loop start: without a repository the loop
        # cannot verify a token and will apply whatever OOS holds
        # (the pre-verification behaviour). A host that cannot
        # verify should degrade to "rotate as before", not "never
        # rotate" — but an operator should know that is what it is
        # doing.
        _bl_tokenpoll_log "WARNING: BLITZLOG_TOKEN_REPO is unset; the token refresh will be applied WITHOUT verifying it"
    fi

    # The global must be declared with `declare -g` so the assignment
    # propagates from the function's local scope to the caller's.
    declare -g BLITZLOG_TOKEN_POLL_PID

    (
        # SIGTERM must be honoured PROMPTLY. The previous shape was
        # `sleep "$poll_interval"` in the foreground: bash defers a
        # trapped signal until the running foreground command returns,
        # so the trap only fired once the 300 s sleep finished. The
        # watchdog gives the loop a 100 ms grace period and then
        # SIGKILLs it, so every teardown logged
        #
        #   Token refresh poll loop did not exit on SIGTERM; sending SIGKILL
        #
        # `sleep` in the background + `wait` fixes this: `wait` IS
        # interruptible by a trapped signal, so the trap runs
        # immediately. The trap also kills the sleep child, so the
        # loop leaves no orphaned `sleep` behind.
        local sleep_pid=""
        trap 'if [ -n "$sleep_pid" ]; then kill "$sleep_pid" 2>/dev/null || true; fi; exit 0' TERM

        # The token currently in the credential files, and the token
        # we have seen but are holding back because it is not usable
        # yet. Both are per-subshell state (the loop runs in a
        # subshell), so they are plain locals rather than globals.
        local applied="" pending=""
        while true; do
            sleep "$poll_interval" &
            sleep_pid=$!
            wait "$sleep_pid" 2>/dev/null || true
            sleep_pid=""

            local current
            current="$(_bl_tokenpoll_read_oos "$param_name" "$region")"
            if [ -n "$current" ]; then
                _bl_tokenpoll_log_token_state "$current"
            fi
            # Verify before swapping: an unusable token is held back
            # and re-probed on the next tick, so the agent keeps the
            # previous (still valid) credential meanwhile.
            BLITZLOG_TOKEN_APPLIED="$applied"
            BLITZLOG_TOKEN_PENDING="$pending"
            # `|| true` for the same reason as the probe assignment
            # above: this returns 1 when it holds a token back or
            # fails a swap, and under the watchdog's `set -e` a bare
            # call would end the loop instead of retrying on the next
            # tick. The globals it set are already in place.
            _bl_tokenpoll_sync_token "$current" "$git_creds" "$gh_hosts" "$repo" || true
            applied="$BLITZLOG_TOKEN_APPLIED"
            pending="$BLITZLOG_TOKEN_PENDING"
        done
    ) &
    BLITZLOG_TOKEN_POLL_PID=$!
}
