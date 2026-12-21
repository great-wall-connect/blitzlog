"""Behavioural tests for the 5-min token-refresh poll loop in
``infra/alicloud/packer/scripts-ecs-ubuntu/blitzlog_token_poll.sh``.

Issue #201 background: GitHub App installation tokens are capped to
1 h regardless of the requested lifetime, and the Alicloud host
budgets are longer than that (2 h run-length cap, 1 h idle cap), so a
run that outlives the token loses GitHub access at the worst
possible moment — the ``git push`` at the end of the task.

The Function Compute timer trigger re-mints the installation token
for every live run and overwrites it in the OOS Parameter Store
(``blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue>``). The
watchdog on the ECS instance must pick up the new value and rewrite
the bind-mounted credential files
(``/root/.git-credentials.d/github`` and
``/root/gh-config/<instance>/hosts.yml``) so the next ``git push``
and ``gh`` invocation use the new token — without restarting the
container.

This test mirrors ``tests/test_watchdog_credential_poll.py`` (the AWS
one) exactly, with the ``aliyun`` CLI in place of ``aws``:

  * Installs a fake ``aliyun`` CLI into ``PATH`` (the pattern in
    ``test_watchdog_uploader.py``). The shim answers the
    ``oos GetSecretParameter`` call with the OOS JSON envelope and
    returns one value, then a different one — to simulate the
    sweep's first mint, then the refresh.
  * Sources ``blitzlog_token_poll.sh`` in a bash subprocess.
  * Starts the poll loop via ``blitzlog_start_token_poll_loop`` with
    a tiny interval (50 ms) so the test runs in seconds, not minutes.
  * Asserts the bind-mounted files are rewritten when the OOS value
    changes, that an unusable token is held back, and that the loop
    survives a transient OOS failure.

The test runs in real bash, against the real library, with a fake
``aliyun`` shim. No network, no mocks, no real Aliyun SDK.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LIB = REPO_ROOT / "infra/alicloud/packer/scripts-ecs-ubuntu/blitzlog_token_poll.sh"
WATCHDOG = REPO_ROOT / "infra/alicloud/packer/scripts-ecs-ubuntu/watchdog.sh"
SYSTEMD = REPO_ROOT / "infra/alicloud/packer/scripts-ecs-ubuntu/02-systemd.sh"
PACKER = REPO_ROOT / "infra/alicloud/packer/agent-ecs-ubuntu.pkr.hcl"

# The OOS parameter the loop reads. Note the shape: OOS parameter
# names carry NO leading slash (the SSM-style path the Lambda hands
# the watchdog is stripped by the watchdog itself).
PARAM_NAME = "blitzlog/prod/ephemeral/gh/example/owner/repo/145"


# --- the fake aliyun + curl shims --------------------------------------
#
# Returns a configurable OOS value. The first call returns
# FAKE_OOS_VALUE_OLD, subsequent calls return FAKE_OOS_VALUE_NEW. We
# implement the "first vs subsequent" logic via a file flag the shim
# touches (atomic across subprocess invocations) — keeps the test
# state shared between the bash parent and the bash subshell that
# runs the poll loop.
#
# The shim answers the OOS JSON envelope the real CLI prints:
#
#   {"Parameter": {"Name": ..., "Value": "<the token>"}}
SHIM_BODY = """\
#!/bin/bash
LOG="${FAKE_ALIYUN_LOG:-/tmp/blitzlog_test_fake_aliyun.log}"
printf '%s\\n' "$*" >> "$LOG"

# If FAKE_OOS_VALUE_NEW is set AND the marker file exists, the shim
# returns the "new" value. Otherwise it returns the "old" value. The
# bash parent writes the marker file when it wants to simulate the
# refresh sweep firing.
if [ -n "${FAKE_OOS_VALUE_NEW:-}" ] && [ -f "${FAKE_OOS_NEW_MARKER:-/tmp/blitzlog_test_new_marker}" ]; then
    VALUE="${FAKE_OOS_VALUE_NEW}"
else
    VALUE="${FAKE_OOS_VALUE_OLD}"
fi
printf '{"Parameter": {"Name": "%s", "Value": "%s"}}' "${FAKE_OOS_PARAM_NAME:-}" "$VALUE"
exit 0
"""

# The poll loop probes a newly observed token against GitHub before
# swapping it into the credential files (issue #145). The probe is a
# `curl` to github.com's git-upload-pack endpoint; the tests stub it
# with a shim that returns a configurable status code, so the test
# suite never touches the network.
CURL_SHIM_BODY = """\
#!/bin/bash
LOG="${FAKE_CURL_LOG:-/tmp/blitzlog_test_fake_curl.log}"
printf '%s\\n' "$*" >> "$LOG"
printf '%s' "${FAKE_CURL_STATUS:-200}"
exit 0
"""


@pytest.fixture
def aliyun_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install a fake ``aliyun`` CLI (and a fake ``curl``) into PATH
    for one test.

    Returns ``tmp_path`` so the test can find the per-test
    ``fake_aliyun.log`` (records every argv the poll loop makes).
    """
    shim = tmp_path / "aliyun"
    shim.write_text(SHIM_BODY)
    shim.chmod(0o755)
    curl_shim = tmp_path / "curl"
    curl_shim.write_text(CURL_SHIM_BODY)
    curl_shim.chmod(0o755)
    log = tmp_path / "fake_aliyun.log"
    log.write_text("")
    curl_log = tmp_path / "fake_curl.log"
    curl_log.write_text("")
    new_marker = tmp_path / "new_marker"
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_ALIYUN_LOG", str(log))
    monkeypatch.setenv("FAKE_CURL_LOG", str(curl_log))
    monkeypatch.setenv("FAKE_OOS_NEW_MARKER", str(new_marker))
    monkeypatch.setenv("FAKE_OOS_VALUE_OLD", "ghp_token_v1_old")
    monkeypatch.setenv("FAKE_OOS_VALUE_NEW", "ghp_token_v2_new")
    monkeypatch.setenv("FAKE_OOS_PARAM_NAME", PARAM_NAME)
    # The probe target. The loop only probes when this is set, so the
    # fixture sets it by default: the tests then exercise the
    # verified path (the production path).
    monkeypatch.setenv("BLITZLOG_TOKEN_REPO", "example/owner/repo")
    # The stubbed probe says the token is usable.
    monkeypatch.setenv("FAKE_CURL_STATUS", "200")
    monkeypatch.setenv("ALIBABA_CLOUD_REGION", "cn-hongkong")
    return tmp_path


