"""Tests for the Alicloud Packer tree + host bootstrap (issue #125).

Issue #125 adds a parallel host-image pipeline for Alicloud:

    infra/alicloud/packer/agent-ecs-ubuntu.pkr.hcl
    infra/alicloud/packer/scripts-ecs-ubuntu/

It is the Alicloud analogue of:

    infra/aws/packer/agent-docker-ubuntu.pkr.hcl
    infra/aws/packer/scripts-docker-ubuntu/

The point of the split is that the HOST IMAGE IS SINGLE-CLOUD BY
CONSTRUCTION — the AWS AMI bakes `aws s3` into the watchdog and the
Alicloud image bakes `ossutil`. So the two trees are near-duplicates
that differ in a small, enumerable set of places. These tests pin that
difference set so the two trees cannot drift apart silently:

  * the object-storage backend (`aws s3` vs `ossutil`),
  * the bucket env-var names (`S3_LOGS_BUCKET` vs `OSS_LOGS_BUCKET`),
  * the metadata endpoint (IMDSv2 at 169.254.169.254 vs the Aliyun
    metadata service at 100.100.100.200),
  * the secret backend (`aws ssm` vs `aliyun oos`),
  * the instance teardown (`aws ec2 terminate-instances` vs
    `aliyun ecs DeleteInstances`),
  * the metadata egress block (the AWS watchdog blocks 169.254.169.254;
    the Alicloud watchdog must block 100.100.100.200).

They also pin the fail-closed metadata block (issue #175): if the
`DOCKER-USER` rule cannot be installed, the agent container must NOT
start. A boundary that was not in force looked exactly like one that
was, and the gap went unnoticed for a release cycle.

Finally they pin the agent-image-id contract: the Alicloud Packer
publishes the image id to the OOS Parameter Store at
/blitzlog/<env>/agent-ami-id-ecs-ubuntu (the Alicloud `SecretStore`
implementation), and the compute provider reads it from there. If the
two sides disagree on the suffix, the Alicloud path silently falls
back to the public Ubuntu image and the baked agent image is never
used — the failure is invisible, so it is pinned here.
"""

import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ALICLOUD_PACKER_DIR = os.path.join(REPO_ROOT, "infra/alicloud/packer")
ALICLOUD_TEMPLATE = os.path.join(ALICLOUD_PACKER_DIR, "agent-ecs-ubuntu.pkr.hcl")
ALICLOUD_SCRIPTS_DIR = os.path.join(ALICLOUD_PACKER_DIR, "scripts-ecs-ubuntu")

AWS_SCRIPTS_DIR = os.path.join(REPO_ROOT, "infra/aws/packer/scripts-docker-ubuntu")
AWS_WATCHDOG = os.path.join(AWS_SCRIPTS_DIR, "watchdog.sh")

ALICLOUD_WATCHDOG = os.path.join(ALICLOUD_SCRIPTS_DIR, "watchdog.sh")
ALICLOUD_OSS_UPLOADER = os.path.join(ALICLOUD_SCRIPTS_DIR, "blitzlog_oss_uploader.sh")
ALICLOUD_01_SYSTEM = os.path.join(ALICLOUD_SCRIPTS_DIR, "01-system.sh")
ALICLOUD_02_SYSTEMD = os.path.join(ALICLOUD_SCRIPTS_DIR, "02-systemd.sh")
ALICLOUD_03_BAKE = os.path.join(ALICLOUD_SCRIPTS_DIR, "03-bake-images.sh")
ALICLOUD_05_PUBLISH = os.path.join(ALICLOUD_SCRIPTS_DIR, "05-publish-ami-id.sh")

AWS_OSS_UPLOADER = os.path.join(AWS_SCRIPTS_DIR, "blitzlog_uploader.sh")

# The metadata endpoints. The Aliyun metadata service is the
# IMDSv2 equivalent; the two MUST NOT be mixed up — a watchdog that
# reads the AWS endpoint on an ECS instance gets nothing, and one that
# blocks the wrong endpoint leaves the real one reachable from the
# container (issue #175).
AWS_METADATA_IP = "169.254.169.254"
ALICLOUD_METADATA_IP = "100.100.100.200"


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _strip_comments(src):
    """Return `src` with the bash comments removed.

    The Alicloud scripts DOCUMENT their differences from the AWS
    scripts in comments (e.g. "`aws s3 cp` → the `blitzlog_oss_*`
    library"), so a naive substring check for "aws s3" would flag
    the very documentation that keeps the two trees in sync. The
    checks that matter are about CODE — a stray `aws s3` CALL is a
    bug; a comment naming it is a feature.
    """
    lines = []
    for line in src.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        # Strip a trailing comment, respecting quotes so a '#' inside
        # a string is not mistaken for a comment start.
        out = []
        quote = None
        for ch in line:
            if quote:
                out.append(ch)
                if ch == quote:
                    quote = None
                continue
            if ch in ("'", '"'):
                quote = ch
                out.append(ch)
                continue
            if ch == "#":
                break
            out.append(ch)
        lines.append("".join(out))
    return "\n".join(lines)


class TestAlicloudPackerTreeExists(unittest.TestCase):
    """The tree itself must exist, with the same file names as the
    AWS tree (minus the token-poll loop, which has no Aliyun
    scheduler equivalent — see `TestAlicloudTreeOmitsAwsOnlyPieces`)."""

    def test_template_exists(self):
        self.assertTrue(
            os.path.isfile(ALICLOUD_TEMPLATE),
            f"{ALICLOUD_TEMPLATE} must exist",
        )

    def test_script_tree_exists(self):
        for path in (
            ALICLOUD_WATCHDOG,
            ALICLOUD_OSS_UPLOADER,
            ALICLOUD_01_SYSTEM,
            ALICLOUD_02_SYSTEMD,
            ALICLOUD_03_BAKE,
            ALICLOUD_05_PUBLISH,
        ):
            self.assertTrue(os.path.isfile(path), f"{path} must exist")

    def test_template_declares_the_alicloud_builder(self):
        src = _read(ALICLOUD_TEMPLATE)
        self.assertIn(
            'source "alicloud-ecs"',
            src,
            "the Alicloud template must use the alicloud-ecs builder, not "
            "the amazon-ebs one",
        )
        self.assertIn(
            "github.com/hashicorp/alicloud",
            src,
            "the required_plugins block must point at the alicloud plugin",
        )

    def test_template_provisions_every_script(self):
        """Every script in the tree must be wired into the build, or
        it never runs."""
        src = _read(ALICLOUD_TEMPLATE)
        for name in (
            "01-system.sh",
            "02-systemd.sh",
            "03-bake-images.sh",
            "05-publish-ami-id.sh",
            "watchdog.sh",
            "blitzlog_oss_uploader.sh",
            "blitzlog_token_poll.sh",
        ):
            self.assertIn(
                name,
                src,
                f"{name} must be referenced by the Packer template — a "
                "script that is not provisioned never runs",
            )

    def test_template_uploads_the_container_hardening_contract(self):
        """The hardening contract is shared with the AWS tree (it
        lives next to the agent image it describes). The Alicloud
        build must bake it too, or the watchdog's `source` of it
        fails and the agent never starts."""
        src = _read(ALICLOUD_TEMPLATE)
        self.assertIn(
            "container-hardening.env",
            src,
            "the Alicloud Packer build must upload the shared "
            "container-hardening.env contract",
        )
        self.assertIn(
            "packages/images/agent/container-hardening.env",
            src,
            "the contract must be read from its canonical location "
            "(packages/images/agent/), not copied into the packer tree",
        )


