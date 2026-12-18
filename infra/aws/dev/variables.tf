variable "aws_region" {
  description = "AWS region for all resources"
  type        = string
  default     = "ap-east-1"
}

variable "vpc_id" {
  description = "VPC ID for EC2 instances and security group. Reuse the prod VPC or pick a separate one — same VPC is fine for dev since security groups are env-scoped."
  type        = string
  default     = ""
}

variable "ec2_subnet_id" {
  description = "Subnet ID for EC2 spot instances."
  type        = string
  default     = ""
}

variable "ssh_allowed_cidrs" {
  description = "CIDR blocks allowed SSH access to dev EC2 instances. Empty = no SSH ingress."
  type        = list(string)
  default     = []
}

variable "github_app_id" {
  description = "GitHub App ID (use a dedicated 'Blitzlog Dev' App — distinct from prod)"
  type        = string
}

variable "github_app_private_key" {
  description = "GitHub App private key (base64 encoded)"
  type        = string
  sensitive   = true
}

variable "github_app_installation_id" {
  description = "GitHub App installation ID (install on a throwaway sandbox repo only)"
  type        = string
}

variable "github_webhook_secret" {
  description = "GitHub webhook HMAC secret"
  type        = string
  sensitive   = true
}

variable "alert_email" {
  description = "Email address for CloudWatch alarm notifications. Empty = no email subscription."
  type        = string
  default     = ""
}

variable "opencode_model" {
  description = "OpenCode model ID for dev agents. Often set to the same provider/model as prod."
  type        = string
  default     = "minimax-coding-plan/MiniMax-M3.1-Flash"
}

variable "opencode_api_key_provider" {
  description = "The provider the OpenCode inference credential belongs to (e.g. anthropic). Defaults to the provider prefix of opencode_model. Issue #165: a credential is only ever used with a model whose provider matches it."
  type        = string
  default     = ""
}

variable "opencode_model_profiles" {
  description = "Alias -> model profile, selectable per task via the 'model:<alias>' issue label (issue #165). Only register aliases you are happy to expose to anyone who can label an issue."
  type = map(object({
    model    = string
    base_url = optional(string)
    provider = optional(string)
  }))
  default = {}
}

variable "opencode_allowed_providers" {
  description = "Providers a raw 'model:<provider>/<model>' label value may name (issue #165). Empty means raw labels are rejected and only operator-registered aliases are selectable."
  type        = list(string)
  default     = []
}

variable "opencode_agent_max_steps" {
  description = "Max agentic iterations per opencode session for dev agents. Same semantics as the module-level variable — when hit, opencode forces summarization."
  type        = number
  default     = 500
}

variable "opencode_api_key" {
  description = "API key for the OpenCode inference provider used by dev agents. Use a separate API key if your provider supports multiple keys."
  type        = string
  sensitive   = true
}

variable "agent_logs_bucket_name" {
  description = "Name of the S3 bucket that stores dev agent logs. Reuse the prod agent-logs bucket — dev keys land under the <env>/<repo>/... prefix."
  type        = string
  default     = ""
}

variable "stt_api_url" {
  description = "Whisper-compatible STT endpoint URL."
  type        = string
  default     = "http://127.0.0.1:7878/v1"
}

variable "stt_api_key" {
  description = "API key forwarded by the Telegram bot to the STT provider."
  type        = string
  sensitive   = true
  default     = "placeholder-not-used-by-localhost-shim"
}

variable "stt_model" {
  description = "Whisper model name. Model file must be uploaded to blitzlog-dev-stt-models under models/<name>.bin."
  type        = string
  default     = "base.en"
}

variable "stt_language" {
  description = "Whisper language hint passed to whisper-cli (empty = auto-detect)."
  type        = string
  default     = "en"
}

variable "upload_stt_model" {
  description = "If true, terraform apply downloads the whisper model and uploads it to s3://blitzlog-dev-stt-models/."
  type        = bool
  default     = false
}

variable "stt_model_source_url" {
  description = "HTTPS base URL for whisper model files."
  type        = string
  default     = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main"
}

variable "stt_models_bucket_name" {
  description = "Name of the S3 bucket hosting whisper.cpp model files. Defaults to blitzlog-dev-stt-models. Must be globally unique across AWS."
  type        = string
  default     = ""
}

variable "aws_profile" {
  description = "AWS profile name to use when the local-exec provisioner uploads the whisper model. Empty (default) inherits AWS_PROFILE from the parent terraform process."
  type        = string
  default     = ""
}

variable "spot_instance_types" {
  description = "EC2 spot instance types the dev Lambda will try, in preference order. Forwarded to the Lambda as the SPOT_INSTANCE_TYPES_JSON env var so operators can switch families per region without rebuilding the Lambda zip. Override in terraform.tfvars for regions without Arm (t4g.*) spot inventory; defaults match the core module."
  type        = list(string)
  default     = ["t4g.medium", "t4g.large", "t4g.xlarge"]
}

# ---------------------------------------------------------------------------
# Scrummaster (epic #134). The scrummaster is env-independent and carries
# no environment infix, so only ONE env may enable it — dev is the one.
# See infra/aws/modules/core/scrummaster.tf.
# ---------------------------------------------------------------------------

variable "enable_scrummaster" {
  description = "Create the long-lived Scrummaster advisor host in dev. Env-scoped like the rest of the core module, so dev and prod each get their own host, IAM objects and AMI. Requires a Packer bake to have published /blitzlog/dev/agent-ami-id-zeroclaw-docker-ubuntu first (infra/aws/packer/scrummaster-zeroclaw-docker-ubuntu.pkr.hcl; the release workflow does this in a gated-off job until the per-cloud structure is on main)."
  type        = bool
  default     = false
}

variable "zeroclaw_image_tag" {
  description = "Upstream ghcr.io/zeroclaw-labs/zeroclaw tag the scrummaster AMI must have been baked with."
  type        = string
  default     = "default-features-v0.8.6"
}

variable "ssh_key_name" {
  description = "Name of an existing EC2 key pair for `ssh ubuntu@<eip>` on the dev scrummaster. Empty launches without a key pair."
  type        = string
  default     = ""
}

variable "enable_scrummaster_eip" {
  description = "Allocate and attach an Elastic IP to the dev scrummaster instance. Default false keeps the host without a public IP unless explicitly opted in."
  type        = bool
  default     = false
}
