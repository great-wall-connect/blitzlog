"""Behavioural: a watchdog that cannot start must say why, and must not
strand the instance.

Issue #222. The failure that motivated it (2026-12-19, issue #201) was
invisible from the outside: the watchdog aborted on a bare
`OPENCODE_BASE_URL: unbound variable` before `docker run`, so no agent
started, no logs were uploaded, the Telegram bot-pool lock stayed held,
and the EC2 instance was never terminated.

This test runs the REAL
`infra/aws/packer/scripts-docker-ubuntu/watchdog.sh` in a sandbox: the
absolute paths it hardcodes are rewritten into a temp dir, and `curl`,
`docker`, `aws`, `iptables`, `openssl`, `sudo` and `chown` are stubbed
on PATH so nothing on the host is touched. Every rewrite must apply —
the test fails loudly otherwise — so it cannot silently stop exercising
the real script.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WATCHDOG = REPO_ROOT / "infra/aws/packer/scripts-docker-ubuntu/watchdog.sh"

# Absolute paths the watchdog hardcodes -> sandbox equivalents. Order
# matters only in that a longer path must not be rewritten by a shorter
# prefix; none of these is a prefix of another.
PATH_REWRITES = [
    ("/root/blitzlog.env", "{sandbox}/root-blitzlog.env"),
    ("/etc/blitzlog.env", "{sandbox}/etc-blitzlog.env"),
    ("/usr/local/bin/blitzlog_uploader.sh", "{sandbox}/uploader.sh"),
    ("/usr/local/bin/blitzlog_token_poll.sh", "{sandbox}/poll.sh"),
    ("/usr/local/bin/container-hardening.env", "{sandbox}/hardening.env"),
    ("/var/log/backend-bootstrap.log", "{sandbox}/backend-bootstrap.log"),
    ("/var/log/blitzlog", "{sandbox}/var-log-blitzlog"),
    ("/workspace", "{sandbox}/workspace"),
]

# The env file the CURRENT bootstrap writes. `opencode_base_url` is
# deliberately NOT here for the optional-var scenario; see below.
ENV_FILE = """\
MODE="assisted"
ISSUE_NUMBER="201"
REPO="great-wall-connect/blitzlog"
BLITZLOG_ENV="prod"
S3_LOGS_BUCKET="gwc-blitzlog-agent-logs"
SESSION_ARCHIVE_BUCKET="gwc-blitzlog-agent-logs"
SESSION_ARCHIVE_PREFIX="prod/great-wall-connect/blitzlog/issue/201"
S3_LOG_PREFIX="prod/great-wall-connect/blitzlog/issue/201"
OPENCODE_API_KEY="sk-test"
OPENCODE_MODEL="minimax-coding-plan/MiniMax-M3.1-Flash"
OPENCODE_PROMPT=""
OPENCODE_API_KEY_SSM_PARAM="/blitzlog/prod/opencode/api-key"
LOCAL_LLM_ENDPOINT=""
LOCAL_LLM_MODEL=""
LOCAL_LLM_API_KEY=""
LOCAL_LLM_FALLBACK="closed"
TAILSCALE_AUTH_KEY=""
OPENCODE_SERVER_USERNAME="agent"
OPENCODE_SERVER_PASSWORD=""
TELEGRAM_BOT_TOKEN="123:abc"
TELEGRAM_USER_ID="42"
TELEGRAM_BOT_NAME="bot"
TELEGRAM_SENDER_LOGIN="daniel-sarosi-gwc"
GIT_AUTHOR_NAME="Daniel Sarosi"
GIT_AUTHOR_EMAIL="daniel@example.com"
STT_MODEL="base.en"
STT_LANGUAGE="en"
"""

STUBS = {
    # The three IMDS calls the watchdog makes before anything else. The
    # document case must come BEFORE the instance-id one: the URL
    # `/dynamic/instance-identity/document` contains the substring
    # `instance-id`.
    "curl": """#!/bin/sh
