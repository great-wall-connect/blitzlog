"""Invariants of the OpenCode 2 migration (issue #218).

OpenCode 2 is a breaking rewrite of the plugin API, the config shape
and the server API. Every one of those breaks SILENTLY where it
matters most: a V1 plugin does not load, a V1 config key is ignored,
and a V1 endpoint answers 404. The agent then runs — it just has no
idle heartbeat, no autosave, no session archive, no shutdown tool.

So the contract is asserted at the source level, on every file that
crosses the V1/V2 boundary. The image's smoke test covers the same
ground at runtime (it asks the server which plugins it loaded); these
tests are the cheap gate that runs on every push.
"""

import os
import re
import unittest

from test_plugins import (
    IDLE_WATCHDOG_PLUGIN_JS,
    LOG_LIB_JS,
    PERIODIC_AUTOSAVE_PLUGIN_JS,
    SESSION_ARCHIVE_PLUGIN_JS,
    SHELL_LIB_JS,
    SHUTDOWN_TOOL_JS,
    SPOT_WATCHDOG_PLUGIN_JS,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_DIR = os.path.join(REPO_ROOT, "packages", "images", "agent")
ENTRYPOINT = os.path.join(AGENT_DIR, "entrypoint.sh")
DOCKERFILE = os.path.join(AGENT_DIR, "Dockerfile")
SMOKE_TEST = os.path.join(AGENT_DIR, "smoke-test.sh")
INSTALLER = os.path.join(AGENT_DIR, "install-opencode-plugins.sh")
SHUTDOWN_HELPER = os.path.join(AGENT_DIR, "assisted-shutdown.sh")
PERMISSION_E2E_TEST = os.path.join(AGENT_DIR, "permission-e2e-test.sh")
WATCHDOGS = (
    os.path.join(
        REPO_ROOT, "infra", "aws", "packer", "scripts-docker-ubuntu", "watchdog.sh"
    ),
    os.path.join(
        REPO_ROOT, "infra", "alicloud", "packer", "scripts-ecs-ubuntu", "watchdog.sh"
    ),
)
LAMBDA_SCRIPTS = (
    os.path.join(REPO_ROOT, "lambda", "scripts", "aws", "assisted.py"),
    os.path.join(REPO_ROOT, "lambda", "scripts", "aws", "autonomous.py"),
    os.path.join(REPO_ROOT, "lambda", "scripts", "alicloud", "assisted.py"),
    os.path.join(REPO_ROOT, "lambda", "scripts", "alicloud", "autonomous.py"),
)

ALL_PLUGINS = {
    "idle_watchdog": IDLE_WATCHDOG_PLUGIN_JS,
    "periodic_autosave": PERIODIC_AUTOSAVE_PLUGIN_JS,
    "session_archive": SESSION_ARCHIVE_PLUGIN_JS,
    "spot_watchdog": SPOT_WATCHDOG_PLUGIN_JS,
    "shutdown": SHUTDOWN_TOOL_JS,
}


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


class TestImageCarriesOpenCode2(unittest.TestCase):
    """The image must ship V2 — and pin it."""

    @classmethod
    def setUpClass(cls):
        cls.dockerfile = _read(DOCKERFILE)

    def test_the_v1_package_is_gone(self):
        """`opencode-ai` is the V1 package; V2 lives in `@opencode/cli`.
        The V1 package was never republished under a 2.x tag, so an
        unpinned `opencode-ai@latest` silently stays on V1 — and the V1
        plugins keep loading, which is exactly what makes the drift
        invisible."""
        self.assertNotIn(
            "opencode-ai@",
            self.dockerfile,
            "the image must not install the V1 opencode-ai package",
        )
        self.assertIn("@opencode/cli@", self.dockerfile)

    def test_the_version_is_pinned(self):
        """The plugin API is a breaking rewrite between major versions.
        `latest` would swap the API out from under the plugins, and they
        would stop loading — silently."""
        match = re.search(
            r"^ARG OPENCODE_VERSION=(\S+)$", self.dockerfile, re.MULTILINE
        )
        self.assertIsNotNone(match, "the image must declare OPENCODE_VERSION")
        self.assertNotEqual(
            match.group(1),
            "latest",
            "the OpenCode version must be pinned — an unpinned major "
            "version breaks the plugin API without any error",
        )

    def test_the_smoke_test_demands_v2(self):
        smoke = _read(SMOKE_TEST)
        self.assertIn(
            "2.*",
            smoke,
            "the smoke test must assert the CLI is OpenCode 2 — a V1 CLI "
            "loads none of the plugins and says nothing about it",
        )


class TestPluginsUseTheV2PluginApi(unittest.TestCase):
    """A V1 plugin implementation does not run under V2 at all."""

    def test_every_plugin_default_exports_a_definition(self):
        for name, source in ALL_PLUGINS.items():
            self.assertIn(
                "export default",
                source,
                f"the {name} plugin must default-export its definition — "
                "V2 discovers plugins by their default export",
            )
            self.assertIn(
                'id: "blitzlog.',
                source,
                f"the {name} plugin needs a stable id — V2 identifies " "plugins by it",
            )
            self.assertIn(
                "setup(ctx)",
                source,
                f"the {name} plugin must register through setup(ctx) — "
                "that is where V2 hands a plugin its context",
            )

    def test_no_plugin_uses_the_v1_context(self):
        for name, source in ALL_PLUGINS.items():
            self.assertNotIn(
                "client.app.log",
                source,
                f"the {name} plugin must not call client.app.log — V2's "
                "plugin context has no client",
            )
            self.assertNotIn(
                "{ $, client",
                source,
                f"the {name} plugin must not destructure the V1 context",
            )

    def test_the_event_payload_is_read_from_data(self):
        """V1 carried the session id in `event.properties`; V2 carries it
        in `event.data`. Reading the old field yields undefined."""
        for name, source in ALL_PLUGINS.items():
            self.assertNotIn(
                "event?.properties?.sessionID",
                source,
                f"the {name} plugin must not read the V1 event payload",
            )

    def test_the_shell_helper_replaces_the_bun_dollar(self):
        """V2's plugin context has no `$`. The plugins own their process
        API now."""
        self.assertIn(
            "node:child_process",
            SHELL_LIB_JS,
            "the shell helper must use node:child_process — V2 removed the "
            "Bun `$` from the plugin context",
        )
        for name, source in ALL_PLUGINS.items():
            self.assertNotIn(
                "Bun.$",
                source,
                f"the {name} plugin must not use Bun.$ — it is not part of "
                "the V2 plugin context",
            )

    def test_the_logger_writes_to_the_host_visible_log(self):
        """The host's watchdog greps /var/log/blitzlog/opencode.log for
        provider errors. Plugin messages belong there too."""
        self.assertIn(
            "/var/log/blitzlog/opencode.log",
            LOG_LIB_JS,
            "the plugin logger must write to the log file the host reads",
        )

    def test_the_session_export_uses_the_v2_command(self):
        """V2 moved the export under the session subcommand."""
        self.assertIn("opencode session export", _read(SHUTDOWN_HELPER))

    def test_the_shutdown_tool_returns_a_structured_result(self):
        """A V2 tool returns `{content: ...}`. A bare string is
        rejected by the client with "t is not an Object" — the tool
        runs, the assistant sees a failure, and the instance never
        stops."""
        self.assertIn(
            "content:",
            SHUTDOWN_TOOL_JS,
            "the shutdown tool must return {content: ...} — V2 rejects a "
            "bare string, and the failure looks like a broken tool",
        )
        self.assertNotRegex(
            SHUTDOWN_TOOL_JS,
            r"return\s+\(\s*`",
            "the tool must not return a bare string",
        )


class TestThePluginsReactToTheEventsV2ActuallyEmits(unittest.TestCase):
    """The events that end a turn.

    V1 keyed the idle timers and the session archive on
    `session.idle`. OpenCode 2 does not emit it when a turn ends — the
    session's execution events do. A plugin that keys on `session.idle`
    alone loads fine, is listed as active, and never fires: the idle
    ping, the idle autosave and the session archive all silently stop
    happening, and the agent looks perfectly healthy.
    """

    EXECUTION_EVENTS = (
        "session.execution.succeeded",
        "session.execution.failed",
        "session.execution.interrupted",
    )

    def test_the_idle_timers_key_on_the_execution_events(self):
        for event in self.EXECUTION_EVENTS:
            self.assertIn(
                event,
                IDLE_WATCHDOG_PLUGIN_JS,
                f"the idle watchdog must react to {event!r} — that is how "
                "OpenCode 2 says a turn ended",
            )

    def test_the_session_archive_keys_on_the_execution_events(self):
        for event in self.EXECUTION_EVENTS:
            self.assertIn(
                event,
                SESSION_ARCHIVE_PLUGIN_JS,
                f"the session archive must react to {event!r} — without it "
                "the transcript is never written",
            )

    def test_the_plugins_claim_a_session_once(self):
        """OpenCode 2 loads a global plugin once per LOCATION, and the
        server boots two of them (the service's own location and the
        session's). Both instances see the same events, so without a
        claim the user gets two idle pings and the autosave branch is
        written twice — the two writes racing on the branch ref."""
        for name, source in ALL_PLUGINS.items():
            if name == "shutdown":
                continue  # the tool has no session of its own
            self.assertIn(
                "makeSessionClaim",
                source,
                f"the {name} plugin must claim the session it acts on — two "
                "instances of a global plugin see the same session",
            )


class TestTheSessionArchiveIsActuallyWritten(unittest.TestCase):
    """The transcript is the operator's recovery artifact.

    `opencode session list` is scoped to the PROJECT, and the project
    is the repository the agent worked in. The shutdown helper does not
    run there by default — the plugin's cwd is the opencode service's
    (the agent's HOME) and the host's `docker exec` cwd is /workspace —
    so the list comes back empty, the session is never found, and the
    archive is never written. (Under OpenCode 1 the server ran from the
    repository, which is why this used to work.)
    """

    @classmethod
    def setUpClass(cls):
        cls.helper = _read(SHUTDOWN_HELPER)

    def test_the_session_is_listed_in_the_repository(self):
        self.assertIn(
            'REPO_DIR="${_SHUTDOWN_REPO_DIR:-/workspace/repo}"',
            self.helper,
            "the helper must know which directory the session belongs to",
        )
        self.assertRegex(
            self.helper,
            r'cd "\$REPO_DIR"[^\n]*\n[^\n]*opencode session list',
            "the session list must run in the repository — it is "
            "project-scoped, and the helper's own cwd is not the project",
        )

    def test_the_export_runs_in_the_repository_too(self):
        self.assertRegex(
            self.helper,
            r'cd "\$REPO_DIR"[^\n]*\n[^\n]*opencode session export',
            "the export must run in the repository as well",
        )

    """The gap this issue was filed for: loading is not working."""

    def test_the_e2e_script_ships_with_the_image_sources(self):
        script = os.path.join(AGENT_DIR, "plugin-e2e-test.sh")
        self.assertTrue(
            os.path.exists(script),
            "the plugin end-to-end script must exist — the smoke test "
            "cannot tell a loaded plugin from a working one",
        )

    def test_ci_runs_it(self):
        workflow = _read(
            os.path.join(REPO_ROOT, ".github", "workflows", "docker-images.yml")
        )
        self.assertIn(
            "plugin-e2e-test.sh",
            workflow,
            "CI must run the plugin end-to-end check — it is the only thing "
            "that catches a plugin that loads but never fires",
        )


class TestEntrypointRunsAgainstTheService(unittest.TestCase):
    """The agent talks to the V2 background service, not a foreground
    `opencode serve`."""

    @classmethod
    def setUpClass(cls):
        cls.text = _read(ENTRYPOINT)

    def test_the_service_is_started_and_stopped(self):
        self.assertIn(
            "opencode service start",
            self.text,
            "the entrypoint must start the OpenCode service",
        )
        self.assertIn(
            "opencode service stop",
            self.text,
            "the entrypoint must stop the service on shutdown — it is a "
            "daemon that outlives the shell otherwise",
        )

    def test_the_foreground_server_is_gone(self):
        self.assertNotIn(
            "opencode serve --hostname",
            self.text,
            "the foreground `opencode serve` is replaced by the service",
        )

    def test_the_service_is_configured_before_it_starts(self):
        """Every `service set` STOPS a running service, so the settings
        have to be applied before the start."""
        start = self.text.index("start_opencode_service() {")
        body = self.text[start : self.text.index("\n}", start)]
        set_at = body.index("opencode service set password")
        start_at = body.index("opencode service start")
        self.assertLess(
            set_at,
            start_at,
            "the service's password must be set before it starts — every "
            "`service set` stops a running service",
        )

    def test_the_readiness_probe_uses_the_discovered_url(self):
        self.assertIn(
            '"$SERVICE_URL/api/info"',
            self.text,
            "the readiness probe must target the URL the service reported",
        )

    def test_the_run_is_gated_on_the_plugins_being_loaded(self):
        """The plugin list is the server's own view of what it loaded,
        and a plugin that fails to load is silent. The agent would then
        run without its idle heartbeat (so the host's idle deadline
        fires under a working agent), its autosave, its session archive
        and its shutdown tool — while looking perfectly healthy."""
        self.assertIn(
            "/api/plugin",
            self.text,
            "the entrypoint must ask the server which plugins it loaded",
        )
        for plugin in ALL_PLUGINS:
            self.assertIn(
                f"blitzlog.{plugin.replace('_', '-')}",
                self.text,
                f"the readiness gate must expect the {plugin} plugin — a "
                "gate that checks nothing is worse than no gate",
            )
        self.assertIn(
            "FATAL",
            self.text,
            "a missing plugin must fail the run loudly, not degrade it " "silently",
        )

    def test_the_authentication_uses_the_v2_username(self):
        """V2 dropped OPENCODE_SERVER_USERNAME: the username is always
        "opencode"."""
        self.assertIn(
            '-u "opencode:${OPENCODE_SERVER_PASSWORD}"',
            self.text,
            "the server's Basic auth username is always 'opencode' in V2",
        )
        self.assertNotIn(
            "OPENCODE_SERVER_USERNAME=agent",
            self.text,
            "the V1 username must not survive the migration",
        )

    def test_no_port_literal_survives(self):
        """The port is the service's choice. Nothing outside the container
        can reach it — no port is published — so a literal in the
        codebase is only a chance to be wrong."""
        for path in (ENTRYPOINT, SMOKE_TEST, INSTALLER, SHUTDOWN_HELPER):
            with self.subTest(path=os.path.basename(path)):
                self.assertNotIn(
                    "4096",
                    _read(path),
                    "the OpenCode port is the service's choice — the "
                    "codebase must not carry a port literal",
                )

    def test_the_bot_is_told_it_speaks_v2(self):
        """The telegram bot needs OPENCODE_SERVER_VERSION=v2 to use the
        V2 API at all, and it must point at the URL the service
        reported rather than at a default."""
        self.assertIn("OPENCODE_SERVER_VERSION=v2", self.text)
        self.assertIn("OPENCODE_SERVER_MODE=service", self.text)
        self.assertIn("OPENCODE_API_URL=%s", self.text)
        self.assertIn("OPENCODE_SERVER_USERNAME=opencode", self.text)


class TestGeneratedConfigIsV2Native(unittest.TestCase):
    """The config must use the V2 shapes, or the keys are ignored."""

    @classmethod
    def setUpClass(cls):
        cls.text = _read(ENTRYPOINT)

    def test_no_v1_only_keys(self):
        for key in ('"agent":', '"provider":', '"options":', '"permission":'):
            with self.subTest(key=key):
                self.assertNotIn(
                    key,
                    self.text,
                    f"{key} is a V1 config key — V2 ignores it (agents, "
                    "providers, settings, permissions)",
                )

    def test_the_v2_keys_are_present(self):
        for key in ('"agents":', '"providers":', '"settings":', '"permissions":'):
            with self.subTest(key=key):
                self.assertIn(key, self.text)

    def test_the_permissions_are_explicit(self):
        """V2's base policy asks about `.env` reads. The agent runs
        unattended, where a question nobody can answer is a lost run —
        so the posture is stated rather than inherited."""
        self.assertIn(
            '"action": "shell", "resource": "*", "effect": "allow"', self.text
        )
        self.assertIn(
            '"action": "question", "resource": "*", "effect": "deny"', self.text
        )


class TestThePermissionPolicyIsProvenAtRuntime(unittest.TestCase):
    """The permission policy has to hold at runtime, not only in the
    source (issue #250).

    A permission with no rule resolves to `ask`, and an unattended run
    has nobody to answer it: the CLI auto-rejects the tool call, the
    agent loses its path, and the run ends having changed nothing.
    The end-to-end test is what proves the scratch space is usable —
    the model writes a file under /tmp, reads it back and downloads
    one, and the run must not ask for a permission at any point.
    """

    @classmethod
    def setUpClass(cls):
        cls.script = _read(PERMISSION_E2E_TEST)
        cls.workflow = _read(
            os.path.join(REPO_ROOT, ".github", "workflows", "docker-images.yml")
        )

    def test_the_script_ships_with_the_image_sources(self):
        self.assertTrue(
            os.path.exists(PERMISSION_E2E_TEST),
            "the permission end-to-end script must exist — the config "
            "test can only prove what the entrypoint renders, not that "
            "the agent can use it",
        )

    def test_ci_runs_it(self):
        self.assertIn(
            "permission-e2e-test.sh",
            self.workflow,
            "CI must run the permission end-to-end check — it is the only "
            "thing that catches a policy the agent cannot work under",
        )

    def test_the_permissions_come_from_the_entrypoint(self):
        """A copy would drift, and the test would then prove nothing
        about the image."""
        self.assertIn(
            "opencode_permissions",
            self.script,
            "the test must read the permissions out of the entrypoint",
        )
        self.assertNotIn(
            '"action": "external_directory"',
            self.script,
            "the test must not carry its own copy of the rules — it has "
            "to exercise the ones the image ships",
        )

    def test_it_asserts_that_nothing_was_asked(self):
        self.assertIn(
            "permission requested",
            self.script,
            "the test must fail when the run asks for a permission — that "
            "is the failure this issue is about",
        )

    def test_it_uses_the_scratch_space(self):
        """The write, the read and the download are the three calls the
        issue #241 run was refused."""
        for what in ("probe.txt", "downloaded.txt", "curl"):
            with self.subTest(what=what):
                self.assertIn(what, self.script)


class TestTheHostContractDroppedTheV1Username(unittest.TestCase):
    """The username crossed the host→container boundary for no reason:
    V2 does not read it."""

    def test_the_watchdogs_do_not_pass_it(self):
        for path in WATCHDOGS:
            with self.subTest(path=path):
                text = _read(path)
                self.assertNotIn(
                    'OPENCODE_SERVER_USERNAME="$OPENCODE_SERVER_USERNAME"',
                    text,
                    "the watchdog must not pass OPENCODE_SERVER_USERNAME — "
                    "V2's username is always 'opencode'",
                )

    def test_the_lambda_bootstrap_does_not_export_it(self):
        for path in LAMBDA_SCRIPTS:
            with self.subTest(path=path):
                self.assertNotIn(
                    'OPENCODE_SERVER_USERNAME="agent"',
                    _read(path),
                    "the lambda bootstrap must not export the V1 username",
                )


if __name__ == "__main__":
    unittest.main()
