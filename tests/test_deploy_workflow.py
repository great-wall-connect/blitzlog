"""Regression guards for the GitHub Actions CI/CD deploy plumbing.

These tests are static (string-level checks on
.github/workflows/*.yml and infra/aws/bootstrap/*.tf). They mirror
tests/test_release_workflow.py's pattern: read a config file,
assert the shapes that prevent the bug from regressing. No shell,
no docker, no AWS.

What this guards against (issue #92):

- ``infra/aws/bootstrap/deploy-role.tf`` losing its OIDC trust for
  GitHub Actions (the role becomes un-assumable from CI).
- ``deploy-role.tf`` gaining an EC2 service-principal statement
  (it doesn't need one — the local-exec runs on the GHA runner).
- ``deploy-role.tf`` widening S3 to ``s3:::gwc-infra-tf-state``
  without a key-prefix condition (a leaked delete on the wrong
  state file is a hard-to-recover outage).
- ``deploy-role.tf`` widening SSM to ``parameter/blitzlog/*``
  (would cross the per-env boundary that env-isolation tests
  protect).
- ``deploy-role.tf`` losing the ``iam:PassedToService`` condition
  on PassRole (the role can then be passed to any service, not
  just Lambda / EC2).
- ``infra/aws/bootstrap/secrets.tf`` failing to provision the SSM
  parameters (deploy workflows would then fail with
  "ParameterNotFound" at fetch time).
- ``secrets.tf`` losing ``lifecycle.ignore_changes = [value]``
  (every bootstrap apply would re-write the operator's real
  value to the placeholder, breaking the next deploy).
- ``secrets.tf`` widening SSM parameter names beyond
  ``/blitzlog/<env>/<leaf>`` (would break the deploy workflow's
  ``get-parameters-by-path`` fetch and the env-isolation
  guarantees).
- ``release.yml`` losing the new ``deploy`` job (release-mode
  no longer auto-applies infra/aws/prod).
- ``release.yml``'s deploy job losing the prod ``environment:
  production`` gate (prod applies skip CODEOWNERS approval).
- ``release.yml``'s deploy job losing the per-env concurrency
  group (two concurrent applies race on the same state file).
- ``release.yml``'s deploy job no longer mapping mode -> env
  (pr-test must apply infra/aws/dev, release must apply infra/aws/prod).
- Either deploy workflow regressing to the old
  ``secrets[format(...)]`` index access (a per-env-suffixed
  switch duplicates the secret list; the SSM ``get-parameters-
  by-path`` fetch handles all params in one call).
- Either deploy workflow regressing to GitHub-stored
  ``TF_VAR_*_<ENV>`` secrets (the whole point of this PR is
  to remove secrets from a public repo's GH Actions context).
- Either deploy workflow losing the placeholder sanity check
  (a misconfigured operator would see a confusing
  "GitHub App auth failed" at Lambda runtime instead of a
  clear one-time-setup error at deploy time).
- ``terraform-apply-dev.yml`` losing its workflow_dispatch-only
  trigger (auto-apply on push would surprise reviewers).
- ``terraform-apply-dev.yml`` losing the per-env concurrency
  group or the ref input.
- Either workflow dropping the backend-config inline args
  (a ``*.hcl`` materialised on the runner is a leak vector).
- The state key drifting between the deploy workflows, the deploy
  role's S3 grant and the shipped backend templates (issue #191) —
  a key that points at a deleted object reads an EMPTY state and
  plans to recreate every resource.

We parse the YAML with regex rather than pyyaml so we don't pull
a new dev dependency in for what is fundamentally a set of shape
assertions on small, stable workflows. The pattern matches below
are intentionally loose — they're guards, not parsers — but they
catch every realistic regression (typos, deleted lines, swapped
keys).
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"
APPLY_DEV_YML = REPO_ROOT / ".github" / "workflows" / "terraform-apply-dev.yml"
DEPLOY_ROLE_TF = REPO_ROOT / "infra" / "aws" / "bootstrap" / "deploy-role.tf"
PACKER_ROLE_TF = REPO_ROOT / "infra" / "aws" / "bootstrap" / "packer-role.tf"
SECRETS_TF = REPO_ROOT / "infra" / "aws" / "bootstrap" / "secrets.tf"
BOOTSTRAP_OUTPUTS_TF = REPO_ROOT / "infra" / "aws" / "bootstrap" / "outputs.tf"

# Issue #191: the state-key layout. The SAME key appears in the deploy
# workflows, in the deploy role's S3 grant and in the shipped backend
# templates — see TestStateKeyLayout.
STATE_KEYS_BY_ENV = {
    "bootstrap": "blitzlog/bootstrap.tfstate",
    "dev": "blitzlog/dev.tfstate",
    "prod": "blitzlog/prod.tfstate",
}
BACKEND_EXAMPLES_BY_ENV = {
    "bootstrap": "bootstrap-backend.hcl.example",
    "dev": "dev-backend.hcl.example",
    "prod": "prod-backend.hcl.example",
}
# The pre-#191 keys. The objects behind them are gone — a file that
# still names one points at a deleted object.
OLD_STATE_KEYS = ("dev/blitzlog.tfstate", "prod/blitzlog.tfstate")


def _policy_body_for_role(role_resource_name: str, iam_tf: str) -> str:
    """Return the HCL body of the named role's `policy = jsonencode({...})` block.

    Same approach as tests/test_terraform_env_isolation.py — we
    scan for the resource's `policy = jsonencode(...)` call and
    return the inner HCL body so callers can regex over it.
    """
    start_marker = f'resource "aws_iam_role_policy" "{role_resource_name}" {{'
    start_idx = iam_tf.find(start_marker)
    assert start_idx >= 0, f"could not find {start_marker}"
    body_open = iam_tf.find("{", start_idx)
    depth = 0
    i = body_open
    while i < len(iam_tf):
        c = iam_tf[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                break
        i += 1
    body = iam_tf[body_open + 1 : i]
    jm = re.search(r"jsonencode\s*\(", body)
    assert jm, f"role {role_resource_name} has no jsonencode(...)"
    start = jm.end()
    depth = 0
    for j in range(start, len(body)):
        c = body[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return body[start : j + 1]
    raise AssertionError(f"unterminated jsonencode in role {role_resource_name}")


def _action_literals_in_policy(role_resource_name: str, iam_tf: str) -> list[str]:
    """Return every `Action: "X"` or `Action = [ "X", ... ]` literal in a role.

    Pulled from the `policy = jsonencode(...)` body. Used to assert
    presence/absence of specific actions in the deploy role.
    """
    body = _policy_body_for_role(role_resource_name, iam_tf)
    actions = []
    # Single-line: Action = "lambda:GetFunction"  (string literal)
    # or          Action = ["lambda:GetFunction", "lambda:CreateFunction"]
    # The body uses HCL string-literal syntax, so we just need to
    # pull the quoted tokens.
    for m in re.finditer(r'"([a-zA-Z][a-zA-Z0-9:*]+)"', body):
        actions.append(m.group(1))
    return actions


class TestDeployRole(unittest.TestCase):
    """Static checks on infra/aws/bootstrap/deploy-role.tf."""

    @classmethod
    def setUpClass(cls):
        cls.text = DEPLOY_ROLE_TF.read_text()
        cls.actions = _action_literals_in_policy("deploy", cls.text)

    def test_role_exists(self):
        """deploy-role.tf MUST declare aws_iam_role.deploy."""
        self.assertIn(
            'resource "aws_iam_role" "deploy"',
            self.text,
            "deploy-role.tf must declare aws_iam_role.deploy",
        )

    def test_role_name_is_blitzlog_deploy_role(self):
        """The role's `name` attribute MUST be `blitzlog-deploy-role`.

        The deploy workflows hard-code the suffix
        `:role/blitzlog-deploy-role` in the OIDC `role-to-assume`
        string. A rename here without updating both workflows is a
        silent break.
        """
        m = re.search(
            r'resource "aws_iam_role" "deploy" \{(?P<body>.*?)\n\}',
            self.text,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "deploy-role.tf must have an aws_iam_role.deploy block")
        self.assertRegex(
            m.group("body"),
            r'(?m)^\s*name\s*=\s*"blitzlog-deploy-role"\s*$',
            "aws_iam_role.deploy must be named `blitzlog-deploy-role` "
            "(the deploy workflows hard-code this suffix in `role-to-assume`)",
        )

    def test_trust_policy_includes_github_oidc(self):
        """The trust policy MUST allow the GitHub OIDC provider.

        Without this, no workflow can assume the role and CI is
        dead in the water.
        """
        # Mirror packer-role's StringLike on the `sub` claim so the
        # two roles share an identical trust surface.
        self.assertIn(
            "token.actions.githubusercontent.com:aud",
            self.text,
            "deploy-role.tf's trust policy must pin OIDC `aud=sts.amazonaws.com`",
        )
        self.assertRegex(
            self.text,
            r'"token\.actions\.githubusercontent\.com:sub"\s*=\s*"repo:great-wall-connect\*/blitzlog\*:ref:refs/heads/\*"',
            "deploy-role.tf's trust policy must use the same `repo:great-wall-connect*/blitzlog*:ref:refs/heads/*` "
            "StringLike as the packer role so the two share an OIDC surface",
        )
        # `aud=sts.amazonaws.com` MUST be pinned (matches the OIDC
        # provider's client_id_list in github-oidc-provider.tf).
        self.assertIn(
            '"token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"',
            self.text,
            "deploy-role.tf must pin OIDC `aud=sts.amazonaws.com` "
            "(matches github-oidc-provider.tf's client_id_list)",
        )

    def test_trust_policy_no_ec2_service_principal(self):
        """The trust policy MUST NOT allow ec2.amazonaws.com to assume this role.

        The packer role needs an EC2 service-principal statement
        because the Packer build VM assumes it via instance profile
        (see infra/aws/bootstrap/packer-role.tf:53-64). The deploy role
        does NOT need this — the local-exec in
        infra/aws/modules/core/lambda.tf:35-92 runs on the GHA runner,
        not on an EC2 instance. A future copy-paste from packer-role
        that leaves the EC2 statement in place is a privilege
        escalation: any EC2 instance in the account could then
        assume the deploy role and run terraform apply.
        """
        # Find the trust policy block by anchoring on
        # `aws_iam_role.deploy` and scanning forward for the
        # `assume_role_policy = jsonencode({ ... })` body.
        start = self.text.find('resource "aws_iam_role" "deploy"')
        self.assertGreaterEqual(start, 0)
        # Scope the search to the assume_role_policy jsonencode.
        m = re.search(
            r"assume_role_policy\s*=\s*jsonencode\(\{(?P<body>.*?)\}\s*\)",
            self.text[start:],
            re.DOTALL,
        )
        self.assertIsNotNone(
            m,
            "deploy-role.tf must have an assume_role_policy jsonencode",
        )
        body = m.group("body")
        self.assertNotIn(
            '"Service" = "ec2.amazonaws.com"',
            body,
            "deploy role's trust policy must NOT include an ec2.amazonaws.com "
            "service-principal statement (the local-exec runs on the GHA "
            "runner; the deploy role does not need to be assumable by EC2)",
        )

    def test_admin_sso_escape_hatch_present(self):
        """The trust policy MUST allow the admin-SSO principal to assume the role.

        Mirrors packer-role.tf:65-76 so a maintainer can still
        `terraform apply` from their laptop with AdministratorAccess
        without going through GitHub Actions.
        """
        self.assertIn(
            "data.aws_iam_role.admin_sso.arn",
            self.text,
            "deploy-role.tf must reference data.aws_iam_role.admin_sso "
            "(the admin-SSO escape hatch for local applies)",
        )
        # Also require the `aws:RequestedRegion = ap-east-1`
        # condition to scope local applies to the blitzlog region.
        self.assertIn(
            '"aws:RequestedRegion" = "ap-east-1"',
            self.text,
            "deploy role's admin-SSO statement must scope "
            "aws:RequestedRegion=ap-east-1 (matches the project's region)",
        )

    def test_state_bucket_scope_is_dev_and_prod(self):
        """S3 state-bucket actions MUST be scoped to the two exact per-env keys.

        Issue #191 moved the state layout to `blitzlog/<env>.tfstate`.
        The grant MUST name the two deployable keys exactly:

        - the old `dev/*` / `prod/*` prefixes match no object any
          more, so keeping them would fail every deploy closed with
          AccessDenied;
        - a `blitzlog/*` wildcard would let the role DELETE the
          bootstrap stack's own state (`blitzlog/bootstrap.tfstate`) —
          a hard outage, because the bootstrap stack owns this very
          role. The bootstrap stack is applied by the operator
          locally, so the deploy role never needs its key.
        """
        body = _policy_body_for_role("deploy", self.text)
        for env in ("dev", "prod"):
            arn = f'"arn:aws:s3:::${{var.tf_backend_bucket}}/blitzlog/{env}.tfstate"'
            self.assertIn(
                arn,
                body,
                f"deploy policy must scope S3 state-file access to {arn} "
                "(the exact per-env key — the pre-#191 prefixes match no object)",
            )
        # The bootstrap state now lives under the same prefix, so it
        # MUST NOT be granted to the deploy role.
        self.assertNotIn(
            '"arn:aws:s3:::${var.tf_backend_bucket}/blitzlog/bootstrap.tfstate"',
            body,
            "deploy policy must NOT grant the bootstrap state key — the bootstrap "
            "stack is applied by the operator locally, and the deploy role must "
            "not be able to delete its state",
        )
        # And MUST NOT have an unscoped state-bucket pattern.
        self.assertNotIn(
            '"arn:aws:s3:::${var.tf_backend_bucket}/*"',
            body,
            "deploy policy must NOT grant `arn:aws:s3:::${var.tf_backend_bucket}/*` "
            "without a per-env prefix (a leaked delete on the bootstrap state is a hard outage)",
        )
        # A `blitzlog/*` wildcard would cover the bootstrap key too.
        self.assertNotIn(
            '"arn:aws:s3:::${var.tf_backend_bucket}/blitzlog/*"',
            body,
            "deploy policy must NOT grant `arn:aws:s3:::${var.tf_backend_bucket}/blitzlog/*` "
            "— the bootstrap state lives under the same prefix",
        )
        # The pre-#191 per-env prefixes must be gone.
        for old in ("dev/*", "prod/*"):
            self.assertNotIn(
                f'"arn:aws:s3:::${{var.tf_backend_bucket}}/{old}"',
                body,
                f"deploy policy must NOT keep the pre-#191 `{old}` state grant "
                "(the state layout moved to blitzlog/<env>.tfstate)",
            )

    def test_state_bucket_list_prefix_is_the_two_exact_keys(self):
        """The ListBucket condition MUST name the same two exact keys.

        The S3 backend lists the workspace directory with the default
        `env:` prefix. This policy does not allow that, and it does
        not need to: the backend only enumerates non-default
        workspaces, so the denied listing is tolerated and the deploy
        path still works. What the policy MUST NOT do is widen the
        prefix — `blitzlog/*` would let the role list (and, through
        the object grant, reach) the bootstrap state.
        """
        body = _policy_body_for_role("deploy", self.text)
        m = re.search(r'"s3:prefix"\s*=\s*\[(?P<values>.*?)\]', body, re.DOTALL)
        self.assertIsNotNone(
            m,
            "deploy policy must carry an s3:prefix condition on the ListBucket grant",
        )
        values = re.findall(r'"([^"]+)"', m.group("values"))
        self.assertEqual(
            sorted(values),
            ["blitzlog/dev.tfstate", "blitzlog/prod.tfstate"],
            "the ListBucket condition must list exactly the two deployable "
            "state keys (issue #191)",
        )

    def test_ssm_scope_is_dev_and_prod_blitzlog_only(self):
        """SSM permissions MUST be scoped to /blitzlog/dev/* and /blitzlog/prod/*.

        Widening to /blitzlog/* would cross the per-env boundary
        that env-isolation tests protect (test_terraform_env_isolation
        .py::test_lambda_policy_no_cross_env_ssm_reads). The
        user-pool namespace (/blitzlog/users/*) is env-independent
        and per-env stacks don't write there, so it's intentionally
        NOT in this grant.
        """
        body = _policy_body_for_role("deploy", self.text)
        for env in ("dev", "prod"):
            arn = (
                f'"arn:aws:ssm:${{var.aws_region}}:${{data.aws_caller_identity.current.account_id}}:'
                f'parameter/blitzlog/{env}/*"'
            )
            self.assertIn(
                arn,
                body,
                f"deploy policy must grant SSM access to {arn} "
                f"(scoped to /blitzlog/{env}/*, not the wildcard /blitzlog/*)",
            )
        # Must NOT widen to /blitzlog/*.
        self.assertNotIn(
            "parameter/blitzlog/*",
            body,
            "deploy policy must NOT widen SSM to /blitzlog/* "
            "(would cross the per-env boundary the env-isolation tests protect)",
        )
        # Must NOT touch the user-pool namespace at large. The
        # narrow git-author subtree (issue #119) is a separate,
        # explicit grant — see the SSMGitAuthorIdentityRead Sid
        # below — and is not caught by this substring check
        # because it only widens to the users/*/git-author/*
        # subtree, not the user-pool as a whole.
        self.assertNotIn(
            "parameter/blitzlog/users/*/telegram",
            body,
            "deploy policy must NOT include the user-pool telegram subtree "
            "(the deploy job's job is terraform apply, not bot-pool auth)",
        )
        self.assertNotIn(
            "parameter/blitzlog/users/*/local-llm",
            body,
            "deploy policy must NOT include the user-pool local-llm subtree "
            "(agent-runtime config, not deploy-time config)",
        )

    def test_passrole_lambda_conditional(self):
        """iam:PassRole for the Lambda execution role MUST be conditional on
        iam:PassedToService=lambda.amazonaws.com.

        Without the condition, the deploy role could pass the
        Lambda execution role to any service (e.g. an attacker
        could attach it to an arbitrary EC2 instance to inherit
        the Lambda's permissions).
        """
        body = _policy_body_for_role("deploy", self.text)
        # The Lambda PassRole statement must reference
        # iam:PassedToService = lambda.amazonaws.com.
        self.assertIn(
            '"iam:PassedToService" = "lambda.amazonaws.com"',
            body,
            "deploy policy's Lambda PassRole statement must be "
            "conditional on iam:PassedToService=lambda.amazonaws.com "
            "(otherwise the role can be passed to any service)",
        )

    def test_passrole_ec2_conditional(self):
        """iam:PassRole for the EC2 agent role MUST be conditional on
        iam:PassedToService=ec2.amazonaws.com.

        Without the condition, the deploy role could pass the
        EC2 agent role to any service (e.g. an attacker could
        attach it to an arbitrary ECS task to inherit the EC2
        instance's permissions).
        """
        body = _policy_body_for_role("deploy", self.text)
        self.assertIn(
            '"iam:PassedToService" = "ec2.amazonaws.com"',
            body,
            "deploy policy's EC2 PassRole statement must be "
            "conditional on iam:PassedToService=ec2.amazonaws.com "
            "(otherwise the role can be passed to any service)",
        )

    def test_lambda_management_actions_present(self):
        """The deploy policy MUST include the actions terraform needs
        to create/update the blitzlog Lambda.
        """
        for required in (
            "lambda:CreateFunction",
            "lambda:UpdateFunctionCode",
            "lambda:UpdateFunctionConfiguration",
            "lambda:DeleteFunction",
        ):
            self.assertIn(
                required,
                self.actions,
                f"deploy policy must include {required} "
                "(terraform needs it to manage blitzlog-<env>-handler)",
            )

    def test_ssm_account_level_reads_present(self):
        """The deploy policy MUST include an account-level SSM
        read Sid (``ssm:DescribeParameters`` on ``Resource = "*"``)
        in addition to the per-parameter-path grant.

        ``ssm:DescribeParameters`` and ``ssm:ListTagsForResource``
        are account-level API calls (they don't operate on a
        specific parameter ARN). The per-parameter-path
        ``SSMParameterManagement`` Sid doesn't match these calls,
        so the per-env apply's ``aws_ssm_parameter`` resources
        error mid-plan with
        ``AccessDeniedException: ... ssm:DescribeParameters on
        resource: arn:aws:ssm:...:*``. Without this Sid, every
        per-env apply that touches an existing SSM parameter
        fails.
        """
        body = _policy_body_for_role("deploy", self.text)
        # The Sid must be named SSMAccountLevelReads (so a
        # future refactor that drops the account-level grant
        # breaks this test).
        self.assertRegex(
            body,
            r'Sid\s*=\s*"SSMAccountLevelReads"',
            "deploy policy must include a Sid named `SSMAccountLevelReads` "
            "for the account-level SSM read actions",
        )
        # Find the start of the SSMAccountLevelReads Sid and extract
        # its body up to the next `}` at the same indentation as
        # `Sid =`. The Sid is `{ Sid = "..." Effect = "..." Action =
        # [...] Resource = "..." }`, so the closing `}` is the
        # first `}` at the same indent as the Sid key (6 spaces in the
        # formatted body). This avoids bleeding into the next Sid in
        # the array.
        # terraform fmt aligns the `=` so we allow any whitespace.
        idx = re.search(r'Sid\s*=\s*"SSMAccountLevelReads"', body)
        self.assertIsNotNone(
            idx,
            "could not locate SSMAccountLevelReads Sid in policy body",
        )
        idx = idx.start()
        # The Sid's opening brace is the last `{` at or before the
        # Sid = "..." line. The Statement array uses `[` and `]`, not
        # `{` and `}`, so the only `{` before the Sid is the Sid's
        # own opening brace.
        open_idx = body.rfind("{", 0, idx)
        self.assertGreater(
            open_idx,
            0,
            "could not find opening brace for SSMAccountLevelReads Sid",
        )
        m = re.search(r"^      \}", body[open_idx:], re.MULTILINE)
        self.assertIsNotNone(
            m,
            "could not find closing brace for SSMAccountLevelReads Sid",
        )
        sid_body = body[open_idx : open_idx + m.end()]
        self.assertIn(
            '"ssm:DescribeParameters"',
            sid_body,
            "SSMAccountLevelReads Sid must grant ssm:DescribeParameters",
        )
        self.assertIn(
            '"ssm:ListTagsForResource"',
            sid_body,
            "SSMAccountLevelReads Sid must grant ssm:ListTagsForResource",
        )
        # The Sid must use Resource = "*" (account-level actions
        # don't accept per-parameter ARN constraints).
        self.assertIn(
            'Resource = "*"',
            sid_body,
            'SSMAccountLevelReads Sid must use Resource = "*" '
            "(account-level action; per-parameter-path doesn't match)",
        )

    def test_scheduler_schedule_group_management_present(self):
        """The deploy policy MUST grant the EventBridge Scheduler
        actions Terraform needs to manage the per-env token-refresh
        schedule group created by infra/aws/modules/core/scheduler.tf:69.

        Without this Sid, the per-env apply errors mid-plan with
        ``AccessDeniedException: ... scheduler:GetScheduleGroup on
        resource: arn:aws:scheduler:...:schedule-group/blitzlog-dev-token-refresh``
        (regression from PR #146 / issue #145 — the schedule group
        was added but the deploy role was not updated to grant the
        IAM actions Terraform needs to manage it)."""
        body = _policy_body_for_role("deploy", self.text)
        self.assertRegex(
            body,
            r'Sid\s*=\s*"SchedulerScheduleGroupManagement"',
            "deploy policy must include a SchedulerScheduleGroupManagement Sid "
            "for the per-env token-refresh schedule group (issue #145 / PR #146)",
        )
        # Scope the check to the Sid's body, like the other
        # account-level read Sids above.
        idx = re.search(r'Sid\s*=\s*"SchedulerScheduleGroupManagement"', body)
        self.assertIsNotNone(idx)
        idx = idx.start()
        open_idx = body.rfind("{", 0, idx)
        m = re.search(r"^      \}", body[open_idx:], re.MULTILINE)
        self.assertIsNotNone(m)
        sid_body = body[open_idx : open_idx + m.end()]
        for required in (
            "scheduler:GetScheduleGroup",
            "scheduler:CreateScheduleGroup",
            "scheduler:UpdateScheduleGroup",
            "scheduler:DeleteScheduleGroup",
            "scheduler:ListTagsForResource",
        ):
            self.assertIn(
                f'"{required}"',
                sid_body,
                f"SchedulerScheduleGroupManagement Sid must grant {required} "
                f"(needed to manage the per-env token-refresh schedule group)",
            )
        # Resource must be scoped to the per-env schedule group,
        # not wildcard (matches the pattern of other narrowly-scoped
        # Sids like SQSManagement, SNSManagement).
        self.assertIn(
            "schedule-group/blitzlog-*-token-refresh",
            sid_body,
            "SchedulerScheduleGroupManagement Sid must be scoped to "
            "schedule-group/blitzlog-*-token-refresh (per-env; not wildcard)",
        )
        self.assertNotIn(
            'Resource = "*"',
            sid_body,
            'SchedulerScheduleGroupManagement Sid must NOT use Resource = "*" '
            "(scoped to the per-env schedule group; widening is a privilege creep)",
        )

    def test_cloudwatch_logs_account_level_reads_present(self):
        """The deploy policy MUST include an account-level
        ``logs:DescribeLogGroups`` / ``logs:ListTagsForResource``
        Sid (``Resource = "*"``) in addition to the
        log-group-scoped grant.

        ``DescribeLogGroups`` is account-scoped; the existing
        per-log-group grant (``log-group:/aws/lambda/blitzlog-*-handler``)
        doesn't match the wildcard API call the per-env apply
        makes (the log-group name in the call is empty, so the
        ``blitzlog-*-handler`` wildcard doesn't match). Without
        this Sid, the per-env apply's ``aws_cloudwatch_log_group``
        errors mid-plan with
        ``AccessDeniedException: ... logs:DescribeLogGroups on
        resource: arn:aws:logs:...:log-group::log-stream:``.
        """
        body = _policy_body_for_role("deploy", self.text)
        # The CloudWatchLogsManagement Sid keeps the per-log-group
        # Resource for the wildcard-matched actions; the
        # CloudWatchLogsAccountLevelReads Sid adds
        # DescribeLogGroups / ListTagsForResource on Resource = "*".
        self.assertRegex(
            body,
            r'Sid\s*=\s*"CloudWatchLogsAccountLevelReads"\s*Effect\s*=\s*"Allow"',
            "deploy policy must include a CloudWatchLogsAccountLevelReads Sid "
            "so logs:DescribeLogGroups works against the per-env apply's "
            "account-level API call",
        )
        self.assertRegex(
            body,
            r'"logs:DescribeLogGroups"\s*,\s*"logs:ListTagsForResource"',
            "CloudWatchLogsAccountLevelReads Sid must grant both "
            "logs:DescribeLogGroups and logs:ListTagsForResource",
        )
        self.assertRegex(
            body,
            r'Resource\s*=\s*"\*"',
            'CloudWatchLogsAccountLevelReads Sid must use Resource = "*" '
            "(the action is account-scoped)",
        )

    def test_shared_s3_buckets_read_present(self):
        """The deploy policy MUST grant read access to the shared
        ``agent-logs`` and ``stt-models`` buckets.

        The per-env apply's
        ``data \"aws_s3_bucket\" \"agent_logs\"`` /
        ``data \"aws_s3_bucket\" \"stt_models\"`` data sources
        (and the EC2 user-data downloading the STT model) need
        ``s3:GetObject`` and ``s3:ListBucket`` on these buckets.
        The existing S3 grants are scoped to the state bucket
        (``dev/*`` / ``prod/*`` prefix) and don't cover them.
        Without this Sid, the per-env apply errors mid-plan with
        ``Error: reading S3 Bucket (gwc-blitzlog-agent-logs):
        empty result``.
        """
        body = _policy_body_for_role("deploy", self.text)
        self.assertRegex(
            body,
            r'Sid\s*=\s*"SharedS3BucketRead"',
            "deploy policy must include a SharedS3BucketRead Sid "
            "for the shared agent-logs and stt-models buckets",
        )
        for action in ("s3:GetObject", "s3:ListBucket"):
            with self.subTest(action=action):
                self.assertIn(
                    f'"{action}"',
                    body,
                    f"SharedS3BucketRead Sid must grant {action}",
                )
        # The Resource must include both bucket ARNs and their
        # */object suffixes.
        self.assertRegex(
            body,
            r"aws_s3_bucket\.agent_logs\.arn",
            "SharedS3BucketRead Sid must include aws_s3_bucket.agent_logs.arn",
        )
        self.assertRegex(
            body,
            r"aws_s3_bucket\.stt_models\.arn",
            "SharedS3BucketRead Sid must include aws_s3_bucket.stt_models.arn",
        )

    def test_sns_list_tags_for_resource_present(self):
        body = _policy_body_for_role("deploy", self.text)
        self.assertIn('"sns:ListTagsForResource"', body)

    def test_iam_instance_profile_read_present(self):
        body = _policy_body_for_role("deploy", self.text)
        self.assertRegex(body, r'Sid\s*=\s*"IAMInstanceProfileRead"')
        self.assertIn("instance-profile/blitzlog-*", body)

    def test_iam_management_actions_present(self):
        """The deploy policy MUST include the actions terraform needs
        to manage the blitzlog Lambda + EC2 agent roles and policies.
        """
        for required in (
            "iam:CreateRole",
            "iam:DeleteRole",
            "iam:PutRolePolicy",
            "iam:DeleteRolePolicy",
            "iam:AttachRolePolicy",
            "iam:DetachRolePolicy",
            "iam:PassRole",
            "iam:CreateInstanceProfile",
            "iam:DeleteInstanceProfile",
            "iam:AddRoleToInstanceProfile",
            "iam:RemoveRoleFromInstanceProfile",
        ):
            self.assertIn(
                required,
                self.actions,
                f"deploy policy must include {required} "
                "(terraform needs it to manage the core module's IAM resources)",
            )

    def test_apigateway_management_actions_present(self):
        """The deploy policy MUST include the actions terraform needs
        to manage the API Gateway v2 webhook API.
        """
        for required in (
            "apigateway:GET",
            "apigateway:POST",
            "apigateway:PATCH",
            "apigateway:DELETE",
        ):
            self.assertIn(
                required,
                self.actions,
                f"deploy policy must include {required} "
                "(terraform needs it to manage the API Gateway v2 webhook API)",
            )

    def test_deploy_role_arn_output_present(self):
        """The deploy role MUST expose its ARN as an output.

        The deploy workflows need the ARN to populate
        `role-to-assume`. Without the output, the operator has to
        construct the ARN by hand.
        """
        self.assertRegex(
            self.text,
            r'(?m)^\s*output\s+"deploy_role_arn"\s*\{',
            "deploy-role.tf must declare an output `deploy_role_arn` "
            "(the deploy workflows read this to populate `role-to-assume`)",
        )
        # The output must reference the role's `.arn` attribute.
        self.assertIn(
            "value       = aws_iam_role.deploy.arn",
            self.text,
            "deploy_role_arn output must reference `aws_iam_role.deploy.arn`",
        )

    def test_packer_role_unchanged(self):
        """packer-role.tf MUST still have its EC2 service-principal
        statement.

        The deploy role's lack of an EC2 statement is a deliberate
        asymmetry (the local-exec runs on the runner, not on EC2).
        If a future refactor "consolidates" the two trust policies
        and drops the EC2 statement from the packer role, the
        Packer build VM can no longer assume the role and AMI
        bakes fail. This test guards the packer role's
        EC2 statement.
        """
        packer_text = PACKER_ROLE_TF.read_text()
        # The HCL trust policy uses HCL identifier syntax, so
        # `Service = "ec2.amazonaws.com"` (no quotes around the
        # key) is the literal we want to find — not the JSON form
        # `"Service" = "ec2.amazonaws.com"`.
        self.assertIn(
            'Service = "ec2.amazonaws.com"',
            packer_text,
            "packer-role.tf must keep its ec2.amazonaws.com service-principal "
            "statement (the Packer build VM assumes the role via instance profile; "
            "removing it breaks AMI bakes)",
        )


