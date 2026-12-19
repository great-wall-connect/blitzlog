# Terraform deploy role for the Alicloud stacks (issue #125).
#
# The Alicloud analogue of infra/aws/bootstrap/deploy-role.tf. The
# deploy workflow assumes this role via GitHub Actions OIDC.
#
# The role is intentionally broad: `terraform apply` has to manage every
# resource the core module creates, and narrowing any of them means the
# apply fails halfway with an AccessDenied.
#
# No `ecs.aliyuncs.com` service-principal statement, unlike the Packer
# role: the deploy runs on the GitHub Actions runner, not on an ECS
# instance.
#
# `local.github_repo` lives in packer-role.tf — Terraform allows ONE
# `locals` block per module, so the two roles share the single one.

resource "alicloud_ram_role" "deploy" {
  role_name   = "blitzlog-deploy-role"
  description = "Terraform deploy role for infra/alicloud/{dev,prod} (assumed via GitHub OIDC)"
  force       = true

  assume_role_policy_document = jsonencode({
    Version = "1"
    Statement = [
      {
        # GitHub Actions OIDC for any branch of
        # great-wall-connect/blitzlog. The `aud` claim must match the
        # OIDC provider's client id (sts.aliyuncs.com).
        Effect = "Allow"
        Principal = {
          Federated = ["acs:ram::${data.alicloud_account.current.id}:oidc-provider/${local.oidc_provider_name}"]
        }
        Action = "sts:AssumeRole"
        # Alicloud's RAM does NOT use the AWS condition keys for an
        # OIDC token — the claims live under `oidc:aud` / `oidc:iss` /
        # `oidc:sub`, not under `oidc:token.actions.githubusercontent.com:*`.
        # With the AWS key names the service populates nothing under them,
        # so the conditions can never be satisfied and every assume is
        # denied with `NoPermissionType: ImplicitDeny`.
        #
        # The subject needs the same globbing the AWS side uses:
        # GitHub embeds the numeric owner and repo ids in it
        # (`repo:<owner>@<owner-id>/<repo>@<repo-id>:<ref>`), so
        # `repo:owner/repo:*` matches nothing. The `*` after each
        # name covers the ids.
        Condition = {
          StringEquals = {
            "oidc:aud" = "sts.aliyuncs.com"
            "oidc:iss" = "https://token.actions.githubusercontent.com"
          }
          StringLike = {
            # The same glob the AWS side uses, and for the same reason:
            # GitHub embeds the numeric owner and repo ids in the
            # subject (`repo:<owner>@<owner-id>/<repo>@<repo-id>:<ref>`),
            # so a literal `repo:owner/repo:*` matches nothing. The `*`
            # after each name covers the ids.
            "oidc:sub" = "repo:great-wall-connect*/blitzlog*:ref:refs/heads/*"
          }
        }
      },
    ]
  })
}