case "$*" in
    *api/token*) printf 'fake-imds-token' ;;
    *instance-identity/document*) printf '{"region": "ap-east-1"}' ;;
    *meta-data/instance-id*) printf 'i-0123456789abcdef0' ;;
    *) printf '' ;;
esac
""",
    # `sudo docker ...` must reach the docker stub, not the real one.
    "sudo": """#!/bin/sh
exec "$@"
""",
    "docker": """#!/bin/sh
printf 'docker %s\\n' "$*" >> "$BLITZLOG_SANDBOX_CALLS"
exit "${BLITZLOG_FAKE_DOCKER_EXIT:-0}"
""",
    "aws": """#!/bin/sh
printf 'aws %s\\n' "$*" >> "$BLITZLOG_SANDBOX_CALLS"
exit 0
""",
    "iptables": """#!/bin/sh
exit 0
""",
    "openssl": """#!/bin/sh
printf '0123456789abcdef0123456789abcdef'
""",
    # The real chown would fail for an unprivileged test user.
    "chown": """#!/bin/sh
exit 0
""",
}

UPLOADER = """\
_bl_uploader_log() { printf '[uploader] %s\\n' "$1" >> "$BLITZLOG_SANDBOX_CALLS"; }
blitzlog_s3_put() {
    printf 's3_put %s %s %s\\n' "$1" "$2" "$3" >> "$BLITZLOG_SANDBOX_CALLS"
    return 0
}
blitzlog_s3_rm() {
    printf 's3_rm %s %s\\n' "$1" "$2" >> "$BLITZLOG_SANDBOX_CALLS"
    return 0
}
blitzlog_s3_get() { return 0; }
blitzlog_s3_ls() { return 1; }
"""

POLL_LIB = """\
_bl_tokenpoll_write_git_creds() { :; }
_bl_tokenpoll_write_gh_hosts_yml() { :; }
blitzlog_start_token_poll_loop() { :; }
"""

HARDENING = """\
BLITZLOG_HARDENING_FLAGS="--cap-drop=ALL"
BLITZLOG_TAILSCALE_FLAGS=""
BLITZLOG_TMPFS_MOUNTS=""
BLITZLOG_CONTAINER_UID=1000
BLITZLOG_CONTAINER_GID=1000
BLITZLOG_CONTAINER_HOME=/home/blitzlog
"""

ROOT_ENV = """\
AGENT_IMAGE_REPO="ghcr.io/great-wall-connect/blitzlog-agent"
AGENT_IMAGE_TAG="sandbox"
"""


class WatchdogSandbox:
    """One temp dir with the rewritten watchdog, the stubs and the libs."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="blitzlog-watchdog-"))
        (self.tmp / "bin").mkdir()
        (self.tmp / "workspace" / ".blitzlog").mkdir(parents=True)
        (self.tmp / "var-log-blitzlog").mkdir()
        self.calls = self.tmp / "calls.log"
        self.calls.touch()

        for name, body in STUBS.items():
            path = self.tmp / "bin" / name
            path.write_text(body)
            path.chmod(0o755)

        (self.tmp / "uploader.sh").write_text(UPLOADER)
        (self.tmp / "poll.sh").write_text(POLL_LIB)
        (self.tmp / "hardening.env").write_text(HARDENING)
        (self.tmp / "root-blitzlog.env").write_text(ROOT_ENV)

        source = WATCHDOG.read_text()
        for old, new in PATH_REWRITES:
            self.assert_rewritable(source, old)
            source = source.replace(old, new.format(sandbox=self.tmp))
        self.script = self.tmp / "watchdog.sh"
        self.script.write_text(source)

    @staticmethod
    def assert_rewritable(source, old):
        if old not in source:
            raise AssertionError(
                f"watchdog.sh no longer references {old!r} — update "
                "PATH_REWRITES in this test, or the sandbox has stopped "
                "exercising the real script."
            )

    def write_env_file(self, body=ENV_FILE):
        (self.tmp / "etc-blitzlog.env").write_text(body)

    def run(self, **env_overrides):
        env = dict(os.environ)
        env["PATH"] = f"{self.tmp / 'bin'}:{env['PATH']}"
        env["BLITZLOG_SANDBOX_CALLS"] = str(self.calls)
        env["BLITZLOG_ENV_FILE_WAIT_SECS"] = "1"
        env.update(env_overrides)
        proc = subprocess.run(
            ["bash", str(self.script)],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )
        return proc, proc.stdout + proc.stderr, self.calls.read_text()


