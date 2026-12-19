"""Regression: a failed agent run must still run the watchdog cleanup.

The watchdog runs under `set -euo pipefail`. `sudo docker run ...` used
to be a plain command, so a non-zero exit — i.e. ANY failed agent run —
aborted the script at that line, before the cleanup block could:

  * upload the container + host logs to S3,
  * release the bot-pool lock (the next run for that bot was blocked),
  * delete the ephemeral SSM token parameter and its refresh schedule
    group,
  * terminate the EC2 instance (it kept burning spot capacity).

Observed on 2026-10-26 with agent exit code 100: the watchdog exited
100 with `blitzlog-agent.service` in `failed` state, the instance was
still running 45 minutes later, and the logs were never uploaded.

The fix captures the container's exit code explicitly
(`|| CONTAINER_EXIT=$?`) so errexit cannot skip the cleanup, and the
script still exits with the container's code at the very end.

This test parses watchdog.sh with simple regex — no AST magic, no
subprocess. It pins the guard, not the exact formatting.
"""

import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHDOG = os.path.join(REPO_ROOT, "infra/aws/packer/scripts-docker-ubuntu/watchdog.sh")

# The command that starts the agent container. Since issue #175 it
# lives in a `run_agent_container` function, so the `docker run` line
# itself is indented — the regex matches on the command, not the
# column it starts in.
DOCKER_RUN_RE = re.compile(r"^\s*sudo docker run --name blitzlog-agent")

# The line that INVOKES the container and captures its exit code.
CONTAINER_START_RE = re.compile(r"^\s*run_agent_container \|\| CONTAINER_EXIT=\$\?")


def _read():
    with open(WATCHDOG, encoding="utf-8") as handle:
        return handle.read()


def _logical_lines(source):
    """Join shell line continuations so a multi-line command is one string."""
    lines = []
    buffer = ""
    for raw in source.splitlines():
        stripped = raw.strip()
        if buffer:
            buffer += " " + stripped
        else:
            buffer = stripped
        if buffer.endswith("\\"):
            buffer = buffer[:-1].rstrip()
            continue
        lines.append(buffer)
        buffer = ""
    if buffer:
        lines.append(buffer)
    return lines


