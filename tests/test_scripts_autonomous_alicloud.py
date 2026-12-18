"""Regression tests for `scripts.alicloud.autonomous.build_autonomous_user_data`
(issue #126).

The Alicloud user-data script must differ from the AWS-side script
in five cloud-specific ways:

  1. **CLI install block**: `ossutil` and `aliyun` are installed
     on first boot (the Packer image is still AWS-only — Phase 5
     brings a per-cloud Packer image).
  2. **Inline `blitzlog_oss_*` library**: parallel to the AWS-side
     `blitzlog_s3_*` from
     `infra/aws/packer/scripts-docker-ubuntu/blitzlog_uploader.sh`.
  3. **OOS read via `aliyun oos GetSecretParameter`** instead of
     `aws ssm get-parameter`. The secret paths are byte-for-byte
     identical.
  4. **Aliyun IMDS** at `100.100.100.200` (not AWS's `169.254.169.254`).
  5. **`OSS_LOGS_BUCKET` / `OSS_LOG_PREFIX`** env-var names instead
     of `S3_LOGS_BUCKET` / `S3_LOG_PREFIX`.

These tests are static — they import the builder, render the
user-data string, and regex-assert each of the five invariants.
No real AWS / Alicloud credentials are needed.
"""

import os
import re
import unittest

from scripts.alicloud.autonomous import build_autonomous_user_data


