"""Per-user bot pool, telegram user lookup, local LLM config."""

import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import provider
from _env import _logs_bucket
from bot_pool import (
    acquire_bot_token,
    get_local_llm_config,
    get_opencode_profile,
    get_telegram_user_id,
    parse_telegram_decision,
)
from botocore.exceptions import ClientError


def _boto3_dispatch(ssm=None, s3=None):
    """Build a `side_effect` function for `provider.aws._boto3_client`
    that returns the right mock per service. Used by tests that
    exercise both SSM and S3 paths in a single call (e.g.
    `acquire_bot_token` lists the bot pool from SSM, then reads
    + writes a lock to S3).
    """
    table = {}
    if ssm is not None:
        table["ssm"] = ssm
    if s3 is not None:
        table["s3"] = s3

    def _dispatch(service, config=None):
        if service not in table:
            raise AssertionError(
                f"unexpected boto3 client requested: {service!r}; "
                f"known: {sorted(table)}"
            )
        return table[service]

    return _dispatch


class TestLogsBucketResolution(unittest.TestCase):
    """Issue #125: the logs bucket is named by a PROVIDER-SPECIFIC env
    var — `S3_LOGS_BUCKET` on AWS, `OSS_LOGS_BUCKET` on Alicloud.

    The bot-pool lock is written to and released from this bucket, and
    the user-data script is uploaded to it. Before this, the call sites
    read only `S3_LOGS_BUCKET`, so on the Alicloud path they resolved
    to the placeholder `<your-agent-logs-bucket>`: the lock went to a
    bucket that does not exist, and the user-data downloader fetched
    from it — so the ECS instance booted without a bootstrap script.
    """

    def setUp(self):
        self._saved = {
            k: os.environ.get(k) for k in ("S3_LOGS_BUCKET", "OSS_LOGS_BUCKET")
        }

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_prefers_the_oss_name_on_the_alicloud_path(self):
        os.environ.pop("S3_LOGS_BUCKET", None)
        os.environ["OSS_LOGS_BUCKET"] = "my-oss-logs"
        self.assertEqual(_logs_bucket(), "my-oss-logs")

    def test_falls_back_to_the_s3_name_on_the_aws_path(self):
        os.environ.pop("OSS_LOGS_BUCKET", None)
        os.environ["S3_LOGS_BUCKET"] = "my-s3-logs"
        self.assertEqual(_logs_bucket(), "my-s3-logs")

    def test_oss_name_wins_when_both_are_set(self):
        """A half-applied Terraform that leaves both vars behind must
        not silently pick the wrong bucket."""
        os.environ["OSS_LOGS_BUCKET"] = "my-oss-logs"
        os.environ["S3_LOGS_BUCKET"] = "my-s3-logs"
        self.assertEqual(_logs_bucket(), "my-oss-logs")

    def test_ignores_an_empty_value(self):
        os.environ["OSS_LOGS_BUCKET"] = "  "
        os.environ["S3_LOGS_BUCKET"] = "my-s3-logs"
        self.assertEqual(
            _logs_bucket(),
            "my-s3-logs",
            "a whitespace-only value must not shadow a real one",
        )

    def test_placeholder_when_neither_is_set(self):
        os.environ.pop("OSS_LOGS_BUCKET", None)
        os.environ.pop("S3_LOGS_BUCKET", None)
        self.assertEqual(_logs_bucket(), "<your-agent-logs-bucket>")


