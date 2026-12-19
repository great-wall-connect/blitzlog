"""The container-side shutdown helper must always signal the host.

`/workspace/.shutdown` is the single signal the host's watchdog polls.
It is what turns "the agent decided to stop" into "the container is
stopped, the artifacts are uploaded and the instance is released".

The failure this pins is a SILENT one. Everything in the helper is
best-effort — an opencode call that fails, a session that cannot be
listed — and a failure in any of it used to abort the script BEFORE the
sentinel was written. The agent then reported a successful shutdown
and nothing happened: the watcher never saw the sentinel, the container
kept running, and the instance kept billing.

The tests run the real script against a fake `opencode` on PATH, with
`/workspace` redirected into a temp directory.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "packages/images/agent/assisted-shutdown.sh")
TOOL = os.path.join(REPO_ROOT, "packages/images/agent/opencode/plugins/shutdown.js")


def _write_fake_opencode(directory: str, body: str) -> None:
    """A fake `opencode` CLI on PATH."""
    path = os.path.join(directory, "opencode")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


class TestAssistedShutdownAlwaysSignalsTheHost(unittest.TestCase):
    """The sentinel must be written on every path out of the script."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="blitzlog-shutdown-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

        self.workspace = os.path.join(self.tmp, "workspace")
        os.makedirs(os.path.join(self.workspace, ".blitzlog"))
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)

        # The real script, with /workspace pointed at the temp dir.
        with open(SCRIPT, encoding="utf-8") as handle:
            source = handle.read()
        self.script = os.path.join(self.tmp, "assisted-shutdown.sh")
        with open(self.script, "w", encoding="utf-8") as handle:
            handle.write(source.replace("/workspace", self.workspace))

    def _run(self, **env):
        environ = dict(os.environ)
        environ["PATH"] = f"{self.bin}:{environ['PATH']}"
        environ["_SHUTDOWN_CLI_TIMEOUT"] = "2"
        # The Telegram notify must not fire in a test.
        environ.pop("TELEGRAM_BOT_TOKEN", None)
        environ.pop("TELEGRAM_USER_ID", None)
        environ.update(env)
        return subprocess.run(
            ["bash", self.script],
            capture_output=True,
            check=False,
            text=True,
            env=environ,
            timeout=60,
        )

    @property
    def sentinel(self):
        return os.path.join(self.workspace, ".shutdown")

    def test_the_sentinel_is_written_on_the_normal_path(self):
        _write_fake_opencode(
            self.bin,
            "#!/bin/bash\n"
            'if [ "$1" = "session" ] && [ "$2" = "list" ]; then echo \'[{"id":"ses_test"}]\'; fi\n'
            'if [ "$1" = "session" ] && [ "$2" = "export" ]; then echo \'{"messages":[]}\'; fi\n',
        )
        result = self._run()
        self.assertTrue(
            os.path.exists(self.sentinel),
            f"the host was never told to stop the agent: {result.stdout}{result.stderr}",
        )

    def test_the_session_is_archived_when_the_cli_works(self):
        _write_fake_opencode(
            self.bin,
            "#!/bin/bash\n"
            'if [ "$1" = "session" ] && [ "$2" = "list" ]; then echo \'[{"id":"ses_test"}]\'; fi\n'
            'if [ "$1" = "session" ] && [ "$2" = "export" ]; then echo \'{"messages":[]}\'; fi\n',
        )
        self._run()
        archive = os.path.join(
            self.workspace, ".blitzlog", "session-archive-ses_test.json"
        )
        self.assertTrue(
            os.path.exists(archive),
            "the session archive is the whole point of the helper — it is "
            "what the host uploads for the audit trail",
        )
        metadata = os.path.join(self.workspace, ".blitzlog", "metadata.json")
        self.assertTrue(os.path.exists(metadata), "metadata.json must be written")
        with open(metadata, encoding="utf-8") as handle:
            self.assertIn("ses_test", handle.read())

    def test_the_sentinel_is_written_even_when_the_cli_fails(self):
        """The opencode CLI can be unreachable — the server may already
        be gone. The shutdown must still reach the host."""
        _write_fake_opencode(self.bin, "#!/bin/bash\nexit 1\n")
        result = self._run()
        self.assertTrue(
            os.path.exists(self.sentinel),
            "a failing opencode CLI must not strand the run — the host "
            f"was never told to stop the agent: {result.stdout}{result.stderr}",
        )

    def test_a_wedged_cli_cannot_hold_the_shutdown_hostage(self):
        """The CLI talks to the running server. If it wedges, the helper
        must not hang forever — the sentinel is written on exit, and
        without it the instance bills until the platform reclaims it."""
        _write_fake_opencode(self.bin, "#!/bin/bash\nsleep 600\n")
        self._run()
        self.assertTrue(
            os.path.exists(self.sentinel),
            "a hung opencode CLI must not stop the shutdown — the helper "
            "has to be bounded by a timeout",
        )

    def test_the_shutdown_reason_reaches_the_metadata(self):
        _write_fake_opencode(
            self.bin,
            "#!/bin/bash\n"
            'if [ "$1" = "session" ] && [ "$2" = "list" ]; then echo \'[{"id":"ses_test"}]\'; fi\n'
            'if [ "$1" = "session" ] && [ "$2" = "export" ]; then echo \'{"messages":[]}\'; fi\n',
        )
        self._run(_SHUTDOWN_REASON="run_length_cap")
        metadata = os.path.join(self.workspace, ".blitzlog", "metadata.json")
        with open(metadata, encoding="utf-8") as handle:
            self.assertIn(
                "run_length_cap",
                handle.read(),
                "the reason must reach metadata.json so the operator can "
                "tell which deadline fired",
            )


