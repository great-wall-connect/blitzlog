variable "environment" {
  description = "Environment name (e.g. prod, dev). Used to prefix all resource names and the KMS namespace so multiple Blitzlog environments can coexist in the same Alicloud account without collision. AWS analogue: infra/aws/modules/core/variables.tf:environment."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,30}[a-z0-9]$", var.environment))
    error_message = "environment must be lowercase alphanumeric with optional hyphens, 2-32 chars, and cannot start or end with a hyphen."
  }
}

variable "alicloud_region" {
  description = "Alicloud region for all resources. AWS analogue: aws_region."
  type        = string
  default     = "cn-hangzhou"
}

variable "vpc_id" {
  description = "ID of the shared agent VPC, from the bootstrap stack's output ('terraform output vpc_id'). REQUIRED — Alicloud has no default VPC per region. AWS analogue: same name."
  type        = string
}

variable "vswitch_ids" {
  description = "IDs of the agent VSwitches, from the bootstrap stack's output ('terraform output vswitch_ids'). REQUIRED — an ECS launch needs one. AWS analogue: ec2_subnet_id."
  type        = list(string)

  validation {
    condition     = length(var.vswitch_ids) > 0
    error_message = "vswitch_ids must contain at least one VSwitch id. An ECS launch requires a VSwitch, and the on-demand fallback path reads vswitch_ids[0] — an empty list fails the plan with 'Invalid index'. Copy the list from the bootstrap stack: 'terraform output vswitch_ids'."
  }
}

variable "ssh_allowed_cidrs" {
  description = "CIDR blocks allowed SSH access to ECS instances. Empty = no SSH ingress. AWS analogue: same name."
  type        = list(string)
  default     = []
}

variable "github_app_id" {
  description = "GitHub App ID. AWS analogue: same name."
  type        = string
}

variable "github_app_private_key" {
  description = "GitHub App private key (base64 encoded). AWS analogue: same name."
  type        = string
  sensitive   = true
}

variable "github_app_installation_id" {
  description = "GitHub App installation ID. AWS analogue: same name."
  type        = string
}

variable "github_token_lifetime_hours" {
  description = "Requested lifetime in hours for the GitHub App installation token. The actual lifetime is capped to 1 h by GitHub (issue #145). The Alicloud path has NO token-refresh chain equivalent in this PR — the function will hold a 1 h token only. AWS analogue: same name (with the EventBridge Scheduler chain)."
  type        = number
  default     = 8

  validation {
    condition     = var.github_token_lifetime_hours >= 1
    error_message = "github_token_lifetime_hours must be >= 1."
  }
}

variable "github_webhook_secret" {
  description = "GitHub webhook HMAC secret. AWS analogue: same name."
  type        = string
  sensitive   = true
}

variable "alert_email" {
  description = "Email address for Cloud Monitor alarm notifications. Empty = no email subscription. AWS analogue: same name (CloudWatch SNS)."
  type        = string
  default     = ""
}

variable "opencode_model" {
  description = "OpenCode model ID. AWS analogue: same name."
  type        = string
  # Must exist in opencode's model registry (models.dev). A model that
  # has been retired from the registry does NOT fail with a clear
  # message: opencode's HTTP boundary turns the real
  # `ProviderModelNotFoundError` into a generic
  # `UnknownError: Unexpected server error. Check server logs for
  # details.` with a `ref` that means nothing outside opencode's own
  # log — so the run just dies with an opaque 500 and no PR.
  default = "minimax-coding-plan/MiniMax-M3.1-Flash"
}

variable "opencode_agent_max_steps" {
  description = "Maximum agentic iterations per opencode session. AWS analogue: same name."
  type        = number
  default     = 500
}

variable "opencode_api_key_provider" {
  description = "The provider the OpenCode inference credential belongs to (e.g. anthropic). Defaults to the provider prefix of var.opencode_model. Issue #165: a credential is only ever used with a model whose provider matches it, so the org credential's provider has to be declared. Set it explicitly when var.opencode_model names a provider that differs from the one the key actually belongs to (e.g. an internal proxy that fronts the same provider)."
  type        = string
  default     = ""
}

variable "opencode_model_profiles" {
  description = "Alias -> model profile, selectable per task via the 'model:<alias>' issue label (issue #165). The alias is chosen by whoever labels the issue, so only register aliases the operator is happy to expose; 'model:<provider>/<model>' is the raw form and is restricted to var.opencode_allowed_providers. A profile may carry a base_url — that is how an org registers a buyer's self-hosted endpoint WITHOUT the label being able to."
  type = map(object({
    model    = string
    base_url = optional(string)
    provider = optional(string)
  }))
  default = {}
}

variable "opencode_allowed_providers" {
  description = "Providers a raw 'model:<provider>/<model>' label value may name (issue #165). Arbitrary endpoints are never reachable from a label: the run's credential rides along with the model, so a labeler must not be able to point a run at a provider the operator has not approved. An empty list means raw labels are rejected (only operator-registered aliases are selectable)."
  type        = list(string)
  default     = []
}

