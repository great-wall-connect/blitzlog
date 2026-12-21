# Analogue of infra/aws/modules/core/iam.tf.
#
# Alicloud RAM (Resource Access Management) is the AWS IAM analogue.
# The policy shape is similar to IAM but the trust-policy `Service`
# principals and the action names differ:
#
#   * AWS `lambda.amazonaws.com` -> Alicloud `fc.aliyuncs.com`
#   * AWS `ec2.amazonaws.com`    -> Alicloud `ecs.aliyuncs.com`
#   * AWS `ssm:GetParameter`     -> Alicloud `oos:GetSecretParameter`
#   * AWS `s3:GetObject`         -> Alicloud `oss:GetObject`
#   * AWS `s3:ListBucket`        -> Alicloud `oss:ListBuckets` +
#                                   `oss:GetBucketAcl`
#   * AWS `ec2:RunInstances`     -> Alicloud `ecs:RunInstances`
#   * AWS `iam:PassRole`         -> Alicloud `ram:PassRole`
#   * AWS `logs:CreateLogGroup`  -> Alicloud `log:CreateLogGroup`
#                                   (singular — Aliyun SLS uses `log:`)
#   * AWS `sqs:SendMessage`      -> Alicloud `mns:SendMessage`
#   * AWS `scheduler:*`          -> N/A in this PR (no EventBridge
#                                   Scheduler equivalent). The
#                                   `BLITZLOG_PROVIDER=alicloud` path
#                                   holds a 1 h token only. Follow-up
#                                   issue for the Aliyun scheduler
#                                   equivalent of #145.
#
# ONE THING DOES NOT CARRY OVER, and it is the kind of rename that
# looks right and does nothing: the TAG CONDITION KEY.
#
#   * AWS `ec2:ResourceTag/<key>` -> Alicloud `acs:ResourceTag/<key>`
#
# The condition key is spelled `ecs:ResourceTag/...` here and that is
# wrong: Alicloud's GLOBAL condition keys are `acs:RequestTag/<key>`
# and `acs:ResourceTag/<key>` (the service-specific ECS key is
# `ecs:tag`, a "key:value" string). `ecs:ResourceTag/...` is neither
# — it is the AWS spelling with the service prefix swapped — so the
# condition never matches and the statement denies everything it
# covers. Aliyun's own ECS tag-permission documentation uses
# `acs:ResourceTag/<key>`.
#
# The Alicloud secret store is the OOS Parameter Store, so the
# secret grants are `oos:*` on
# `acs:oos:<region>:<account>:secretparameter/<name>`. The OOS
# resource exposes no ARN attribute, so the grants spell the ARNs
# out (the parameter names live in locals.tf).
#
# Three roles mirror the AWS side:
#   * alicloud_ram_role.lambda_role   - FC execution role
#   * alicloud_ram_role.ecs_agent_role - ECS instance role
# Per-user bot pool grants use literal `blitzlog/users/*` ARNs
# (mirroring the AWS-side literal in iam.tf:118-122).

# Function Compute execution role.
resource "alicloud_ram_role" "lambda_role" {
  role_name   = "blitzlog-${var.environment}-function-role"
  description = "FC execution role for blitzlog (env: ${var.environment})"
  assume_role_policy_document = jsonencode({
    Version = "1"
    Statement = [{
      Effect = "Allow"
      Principal = {
        # The FC service itself (the function's execution role) and
        # the API Gateway, which assumes this role to invoke the
        # function — it is the `arn_role` on the API's FC backend.
        # Without the gateway in the trust policy its AssumeRole is
        # rejected with "Function Compute AssumeRole failed: status=403
        # NoPermission" and every invocation 403s.
        #
        # Only the "Service" principal type is accepted here: an
        # account-root principal is rejected with
        # "MalformedPolicyDocument — Unsupported principal type".
        Service = ["fc.aliyuncs.com", "apigateway.aliyuncs.com"]
      }
      Action = "sts:AssumeRole"
    }]
  })
  force = true
}