class TestAssistedShutdownSource(unittest.TestCase):
    """Static checks on the helper's shape."""

    @classmethod
    def setUpClass(cls):
        with open(SCRIPT, encoding="utf-8") as handle:
            cls.source = handle.read()

    def test_the_sentinel_is_written_from_a_trap(self):
        self.assertIn(
            "trap signal_shutdown EXIT",
            self.source,
            "the sentinel must be written from an EXIT trap — as the last "
            "line of the script, a failure in any earlier step would "
            "strand the run",
        )

    def test_the_cli_calls_are_bounded(self):
        self.assertIn(
            'CLI_TIMEOUT="${_SHUTDOWN_CLI_TIMEOUT:-30}"',
            self.source,
            "the opencode CLI calls must be bounded by a timeout — it "
            "talks to the running server and can wedge",
        )
        self.assertEqual(
            self.source.count('timeout "$CLI_TIMEOUT" opencode'),
            2,
            "both the session list and the session export must be bounded",
        )

    def test_the_helper_does_not_claim_the_aws_cleanup(self):
        """The container has no credentials; the host does the upload
        and the instance release."""
        for pattern in ("aws ", "ossutil", "aliyun "):
            self.assertNotIn(
                pattern,
                self.source,
                f"the container-side helper must not call {pattern!r} — "
                "the host owns every cloud call",
            )


class TestShutdownToolReportsTheOutcome(unittest.TestCase):
    """The tool the agent calls must not claim a shutdown it cannot
    vouch for."""

    @classmethod
    def setUpClass(cls):
        with open(TOOL, encoding="utf-8") as handle:
            cls.source = handle.read()

    def test_a_failed_helper_is_reported(self):
        self.assertIn(
            "catch (e)",
            self.source,
            "a helper that exits non-zero must be reported to the agent, "
            "not swallowed into a cheerful 'Shutdown signal sent'",
        )
        self.assertIn(
            "Shutdown FAILED",
            self.source,
            "the failure message must say the host was NOT told to stop " "the agent",
        )

    def test_the_tool_reports_whether_the_session_was_archived(self):
        """The helper's archive step is best-effort — the shutdown must
        proceed even when the opencode CLI is unreachable — so a
        successful exit does not by itself mean the session was saved.
        The agent (and the user) is told which it was."""
        self.assertIn(
            "session-archive-*.json",
            self.source,
            "the tool must check whether the archive was actually written",
        )
        self.assertIn(
            "NO session archive was produced",
            self.source,
            "the tool must say so when the archive is missing",
        )


if __name__ == "__main__":
    unittest.main()