class TestAlicloudWatchdogUsesOssNotS3(unittest.TestCase):
    """The Alicloud watchdog must not speak S3/AWS at all. A stray
    `aws s3` call would fail at runtime with a swallowed `|| true`
    and the logs would silently never reach OSS."""

    @classmethod
    def setUpClass(cls):
        cls.aws = _read(AWS_WATCHDOG)
        cls.watchdog = _read(ALICLOUD_WATCHDOG)
        cls.watchdog_code = _strip_comments(cls.watchdog)
        cls.oss_uploader = _read(ALICLOUD_OSS_UPLOADER)
        cls.oss_uploader_code = _strip_comments(cls.oss_uploader)

    def test_watchdog_uses_the_oss_helpers(self):
        """The Alicloud watchdog must use the OSS verbs for the same
        operations the AWS watchdog performs with the S3 ones.

        Note the asymmetry, which is inherited from the AWS watchdog:
        the watchdog uses `put` (log + artifact upload) and `rm` (the
        bot-pool lock release), but NOT `get` or `ls` — the whisper
        model is downloaded at BAKE time (03-bake-images.sh) and the
        session-restore probe lives in the user-data bootstrap, not in
        the watchdog. The Alicloud watchdog must not drift into using
        extra verbs the AWS one does not, because each verb is a
        separate RAM grant.
        """
        for fn in ("blitzlog_oss_put", "blitzlog_oss_rm"):
            self.assertIn(fn, self.watchdog, f"{fn} must be used")

        # Parity with the AWS watchdog's verb usage. The regex is
        # anchored on a CALL (`blitzlog_s3_put `) so the library
        # FILENAME (`blitzlog_s3_uploader.sh`) does not count as a verb.
        aws_verbs = set(re.findall(r"\bblitzlog_s3_(put|get|rm|ls)\b", self.aws))
        alicloud_verbs = set(
            re.findall(r"\bblitzlog_oss_(put|get|rm|ls)\b", self.watchdog)
        )
        self.assertEqual(
            alicloud_verbs,
            aws_verbs,
            "the Alicloud watchdog must use exactly the OSS verbs the "
            "AWS watchdog uses — each verb is a separate RAM grant",
        )

    def test_watchdog_sources_the_baked_oss_library(self):
        self.assertIn(
            "source /usr/local/bin/blitzlog_oss_uploader.sh",
            self.watchdog,
            "the watchdog must source the AMI-baked OSS library",
        )

    def test_watchdog_has_no_aws_calls(self):
        """No `aws ` invocation and no `aws s3` URL may appear in the
        CODE. Comments naming the AWS equivalents are fine — they
        document the substitution."""
        for pattern in (r"\baws s3\b", r"\baws ssm\b", r"\baws ec2\b"):
            self.assertIsNone(
                re.search(pattern, self.watchdog_code),
                f"the Alicloud watchdog must not CALL {pattern!r} — it "
                "speaks OSS, not S3",
            )
        # The AWS metadata endpoint must not appear in code either.
        self.assertNotIn(
            AWS_METADATA_IP,
            self.watchdog_code,
            "the Alicloud watchdog must use the Aliyun metadata service, " "not IMDSv2",
        )

    def test_oss_uploader_has_no_aws_calls(self):
        for pattern in (r"\baws s3\b", r"\baws ssm\b", r"\baws ec2\b"):
            self.assertIsNone(
                re.search(pattern, self.oss_uploader_code),
                f"the Alicloud OSS library must not CALL {pattern!r}",
            )

    def test_bucket_env_vars_use_the_oss_names(self):
        """The env-var names must match what
        `lambda/scripts/alicloud/*` writes into /etc/blitzlog.env."""
        for var in ("OSS_LOGS_BUCKET", "OSS_LOG_PREFIX"):
            self.assertIn(
                var,
                self.watchdog_code,
                f"{var} must be read by the Alicloud watchdog — the "
                "Alicloud bootstrap writes that name, not the S3 one",
            )
        for var in ("S3_LOGS_BUCKET", "S3_LOG_PREFIX"):
            self.assertNotIn(
                var,
                self.watchdog_code,
                f"{var} is the AWS-side name; the Alicloud watchdog must "
                "use the OSS_ prefix",
            )
        # SESSION_ARCHIVE_* keep their name on both sides.
        self.assertIn("SESSION_ARCHIVE_BUCKET", self.watchdog_code)
        self.assertIn("SESSION_ARCHIVE_PREFIX", self.watchdog_code)

    def test_metadata_endpoint_is_the_aliyun_one(self):
        self.assertIn(
            ALICLOUD_METADATA_IP,
            self.watchdog,
            "the Alicloud watchdog must read the Aliyun metadata service",
        )
        self.assertIn(
            "X-aliyun-ecs-metadata-token",
            self.watchdog,
            "the Aliyun metadata token header has a different name from "
            "AWS's X-aws-ec2-metadata-token",
        )

    def test_secret_read_uses_oos(self):
        self.assertIn(
            "aliyun oos GetSecretParameter",
            self.watchdog,
            "the Alicloud watchdog reads parameters from the OOS Parameter "
            "Store, not SSM",
        )

    def test_terminate_uses_the_ecs_api(self):
        self.assertIn(
            "aliyun ecs DeleteInstances",
            self.watchdog,
            "the Alicloud watchdog must terminate the ECS instance through "
            "the ECS API",
        )