class TestWatchdogRunsCleanupAfterAFailedRun(unittest.TestCase):
    def setUp(self):
        self.source = _read()
        self.lines = _logical_lines(self.source)

    def _docker_run_line(self):
        for line in self.lines:
            if DOCKER_RUN_RE.match(line):
                return line
        self.fail(
            "the watchdog no longer starts the agent container with "
            "`sudo docker run --name blitzlog-agent` — update this test"
        )

    def _container_start_line(self):
        """The line that starts the container and captures its exit code.

        Since issue #175 the `docker run` lives in a
        `run_agent_container` function, so the exit code is captured at
        the call site.
        """
        for line in self.lines:
            if CONTAINER_START_RE.match(line):
                return line
        self.fail(
            "the watchdog no longer starts the agent container with "
            "`run_agent_container || CONTAINER_EXIT=$?` — update this test"
        )

    def test_docker_run_cannot_abort_the_watchdog(self):
        """`set -e` must not kill the watchdog when the container fails."""
        line = self._container_start_line()
        self.assertIn(
            "|| CONTAINER_EXIT=$?",
            line,
            "the container start must capture the container's exit code "
            "(`|| CONTAINER_EXIT=$?`). Under `set -euo pipefail` a plain "
            "failing `docker run` aborts the script before the "
            "cleanup block, so a failed agent run leaves the instance "
            "running, the bot-pool lock held and the logs un-uploaded.",
        )

    def test_container_exit_is_initialised_before_the_run(self):
        """`CONTAINER_EXIT` must be 0 when the container exits cleanly."""
        index = self.lines.index(self._docker_run_line())
        preceding = self.lines[:index]
        self.assertIn(
            "CONTAINER_EXIT=0",
            preceding,
            "CONTAINER_EXIT must be initialised to 0 before `docker run` — "
            "otherwise a successful run leaves it unset and `set -u` kills "
            "the watchdog in the cleanup block.",
        )

    def _cleanup_body(self):
        """The body of the `cleanup()` function (issue #222)."""
        match = re.search(
            r"^cleanup\(\) \{\n(.*?)\n\}\n", self.source, re.DOTALL | re.MULTILINE
        )
        self.assertIsNotNone(
            match,
            "watchdog.sh must define a `cleanup()` function — since issue "
            "#222 the cleanup is a function invoked from an EXIT trap, not "
            "top-level code that only runs when the watchdog reaches the "
            "bottom of the script.",
        )
        return match.group(1)

    def test_cleanup_is_invoked_from_an_exit_trap(self):
        """Every exit path must run the cleanup — not only a failed
        `docker run`.

        Before issue #222 the cleanup was plain top-level code at the end
        of the script, so a `set -u` abort before `docker run` (the
        2026-12-19 run: a missing OPENCODE_BASE_URL) uploaded no logs,
        left the bot-pool lock held and never terminated the instance.
        """
        self.assertRegex(
            self.source,
            r"(?m)^trap cleanup EXIT$",
            "watchdog.sh must arm `trap cleanup EXIT` — an EXIT trap is "
            "what makes the cleanup run on the failure paths too.",
        )

    def test_the_trap_is_armed_before_the_container_starts(self):
        """A trap armed after `docker run` would still miss every early
        exit, which is the failure this pins."""
        trap_index = self.source.index("trap cleanup EXIT")
        run_index = self.source.index("sudo docker run --name blitzlog-agent")
        self.assertLess(
            trap_index,
            run_index,
            "`trap cleanup EXIT` must be armed before the container is "
            "started; otherwise a failure between the two still strands "
            "the instance.",
        )

    def test_cleanup_covers_every_teardown_step(self):
        """The cleanup must still do all five teardown steps."""
        body = self._cleanup_body()
        for anchor in (
            "blitzlog_s3_put",  # log + session-artifact upload
            "bot-pool-locks/",  # bot-pool lock release
            "delete-parameter",  # ephemeral SSM token teardown
            "delete-schedule-group",  # token-refresh chain teardown
            "terminate-instances",  # instance teardown
        ):
            self.assertIn(
                anchor,
                body,
                f"the cleanup step {anchor!r} must live in the `cleanup()` "
                "function — it is the only thing that stops a failed run "
                "from leaking the instance, the lock and the token",
            )

    def test_cleanup_tears_down_the_instance_last(self):
        """Terminating the instance is the last thing the cleanup does:
        every AWS call after it can fail because the instance is going
        away."""
        body = self._cleanup_body()
        # The command forms, not the bare verbs: a comment in the
        # cleanup mentions `terminate-instances` before the real call.
        self.assertLess(
            body.index("aws scheduler delete-schedule-group"),
            body.index("aws ec2 terminate-instances"),
            "the schedule-group delete must run before terminate-instances",
        )
        self.assertLess(
            body.index("aws ssm delete-parameter"),
            body.index("aws ec2 terminate-instances"),
            "the SSM token delete must run before terminate-instances",
        )

    def test_cleanup_is_idempotent_and_nounset_safe(self):
        """The trap also fires on the paths that never reached the
        container, so the body must survive unset vars and must not run
        twice."""
        body = self._cleanup_body()
        self.assertIn(
            "CLEANUP_DONE",
            body,
            "the cleanup must guard against running twice (the normal "
            "path exits through the same trap).",
        )
        self.assertIn(
            "set +eu",
            body,
            "the cleanup must disable errexit AND nounset: a failed start "
            "leaves exactly the vars the teardown needs unset, and the "
            "terminate at the end must still happen.",
        )

    def test_watchdog_exits_with_the_container_exit_code(self):
        self.assertIn(
            'exit "$CONTAINER_EXIT"',
            self.source,
            "the watchdog must exit with the container's exit code after "
            "the cleanup has run",
        )


if __name__ == "__main__":
    unittest.main()
