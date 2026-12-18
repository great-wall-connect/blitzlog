"""Regression tests for `scripts.alicloud.assisted.build_assisted_user_data`
(issue #126).

Parallel to `tests/test_scripts_autonomous_alicloud.py` — same set
of invariants, applied to the assisted-mode user-data. The
differences from the autonomous test are:

  - the `TELEGRAM_BOT_TOKEN` / `TELEGRAM_USER_ID` exports must be
    present (assisted mode uses a Telegram bot pool)
  - the `MODE="assisted"` env file line (vs autonomous)
  - the `S3_RESTORE_*` env-var names in the session-restore block
    are now `OSS_RESTORE_*` (parallel to the AWS-side S3_RESTORE_*)
  - the `_session_restore_script` body uses `blitzlog_oss_ls` and
    `blitzlog_oss_get` (vs the AWS-side `blitzlog_s3_ls` and
    `blitzlog_s3_get`)
"""

import os
import unittest

from scripts.alicloud.assisted import build_assisted_user_data


class TestAlicloudAssistedUserData(unittest.TestCase):
    """Static shape checks for the Alicloud assisted user-data script."""

    def _render(self, **kwargs) -> str:
        defaults = {
            "repo": "great-wall-connect/blitzlog",
            "issue_number": 126,
            "sender_login": "daniel-sarosi-gwc",
            "sender_id": "12345",
            "bot_name": "blitzlog-dev-bot",
            "bot_token": "REPLACE_ME_token",
            "telegram_user_id": "987654321",
            "local_llm": None,
        }
        defaults.update(kwargs)
        return build_assisted_user_data(**defaults)

    def test_ossutil_install_block_present(self):
        """ossutil install on first boot (Packer image is AWS-only)."""
        ud = self._render()
        self.assertIn(
            "https://gosspublic.alicdn.com/ossutil",
            ud,
            "Alibaba CDN URL for ossutil must be present",
        )

    def test_ossutil_install_block_is_arch_aware(self):
        """The install must pick the ossutil build matching the
        instance's architecture — the agent image is ARM64, and the
        standalone ossutil binaries are per-arch.
        """
        ud = self._render()
        self.assertIn(
            'case "$(uname -m)" in',
            ud,
            "the ossutil install must select the archive by architecture",
        )
        self.assertIn(
            "ossutil-linux-${OSSUTIL_ARCH}.zip",
            ud,
            "the downloaded archive name must carry the resolved arch",
        )

    def test_aliyun_cli_install_block_is_arch_aware(self):
        """The aliyun CLI is per-arch, and both tarballs are pinned to
        the same version so the paths cannot drift."""
        ud = self._render()
        self.assertIn(
            "aliyun-cli-linux-3.5.4-arm64.tgz",
            ud,
            "the arm64 aliyun CLI tarball must be selected on arm64 hosts",
        )
        self.assertIn(
            "aliyun-cli-linux-3.5.4-amd64.tgz",
            ud,
            "the amd64 aliyun CLI tarball must be selected on x86 hosts",
        )

    def test_aliyun_cli_install_block_present(self):
        """aliyun CLI install for KMS read."""
        ud = self._render()
        self.assertIn(
            "https://aliyuncli.alicdn.com/${CLI_TGZ}",
            ud,
            "Aliyun CLI must be installed for KMS secret fetch",
        )

    def test_inline_oss_helper_library_present(self):
        """The `blitzlog_oss_*` library is inlined (parallel to
        AWS-side `blitzlog_s3_*`).
        """
        ud = self._render()
        for helper in (
            "blitzlog_oss_get",
            "blitzlog_oss_put",
            "blitzlog_oss_ls",
            "blitzlog_oss_rm",
        ):
            self.assertIn(
                f"{helper}()",
                ud,
                f"{helper} must be defined in the inlined library",
            )

    def test_oss_helper_wraps_ossutil(self):
        """The library must call `ossutil` under the hood."""
        ud = self._render()
        # The library routes every verb through `_bl_oss_run`, which
        # is what adds the region + RAM-role arguments ossutil needs.
        for verb in ("cp", "ls", "rm"):
            self.assertIn(
                f'_bl_oss_run "$region" {verb} ',
                ud,
                f"Inline library must call `ossutil {verb}`",
            )
        self.assertIn(
            "ossutil --mode EcsRamRole",
            ud,
            "the inline library must invoke ossutil in RAM-role mode",
        )
        self.assertIn(
            'ossutil --region "$region" --mode EcsRamRole',
            ud,
            "the wrapper must hand ossutil the region the caller "
            "resolved — re-deriving it from the environment drops it "
            "whenever the caller knows the region and the environment "
            "does not",
        )

    def test_the_aliyun_cli_gets_a_profile_before_it_is_called(self):
        """The aliyun CLI authenticates from a PROFILE, not from the
        ALIBABA_CLOUD_* environment variables — without one every call
        fails with "profile configuration failed" and the agent never
        gets its secrets.

        The profile is written in EcsRamRole mode: the instance's RAM
        role is the credential source, and the CLI resolves the role
        name from IMDS itself.
        """
        ud = self._render()
        self.assertIn(
            "aliyun configure set --profile default --mode EcsRamRole",
            ud,
            "the CLI needs a profile in EcsRamRole mode — it ignores the "
            "ALIBABA_CLOUD_* environment variables",
        )
        profile_at = ud.index("aliyun configure set --profile default")
        first_call_at = ud.index("aliyun oos GetSecretParameter")
        self.assertLess(
            profile_at,
            first_call_at,
            "the profile must be written before the first aliyun call",
        )

    def test_aliyun_imds_endpoint(self):
        """Aliyun IMDS at 100.100.100.200, not AWS's 169.254.169.254."""
        ud = self._render()
        self.assertIn("100.100.100.200", ud)
        self.assertIn("X-aliyun-ecs-metadata-token", ud)
        self.assertNotIn("169.254.169.254", ud)

    def test_oos_get_secret_parameter_present(self):
        """OOS read via `aliyun oos GetSecretParameter` (not SSM)."""
        ud = self._render()
        self.assertIn("aliyun oos GetSecretParameter", ud)
        self.assertIn("--WithDecryption true", ud)
        self.assertNotIn("aws ssm get-parameter", ud)

    def test_oss_log_prefix_env_var(self):
        """`OSS_LOG_PREFIX` is set; `S3_LOG_PREFIX` is not."""
        ud = self._render()
        self.assertIn('OSS_LOG_PREFIX="', ud)
        self.assertNotIn("S3_LOG_PREFIX=", ud)

    def test_oss_logs_bucket_env_var(self):
        """`OSS_LOGS_BUCKET` is set + passed through to /etc/blitzlog.env."""
        ud = self._render()
        self.assertIn(
            'OSS_LOGS_BUCKET="<your-agent-logs-bucket>"',
            ud,
            "OSS_LOGS_BUCKET must be exported in the prologue",
        )
        self.assertIn(
            'OSS_LOGS_BUCKET="${OSS_LOGS_BUCKET}"',
            ud,
            "OSS_LOGS_BUCKET must be passed through to /etc/blitzlog.env",
        )

    def test_the_host_deadlines_are_published(self):
        """The run-length and idle deadlines must reach
        /etc/blitzlog.env, which is what the watchdog sources.

        The deadlines are enforced on the HOST, so they survive an
        opencode process that died (issue #143) — but only if the
        watchdog can read the values.
        """
        ud = self._render()
        for name in ("BLITZLOG_MAX_RUN_SECONDS", "BLITZLOG_IDLE_SECONDS"):
            self.assertIn(
                f'{name}="',
                ud,
                f"{name} must be published in /etc/blitzlog.env — the "
                "watchdog sources that file for its deadlines",
            )

    def test_the_deadline_defaults_are_the_documented_ones(self):
        """The run-length default is the value the pre-Docker AWS flow
        used (`timeout 7200`), so a run cannot outlive its budget on
        this path either."""
        ud = self._render()
        self.assertIn(
            'BLITZLOG_MAX_RUN_SECONDS="7200"',
            ud,
            "the run-length cap must default to 7200 s",
        )
        self.assertIn(
            'BLITZLOG_IDLE_SECONDS="3600"',
            ud,
            "the idle cap must default to 3600 s",
        )

    def test_session_restore_block_uses_oss_helpers(self):
        """The session-restore block uses `blitzlog_oss_ls` /
        `blitzlog_oss_get` and `OSS_RESTORE_BUCKET` (not the
        AWS-side `S3_*`).
        """
        ud = self._render()
        # The restore-bucket env-var.
        self.assertIn("OSS_RESTORE_BUCKET=", ud)
        # The helpers used in the body.
        self.assertIn(
            'blitzlog_oss_ls "${OSS_RESTORE_BUCKET}"',
            ud,
            "Session-restore block must use blitzlog_oss_ls with "
            "OSS_RESTORE_BUCKET (parallel to AWS-side blitzlog_s3_ls)",
        )
        self.assertIn(
            'blitzlog_oss_get "${OSS_RESTORE_BUCKET}"',
            ud,
            "Session-restore block must use blitzlog_oss_get with "
            "OSS_RESTORE_BUCKET",
        )
        # And the AWS-side names must not appear.
        self.assertNotIn("S3_RESTORE_BUCKET=", ud)
        self.assertNotIn("blitzlog_s3_ls", ud)
        self.assertNotIn("blitzlog_s3_get", ud)

    def test_telegram_env_vars_set(self):
        """Assisted mode requires Telegram bot creds in /etc/blitzlog.env."""
        ud = self._render()
        # The function arg is substituted into the env-export line
        # (the literal token value) AND into the /etc/blitzlog.env
        # heredoc (the `${TELEGRAM_BOT_TOKEN}` env-var ref that
        # forwards the value to the watchdog).
        self.assertIn(
            'TELEGRAM_BOT_TOKEN="REPLACE_ME_token"',
            ud,
            "TELEGRAM_BOT_TOKEN must be exported in the prologue with "
            "the literal token value (the function arg)",
        )
        self.assertIn(
            'TELEGRAM_USER_ID="987654321"',
            ud,
            "TELEGRAM_USER_ID must be exported with the literal value",
        )
        # /etc/blitzlog.env forwards the env vars.
        self.assertIn(
            'TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN}"',
            ud,
            "TELEGRAM_BOT_TOKEN must be passed through to /etc/blitzlog.env",
        )
        self.assertIn(
            'TELEGRAM_USER_ID="${TELEGRAM_USER_ID}"',
            ud,
            "TELEGRAM_USER_ID must be passed through to /etc/blitzlog.env",
        )

    def test_mode_env_var_is_assisted(self):
        """`MODE=\"assisted\"` in /etc/blitzlog.env (vs autonomous)."""
        ud = self._render()
        self.assertIn('MODE="assisted"', ud)
        # Autonomous mode's literal must not appear.
        self.assertNotIn('MODE="autonomous"', ud)

    def test_secret_paths_byte_identical_to_aws(self):
        """KMS secret paths match the AWS-side SSM paths byte-for-byte."""
        ud = self._render()
        # The github-app token path (per-issue ephemeral).
        self.assertRegex(
            ud,
            r"blitzlog/(prod|dev)/ephemeral/gh/[^/]+/126",
            "Per-issue GitHub token path must match the AWS-side SSM path",
        )
        # The OPENCODE_API_KEY.
        self.assertIn(
            "blitzlog/prod/opencode/api-key",
            ud,
        )
        # The STT_*
        self.assertIn(
            "blitzlog/prod/stt/api-url",
            ud,
        )

    def test_no_aws_s3_helper_calls(self):
        """The Alicloud user-data must not contain any of the
        `blitzlog_s3_*` helper calls (the AWS-side name set). A
        copy-paste regression would silently make the bootstrap
        call a non-existent function and fail at boot.
        """
        ud = self._render()
        for helper in (
            "blitzlog_s3_get",
            "blitzlog_s3_put",
            "blitzlog_s3_ls",
            "blitzlog_s3_rm",
        ):
            self.assertNotIn(
                f"{helper} ",
                ud,
                f"{helper} must not appear on the Alicloud path",
            )
            self.assertNotIn(
                f"{helper}(",
                ud,
                f"{helper} must not appear on the Alicloud path",
            )