class TestAlicloudWatchdogReleasesTheInstance(unittest.TestCase):
    """The instance must actually go away when the run ends.

    Two things have to line up for that, and both were wrong.

    `DeleteInstances` releases an instance only when it is already
    Stopped. The default (`Force=false`) is a no-op for a Running
    instance — and the instance IS Running: the watchdog is releasing
    the box it is running on. The repo's own bake-cleanup sweep passes
    `--Force true` (scripts/alicloud/sweep-bake-resources.sh) and so
    does the provider (lambda/provider/alicloud.py — `force=True`), so
    the watchdog was the one caller that did not release anything.

    And the failure has to be VISIBLE. The call was wrapped in
    `2>/dev/null || true`, so a denied release looked exactly like a
    successful one: the run ended, the artifacts uploaded, the bot
    lock was released, and the instance sat there billing with nothing
    in the log to say why.
    """

    @classmethod
    def setUpClass(cls):
        cls.watchdog = _read(ALICLOUD_WATCHDOG)
        cls.watchdog_code = _strip_comments(cls.watchdog)

    def _terminate_command(self):
        """The `aliyun ecs DeleteInstances` invocation, with the shell
        line continuations joined into one logical command.

        Read from the comment-stripped source: the watchdog's header
        documents the AWS→Alicloud substitution in prose, and that
        prose names the very command this test is looking for.
        """
        lines = []
        buffer = ""
        for raw in self.watchdog_code.splitlines():
            stripped = raw.strip()
            buffer = f"{buffer} {stripped}".strip() if buffer else stripped
            if buffer.endswith("\\"):
                buffer = buffer[:-1].rstrip()
                continue
            lines.append(buffer)
            buffer = ""
        for line in lines:
            if "aliyun ecs DeleteInstances" in line:
                return line
        self.fail(
            "the watchdog no longer releases the instance with `aliyun ecs "
            "DeleteInstances` — update this test"
        )

    def test_terminate_forces_the_release(self):
        self.assertIn(
            "--Force true",
            self._terminate_command(),
            "DeleteInstances releases an instance only when it is already "
            "Stopped; without --Force true the call is a no-op for the "
            "Running instance the watchdog is running on",
        )

    def test_terminate_passes_the_instance_id_as_a_repeated_parameter(self):
        """`--InstanceId.1`, NOT `--InstanceId`.

        The API takes the instance ids as a REPEATED parameter, and the
        aliyun CLI only sends the indexed form — with the bare name the
        request goes out without the parameter and the API answers
        "MissingParameter: The input parameter \"InstanceId\" that is
        mandatory for processing this request is not supplied".
        """
        self.assertIn(
            "--InstanceId.1",
            self._terminate_command(),
            "the instance id must be passed as the indexed parameter "
            "--InstanceId.1 — the API takes it as a repeated parameter "
            "and the CLI drops the unindexed form",
        )
        self.assertNotIn(
            "--InstanceId ",
            self._terminate_command(),
            "the unindexed --InstanceId is silently dropped by the CLI",
        )

    def test_terminate_failure_is_not_swallowed(self):
        self.assertNotIn(
            "2>/dev/null",
            self._terminate_command(),
            "the release failure must reach the bootstrap log — a silent "
            "`2>/dev/null || true` made a denied release look like a "
            "successful one",
        )

    def test_terminate_failure_is_logged(self):
        self.assertRegex(
            self.watchdog_code,
            r"ERROR: failed to release ECS instance",
            "a failed release must be logged, and the operator needs the "
            "exact command to run by hand",
        )


class TestAlicloudWatchdogDeletesTheRunToken(unittest.TestCase):
    """The per-run installation token must not outlive the run.

    The watchdog deletes it from the OOS Parameter Store at teardown.
    The parameter holds a LIVE GitHub App installation token, so a
    denied delete leaves a credential sitting in the store that nobody
    ever rotates — and the failure was invisible, because the call was
    wrapped in `2>/dev/null || true`.
    """

    @classmethod
    def setUpClass(cls):
        cls.watchdog = _read(ALICLOUD_WATCHDOG)
        cls.watchdog_code = _strip_comments(cls.watchdog)
        cls.ram = _read(os.path.join(REPO_ROOT, "infra/alicloud/modules/core/ram.tf"))

    def test_the_agent_role_may_delete_the_token(self):
        """The ECS agent role needs `oos:DeleteSecretParameter` — the
        delete runs ON THE INSTANCE, with the instance RAM role. The
        AWS-side analogue is the `ssm:DeleteParameter` grant on the EC2
        agent role."""
        self.assertIn(
            '"oos:DeleteSecretParameter"',
            self.ram,
            "the ECS agent role must be granted oos:DeleteSecretParameter — "
            "the watchdog deletes the per-run installation token from the "
            "instance, with that role's credentials",
        )

    def test_the_delete_failure_is_logged(self):
        self.assertRegex(
            self.watchdog_code,
            r"ERROR: failed to delete the OOS token parameter",
            "a denied delete leaves a live credential in the store — the "
            "failure must be reported, not swallowed",
        )
        self.assertNotIn(
            '--region "$REGION" 2>/dev/null || true',
            self.watchdog_code,
            "the token delete must not be wrapped in a silent `|| true` — "
            "it holds a live credential",
        )

    def test_the_teardown_outcome_is_uploaded(self):
        """The host log must be uploaded AGAIN after the teardown steps.

        The first upload runs before the token delete and the instance
        release, so a failure in either left no record anywhere: the only
        copy was on the instance, which the release then destroyed. That
        is how a denied token delete stayed invisible for several runs.
        """
        self.assertIn(
            "backend-bootstrap-teardown.log",
            self.watchdog_code,
            "the watchdog must re-upload its log after the teardown steps, "
            "under a distinct key — otherwise the delete/release outcome "
            "dies with the instance",
        )
        delete_at = self.watchdog_code.index("DeleteSecretParameter")
        upload_at = self.watchdog_code.index("backend-bootstrap-teardown.log")
        release_at = self.watchdog_code.index("DeleteInstances")
        self.assertLess(
            delete_at,
            upload_at,
            "the teardown log must be uploaded AFTER the token delete, or it "
            "cannot record whether the delete worked",
        )
        self.assertLess(
            upload_at,
            release_at,
            "the teardown log must be uploaded BEFORE the instance is "
            "released, or the upload never happens",
        )


