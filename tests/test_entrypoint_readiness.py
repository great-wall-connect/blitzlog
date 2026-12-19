"""Regression guards for the agent container's opencode readiness loop.

The container's entrypoint (packages/images/agent/entrypoint.sh) starts
the OpenCode service and polls its /api/info endpoint with curl until
the service answers, then auto-selects the project and starts the
Telegram bot. If a curl in that loop hangs forever, the shell blocks in
waitpid and the rest of the entrypoint never runs — the agent sits idle
and Telegram never gets a "ready" notification. Reproduced on prod for
issue #30.

Issue #218 replaced the foreground `opencode serve` with the V2
background service; the loop's bounds are unchanged.

These tests are static (string-level checks on entrypoint.sh). They mirror
tests/test_mise_bootstrap.py's pattern: read a config file, assert the
shapes that prevent the bug from regressing. No shell, no docker, no AWS.
"""

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / "packages" / "images" / "agent" / "entrypoint.sh"


class TestEntrypointReadiness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = ENTRYPOINT.read_text()

    def test_wait_loop_curl_has_max_time(self):
        """The wait-loop curl MUST cap each request with --max-time.

        Without it, a service that is up (port listening) but slow on
        /api/info traps curl forever, the shell blocks in waitpid, and
        the bot never starts. See #73.
        """
        i = self.text.index("opencode service is up at")
        wait_loop = self.text[: i + 200]  # the wait loop is just above
        self.assertIn(
            "--max-time 3",
            wait_loop,
            "wait-loop curl must set --max-time 3 (regression guard for #73)",
        )

    def test_wait_loop_curl_has_connect_timeout(self):
        """The wait-loop curl MUST also cap the TCP handshake."""
        i = self.text.index("opencode service is up at")
        wait_loop = self.text[: i + 200]
        self.assertIn(
            "--connect-timeout 2",
            wait_loop,
            "wait-loop curl must set --connect-timeout 2 (regression guard for #73)",
        )

    def test_opencode_json_written_log_present(self):
        """After writing opencode.jsonc/.json, the entrypoint must log a
        confirmation so the cloud-success path has the same operator
        diagnostic the local-LLM path has had since the refactor.

        The cloud-fallback path at line ~411 also has a `cp
        opencode.jsonc opencode.json` (when the user accepts the cloud
        fallback after local LLM fails), so we can't simply rindex for
        `cp` — we need to find the cp that's in the *initial* config
        writing block. The diagnostic log we want to guard is the
        unconditional one (after the if/elif/elif/fi chain), not the
        fallback restart. Find the log line directly and verify it
        follows some cp + fi in the initial block.
        """
        i = self.text.index('log "Wrote $HOME/.config/opencode/opencode.json')
        # Sanity: the log must come after at least one `cp` of the
        # .jsonc to .json rename in the initial config-writing block.
        # We require the cp to be at most 1200 chars before the log —
        # the initial block is ~100 lines but the cp is at the very end,
        # and rationale blocks added by later PRs (e.g. #89) push the cp
        # further out.
        preceding = self.text[max(0, i - 1200) : i]
        self.assertIn(
            'cp "$HOME/.config/opencode/opencode.jsonc" '
            '"$HOME/.config/opencode/opencode.json"',
            preceding,
            "the 'Wrote opencode.json' log must follow a cp of .jsonc to .json",
        )
        # And the log itself must include the diagnostic fields.
        line = self.text[i : i + 200]
        self.assertIn("provider=$opencode_provider", line)
        self.assertIn("api_key_prefix=", line)

    def test_opencode_config_branches_still_present(self):
        """Sanity: the four opencode.json writing branches (lambda
        pre-render, local LLM, cloud+key, model-only) must still exist.
        Guards against a refactor that drops the cloud or model-only
        fallback while adding the new log line.
        """
        self.assertIn("OPENCODE_CONFIG_JSON:-}", self.text)
        self.assertIn("local_llm_endpoint", self.text)
        self.assertIn('opencode_provider" ] && [ -n "$opencode_api_key" ]', self.text)
        self.assertIn('elif [ -n "$opencode_model" ]; then', self.text)

    def test_no_bash_only_parameter_expansions(self):
        """The entrypoint's shebang is `#!/bin/sh` and the runtime image
        is `python:3.12-slim`, where /bin/sh -> dash. Dash rejects
        bash-only parameter-expansion forms with "bad substitution"
        (regression in #89). The smoke test runs `bash -n`, which
        accepts bash-only syntax, so we need a string-level guard that
        explicitly fails on these shapes:

        - ${var:N} or ${var:N:M}  substring expansion (bash-only)
        - ${var/pat/repl}, ${var//pat/repl}  pattern substitution (bash-only)
        - ${var^^}, ${var,,}, ${var^}, ${var,}  case modification (bash-only)
        - ${!var}  indirect reference (bash-only)
        - ${PIPESTATUS[…]}  array subscript on a bash-only array (bash-only)

        Patterns are matched anywhere on a line; the test reports every
        match with file:line so the failure message is actionable.
        """
        import re

        patterns = {
            r"\$\{[^}]+:[0-9]+(:[0-9]+)?\}": "substring expansion ${var:N[:M]}",
            r"\$\{[^}]+//[^}/]+/[^}]*\}": "pattern substitution ${var//pat/repl}",
            r"\$\{[^}]+/[^}/]+/[^}]*\}": "pattern substitution ${var/pat/repl}",
            r"\$\{[^}]+\^\^?}?\}": "case modification (${var^}, ${var^^})",
            r"\$\{[^}]+,,?}?\}": "case modification (${var,}, ${var,,})",
            r"\$\{![^}]+\}": "indirect reference ${!var}",
            r"\$\{PIPESTATUS\[[^}]*\}": "PIPESTATUS array subscript (bash-only)",
        }
        # Track which lines are full-line comments so we can skip matches
        # there (rationale blocks frequently mention the bash-only
        # constructs by name — they shouldn't false-positive).
        is_comment = [line.lstrip().startswith("#") for line in self.text.splitlines()]
        for pattern, label in patterns.items():
            for m in re.finditer(pattern, self.text):
                line_no = self.text[: m.start()].count("\n") + 1
                if is_comment[line_no - 1]:
                    continue
                self.fail(
                    f"bash-only parameter expansion in entrypoint.sh "
                    f"at line {line_no}: {label!r} matched {m.group(0)!r}. "
                    f"The entrypoint runs under dash on python:3.12-slim; "
                    f"rewrite to POSIX before merging."
                )

    def test_git_author_identity_block_present(self):
        """The container's entrypoint reads GIT_AUTHOR_NAME /
        GIT_AUTHOR_EMAIL (issue #119, audit trail) and runs
        `git config --global user.{name,email}` so every agent
        commit is attributed to the operator, not the
        root@<hostname> fallback. The check is gated on the
        name being non-empty so a pool that hasn't been
        provisioned yet still falls back to the runner's
        default (matching the pre-#119 contract).
        """
        i = self.text.index('git config --global user.name "${GIT_AUTHOR_NAME}"')
        block = self.text[i : i + 300]
        self.assertIn('git config --global user.email "${GIT_AUTHOR_EMAIL:-}"', block)
        # Gate: the block is wrapped in `if [ -n "${GIT_AUTHOR_NAME:-}" ]`
        # — confirm the gate is intact so empty identity falls back
        # to the runner default rather than git erroring on "".
        preceding = self.text[max(0, i - 200) : i]
        self.assertIn('[ -n "${GIT_AUTHOR_NAME:-}" ]', preceding)

    def test_no_legacy_git_user_name_references(self):
        """Issue #119 renamed GIT_USER_NAME / GIT_USER_EMAIL to
        GIT_AUTHOR_NAME / GIT_AUTHOR_EMAIL so the host env,
        container env, and git config share one namespace.
        Assert no stale references remain.
        """
        self.assertNotIn("GIT_USER_NAME", self.text)
        self.assertNotIn("GIT_USER_EMAIL", self.text)

    def test_agent_prompt_explains_the_app_installation_token(self):
        """The agent's system prompt must tell it that its credential
        is a GitHub App installation token, and what that implies.

        Why: an installation token has no user identity, so
        `gh api /user` answers 403 "Resource not accessible by
        integration" and `gh auth status` shows an empty account.
        An agent that does not know this reads both as a broken
        credential — on 2026-10-27 one burned 40 minutes of its run
        debugging them, then misdiagnosed a genuinely broken git as
        "the app lost its contents permission" and proposed
        re-granting permissions the installation already had.

        The prompt must also say what "remote: Repository not found"
        means on a private repo (the token cannot read it — NOT the
        repo being deleted, and NOT an expired token, which fails with
        401).
        """
        self.assertIn(
            "github_auth_prompt",
            self.text,
            "the entrypoint must define a shared prompt fragment that "
            "explains the GitHub App installation token to the agent",
        )
        i = self.text.index("github_auth_prompt=")
        prompt = self.text[i : i + 2000]
        for needle in (
            "installation token",
            "gh api /user",
            "403",
            "gh auth status",
            "git ls-remote",
            "Repository not found",
            "401",
        ):
            self.assertIn(
                needle,
                prompt,
                f"the agent's system prompt must mention {needle!r} — "
                "without it the agent treats the expected 403 on /user as "
                "a broken credential and burns its run on it",
            )

    def test_agent_prompt_is_in_both_modes(self):
        """The GitHub-auth prompt must reach the agent in BOTH modes.

        Autonomous mode has no Telegram user to explain anything to,
        so the system prompt is the only channel — and an autonomous
        agent that misreads the 403 has no way to recover.
        """
        i = self.text.index("github_auth_prompt=")
        block = self.text[i : i + 3000]
        # Both branches of the mode switch must interpolate the shared
        # prompt.
        self.assertIn(
            'github_auth_prompt"',
            block,
            "both the assisted and the autonomous branch must interpolate "
            "the shared github_auth_prompt",
        )
        self.assertGreaterEqual(
            block.count('github_auth_prompt"'),
            2,
            "the shared prompt must be interpolated in BOTH the assisted "
            "and the autonomous branch",
        )


if __name__ == "__main__":
    unittest.main()
