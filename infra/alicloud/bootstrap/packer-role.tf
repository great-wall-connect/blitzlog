# Packer build role for the blitzlog Alicloud ECS image.
#
# The Alicloud analogue of infra/aws/bootstrap/packer-role.tf. The
# Alicloud Packer pipeline (infra/alicloud/packer/agent-ecs-ubuntu.pkr.hcl)
# runs in GitHub Actions via OIDC and assumes this role to read the
# source Ubuntu image, create the ECS image, publish the image id to
# /blitzlog/<env>/agent-ami-id-ecs-ubuntu, and read the STT models.
#
# GATED OFF BY DEFAULT — the release workflow's `alicloud-packer` job
# only runs when the repo variable ENABLE_ALICLOUD_BAKE is "true", so
# this role can exist without the bake ever firing.
#
# The `sub` claim is matched with StringLike rather than
# workflow_file_ref + ref, so no workflow path is pinned here — the
# same shape as the AWS-side packer role.
#
# The `ecs.aliyuncs.com` service-principal statement is there
# because the Packer build runs on an ECS instance that needs OSS +
# KMS credentials to download the whisper model and publish the image
# id — the AWS build VM gets the same via its instance profile.

# `data.alicloud_account.current` is declared in outputs.tf — it is
# shared by this file and the bucket ARNs there.

locals {
  # The GitHub repo, as "owner/repo". The `sub` claim matches on it,
  # so it must NOT be prefixed with the org again — that would produce
  # a subject matching nothing.
  github_repo = "great-wall-connect/blitzlog"

  # The RAM OIDC provider's NAME — the last segment of the provider
  # ARN (`acs:ram::<account-id>:oidc-provider/<name>`). It is the
  # IdP name in the RAM console, and Alicloud's name field takes no
  # slash, so this is NOT `local.github_repo`: the provider is
  # registered as "blitzlog", not as "great-wall-connect/blitzlog".
  # The STS OIDC token request names the provider by ARN, and the
  # trust policies below name it the same way — the three must agree
  # or the request is rejected with "No such OIDC Provider
  # registered".
  oidc_provider_name = "blitzlog"

  # The `alicloud_oss_bucket` resource has no `arn` attribute (the
  # data source in the core module does, but the bootstrap stack owns
  # the buckets directly), so the ARN is constructed the same way
  # infra/alicloud/modules/core/oss.tf does.
  #
  # The region segment is the bucket's OSS LOCATION ("oss-cn-hongkong"),
  # NOT the region id ("cn-hongkong"): OSS matches a RAM grant against
  # the bucket's location string, so a grant written with the region id
  # silently never matches and the bake's model download comes back 403
  # AccessDenied ("The bucket you access does not belong to you") even
  # though the policy document looks right.
  stt_models_bucket_arn = "acs:oss:${alicloud_oss_bucket.stt_models.location}:${data.alicloud_account.current.id}:${alicloud_oss_bucket.stt_models.bucket}"
}