class TestAlicloudWatchdogEnforcesHostDeadlines(unittest.TestCase):
    """The instance must not be able to outlive its budget.

    The container-side idle watchdog is an opencode plugin, so it lives
    and dies with the opencode process: when opencode is OOM-killed
    (issue #143) the plugin dies with it, the entrypoint's `wait` blocks
    on the telegram bot, `docker run` never returns, and nothing is
    left to stop the run. The deadlines therefore live on the HOST.

    The run-length default is the value the pre-Docker AWS flow used — a
    `timeout 7200` around the agent command — so a run cannot outlive
    its budget on this path either. The AWS side has no equivalent yet;
    that is issue #200, and this test deliberately does not pin the
    absence.
    """

    @classmethod
    def setUpClass(cls):
        cls.watchdog = _read(ALICLOUD_WATCHDOG)
        cls.watchdog_code = _strip_comments(cls.watchdog)

    def test_the_run_length_cap_defaults_to_two_hours(self):
        self.assertIn(
            'MAX_RUN_SECONDS="${BLITZLOG_MAX_RUN_SECONDS:-7200}"',
            self.watchdog_code,
            "the run-length cap must default to 7200 s — the value the "
            "pre-Docker AWS flow used (`timeout 7200`)",
        )

    def test_the_idle_cap_has_a_default(self):
        self.assertIn(
            'IDLE_SECONDS="${BLITZLOG_IDLE_SECONDS:-3600}"',
            self.watchdog_code,
            "the idle cap must have a default — an unset variable would "
            "abort the watchdog under `set -u`",
        )

    def test_the_idle_cap_reads_the_activity_heartbeat(self):
        self.assertIn(
            "/workspace/.activity",
            self.watchdog_code,
            "the idle cap must read the heartbeat the opencode plugin "
            "writes while the agent is working",
        )

    def test_a_stale_heartbeat_cannot_be_mistaken_for_a_fresh_one(self):
        """The heartbeat carries epoch milliseconds, so the deadline does
        not depend on the mtime surviving the bind mount — and a
        leftover file from an earlier run cannot make the deadline look
        expired the moment the container starts."""
        self.assertIn(
            "rm -f /workspace/.activity",
            self.watchdog_code,
            "a leftover heartbeat from an earlier run must be cleared "
            "before the container starts",
        )

    def test_an_unreadable_heartbeat_does_not_fire_the_deadline(self):
        """The plugin writes the heartbeat atomically, but the host must
        not depend on that: a heartbeat it cannot read is not evidence
        that the agent has been silent since the beginning of time. It
        keeps the last value it read and moves on."""
        self.assertIn(
            "last_active=",
            self.watchdog_code,
            "the deadline watcher must remember the last heartbeat it " "read",
        )
        self.assertIn(
            "''|*[!0-9]*)",
            self.watchdog_code,
            "an empty or non-numeric heartbeat must be ignored, not read "
            "as activity that never happened",
        )

    def test_each_deadline_names_its_reason(self):
        for reason in ("run_length_cap", "idle_timeout"):
            self.assertIn(
                f'"{reason}"',
                self.watchdog_code,
                f"{reason} must reach the run's metadata.json so the "
                "operator can tell which deadline fired",
            )

    def test_the_deadline_archives_the_session_before_the_sigterm(self):
        """The graceful path runs assisted-shutdown.sh INSIDE the
        container — it is what exports the session, writes metadata.json
        and notifies the user on Telegram. A bare `docker kill` would
        lose the archive."""
        exec_at = self.watchdog_code.index("assisted-shutdown.sh")
        kill_at = self.watchdog_code.index("docker kill --signal TERM blitzlog-agent")
        self.assertLess(
            exec_at,
            kill_at,
            "the session must be archived BEFORE the container is "
            "stopped — otherwise a deadline-triggered shutdown loses it",
        )

    def test_a_container_that_ignores_sigterm_is_escalated(self):
        self.assertIn(
            "--signal KILL",
            self.watchdog_code,
            "a container that ignores SIGTERM would keep `docker run` "
            "blocked and the instance billing — the exact failure the "
            "deadline exists to prevent",
        )

    def test_the_deadline_watcher_is_stopped_with_the_container(self):
        self.assertIn(
            'kill "$DEADLINE_PID"',
            self.watchdog_code,
            "the deadline watcher must be killed when the container "
            "exits — otherwise it fires against a container that is gone",
        )

    def test_the_plugin_owns_no_deadline(self):
        """The host owns the deadline, so the plugin's own shutdown timer
        is switched off. Two timers racing would send the user two
        Telegram notices for one shutdown."""
        self.assertIn(
            '-e "BLITZLOG_IDLE_SHUTDOWN_MINUTES=0"',
            self.watchdog_code,
            "the container must be told that the HOST owns the deadline",
        )
        self.assertIn(
            '-e "BLITZLOG_IDLE_DEADLINE_MINUTES=$((IDLE_SECONDS / 60))"',
            self.watchdog_code,
            "the plugin needs the host's deadline so its idle ping can "
            "say how long is actually left",
        )


class TestAlicloudMetadataBlockIsFailClosed(unittest.TestCase):
    """Issue #175: the container must not be able to reach the
    instance metadata service and assume the instance role.

    The AWS watchdog blocks 169.254.169.254 and REFUSES to start the
    agent if the rule cannot be installed. The Alicloud watchdog must
    block 100.100.100.200 and behave the same way — the best-effort
    version of this boundary was worse than useless, because a
    boundary that was not in force looked exactly like one that was.
    """

    @classmethod
    def setUpClass(cls):
        cls.watchdog = _read(ALICLOUD_WATCHDOG)

    def test_blocks_the_aliyun_metadata_ip(self):
        self.assertIn(
            f"DOCKER-USER -d {ALICLOUD_METADATA_IP} -j DROP",
            self.watchdog,
            "the DOCKER-USER rule must target the Aliyun metadata IP",
        )

    def test_does_not_block_the_aws_metadata_ip(self):
        self.assertNotIn(
            f"DOCKER-USER -d {AWS_METADATA_IP}",
            self.watchdog,
            "the Alicloud watchdog must not carry the AWS IMDS rule",
        )

    def test_refuses_to_start_when_the_block_fails(self):
        self.assertIn(
            "refusing to start the agent container",
            self.watchdog,
            "the watchdog must refuse to start the agent when the "
            "metadata block cannot be installed",
        )
        # The refusal must be wired to the block function's exit
        # status, not merely logged.
        self.assertRegex(
            self.watchdog,
            r"if block_metadata_from_container; then\s*\n\s*run_agent_container",
            "the container start must be guarded by the block function's "
            "exit status",
        )

    def test_disables_metadata_in_the_sdk_too(self):
        """Defense in depth: the network rule blocks the path, and the
        SDK-level switch stops the client falling back to the instance
        role even if the path were open."""
        self.assertIn(
            "ALIBABA_CLOUD_ECS_METADATA_DISABLED=true",
            self.watchdog,
            "the container must get an SDK-level metadata-disable switch, "
            "the Alicloud analogue of AWS_EC2_METADATA_DISABLED",
        )
        self.assertIn(
            "ALIBABA_CLOUD_IMDSV1_DISABLED=true",
            self.watchdog,
            "IMDSv1 must be disabled too — the Aliyun SDK falls back to "
            "it when the v2 token path is unavailable",
        )