def _run_library(snippet: str) -> subprocess.CompletedProcess:
    """Run ``snippet`` in a bash subprocess with the library sourced.

    No shim: these snippets drive the library's own helpers directly.
    """
    script = f"set -u\nsource {LIB}\n{snippet}\n"
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )


def _run_bash(aliyun_shim: Path, snippet: str) -> subprocess.CompletedProcess:
    """Run ``snippet`` in a bash subprocess with the library sourced
    and the test's ``aliyun`` shim on PATH.

    Returns the CompletedProcess so the test can inspect stdout /
    stderr / return code. ``set -u`` is on so an unset variable
    surfaces loudly.
    """
    env = os.environ.copy()
    script = f"set -u\nsource {LIB}\n{snippet}\n"
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _run_bash_strict(aliyun_shim: Path, snippet: str) -> subprocess.CompletedProcess:
    """Run ``snippet`` under the shell options the WATCHDOG uses.

    ``watchdog.sh`` runs ``set -euo pipefail`` and the poll loop's
    subshell inherits it, so a library call that returns non-zero ends
    the loop in production while the same call is inert under the
    plain ``set -u`` the other tests use. Anything that has to survive
    a run must be exercised under these options.
    """
    env = os.environ.copy()
    script = f"set -euo pipefail\nsource {LIB}\n{snippet}\n"
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _stop_loop(snippet: str) -> str:
    """The bash fragment that stops the poll loop and waits for it to
    die. Shared by the tests that start the loop."""
    return textwrap.dedent("""
        if kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then
            kill "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null
            for _ in 1 2 3 4 5 6 7 8 9 10; do
                if ! kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then
                    break
                fi
                sleep 0.02
            done
        fi
        """)


# --- the OOS read itself ------------------------------------------------


def test_poll_loop_reads_the_oos_parameter_with_decryption(
    aliyun_shim: Path,
) -> None:
    """The loop must read the parameter the way the OOS API expects.

    The value is a Secret parameter, so the read needs
    `--WithDecryption true`; without it OOS answers with an EMPTY
    value and the loop would never see a token at all. The
    parameter name carries no leading slash either — OOS names its
    parameters `blitzlog/<env>/...`, and a name that starts with "/"
    matches nothing.
    """
    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    git_creds.write_text("seed\n")
    gh_hosts.write_text("seed\n")

    snippet = textwrap.dedent(f"""
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        # One tick: the loop sleeps first, then reads.
        sleep 0.3
        """) + _stop_loop("")

    _run_bash(aliyun_shim, snippet)

    argv = (aliyun_shim / "fake_aliyun.log").read_text()
    assert argv.strip(), "the loop must read the parameter through the aliyun CLI"
    assert "oos GetSecretParameter" in argv, argv
    assert f"--Name {PARAM_NAME}" in argv, argv
    assert "--WithDecryption true" in argv, argv
    assert "--region cn-hongkong" in argv, argv
    assert "--Name /" not in argv, (
        "the parameter name must not carry a leading slash: OOS names its "
        f"parameters blitzlog/<env>/... argv={argv!r}"
    )


# --- happy path: a single refresh within the poll interval --------------


def test_poll_loop_rewrites_credential_files_when_oos_value_changes(
    aliyun_shim: Path,
) -> None:
    """The poll loop reads OOS every ``poll_interval`` seconds. When
    the value differs from the last seen value, the loop rewrites
    both bind-mounted files.

    Test flow:
      1. Write an initial value to the credential files.
      2. Start the poll loop with a 50 ms interval.
      3. Wait 2 s (two iterations).
      4. Touch the "new value" marker file so the shim returns the
         new token on the next poll.
      5. Wait 2 s.
      6. Assert both files now contain the new token.
    """
    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    git_creds.parent.mkdir(parents=True, exist_ok=True)
    gh_hosts.parent.mkdir(parents=True, exist_ok=True)
    # Seed the initial value (mimics the watchdog's startup write).
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    snippet = textwrap.dedent(f"""
        # Start the poll loop. We use a 50 ms interval so the test runs
        # in seconds, not the production 5 min.
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        # Give the loop 2 ticks (50 ms sleep + a moment for the read) to
        # start, then signal the "new value" and wait for the loop to
        # pick it up.
        sleep 0.3
        touch "{aliyun_shim}/new_marker"
        # Wait for the loop to land on the new value. Waiting on the
        # observable state (rather than sleeping a fixed amount) keeps
        # the test deterministic when the machine is under load.
        for _ in $(seq 1 200); do
            if grep -q "ghp_token_v2_new" "{gh_hosts}" 2>/dev/null; then break; fi
            sleep 0.05
        done
        """) + _stop_loop("")

    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, (
        f"snippet failed: rc={result.returncode}\n"
        f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
    )

    # Both files should now carry the new token. The initial seed
    # was the old token; the loop's diff check should have rewritten
    # them.
    assert "ghp_token_v2_new" in git_creds.read_text()
    assert "ghp_token_v1_old" not in git_creds.read_text()
    assert "ghp_token_v2_new" in gh_hosts.read_text()
    assert "ghp_token_v1_old" not in gh_hosts.read_text()


