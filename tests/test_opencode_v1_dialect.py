"""The permission policy in OpenCode 1's dialect (issue #250).

The two OpenCode versions do not share a config dialect:

* OpenCode 2 reads the `permissions` ARRAY, and its built-in agent
  rules allow everything — so the array's `external_directory` rule
  states the posture rather than changing the outcome.
* OpenCode 1 reads the `permission` MAP, and its built-in default
  ASKS for every path outside opencode's own scratch dir
  (`/tmp/opencode`, not `/tmp`) — so there the rule is what stops the
  ask. The run for issue #241 was on OpenCode 1.

OpenCode 1 also REFUSES a config that carries the V2 array outright
("V2 permissions are not supported by OpenCode V1"), so the policy
cannot simply be shipped in both shapes: it has to be rendered in the
dialect the CLI reads. The image ships OpenCode 2, so the shipped
config stays V2-native and the OpenCode 1 dialect is rendered by the
end-to-end test — which is what these tests pin.

The V1 defaults quoted here are OpenCode 1.19.6's
(`packages/opencode/src/agent/agent.ts`): they are the reason the rule
matters, so they are written down rather than assumed.
"""

import json
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "packages" / "images" / "agent"
ENTRYPOINT = AGENT_DIR / "entrypoint.sh"
PERMISSION_E2E_TEST = AGENT_DIR / "permission-e2e-test.sh"

# OpenCode 1's built-in defaults (1.19.6): the wildcard allow, the
# `.env` asks, and the `external_directory` ask that covers every
# path outside opencode's own scratch dir.
V1_DEFAULTS = [
    {"permission": "*", "pattern": "*", "action": "allow"},
    {"permission": "doom_loop", "pattern": "*", "action": "ask"},
    {"permission": "external_directory", "pattern": "*", "action": "ask"},
    {
        "permission": "external_directory",
        "pattern": "/tmp/opencode/*",
        "action": "allow",
    },
    {"permission": "question", "pattern": "*", "action": "deny"},
    {"permission": "plan_enter", "pattern": "*", "action": "deny"},
    {"permission": "plan_exit", "pattern": "*", "action": "deny"},
    {"permission": "read", "pattern": "*", "action": "allow"},
    {"permission": "read", "pattern": "*.env", "action": "ask"},
    {"permission": "read", "pattern": "*.env.*", "action": "ask"},
    {"permission": "read", "pattern": "*.env.example", "action": "allow"},
]

# The rules the build agent adds over the defaults.
V1_AGENT = [
    {"permission": "question", "pattern": "*", "action": "allow"},
    {"permission": "plan_enter", "pattern": "*", "action": "allow"},
]


def _read(path: Path) -> str:
    return path.read_text()


def _wildcard_match(value: str, pattern: str) -> bool:
    """OpenCode's own matcher (`Wildcard.match`).

    A rule's pattern is a glob: `*` matches any run of characters and
    `?` matches one. The pattern is anchored at both ends.
    """
    normalized = value.replace("\\", "/")
    escaped = pattern.replace("\\", "/")
    escaped = re.sub(r"[.+^${}()|[\]\\]", r"\\$&", escaped)
    escaped = escaped.replace("*", ".*").replace("?", ".")
    if escaped.endswith(" .*"):
        escaped = escaped[:-3] + "( .*)?"
    return re.fullmatch(escaped, normalized) is not None


def _v1_evaluate(rules: list, permission: str, pattern: str) -> str:
    """The effect OpenCode 1 applies.

    Its rules are ordered and the LAST match wins; a request that
    matches nothing is `ask`.
    """
    for rule in reversed(rules):
        if _wildcard_match(permission, rule["permission"]) and _wildcard_match(
            pattern, rule["pattern"]
        ):
            return rule["action"]
    return "ask"


def _v1_rules(policy: dict) -> list:
    """OpenCode 1's rules for a `permission` map.

    A string value is a rule on the wildcard resource; an object value
    is one rule per resource. The map's key order is the rule order,
    and the map's rules come last — over the built-in defaults.
    """
    rules = []
    for permission, value in policy.items():
        if isinstance(value, str):
            rules.append({"permission": permission, "pattern": "*", "action": value})
        else:
            for pattern, action in value.items():
                rules.append(
                    {"permission": permission, "pattern": pattern, "action": action}
                )
    return rules


def _v2_rules(policy: list) -> list:
    """The same policy in OpenCode 2's dialect."""
    return [
        {
            "permission": rule["action"],
            "pattern": rule["resource"],
            "action": rule["effect"],
        }
        for rule in policy
    ]