class TestAlicloudResolvedModelSelection(unittest.TestCase):
    """Issue #204: the Alicloud user-data honours the resolved model,
    base URL and credential path.

    They used to be accepted for signature parity and ignored, so an
    Alicloud run always used the org default model and the org key —
    whatever a label or a per-user default said.
    """

    def _render(self, **kwargs) -> str:
        defaults = {
            "repo": "great-wall-connect/blitzlog",
            "issue_number": 204,
            "sender_login": "daniel-sarosi-gwc",
            "sender_id": "12345",
            "bot_name": "blitzlog-dev-bot",
            "bot_token": "REPLACE_ME_token",
            "telegram_user_id": "987654321",
            "local_llm": None,
        }
        defaults.update(kwargs)
        return build_assisted_user_data(**defaults)

    def test_the_resolved_model_reaches_the_user_data(self):
        ud = self._render(opencode_model="anthropic/claude-sonnet-4")
        self.assertIn('OPENCODE_MODEL="anthropic/claude-sonnet-4"', ud)

    def test_the_org_default_is_used_when_nothing_resolved(self):
        expected = os.environ.get(
            "OPENCODE_MODEL", "minimax-coding-plan/MiniMax-M3.1-Flash"
        )
        self.assertIn(f'OPENCODE_MODEL="{expected}"', self._render())

    def test_the_local_llm_still_wins(self):
        ud = self._render(
            opencode_model="anthropic/claude-sonnet-4",
            local_llm={
                "endpoint": "http://100.64.0.5:11434/v1",
                "model": "local/llama3",
                "fallback": "closed",
            },
        )
        self.assertIn('OPENCODE_MODEL="local/llama3"', ud)

    def test_the_base_url_and_credential_path_are_published(self):
        ud = self._render(
            opencode_model="acme/llama",
            opencode_base_url="https://llm.internal/v1",
            opencode_api_key_ssm_param="/blitzlog/users/octocat/opencode/api-key",
        )
        self.assertIn('OPENCODE_BASE_URL="https://llm.internal/v1"', ud)
        self.assertIn(
            'OPENCODE_API_KEY_SSM_PARAM="/blitzlog/users/octocat/opencode/api-key"',
            ud,
        )

    def test_the_host_reads_the_resolved_credential_path(self):
        """The OOS read takes the resolved path (leading slash
        stripped) rather than the hard-coded org parameter."""
        ud = self._render(
            opencode_api_key_ssm_param="/blitzlog/users/octocat/opencode/api-key"
        )
        self.assertIn('--Name "${OPENCODE_API_KEY_SSM_PARAM#/}"', ud)

    def test_the_org_credential_path_is_the_default(self):
        env = os.environ.get("BLITZLOG_ENV", "prod")
        self.assertIn(
            f'OPENCODE_API_KEY_SSM_PARAM="/blitzlog/{env}/opencode/api-key"',
            self._render(),
        )


if __name__ == "__main__":
    unittest.main()