variable "agent_max_run_seconds" {
  description = <<-EOT
    The hard cap on an agent run, in seconds, enforced by the HOST
    watchdog (infra/alicloud/packer/scripts-ecs-ubuntu/watchdog.sh).

    The default is the value the pre-Docker AWS flow used — a
    `timeout 7200` around the agent command — so a run cannot outlive
    its budget on this path either. The cap lives on the host because
    the container-side idle watchdog is an opencode plugin: when
    opencode is OOM-killed (issue #143) the plugin dies with it and
    nothing is left to stop the run.

    AWS analogue: same name.
  EOT
  type        = number
  default     = 7200
}

variable "agent_idle_seconds" {
  description = <<-EOT
    The cap on agent INACTIVITY, in seconds, enforced by the HOST
    watchdog. A run whose session has produced no activity for this
    long is shut down gracefully (the session is archived, the user is
    notified) and the instance is released.

    Measured from the activity heartbeat the opencode idle-watchdog
    plugin writes, so it also fires when the agent process died
    outright rather than going quiet.

    AWS analogue: same name.
  EOT
  type        = number
  default     = 3600
}

variable "opencode_api_key" {
  description = "OpenCode inference provider API key. AWS analogue: same name."
  type        = string
  sensitive   = true
}

variable "agent_logs_bucket_name" {
  description = "Name of the OSS bucket that stores agent logs and session archives. Must be globally unique across all OSS (same constraint as S3). AWS analogue: same name (S3 bucket)."
  type        = string
  default     = ""
}

variable "stt_api_url" {
  description = "Whisper-compatible STT endpoint URL. AWS analogue: same name."
  type        = string
  default     = "http://127.0.0.1:7878/v1"
}

variable "stt_api_key" {
  description = "API key forwarded by the Telegram bot to the STT provider. AWS analogue: same name."
  type        = string
  sensitive   = true
  default     = "placeholder-not-used-by-localhost-shim"
}

variable "kms_key_id" {
  description = "ID of the customer master key that encrypts the OOS parameters. The key is owned by the bootstrap stack (infra/alicloud/bootstrap) — the CI reads the id from the `blitzlog/shared/kms-key-id` OOS parameter; a local apply copies it from `cd infra/alicloud/bootstrap && terraform output kms_key_id`."
  type        = string
}

variable "stt_model" {
  description = "Whisper model name (e.g. base.en, tiny.en, small.en). AWS analogue: same name."
  type        = string
  default     = "base.en"
}

variable "stt_language" {
  description = "Whisper language hint passed to whisper-cli (empty = auto-detect). AWS analogue: same name."
  type        = string
  default     = "en"
}

variable "stt_models_bucket_name" {
  description = "Name of the OSS bucket hosting whisper.cpp model files. Defaults to blitzlog-<env>-stt-models. Must be globally unique across OSS. AWS analogue: same name."
  type        = string
  default     = ""

  validation {
    condition     = var.stt_models_bucket_name == "" || can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.stt_models_bucket_name))
    error_message = "OSS bucket names must be 3-63 characters, lowercase, and contain only letters, numbers, hyphens, and dots. Cannot start or end with a hyphen or dot."
  }
}

variable "spot_instance_types" {
  description = "ECS preemptible spot instance types to try, in preference order. Aliyun ECS instance type names follow ecs.<family>.<size>. AWS analogue: same name (EC2 instance types). Override in terraform.tfvars for regions without the default inventory. The defaults are ARM64 (ecs.g8y.*) because the baked agent image is ARM64 — an x86 instance type cannot launch an ARM64 image."
  type        = list(string)
  default     = ["ecs.g8y.large", "ecs.g8y.xlarge", "ecs.c8y.large"]

  validation {
    condition     = length(var.spot_instance_types) > 0
    error_message = "spot_instance_types must contain at least one instance type."
  }

  validation {
    condition     = alltrue([for t in var.spot_instance_types : can(regex("^ecs\\.[a-z][0-9][a-z0-9.-]*\\.[a-z0-9]+$", t))])
    error_message = "Each entry in spot_instance_types must be a valid Aliyun ECS instance type name (e.g. ecs.t6-c1m2.large)."
  }
}

variable "lambda_requirements" {
  description = "Filename (relative to lambda/) of the per-cloud pip-compiled requirements file installed into the Function Compute zip. Defaults to requirements-alicloud.txt so the alicloud path ships the alibaba SDKs (oss2, alibabacloud_kms20160120, alibabacloud_ecs20140526) without dragging them into the AWS Lambda zip. AWS analogue: infra/aws/modules/core/variables.tf:lambda_requirements (defaults to requirements-aws.txt there)."
  type        = string
  default     = "requirements-alicloud.txt"

  validation {
    condition     = can(regex("^requirements-[a-z]+\\.txt$", var.lambda_requirements))
    error_message = "lambda_requirements must be a per-cloud requirements file (e.g. requirements-alicloud.txt)."
  }
}