class TestAcquireBotToken(unittest.TestCase):
    SENDER = "octocat"

    def _pool_pages(self, names_and_tokens):
        return [
            {
                "Parameters": [
                    {
                        "Name": f"/blitzlog/users/{self.SENDER}/telegram/pool/{name}",
                        "Value": token,
                    }
                    for name, token in names_and_tokens
                ]
            }
        ]

    def setUp(self):
        # The bot_pool module grabs the secret-store / object-store
        # singletons at import time. Force a fresh dispatch for each
        # test so the patched `_boto3_client` shim is the one the
        # singletons route through.
        provider.reset_provider_singletons()

    def _patch_boto3(self, mock_boto3_client, ssm=None, s3=None):
        """Wire the patched `_boto3_client` shim to the right
        per-service mocks. The shim is the single canonical patch
        target introduced in #83.
        """
        mock_boto3_client.side_effect = _boto3_dispatch(ssm=ssm, s3=s3)

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_all_bots_free_returns_first_sorted(self, mock_boto3_client):
        mock_ssm = MagicMock()
        mock_s3 = MagicMock()
        self._patch_boto3(mock_boto3_client, ssm=mock_ssm, s3=mock_s3)
        mock_ssm.get_paginator.return_value.paginate.return_value = self._pool_pages(
            [
                ("escobar", "token1"),
                ("chaparro", "token2"),
                ("frank", "token3"),
            ]
        )
        mock_s3.get_object.side_effect = ClientError(
            {"Error": {"Code": "NoSuchKey"}}, "GetObject"
        )
        mock_s3.put_object.return_value = {}

        result = acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)
        self.assertIsNotNone(result)
        bot_name, bot_token = result
        self.assertEqual(bot_name, "chaparro")
        self.assertEqual(bot_token, "token2")

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_some_bots_locked_skips_to_free(self, mock_boto3_client):
        mock_ssm = MagicMock()
        mock_s3 = MagicMock()
        self._patch_boto3(mock_boto3_client, ssm=mock_ssm, s3=mock_s3)
        mock_ssm.get_paginator.return_value.paginate.return_value = self._pool_pages(
            [
                ("escobar", "token1"),
                ("chaparro", "token2"),
                ("frank", "token3"),
            ]
        )

        now = datetime.now(UTC).isoformat()
        lock_body = json.dumps(
            {
                "instance_id": "i-other",
                "issue_number": 1,
                "repo": "org/repo",
                "acquired_at": now,
            }
        ).encode()
        mock_s3.get_object.side_effect = [
            {"Body": MagicMock(read=MagicMock(return_value=lock_body))},
            ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject"),
            ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject"),
        ]
        mock_s3.put_object.return_value = {}

        result = acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)
        self.assertIsNotNone(result)
        bot_name, _ = result
        self.assertEqual(bot_name, "escobar")

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_all_bots_locked_returns_none(self, mock_boto3_client):
        mock_ssm = MagicMock()
        mock_s3 = MagicMock()
        self._patch_boto3(mock_boto3_client, ssm=mock_ssm, s3=mock_s3)
        mock_ssm.get_paginator.return_value.paginate.return_value = self._pool_pages(
            [
                ("escobar", "token1"),
                ("frank", "token2"),
            ]
        )

        now = datetime.now(UTC).isoformat()
        lock_body = json.dumps(
            {
                "instance_id": "i-other",
                "issue_number": 1,
                "repo": "org/repo",
                "acquired_at": now,
            }
        ).encode()
        mock_s3.get_object.return_value = {
            "Body": MagicMock(read=MagicMock(return_value=lock_body))
        }

        result = acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)
        self.assertIsNone(result)

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_stale_lock_overwritten(self, mock_boto3_client):
        mock_ssm = MagicMock()
        mock_s3 = MagicMock()
        self._patch_boto3(mock_boto3_client, ssm=mock_ssm, s3=mock_s3)
        mock_ssm.get_paginator.return_value.paginate.return_value = self._pool_pages(
            [
                ("escobar", "token1"),
            ]
        )

        stale_time = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
        lock_body = json.dumps(
            {
                "instance_id": "i-crashed",
                "issue_number": 1,
                "repo": "org/repo",
                "acquired_at": stale_time,
            }
        ).encode()
        mock_s3.get_object.return_value = {
            "Body": MagicMock(read=MagicMock(return_value=lock_body))
        }
        mock_s3.put_object.return_value = {}

        result = acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)
        self.assertIsNotNone(result)
        bot_name, _ = result
        self.assertEqual(bot_name, "escobar")

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_recent_lock_not_overwritten(self, mock_boto3_client):
        mock_ssm = MagicMock()
        mock_s3 = MagicMock()
        self._patch_boto3(mock_boto3_client, ssm=mock_ssm, s3=mock_s3)
        mock_ssm.get_paginator.return_value.paginate.return_value = self._pool_pages(
            [
                ("escobar", "token1"),
            ]
        )

        recent_time = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        lock_body = json.dumps(
            {
                "instance_id": "i-active",
                "issue_number": 1,
                "repo": "org/repo",
                "acquired_at": recent_time,
            }
        ).encode()
        mock_s3.get_object.return_value = {
            "Body": MagicMock(read=MagicMock(return_value=lock_body))
        }

        result = acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)
        self.assertIsNone(result)

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_empty_pool_returns_none(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = [{"Parameters": []}]

        result = acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)
        self.assertIsNone(result)

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_lock_key_is_sender_scoped(self, mock_boto3_client):
        mock_ssm = MagicMock()
        mock_s3 = MagicMock()
        self._patch_boto3(mock_boto3_client, ssm=mock_ssm, s3=mock_s3)
        mock_ssm.get_paginator.return_value.paginate.return_value = self._pool_pages(
            [
                ("escobar", "token1"),
            ]
        )
        mock_s3.get_object.side_effect = ClientError(
            {"Error": {"Code": "NoSuchKey"}}, "GetObject"
        )
        mock_s3.put_object.return_value = {}

        acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)

        put_call = mock_s3.put_object.call_args
        self.assertEqual(
            put_call[1]["Key"],
            f"bot-pool-locks/{self.SENDER}/escobar.json",
        )

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_get_lock_reads_sender_scoped_key(self, mock_boto3_client):
        mock_ssm = MagicMock()
        mock_s3 = MagicMock()
        self._patch_boto3(mock_boto3_client, ssm=mock_ssm, s3=mock_s3)
        mock_ssm.get_paginator.return_value.paginate.return_value = self._pool_pages(
            [
                ("escobar", "token1"),
            ]
        )
        mock_s3.get_object.side_effect = ClientError(
            {"Error": {"Code": "NoSuchKey"}}, "GetObject"
        )
        mock_s3.put_object.return_value = {}

        acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)

        get_call = mock_s3.get_object.call_args
        self.assertEqual(
            get_call[1]["Key"],
            f"bot-pool-locks/{self.SENDER}/escobar.json",
        )

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_pool_pagination_scoped_to_user(self, mock_boto3_client):
        mock_ssm = MagicMock()
        mock_s3 = MagicMock()
        self._patch_boto3(mock_boto3_client, ssm=mock_ssm, s3=mock_s3)
        mock_ssm.get_paginator.return_value.paginate.return_value = [{"Parameters": []}]
        mock_s3.get_object.side_effect = ClientError(
            {"Error": {"Code": "NoSuchKey"}}, "GetObject"
        )

        acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)

        paginator_call = mock_ssm.get_paginator.return_value.paginate.call_args
        self.assertEqual(
            paginator_call[1]["Path"],
            f"/blitzlog/users/{self.SENDER}/telegram/pool",
        )

    @patch("provider.aws._boto3_client")
    @patch.dict(os.environ, {"S3_LOGS_BUCKET": "test-bucket"})
    def test_user_without_pool_returns_none(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = [{"Parameters": []}]

        result = acquire_bot_token("lonely-user", "i-test", "org/repo", 42)
        self.assertIsNone(result)

    @patch("bot_pool.get_object_store")
    @patch("bot_pool.get_secrets")
    @patch.dict(os.environ, {"OSS_LOGS_BUCKET": "test-bucket"})
    def test_a_missing_lock_means_no_lock_on_alicloud(
        self, mock_secrets, mock_object_store
    ):
        """A missing lock object means "no lock held" — on both
        clouds.

        On Alicloud the object store raises a `TeaException` with
        the code `NoSuchKey` (the provider translates oss2's own
        exception into the store contract), and `ClientError` IS
        `TeaException` in that bundle. Reading botocore's
        `response["Error"]["Code"]` there raised AttributeError, and
        the whole webhook answered a bare 502 — the run never
        reached the launch.
        """
        from Tea.exceptions import TeaException

        mock_secrets.return_value.get_by_path.return_value = {"escobar": "token1"}
        mock_object_store.return_value.get.side_effect = TeaException(
            {"code": "NoSuchKey", "message": "no such key"}
        )
        with patch("bot_pool.ClientError", TeaException):
            result = acquire_bot_token(self.SENDER, "i-test", "org/repo", 42)
        self.assertEqual(result, ("escobar", "token1"))
        mock_object_store.return_value.put.assert_called_once()


class TestGetTelegramUserId(unittest.TestCase):
    @patch("provider.aws._boto3_client")
    def test_returns_value_when_present(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "12345"}}
        self.assertEqual(get_telegram_user_id("octocat"), "12345")
        call = mock_ssm.get_parameter.call_args
        self.assertEqual(
            call[1]["Name"],
            "/blitzlog/users/octocat/telegram/allowed-user-id",
        )

    @patch("provider.aws._boto3_client")
    def test_returns_none_when_missing(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_parameter.side_effect = ClientError(
            {"Error": {"Code": "ParameterNotFound"}}, "GetParameter"
        )
        self.assertIsNone(get_telegram_user_id("nobody"))

    @patch.dict(os.environ, {"BLITZLOG_PROVIDER": "alicloud"})
    @patch("provider.alicloud._oos_client")
    def test_returns_none_when_missing_on_alicloud(self, mock_oos_client):
        """The error code has to be read the provider-neutral way.

        On Alicloud `ClientError` IS `TeaException` (lambda/_errors.py),
        and a TeaException carries `.code` — not botocore's
        `response["Error"]["Code"]`. Reading the botocore shape on
        the Alicloud path raised AttributeError, and the webhook
        answered a bare 502 instead of "no user id".
        """
        from Tea.exceptions import TeaException

        provider.reset_provider_singletons()
        self.addCleanup(provider.reset_provider_singletons)
        mock_oos_client.return_value.get_secret_parameter_with_options.side_effect = (
            TeaException({"code": "ParameterNotFound", "message": "no such parameter"})
        )
        with patch("bot_pool.ClientError", TeaException):
            self.assertIsNone(get_telegram_user_id("nobody"))


class TestParseTelegramDecision(unittest.TestCase):
    def test_empty_result_returns_none(self):
        self.assertIsNone(
            parse_telegram_decision({"result": []}, {"retry", "cloud", "abort"})
        )

    def test_missing_result_returns_none(self):
        self.assertIsNone(parse_telegram_decision({}, {"retry", "cloud", "abort"}))

    def test_callback_retry(self):
        payload = {"result": [{"callback_query": {"data": "retry"}}]}
        self.assertEqual(
            parse_telegram_decision(payload, {"retry", "cloud", "abort"}),
            "retry",
        )

    def test_callback_cloud(self):
        payload = {"result": [{"callback_query": {"data": "cloud"}}]}
        self.assertEqual(
            parse_telegram_decision(payload, {"retry", "cloud", "abort"}),
            "cloud",
        )

    def test_callback_abort(self):
        payload = {"result": [{"callback_query": {"data": "abort"}}]}
        self.assertEqual(
            parse_telegram_decision(payload, {"retry", "cloud", "abort"}),
            "abort",
        )

    def test_callback_filtered_out(self):
        payload = {"result": [{"callback_query": {"data": "cloud"}}]}
        self.assertIsNone(parse_telegram_decision(payload, {"retry", "abort"}))

    def test_free_text_message_ignored(self):
        payload = {"result": [{"message": {"text": "hi"}}]}
        self.assertIsNone(parse_telegram_decision(payload, {"retry", "abort"}))

    def test_multiple_updates_first_matching_wins(self):
        payload = {
            "result": [
                {"message": {"text": "unrelated"}},
                {"callback_query": {"data": "retry"}},
                {"callback_query": {"data": "cloud"}},
            ]
        }
        self.assertEqual(
            parse_telegram_decision(payload, {"retry", "cloud", "abort"}),
            "retry",
        )

    def test_empty_data_ignored(self):
        payload = {"result": [{"callback_query": {"data": ""}}]}
        self.assertIsNone(parse_telegram_decision(payload, {"retry", "abort"}))


def _local_llm_pages(params, login="octocat"):
    return [
        {
            "Parameters": [
                {
                    "Name": f"/blitzlog/users/{login}/local-llm/{key}",
                    "Value": value,
                }
                for key, value in params.items()
            ]
        }
    ]


class TestGetLocalLlmConfig(unittest.TestCase):
    @patch("provider.aws._boto3_client")
    def test_returns_none_when_no_params(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = [{"Parameters": []}]
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("provider.aws._boto3_client")
    def test_returns_none_when_ssm_path_missing(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.side_effect = ClientError(
            {"Error": {"Code": "ParameterNotFound"}}, "GetParametersByPath"
        )
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("provider.aws._boto3_client")
    def test_returns_none_when_endpoint_missing(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {"model": "qwen2.5-coder:32b"}
        )
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("provider.aws._boto3_client")
    def test_returns_none_when_model_missing(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {"endpoint": "http://100.64.0.5:11434"}
        )
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_accepts_tailscale_cgnat_when_opt_in(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://100.64.0.5:11434",
                "model": "qwen2.5-coder:32b",
                "allow-private-cidrs": "true",
                "fallback": "cloud",
            }
        )
        mock_resolve.return_value = ["100.64.0.5"]
        cfg = get_local_llm_config("octocat")
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["endpoint"], "http://100.64.0.5:11434")
        self.assertEqual(cfg["model"], "qwen2.5-coder:32b")
        self.assertTrue(cfg["allow_private"])
        self.assertEqual(cfg["fallback"], "cloud")

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_rejects_tailscale_cgnat_without_opt_in(
        self, mock_boto3_client, mock_resolve
    ):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://100.64.0.5:11434",
                "model": "qwen2.5-coder:32b",
            }
        )
        mock_resolve.return_value = ["100.64.0.5"]
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_rejects_imds_ip(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://169.254.169.254/latest",
                "model": "x",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["169.254.169.254"]
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_rejects_loopback(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://127.0.0.1:11434",
                "model": "x",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["127.0.0.1"]
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_rejects_rfc1918_without_opt_in(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://10.0.0.5:11434",
                "model": "x",
            }
        )
        mock_resolve.return_value = ["10.0.0.5"]
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_accepts_rfc1918_with_opt_in(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://10.0.0.5:11434",
                "model": "x",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["10.0.0.5"]
        cfg = get_local_llm_config("octocat")
        self.assertIsNotNone(cfg)

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_hard_rejects_public_ip(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "https://llm.example.com",
                "model": "x",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["203.0.113.5"]
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_hard_rejects_public_ip_even_with_opt_in(
        self, mock_boto3_client, mock_resolve
    ):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "https://api.openai.com",
                "model": "x",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["104.18.32.47"]
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_rejects_non_http_scheme(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "ftp://10.0.0.5",
                "model": "x",
            }
        )
        mock_resolve.return_value = ["10.0.0.5"]
        self.assertIsNone(get_local_llm_config("octocat"))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_fallback_defaults_to_closed_when_invalid(
        self, mock_boto3_client, mock_resolve
    ):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://10.0.0.5:11434",
                "model": "x",
                "allow-private-cidrs": "true",
                "fallback": "bogus",
            }
        )
        mock_resolve.return_value = ["10.0.0.5"]
        cfg = get_local_llm_config("octocat")
        self.assertEqual(cfg["fallback"], "closed")

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_api_key_returned(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://10.0.0.5:11434",
                "model": "x",
                "api-key": "secret-key",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["10.0.0.5"]
        cfg = get_local_llm_config("octocat")
        self.assertEqual(cfg["api_key"], "secret-key")

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_empty_api_key_handled(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://10.0.0.5:11434",
                "model": "x",
                "api-key": "",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["10.0.0.5"]
        cfg = get_local_llm_config("octocat")
        self.assertEqual(cfg["api_key"], "")

    @patch("provider.aws._boto3_client")
    def test_returns_none_when_sender_login_empty(self, mock_boto3_client):
        self.assertIsNone(get_local_llm_config(""))

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_includes_tailscale_auth_key_when_set(
        self, mock_boto3_client, mock_resolve
    ):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://100.64.0.5:11434",
                "model": "qwen2.5-coder:32b",
                "allow-private-cidrs": "true",
                "tailscale-auth-key": "tskey-auth-foobar",
            }
        )
        mock_resolve.return_value = ["100.64.0.5"]
        cfg = get_local_llm_config("octocat")
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["tailscale_auth_key"], "tskey-auth-foobar")

    @patch("bot_pool._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_tailscale_auth_key_empty_when_unset(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://100.64.0.5:11434",
                "model": "qwen2.5-coder:32b",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["100.64.0.5"]
        cfg = get_local_llm_config("octocat")
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["tailscale_auth_key"], "")

    @patch("provider.aws._boto3_client")
    def test_uses_env_independent_ssm_path(self, mock_boto3_client):
        """Regression for handler.py:196 — local-llm config is per-user, not per-env.

        The lookup path must be /blitzlog/users/<login>/local-llm (the env-independent
        namespace the user-pool Terraform writes to), NOT /blitzlog/<env>/users/<login>/local-llm.
        Using the env-prefixed path caused get_local_llm_config to silently return
        None on ParameterNotFound, with no warning logged.
        """
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _local_llm_pages(
            {
                "endpoint": "http://100.64.0.5:11434",
                "model": "qwen2.5-coder:32b",
            }
        )
        get_local_llm_config("daniel-sarosi-gwc")
        called_path = mock_ssm.get_paginator.return_value.paginate.call_args.kwargs[
            "Path"
        ]
        self.assertEqual(called_path, "/blitzlog/users/daniel-sarosi-gwc/local-llm")
        self.assertNotIn("/blitzlog/dev/", called_path)
        self.assertNotIn("/blitzlog/prod/", called_path)


