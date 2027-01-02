"""The container's opencode.json rendering (issue #165).

Issue #165 adds a BYO / self-hosted endpoint: when the resolved
profile carries a `base_url`, the provider is a CUSTOM one and
opencode needs an explicit `models` map — without it opencode emits
`Model not found: <provider>/<id>` even when the endpoint is
reachable and the model exists.

These tests EXECUTE the entrypoint's `write_cloud_config` function
under `/bin/sh` (the container's shell — dash on python:3.12-slim)
and parse the JSON it writes. That is stronger than the string-level
checks in test_entrypoint_readiness.py: a heredoc that renders
malformed JSON fails here.
"""

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / "packages" / "images" / "agent" / "entrypoint.sh"


def _extract_write_cloud_config(text: str) -> str:
    """Return the `write_cloud_config` shell function.

    The function is bounded by its definition and the `if
    [ -n "${OPENCODE_CONFIG_JSON:-}" ]` block that follows it. The
    function's own heredocs contain a `}` at column 0 (the JSON
    document's closing brace), so a naive brace matcher would stop
    inside the heredoc — the anchors are used instead.
    """
    start = text.index("write_cloud_config() {")
    end = text.index('if [ -n "${OPENCODE_CONFIG_JSON:-}" ]; then')
    return text[start:end]


def _shell_value(value: str) -> str:
    """A value for a double-quoted shell string.

    The permissions array is JSON, so it carries double quotes of its
    own — the shell has to see them as part of the value.
    """
    for char in ("\\", '"', "$", "`"):
        value = value.replace(char, "\\" + char)
    return value