class TestThePolicyInOpenCode1sDialect(unittest.TestCase):
    """The end-to-end test renders the policy in V1's dialect; these
    tests pin that rendering and what it decides."""

    @classmethod
    def setUpClass(cls):
        cls.script = _read(PERMISSION_E2E_TEST)
        cls.v2_policy = json.loads(
            re.search(
                r"^opencode_permissions='(.*?)'\n",
                _read(ENTRYPOINT),
                re.MULTILINE | re.DOTALL,
            ).group(1)
        )

    def _render_v1(self) -> dict:
        """Run the end-to-end test's V1 rendering under /bin/sh.

        The function is bounded by its definition and the closing
        brace at column 0 — the python it holds is indented, so no
        brace of its own sits at column 0.
        """
        start = self.script.index("render_v1_permissions() {")
        end = self.script.index("\n}", start) + 2
        function = self.script[start:end]
        result = subprocess.run(
            [
                "sh",
                "-c",
                function + '\nrender_v1_permissions "$1"\n',
                "sh",
                json.dumps(self.v2_policy),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode, 0, f"the V1 rendering failed: {result.stderr}"
        )
        return json.loads(result.stdout)

    def test_the_translation_keeps_every_decision(self):
        """The V1 map decides exactly what the V2 array decides."""
        v1 = self._render_v1()
        for rule in self.v2_policy:
            action = {"shell": "bash", "subagent": "task"}.get(
                rule["action"], rule["action"]
            )
            value = v1[action]
            if rule["resource"] == "*" and isinstance(value, str):
                self.assertEqual(value, rule["effect"], f"{action} changed")
            else:
                self.assertEqual(
                    value[rule["resource"]],
                    rule["effect"],
                    f"{action} on {rule['resource']} changed",
                )

    def test_the_tool_names_are_mapped_back(self):
        """OpenCode 1 calls the shell tool `bash` and the subagent
        `task`; the map is keyed by permission name, so the names have
        to travel with it."""
        v1 = self._render_v1()
        self.assertIn("bash", v1)
        self.assertIn("task", v1)
        self.assertNotIn("shell", v1)
        self.assertNotIn("subagent", v1)

    def test_the_scratch_space_is_allowed(self):
        """The rule decides it, under OpenCode 1's own semantics."""
        v1 = self._render_v1()
        rules = V1_DEFAULTS + V1_AGENT + _v1_rules(v1)
        self.assertEqual(
            _v1_evaluate(rules, "external_directory", "/tmp/*"),
            "allow",
            "the scratch space must be allowed under OpenCode 1",
        )

    def test_the_defaults_alone_would_ask(self):
        """Without the rule the ask stands — this is the failure the
        rule exists to stop, and the reason the OpenCode 1 leg of the
        end-to-end test is the one that can fail."""
        rules = V1_DEFAULTS + V1_AGENT
        self.assertEqual(
            _v1_evaluate(rules, "external_directory", "/tmp/*"),
            "ask",
            "OpenCode 1's default must ask for the scratch space — if it "
            "did not, the rule would be untested and the issue #241 run "
            "would have to have failed for another reason",
        )

    def test_the_deny_still_wins(self):
        """`question` stays denied, and the deny is still last."""
        v1 = self._render_v1()
        rules = V1_DEFAULTS + V1_AGENT + _v1_rules(v1)
        self.assertEqual(_v1_evaluate(rules, "question", "*"), "deny")
        self.assertEqual(list(v1)[-1], "question")


class TestTheEndToEndTestRunsBothVersions(unittest.TestCase):
    """The OpenCode 1 leg is what makes the check able to fail."""

    @classmethod
    def setUpClass(cls):
        cls.script = _read(PERMISSION_E2E_TEST)

    def test_it_installs_opencode_1(self):
        """The image ships OpenCode 2, so the test brings its own."""
        self.assertIn("opencode-ai@", self.script)

    def test_it_runs_a_session_on_opencode_1(self):
        self.assertIn("opencode 1", self.script)
        self.assertIn("$V1_CLI", self.script)

    def test_it_controls_for_the_missing_rule(self):
        """Without the control, the OpenCode 1 leg would pass on
        OpenCode 1's own behaviour rather than on the policy."""
        self.assertIn("V1_PERMISSIONS_NO_RULE", self.script)
        self.assertIn("the control proves nothing", self.script)

    def test_it_asserts_that_nothing_was_asked(self):
        self.assertIn("permission requested", self.script)


if __name__ == "__main__":
    unittest.main()