def _opencode_pages(params, login="octocat"):
    return [
        {
            "Parameters": [
                {
                    "Name": f"/blitzlog/users/{login}/opencode/{key}",
                    "Value": value,
                }
                for key, value in params.items()
            ]
        }
    ]


class TestGetOpencodeProfile(unittest.TestCase):
    """The per-user model + credential (issue #165, level 2 of the
    three-level model selection)."""

    def setUp(self):
        provider.reset_provider_singletons()

    @patch("provider.aws._boto3_client")
    def test_returns_none_without_a_login(self, mock_boto3_client):
        self.assertIsNone(get_opencode_profile(""))

    @patch("provider.aws._boto3_client")
    def test_returns_none_when_no_params(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = [{"Parameters": []}]
        self.assertIsNone(get_opencode_profile("octocat"))

    @patch("provider.aws._boto3_client")
    def test_returns_none_when_path_missing(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.side_effect = ClientError(
            {"Error": {"Code": "ParameterNotFound"}}, "GetParametersByPath"
        )
        self.assertIsNone(get_opencode_profile("octocat"))

    @patch("provider.aws._boto3_client")
    def test_reads_model_key_and_provider(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {
                "model": "anthropic/claude-sonnet-4",
                "api-key": "sk-ant-secret",
                "provider": "anthropic",
            }
        )
        profile = get_opencode_profile("octocat")
        self.assertIsNotNone(profile)
        self.assertEqual(profile.model, "anthropic/claude-sonnet-4")
        self.assertTrue(profile.has_api_key)
        self.assertEqual(profile.provider, "anthropic")
        self.assertEqual(profile.base_url, "")

    @patch("provider.aws._boto3_client")
    def test_never_returns_the_key_material(self, mock_boto3_client):
        """The credential must not cross back into the caller — only
        a boolean does. Key material in the Lambda's memory would
        end up in logs or in the rendered user-data."""
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {"api-key": "sk-ant-secret"}
        )
        profile = get_opencode_profile("octocat")
        self.assertTrue(profile.has_api_key)
        self.assertNotIn("sk-ant-secret", repr(profile))
        self.assertFalse(hasattr(profile, "api_key"))

    @patch("provider.aws._boto3_client")
    def test_no_key_means_no_credential(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {"model": "anthropic/claude-sonnet-4", "provider": "anthropic"}
        )
        profile = get_opencode_profile("octocat")
        self.assertFalse(profile.has_api_key)

    @patch("llm_guard._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_accepts_public_base_url(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {
                "model": "acme/llama",
                "api-key": "sk-secret",
                "provider": "acme",
                "base-url": "https://llm.example.com/v1",
            }
        )
        mock_resolve.return_value = ["93.184.216.34"]
        profile = get_opencode_profile("octocat")
        self.assertIsNotNone(profile)
        self.assertEqual(profile.base_url, "https://llm.example.com/v1")

    @patch("llm_guard._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_rejects_private_base_url_without_opt_in(
        self, mock_boto3_client, mock_resolve
    ):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {
                "model": "acme/llama",
                "api-key": "sk-secret",
                "provider": "acme",
                "base-url": "http://100.64.0.5:11434/v1",
            }
        )
        mock_resolve.return_value = ["100.64.0.5"]
        # The whole profile is rejected — falling back to the default
        # endpoint would move the user's key to a host they did not
        # choose.
        self.assertIsNone(get_opencode_profile("octocat"))

    @patch("llm_guard._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_accepts_private_base_url_with_opt_in(
        self, mock_boto3_client, mock_resolve
    ):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {
                "model": "acme/llama",
                "api-key": "sk-secret",
                "provider": "acme",
                "base-url": "http://100.64.0.5:11434/v1",
                "allow-private-cidrs": "true",
            }
        )
        mock_resolve.return_value = ["100.64.0.5"]
        profile = get_opencode_profile("octocat")
        self.assertIsNotNone(profile)
        self.assertEqual(profile.base_url, "http://100.64.0.5:11434/v1")

    @patch("llm_guard._resolve_endpoint_ips")
    @patch("provider.aws._boto3_client")
    def test_rejects_imds_base_url(self, mock_boto3_client, mock_resolve):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {
                "model": "acme/llama",
                "api-key": "sk-secret",
                "provider": "acme",
                "base-url": "http://169.254.169.254/latest",
            }
        )
        mock_resolve.return_value = ["169.254.169.254"]
        self.assertIsNone(get_opencode_profile("octocat"))

    @patch("provider.aws._boto3_client")
    def test_rejects_an_invalid_model(self, mock_boto3_client):
        """The per-user model lands in the EC2 user-data bash script,
        so an invalid value rejects the WHOLE profile — the buyer
        meant to run their own model, and silently falling back to the
        org model would not be what they asked for."""
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {
                "model": 'evil/x"; rm -rf / #',
                "api-key": "sk-secret",
                "provider": "evil",
            }
        )
        self.assertIsNone(get_opencode_profile("octocat"))

    @patch("provider.aws._boto3_client")
    def test_reads_the_env_independent_user_namespace(self, mock_boto3_client):
        mock_ssm = mock_boto3_client.return_value
        mock_ssm.get_paginator.return_value.paginate.return_value = _opencode_pages(
            {"model": "anthropic/claude-sonnet-4"}
        )
        get_opencode_profile("daniel-sarosi-gwc")
        called_path = mock_ssm.get_paginator.return_value.paginate.call_args.kwargs[
            "Path"
        ]
        self.assertEqual(called_path, "/blitzlog/users/daniel-sarosi-gwc/opencode")
        self.assertNotIn("/blitzlog/dev/", called_path)
        self.assertNotIn("/blitzlog/prod/", called_path)


if __name__ == "__main__":
    unittest.main()