class TestWatchdogFailedStart(unittest.TestCase):
    def setUp(self):
        self.sandbox = WatchdogSandbox()

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.sandbox.tmp)], check=False)

    def test_missing_optional_var_does_not_kill_the_run(self):
        """The 2026-12-19 failure: a bootstrap that does not write
        OPENCODE_BASE_URL must not abort the watchdog.

        The run has to reach `docker run` (the agent starts), the
        missing var has to be reported by name, and the cleanup has to
        run.
        """
        self.sandbox.write_env_file(ENV_FILE)  # no OPENCODE_BASE_URL line
        proc, output, calls = self.sandbox.run()

        self.assertNotIn(
            "unbound variable",
            output,
            "a missing optional var must not abort the watchdog:\n" + output,
        )
        self.assertNotIn(
            "command not found",
            output,
            "the heredoc must not execute a comment (issue #222):\n" + output,
        )
        self.assertIn(
            "WARNING:",
            output,
            "the missing var must be reported:\n" + output,
        )
        self.assertIn("OPENCODE_BASE_URL", output)
        self.assertIn(
            "docker run --name blitzlog-agent",
            calls,
            "the agent must still start when an OPTIONAL var is missing",
        )
        self.assertIn(
            "aws ec2 terminate-instances",
            calls,
            "the cleanup must terminate the instance",
        )
        self.assertEqual(proc.returncode, 0, output)

    def test_missing_required_var_fails_loudly_and_cleans_up(self):
        """A var the container cannot run without must fail BY NAME, and
        the failure must still clean up — no stranded instance, no held
        bot lock."""
        body = "\n".join(
            line
            for line in ENV_FILE.splitlines()
            if not line.startswith("OPENCODE_MODEL=")
        )
        self.sandbox.write_env_file(body + "\n")
        proc, output, calls = self.sandbox.run()

        self.assertNotEqual(proc.returncode, 0, output)
        self.assertIn(
            "does not define OPENCODE_MODEL",
            output,
            "the failure must name the var:\n" + output,
        )
        self.assertIn(
            "re-apply the Lambda",
            output,
            "the failure must say what to do about it:\n" + output,
        )
        self.assertNotIn(
            "docker run --name blitzlog-agent",
            calls,
            "the container must not start without a model",
        )
        self.assertIn(
            "aws ec2 terminate-instances",
            calls,
            "a failed start must still terminate the instance",
        )
        self.assertIn(
            "s3_rm gwc-blitzlog-agent-logs bot-pool-locks/",
            calls,
            "a failed start must still release the bot-pool lock",
        )

    def test_env_file_that_never_appears_terminates_the_instance(self):
        """The boot race (the unit is `systemctl enable`d) must not
        leave an instance running when the bootstrap never writes the
        env file."""
        proc, output, calls = self.sandbox.run()

        self.assertNotEqual(proc.returncode, 0, output)
        self.assertIn(
            "did not appear",
            output,
            "the timeout must say what it was waiting for:\n" + output,
        )
        self.assertIn(
            "aws ec2 terminate-instances",
            calls,
            "an instance with no env file must not be left running",
        )

    def test_a_failed_container_still_cleans_up(self):
        """The pre-existing guard (`run_agent_container ||
        CONTAINER_EXIT=$?`) still holds with the trap in place."""
        self.sandbox.write_env_file(ENV_FILE + 'OPENCODE_BASE_URL=""\n')
        proc, output, calls = self.sandbox.run(BLITZLOG_FAKE_DOCKER_EXIT="42")

        self.assertEqual(proc.returncode, 42, output)
        self.assertIn("aws ec2 terminate-instances", calls)


if __name__ == "__main__":
    unittest.main()