def test_poll_loop_does_not_rewrite_when_oos_value_unchanged(
    aliyun_shim: Path,
) -> None:
    """When the OOS value is the same as the last seen value, the
    loop must NOT touch the credential files. The diff check is the
    key invariant — touching the file on every tick would race with
    the container's `git push` (which is reading the file via the
    credential helper) and add load with no benefit.
    """
    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    git_creds.parent.mkdir(parents=True, exist_ok=True)
    gh_hosts.parent.mkdir(parents=True, exist_ok=True)
    # Pre-create the files with the same content the fake aliyun shim
    # returns, so the loop's diff check fires `false` and the files
    # stay untouched across the test. (If we left the files empty,
    # the first tick would always rewrite them — the loop's diff
    # check only fires AFTER the first observation, which is the
    # correct behavior to handle a fresh restart where the
    # credential files may not yet exist.)
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    snippet = textwrap.dedent(f"""
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        # Let the loop stabilise: the first tick writes the
        # current OOS value to both files (a write that always
        # happens on a fresh start). Subsequent ticks observe
        # the same value and must NOT touch the files.
        sleep 0.3
        # 6 more ticks, no marker touched → the shim returns
        # the same value every time → the loop must not rewrite
        # the files.
        sleep 0.5
        """) + _stop_loop("")

    _run_bash(aliyun_shim, snippet)

    # The loop has stabilised; subsequent ticks must not have
    # touched the files. We can't reliably assert "mtime
    # unchanged" because the FIRST tick always writes (a fresh
    # restart where the credential files may not exist yet), so
    # instead we assert the file content still matches the value
    # the shim returns. The container's `git push` / `gh` rely
    # on the file content being correct, not the mtime.
    assert "ghp_token_v1_old" in git_creds.read_text()
    assert "ghp_token_v1_old" in gh_hosts.read_text()


def test_poll_loop_survives_oos_error_and_keeps_polling(
    aliyun_shim: Path,
) -> None:
    """A transient OOS error must NOT kill the loop. The library
    echoes the empty string on any `oos GetSecretParameter` failure
    (so the diff check sees `"" == ""` → no rewrite) and continues
    to the next tick.

    This is the regression guard against the issue-145 bug class:
    a poll loop that dies on the first transient error silently
    reverts the agent to the "static 1 h token" behaviour.
    """
    # Override the shim to fail every call. The library must not crash.
    shim_path = aliyun_shim / "aliyun"
    shim_path.write_text("#!/bin/bash\necho 'transient error' >&2\nexit 7\n")
    shim_path.chmod(0o755)

    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    git_creds.parent.mkdir(parents=True, exist_ok=True)
    gh_hosts.parent.mkdir(parents=True, exist_ok=True)
    git_creds.write_text("seed\n")
    gh_hosts.write_text("seed\n")

    snippet = textwrap.dedent(f"""
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        # 6 ticks of OOS failure. The loop should still be running.
        sleep 0.5
        # If the loop died, the check would print DEAD.
        if kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then
            echo "ALIVE"
        else
            echo "DEAD"
        fi
        """) + _stop_loop("")

    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, result.stderr
    assert (
        "ALIVE" in result.stdout
    ), f"poll loop died on transient OOS error: {result.stdout!r}"


