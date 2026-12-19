"""The idle-watchdog plugin: the agent-activity heartbeat.

The host's idle deadline reads `/workspace/.activity` — a file this
plugin refreshes while a session is ACTIVE and stops refreshing when
the session goes idle. Without it the host cannot tell "the agent is
busy" from "the agent has been quiet for an hour", and the deadline
would either fire under a working agent or never fire at all.

The plugin's intervals are configurable so the host can own the
deadline, but the DEFAULTS are the values the plugin has always used:
a container that sets none of them behaves exactly as it did before.
That matters because the agent image is shared between the AWS and the
Alicloud AMIs, and the AWS side has no host deadline yet (issue #200).

These are static checks on the plugin source. The plugin runs inside
opencode, which is not available here, so the assertions are about the
contract the host depends on — the path, the write, and the defaults —
rather than about a running session.
"""

import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_PLUGIN = os.path.join(
    REPO_ROOT,
    "packages/images/agent/opencode/plugins/idle_watchdog.js",
)


def _read() -> str:
    with open(_PLUGIN, encoding="utf-8") as handle:
        return handle.read()


class TestIdleWatchdogHeartbeat(unittest.TestCase):
    """The heartbeat the host's idle deadline reads."""

    @classmethod
    def setUpClass(cls):
        cls.source = _read()

    def test_the_heartbeat_has_its_own_file(self):
        """Not `.idle`: the host creates `.idle` before the container
        starts, so its mtime cannot distinguish "the agent is busy"
        from "the plugin has never run" — and a stale `.idle` would fire
        the deadline during the container's bootstrap. `.activity` only
        exists once the plugin has written it, so "no file" means "no
        idle deadline yet"."""
        self.assertIn(
            'const ACTIVITY_PATH = "/workspace/.activity";',
            self.source,
            "the heartbeat must live in its own file — /workspace/.idle "
            "is created before the container starts and cannot carry the "
            "signal",
        )

    def test_the_heartbeat_is_refreshed_on_activity(self):
        """The heartbeat must be refreshed when the agent produces
        output — that is the only signal the host has that the agent is
        still working.

        Issue #218: OpenCode 2 has no `message.part.updated` event. The
        heartbeat keys on the events a turn actually emits, so the list
        is asserted here: a port that kept the V1 name would compile,
        load, and never fire — and the host's idle deadline would fire
        under a working agent.
        """
        for event in (
            "session.step.started",
            "session.text.delta",
            "session.tool.called",
            "session.tool.progress",
            "session.reasoning.delta",
        ):
            self.assertIn(
                event,
                self.source,
                f"the activity events must include {event!r} — it is one of "
                "the events OpenCode 2 emits while the agent is working",
            )
        self.assertIsNotNone(
            re.search(
                r"ACTIVITY_EVENTS\.has\(event\.type\).*?await touchActivity\(\)",
                self.source,
                re.DOTALL,
            ),
            "the heartbeat must be refreshed when the agent produces "
            "output — that is the only signal the host has that the "
            "agent is still working",
        )

    def test_the_v1_event_name_is_gone(self):
        """`message.part.updated` does not exist in OpenCode 2. Leaving
        it in the activity set is how the heartbeat silently stops."""
        self.assertNotIn(
            '"message.part.updated"',
            self.source,
            "OpenCode 2 has no message.part.updated event — the activity "
            "set must use the V2 names",
        )

    def test_the_session_id_comes_from_the_v2_payload(self):
        """The event payload moved: V1 carried `properties.sessionID`,
        V2 carries `data.sessionID`. Reading the old field yields
        undefined, and every timer would fire without a session."""
        self.assertIn(
            "event?.data?.sessionID",
            self.source,
            "the session id must come from event.data — OpenCode 2 moved "
            "it out of event.properties",
        )
        self.assertNotIn(
            "event?.properties?.sessionID",
            self.source,
            "event.properties is the V1 payload shape",
        )

    def test_the_heartbeat_carries_the_timestamp(self):
        self.assertIn(
            "String(now)",
            self.source,
            "the heartbeat must carry the epoch milliseconds of the last "
            "activity, so the host does not depend on a bind mount's "
            "mtime",
        )

    def test_the_heartbeat_is_written_atomically(self):
        """A plain write truncates the file first, and the host polls
        it — a reader that caught the file between the truncate and the
        write would see an empty heartbeat, which reads as "the agent
        has been silent since the beginning of time" and would fire the
        idle deadline under a working agent."""
        self.assertIn(
            "rename",
            self.source,
            "the heartbeat must be written to a sibling and renamed into "
            "place — a truncate-then-write leaves a window the host can "
            "read as an empty heartbeat",
        )

    def test_the_heartbeat_write_is_throttled(self):
        """The agent streams many message parts per response and the
        deadline is measured in hours — writing on every part would be
        pure noise."""
        self.assertIn(
            "ACTIVITY_WRITE_INTERVAL_MS",
            self.source,
            "the heartbeat write must be throttled",
        )