class TestAlicloudWatchdogMirrorsAwsStructure(unittest.TestCase):
    """The two watchdogs must stay structurally parallel. The host
    image is single-cloud by construction, so the difference between
    the two trees is a small enumerable set of substitutions — a
    structural drift means one of them missed a change."""

    @classmethod
    def setUpClass(cls):
        cls.aws = _read(AWS_WATCHDOG)
        cls.alicloud = _read(ALICLOUD_WATCHDOG)
        cls.alicloud_code = _strip_comments(cls.alicloud)

    def test_both_have_the_same_lifecycle_steps(self):
        """Same ordering: load image → start container → wait → upload
        logs → upload artifacts → release lock → cleanup → terminate."""
        for marker in (
            "docker load -i /opt/blitzlog/images/blitzlog-agent.tar.gz",
            "rm -f /workspace/.shutdown",
            "blitzlog_oss_put",
            "blitzlog_oss_rm",
            "docker rm -f blitzlog-agent",
        ):
            self.assertIn(marker, self.alicloud, f"{marker} must be present")

        # The order matters: the uploads and the lock release must come
        # BEFORE the instance teardown, or the artifacts are lost.
        put_at = self.alicloud_code.index("blitzlog_oss_put")
        rm_at = self.alicloud_code.index("blitzlog_oss_rm")
        term_at = self.alicloud_code.index("aliyun ecs DeleteInstances")
        self.assertLess(put_at, rm_at, "uploads must precede the lock release")
        self.assertLess(rm_at, term_at, "the lock release must precede teardown")

    def test_both_write_the_etc_blitzlog_env_file(self):
        """The bootstrap writes /etc/blitzlog.env and the watchdog
        re-writes it. Both trees must do this, or the container gets
        no env at all."""
        self.assertIn("cat > /etc/blitzlog.env <<ENVEOF", self.aws)
        self.assertIn("cat > /etc/blitzlog.env <<ENVEOF", self.alicloud)

    def test_both_source_the_hardening_contract(self):
        self.assertIn("source /usr/local/bin/container-hardening.env", self.aws)
        self.assertIn("source /usr/local/bin/container-hardening.env", self.alicloud)

    def test_both_load_the_same_baked_image_path(self):
        self.assertIn(
            "source /root/blitzlog.env",
            self.alicloud,
            "the watchdog must source the Packer-baked agent-image spec",
        )


class TestAlicloudOssUploaderParity(unittest.TestCase):
    """The OSS library is the analogue of `blitzlog_uploader.sh`
    (issue #123). Same four verbs, same return-code contract."""

    @classmethod
    def setUpClass(cls):
        cls.aws = _read(AWS_OSS_UPLOADER)
        cls.oss = _read(ALICLOUD_OSS_UPLOADER)

    def test_same_function_names(self):
        for fn in (
            "blitzlog_s3_put",
            "blitzlog_s3_get",
            "blitzlog_s3_rm",
            "blitzlog_s3_ls",
        ):
            self.assertIn(fn, self.aws, f"the AWS library must define {fn}")
        for fn in (
            "blitzlog_oss_put",
            "blitzlog_oss_get",
            "blitzlog_oss_rm",
            "blitzlog_oss_ls",
        ):
            self.assertIn(fn, self.oss, f"the Alicloud library must define {fn}")

    def test_uses_ossutil(self):
        self.assertIn("ossutil cp", self.oss)
        self.assertIn("ossutil rm", self.oss)
        self.assertIn("ossutil ls", self.oss)

    def test_region_fallback_chain_matches_the_aws_shape(self):
        """Both libraries resolve the region as
        explicit arg > $REGION > provider-specific default."""
        self.assertIn("_bl_uploader_region", self.aws)
        self.assertIn("_bl_oss_uploader_region", self.oss)
        self.assertIn("ALIBABA_CLOUD_REGION", self.oss)

    def test_error_lines_use_the_oss_wording(self):
        self.assertIn("ERROR: OSS put failed", self.oss)
        self.assertIn("ERROR: OSS get failed", self.oss)
        self.assertIn("ERROR: OSS rm failed", self.oss)
        self.assertIn("ERROR: OSS ls failed", self.oss)


class TestAlicloudSystemAndSystemdScripts(unittest.TestCase):
    """01-system.sh installs the Alicloud CLIs; 02-systemd.sh
    installs the unit + the baked libraries."""

    @classmethod
    def setUpClass(cls):
        cls.system = _read(ALICLOUD_01_SYSTEM)
        cls.systemd = _read(ALICLOUD_02_SYSTEMD)

    def test_system_installs_the_aliyun_cli_and_ossutil(self):
        self.assertIn("aliyun-cli-linux", self.system)
        self.assertIn("ossutil", self.system)
        self.assertIn("/usr/local/bin/aliyun", self.system)
        self.assertIn("/usr/local/bin/ossutil", self.system)

    def test_system_installs_iptables(self):
        """The watchdog's DOCKER-USER rule needs iptables, and it
        REFUSES to start the agent without it. It must be an explicit
        dependency, not a transitive one."""
        self.assertIn("iptables", self.system)

    def test_system_installs_docker(self):
        self.assertIn("docker-ce", self.system)

    def test_systemd_installs_the_agent_service_unit(self):
        self.assertIn(
            "/etc/systemd/system/blitzlog-agent.service",
            self.systemd,
            "the Alicloud image needs the blitzlog-agent.service unit — "
            "without it `systemctl start blitzlog-agent.service` in the "
            "bootstrap fails and the agent never runs (issue #125)",
        )
        self.assertIn("ExecStart=/usr/local/bin/watchdog.sh", self.systemd)
        self.assertIn(
            "sudo systemctl enable blitzlog-agent.service",
            self.systemd,
            "the unit must be ENABLED so it starts on boot, not only when "
            "started by hand",
        )

    def test_systemd_installs_the_oss_library(self):
        self.assertIn(
            "/usr/local/bin/blitzlog_oss_uploader.sh",
            self.systemd,
            "the OSS library must be installed at the path the watchdog "
            "and the user-data bootstrap source it from",
        )

    def test_systemd_installs_the_hardening_contract(self):
        self.assertIn("/usr/local/bin/container-hardening.env", self.systemd)