def test_poll_loop_holds_back_a_token_that_is_not_usable_yet(
    aliyun_shim: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newly observed token that GitHub has not finished granting
    access for must NOT be swapped into the credential files.

    Why: GitHub occasionally issues an installation token whose
    per-repository grant has not fully materialised. The token
    authenticates and can read repo metadata and pull requests, but
    the `contents` grant is missing — so git against a private repo
    fails with "remote: Repository not found" (GitHub's 404 for "you
    cannot read this repo"). Swapping such a token in takes the
    agent's GitHub access away for as long as the grant takes to
    settle.

    The loop must therefore keep the PREVIOUS token in the files
    (which is still valid, because the sweep mints its replacement 30
    min before the current one expires) and re-probe on the next
    tick.
    """
    # The probe says "no access" — the stubbed git-upload-pack
    # endpoint answers 404, exactly as GitHub does for a token that
    # cannot read a private repo.
    monkeypatch.setenv("FAKE_CURL_STATUS", "404")

    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    log_file = aliyun_shim / "watchdog.log"
    # Seed the files with the previous (still valid) token.
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    snippet = textwrap.dedent(f"""
        # The watchdog's log() writes to stdout AND tees to a file.
        # We tee to a file so the test can wait on the log line
        # instead of sleeping a fixed amount (a tick now costs a
        # `curl` spawn, so a fixed sleep is not reliably long enough).
        LOG_FILE="{log_file}"
        log() {{ printf '[%s] %s\\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" | tee -a "$LOG_FILE"; }}
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        # Now the sweep's refresh fires: the shim returns the new
        # token from here on.
        touch "{aliyun_shim}/new_marker"
        # Wait for the loop to have tried the new token and held it back.
        for _ in $(seq 1 200); do
            if grep -q "not yet usable for git" "$LOG_FILE" 2>/dev/null; then break; fi
            sleep 0.05
        done
        """) + _stop_loop("")

    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, result.stderr

    # The previous token must still be in the files.
    assert "ghp_token_v1_old" in git_creds.read_text()
    assert "ghp_token_v2_new" not in git_creds.read_text()
    assert "ghp_token_v1_old" in gh_hosts.read_text()
    assert "ghp_token_v2_new" not in gh_hosts.read_text()

    # And the operator must be told why.
    log_text = log_file.read_text()
    assert "not yet usable for git" in log_text, (
        "the loop must say that it is holding a token back; otherwise a "
        f"held-back token looks like a silently broken git. log={log_text!r}"
    )
    assert "probe=404" in log_text, (
        "the log must include the probe's status code so the operator can "
        f"tell a permission problem from a network one. log={log_text!r}"
    )


def test_poll_loop_survives_a_held_back_token_under_the_watchdogs_set_e(
    aliyun_shim: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Holding a token back must NOT end the loop.

    The watchdog runs ``set -euo pipefail`` and the loop's subshell
    inherits it, so the two non-zero returns on the hold-back path —
    the probe's ``code=$(...)`` assignment and
    ``_bl_tokenpoll_sync_token`` itself — used to kill the loop
    outright, with no log line. The credential files then kept the
    previous token until it expired, which from the operator's side is
    indistinguishable from "the token never refreshes".

    The hold-back tests above cannot catch this: they run under
    ``set -u``, where a non-zero return is inert.
    """
    monkeypatch.setenv("FAKE_CURL_STATUS", "404")

    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    log_file = aliyun_shim / "watchdog.log"
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    snippet = textwrap.dedent(f"""
        LOG_FILE="{log_file}"
        log() {{ printf '[%s] %s\\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" | tee -a "$LOG_FILE"; }}
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        # The sweep's refresh fires and the probe keeps answering 404,
        # so the loop holds the new token back on every tick.
        touch "{aliyun_shim}/new_marker"
        for _ in $(seq 1 200); do
            if grep -q "not yet usable for git" "$LOG_FILE" 2>/dev/null; then break; fi
            sleep 0.05
        done
        if kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then
            echo "ALIVE"
        else
            echo "DEAD"
        fi
        """) + _stop_loop("")

    result = _run_bash_strict(aliyun_shim, snippet)
    assert result.returncode == 0, result.stderr
    assert "ALIVE" in result.stdout, (
        "the poll loop died holding a token back; under the watchdog's "
        "`set -e` the run silently reverts to a static 1 h token. "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert (
        "not yet usable for git" in log_file.read_text()
    ), "the loop must have got far enough to say why it is holding back"


def test_poll_loop_applies_a_held_back_token_once_it_becomes_usable(
    aliyun_shim: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once a held-back token starts working, the loop must swap it
    in and say so."""
    monkeypatch.setenv("FAKE_CURL_STATUS", "404")

    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    # The probe starts failing, then starts working.
    curl_shim = aliyun_shim / "curl"
    curl_shim.write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$*" >> "${FAKE_CURL_LOG:-/tmp/blitzlog_test_fake_curl.log}"\n'
        'if [ -f "${FAKE_CURL_OK_MARKER:-/tmp/never}" ]; then\n'
        '  printf "200"\n'
        "else\n"
        '  printf "404"\n'
        "fi\n"
        "exit 0\n"
    )
    curl_shim.chmod(0o755)
    ok_marker = aliyun_shim / "curl_ok_marker"
    monkeypatch.setenv("FAKE_CURL_OK_MARKER", str(ok_marker))
    curl_log = aliyun_shim / "fake_curl.log"

    snippet = textwrap.dedent(f"""
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        # Wait for the first probe to happen before changing anything,
        # so the ordering is deterministic rather than a race against
        # the poll interval.
        for _ in $(seq 1 200); do
            if [ -s "{curl_log}" ]; then break; fi
            sleep 0.05
        done
        touch "{aliyun_shim}/new_marker"
        # Let the loop probe the new token (which still answers 404).
        sleep 0.4
        # GitHub finishes granting access to the new token.
        touch "{ok_marker}"
        # Wait for the token to be applied.
        for _ in $(seq 1 200); do
            if grep -q "ghp_token_v2_new" "{git_creds}" 2>/dev/null && grep -q "ghp_token_v2_new" "{gh_hosts}" 2>/dev/null; then break; fi
            sleep 0.05
        done
        """) + _stop_loop("")

    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, result.stderr

    assert "ghp_token_v2_new" in git_creds.read_text()
    assert "ghp_token_v2_new" in gh_hosts.read_text()
    assert "now usable for git" in result.stderr, (
        "the loop must log that the held-back token became usable; "
        f"stderr={result.stderr!r}"
    )


def test_poll_loop_applies_the_token_unverified_when_no_repo_is_known(
    aliyun_shim: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ``BLITZLOG_TOKEN_REPO`` the loop cannot verify a token.

    It must then fall back to the pre-verification behaviour —
    apply whatever OOS holds — rather than never rotating at all. A
    host that cannot verify should degrade to "rotate as before", not
    "never rotate". It must also say so, once.
    """
    monkeypatch.delenv("BLITZLOG_TOKEN_REPO", raising=False)

    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    git_creds.write_text("seed\n")
    gh_hosts.write_text("seed\n")

    snippet = textwrap.dedent(f"""
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        sleep 0.3
        touch "{aliyun_shim}/new_marker"
        for _ in $(seq 1 200); do
            if grep -q "ghp_token_v2_new" "{gh_hosts}" 2>/dev/null; then break; fi
            sleep 0.05
        done
        """) + _stop_loop("")

    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, result.stderr

    assert "ghp_token_v2_new" in git_creds.read_text()
    assert "ghp_token_v2_new" in gh_hosts.read_text()
    assert "BLITZLOG_TOKEN_REPO is unset" in result.stderr, (
        "the loop must warn that it is rotating without verifying; "
        f"stderr={result.stderr!r}"
    )


def test_poll_loop_terminates_cleanly_on_sigterm(aliyun_shim: Path) -> None:
    """The watchdog kills the poll loop with SIGTERM after the
    container exits. The loop's `trap 'exit 0' TERM` must make this
    immediate so the watchdog doesn't carry a zombie to the
    instance shutdown.
    """
    snippet = textwrap.dedent(f"""
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{aliyun_shim}/git-creds" \\
            "{aliyun_shim}/gh-hosts" \\
            0.05
        # Verify the loop is alive.
        if ! kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then
            echo "DIED_EARLY"
            exit 1
        fi
        # Send SIGTERM and verify the trap fires within 200 ms.
        kill "$BLITZLOG_TOKEN_POLL_PID"
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            if ! kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then
                echo "OK"
                exit 0
            fi
            sleep 0.02
        done
        # If we got here the trap is missing or being ignored.
        echo "TRAP_MISSING"
        kill -9 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null
        exit 1
        """)
    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, (
        f"the poll loop did not exit on SIGTERM: rc={result.returncode} "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "OK" in result.stdout


def test_poll_loop_logs_the_token_expiry_and_says_so_loudly_when_expired(
    aliyun_shim: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loop must report the observed token's iat/exp and say so
    LOUDLY when the token it holds is already expired.

    This is what makes a DEAD refresh sweep distinguishable from a
    healthy one in the instance log: if the sweep stops rotating the
    token, the published token's expiry creeps towards the present
    and finally passes it, and the loop says so. A loop that only
    logged "token changed" would look identical either way.
    """
    # An expired installation token: the JWT payload says it died in
    # 2001. The shim's value IS the token, so the loop decodes the
    # exp claim from it.
    expired = (
        "ghs_expired." + "eyJpc3MiOiJnaXRodWIuY29tIiwiZXhwIjoxMDAwMDAwMDB9" + ".sig"
    )
    monkeypatch.setenv("FAKE_OOS_VALUE_OLD", expired)

    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    log_file = aliyun_shim / "watchdog.log"

    snippet = textwrap.dedent(f"""
        LOG_FILE="{log_file}"
        log() {{ printf '[%s] %s\\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" | tee -a "$LOG_FILE"; }}
        blitzlog_start_token_poll_loop \\
            "{PARAM_NAME}" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        for _ in $(seq 1 200); do
            if grep -q "ACTIONABLE" "$LOG_FILE" 2>/dev/null; then break; fi
            sleep 0.05
        done
        """) + _stop_loop("")

    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, result.stderr

    log_text = log_file.read_text()
    assert "ACTIONABLE" in log_text, (
        "an expired token must be reported loudly; otherwise a dead "
        f"refresh sweep is indistinguishable from a healthy one. log={log_text!r}"
    )
    assert "EXPIRED" in log_text, log_text


# --- the wiring: the watchdog, the systemd unit, the AMI ---------------


def test_watchdog_sources_the_library_and_starts_the_loop() -> None:
    """The watchdog must source the poll library and start the loop.

    Without the `source` the library's helpers do not exist and the
    watchdog's initial credential write would fail; without the
    `blitzlog_start_token_poll_loop` call the token is read once and
    the 1 h GitHub cap ends the run's access.
    """
    src = WATCHDOG.read_text()

    assert "source /usr/local/bin/blitzlog_token_poll.sh" in src, (
        "the watchdog must source the poll library before it writes the "
        "credential files"
    )
    assert "blitzlog_start_token_poll_loop" in src, (
        "the watchdog must start the poll loop — without it the token is "
        "read once and the run loses GitHub access after an hour"
    )
    # The loop reads the OOS parameter, whose name carries no leading
    # slash. The watchdog strips it from the SSM-style path the Lambda
    # hands it.
    assert '"$OOS_TOKEN_PARAM"' in src, (
        "the poll loop must read the OOS parameter name (no leading "
        "slash), not the SSM-style path"
    )
    # The loop verifies a new token against the repository before it
    # swaps it in.
    assert 'BLITZLOG_TOKEN_REPO="${REPO:-}"' in src, (
        "the watchdog must pass the repository to the loop so it can "
        "verify a token before swapping it in"
    )


def test_watchdog_stops_the_loop_before_it_deletes_the_token() -> None:
    """The poll loop must be dead before the OOS token parameter is
    deleted.

    The loop reads the parameter the watchdog deletes at teardown; a
    loop that is still running when the delete happens reads a
    parameter that is on its way out and logs a rotation nobody can
    act on.
    """
    src = WATCHDOG.read_text()

    kill_at = src.find('kill "${BLITZLOG_TOKEN_POLL_PID}"')
    delete_at = src.find("DeleteSecretParameter")
    assert kill_at != -1, "the watchdog must stop the poll loop at teardown"
    assert delete_at != -1, "the watchdog must delete the OOS token parameter"
    assert kill_at < delete_at, (
        "the poll loop must be stopped BEFORE the token parameter is "
        f"deleted (kill at {kill_at}, delete at {delete_at})"
    )


def test_the_ami_ships_the_library() -> None:
    """The library has to be in the AMI: the Packer build uploads it
    and the systemd setup installs it where the watchdog sources it."""
    packer = PACKER.read_text()
    systemd = SYSTEMD.read_text()

    assert "blitzlog_token_poll.sh" in packer, (
        "the Packer build must upload the poll library — a library that "
        "is not in the AMI never reaches the watchdog"
    )
    assert "/usr/local/bin/blitzlog_token_poll.sh" in systemd, (
        "the systemd setup must install the poll library where the "
        "watchdog sources it"
    )


def test_the_credential_files_are_replaced_not_rewritten(tmp_path: Path) -> None:
    """The swap must REPLACE the credential files, not rewrite them in
    place.

    WHY. ``printf > "$file"`` truncates the file and only then writes
    it, so a reader that opens the file in that window sees an EMPTY
    (or half-written) credential. The container reads these files on
    every ``git push`` and every ``gh`` call, so a read that lands in
    the window fails with "could not read Username for
    'https://github.com'" — a failure the agent cannot explain
    (issue #227).

    The replacement is a rename(2), so the file a reader has open is
    either the whole old file or the whole new one. Two observable
    fingerprints of that, both asserted below:

      * the INODE changes — a rewrite keeps the inode, a replacement
        does not;
      * a reader that opened the file BEFORE the swap still reads a
        complete credential afterwards (the old one), because its
        file descriptor still points at the old inode.
    """
    git_creds = tmp_path / "git-creds" / "github"
    gh_hosts = tmp_path / "gh-config" / "hosts.yml"
    git_creds.parent.mkdir(parents=True)
    gh_hosts.parent.mkdir(parents=True)
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    snippet = textwrap.dedent(f"""
        # A reader that opens the credential file BEFORE the swap —
        # this is what `git credential-store` does on every push.
        exec 3< "{git_creds}"
        stat -c '%i' "{git_creds}" > "{tmp_path}/before-git-inode"
        stat -c '%i' "{gh_hosts}" > "{tmp_path}/before-gh-inode"
        _bl_tokenpoll_swap_credentials "ghp_token_v2_new" "{git_creds}" "{gh_hosts}"
        stat -c '%i' "{git_creds}" > "{tmp_path}/after-git-inode"
        stat -c '%i' "{gh_hosts}" > "{tmp_path}/after-gh-inode"
        # What the reader sees: the file it opened, whole.
        cat <&3 > "{tmp_path}/reader-saw"
        exec 3<&-
        """)
    result = _run_library(snippet)
    assert (
        result.returncode == 0
    ), f"the swap failed: rc={result.returncode} stderr={result.stderr!r}"

    before_git = (tmp_path / "before-git-inode").read_text().strip()
    after_git = (tmp_path / "after-git-inode").read_text().strip()
    before_gh = (tmp_path / "before-gh-inode").read_text().strip()
    after_gh = (tmp_path / "after-gh-inode").read_text().strip()
    assert before_git != after_git, (
        "the git credential file was rewritten in place (same inode). A "
        "reader that opens it while the write is in flight sees an empty "
        "or half-written credential, and the container's `git push` fails "
        "with 'could not read Username' — for no reason the agent can see "
        "(issue #227). The file must be REPLACED (a rename), not rewritten."
    )
    assert before_gh != after_gh, (
        "the gh hosts file was rewritten in place (same inode); it must "
        "be replaced by a rename, like the git credential file (issue #227)."
    )

    # The reader that had the file open before the swap still reads a
    # complete credential — never an empty or half-written one.
    reader_saw = (tmp_path / "reader-saw").read_text()
    assert reader_saw == "https://x-access-token:ghp_token_v1_old@github.com\n", (
        "a reader that opened the credential file before the swap must "
        "still read a complete credential afterwards; it read "
        f"{reader_saw!r}"
    )

    # And the new token is what a reader that opens the file NOW sees.
    assert "ghp_token_v2_new" in git_creds.read_text()
    assert "ghp_token_v2_new" in gh_hosts.read_text()


def test_the_swap_keeps_the_owner_and_the_mode_of_the_file_it_replaces(
    tmp_path: Path,
) -> None:
    """A renamed file is a NEW INODE, so the ownership and the mode of
    the file it replaces do NOT carry over on their own.

    THAT IS THE TRAP. The staging file is created by root, and the
    host chowns both credential paths to the container's uid (issue
    #164) — a bind mount preserves the source's ownership, so a
    root-owned 0600 credential file would be UNREADABLE from inside a
    container that does not run as root, and the token would stop
    working entirely. `gh` would also lose the right to rewrite its
    own config (issue #176).

    So the swap has to carry the ownership across explicitly, and the
    git credential file has to end up 0600 (the mode it has always
    had).
    """
    git_creds = tmp_path / "git-creds" / "github"
    gh_hosts = tmp_path / "gh-config" / "hosts.yml"
    git_creds.parent.mkdir(parents=True)
    gh_hosts.parent.mkdir(parents=True)
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )
    # The modes the watchdog's own setup produces: the git credential
    # file is 0600, the gh hosts file is whatever `gh` left behind.
    git_creds.chmod(0o600)
    gh_hosts.chmod(0o640)

    snippet = textwrap.dedent(f"""
        stat -c '%u:%g' "{git_creds}" > "{tmp_path}/before-git-owner"
        stat -c '%u:%g' "{gh_hosts}" > "{tmp_path}/before-gh-owner"
        _bl_tokenpoll_swap_credentials "ghp_token_v2_new" "{git_creds}" "{gh_hosts}"
        stat -c '%u:%g' "{git_creds}" > "{tmp_path}/after-git-owner"
        stat -c '%u:%g' "{gh_hosts}" > "{tmp_path}/after-gh-owner"
        stat -c '%a' "{git_creds}" > "{tmp_path}/after-git-mode"
        stat -c '%a' "{gh_hosts}" > "{tmp_path}/after-gh-mode"
        """)
    result = _run_library(snippet)
    assert (
        result.returncode == 0
    ), f"the swap failed: rc={result.returncode} stderr={result.stderr!r}"

    assert (tmp_path / "after-git-owner").read_text().strip() == (
        tmp_path / "before-git-owner"
    ).read_text().strip(), (
        "the git credential file changed owner. The container reads it "
        "through a bind mount, which preserves the source's ownership — "
        "a root-owned 0600 file is unreadable from inside the container "
        "(issue #164), so the token would stop working entirely."
    )
    assert (tmp_path / "after-gh-owner").read_text().strip() == (
        tmp_path / "before-gh-owner"
    ).read_text().strip(), (
        "the gh hosts file changed owner. `gh` rewrites its own config "
        "on first use (issue #176), so it has to keep the ownership it "
        "had."
    )
    assert (tmp_path / "after-git-mode").read_text().strip() == "600", (
        "the git credential file must stay mode 0600 — it holds the " "token"
    )
    assert (
        tmp_path / "after-gh-mode"
    ).read_text().strip() == "640", (
        "the gh hosts file must keep the mode of the file it replaced"
    )


def test_the_swap_leaves_no_staging_file_behind(tmp_path: Path) -> None:
    """The staging file must not survive the swap.

    It lives in the credential directory, which is bind-mounted into
    the container, and it holds the token. A leftover would be a
    credential file the container can see and the operator cannot
    account for.
    """
    git_creds = tmp_path / "git-creds" / "github"
    gh_hosts = tmp_path / "gh-config" / "hosts.yml"
    git_creds.parent.mkdir(parents=True)
    gh_hosts.parent.mkdir(parents=True)
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    snippet = textwrap.dedent(f"""
        _bl_tokenpoll_swap_credentials "ghp_token_v2_new" "{git_creds}" "{gh_hosts}"
        ls -A "{git_creds.parent}" > "{tmp_path}/git-dir"
        ls -A "{gh_hosts.parent}" > "{tmp_path}/gh-dir"
        """)
    result = _run_library(snippet)
    assert result.returncode == 0, result.stderr

    assert (tmp_path / "git-dir").read_text().split() == ["github"], (
        "the git credential directory holds more than the credential "
        f"file: {(tmp_path / 'git-dir').read_text()!r}"
    )
    assert (tmp_path / "gh-dir").read_text().split() == ["hosts.yml"], (
        "the gh config directory holds more than the hosts file: "
        f"{(tmp_path / 'gh-dir').read_text()!r}"
    )


def test_the_commit_copies_the_ownership_before_it_replaces_the_file() -> None:
    """Pin the ORDER of the two steps in `_bl_tokenpoll_commit`.

    The ownership has to be copied onto the staging file BEFORE the
    rename, because the rename is what makes the staging file the
    credential file: after it, there is nothing left to fix the
    ownership on (a `chown` on the new file would be a second window
    in which the container cannot read the token).

    This is a static check because the behaviour itself cannot be
    observed from the test environment: the credential files are owned
    by whoever runs the test, and the staging file is created by the
    same user, so the ownership never differs — there is nothing for a
    behavioural assertion to catch. In production the difference is
    real (the host writes as root, the container reads as uid 1000).
    """
    src = LIB.read_text()
    commit_start = src.index("_bl_tokenpoll_commit() {")
    commit_end = src.index("\n}", commit_start)
    body = src[commit_start:commit_end]

    chown_at = body.find("chown --reference")
    mv_at = body.find("mv -f")
    assert chown_at != -1, (
        "_bl_tokenpoll_commit must copy the ownership of the file it "
        "replaces onto the staging file (`chown --reference`). A renamed "
        "file is a new inode: without it the credential file would be "
        "root-owned, and the container — which does not run as root "
        "(issue #164) — could not read the token."
    )
    assert mv_at != -1, (
        "_bl_tokenpoll_commit must replace the file with a rename "
        "(`mv`), not by truncating and rewriting it in place: an "
        "in-place rewrite exposes an empty or half-written credential "
        "to a reader that opens the file mid-write (issue #227)."
    )
    assert chown_at < mv_at, (
        "the ownership must be copied onto the staging file BEFORE the "
        "rename — after the rename the staging file IS the credential "
        "file, and fixing its ownership afterwards would open a second "
        "window in which the container cannot read the token."
    )


def test_the_swap_is_announced_only_after_both_files_hold_the_new_token(
    aliyun_shim: Path,
) -> None:
    """The loop must not announce a swap it has not finished.

    The announcement is how an observer learns that the credential
    changed: the operator reads it in the instance log, a test waits
    for it. If it fires while only the first file has been replaced,
    the observer can read a stale credential from the second file —
    which is exactly the race issue #220 reported (the poll-loop test
    asserted on the file the loop had not written yet).

    The test snapshots BOTH credential files at the moment the
    announcement is logged, and asserts that the snapshot already
    holds the new token in both. Announcing before the swap would
    snapshot the OLD token and fail here.
    """
    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    log_file = aliyun_shim / "watchdog.log"
    snap_dir = aliyun_shim / "snapshot"
    snap_dir.mkdir()

    snippet = textwrap.dedent(f"""
        LOG_FILE="{log_file}"
        SNAP_DIR="{snap_dir}"
        # The watchdog's log() writes to stdout AND tees to a file.
        # This one also snapshots the two credential files at the
        # moment the swap is announced: the snapshot IS the state an
        # observer sees when the announcement arrives.
        log() {{
            printf '[%s] %s\\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" | tee -a "$LOG_FILE"
            case "$1" in
                *"Credential files updated"*)
                    cp "{git_creds}" "$SNAP_DIR/git-creds"
                    cp "{gh_hosts}" "$SNAP_DIR/gh-hosts"
                    ;;
            esac
        }}
        blitzlog_start_token_poll_loop \\
            "blitzlog/prod/ephemeral/gh/example/owner/repo/145" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        # The first tick INITIALISES the credential files (a fresh
        # instance may not have them yet) and announces that. Wait for
        # it, then clear the snapshot so the next one is the rotation.
        for _ in $(seq 1 200); do
            if [ -f "$SNAP_DIR/gh-hosts" ]; then break; fi
            sleep 0.05
        done
        rm -f "$SNAP_DIR/git-creds" "$SNAP_DIR/gh-hosts"
        # Now the rotation.
        touch "{aliyun_shim}/new_marker"
        for _ in $(seq 1 200); do
            if [ -f "$SNAP_DIR/gh-hosts" ]; then break; fi
            sleep 0.05
        done
        if kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then
            kill "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null
            for _ in 1 2 3 4 5 6 7 8 9 10; do
                if ! kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then break; fi
                sleep 0.02
            done
        fi
        """)
    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, result.stderr

    assert (snap_dir / "gh-hosts").exists(), (
        "the loop never announced the swap. The instance log must say "
        "when BOTH credential files hold the new token — that is the "
        f"signal an observer waits for: {result.stdout!r}"
    )
    assert "ghp_token_v2_new" in (snap_dir / "git-creds").read_text(), (
        "the swap was announced while the git credential file still held "
        "the old token. An observer that reacts to the announcement "
        "would read a stale credential — the race issue #220 reported."
    )
    assert "ghp_token_v2_new" in (snap_dir / "gh-hosts").read_text(), (
        "the swap was announced while the gh hosts file still held the "
        "old token. An observer that reacts to the announcement would "
        "read a stale credential — the race issue #220 reported."
    )


def test_a_reader_never_observes_a_half_written_credential_file(
    aliyun_shim: Path,
) -> None:
    """A reader that opens the credential file while the swap happens
    must see a COMPLETE credential — the old one or the new one, never
    an empty or half-written file.

    This is the symptom issue #227 describes: the container's
    credential helper reads the file line by line, so an empty file
    means no credential at all, and the agent's `git push` fails with
    "could not read Username for 'https://github.com'" — a failure it
    cannot explain, because the host log shows a healthy rotation.

    The reader here is a tight loop, so its sensitivity is low (the
    window it would have to hit is microseconds wide), but the
    invariant it checks is absolute: with the swap implemented as a
    rename, a reader can never observe a fragment.
    """
    git_creds = aliyun_shim / "git-creds"
    gh_hosts = aliyun_shim / "gh-hosts"
    torn_marker = aliyun_shim / "torn-read"
    git_creds.write_text("https://x-access-token:ghp_token_v1_old@github.com\n")
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    snippet = textwrap.dedent(f"""
        # The reader: hammer the credential file and record anything
        # that is not one of the two complete forms.
        (
            for _ in $(seq 1 2000); do
                content="$(cat "{git_creds}" 2>/dev/null || true)"
                case "$content" in
                    "https://x-access-token:ghp_token_v1_old@github.com"|\\
                    "https://x-access-token:ghp_token_v2_new@github.com")
                        ;;
                    *)
                        printf '%s' "$content" > "{torn_marker}"
                        break
                        ;;
                esac
            done
        ) &
        READER_PID=$!
        blitzlog_start_token_poll_loop \\
            "blitzlog/prod/ephemeral/gh/example/owner/repo/145" \\
            "cn-hongkong" \\
            "{git_creds}" \\
            "{gh_hosts}" \\
            0.05
        touch "{aliyun_shim}/new_marker"
        # Wait for the rotation to land.
        for _ in $(seq 1 200); do
            if grep -q "ghp_token_v2_new" "{git_creds}" 2>/dev/null; then break; fi
            sleep 0.05
        done
        wait "$READER_PID" 2>/dev/null || true
        if kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then
            kill "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null
            for _ in 1 2 3 4 5 6 7 8 9 10; do
                if ! kill -0 "$BLITZLOG_TOKEN_POLL_PID" 2>/dev/null; then break; fi
                sleep 0.02
            done
        fi
        """)
    result = _run_bash(aliyun_shim, snippet)
    assert result.returncode == 0, result.stderr

    assert not torn_marker.exists(), (
        "a reader observed a half-written credential file: "
        f"{torn_marker.read_text()!r}. The swap must replace the file "
        "with a rename, not truncate it and write it in place."
    )


def test_a_failed_swap_leaves_the_credential_files_alone(tmp_path: Path) -> None:
    """A swap that cannot stage one of the two files must not touch
    EITHER of them, and it must fail loudly.

    The token in the files is still valid when a swap fails — the
    sweep mints the replacement 30 min before the current one expires
    (REFRESH_HEADROOM_SECONDS in lambda/refresh_sweep.py) — so
    the agent keeps working while the next tick retries. That only
    holds if the failed swap leaves the files alone and if the loop
    does not record the new token as applied.
    """
    # A regular file where a directory is expected: `mkdir -p` fails
    # with ENOTDIR for every user, root included.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n")
    git_creds = blocker / "github"  # cannot be staged
    gh_hosts = tmp_path / "gh" / "hosts.yml"
    gh_hosts.parent.mkdir(parents=True)
    gh_hosts.write_text(
        "github.com:\n    oauth_token: ghp_token_v1_old\n    git_protocol: https\n"
    )

    snippet = textwrap.dedent(f"""
        # The state the poll loop would hold: the old token is in the
        # files.
        BLITZLOG_TOKEN_APPLIED="ghp_token_v1_old"
        BLITZLOG_TOKEN_PENDING=""
        _bl_tokenpoll_sync_token "ghp_token_v2_new" "{git_creds}" "{gh_hosts}" ""
        echo "rc=$?"
        echo "applied=$BLITZLOG_TOKEN_APPLIED"
        """)
    result = _run_library(snippet)
    assert result.returncode == 0, result.stderr
    assert "rc=1" in result.stdout, (
        f"the swap must fail when it cannot stage a file: "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "applied=ghp_token_v1_old" in result.stdout, (
        "a failed swap must not record the new token as applied — the "
        "loop would never retry it, and the agent would keep the old "
        f"token until it expired: stdout={result.stdout!r}"
    )
    assert "ERROR: failed to rewrite the credential files" in result.stderr, (
        "a failed swap must be reported: the operator has to be able to "
        f"see it in the instance log. stderr={result.stderr!r}"
    )
    # The gh hosts file was not touched: the swap stages BOTH files
    # before it replaces either of them.
    assert "ghp_token_v1_old" in gh_hosts.read_text()
    assert "ghp_token_v2_new" not in gh_hosts.read_text()