class TestReleaseDeployJob(unittest.TestCase):
    """Static checks on the new `deploy` job in release.yml."""

    @classmethod
    def setUpClass(cls):
        cls.text = RELEASE_YML.read_text()

    def _deploy_block(self) -> str:
        """Return the YAML body of the `deploy:` job (4-space indent)."""
        m = re.search(
            r"(?ms)^  deploy:\s*\n(?P<body>(?:    .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(m, "release.yml must have a `deploy:` job")
        return m.group("body")

    def test_deploy_job_exists(self):
        """release.yml MUST declare a `deploy:` job (id: deploy is too
        restrictive — job names use `name:` for display, and the job
        key is the `deploy:` line)."""
        self.assertRegex(
            self.text,
            r"(?m)^  deploy:\s*$",
            "release.yml must declare a `deploy:` job "
            "(applies the env-implied stack after the release job succeeds)",
        )

    def test_deploy_depends_on_the_bakes_it_needs(self):
        """The deploy job MUST depend on the AWS AMI bake.

        Without `needs: aws-packer`, the deploy runs in parallel and
        races the Packer bake. The bake's AMI publish to SSM must
        complete before the deploy's `terraform apply` reads the
        parameter — otherwise the apply rolls the agents back to the
        PREVIOUS release's AMI.

        It needs three jobs (issue #202):
          build-image -> the mode that decides which env to apply
          aws-packer  -> the AMI id the plan reads from SSM
          release     -> the version bump + tag the deploy applies

        While the experimental scrummaster AMI bake existed, it briefly
        sat in this `needs` list, which meant a failure there would
        fail the AWS deploy. The bake is gated off and the coupling is
        gone. Same for the Alicloud bake: it must not be able to fail
        the AWS deploy.
        """
        import yaml

        wf = yaml.safe_load(self.text)
        needs = wf["jobs"]["deploy"].get("needs")
        if isinstance(needs, str):
            needs = [needs]
        self.assertEqual(
            sorted(needs or []),
            ["aws-packer", "build-image", "release"],
            "the deploy job must need the image build, the AWS bake and "
            "the release — the AWS bake publishes the AMI id the plan "
            "reads from SSM",
        )
        self.assertNotIn(
            "scrummaster-packer",
            needs or [],
            "the deploy job must not depend on the scrummaster AMI bake — "
            "that is experimental and gated off, and coupling it would let "
            "it fail the AWS deploy",
        )
        self.assertNotIn(
            "alicloud-packer",
            needs or [],
            "the deploy job must not depend on the Alicloud bake — an "
            "Alicloud bake failure must not block the AWS deploy",
        )

    def test_deploy_runs_terraform_plan(self):
        """The deploy job MUST run `terraform plan` to a tfplan file.

        Issue #126: the plan invocation now includes
        `-var-file="${TFVARS_FILE}"` for the per-provider tfvars
        file. The test accepts either shape (with or without the
        var-file flag) so the regex doesn't break the AWS path.
        """
        self.assertRegex(
            self.text,
            r"terraform plan -no-color -input=false (?:-var-file=\S+ )?-out=tfplan",
            "release.yml's deploy job must run `terraform plan -out=tfplan` "
            "(the apply consumes the saved plan, never re-plans in-band). "
            "Issue #126 adds a `-var-file=${BLITZLOG_PROVIDER}.tfvars` flag.",
        )

    def test_deploy_runs_terraform_apply(self):
        """The deploy job MUST run `terraform apply` against the saved plan."""
        self.assertRegex(
            self.text,
            r"terraform apply -no-color -input=false tfplan",
            "release.yml's deploy job must run `terraform apply tfplan` "
            "(consumes the plan from the previous step, no in-band re-plan)",
        )

    def test_deploy_uploads_plan_artifact(self):
        """The deploy job MUST upload the tfplan as a workflow artifact
        (so the operator can re-review or audit the plan that drove
        the apply)."""
        self.assertRegex(
            self.text,
            r"actions/upload-artifact@v\d+",
            "release.yml's deploy job must use actions/upload-artifact "
            "(with a pinned major version) to publish the plan for review/audit",
        )
        self.assertRegex(
            self.text,
            r"(?m)name:\s*tfplan-\$\{\{\s*env\.BLITZLOG_PROVIDER\s*\}\}-\$\{\{\s*env\.BLITZLOG_ENV\s*\}\}",
            "release.yml's deploy plan artifact must be named "
            "`tfplan-${{ env.BLITZLOG_PROVIDER }}-${{ env.BLITZLOG_ENV }}` "
            "(so dev/prod AND aws/alicloud plans are distinguishable in the "
            "Actions UI — issue #126)",
        )

    def test_deploy_backend_config_inline(self):
        """The deploy job MUST pass backend config inline (no `*.hcl`
        file materialized on the runner).

        A `*.hcl` file would persist the state-bucket name on the
        runner's filesystem and potentially leak via debug logs
        or future caching.
        """
        # YAML line-continuation backslashes (\) + newlines in the
        # `run: |` block need to be collapsed before matching so
        # the regex doesn't break on the multi-line terraform init.
        collapsed = re.sub(r"\\\s+", " ", self.text)
        collapsed = re.sub(r"\s+", " ", collapsed)
        self.assertRegex(
            collapsed,
            r"-backend-config=\"bucket=",
            "release.yml's deploy job must pass "
            "`-backend-config=bucket=...` inline "
            "(no backend.hcl materialised on the runner)",
        )
        self.assertRegex(
            collapsed,
            r"-backend-config=\"key=",
            "release.yml's deploy job must pass " "`-backend-config=key=...` inline",
        )

    def test_deploy_uses_oidc_for_deploy_role(self):
        """The deploy job MUST use OIDC to assume the blitzlog-deploy-role."""
        self.assertRegex(
            self.text,
            r"role-to-assume:\s*arn:aws:iam::\$\{\{\s*vars\.AWS_ACCOUNT_ID\s*\}\}:role/blitzlog-deploy-role",
            "release.yml's deploy job must OIDC into "
            "`arn:aws:iam::${{ vars.AWS_ACCOUNT_ID }}:role/blitzlog-deploy-role`",
        )

    def test_deploy_prod_environment_gate(self):
        """The deploy job MUST NOT declare an `environment:` block
        while the repo's `production` GitHub Environment is configured
        to block OIDC token issuance for unmerged branches (issue
        #118). The previous prod-gate-via-`environment: production`
        was removed in PR #118 because it caused OIDC to fail on
        PRs. The gate must return once the Environment is
        configured to allow the merged ref — there is a TODO
        comment in the deploy job marking the spot.
        """
        deploy_block = self._deploy_block()
        self.assertNotRegex(
            deploy_block,
            r"^\s*environment:\s*\n\s+name:\s",
            "release.yml's deploy job must NOT declare an "
            "`environment:` block while issue #118's OIDC fix "
            "is in place; the prod-gate is temporarily disabled "
            "(see TODO(#118) in the deploy job)",
        )
        self.assertIn(
            "TODO(#118)",
            deploy_block,
            "release.yml's deploy job must keep a TODO(#118) "
            "marker noting where the `environment:` block goes "
            "back once the prod Environment is configured to "
            "allow the merged ref",
        )

    def test_deploy_per_env_concurrency(self):
        """The deploy job MUST serialize per-env via a concurrency group.

        Two concurrent dev applies (or a dev + prod race) would
        contend on the same state file. The project chose no
        DynamoDB lock table (README.md:295-307), so the GH Actions
        concurrency group is the only serialization mechanism.
        """
        self.assertRegex(
            self.text,
            r"group:\s*terraform-\$\{\{\s*needs\.build-image\.outputs\.mode\s*==\s*'release'\s*&&\s*'prod'\s*\|\|\s*'dev'\s*\}\}",
            "release.yml's deploy job must use a per-env "
            "concurrency group `terraform-{prod|dev}` "
            "(serializes applies on the same state file)",
        )
        self.assertRegex(
            self.text,
            r"cancel-in-progress:\s*false",
            "release.yml's deploy concurrency must be "
            "`cancel-in-progress: false` "
            "(a long apply should not be killed by a new dispatch)",
        )

    def test_deploy_only_required_ids_token_write(self):
        """The deploy job MUST request only `contents: read` and
        `id-token: write`. It does NOT need `packages: write`
        (no image push), `pull-requests: write` (no PR comment),
        or `contents: write` (no commits/tags).
        """
        # Pull the deploy: job body.
        m = re.search(
            r"(?ms)^  deploy:\s*\n(?P<body>(?:    .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(m, "release.yml must have a `deploy:` job")
        body = m.group("body")
        self.assertRegex(
            body,
            r"permissions:\s*\n\s+contents:\s+read\s*\n\s+id-token:\s+write",
            "release.yml's deploy job permissions must be "
            "`contents: read` + `id-token: write` (no write scopes needed)",
        )
        # Defensive: the deploy job must not request packages: write
        # (the release job above does, but deploy doesn't push images).
        self.assertNotIn(
            "packages: write",
            body,
            "release.yml's deploy job must NOT request `packages: write` "
            "(the deploy path doesn't push images; only the release job needs it)",
        )

    def test_deploy_maps_mode_to_env(self):
        """The deploy job's BLITZLOG_ENV env var MUST be `dev` when
        mode=pr-test, `prod` when mode=release.

        The release.yml design is:
          pr-test  -> mode=pr-test  -> BLITZLOG_ENV=dev
          release  -> mode=release  -> BLITZLOG_ENV=prod

        A swap here would deploy prod images to dev (or vice versa).
        """
        self.assertRegex(
            self.text,
            r"BLITZLOG_ENV:\s*\$\{\{\s*needs\.build-image\.outputs\.mode\s*==\s*'release'\s*&&\s*'prod'\s*\|\|\s*'dev'\s*\}\}",
            "release.yml's deploy job must map "
            "`mode==release ? prod : dev` to BLITZLOG_ENV "
            "(pr-test deploys go to dev, release deploys go to prod). "
            "The mode comes from the `build-image` job (issue #202) — "
            "that is the job that runs the ref-gate.",
        )

    def test_deploy_applies_the_ref_the_bump_landed_on(self):
        """The deploy job MUST apply the ref the version bump landed
        on — not the dispatched ref (issue #207).

        The bump goes to `release/<v>-<ts>` when `main` is protected
        (the Bump step's fallback), so the dispatched ref and the bumped
        ref are different commits: the dispatched ref still carries the
        PRE-bump `lambda/version.py`, and the deployed function would
        report the previous version while its AMI carries the new agent
        image. That is exactly what the v0.7.0 release shipped.

        The pr-test path has no bump, so `release_ref` is empty there
        and the expression falls back to the dispatched ref — the
        behaviour is unchanged on that path.
        """
        import yaml

        wf = yaml.safe_load(self.text)
        release_outputs = wf["jobs"]["release"].get("outputs") or {}
        self.assertIn(
            "release_ref",
            release_outputs,
            "the `release` job must expose `release_ref` as a job output — "
            "the deploy job reads it to know which ref the bump landed on",
        )
        checkout = next(
            s for s in wf["jobs"]["deploy"]["steps"] if s.get("name") == "Checkout"
        )
        ref = str(checkout.get("with", {}).get("ref", ""))
        self.assertIn(
            "needs.release.outputs.release_ref",
            ref,
            "the deploy job must check out the ref the version bump "
            "landed on (issue #207)",
        )
        self.assertIn(
            "github.event.inputs.ref",
            ref,
            "the deploy job's checkout must fall back to the dispatched "
            "ref — the pr-test path has no bump, so `release_ref` is empty",
        )

    def test_build_image_job_exposes_outputs(self):
        """The `build-image` job MUST expose `mode` (and at least
        `pr_number` and `new_version`) as job-level outputs so the
        `deploy` job can read them via `needs.build-image.outputs.X`.

        Without these, the deploy job can't map mode -> env and
        would have to re-detect the mode (DRY violation + risk of
        drift between the two detects).

        Since issue #202 the `build-image` job is where the ref-gate
        and the Detect step live, so it is the job that publishes the
        mode — the `release` job (the artifacts publisher) reads it from
        here too.
        """
        import yaml

        wf = yaml.safe_load(self.text)
        job = wf["jobs"]["build-image"]
        outputs = job.get("outputs") or {}
        for out in ("mode", "pr_number", "new_version", "blitzlog_env"):
            self.assertIn(
                out,
                outputs,
                f"release.yml's `build-image` job must expose a `{out}` "
                "output (the deploy job reads it via "
                "needs.build-image.outputs.X)",
            )
        # mode is the critical one — without it the deploy can't decide
        # which env to apply.
        self.assertRegex(
            str(outputs.get("mode", "")),
            r"steps\.detect\.outputs\.mode",
            "release.yml's `build-image.outputs` must expose `mode` "
            "from steps.detect.outputs.mode",
        )

    def test_deploy_fetches_ssm_by_path(self):
        """The deploy job MUST fetch per-env config + secrets from
        SSM Parameter Store via ``aws ssm get-parameters-by-path``
        under ``/blitzlog/<env>/``.

        A regression to GitHub-stored ``TF_VAR_*_<ENV>`` secrets
        (the pre-#92 shape) re-introduces secret exposure on this
        public repo. The SSM batch fetch is cheaper and atomic
        (one round trip per apply).
        """
        self.assertIn(
            "aws ssm get-parameters-by-path",
            self.text,
            "release.yml's deploy job must use `aws ssm get-parameters-by-path` "
            "(batch fetch; cheaper than per-param get-parameter)",
        )
        # The path is templated to /blitzlog/${BLITZLOG_ENV}/ via
        # the SSM_PATH bash variable; the regex matches either the
        # assignment (defines the shape) or the literal --path
        # argument (consumes it).
        self.assertRegex(
            self.text,
            r'SSM_PATH="/blitzlog/\$\{BLITZLOG_ENV\}/"',
            "release.yml's deploy job must template the SSM path as "
            '`SSM_PATH="/blitzlog/${BLITZLOG_ENV}/"` (per-env subtree)',
        )
        self.assertIn(
            "--with-decryption",
            self.text,
            "release.yml's deploy job must pass `--with-decryption` "
            "(SecureString entries are encrypted at rest)",
        )

    def test_deploy_uses_repo_variable_for_backend_bucket(self):
        """The deploy job MUST read the state bucket from the repo
        variable ``TF_BACKEND_BUCKET`` (with a default of
        ``gwc-infra-tf-state``), not from a secret.

        The state-bucket name is not a credential; storing it as
        a secret is over-classification. A default fallback means
        the standard install needs no operator action.
        """
        # The init step's env block must read from vars.TF_BACKEND_BUCKET.
        self.assertRegex(
            self.text,
            r"\$\{\{\s*vars\.TF_BACKEND_BUCKET\s*\|\|\s*'gwc-infra-tf-state'\s*\}\}",
            "release.yml's deploy init must read "
            "`vars.TF_BACKEND_BUCKET || 'gwc-infra-tf-state'` "
            "(repo variable, not secret, with a sensible default)",
        )
        # And MUST NOT reference the legacy `secrets.TF_BACKEND_BUCKET`.
        self.assertNotIn(
            "secrets.TF_BACKEND_BUCKET",
            self.text,
            "release.yml's deploy init must NOT read `secrets.TF_BACKEND_BUCKET` "
            "(the state-bucket name is not a credential; demoted to a repo variable)",
        )

    def test_deploy_placeholder_sanity_check(self):
        """The deploy job MUST fail fast if any SSM parameter still
        holds the bootstrap placeholder value
        (``PLACEHOLDER_SET_VIA_AWS_CLI``).

        Without this check, a misconfigured operator would see a
        confusing "GitHub App auth failed" deep inside the Lambda
        at runtime (the placeholder is not a valid PEM). Failing
        at deploy time with a clear "update the placeholder" error
        is the operator-friendly path.
        """
        self.assertIn(
            "PLACEHOLDER_SET_VIA_AWS_CLI",
            self.text,
            "release.yml's deploy job must detect the bootstrap "
            "placeholder string (PLACEHOLDER_SET_VIA_AWS_CLI) and "
            "fail fast with a one-time-setup error",
        )

    def test_deploy_required_vars_sanity_check(self):
        """The deploy job MUST sanity-check that all required SSM
        parameters are present (not just non-placeholder).

        A missing required param (e.g. operator added a new TF var
        to variables.tf without adding it to secrets.tf) should
        fail with a clear "missing SSM parameter" error, not a
        confusing "variable not set" from terraform mid-apply.
        """
        # Look for the per-required-param jq select.
        for required in (
            "aws-region",
            "vpc-id",
            "github-app-id",
            "github-app-private-key",
            "github-webhook-secret",
            "opencode-api-key",
        ):
            self.assertIn(
                required,
                self.text,
                f"release.yml's deploy job must sanity-check that "
                f"`/blitzlog/${{BLITZLOG_ENV}}/{required}` is present in SSM",
            )


class TestTerraformApplyDevWorkflow(unittest.TestCase):
    """Static checks on .github/workflows/terraform-apply-dev.yml."""

    @classmethod
    def setUpClass(cls):
        cls.text = APPLY_DEV_YML.read_text()

    def test_triggered_only_by_workflow_dispatch(self):
        """terraform-apply-dev.yml MUST fire only via workflow_dispatch.

        Auto-apply on push/PR would surprise reviewers and bypass
        the "operator dispatches" contract that the issue #92
        design relies on. There is no `push:` block, no
        `pull_request:` block, no `schedule:` block.
        """
        self.assertNotIn(
            "push:",
            self.text,
            "terraform-apply-dev.yml must not have a `push:` trigger",
        )
        self.assertNotIn(
            "pull_request:",
            self.text,
            "terraform-apply-dev.yml must not have a `pull_request:` trigger",
        )
        self.assertNotIn(
            "schedule:",
            self.text,
            "terraform-apply-dev.yml must not have a `schedule:` trigger",
        )
        self.assertRegex(
            self.text,
            r"(?m)^on:\s*\n\s+workflow_dispatch:\s*$",
            "terraform-apply-dev.yml must declare `on: workflow_dispatch`",
        )

    def test_dispatch_has_ref_input(self):
        """terraform-apply-dev.yml's workflow_dispatch MUST have a
        `ref` input (so the operator can dispatch against a feature
        branch, not just the default ref_name).
        """
        self.assertRegex(
            self.text,
            r"(?ms)^  workflow_dispatch:\s*\n\s+inputs:\s*\n\s+ref:",
            "terraform-apply-dev.yml's workflow_dispatch must declare a `ref` input "
            "(so operators can dispatch against a feature branch)",
        )

    def test_runs_terraform_init_with_inline_backend(self):
        """The dev workflow MUST run `terraform init` with the backend
        config inline (no `*.hcl` file).
        """
        # Inline backend config is a single bash run with multiple
        # -backend-config=... flags on the same terraform init line.
        # The `run: |` block uses YAML line-continuation backslashes
        # (\\) that collapse to a literal `\` followed by whitespace.
        # Match a collapsed form that allows an optional `\` between
        # the `terraform init` and the first `-backend-config`.
        collapsed = re.sub(r"\\\s+", " ", self.text)
        collapsed = re.sub(r"\s+", " ", collapsed)
        self.assertRegex(
            collapsed,
            r"terraform init -input=false -backend-config=\"bucket=",
            "terraform-apply-dev.yml must run "
            "`terraform init -backend-config=bucket=...` inline "
            "(no backend.hcl materialised on the runner)",
        )
        # The state key is rendered from `${{ env.STATE_KEY }}` at
        # runtime; the env var is set to `blitzlog/dev.tfstate`
        # earlier in the workflow. We just need to confirm the
        # -backend-config=key= line exists.
        self.assertRegex(
            collapsed,
            r"-backend-config=\"key=",
            "terraform-apply-dev.yml's init must pass "
            "`-backend-config=key=...` inline",
        )

    def test_runs_terraform_plan(self):
        """The dev workflow MUST run `terraform plan` to a tfplan file."""
        self.assertRegex(
            self.text,
            r"terraform plan -no-color -input=false -out=tfplan",
            "terraform-apply-dev.yml must run "
            "`terraform plan -no-color -input=false -out=tfplan`",
        )

    def test_runs_terraform_apply(self):
        """The dev workflow MUST run `terraform apply` against the saved plan."""
        self.assertRegex(
            self.text,
            r"terraform apply -no-color -input=false tfplan",
            "terraform-apply-dev.yml must run "
            "`terraform apply -no-color -input=false tfplan` "
            "(consumes the plan from the previous step)",
        )

    def test_uploads_plan_artifact(self):
        """The dev workflow MUST upload the tfplan as a workflow artifact."""
        self.assertRegex(
            self.text,
            r"name:\s*tfplan-dev",
            "terraform-apply-dev.yml's plan artifact must be named `tfplan-dev`",
        )
        self.assertRegex(
            self.text,
            r"retention-days:\s*14",
            "terraform-apply-dev.yml's plan artifact must have retention-days: 14 "
            "(matches the release.yml deploy path)",
        )

    def test_uses_oidc_for_deploy_role(self):
        """The dev workflow MUST use OIDC to assume the blitzlog-deploy-role."""
        self.assertRegex(
            self.text,
            r"role-to-assume:\s*arn:aws:iam::\$\{\{\s*vars\.AWS_ACCOUNT_ID\s*\}\}:role/blitzlog-deploy-role",
            "terraform-apply-dev.yml must OIDC into "
            "`arn:aws:iam::${{ vars.AWS_ACCOUNT_ID }}:role/blitzlog-deploy-role`",
        )

    def test_permissions_id_token_write(self):
        """The dev workflow MUST request `id-token: write` for OIDC."""
        self.assertRegex(
            self.text,
            r"(?m)^permissions:\s*\n\s+contents:\s+read\s*\n\s+id-token:\s+write",
            "terraform-apply-dev.yml must declare "
            "`permissions: contents: read, id-token: write`",
        )

    def test_concurrency_group_for_dev(self):
        """The dev workflow MUST use a `terraform-dev` concurrency
        group so a long apply blocks the next one.
        """
        self.assertRegex(
            self.text,
            r"group:\s*terraform-dev",
            "terraform-apply-dev.yml must use "
            "`concurrency.group: terraform-dev` (per-env serialisation)",
        )
        self.assertRegex(
            self.text,
            r"cancel-in-progress:\s*false",
            "terraform-apply-dev.yml's concurrency must be "
            "`cancel-in-progress: false` (a long apply should not be killed)",
        )

    def test_renders_tf_vars_from_ssm_dev_path(self):
        """The dev workflow MUST fetch per-env config + secrets from
        SSM Parameter Store under ``/blitzlog/dev/`` via
        ``aws ssm get-parameters-by-path`` (not from GitHub
        secrets).

        A regression to ``secrets[format('TF_VAR_*_${env}', ...)]``
        would re-introduce GitHub-stored secrets on this public
        repo. A regression to ``secrets.TF_VAR_*_DEV`` (the
        pre-#92 shape) would duplicate the secret list per var.
        The SSM ``get-parameters-by-path --path /blitzlog/dev/``
        fetch handles all params in one round trip and inherits
        the deploy role's existing ``ssm:GetParametersByPath``
        grant on ``/blitzlog/<env>/*``.
        """
        # The fetch must target the per-env SSM path. Hard-coded
        # to "dev" because this workflow always applies infra/aws/dev.
        self.assertRegex(
            self.text,
            r'SSM_PATH="/blitzlog/\$\{BLITZLOG_ENV\}/"',
            "terraform-apply-dev.yml must template the SSM path as "
            '`SSM_PATH="/blitzlog/${BLITZLOG_ENV}/"` (per-env subtree)',
        )
        # Must use the batch endpoint (one round trip), not
        # per-param get-parameter.
        self.assertIn(
            "aws ssm get-parameters-by-path",
            self.text,
            "terraform-apply-dev.yml must use `aws ssm get-parameters-by-path` "
            "(batch fetch; cheaper than per-param get-parameter)",
        )
        # Must decrypt SecureString entries (PEM keys, API tokens).
        self.assertIn(
            "--with-decryption",
            self.text,
            "terraform-apply-dev.yml must pass `--with-decryption` "
            "(SecureString entries are encrypted at rest)",
        )

    def test_no_prod_ssm_path_in_dev_workflow(self):
        """The dev workflow MUST NOT touch ``/blitzlog/prod/``.

        Reading prod SSM parameters from a dev workflow is either
        a copy-paste error (the prod path would deploy to dev's
        state with prod's params) or a privilege-escalation
        primitive (a dev dispatch with prod's data would update
        prod from a dev apply — even though the deploy role's IAM
        scopes reads to ``/blitzlog/dev/*`` AND ``/blitzlog/prod/*``,
        the *intent* of the dev workflow is dev-only).
        """
        self.assertNotIn(
            "/blitzlog/prod/",
            self.text,
            "terraform-apply-dev.yml must NOT reference `/blitzlog/prod/` "
            "(the dev workflow is dev-only; prod SSM stays in the release cycle)",
        )

    def test_local_exec_python_resolution_works(self):
        """The dev workflow MUST install Python 3.12 via `mise install`.

        The local-exec in `null_resource.lambda_build` resolves
        Python 3.12 from `~/.local/share/mise/installs/python/...`
        (see infra/aws/modules/core/lambda.tf:65-75). Without mise,
        the apply fails with "Python 3.12 not found".
        """
        self.assertIn(
            "jdx/mise-action@v4",
            self.text,
            "terraform-apply-dev.yml must use jdx/mise-action to install mise",
        )
        self.assertIn(
            "mise install",
            self.text,
            "terraform-apply-dev.yml must run `mise install` "
            "(puts Python 3.12 in ~/.local/share/mise/installs/python/... "
            "where the local-exec resolves it)",
        )


class TestStateKeyLayout(unittest.TestCase):
    """The state key MUST be the same string on every surface (issue #191).

    The state layout is ``blitzlog/<env>.tfstate``. Four surfaces
    carry that key:

    - ``release.yml``'s deploy job (``STATE_KEY`` expression),
    - ``terraform-apply-dev.yml``'s env block (``STATE_KEY``),
    - the deploy role's S3 grant in ``deploy-role.tf``,
    - the shipped ``*-backend.hcl.example`` templates the operator
      copies.

    If one of them moves without the others, CI either reads an EMPTY
    state (the key points at a deleted object) and plans to recreate
    every resource, or fails closed with ``AccessDenied``. This class
    pins the surfaces together so a future key change cannot move one
    without the others.
    """

    EXPECTED_KEYS = STATE_KEYS_BY_ENV
    BACKEND_EXAMPLES = BACKEND_EXAMPLES_BY_ENV
    OLD_KEYS = OLD_STATE_KEYS

    @classmethod
    def setUpClass(cls):
        cls.release_text = RELEASE_YML.read_text()
        cls.apply_dev_text = APPLY_DEV_YML.read_text()
        cls.deploy_role_text = DEPLOY_ROLE_TF.read_text()

    def _state_key_values(self, text):
        """Return the set of state keys a workflow's STATE_KEY can resolve to.

        release.yml uses a conditional expression
        (``... && 'blitzlog/prod.tfstate' || 'blitzlog/dev.tfstate'``);
        terraform-apply-dev.yml uses a literal. Both are handled here.
        """
        m = re.search(r"(?m)^\s*STATE_KEY:\s*(?P<value>.+)$", text)
        self.assertIsNotNone(
            m,
            "the deploy workflow must declare a STATE_KEY env var",
        )
        raw = m.group("value").strip()
        if raw.startswith("${{"):
            # Conditional expression: keep only the quoted literals that
            # look like state keys (the expression also quotes 'release').
            return {k for k in re.findall(r"'([^']+)'", raw) if k.endswith(".tfstate")}
        return {raw.strip("\"'")}

    def _granted_state_keys(self):
        """Return the state keys the deploy role's S3 grant names."""
        body = _policy_body_for_role("deploy", self.deploy_role_text)
        m = re.search(
            r'Sid\s*=\s*"TerraformStateS3".*?Resource\s*=\s*\[(?P<values>.*?)\]',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(
            m,
            "deploy-role.tf must declare the TerraformStateS3 statement with a Resource list",
        )
        bucket_prefix = "arn:aws:s3:::${var.tf_backend_bucket}/"
        return {
            arn[len(bucket_prefix) :]
            for arn in re.findall(r'"([^"]+)"', m.group("values"))
            if arn.startswith(bucket_prefix) and arn.endswith(".tfstate")
        }

    def test_release_workflow_state_keys(self):
        """release.yml MUST resolve to the two deployable state keys."""
        self.assertEqual(
            self._state_key_values(self.release_text),
            {"blitzlog/prod.tfstate", "blitzlog/dev.tfstate"},
            "release.yml's STATE_KEY must resolve to `blitzlog/prod.tfstate` "
            "or `blitzlog/dev.tfstate` (issue #191)",
        )

    def test_apply_dev_workflow_state_key(self):
        """terraform-apply-dev.yml MUST use the dev state key."""
        self.assertEqual(
            self._state_key_values(self.apply_dev_text),
            {"blitzlog/dev.tfstate"},
            "terraform-apply-dev.yml's STATE_KEY must be `blitzlog/dev.tfstate` "
            "(issue #191)",
        )

    def test_backend_examples_pin_the_same_keys(self):
        """The shipped backend templates MUST pin the same keys."""
        for env, filename in self.BACKEND_EXAMPLES.items():
            path = REPO_ROOT / "infra" / "aws" / env / filename
            self.assertTrue(
                path.exists(),
                f"infra/aws/{env}/{filename} must exist so the state key is "
                "pinned in git (issue #191)",
            )
            text = path.read_text()
            m = re.search(r'(?m)^\s*key\s*=\s*"(?P<key>[^"]+)"', text)
            self.assertIsNotNone(
                m,
                f"infra/aws/{env}/{filename} must set a `key` for the S3 backend",
            )
            self.assertEqual(
                m.group("key"),
                self.EXPECTED_KEYS[env],
                f"infra/aws/{env}/{filename} must pin the state key "
                f"`{self.EXPECTED_KEYS[env]}` (issue #191)",
            )

    def test_workflow_keys_are_a_subset_of_the_backend_templates(self):
        """Every key CI can deploy MUST exist in the shipped templates.

        The templates carry the bootstrap key too — the operator's
        local stack uses it — so CI's two keys must be a subset.
        """
        template_keys = set(self.EXPECTED_KEYS.values())
        self.assertLessEqual(
            self._state_key_values(self.release_text),
            template_keys,
            "release.yml's state keys must exist in the shipped backend templates",
        )
        self.assertLessEqual(
            self._state_key_values(self.apply_dev_text),
            template_keys,
            "terraform-apply-dev.yml's state key must exist in the shipped "
            "backend templates",
        )

    def test_deploy_role_grants_exactly_the_deployable_keys(self):
        """The deploy role's S3 grant MUST name exactly the two CI keys.

        Not the bootstrap key (the operator applies that stack, and a
        grant would let the role delete its state) and not a wildcard
        (which would cover the bootstrap key anyway).
        """
        self.assertEqual(
            self._granted_state_keys(),
            {"blitzlog/prod.tfstate", "blitzlog/dev.tfstate"},
            "the deploy role must be granted exactly the two deployable state "
            "keys (issue #191)",
        )

    def test_no_surface_still_references_the_old_keys(self):
        """No tracked file may still point at the pre-#191 keys.

        The old keys were deleted from the bucket. A file that still
        names one is either stale documentation or — worse — a
        deployment path that would read an empty state.
        """
        files = [
            RELEASE_YML,
            APPLY_DEV_YML,
            DEPLOY_ROLE_TF,
            REPO_ROOT / "README.md",
            REPO_ROOT / "SECURITY.md",
            REPO_ROOT / "infra" / "aws" / "bootstrap" / "terraform.tfvars.example",
            REPO_ROOT / "infra" / "aws" / "dev" / "terraform.tfvars.example",
            REPO_ROOT / "infra" / "aws" / "prod" / "terraform.tfvars.example",
        ]
        for env, filename in self.BACKEND_EXAMPLES.items():
            files.append(REPO_ROOT / "infra" / "aws" / env / filename)
        for path in files:
            text = path.read_text()
            for old in self.OLD_KEYS:
                self.assertNotIn(
                    old,
                    text,
                    f"{path.relative_to(REPO_ROOT)} still references the pre-#191 "
                    f"state key `{old}`",
                )


class TestDeploySecretsParameters(unittest.TestCase):
    """Static checks on infra/aws/bootstrap/secrets.tf.

    The deploy workflows fetch per-env config + secrets from SSM
    Parameter Store. This file is what *writes* the parameters
    (with values from ``var.dev`` / ``var.prod``, declared in
    variables.tf as ``map(string)`` and cycled through
    ``["dev", "prod"]`` in a single for_each) at bootstrap-apply
    time. A regression here — wrong name, wrong type, value-from-
    string-literal instead of from a var — surfaces as either a
    deploy-time ParameterNotFound or a placeholder sneaking into
    production.
    """

    @classmethod
    def setUpClass(cls):
        cls.text = SECRETS_TF.read_text()

    def test_secrets_tf_exists(self):
        """infra/aws/bootstrap/secrets.tf MUST exist (the file that
        provisions the per-env SSM parameters the deploy workflows
        fetch).

        Without it, the bootstrap apply doesn't create any of the
        parameters the deploy workflow reads, and the next
        `terraform apply` against infra/<env> fails with
        ParameterNotFound at fetch time.
        """
        self.assertTrue(
            SECRETS_TF.exists(),
            f"infra/aws/bootstrap/secrets.tf must exist "
            f"(provisions per-env SSM parameters; checked path: {SECRETS_TF})",
        )

    def test_provisions_per_env_string_and_secure_resources(self):
        """secrets.tf MUST declare one String-typed resource and
        one SecureString-typed resource, each iterating over
        dev/prod.

        Splitting by type is the cleanest way to express the
        `key_id` attribute (which the AWS provider only allows
        for `SecureString`). Collapsing them into a single
        resource with a conditional `key_id` is a valid
        alternative — the test just guards that *both* types are
        provisioned.
        """
        self.assertRegex(
            self.text,
            r'resource\s+"aws_ssm_parameter"\s+"deploy_string"',
            "secrets.tf must declare `aws_ssm_parameter.deploy_string` "
            "(for non-secret config: region, VPC ID, bucket names, ...)",
        )
        self.assertRegex(
            self.text,
            r'resource\s+"aws_ssm_parameter"\s+"deploy_secure"',
            "secrets.tf must declare `aws_ssm_parameter.deploy_secure` "
            "(for credentials: PEM keys, HMAC secrets, API tokens)",
        )

    def test_secure_resource_uses_aws_managed_kms_key(self):
        """The SecureString resource MUST use the AWS-managed KMS
        key (``alias/aws/ssm``).

        A customer-managed key (CMK) adds a key-policy management
        surface that's out of scope for this PR. The
        AWS-managed key is free and gives at-rest encryption
        with no extra config.
        """
        # Scope the assertion to the deploy_secure resource body.
        m = re.search(
            r'(?ms)resource\s+"aws_ssm_parameter"\s+"deploy_secure"\s*\{(?P<body>.*?)\n\}',
            self.text,
        )
        self.assertIsNotNone(
            m,
            "secrets.tf must declare `aws_ssm_parameter.deploy_secure`",
        )
        body = m.group("body")
        self.assertRegex(
            body,
            r'key_id\s*=\s*"alias/aws/ssm"',
            'secrets.tf\'s deploy_secure resource must use `key_id = "alias/aws/ssm"` '
            "(AWS-managed KMS key; free; no key-policy management needed)",
        )

    def test_no_ignore_changes_value_lifecycle(self):
        """Neither resource MUST have ``lifecycle.ignore_changes = [value]``.

        With the current design the value comes from a
        ``var.<env>_<leaf>``, so a re-apply with the same tfvars
        produces no diff (terraform's value source is the var, not
        SSM). An ``ignore_changes = [value]`` would silently swallow
        intentional value updates from a regenerated tfvars — a
        footgun. Drop it.
        """
        for resource_name in ("deploy_string", "deploy_secure"):
            m = re.search(
                rf'(?ms)resource\s+"aws_ssm_parameter"\s+"{resource_name}"\s*\{{(?P<body>.*?)\n\}}',
                self.text,
            )
            self.assertIsNotNone(
                m,
                f"secrets.tf must declare `aws_ssm_parameter.{resource_name}`",
            )
            body = m.group("body")
            self.assertNotRegex(
                body,
                r"ignore_changes\s*=\s*\[value\]",
                f"secrets.tf's {resource_name} must NOT have "
                "`ignore_changes = [value]`. "
                "The value is sourced from a tfvars var; an "
                "ignore_changes would mask intentional updates.",
            )

    def test_value_precondition_fails_fast_on_null(self):
        """Both SSM resources MUST have a ``lifecycle.precondition``
        that fails the apply when ``local.env_values[env][leaf]`` is
        null (i.e., the operator's per-env tfvars doesn't supply the
        leaf AND there's no default in ``leaf_defaults``).

        Empty values (e.g. ``aws-profile`` when the operator's per-env
        tfvars doesn't set it) are filtered out by the for_each — the
        SSM parameter is simply not created, and the per-env apply
        reads via ``get-parameters-by-path`` and falls back to the
        per-env variable's default. The precondition only fires on
        null, which is the case the operator MUST fix (5 required
        keys).
        """
        for resource_name in ("deploy_string", "deploy_secure"):
            m = re.search(
                rf'(?ms)resource\s+"aws_ssm_parameter"\s+"{resource_name}"\s*\{{(?P<body>.*?)\n\}}',
                self.text,
            )
            self.assertIsNotNone(
                m,
                f"secrets.tf must declare `aws_ssm_parameter.{resource_name}`",
            )
            body = m.group("body")
            self.assertRegex(
                body,
                r"lifecycle\s*\{[^}]*precondition\s*\{[^}]*condition\s*=\s*local\.env_values\[each\.value\.env\]\[each\.value\.leaf\]\s*!=\s*null",
                f"secrets.tf's {resource_name} must have a "
                "`lifecycle { precondition { condition = local.env_values[...] != null } }` "
                "so a missing per-env tfvars value fails at plan time with a clear error, "
                "not mid-apply with the AWS provider's cryptic value-required message.",
            )
            # The error message must name the missing key and point
            # at the per-env tfvars the operator needs to edit.
            self.assertRegex(
                body,
                r"\$\{each\.value\.env\}/\$\{each\.value\.leaf\}\s+has no value",
                f"secrets.tf's {resource_name} precondition error_message must "
                "name the missing SSM parameter and tell the operator which per-env "
                "tfvars to edit.",
            )

    def test_for_each_skips_empty_values(self):
        """Both SSM resources MUST filter the for_each so that
        non-null empty values (e.g. ``aws-profile`` when the
        operator doesn't set it) are skipped.

        Without the filter, the bootstrap writes an empty string to
        SSM, which the API rejects with the cryptic
        "Member must have length greater than or equal to 1".
        Skipping the empty values is safe: the per-env apply reads
        via ``get-parameters-by-path``; if a key isn't in SSM,
        ``TF_VAR_<key>`` is empty and the per-env variable's
        default is used.

        The filter's ``if`` clause references
        ``local.env_values[...]`` (a value derived from
        ``var.dev``/``var.prod``, both ``sensitive = true``), which
        would normally make the whole ``for_each`` expression
        sensitive and trigger "Sensitive values ... cannot be used
        as for_each arguments". The fix is to wrap the condition
        in ``nonsensitive(...)`` — the bool result is just true/false,
        not a real secret, so stripping sensitivity is safe.
        """
        for resource_name in ("deploy_string", "deploy_secure"):
            m = re.search(
                rf'(?ms)resource\s+"aws_ssm_parameter"\s+"{resource_name}"\s*\{{(?P<body>.*?)\n\}}',
                self.text,
            )
            self.assertIsNotNone(
                m,
                f"secrets.tf must declare `aws_ssm_parameter.{resource_name}`",
            )
            body = m.group("body")
            # The for_each must have an `if nonsensitive(...)` filter
            # that keeps entries where value is null OR non-empty
            # (i.e., skips only non-null empty values). The
            # `nonsensitive()` wrap is what prevents the sensitivity
            # error.
            self.assertIn(
                "nonsensitive(",
                body,
                f"secrets.tf's {resource_name} for_each must wrap its `if` "
                "filter in `nonsensitive(...)` so the for_each map itself "
                "isn't marked sensitive (var.dev/var.prod are sensitive; "
                "any derivation propagates unless explicitly stripped).",
            )
            self.assertIn(
                "local.env_values[combo[1]][combo[0]] == null",
                body,
                f"secrets.tf's {resource_name} for_each `if` must check "
                "value == null to keep null entries (so the precondition "
                "fires for missing required keys).",
            )
            self.assertIn(
                '!= ""',
                body,
                f"secrets.tf's {resource_name} for_each `if` must check "
                'value != "" to skip only non-null empty values.',
            )

    def test_overwrite_true_for_legacy_params(self):
        """Both SSM resources MUST set ``overwrite = true``.

        Without it, a re-apply against an AWS account that already
        has these parameters (e.g. from a previous bootstrap apply
        with the placeholder design) errors mid-apply with
        ``ParameterAlreadyExists``. ``overwrite = true`` makes
        ``PutParameter`` pass ``Overwrite=true`` so the new value
        replaces the old one.
        """
        for resource_name in ("deploy_string", "deploy_secure"):
            m = re.search(
                rf'(?ms)resource\s+"aws_ssm_parameter"\s+"{resource_name}"\s*\{{(?P<body>.*?)\n\}}',
                self.text,
            )
            self.assertIsNotNone(
                m,
                f"secrets.tf must declare `aws_ssm_parameter.{resource_name}`",
            )
            body = m.group("body")
            self.assertRegex(
                body,
                r"overwrite\s*=\s*true",
                f"secrets.tf's {resource_name} must have `overwrite = true` "
                "so a re-apply against an account with existing parameters "
                "doesn't fail with ParameterAlreadyExists.",
            )

    def test_parameter_names_match_ssm_layout(self):
        """The parameter names MUST be exactly
        ``/blitzlog/<env>/<leaf>`` so the deploy workflow's
        ``get-parameters-by-path --path /blitzlog/<env>/`` fetch
        returns them and the leaf-to-TF_VAR mapping is stable.
        """
        # Each resource's `name` attribute must be templated to
        # /blitzlog/${env}/${leaf} — not hard-coded to a single
        # env, not widened to a different prefix.
        for resource_name in ("deploy_string", "deploy_secure"):
            m = re.search(
                rf'(?ms)resource\s+"aws_ssm_parameter"\s+"{resource_name}"\s*\{{(?P<body>.*?)\n\}}',
                self.text,
            )
            self.assertIsNotNone(
                m,
                f"secrets.tf must declare `aws_ssm_parameter.{resource_name}`",
            )
            body = m.group("body")
            self.assertRegex(
                body,
                r'name\s*=\s*"/blitzlog/\$\{each\.value\.env\}/\$\{each\.value\.leaf\}"',
                f"secrets.tf's {resource_name} must use "
                '`name = "/blitzlog/${each.value.env}/${each.value.leaf}"` '
                "(matches the deploy workflow's get-parameters-by-path fetch)",
            )

    def test_value_comes_from_env_values_local(self):
        """Both resources MUST source their ``value`` from the
        ``local.env_values`` lookup, not a string literal.

        A regression to a hard-coded value (e.g. ``value =
        "PLACEHOLDER_SET_VIA_AWS_CLI"`` or ``value = "real-key"``)
        would either (a) leak a placeholder into the deploy or
        (b) bake a value into the bootstrap state that should
        live in the operator's tfvars.

        ``local.env_values`` is built in ``secrets.tf`` by cycling
        through ``["dev", "prod"]`` (one for_each product over
        leaves × envs) and reading each value from
        ``var.<env>[leaf]`` with a fallback to
        ``local.leaf_defaults[leaf]``. Both resources then look up
        the value from the ``env_values`` map.
        """
        # The env_values local must exist and be keyed by env.
        self.assertIn(
            "env_values",
            self.text,
            "secrets.tf must declare a `local.env_values` map "
            "(<env> -> { <leaf> = <value> })",
        )
        # The leaf_defaults local must exist (the per-leaf
        # fallback for keys absent from var.dev / var.prod).
        self.assertIn(
            "leaf_defaults",
            self.text,
            "secrets.tf must declare a `local.leaf_defaults` map "
            "(provides defaults for keys absent from var.dev / var.prod)",
        )
        for resource_name in ("deploy_string", "deploy_secure"):
            m = re.search(
                rf'(?ms)resource\s+"aws_ssm_parameter"\s+"{resource_name}"\s*\{{(?P<body>.*?)\n\}}',
                self.text,
            )
            self.assertIsNotNone(
                m,
                f"secrets.tf must declare `aws_ssm_parameter.{resource_name}`",
            )
            body = m.group("body")
            # The value line must reference local.env_values.
            # We don't pin the exact syntax, just that the value
            # is sourced from `local.env_values[...]`.
            self.assertRegex(
                body,
                r"value\s*=\s*local\.env_values\[",
                f"secrets.tf's {resource_name} must source its `value` from "
                "`local.env_values[...]` (not a string literal) so the "
                "value comes from the operator's tfvars, not from a hard-coded "
                "placeholder or in-repo secret.",
            )
            # And must NOT use the literal placeholder string.
            self.assertNotIn(
                "PLACEHOLDER_SET_VIA_AWS_CLI",
                body,
                f"secrets.tf's {resource_name} must NOT contain the literal "
                "`PLACEHOLDER_SET_VIA_AWS_CLI` placeholder — values come from vars now.",
            )

    def test_env_values_cycles_through_dev_prod(self):
        """``local.env_values`` MUST be built by iterating over
        ``local.deploy_envs`` (currently ``["dev", "prod"]``), so
        adding a third env is a one-line change in ``deploy_envs``.

        Hard-coding ``"dev"`` / ``"prod"`` in the for_each would
        mean new envs need edits in multiple places.
        """
        # The for_each product must include deploy_envs.
        for resource_name in ("deploy_string", "deploy_secure"):
            m = re.search(
                rf'(?ms)resource\s+"aws_ssm_parameter"\s+"{resource_name}"\s*\{{(?P<body>.*?)\n\}}',
                self.text,
            )
            self.assertIsNotNone(
                m,
                f"secrets.tf must declare `aws_ssm_parameter.{resource_name}`",
            )
            body = m.group("body")
            self.assertIn(
                "local.deploy_envs",
                body,
                f"secrets.tf's {resource_name} for_each must iterate over `local.deploy_envs` "
                "(currently ['dev', 'prod']); hard-coding the env list defeats the cycle-through pattern.",
            )

    def test_string_resource_has_no_key_id(self):
        """The String-typed resource MUST NOT have a ``key_id``
        attribute (the AWS provider rejects it for `String` type).

        Splitting into two resources (rather than one with a
        conditional `key_id`) is the chosen pattern; this test
        guards the asymmetry.
        """
        m = re.search(
            r'(?ms)resource\s+"aws_ssm_parameter"\s+"deploy_string"\s*\{(?P<body>.*?)\n\}',
            self.text,
        )
        self.assertIsNotNone(
            m,
            "secrets.tf must declare `aws_ssm_parameter.deploy_string`",
        )
        body = m.group("body")
        self.assertNotIn(
            "key_id",
            body,
            "secrets.tf's deploy_string resource must NOT have a `key_id` attribute "
            "(the AWS provider rejects it for `String` type; only SecureString uses KMS)",
        )

    def test_outputs_do_not_expose_reference_param_lists(self):
        """infra/aws/bootstrap/outputs.tf MUST NOT expose
        ``deploy_parameter_names`` or ``deploy_parameter_types``.

        Those outputs were references for the (now-deleted)
        one-time ``aws ssm put-parameter`` populate step. With
        Option B the bootstrap apply writes values directly, so
        the reference outputs are dead code. Dropping them keeps
        the bootstrap's surface small and prevents a future
        refactor from re-introducing the placeholder flow.
        """
        outputs_text = BOOTSTRAP_OUTPUTS_TF.read_text()
        self.assertNotRegex(
            outputs_text,
            r'output\s+"deploy_parameter_names"',
            'infra/aws/bootstrap/outputs.tf must NOT declare `output "deploy_parameter_names"` '
            "(removed: the operator no longer needs a reference list of parameter names; "
            "values come from the bootstrap tfvars).",
        )
        self.assertNotRegex(
            outputs_text,
            r'output\s+"deploy_parameter_types"',
            'infra/aws/bootstrap/outputs.tf must NOT declare `output "deploy_parameter_types"` '
            "(removed: the operator no longer needs a reference type map; "
            "the per-leaf type is hard-coded in secrets.tf).",
        )
        # The original bucket-name outputs must still be there.
        for must_still_be_there in (
            "agent_logs_bucket_arn",
            "agent_logs_bucket_name",
            "stt_models_bucket_arn",
            "stt_models_bucket_name",
        ):
            self.assertRegex(
                outputs_text,
                rf'output\s+"{must_still_be_there}"',
                f'infra/aws/bootstrap/outputs.tf must still declare `output "{must_still_be_there}"` '
                "(the bucket outputs are still useful for the per-env stacks).",
            )


if __name__ == "__main__":
    unittest.main()