class TestAlicloudBakeAndPublishScripts(unittest.TestCase):
    """03-bake-images.sh bakes the agent image + whisper model;
    05-publish-ami-id.sh publishes the image id to the OOS
    Parameter Store."""

    @classmethod
    def setUpClass(cls):
        cls.bake = _read(ALICLOUD_03_BAKE)
        cls.publish = _read(ALICLOUD_05_PUBLISH)

    def test_bake_pulls_the_agent_image(self):
        self.assertIn("ghcr.io/great-wall-connect/blitzlog-agent", self.bake)
        self.assertIn("docker pull", self.bake)
        self.assertIn("docker save", self.bake)

    def test_bake_writes_the_agent_image_spec(self):
        """The watchdog sources /root/blitzlog.env for the repo + tag."""
        self.assertIn("/root/blitzlog.env", self.bake)
        self.assertIn("AGENT_IMAGE_REPO", self.bake)
        self.assertIn("AGENT_IMAGE_TAG", self.bake)

    def test_bake_downloads_the_whisper_model_from_oss(self):
        self.assertIn("blitzlog_oss_get", self.bake)
        self.assertIn("/opt/whisper-stt/models", self.bake)

    def test_publish_writes_to_oos(self):
        """The Alicloud `SecretStore` is the OOS Parameter Store, so
        the image id must be published there — not to SSM (invisible
        to the Alicloud path)."""
        self.assertIn("aliyun oos CreateSecretParameter", self.publish)
        self.assertIn("aliyun oos UpdateSecretParameter", self.publish)

    def test_publish_uses_the_aliyun_parameter_path(self):
        self.assertIn(
            "agent-ami-id-ecs-ubuntu",
            self.publish,
            "the published secret name must match the suffix the "
            "AlicloudCompute provider reads",
        )
        # OOS parameter names carry NO leading slash — the RAM ARN
        # (`acs:oos:<region>:<account>:secretparameter/<name>`)
        # would otherwise double it and the grant would stop
        # matching. The AWS-side SSM path does have the slash, so the
        # two clouds differ here.
        self.assertIn('PARAM="blitzlog/${BLITZLOG_ENV}', self.publish)
        self.assertNotIn(
            'PARAM="/blitzlog/${BLITZLOG_ENV}',
            self.publish,
            "the OOS parameter name must not carry a leading slash",
        )

    def test_publish_encrypts_with_the_shared_cmk(self):
        """The published image id must sit under the account's CMK.

        Without a key it lands on OOS's default service key, and the
        readers would need a grant on that key instead of the CMK
        they already have — a grant that only exists for the keys the
        deployment knows about.
        """
        self.assertIn(
            "blitzlog/shared/kms-key-id",
            self.publish,
            "the publish script must read the CMK id the bootstrap " "stack publishes",
        )
        self.assertIn(
            '--KeyId "$KMS_KEY_ID"',
            self.publish,
            "the published parameter must be encrypted with the shared " "CMK",
        )

    def test_publish_does_not_write_to_ssm(self):
        self.assertNotIn(
            "aws ssm put-parameter",
            self.publish,
            "the Alicloud publish path must not write to SSM — the "
            "Alicloud SecretStore reads the OOS Parameter Store",
        )


class TestAlicloudTemplateMatchesTheBuilderSchema(unittest.TestCase):
    """The `alicloud-ecs` builder does not accept the AWS builder's
    attribute names, and the mismatch is silent until the build runs.

    `image_id` / `system_disk` are amazon-ebs spellings; the Alicloud
    builder calls them `source_image` and `system_disk_mapping`. A
    template carrying the wrong names fails at build time with a
    confusing "unsupported argument" rather than at review time, so
    the names are pinned here.

    The builder also requires the network placement to be explicit:
    with `vpc_id` unset it creates a throwaway VPC of its own, and
    `source_image` has no "newest matching image" filter the way the
    AWS builder's `source_ami_filter` does — the image id has to be
    named.
    """

    @classmethod
    def setUpClass(cls):
        cls.template = _read(ALICLOUD_TEMPLATE)

    def test_uses_the_alicloud_source_image_key(self):
        self.assertIn(
            "source_image",
            self.template,
            "the Alicloud builder's key is `source_image`, not the "
            "amazon-ebs `image_id`",
        )
        self.assertNotIn(
            "image_id ",
            self.template,
            "`image_id` is an amazon-ebs attribute; the Alicloud builder " "rejects it",
        )

    def test_uses_the_alicloud_system_disk_block(self):
        self.assertIn(
            "system_disk_mapping",
            self.template,
            "the Alicloud builder's disk block is `system_disk_mapping`",
        )
        self.assertNotIn(
            "system_disk {",
            self.template,
            "`system_disk` is an amazon-ebs block; the Alicloud builder " "rejects it",
        )

    def test_pins_the_network_placement(self):
        """The build instance must land in the account's own VPC, not
        a throwaway one the plugin creates and then deletes."""
        for key in ("vpc_id", "vswitch_id", "zone_id"):
            self.assertIn(
                key,
                self.template,
                f"{key} must be set — the builder creates its own VPC "
                "when it is not told which one to use",
            )

    def test_takes_the_elastic_ip_from_outside(self):
        """The builder only reaches a VPC instance over an EIP, and it
        cannot allocate one itself: its EIP allocation and the
        RunInstances call share one bandwidth setting, and the two
        constraints contradict each other — the EIP call rejects a
        bandwidth below 1 (`IllegalParam.Bandwidth`), while a
        non-zero bandwidth makes ECS hand the instance an ECS-managed
        public IP that cannot be replaced by an EIP. So the EIP comes
        in from outside — the bake job allocates one per build and
        releases it when the build ends."""
        self.assertIn(
            "eip_id",
            self.template,
            "the build instance's public address must come from an EIP "
            "the caller supplies",
        )
        m = re.search(
            r'variable "eip_id" \{(.*?)\n\}',
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "eip_id must be declared as a variable")
        self.assertNotIn(
            "default",
            m.group(1),
            "eip_id must be required — the builder cannot allocate one "
            "itself, so a default would fail later and less clearly",
        )

    def test_the_instance_gets_no_public_ip_of_its_own(self):
        """An ECS-managed public IP ("natpublicip") and an EIP are
        mutually exclusive: Alicloud refuses to associate the EIP with
        an instance that already has one
        (`EIP_CAN_NOT_ASSOCIATE_WITH_PUBLIC_IP`). The instance's only
        public address is the EIP."""
        for key in ("internet_charge_type", "internet_max_bandwidth_out"):
            self.assertNotRegex(
                self.template,
                rf"(?m)^\s*{key}\s*=",
                f"{key} asks ECS for a public IP on the build instance, "
                "which then blocks the EIP association",
            )

    def test_requests_a_public_address(self):
        """The plugin's SSH communicator connects to the instance's
        public IP; without one the build hangs on the first
        provisioner."""
        self.assertIn(
            "associate_public_ip_address",
            self.template,
            "the build instance needs a public IP for the SSH "
            "communicator to reach it",
        )

    def test_the_build_instance_has_a_ram_role(self):
        """ossutil fetches the whisper model from OSS in
        `EcsRamRole` mode, which takes the credentials from the RAM
        role attached to the INSTANCE. Without a role there are no
        credentials, and the model download fails."""
        self.assertIn(
            "ecs_ram_role_name",
            self.template,
            "the build instance needs a RAM role — ossutil reads the "
            "instance's role credentials from the metadata service",
        )

    def test_source_image_default_is_arm64(self):
        """The ghcr agent container image is ARM64-only, so an x86
        source image would refuse to boot it."""
        m = re.search(
            r'variable "source_image_id".*?default\s*=\s*"([^"]+)"',
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "source_image_id must have a default")
        self.assertIn(
            "arm64",
            m.group(1),
            "the default source image must be the ARM64 one — the agent "
            "container image is arm64-only",
        )

    def test_instance_type_default_is_arm64(self):
        m = re.search(
            r'variable "instance_type".*?default\s*=\s*"([^"]+)"',
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "instance_type must have a default")
        self.assertIn(
            "g8y",
            m.group(1),
            "the default build instance type must be an ARM64 family — "
            "the agent container image is arm64-only",
        )


