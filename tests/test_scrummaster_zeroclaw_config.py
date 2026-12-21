"""Static analysis of the shared Scrummaster assets (issue #230).

The child issues (#136-#142, #162) were written against an ASSUMED
ZeroClaw config schema. The upstream image proved to be a shell-less
rootfs whose real schema differs from that assumption in a dozen places
- see packages/scrummaster/README.md for the evidence.

These tests are the regression net for that correction. They read the
rendered template as text and assert that it stays on the schema the
pinned binary (v0.8.6) actually accepts, and that it does not drift
back onto the invalid keys.

They need no AWS credentials, no Terraform, no Packer and no Docker.
"""

import re
import unittest
from pathlib import Path
from typing import ClassVar

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRUM = REPO_ROOT / "packages" / "scrummaster"
TEMPLATE = SCRUM / "zeroclaw" / "config.toml.tftpl"
README = SCRUM / "README.md"

# The keys the v0.8.6 binary rejects or ignores. Each one is a real
# mistake from the original issue bodies, kept here so a future edit
# cannot reintroduce it.
INVALID_KEYS = {
    # `minimax` is a first-class typed slot; there is no `openai_compat`.
    "openai_compat": "minimax is a typed slot: [providers.models.minimax.<alias>]",
    # No such field - the key is a secret field or a schema-mirror env var.
    "api_key_env": "there is no api_key_env field",
    # The system prompt is SOUL.md / AGENTS.md in the agent workspace.
    "system_prompt_file": "the persona is SOUL.md / AGENTS.md, not a config field",
    # Telegram has no config allow-list; authorization is a /bind handshake.
    "allowed_user_ids": "Telegram authorization is the /bind pairing handshake",
    # The plugin CLI does not exist.
    "plugin install": "there is no `zeroclaw plugin` subcommand",
    # SOPs are cron jobs, not a config section with a cron field.
    "sop.morning_briefing": "scheduled briefings are [cron.<alias>]",
    # There is no `zeroclaw sop run`.
    "sop run": "there is no `zeroclaw sop run` subcommand",
    # No `zeroclaw --config <file>`.
    "--config /": "the config path is set with ZEROCLAW_CONFIG_DIR",
    # The daemon flag does not exist.
    "daemon --config": "there is no `daemon --config` flag",
    # Policy moved to [risk_profiles.<alias>].
    "allowed_directories": "there is no [security] allowed_directories",
    "tool_receipts": "there is no [security] tool_receipts",
    # Memory is a dotted storage reference.
    "memory_backend": "memory.backend is a dotted <backend>.<alias> reference",
    "memory_path": "the path lives on the storage instance, not on the agent",
}


def _strip_comments(text: str) -> str:
    """Drop the comment lines from a TOML document.

    The template's comments deliberately NAME the invalid keys - "there is
    no `api_key_env` field" - so a naive substring search over the whole
    file would flag the explanation. The check has to look at what the
    daemon actually parses.
    """
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


class TestScrummasterSharedAssetsExist(unittest.TestCase):
    """The shared assets exist, and the template is the canonical one."""

    def test_template_exists(self):
        self.assertTrue(
            TEMPLATE.exists(),
            f"missing the validated config template: {TEMPLATE}",
        )

    def test_readme_exists(self):
        self.assertTrue(
            README.exists(),
            f"missing the verified-surface document: {README}",
        )

    def test_template_is_a_terraform_template(self):
        self.assertEqual(
            TEMPLATE.suffix,
            ".tftpl",
            "the config must be a Terraform template so the per-user values "
            "are substituted at apply time, not baked into the repo",
        )