class TestAlicloudAutonomousUserData(unittest.TestCase):
    """Static shape checks for the Alicloud autonomous user-data script."""

    def _render(self, **kwargs) -> str:
        """Render the user-data with sensible defaults so each test
        can override one or two fields.
        """
        defaults = {
            "repo": "great-wall-connect/blitzlog",
            "issue_number": 126,
            "sender_login": "daniel-sarosi-gwc",
            "sender_id": "12345",
            "local_llm": None,
        }
        defaults.update(kwargs)
        return build_autonomous_user_data(**defaults)

    def test_ossutil_install_block_present(self):
        """The CLI install block must curl ossutil from the
        Aliyun CDN and place it on PATH.
        """
        ud = self._render()
        self.assertIn(
            "https://gosspublic.alicdn.com/ossutil",
            ud,
            "Alibaba CDN URL for ossutil must be present in the user-data",
        )
        self.assertIn(
            "ossutil-linux-${OSSUTIL_ARCH}.zip",
            ud,
            "the per-architecture ossutil archive must be downloaded",
        )
        self.assertIn(
            "chmod +x /usr/local/bin/ossutil",
            ud,
            "ossutil must be made executable before being moved to PATH",
        )
        self.assertIn(
            "/usr/local/bin/ossutil",
            ud,
            "ossutil must be moved onto PATH",
        )

    def test_ossutil_install_block_is_arch_aware(self):
        """The install must pick the ossutil build matching the
        instance's architecture — the agent image is ARM64, and the
        standalone ossutil binaries are per-arch.

        The 2.x binaries are published as per-arch zips whose
        version is read from the upstream version file, so the
        install cannot hardcode either the version or the arch.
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
        self.assertIn(
            "ossutil/v2/version.txt",
            ud,
            "the ossutil version must be resolved from the upstream "
            "version file rather than hardcoded",
        )

    def test_ossutil_auth_uses_ecs_ram_role_and_region(self):
        """ossutil v2 signs with SigV4 and needs the region as its
        own parameter, and it does not read the ALIBABA_CLOUD_*
        variables the Alicloud SDKs use. On an ECS instance the
        credentials come from the instance's RAM role, so the
        invocations must pass OSS_REGION and --mode EcsRamRole.
        """
        ud = self._render()
        self.assertIn(
            "OSS_REGION=",
            ud,
            "ossutil must be given the region — SigV4 rejects the "
            "request without it",
        )
        self.assertIn(
            "--mode EcsRamRole",
            ud,
            "ossutil must read the instance RAM role from the metadata " "service",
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

    def test_aliyun_cli_install_block_present(self):
        """The CLI install block must curl the aliyun CLI for the OOS read."""
        ud = self._render()
        self.assertIn(
            "https://aliyuncli.alicdn.com/${CLI_TGZ}",
            ud,
            "Aliyun CLI must be downloaded from the Alibaba CDN for the "
            "OOS parameter read",
        )
        self.assertIn(
            "mv aliyun /usr/local/bin/aliyun",
            ud,
            "aliyun CLI must be moved onto PATH",
        )

    def test_inline_oss_helper_library_present(self):
        """The user-data must inline the `blitzlog_oss_*` library
        (parallel to the AWS-side `blitzlog_s3_*`).
        """
        ud = self._render()
        # The four canonical helper names, parallel to the AWS
        # `blitzlog_s3_*` set.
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
        """The inline library must call `ossutil` under the hood
        (it's the OSS analogue of `aws s3`).
        """
        ud = self._render()
        # The library routes every verb through `_bl_oss_run`, which
        # is what adds the region + RAM-role arguments ossutil needs.
        for verb in ("cp", "ls", "rm"):
            self.assertIn(
                f'_bl_oss_run "$region" {verb} ',
                ud,
                f"Inline library must call `ossutil {verb}` (OSS analogue "
                "of `aws s3`)",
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

    def test_aliyun_imds_endpoint(self):
        """The user-data must query the Aliyun metadata server at
        100.100.100.200 (not AWS's 169.254.169.254).
        """
        ud = self._render()
        self.assertIn(
            "100.100.100.200",
            ud,
            "Aliyun IMDS endpoint must be present",
        )
        self.assertIn(
            "X-aliyun-ecs-metadata-token",
            ud,
            "Aliyun IMDS token header must be present",
        )
        # And the AWS IMDS endpoint must NOT be present.
        self.assertNotIn(
            "169.254.169.254",
            ud,
            "AWS IMDS endpoint must not appear on the Alicloud path",
        )

    def test_oos_get_secret_parameter_present(self):
        """The user-data must use `aliyun oos GetSecretParameter` for
        parameter fetching (the OOS analogue of `aws ssm
        get-parameter`).
        """
        ud = self._render()
        # The literal API call shape.
        self.assertIn(
            "aliyun oos GetSecretParameter",
            ud,
            "`aliyun oos GetSecretParameter` must be used for parameter " "fetching",
        )
        self.assertIn(
            "--WithDecryption true",
            ud,
            "the OOS read must ask for the decrypted value",
        )
        # And the AWS SSM API must NOT be present.
        self.assertNotIn(
            "aws ssm get-parameter",
            ud,
            "`aws ssm get-parameter` must not appear on the Alicloud path",
        )

    def test_oss_log_prefix_env_var(self):
        """The user-data must set `OSS_LOG_PREFIX` (not `S3_LOG_PREFIX`)
        and the /etc/blitzlog.env heredoc must use the same name.
        """
        ud = self._render()
        self.assertIn(
            'OSS_LOG_PREFIX="',
            ud,
            "OSS_LOG_PREFIX must be set in the script",
        )
        # AWS-side name must not appear in the Alicloud user-data.
        self.assertNotIn(
            "S3_LOG_PREFIX=",
            ud,
            "S3_LOG_PREFIX must not appear on the Alicloud path",
        )

    def test_oss_logs_bucket_env_var(self):
        """OSS_LOGS_BUCKET is set both as an env export and in the
        /etc/blitzlog.env heredoc.
        """
        ud = self._render()
        # The export line (the f-string substitutes the literal
        # `<your-agent-logs-bucket>` placeholder when the env var
        # isn't set). We use `re.search` semantics — no anchors, just
        # assert the substring `OSS_LOGS_BUCKET="<value>"` appears
        # in the export block (the export block is the contiguous
        # run of `OSS_LOGS_BUCKET=...` followed by the
        # `SESSION_ARCHIVE_*` lines).
        self.assertIn(
            'OSS_LOGS_BUCKET="<your-agent-logs-bucket>"',
            ud,
            "OSS_LOGS_BUCKET must be exported in the prologue (default "
            "placeholder is fine — the operator overrides via the env "
            "var at Lambda run time)",
        )
        # The /etc/blitzlog.env line (uses `${OSS_LOGS_BUCKET}` to
        # forward the env-var value to the watchdog).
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

    def test_secret_paths_mirror_the_aws_paths(self):
        """The OOS parameter paths mirror the AWS SSM paths
        (`blitzlog/<env>/<service>/<name>` — the same paths without
        the leading slash, which is how OOS names its parameters).
        This guarantees the FC-side RAM grant in
        `infra/alicloud/modules/core/ram.tf` is the only ACL the
        host needs.

        The user-data builder substitutes `$BLITZLOG_ENV` for the
        literal env value at render time (via `_blitzlog_env()`),
        so the rendered path looks like `/blitzlog/prod/...` not
        `/blitzlog/${BLITZLOG_ENV}/...`. The structural shape
        (per-env prefix + service + leaf) is what we assert.
        """
        ud = self._render()
        # The github-app token path (per-issue ephemeral). The
        # FC substitutes `${BLITZLOG_ENV}` → `prod` in the test env.
        # We assert the structural shape with a flexible regex.
        self.assertRegex(
            ud,
            r"blitzlog/(prod|dev)/ephemeral/gh/[^/]+/126",
            "Per-issue GitHub token path must match the AWS-side SSM path",
        )
        # The OPENCODE_API_KEY.
        self.assertIn(
            "blitzlog/prod/opencode/api-key",
            ud,
            "OPENCODE_API_KEY secret path must match the AWS-side SSM path",
        )
        # The STT_*
        self.assertIn(
            "blitzlog/prod/stt/api-url",
            ud,
            "STT_API_URL secret path must match the AWS-side SSM path",
        )

    def test_known_unbound_var_does_not_appear_in_unconditional(self):
        """Same byte-layout invariant as the AWS-side test in
        `tests/test_scripts_autonomous.py`: the helper library
        references `$STT_MODEL` and `$STT_MODELS_BUCKET` only
        inside the conditional whisper-model-download block
        (guarded by `:-base.en`). The unconditional env-export
        preamble must NOT contain them as bare `$STT_*`
        expansions (which would trip `set -u` before the
        `_read_secrets_from_kms_script` block runs).
        """
        ud = self._render()
        # Find the env-export line (the one between the bucket
        # exports and the `log "=== Cloud-coder` line).
        env_export_line = re.search(r"export ISSUE_NUMBER[^\n]*", ud)
        self.assertIsNotNone(
            env_export_line,
            "Env-export preamble must contain ISSUE_NUMBER",
        )
        self.assertNotIn(
            "STT_MODEL",
            env_export_line.group(0),
            "Env-export preamble must not reference $STT_MODEL (set "
            "by _read_secrets_from_oos_script, AFTER $REGION)",
        )
        self.assertNotIn(
            "STT_MODELS_BUCKET",
            env_export_line.group(0),
            "Env-export preamble must not reference $STT_MODELS_BUCKET "
            "(set by _read_secrets_from_oos_script, AFTER $REGION)",
        )


class TestAlicloudResolvedModelSelection(unittest.TestCase):
    """Issue #204: the autonomous user-data honours the resolved
    model, base URL and credential path (they used to be ignored)."""

    def _render(self, **kwargs) -> str:
        defaults = {
            "repo": "great-wall-connect/blitzlog",
            "issue_number": 204,
            "sender_login": "daniel-sarosi-gwc",
            "sender_id": "12345",
            "local_llm": None,
        }
        defaults.update(kwargs)
        return build_autonomous_user_data(**defaults)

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