class TestAlicloudSystemInstallIsArchAware(unittest.TestCase):
    """The build instance is ARM64 and the host CLIs are per-arch
    binaries. Installing the amd64 build on an arm64 host produces a
    host where every ossutil / aliyun call fails with
    "exec format error" — and the bake's own steps fail that way,
    so the bake never completes.

    The ossutil 2.x binaries are published as per-arch zips whose
    version is read from an upstream version file; the aliyun CLI
    tarballs are published per arch too, and both are pinned so the
    two paths cannot drift.
    """

    @classmethod
    def setUpClass(cls):
        cls.system = _read(ALICLOUD_01_SYSTEM)

    def test_selects_the_aliyun_cli_by_architecture(self):
        self.assertIn(
            'case "$(uname -m)" in',
            self.system,
            "the aliyun CLI install must select the tarball by " "architecture",
        )
        self.assertIn(
            "aliyun-cli-linux-3.5.4-arm64.tgz",
            self.system,
            "the arm64 aliyun CLI tarball must be selected on arm64 hosts",
        )
        self.assertIn(
            "aliyun-cli-linux-3.5.4-amd64.tgz",
            self.system,
            "the amd64 aliyun CLI tarball must be selected on x86 hosts",
        )

    def test_selects_ossutil_by_architecture(self):
        self.assertIn(
            'case "$(uname -m)" in',
            self.system,
            "the ossutil install must select the archive by architecture",
        )
        self.assertIn(
            "ossutil-linux-${OSSUTIL_ARCH}.zip",
            self.system,
            "the ossutil archive name must carry the resolved arch",
        )

    def test_ossutil_version_is_not_hardcoded(self):
        """The 2.0.5 ossutil path the script used to pin now 404s;
        the live binaries are published under a versioned /v2/ path
        whose version is read from an upstream file."""
        self.assertIn(
            "ossutil/v2/version.txt",
            self.system,
            "the ossutil version must be resolved from the upstream " "version file",
        )
        self.assertNotIn(
            "ossutil/2.0.5/ossutil64",
            self.system,
            "the ossutil 2.0.5 path is dead (404) — it must not be pinned",
        )

    def test_installs_unzip(self):
        """ossutil ships as a zip."""
        self.assertIn(
            "unzip",
            self.system,
            "unzip must be installed — ossutil ships as a zip archive",
        )

    def test_docker_repo_line_is_arch_aware(self):
        """A hardcoded `arch=arm64` breaks the x86 path, and the
        wrong-arch package set breaks the arm64 one."""
        self.assertIn(
            "dpkg --print-architecture",
            self.system,
            "the Docker apt repo line must use the running machine's " "architecture",
        )


class TestAlicloudCliIsNotAskedForJsonOutput(unittest.TestCase):
    """aliyun CLI 3.x's `--output` is the TABLE formatter
    (`--output cols=Field1,Field2 [rows=jmesPath]`) — it rejects
    `json` with "bad flag format --output with field cols= required".

    The CLI's default output is already JSON, so the flag must not be
    passed. It fails at the call, not at review: the bake's publish
    post-processor died with exactly that error after the image had
    been baked.

    `aws` still takes `--output json` — that is a different CLI — so
    the check is per aliyun invocation, not per file.
    """

    # The files that shell out to the aliyun CLI.
    FILES = (
        "infra/alicloud/packer/scripts-ecs-ubuntu/05-publish-ami-id.sh",
        "infra/alicloud/packer/scripts-ecs-ubuntu/watchdog.sh",
        "lambda/scripts/alicloud/_common.py",
        ".github/workflows/release.yml",
    )

    @staticmethod
    def _aliyun_calls_with_output_json(text: str) -> list[str]:
        """Every `--output json` that belongs to an aliyun invocation.

        The invocations span several lines, so the flag is attributed
        to the aliyun command that opens its continuation window.
        Comment lines are skipped — the rationale for not passing the
        flag mentions the flag.
        """
        lines = text.splitlines()
        hits = []
        for i, line in enumerate(lines):
            if "--output json" not in line or line.lstrip().startswith("#"):
                continue
            window = "\n".join(
                l
                for l in lines[max(0, i - 12) : i + 1]
                if not l.lstrip().startswith("#")
            )
            if "aliyun " in window:
                hits.append(f"line {i + 1}: {line.strip()}")
        return hits

    def test_no_aliyun_call_asks_for_json_output(self):
        for rel in self.FILES:
            path = os.path.join(REPO_ROOT, rel)
            hits = self._aliyun_calls_with_output_json(_read(path))
            self.assertEqual(
                hits,
                [],
                f"{rel}: the aliyun CLI rejects `--output json` — its "
                f"--output is the table formatter and the default output "
                f"is JSON: {hits}",
            )


class TestAlicloudOssAuthUsesRamRoleAndRegion(unittest.TestCase):
    """ossutil v2 signs with SigV4 and needs the region as its own
    parameter — the `-e` endpoint alone is not enough ("region must
    be set in sign version 4"). It also does not read the
    ALIBABA_CLOUD_* variables the Alicloud SDKs use, and on an ECS
    instance the credentials come from the instance's RAM role via the
    metadata service.

    The consequence of getting this wrong is silent: the bake's
    model download fails, and at runtime every log upload fails behind
    a `|| true` swallow.
    """

    @classmethod
    def setUpClass(cls):
        cls.uploader = _read(ALICLOUD_OSS_UPLOADER)
        cls.uploader_code = _strip_comments(cls.uploader)

    def test_invocations_go_through_the_auth_wrapper(self):
        for verb in ("cp", "ls", "rm"):
            self.assertIn(
                f'_bl_oss_uploader_ossutil "$region" {verb} ',
                self.uploader_code,
                f"every ossutil {verb} must go through the wrapper that "
                "adds the region + RAM-role arguments",
            )

    def test_wrapper_passes_the_region(self):
        self.assertIn(
            "OSS_REGION=",
            self.uploader_code,
            "ossutil must be given the region — SigV4 rejects the "
            "request without it",
        )

    def test_wrapper_forwards_the_resolved_region(self):
        """The region the CALLER resolved must reach ossutil.

        The wrapper used to re-derive the region from the
        environment, which silently dropped it at bake time: there the
        region travels as `ALICLOUD_REGION` and neither `$REGION` nor
        `$ALIBABA_CLOUD_REGION` exists, so ossutil was called without
        a signing region and refused the request with "region must be
        set in sign version 4"."""
        self.assertIn(
            'ossutil --region "$region" --mode EcsRamRole',
            self.uploader_code,
            "the wrapper must hand ossutil the region the caller "
            "resolved — re-deriving it from the environment drops it "
            "whenever the caller knows the region and the environment "
            "does not",
        )

    def test_the_resolver_knows_the_bake_region_variable(self):
        """The bake's region travels as `ALICLOUD_REGION` — the
        resolver has to look at it."""
        self.assertIn(
            "ALICLOUD_REGION",
            self.uploader_code,
            "the region resolver must know the bake's env-var name",
        )

    def test_wrapper_uses_the_ecs_ram_role_mode(self):
        self.assertIn(
            "--mode EcsRamRole",
            self.uploader_code,
            "ossutil must read the instance RAM role from the metadata " "service",
        )

    def test_no_bare_ossutil_invocations_remain(self):
        """A bare `ossutil cp` would bypass the wrapper and fail with
        the SigV4 region error."""
        for verb in ("cp", "ls", "rm"):
            self.assertIsNone(
                re.search(
                    rf"(?<!_bl_oss_uploader_)\bossutil {verb}\b", self.uploader_code
                ),
                f"every `ossutil {verb}` must go through " "_bl_oss_uploader_ossutil",
            )