class TestTemplateUsesTheValidatedSchema(unittest.TestCase):
    """The template stays on the schema the pinned binary accepts."""

    @classmethod
    def setUpClass(cls):
        cls.text = TEMPLATE.read_text()
        # The daemon parses the file, not the comments around it.
        cls.parsed = _strip_comments(cls.text)

    def _assert_matches(self, pattern, msg):
        self.assertIsNotNone(
            re.search(pattern, self.parsed, re.MULTILINE),
            f"{msg} (pattern: {pattern})",
        )

    def test_no_invalid_keys(self):
        for key, why in INVALID_KEYS.items():
            self.assertNotIn(
                key,
                self.parsed,
                f"config.toml.tftpl must not use {key!r} - {why}",
            )

    def test_schema_version_is_three(self):
        """v0.8.6 supports schema_version 3.

        The published docs show 4 - that is `master`, and the binary
        rejects it outright ("config schema_version 4 is newer than this
        binary supports (3)"). The template must pin what the BINARY
        accepts, not what the docs advertise.
        """
        match = re.search(r"^schema_version\s*=\s*(\d+)", self.parsed, re.MULTILINE)
        self.assertIsNotNone(match, "config.toml.tftpl must set schema_version")
        self.assertEqual(
            match.group(1),
            "3",
            "the pinned image is v0.8.6, which supports schema_version 3; "
            "schema_version 4 comes from the master docs and is rejected",
        )

    def test_minimax_is_a_typed_slot(self):
        self._assert_matches(
            r"^\[providers\.models\.minimax\.\$\{alias\}\]",
            "the minimax provider must be configured as a typed slot",
        )
        self._assert_matches(
            r'^endpoint\s*=\s*"intl"',
            'minimax needs endpoint = "intl" to reach https://api.minimax.io/v1',
        )

    def test_no_api_key_in_the_template(self):
        """No secret is rendered into a file Terraform produces."""
        self.assertNotRegex(
            self.parsed,
            r"^\s*api_key\s*=",
            "the provider key must arrive as an environment variable, not be "
            "rendered into the config file",
        )

    def test_policy_is_a_risk_profile(self):
        self._assert_matches(
            r"^\[risk_profiles\.\$\{alias\}\]",
            "the autonomy level, the sandbox backend and the tool lists live "
            "under [risk_profiles.<alias>], not [security]",
        )
        self._assert_matches(
            r'^sandbox_backend\s*=\s*"landlock"',
            "the scrummaster runs inside a landlock sandbox",
        )

    def test_memory_is_a_storage_reference(self):
        self._assert_matches(
            r"^\[storage\.sqlite\.\$\{alias\}\]",
            "the sqlite memory backend is a named storage instance",
        )
        self._assert_matches(
            r'^backend\s*=\s*"sqlite\.\$\{alias\}"',
            "memory.backend is a dotted <backend>.<alias> reference",
        )

    def test_the_github_app_key_is_a_path_not_an_inline_pem(self):
        """The PEM is mounted read-only; it is never rendered into the config."""
        self._assert_matches(
            r'^private_key_path\s*=\s*"/etc/zeroclaw/\$\{login\}/app\.pem"',
            "the GitHub App private key is read from a mounted file",
        )
        self.assertNotRegex(
            self.parsed,
            r"-----BEGIN",
            "the private key must never be rendered into the config template",
        )

    def test_http_request_uses_an_env_backed_secret(self):
        """The dispatch token must not reach the model's context."""
        self._assert_matches(
            r"secrets\s*=\s*\{[^}]*\$\{[A-Z_]+\}[^}]*\}",
            "the http_request secret must be environment-backed "
            '("${DISPATCH_TOKEN}"), so the value is substituted at request '
            "time and never enters the tool arguments",
        )

    def test_the_agent_has_no_git_forge_tool(self):
        """`git_forge` is the whole GitHub API in one tool.

        The risk profile's allow-list is a list of TOOL NAMES, so it
        cannot narrow `git_forge` to "add a trigger label and nothing
        else" - the same tool can merge pull requests, close issues and
        approve reviews. The four-rule trigger-label carve-out is only
        worth anything if it is enforced in code, so the agent reaches
        GitHub through the host-side dispatch service instead.
        """
        allowed = re.search(
            r"^allowed_tools\s*=\s*\[(.*?)\]", self.parsed, re.MULTILINE | re.DOTALL
        )
        self.assertIsNotNone(allowed, "the risk profile must set allowed_tools")
        tools = [t.strip().strip('"') for t in allowed.group(1).split(",")]
        self.assertNotIn(
            "git_forge",
            tools,
            "git_forge exposes merge/close/delete/approve as well as "
            "label.add; the agent must reach GitHub through the host-side "
            "dispatch service so the carve-out is enforced in code",
        )
        self.assertIn(
            "http_request",
            tools,
            "the agent needs http_request to reach the dispatch service",
        )