# Function Compute policy. Mirrors the inline policy in
# infra/aws/modules/core/iam.tf:16-214 with the action renames above.
# The `scheduler:CreateSchedule` and `iam:PassRole` Sids are dropped
# (no Alicloud equivalent in this PR). The `iam:GetInstanceProfile`
# Sid becomes `ram:GetInstanceProfile`.
resource "alicloud_ram_policy" "lambda_policy" {
  policy_name = "blitzlog-${var.environment}-function-policy"
  # Alicloud caps a custom policy at 5 versions, and the provider
  # creates a new version on every change — without this the fifth
  # apply fails with "LimitExceeded.Policy.Version: The count of
  # policy version is limited to 5".
  rotate_strategy = "DeleteOldestNonDefaultVersionWhenLimitExceeded"
  policy_document = jsonencode({
    Version = "1"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ecs:RunInstances",
          "ecs:DescribeImages",
          "ecs:DescribeInstances",
          "ecs:CreateTags",
          "ecs:DescribeVSwitches",
          "ecs:DescribeSecurityGroups",
          "ecs:DescribeSpotPriceHistory",
        ]
        Resource = ["*"]
      },
      {
        # FC delivers this function's request / instance / function
        # logs to the logstore in logs.tf. FC 3.0 normally writes them
        # through its service-linked role; this function carries a role
        # of its own, so the write is granted explicitly rather than
        # assumed — the failure mode otherwise is a function with
        # log_config set and a logstore that stays empty.
        Effect = "Allow"
        Action = [
          "log:PostLogStoreLogs",
        ]
        Resource = [
          "acs:log:${var.alicloud_region}:${data.alicloud_account.current.id}:project/${alicloud_log_project.fc.project_name}/logstore/${alicloud_log_store.fc.logstore_name}",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "ecs:TerminateInstances",
        ]
        Resource = ["*"]
        Condition = {
          StringEquals = {
            "acs:ResourceTag/Purpose"     = "autonomous-agent"
            "acs:ResourceTag/Environment" = var.environment
          }
        }
      },
      {
        Effect = "Allow"
        Action = [
          "oos:GetSecretParameter",
        ]
        # Env-scoped: the FC reads the per-env GitHub App creds, the
        # STT config, the OpenCode API key, and the per-env ephemeral
        # root. The literal ARNs mirror the AWS-side
        # `aws_ssm_parameter.<name>.arn` references in iam.tf:55-67.
        Resource = [
          "${local.oos_secretparameter_arn}${local.oos_github_app_id_name}",
          "${local.oos_secretparameter_arn}${local.oos_github_app_private_key_name}",
          "${local.oos_secretparameter_arn}${local.oos_github_app_installation_name}",
          "${local.oos_secretparameter_arn}${local.oos_github_webhook_secret_name}",
          # Per-user bot pools and per-user local LLM config are
          # env-independent under blitzlog/users/ — same posture as
          # the AWS-side iam.tf:118-122.
          "${local.oos_secretparameter_arn}blitzlog/users",
          "${local.oos_secretparameter_arn}blitzlog/users/*",
          # The Packer-baked agent image id, published by
          # infra/alicloud/packer/scripts-ecs-ubuntu/05-publish-ami-id.sh.
          # The FC reads it at launch time to pick the image the agent
          # instance boots from (lambda/ec2.py::get_agent_ami). The
          # AWS-side analogue is the ssm:GetParameter grant on
          # `blitzlog/<env>/agent-ami-id-docker-ubuntu` in iam.tf:66.
          "${local.oos_secretparameter_arn}${local.oos_root}/agent-ami-id-ecs-ubuntu",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "oos:GetSecretParametersByPath",
        ]
        # The FC lists the per-user bot-pool + local-LLM config under
        # blitzlog/users/<login>/... (lambda/bot_pool.py::list_bot_pool)
        # — the OOS analogue of the AWS-side `ssm:GetParametersByPath`
        # grant. The KMS implementation had no equivalent: it listed
        # the whole store with `ListSecrets` and filtered client-side,
        # and that verb was never granted.
        #
        # The second path is the token-refresh sweep (issue #201): it
        # walks the per-run token parameters under
        # blitzlog/<env>/ephemeral/gh/... to find the runs that need
        # a fresh installation token.
        #
        # The bare path is listed ALONGSIDE the wildcard because OOS
        # authorizes `oos:GetSecretParametersByPath` against the PATH
        # (`secretparameter/<path>`), not against the parameters under
        # it — the resource type is `secretparameter/{#name}` in
        # Alibaba's RAM authorization table. The sweep lists
        # `blitzlog/<env>/ephemeral/gh`, which `.../gh/*` does not
        # match (the wildcard needs at least one more segment), so
        # without the bare path every tick answers
        #
        #   User.NoPermission … (GetSecretParametersByPath)
        #   NoPermissionType: ImplicitDeny
        #
        # and the token is never refreshed. The bot-pool path above
        # needs no such entry: it lists
        # `blitzlog/users/<login>/telegram/pool`, which `users/*` does
        # match.
        Resource = [
          "${local.oos_secretparameter_arn}blitzlog/users/*",
          "${local.oos_secretparameter_arn}${local.oos_ephemeral_root}/gh",
          "${local.oos_secretparameter_arn}${local.oos_ephemeral_root}/gh/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "fc:InvokeFunction",
        ]
        # The API Gateway invokes the function with this role's
        # credentials (the `arn_role` on the API's FC backend), so
        # the role needs the invoke verb on the function itself.
        # Without it the gateway's call is rejected with
        # "the caller is not authorized to perform 'fc:InvokeFunction'".
        Resource = "acs:fc:${var.alicloud_region}:${data.alicloud_account.current.id}:functions/${local.fc_function_name}"
      },
      {
        Effect = "Allow"
        Action = [
          "log:CreateLogGroup",
          "log:CreateLogStream",
          "log:PutLogEvents",
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ram:PassRole",
        ]
        # A RAM policy names a role `acs:ram:::role/<name>` — no
        # region, no account id. That is the form the ECS API's
        # PassRole check matches; the role's own `arn` attribute
        # (`acs:ram::<account-id>:role/<name>`) is a different string,
        # and a grant written that way is invisible to the check:
        # the launch answers `InvalidUser.PassRoleForbidden` ("The RAM
        # user does not have the privilege to pass a RAM role").
        #
        # Both are listed: the policy form is what the API matches,
        # the ARN form is what a human reads.
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          # The read set the ECS documentation lists alongside
          # `ram:PassRole` for granting a role to an instance.
          "ram:Get*",
          "ram:List*",
          "ram:Describe*",
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ram:GetInstanceProfile",
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "mns:SendMessage",
        ]
        Resource = local.mns_dlq_arn
      },
      {
        Effect = "Allow"
        Action = [
          "oos:GetSecretParameter",
        ]
        Resource = [
          "${local.oos_secretparameter_arn}${local.oos_opencode_api_key_name}",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "oss:GetObject",
          "oss:PutObject",
          "oss:DeleteObject",
        ]
        Resource = [
          "${local.agent_logs_bucket_arn}/bot-pool-locks/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "oss:GetBucketAcl",
        ]
        Resource = local.agent_logs_bucket_arn
        Condition = {
          StringLike = {
            "oss:prefix" = "bot-pool-locks/*"
          }
        }
      },
      {
        Effect = "Allow"
        Action = [
          "oss:PutObject",
        ]
        Resource = "${local.agent_logs_bucket_arn}/user-data/*"
      },
      {
        Effect = "Allow"
        Action = [
          "oos:CreateSecretParameter",
          "oos:UpdateSecretParameter",
          "oos:DeleteSecretParameter",
        ]
        # The FC writes the per-issue ephemeral GitHub token here at
        # launch time (lambda/ec2.py) and refreshes it in place
        # (lambda/handler.py).
        Resource = "${local.oos_secretparameter_arn}${local.oos_ephemeral_root}/*"
      },
      {
        Effect = "Allow"
        Action = [
          "kms:Decrypt",
          # The data key for a secret the function creates (the
          # per-issue ephemeral token). Scoped to the one CMK.
          "kms:GenerateDataKey",
        ]
        # The parameters are encrypted with the per-env CMK. OOS
        # decrypts them server-side, but Alicloud's own docs are
        # inconsistent about whether the caller also needs the KMS
        # key grant (the RAM dependent-action table lists only
        # `oos:TLSVersion`, the API prose mentions a KMS action), so
        # the grant is here: narrowly scoped to the one CMK, and
        # harmless if OOS decrypts with its own credentials.
        Resource = "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:key/${var.kms_key_id}"
      },
      {
        Effect = "Allow"
        Action = [
          "kms:GetSecretValue",
        ]
        # Each OOS encrypted parameter is a KMS SECRET named
        # `secret/oos/<parameter path>` — OOS implements its
        # encrypted parameter kind on top of KMS Secrets Manager, so
        # reading one needs `kms:GetSecretValue` on that secret.
        # `kms:Decrypt` is the action for CMKs (`key/...`) and does
        # NOT apply to a secret resource.
        #
        # Without this grant every read fails with
        # `Kms.SecretFailed` / `Forbidden.NoPermission` ("This
        # operation for acs:kms:<region>:<account>:secret/oos/... is
        # not allowed"), which the deploy legs read as "the
        # parameter is missing or empty" — it is neither.
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/${var.environment}/*",
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/users/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          # Writing an OOS parameter means writing the KMS secret
          # behind it (`secret/oos/<parameter path>`): the secret has
          # to be created, and a new version of its value stored —
          # which is `PutSecretValue` in the KMS Secrets Manager
          # API (there is no `EncryptSecret`).
          #
          # The CI deploy role never needed these: it only CREATES
          # the deploy-time parameters (the provider ignores changes
          # to their value, so it never updates one). The function
          # writes at runtime, and its first write failed with
          # `Kms.SecretFailed` / `Forbidden.NoPermission` (the
          # operation on the secret behind the ephemeral parameter
          # was forbidden), and the webhook answered
          # `EC2 launch failed`.
          "kms:CreateSecret",
          "kms:PutSecretValue",
          "kms:UpdateSecret",
          "kms:DeleteSecret",
        ]
        # Scoped to the two namespaces the function writes: the
        # per-env ephemeral tokens and the per-user bot-pool locks.
        #
        # `kms:CreateSecret` is INEFFECTIVE here — KMS does not support
        # resource-level authorization for it, so a path-scoped grant
        # matches nothing. The statement that makes a create work is the
        # wildcard-resource one below.
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/${var.environment}/ephemeral/*",
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/users/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "kms:CreateSecret",
        ]
        # `kms:CreateSecret` has NO resource-level authorization: KMS's
        # own RAM table lists its resource type as "All Resource `*`"
        # ("For APIs without resource-level permissions ... use an
        # asterisk (*) in the Resource element"), so a grant scoped to a
        # secret path is silently ineffective and the create is denied
        # with
        #
        #   Kms.SecretFailed / Forbidden.NoPermission
        #   This operation for acs:kms:<region>:<account>:secret is
        #   forbidden by permission system
        #
        # — note the bare `:secret`, with no name to match against.
        #
        # OOS `CreateSecretParameter` needs it (the API docs say so
        # outright), so an issue whose ephemeral-token parameter does
        # not exist yet could never launch at all. It stayed hidden
        # because the parameter pre-existed from the first run and every
        # later run took the UPDATE path — until the watchdog started
        # deleting the parameter at teardown.
        #
        # The scope that still constrains this is the OOS one: the
        # function can only create PARAMETERS under its own namespaces
        # (`oos:CreateSecretParameter` on
        # `secretparameter/blitzlog/<env>/ephemeral/*`). This wildcard
        # only lets it create the KMS secret behind such a parameter.
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "oss:GetObject",
        ]
        # The FC function fetches its own code zip from OSS at cold
        # start (see alicloud_oss_bucket_object.fc_code in
        # function_compute.tf and the
        # code{oss_bucket_name=…,oss_object_name=…} block on
        # alicloud_fcv3_function.handler). The grant is restricted to
        # this env's `fc-code/` prefix so the role cannot read other
        # paths under the agent-logs bucket. The prefix (rather than
        # one exact key) because the key carries the code version —
        # see `local.fc_code_object_key`. The deploy-time AK that
        # uploads the zip is the bucket owner; it does not need a RAM
        # grant.
        Resource = "${local.agent_logs_bucket_arn}/fc-code/${var.environment}/*"
      },
    ]
  })
}

resource "alicloud_ram_role_policy_attachment" "lambda_policy" {
  policy_name = alicloud_ram_policy.lambda_policy.policy_name
  policy_type = "Custom"
  role_name   = alicloud_ram_role.lambda_role.role_name
}

# ECS instance role.
resource "alicloud_ram_role" "ecs_agent_role" {
  role_name   = "blitzlog-${var.environment}-ecs-agent-role"
  description = "ECS execution role for the blitzlog agent (env: ${var.environment})"
  assume_role_policy_document = jsonencode({
    Version = "1"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = ["ecs.aliyuncs.com"]
      }
      Action = "sts:AssumeRole"
    }]
  })
  force = true
}

# ECS agent policy. Mirrors the inline policy in
# infra/aws/modules/core/iam.tf:231-344 with the action renames. The
# `scheduler:DeleteScheduleGroup` Sid (issue #145 watchdog cleanup)
# is dropped — no Alicloud scheduler equivalent in this PR.
resource "alicloud_ram_policy" "ecs_agent_policy" {
  policy_name = "blitzlog-${var.environment}-ecs-agent-policy"
  # Alicloud caps a custom policy at 5 versions, and the provider
  # creates a new version on every change — without this the fifth
  # apply fails with "LimitExceeded.Policy.Version: The count of
  # policy version is limited to 5".
  rotate_strategy = "DeleteOldestNonDefaultVersionWhenLimitExceeded"
  policy_document = jsonencode({
    Version = "1"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ecs:TerminateInstances",
          # The instance releases ITSELF at the end of a run: the
          # watchdog calls `aliyun ecs DeleteInstances --Force true`
          # (infra/alicloud/packer/scripts-ecs-ubuntu/watchdog.sh).
          # Without this grant the teardown is denied and the instance
          # stays up, billing, after every run.
          "ecs:DeleteInstances",
        ]
        Resource = ["*"]
        Condition = {
          StringEquals = {
            "acs:ResourceTag/Purpose"     = "autonomous-agent"
            "acs:ResourceTag/Environment" = var.environment
          }
        }
      },
      {
        Effect = "Allow"
        Action = [
          "oss:GetObject",
          "oss:PutObject",
        ]
        Resource = [
          "${local.agent_logs_bucket_arn}/${var.environment}/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "oss:GetObject",
          "oss:PutObject",
          # Issue #125: the watchdog releases the bot-pool lock with
          # `blitzlog_oss_rm` when the agent container exits
          # (infra/alicloud/packer/scripts-ecs-ubuntu/watchdog.sh).
          # Without oss:DeleteObject the lock would never be released
          # and the same bot could not be picked up by the next run.
          # The AWS-side analogue is the s3:DeleteObject grant on
          # bot-pool-locks/* in infra/aws/modules/core/iam.tf:128.
          "oss:DeleteObject",
        ]
        Resource = [
          "${local.agent_logs_bucket_arn}/bot-pool-locks/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          # Issue #125: the assisted-mode bootstrap probes for a
          # previous session's metadata.json with `blitzlog_oss_ls`,
          # and the watchdog's lock release checks whether the lock
          # object still exists. The AWS-side analogue is
          # s3:ListBucket with a bot-pool-locks/* prefix condition.
          "oss:ListObjects",
        ]
        Resource = local.agent_logs_bucket_arn
        Condition = {
          StringLike = {
            "oss:prefix" = "bot-pool-locks/*"
          }
        }
      },
      {
        Effect = "Allow"
        Action = [
          "oss:GetObject",
        ]
        # user-data/* is the function→ECS handoff for the bootstrap
        # script. The function writes one ephemeral script per ECS
        # launch to oss://<bucket>/user-data/... and the matching ECS
        # reads it via the user-data downloader
        # (_build_oss_downloader_script does `ossutil cp`). The
        # <env>/* restriction above is for *run logs*, not user-data.
        # The script contains no secrets (those come from KMS in the
        # next step), so widening read access across all ECS instances
        # is intentional.
        Resource = [
          "${local.agent_logs_bucket_arn}/user-data/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "oss:GetBucketAcl",
        ]
        Resource = local.agent_logs_bucket_arn
        Condition = {
          StringLike = {
            "oss:prefix" = "${var.environment}/*"
          }
        }
      },
      {
        Effect = "Allow"
        Action = [
          "oos:GetSecretParameter",
          # The watchdog DELETES the per-run installation token at
          # teardown (infra/alicloud/packer/scripts-ecs-ubuntu/watchdog.sh).
          # Without this verb the delete is denied, the failure is
          # swallowed, and every run leaves a LIVE GitHub App
          # installation token sitting in the OOS Parameter Store — a
          # credential nobody ever rotates. The AWS-side analogue is the
          # `ssm:DeleteParameter` grant on the EC2 agent role.
          "oos:DeleteSecretParameter",
        ]
        Resource = [
          "${local.oos_secretparameter_arn}${local.oos_opencode_api_key_name}",
          "${local.oos_secretparameter_arn}${local.oos_stt_api_url_name}",
          "${local.oos_secretparameter_arn}${local.oos_stt_api_key_name}",
          "${local.oos_secretparameter_arn}${local.oos_stt_model_name}",
          "${local.oos_secretparameter_arn}${local.oos_stt_language_name}",
          "${local.oos_secretparameter_arn}${local.oos_stt_models_bucket_name}",
          "${local.oos_secretparameter_arn}${local.oos_ephemeral_root}/*",
          # Per-user local LLM config is env-independent — same
          # posture as the AWS-side iam.tf:323.
          "${local.oos_secretparameter_arn}blitzlog/users/*/local-llm/*",
          # Per-user git author identity (issue #119). Same broad
          # `users/*/git-author/*` shape as the local-llm grant
          # above — narrow enough to exclude the telegram bot tokens
          # and allowed-user-id params, which the ECS instance role
          # must NOT be able to read. The two git-author params are
          # non-secret String types whose values appear on every
          # agent commit.
          "${local.oos_secretparameter_arn}blitzlog/users/*/git-author/*",
          # Per-user OpenCode model + credential (issue #165 / #204).
          # The instance reads the buyer's own inference credential
          # from here when they supplied one — that is the whole point
          # of the BYOK story.
          #
          # TRUST NOTE: the grant is `users/*`, not per-run, so an
          # instance running one user's task can read ANY user's
          # opencode credential. That is the same posture as the
          # local-llm grant above, and it is why the container must
          # not be able to reach the instance metadata service (the
          # watchdog drops it from the container's network) and why
          # issue #164 is the containment mechanism.
          "${local.oos_secretparameter_arn}blitzlog/users/*/opencode/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "kms:Decrypt",
        ]
        # Same reasoning as the FC role's grant: the parameters are
        # encrypted with the per-env CMK.
        Resource = "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:key/${var.kms_key_id}"
      },
      {
        Effect = "Allow"
        Action = [
          "kms:GetSecretValue",
        ]
        # Each OOS encrypted parameter is a KMS SECRET named
        # `secret/oos/<parameter path>` — OOS implements its
        # encrypted parameter kind on top of KMS Secrets Manager, so
        # reading one needs `kms:GetSecretValue` on that secret.
        # `kms:Decrypt` is the action for CMKs (`key/...`) and does
        # NOT apply to a secret resource.
        #
        # Without this grant every read fails with
        # `Kms.SecretFailed` / `Forbidden.NoPermission` ("This
        # operation for acs:kms:<region>:<account>:secret/oos/... is
        # not allowed"), which the deploy legs read as "the
        # parameter is missing or empty" — it is neither.
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/${var.environment}/*",
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/users/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "kms:DeleteSecret",
        ]
        # `oos:DeleteSecretParameter` is NOT enough on its own: OOS
        # deletes the KMS secret behind the parameter and authorizes the
        # caller against it, so without this verb the watchdog's
        # teardown delete fails with
        #
        #   Kms.SecretFailed / Forbidden.NoPermission
        #   This operation for acs:kms:<region>:<account>:secret/oos/
        #   blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue> is
        #   forbidden by permission system
        #
        # — and the run leaves a LIVE GitHub App installation token in
        # the store. (KMS's own DeleteSecret page claims the operation
        # needs no authorization; OOS disagrees, and OOS is the caller.)
        #
        # Unlike `kms:CreateSecret`, this one DOES support resource-level
        # authorization — the error names the full secret path — so it
        # stays scoped to the only namespace the watchdog deletes from.
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/${var.environment}/ephemeral/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "oss:GetObject",
        ]
        Resource = "${local.stt_models_bucket_arn}/*"
      },
    ]
  })
}

resource "alicloud_ram_role_policy_attachment" "ecs_agent_policy" {
  policy_name = alicloud_ram_policy.ecs_agent_policy.policy_name
  policy_type = "Custom"
  role_name   = alicloud_ram_role.ecs_agent_role.role_name
}

# Instance profile is the Alicloud analogue of
# aws_iam_instance_profile in iam.tf:346-349.
#
# Aliyun does not have a separate instance profile resource — the
# RAM role is attached directly to the ECS instance via the
# `RamRoleName` parameter on RunInstances. We just expose the role
# name as the equivalent output so the function env block can pass
# it through.
# (See `alicloud_ram_role.ecs_agent_role.role_name` usage in
# `AlicloudCompute.run_instances`.)