resource "alicloud_ram_policy" "deploy" {
  policy_name = "blitzlog-deploy-policy"
  # Alicloud caps a custom policy at 5 versions, and the provider
  # creates a new version on every change — without this the fifth
  # apply fails with "LimitExceeded.Policy.Version: The count of
  # policy version is limited to 5".
  rotate_strategy = "DeleteOldestNonDefaultVersionWhenLimitExceeded"
  policy_document = jsonencode({
    Version = "1"
    Statement = [
      {
        # The function-compute + api-gateway + mns + network surface
        # the core module manages.
        Sid    = "AllowComputeAndNetworkManagement"
        Effect = "Allow"
        Action = [
          "fc:CreateFunction",
          "fc:DeleteFunction",
          "fc:UpdateFunction",
          "fc:UpdateFunctionCode",
          "fc:GetFunction",
          "fc:ListFunctions",
          "fc:CreateFunctionTrigger",
          "fc:DeleteFunctionTrigger",
          "fc:UpdateFunctionTrigger",
          "fc:GetFunctionTrigger",
          "fc:ListFunctionTriggers",
          # The provider reads a trigger when it refreshes one, and
          # updates it when the function's code changes.
          "fc:GetTrigger",
          "fc:UpdateTrigger",
          # ... and CREATES one when the stack declares a new trigger,
          # and DELETES one when it is removed. The FC v3 API
          # (fc:2023-03-30, which is what `alicloud_fcv3_trigger`
          # calls) renamed the v1 verbs above: the v3 calls are
          # `fc:CreateTrigger` / `fc:DeleteTrigger`, not
          # `fc:CreateFunctionTrigger` / `fc:DeleteFunctionTrigger`.
          #
          # The missing create verb stayed invisible for as long as
          # the stack declared only ONE trigger (the webhook): CI
          # only ever MODIFIED it, and `fc:UpdateTrigger` was
          # granted. The moment the stack declared a second trigger
          # (issue #201's token-refresh timer), the apply failed
          # with
          #
          #   403 AccessDenied: the caller is not authorized to
          #   perform 'fc:CreateTrigger' on resource
          #   'acs:fc:<region>:<account>:functions/<fn>/triggers/<name>'
          #
          # — and the dev stack was left without the trigger, so the
          # token-refresh sweep never fired. Grant the v3 verbs too.
          "fc:CreateTrigger",
          "fc:DeleteTrigger",
          "apigateway:CreateApi",
          "apigateway:DeleteApi",
          "apigateway:ModifyApi",
          # Deploying an API is what publishes it to the gateway.
          "apigateway:DeployApi",
          "apigateway:UndeployApi",
          "apigateway:DescribeApis",
          # The provider reads a single group / API / app when it
          # refreshes one — the plural verbs are not enough.
          "apigateway:DescribeApiGroup",
          "apigateway:DescribeApi",
          "apigateway:DescribeApp",
          "apigateway:DescribeDeployedApi",
          "apigateway:CreateApiGroup",
          "apigateway:DeleteApiGroup",
          "apigateway:ModifyApiGroup",
          "apigateway:DescribeApiGroups",
          "apigateway:CreateApp",
          "apigateway:DeleteApp",
          "apigateway:ModifyApp",
          "apigateway:DescribeApps",
          # The bootstrap stack opens the API Gateway product — the
          # provider's data source activates it when it is read.
          "apigateway:OpenApiGatewayService",
          "mns:CreateQueue",
          "mns:DeleteQueue",
          "mns:ModifyQueue",
          "mns:DescribeQueue",
          "mns:ListQueue",
          # The provider reads the queue's attributes on refresh.
          "mns:GetQueueAttributes",
          "vpc:CreateVpc",
          "vpc:DeleteVpc",
          "vpc:ModifyVpc",
          "vpc:DescribeVpcs",
          "vpc:CreateVSwitch",
          "vpc:DeleteVSwitch",
          "vpc:ModifyVSwitch",
          "vpc:DescribeVSwitches",
          "ecs:DescribeInstances",
          "ecs:DescribeImages",
          "ecs:DescribeSecurityGroups",
          # The provider reads the security group's attributes on
          # refresh.
          "ecs:DescribeSecurityGroupAttribute",
          "ecs:DescribeRegions",
          # The bootstrap stack creates the MNS subscription (the
          # service itself is opened from the console).
          "bssopenapi:CreateInstance",
          "bssopenapi:QueryInstance",
          "ecs:CreateSecurityGroup",
          "ecs:DeleteSecurityGroup",
          "ecs:AuthorizeSecurityGroupIngress",
          "ecs:RevokeSecurityGroupIngress",
        ]
        Resource = ["*"]
      },
      {
        # The OOS parameters + the KMS CMK the core module creates.
        # The grant needs the write verbs, not just the read one —
        # the apply creates the parameters that carry the GitHub App
        # private key and the webhook secret.
        Sid    = "AllowOOSParameterManagement"
        Effect = "Allow"
        Action = [
          "oos:CreateSecretParameter",
          "oos:UpdateSecretParameter",
          "oos:DeleteSecretParameter",
          "oos:GetSecretParameter",
          "oos:GetSecretParametersByPath",
          "oos:ListSecretParameterVersions",
          # The provider reads a parameter's tags on every refresh.
          "oos:ListTagResources",
        ]
        Resource = [
          "acs:oos:${var.alicloud_region}:${data.alicloud_account.current.id}:secretparameter/blitzlog/*",
        ]
      },
      {
        # Listing the parameters is authorized against the whole
        # namespace, not against the name the list is filtered by
        # (the RAM table for `oos:ListSecretParameters` names
        # `secretparameter/*`), so the grant cannot be narrowed to
        # `blitzlog/*` the way the other verbs are.
        #
        # A list answers with metadata only — names, descriptions and
        # the key each parameter is encrypted with. The VALUES still
        # need `oos:GetSecretParameter` (scoped to `blitzlog/*`) and
        # `kms:GetSecretValue` (scoped to the one CMK).
        Sid    = "AllowOOSParameterList"
        Effect = "Allow"
        Action = [
          "oos:ListSecretParameters",
        ]
        Resource = [
          "acs:oos:${var.alicloud_region}:${data.alicloud_account.current.id}:secretparameter/*",
        ]
      },
      {
        # The published id of the CMK (`blitzlog/shared/kms-key-id`) is
        # a PLAIN OOS parameter — the key id is not a secret, and it
        # is read with `oos:GetParameter` rather than
        # `oos:GetSecretParameter`.
        Sid    = "AllowSharedParameterRead"
        Effect = "Allow"
        Action = [
          "oos:GetParameter",
        ]
        Resource = [
          "acs:oos:${var.alicloud_region}:${data.alicloud_account.current.id}:parameter/blitzlog/shared/*",
        ]
      },
      {
        # The CMK that encrypts the OOS parameters. Default master
        # keys are free of charge — KMS bills for *instances*, and
        # this deployment does not buy one.
        #
        # The key is created by THIS stack, so it can be named: the
        # grant is on the one key, not on `key/*`. The key-management
        # verbs (CreateKey / DeleteKey / CreateGrant) are gone with
        # it — the per-env stacks create no keys, and a CI credential
        # that can rotate or delete any key in the account is a
        # blast radius nobody needs.
        Sid    = "AllowKMSKeyDecrypt"
        Effect = "Allow"
        Action = [
          "kms:Decrypt",
          # The bootstrap stack owns the key, and the CI applies that
          # stack — so the CI needs the verbs its in-place changes
          # use. Without them the deploy leg could not apply the
          # stack that grants it its own permissions.
          "kms:UpdateKeyDescription",
          "kms:SetDeletionProtection",
          "kms:DescribeKey",
        ]
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:key/${alicloud_kms_key.secrets.id}",
        ]
      },
      {
        # Reading an OOS encrypted parameter. OOS implements its
        # encrypted parameter kind on top of KMS Secrets Manager:
        # each parameter is a KMS secret named
        # `secret/oos/<parameter path>`, and the API docs require
        # `kms:GetSecretValue` on it. `kms:Decrypt` is the action
        # for CMKs (`key/...`) and does NOT apply to a secret.
        #
        # Without this grant every read fails with
        # `Kms.SecretFailed` / `Forbidden.NoPermission`, which the
        # deploy leg reads as "the parameter is missing or empty" —
        # it is neither.
        Sid    = "AllowOOSParameterRead"
        Effect = "Allow"
        Action = [
          "kms:GetSecretValue",
        ]
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/*",
        ]
      },
      {
        # Updating an OOS encrypted parameter. `UpdateSecretParameter`
        # writes the KMS secret behind it (`secret/oos/<parameter
        # path>`), so the OOS verb alone is not enough: without these
        # the deploy leg's bootstrap apply fails with
        # `Kms.SecretFailed` / `Forbidden.NoPermission` on every
        # parameter whose live value differs from the last applied one
        # — the operator sets them out-of-band — and the run aborts in
        # "Apply the bootstrap stack", before the per-env stack is ever
        # planned.
        #
        # The write cannot clobber the operator's value: `secrets.tf`
        # sets `value` from the live parameter read back with
        # decryption, so an update carries the value that is actually
        # in OOS.
        #
        # Deliberately no create or delete verb on the secret: a NEW
        # deploy-time leaf is an operator-applied bootstrap, and the
        # create verb has no resource-level authorization, so granting
        # it here would let CI create any secret in the account.
        Sid    = "AllowOOSParameterUpdate"
        Effect = "Allow"
        Action = [
          "kms:PutSecretValue",
          "kms:UpdateSecret",
        ]
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/*",
        ]
      },
      {
        # The per-env stacks create the function's SLS project +
        # logstore (modules/core/logs.tf). Project creation is not
        # resource-scoped the way a logstore read is, so the grant is
        # account-wide — the same posture as the OSS and RAM statements
        # here.
        Sid    = "AllowSLSManagement"
        Effect = "Allow"
        Action = [
          "log:CreateProject",
          "log:GetProject",
          "log:UpdateProject",
          "log:DeleteProject",
          "log:ListProject",
          "log:CreateLogStore",
          "log:GetLogStore",
          "log:UpdateLogStore",
          "log:DeleteLogStore",
          "log:ListLogStores",
          "log:ListShards",
          # The provider reads (and manages) the project's and the
          # logstore's own sub-resources on every refresh, and each of
          # those is a separate RAM verb:
          #
          #   log:GetProjectPolicy   (the project's policy)
          #   log:GetLogStoreMeteringMode / log:GetLogStoreMultimodalConfiguration
          #
          # Without them `terraform plan` fails with
          #   "GetProjectPolicy Failed!!! ... Unauthorized" /
          #   "GetLogStoreMeteringMode Failed!!! ... Unauthorized".
          #
          # The families are granted with a wildcard rather than one
          # verb at a time: the provider's surface for these two
          # resources moves with every provider release, and a missing
          # verb only shows up as a failed plan (and another CI round
          # trip). The wildcards stop at the project / logstore
          # boundary — the log-DATA verbs (log:PostLogs, log:GetLogs)
          # are not covered, so the role cannot write or read the
          # logs themselves.
          #
          # The blast radius is the same as the grants above: this
          # role can already create and delete log projects and
          # logstores outright, so managing their sub-resources cannot
          # need a wider scope.
          "log:GetProject*",
          "log:SetProject*",
          "log:UpdateProject*",
          "log:DeleteProject*",
          "log:ListProject*",
          "log:GetLogStore*",
          "log:SetLogStore*",
          "log:UpdateLogStore*",
          "log:DeleteLogStore*",
          "log:ListLogStore*",
          # The logstore's INDEX (`alicloud_sls_index`) has its own
          # verbs, which the logstore families above do not cover. With
          # only those, the plan fails with
          #   "denied by sts or ram, action: log:GetIndex, resource:
          #    acs:log:<region>:<account>:project/<project>/logstore/<logstore>"
          # (run 50069444939, 2026-12-17 — the project-policy and
          # metering-mode reads had just been fixed and the plan died
          # one step later, here).
          "log:CreateIndex",
          "log:GetIndex",
          "log:UpdateIndex",
          "log:DeleteIndex",
          # The provider reads a resource's tags on every refresh.
          "log:ListTagResources",
        ]
        Resource = ["*"]
      },
      {
        # The OSS buckets + the function-code object the core module
        # writes (`alicloud_oss_bucket_object.fc_code`).
        Sid    = "AllowOSSManagement"
        Effect = "Allow"
        Action = [
          "oss:PutObject",
          "oss:GetObject",
          "oss:DeleteObject",
          "oss:ListObjects",
          "oss:GetBucketAcl",
          "oss:PutBucketAcl",
          "oss:ListBuckets",
          "oss:GetBucketInfo",
          "oss:PutBucketLifecycle",
          "oss:GetBucketLifecycle",
          "oss:DeleteBucketLifecycle",
          "oss:PutBucketVersioning",
          "oss:GetBucketVersioning",
          "oss:PutBucketEncryption",
          "oss:GetBucketEncryption",
          "oss:DeleteBucketEncryption",
          "oss:CreateBucket",
          "oss:DeleteBucket",
          "oss:PutBucketPolicy",
          "oss:GetBucketPolicy",
          "oss:DeleteBucketPolicy",
        ]
        Resource = ["*"]
      },
      {
        # RAM management: the core module creates the FC execution
        # role and the ECS instance role, plus their policies and
        # attachments. `ram:PassRole` is required so the deploy can
        # attach the roles to the FC function and the ECS instances.
        Sid    = "AllowRAMManagement"
        Effect = "Allow"
        Action = [
          "ram:CreateRole",
          "ram:DeleteRole",
          "ram:UpdateRole",
          "ram:UpdateAssumeRolePolicy",
          "ram:GetRole",
          "ram:ListRoles",
          "ram:CreatePolicy",
          # The provider creates a new policy version when it updates
          # a policy — the RAM policy cap is 5 versions per policy.
          "ram:CreatePolicyVersion",
          "ram:DeletePolicy",
          "ram:UpdatePolicy",
          "ram:GetPolicy",
          "ram:ListPolicies",
          "ram:AttachPolicy",
          "ram:DetachPolicy",
          "ram:ListAttachedRolePolicies",
          # The provider reads the policies attached to a role when it
          # refreshes one.
          "ram:ListPoliciesForRole",
          "ram:PassRole",
          # The provider reads a role's tags on every refresh.
          "ram:ListTagResources",
          # The decode helper turns a RAM denial into the resource
          # the check ran against.
          "ram:DecodeDiagnosticMessage",
        ]
        Resource = ["*"]
      },
      {
        # No `ecs:RunInstances` here — the spot-launch is done by the
        # Lambda at runtime, not by terraform. That grant lives on the
        # FC execution role (infra/alicloud/modules/core/ram.tf).
        Sid    = "AllowReadAgentResources"
        Effect = "Allow"
        Action = [
          "ecs:DescribeInstances",
          "ecs:DescribeTags",
          "ecs:DescribeNetworkInterfaces",
          "ecs:DescribeDisks",
          "ecs:DescribeVpcs",
        ]
        Resource = ["*"]
      },
      {
        Sid    = "AllowAccountRead"
        Effect = "Allow"
        Action = [
          "ram:GetAccountSummary",
          "ram:GetSecurityPreference",
          "vpc:DescribeVSwitches",
        ]
        Resource = ["*"]
      },
    ]
  })
}

resource "alicloud_ram_role_policy_attachment" "deploy" {
  policy_name = alicloud_ram_policy.deploy.policy_name
  policy_type = "Custom"
  role_name   = alicloud_ram_role.deploy.role_name
}

output "deploy_role_arn" {
  description = "ARN of the blitzlog-deploy-role. The release workflow assumes it via OIDC; set vars.ALICLOUD_ACCOUNT_ID to the account id."
  value       = alicloud_ram_role.deploy.arn
}