class TestAlicloudImageIdContractIsConsistent(unittest.TestCase):
    """The publish path and the read path must agree on the secret
    name. If they disagree, the Alicloud path silently falls back to
    the public Ubuntu image and the baked agent image is never used —
    an invisible failure, which is why it is pinned here."""

    def test_publish_suffix_matches_the_provider_suffix(self):
        provider_src = _read(os.path.join(REPO_ROOT, "lambda/provider/alicloud.py"))
        self.assertIn(
            'agent_image_param_suffix = "agent-ami-id-ecs-ubuntu"',
            provider_src,
            "the Alicloud compute provider must read the same suffix the "
            "Packer post-processor publishes",
        )
        publish_src = _read(ALICLOUD_05_PUBLISH)
        self.assertIn("agent-ami-id-ecs-ubuntu", publish_src)

    def test_the_two_clouds_use_different_suffixes(self):
        """The AWS suffix would point at an SSM parameter the
        OOS-backed Alicloud store cannot read, and vice versa."""
        aws_provider = _read(os.path.join(REPO_ROOT, "lambda/provider/aws.py"))
        alicloud_provider = _read(
            os.path.join(REPO_ROOT, "lambda/provider/alicloud.py")
        )
        self.assertIn("agent-ami-id-docker-ubuntu", aws_provider)
        self.assertIn("agent-ami-id-ecs-ubuntu", alicloud_provider)


class TestThePublishScriptSurvivesAMissingParameter(unittest.TestCase):
    """The FIRST bake for an environment must be able to publish.

    `05-publish-ami-id.sh` asks "does this parameter already exist, and
    under which key?" before it creates one. For an environment whose
    parameter does not exist yet, `aliyun` answers on stderr and exits
    non-zero — and under `set -o pipefail` + `set -e` that aborted the
    whole post-processor. Packer then reported

        Post-processor failed: Script exited with non-zero exit status: 2
        Builds finished but no artifacts were created

    after the image had been built successfully: the bake paid for the
    instance and threw the image away. Dev never hit it because its
    parameter already existed; prod's first bake did.

    These tests run the REAL script against a fake `aliyun` on PATH —
    the CLI is the only thing that talks to Alicloud.
    """

    FAKE_ALIYUN = """#!/bin/bash
# Args: oos <Verb> [--Name X] ...
verb="${2:-}"
case "$verb" in
    GetParameter)
        # blitzlog/shared/kms-key-id — the account CMK.
        echo '{"Parameter":{"Value":"fake-key-id"}}'
        ;;
    GetSecretParameter)
        # The image-id parameter does not exist yet: the real CLI
        # writes the error to stderr and exits non-zero.
        if [ "${FAKE_PARAM_EXISTS:-0}" = "1" ]; then
            echo '{"Parameter":{"KeyId":"fake-key-id","Value":"m-old"}}'
            exit 0
        fi
        echo 'the specified parameter does not exist' >&2
        exit 1
        ;;
    CreateSecretParameter)
        echo '{"Parameter":{"Name":"created"}}'
        ;;
    UpdateSecretParameter)
        echo '{"Parameter":{"Name":"updated"}}'
        ;;
    DeleteSecretParameter)
        echo '{}'
        ;;
    *)
        echo '{}'
        ;;
esac
"""

    def _run(self, param_exists: bool):
        import json
        import shutil
        import stat
        import subprocess
        import tempfile

        tmp = tempfile.mkdtemp(prefix="blitzlog-publish-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)

        manifest = os.path.join(tmp, "manifest.json")
        with open(manifest, "w", encoding="utf-8") as fh:
            json.dump({"builds": [{"artifact_id": "cn-hongkong:m-fake-image"}]}, fh)

        bindir = os.path.join(tmp, "bin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "aliyun")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(self.FAKE_ALIYUN)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)

        env = dict(os.environ)
        env["PATH"] = f"{bindir}:{env['PATH']}"
        env["BLITZLOG_ENV"] = "prod"
        env["ALICLOUD_REGION"] = "cn-hongkong"
        env["PACKER_MANIFEST"] = manifest
        env["FAKE_PARAM_EXISTS"] = "1" if param_exists else "0"

        return subprocess.run(
            ["bash", ALICLOUD_05_PUBLISH],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    @unittest.skipUnless(
        __import__("shutil").which("jq"),
        "the publish script reads the manifest with jq",
    )
    def test_publishes_when_the_parameter_does_not_exist_yet(self):
        result = self._run(param_exists=False)
        self.assertEqual(
            result.returncode,
            0,
            "the first bake for an environment must publish — a missing "
            "parameter makes `aliyun` exit non-zero, and under pipefail + "
            f"set -e that must not abort the post-processor. "
            f"stdout={result.stdout!r} stderr={result.stderr!r}",
        )
        self.assertIn("Published m-fake-image", result.stdout)

    @unittest.skipUnless(
        __import__("shutil").which("jq"),
        "the publish script reads the manifest with jq",
    )
    def test_publishes_when_the_parameter_already_exists(self):
        result = self._run(param_exists=True)
        self.assertEqual(
            result.returncode,
            0,
            f"stdout={result.stdout!r} stderr={result.stderr!r}",
        )
        self.assertIn("Published m-fake-image", result.stdout)


if __name__ == "__main__":
    unittest.main()