resource "alicloud_ram_role" "packer_build" {
  role_name   = "blitzlog-packer-build-role"
  description = "Packer build role for the blitzlog Alicloud ECS image (assumed via GitHub OIDC)"
  force       = true

  assume_role_policy_document = jsonencode({
    Version = "1"
    Statement = [
      {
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
      {
        # The Packer-launched ECS build instance assumes this role via
        # its RAM role. Without it the build instance has no
        # credentials and the `ossutil cp` of the whisper model fails.
        Effect = "Allow"
        Principal = {
          Service = ["ecs.aliyuncs.com"]
        }
        Action = "sts:AssumeRole"
      },
    ]
  })
}

resource "alicloud_ram_policy" "packer_build" {
  policy_name = "blitzlog-packer-build-policy"
  # Alicloud caps a custom policy at 5 versions, and the provider
  # creates a new version on every change — without this the fifth
  # apply fails with "LimitExceeded.Policy.Version: The count of
  # policy version is limited to 5".
  rotate_strategy = "DeleteOldestNonDefaultVersionWhenLimitExceeded"
  policy_document = jsonencode({
    Version = "1"
    Statement = [
      {
        # ECS image creation + the instance lifecycle the builder
        # drives (launch, stop, terminate the build instance).
        #
        # The list is the plugin's own documented minimum
        # (packer-plugin-alicloud's builder/alicloud-ecs README) plus
        # the tag verbs this builder uses. The VPC / security-group
        # verbs are needed because the plugin creates the build
        # instance's own temporary security group rather than reusing
        # a pre-existing one.
        #
        # The EIP verbs are the bake's, not the plugin's: the plugin
        # cannot allocate the EIP itself (its AllocateEipAddress call
        # and its RunInstances call share one bandwidth setting, and
        # the two API constraints contradict each other), so the bake
        # job allocates the EIP before the build and releases it after
        # — see scripts/alicloud/bake-eip.sh. The Describe verbs are
        # what both halves need: the plugin looks the EIP up before
        # associating it, and the release step polls for the EIP to
        # reach the Available state (ReleaseEipAddress only accepts
        # an EIP in that state).
        Sid    = "AllowECSImageCreation"
        Effect = "Allow"
        Action = [
          "ecs:AttachKeyPair",
          "ecs:CreateImage",
          "ecs:CopyImage",
          "ecs:DescribeImages",
          "ecs:DescribeInstances",
          "ecs:DescribeSnapshots",
          "ecs:DescribeRegions",
          "ecs:DescribeSecurityGroups",
          "ecs:DescribeVSwitches",
          "ecs:DescribeVpcs",
          "ecs:DescribeKeyPairs",
          "ecs:DescribeDisks",
          "ecs:DescribeImageFromFamily",
          "ecs:DescribeEipAddresses",
          "ecs:CreateKeyPair",
          "ecs:DeleteKeyPairs",
          "ecs:ImportKeyPair",
          "ecs:DetachKeyPair",
          "ecs:CreateTags",
          "ecs:DeleteTags",
          "ecs:TagResources",
          "ecs:UntagResources",
          "ecs:AddTags",
          "ecs:RegisterImage",
          "ecs:DeregisterImage",
          "ecs:ModifyImageAttribute",
          "ecs:DescribeImageSharePermission",
          "ecs:ModifyImageSharePermission",
          "ecs:DeleteImage",
          "ecs:CancelCopyImage",
          "ecs:CreateSnapshot",
          "ecs:DeleteSnapshot",
          "ecs:RunInstances",
          "ecs:StartInstance",
          "ecs:StopInstances",
          "ecs:TerminateInstances",
          "ecs:CreateInstance",
          "ecs:DeleteInstance",
          # The plural form is the cleanup sweep's: it terminates a
          # build instance a dead runner left behind
          # (scripts/alicloud/sweep-bake-resources.sh).
          "ecs:DeleteInstances",
          "ecs:RebootInstance",
          "ecs:RenewInstance",
          "ecs:AllocatePublicIpAddress",
          "ecs:CreateSecurityGroup",
          "ecs:AuthorizeSecurityGroup",
          "ecs:AuthorizeSecurityGroupEgress",
          "ecs:DeleteSecurityGroup",
          "vpc:DescribeVpcs",
          "vpc:CreateVpc",
          "vpc:DeleteVpc",
          "vpc:DescribeVSwitches",
          "vpc:CreateVSwitch",
          "vpc:DeleteVSwitch",
          "vpc:DescribeEipAddresses",
          "vpc:AllocateEipAddress",
          "vpc:AssociateEipAddress",
          "vpc:UnassociateEipAddress",
          "vpc:ReleaseEipAddress",
        ]
        Resource = ["*"]
      },
      {
        # The image id is published to the OOS Parameter Store by the
        # 05-publish-ami-id.sh post-processor. One entry per env: the
        # Alicloud RAM ARN for an OOS parameter does not support a
        # `*` wildcard in the env segment the way the AWS parameter
        # ARN does.
        Sid    = "AllowOOSPublishAgentImageId"
        Effect = "Allow"
        Action = [
          "oos:CreateSecretParameter",
          "oos:UpdateSecretParameter",
          "oos:GetSecretParameter",
          "oos:DeleteSecretParameter",
          # The published id of the CMK the parameters are encrypted
          # with — a PLAIN OOS parameter, so the verb is
          # `oos:GetParameter` (infra/alicloud/bootstrap/kms.tf).
          "oos:GetParameter",
        ]
        Resource = [
          "acs:oos:${var.alicloud_region}:${data.alicloud_account.current.id}:secretparameter/blitzlog/dev/agent-ami-id-ecs-ubuntu",
          "acs:oos:${var.alicloud_region}:${data.alicloud_account.current.id}:secretparameter/blitzlog/prod/agent-ami-id-ecs-ubuntu",
          "acs:oos:${var.alicloud_region}:${data.alicloud_account.current.id}:parameter/blitzlog/shared/kms-key-id",
        ]
      },
      {
        # Reading the whisper model files from the shared STT bucket
        # during the bake.
        Sid    = "AllowReadingSTTModels"
        Effect = "Allow"
        Action = [
          "oss:GetObject",
        ]
        Resource = [
          "${local.stt_models_bucket_arn}/models/*",
        ]
      },
      {
        # The bake publishes the image id to the OOS Parameter Store,
        # and that parameter is encrypted with the account's CMK — the
        # same key the deploy role reads (published as the plain OOS
        # parameter `blitzlog/shared/kms-key-id`).
        #
        # Necessary but NOT sufficient: the write is authorized against
        # the KMS SECRET behind the parameter, not against the key. See
        # AllowKMSSecretForOOSPublish below.
        Sid    = "AllowKMSKeyUseForOOSPublish"
        Effect = "Allow"
        Action = [
          "kms:Encrypt",
          "kms:Decrypt",
          "kms:GenerateDataKey",
          "kms:DescribeKey",
        ]
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:key/${alicloud_kms_key.secrets.id}",
        ]
      },
      {
        # An OOS encrypted parameter is a KMS secret named
        # `secret/oos/<parameter path>`, and writing one is a
        # PutSecretValue on THAT secret. With only the key grant above
        # applied, the publish step still failed (run 50069444939,
        # 2026-12-17):
        #
        #   ERROR: SDK.ServerError
        #   ErrorCode: Kms.SecretFailed
        #   Message: Failed to operate kms secret. Code:
        #            Forbidden.NoPermission, msg: This operation for
        #            acs:kms:<region>:<account>:secret/oos/blitzlog/dev/
        #            agent-ami-id-ecs-ubuntu is forbidden by permission
        #            system.
        #
        # `kms:CreateSecret` cannot be name-scoped — the KMS action
        # table puts it on the account's secret container — so this
        # grant lets the bake create secrets in the region. It is
        # needed because OOS creates the secret on a parameter's first
        # write.
        Sid    = "AllowKMSSecretForOOSPublish"
        Effect = "Allow"
        Action = [
          "kms:CreateSecret",
          "kms:PutSecretValue",
          "kms:GetSecretValue",
          "kms:DescribeSecret",
        ]
        Resource = [
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret",
          "acs:kms:${var.alicloud_region}:${data.alicloud_account.current.id}:secret/oos/blitzlog/*",
        ]
      },
      {
        # The build instance needs to attach its own RAM role.
        Sid    = "AllowPassRoleForPackerInstance"
        Effect = "Allow"
        Action = [
          "ram:PassRole",
        ]
        # The wildcard, not a resource-scoped grant.
        #
        # A resource-scoped grant was tried first and the ECS API
        # refused the launch anyway:
        #
        #   ErrorCode: InvalidUser.PassRoleForbidden
        #   Message: The RAM user does not have the privilege to pass a
        #            RAM role.
        #
        # The grant was on the role's own ARN
        # (`acs:ram::<account-id>:role/blitzlog-packer-build-role`) plus
        # the account-less form `acs:ram:::role/<name>` — and the
        # account holds exactly that (verified against the account with
        # `aliyun ram GetPolicy`), so the refusal was not drift. The
        # documented grant for attaching an instance RAM role uses the
        # wildcard:
        #
        #   https://help.aliyun.com/zh/ecs/user-guide/attach-an-instance-ram-role-to-an-ecs-instance
        #
        #   { "Effect": "Allow", "Action": "ram:PassRole", "Resource": "*" }
        #
        # The deploy role's own ram:PassRole grant uses the wildcard for
        # the same reason.
        #
        # Blast radius: the packer role can pass a role that already
        # exists — it holds no ram:CreateRole / ram:AttachPolicy, so it
        # cannot mint one for itself.
        Resource = ["*"]
      },
    ]
  })
}

resource "alicloud_ram_role_policy_attachment" "packer_build" {
  policy_name = alicloud_ram_policy.packer_build.policy_name
  policy_type = "Custom"
  role_name   = alicloud_ram_role.packer_build.role_name
}

output "packer_build_role_arn" {
  description = "ARN of the blitzlog-packer-build-role. Configure the GitHub OIDC trust in the release workflow with this ARN, and set vars.ALICLOUD_ACCOUNT_ID to the account id."
  value       = alicloud_ram_role.packer_build.arn
}