class TestRenderedTemplateIsValidToml(unittest.TestCase):
    """The rendered template parses.

    The template is only ever seen by the daemon after Terraform has
    interpolated it, so a syntax error in the template body - or a
    mis-escaped `${` - would not surface until apply time. Rendering it
    here and parsing it with `tomllib` catches that in CI, with no
    Docker and no ZeroClaw binary.
    """

    # A stand-in for the per-user values Terraform supplies.
    VARS: ClassVar[dict[str, str]] = {
        "alias": "daniel_sarosi_gwc",
        "login": "daniel-sarosi-gwc",
        "minimax_model": "MiniMax-M3",
        "minimax_context_window": "1000000",
        "github_app_id": "123456",
        "github_installation_id": "789012",
        "github_repos_json": '["great-wall-connect/blitzlog"]',
        "telegram_bot_token": "0000000000:FAKE",
        "dispatch_host": "dispatch.internal:8080",
    }

    @classmethod
    def setUpClass(cls):
        raw = TEMPLATE.read_text()
        # Terraform's escape for a literal `${` is `$${`.
        raw = raw.replace("$${", "\x00")
        cls.rendered = re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
            lambda m: cls.VARS.get(m.group(1), m.group(0)),
            raw,
        ).replace("\x00", "${")

    def test_rendered_template_parses(self):
        try:
            import tomllib
        except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
            self.skipTest("tomllib needs Python 3.11+")

        try:
            parsed = tomllib.loads(self.rendered)
        except tomllib.TOMLDecodeError as exc:
            self.fail(f"the rendered template is not valid TOML: {exc}")

        self.assertEqual(parsed["schema_version"], 3)

    def test_no_unrendered_terraform_variables_survive(self):
        """Every `${...}` in the output is one ZeroClaw reads, not Terraform's.

        The only `${...}` the rendered file may contain is the
        environment-backed secret reference - anything else means a
        template variable was left un-interpolated.
        """
        leftovers = set(re.findall(r"\$\{([^}]*)\}", _strip_comments(self.rendered)))
        self.assertEqual(
            leftovers,
            {"DISPATCH_TOKEN"},
            f"un-rendered template variables survived: {sorted(leftovers)}",
        )

    def test_secret_reference_is_env_backed(self):
        """The dispatch secret stays a reference, never a literal."""
        self.assertIn('"${DISPATCH_TOKEN}"', self.rendered)
        self.assertNotIn("DISPATCH_TOKEN =", self.rendered)

    def test_rendered_agent_and_channels_are_wired(self):
        try:
            import tomllib
        except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
            self.skipTest("tomllib needs Python 3.11+")

        parsed = tomllib.loads(self.rendered)
        alias = self.VARS["alias"]

        agent = parsed["agents"][alias]
        self.assertEqual(agent["model_provider"], f"minimax.{alias}")
        self.assertEqual(agent["risk_profile"], alias)
        self.assertIn(f"telegram.{alias}", agent["channels"])

        git = parsed["channels"]["git"]["git"]
        self.assertTrue(git["enabled"])
        self.assertEqual(git["provider"], "github")
        self.assertEqual(
            git["private_key_path"],
            f"/etc/zeroclaw/{self.VARS['login']}/app.pem",
        )

        self.assertEqual(
            parsed["memory"]["backend"],
            f"sqlite.{alias}",
        )
        self.assertEqual(
            parsed["http_request"]["secrets"],
            {"dispatch": "${DISPATCH_TOKEN}"},
        )


class TestReadmeRecordsTheVerifiedSurface(unittest.TestCase):
    """The findings document keeps the evidence.

    The value of issue #230 is the correction, and the correction is
    only useful while it is written down where the next implementer
    will look.
    """

    @classmethod
    def setUpClass(cls):
        cls.text = README.read_text()

    def test_records_the_schema_version_correction(self):
        self.assertIn(
            "schema_version",
            self.text,
            "the README must record the schema_version correction",
        )

    def test_records_the_shell_less_image(self):
        self.assertIn(
            "no shell",
            self.text.lower(),
            "the README must record that the image has no shell or CLI tools",
        )

    def test_records_the_native_git_forge_tool(self):
        self.assertIn(
            "git_forge",
            self.text,
            "the README must record the native GitHub tool that replaces `gh`",
        )

    def test_records_the_github_app_channel(self):
        self.assertIn(
            "channels.git",
            self.text,
            "the README must record that ZeroClaw's git channel owns the "
            "installation-token lifecycle",
        )


if __name__ == "__main__":
    unittest.main()