class TestIdleWatchdogIntervalsAreConfigurable(unittest.TestCase):
    """The host can drive the plugin's timers — and the defaults do not
    move."""

    @classmethod
    def setUpClass(cls):
        cls.source = _read()

    def test_the_defaults_are_unchanged(self):
        """The agent image is shared with the AWS path, which has no host
        deadline yet (issue #200). A container that sets none of these
        must behave exactly as it did before."""
        for name, default in (
            ("BLITZLOG_IDLE_AUTOSAVE_MINUTES", "5"),
            ("BLITZLOG_IDLE_PING_MINUTES", "35"),
            ("BLITZLOG_IDLE_SHUTDOWN_MINUTES", "180"),
        ):
            self.assertRegex(
                self.source,
                rf'envMinutes\("{name}",\s*{default}\)',
                f"{name} must default to {default} — the value the plugin "
                "has always used",
            )

    def test_the_host_can_switch_the_plugins_own_timer_off(self):
        """The host owns the deadline on the Alicloud path, so the
        plugin's own timer is disabled there. Two timers racing would
        send the user two Telegram notices for one shutdown."""
        self.assertRegex(
            self.source,
            r"if \(SHUTDOWN_MINUTES > 0\) \{\s*\n\s*shutdownTimer = setTimeout",
            "the plugin's shutdown timer must be conditional — 0 means the "
            "host owns the deadline",
        )

    def test_the_ping_message_is_computed_from_the_deadline(self):
        """The message used to promise "~2h25m" while the timer was
        three hours off — it lied by 35 minutes on every run."""
        self.assertNotIn(
            "2h25m",
            self.source,
            "the idle ping must not hard-code a remaining time — the "
            "deadline it names depends on the configuration",
        )
        self.assertIn(
            "DEADLINE_MINUTES",
            self.source,
            "the ping must compute the remaining time from the deadline "
            "that is actually in force",
        )

    def test_the_host_deadline_is_used_when_the_plugin_timer_is_off(self):
        self.assertIn(
            "HOST_DEADLINE_MINUTES",
            self.source,
            "the plugin must be able to report the HOST's deadline — it "
            "is the one in force when the plugin's own timer is off",
        )


class TestIdleWatchdogStillShutsDownItself(unittest.TestCase):
    """The plugin's own shutdown path is unchanged — it still converges
    on the single `/workspace/.shutdown` sentinel."""

    @classmethod
    def setUpClass(cls):
        cls.source = _read()

    def test_the_plugin_shutdown_still_runs_the_helper(self):
        self.assertIn(
            "assisted-shutdown.sh",
            self.source,
            "the plugin's idle shutdown must still go through "
            "assisted-shutdown.sh — it is what archives the session and "
            "touches the sentinel the host watches",
        )

    def test_the_autosave_and_ping_timers_are_kept(self):
        for timer in ("autosaveTimer", "pingTimer"):
            self.assertIn(
                timer,
                self.source,
                f"{timer} must be kept — the idle checkpoint commit and "
                "the 'I am idle' notice are not the host's job",
            )

    def test_the_plugin_never_writes_the_shutdown_sentinel_itself(self):
        """One sentinel, one writer. The sentinel is what the host's
        watcher polls, so a second writer would mean a second SIGTERM
        path."""
        self.assertNotRegex(
            self.source,
            r"writeFile\(\s*[\"']/workspace/\.shutdown",
            "the plugin must not write the shutdown sentinel — "
            "assisted-shutdown.sh owns it",
        )


if __name__ == "__main__":
    unittest.main()