def render_config(function: str, **kwargs) -> dict:
    """Run `write_cloud_config` under /bin/sh and parse what it wrote.

    /bin/sh is the container's shell (dash on python:3.12-slim), so a
    heredoc that only works under bash fails here.
    """
    defaults = {
        "opencode_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
        "opencode_api_key": "sk-test-key",
        "opencode_base_url": "",
        "opencode_provider": "minimax-coding-plan",
        "opencode_model_id": "MiniMax-M3",
        "opencode_max_steps": "500",
        "agent_prompt": "",
        # The rendered config interpolates the permissions array; the
        # tests below assert the provider shape, not the permissions,
        # so an empty array is enough here.
        "opencode_permissions": "[]",
    }
    defaults.update(kwargs)
    with tempfile.TemporaryDirectory() as tmp:
        # The entrypoint writes the config under "$HOME/.config/opencode"
        # (the container's HOME is a tmpfs — see issue #164's
        # container hardening). Point HOME at the temp dir so the
        # test never touches the real one.
        home = Path(tmp) / "home"
        (home / ".config" / "opencode").mkdir(parents=True)
        script = f"""#!/bin/sh
set -eu
HOME="{home}"
export HOME
{function}
"""
        for name, value in defaults.items():
            script += f'{name}="{_shell_value(value)}"\n'
        script += "write_cloud_config\n"
        script += f"cat {home}/.config/opencode/opencode.json\n"
        result = subprocess.run(
            ["sh", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(f"write_cloud_config failed: {result.stderr}")
        return json.loads(result.stdout)


class TestCloudConfigRendering(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = ENTRYPOINT.read_text()
        cls.function = _extract_write_cloud_config(cls.text)

    def _render(self, **kwargs):
        """Run write_cloud_config under /bin/sh with the given
        variables and return the parsed opencode.json."""
        return render_config(self.function, **kwargs)

    def test_builtin_provider_has_no_base_url_or_models_map(self):
        """Without a base URL the provider is a built-in one: opencode
        resolves the model id from its own catalogue, so the rendered
        config stays exactly as it was before issue #165."""
        cfg = self._render()
        provider = cfg["providers"]["minimax-coding-plan"]
        self.assertEqual(provider["settings"], {"apiKey": "sk-test-key"})
        self.assertNotIn("baseURL", provider["settings"])
        self.assertNotIn("models", provider)
        self.assertEqual(cfg["model"], "minimax-coding-plan/MiniMax-M3.1-Flash")

    def test_byo_endpoint_renders_base_url_and_models_map(self):
        cfg = self._render(
            opencode_model="acme/llama",
            opencode_base_url="https://llm.internal/v1",
            opencode_provider="acme",
            opencode_model_id="llama",
        )
        provider = cfg["providers"]["acme"]
        self.assertEqual(
            provider["settings"],
            {"baseURL": "https://llm.internal/v1", "apiKey": "sk-test-key"},
        )
        # A custom provider needs the OpenAI-compatible runtime package:
        # opencode has no built-in catalogue entry for it.
        self.assertEqual(
            provider["package"], "@opencode/ai/providers/openai-compatible"
        )
        # The models map is REQUIRED for a custom provider — without
        # it opencode emits "Model not found: acme/llama".
        self.assertEqual(provider["models"], {"llama": {}})
        self.assertEqual(cfg["model"], "acme/llama")

    def test_models_map_key_is_everything_after_the_first_slash(self):
        """opencode parses the FIRST slash as the provider separator,
        so a model id that itself contains a slash is registered under
        the full remainder."""
        cfg = self._render(
            opencode_model="acme/qwen/qwen3.8-27b",
            opencode_base_url="https://llm.internal/v1",
            opencode_provider="acme",
            opencode_model_id="qwen/qwen3.8-27b",
        )
        self.assertEqual(cfg["providers"]["acme"]["models"], {"qwen/qwen3.8-27b": {}})

    def test_base_url_without_a_model_id_falls_back_to_the_plain_block(self):
        """A base URL with no resolvable provider/model must not emit a
        broken provider block."""
        cfg = self._render(
            opencode_model="llama",
            opencode_base_url="https://llm.internal/v1",
            opencode_provider="",
            opencode_model_id="",
        )
        self.assertNotIn("baseURL", cfg["providers"][""]["settings"])

    def test_the_assisted_cloud_fallback_uses_the_same_writer(self):
        """The fallback must not carry its own inline provider block:
        it has to render the resolved credential and the BYO
        baseURL + models map exactly like the initial config."""
        i = self.text.index("User chose cloud fallback")
        block = self.text[i : i + 1200]
        self.assertIn("write_cloud_config", block)
        # The old inline heredoc is gone.
        self.assertNotIn('cat > "$HOME/.config/opencode/opencode.jsonc"', block)
        # ...and so is the old direct use of the raw env var.
        self.assertNotIn('"apiKey": "${OPENCODE_API_KEY}"', self.text)

    def test_the_writer_is_posix_shell(self):
        """The entrypoint runs under dash on python:3.12-slim."""
        result = subprocess.run(
            ["sh", "-n", "-c", self.function],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class TestThePermissionPolicy(unittest.TestCase):
    """The permission policy the agent runs under (issue #250).

    An unattended run has nobody to answer a permission prompt, so
    every permission the agent can reach has to carry an explicit
    decision. A permission with no rule resolves to `ask`, and in
    autonomous mode the CLI auto-rejects the call: the agent loses
    the path it was working on and stops (issue #241 — a run that
    downloaded a signing certificate into /tmp was auto-rejected and
    then exited 0 having changed nothing).

    So the policy is asserted the way opencode applies it: the LAST
    matching rule wins, and an unmatched permission is `ask`.
    """

    @classmethod
    def setUpClass(cls):
        cls.text = ENTRYPOINT.read_text()
        cls.function = _extract_write_cloud_config(cls.text)
        cls.permissions = _extract_permissions(cls.text)

    def test_the_rendered_config_carries_the_policy(self):
        """The array the entrypoint defines is the array the config
        carries — a policy that is written down but never rendered
        is no policy at all."""
        rendered = render_config(
            self.function, opencode_permissions=json.dumps(self.permissions)
        )
        self.assertEqual(rendered["permissions"], self.permissions)

    def test_the_external_directory_decision_is_explicit(self):
        """The scratch space is allowed BY NAME.

        The container's /tmp is a tmpfs: it holds no host state and
        dies with the container, so allowing it costs nothing — and
        it is the one permission whose absence cost a whole run.
        """
        self.assertEqual(
            _evaluate(self.permissions, "external_directory", "/tmp/*"), "allow"
        )

    def test_the_external_directory_rule_is_narrow(self):
        """Not a blanket bypass.

        `--auto` (and its hidden `--yolo` / `--dangerously-skip-
        permissions` aliases) approves every permission that is not
        explicitly denied, which is broader than this needs and hides
        the rules that are still missing. The rule names the scratch
        space instead.
        """
        for rule in self.permissions:
            if rule["action"] != "external_directory":
                continue
            self.assertNotEqual(
                rule["resource"],
                "*",
                "the external_directory rule must name the scratch space, "
                "not every path — a blanket allow is the bypass this "
                "issue rejects",
            )
            self.assertTrue(
                rule["resource"].startswith("/tmp"),
                "the external_directory rule must cover the container's "
                f"scratch space, not {rule['resource']}",
            )

    def test_no_permission_is_left_to_the_unattended_ask(self):
        """Every permission the policy names has a decision.

        A permission with no rule is `ask`, and `ask` in an unattended
        run is an auto-rejected tool call. So the policy may never
        answer `ask`, and every (action, resource) it claims has to
        resolve to a decision.
        """
        for rule in self.permissions:
            self.assertNotEqual(
                rule["effect"],
                "ask",
                f"{rule['action']} answers `ask` — in an unattended run "
                "that is an auto-rejected tool call, not a permission",
            )
            self.assertNotEqual(
                _evaluate(self.permissions, rule["action"], rule["resource"]),
                "ask",
                f"{rule['action']} on {rule['resource']} resolves to "
                "`ask` — the policy does not decide it",
            )

    def test_the_question_deny_still_wins(self):
        """`question` stays denied, and nothing after it may allow it
        back.

        The rules are ordered and the LAST match wins, so a deny that
        is not last is not a deny.
        """
        self.assertEqual(_evaluate(self.permissions, "question", "*"), "deny")
        self.assertEqual(
            self.permissions[-1]["action"],
            "question",
            "the question deny must be the last rule — a later rule "
            "would win over it",
        )
        self.assertEqual(self.permissions[-1]["effect"], "deny")


def _extract_permissions(text: str) -> list:
    """The permissions array the entrypoint renders into opencode.json.

    It is a shell single-quoted string, so it ends at the first `'`
    — the JSON inside it uses double quotes only.
    """
    match = re.search(
        r"^opencode_permissions='(.*?)'\n", text, re.MULTILINE | re.DOTALL
    )
    if match is None:
        raise AssertionError("the entrypoint must define opencode_permissions")
    return json.loads(match.group(1))


def _wildcard_match(value: str, pattern: str) -> bool:
    """OpenCode 2's own matcher (`Wildcard.match`).

    A rule's resource is a glob: `*` matches any run of characters
    and `?` matches one. The pattern is anchored at both ends.
    """
    normalized = value.replace("\\", "/")
    escaped = pattern.replace("\\", "/")
    escaped = re.sub(r"[.+^${}()|[\]\\]", r"\\$&", escaped)
    escaped = escaped.replace("*", ".*").replace("?", ".")
    if escaped.endswith(" .*"):
        escaped = escaped[:-3] + "( .*)?"
    return re.fullmatch(escaped, normalized) is not None


def _evaluate(rules: list, action: str, resource: str) -> str:
    """The effect opencode applies to a permission request.

    The rules are ordered and the LAST match wins; a request that
    matches nothing is `ask`.
    """
    for rule in reversed(rules):
        if _wildcard_match(action, rule["action"]) and _wildcard_match(
            resource, rule["resource"]
        ):
            return rule["effect"]
    return "ask"


if __name__ == "__main__":
    unittest.main()
