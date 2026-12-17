# Function Compute log delivery.
#
# FC 3.0 delivers a function's request / instance / function logs to a
# Logstore in an SLS project. The handler this module creates had no
# `log_config` at all, so `GetFunction` answered with an empty
# project/logstore and every invocation was invisible: the only
# evidence of a run was whatever the ECS instance uploaded to OSS,
# which says nothing about the webhook path itself — a 422 from the
# binding rule, a 503 from an empty bot pool, a signature failure all
# leave no trace anywhere.
#
# The project name carries the account id: SLS project names are
# unique per region ACROSS accounts, so a bare `blitzlog-dev-fc` would
# be a coin flip against every other blitzlog install.

resource "alicloud_log_project" "fc" {
  name        = "blitzlog-${data.alicloud_account.current.id}-${var.environment}-fc"
  description = "Function Compute logs for blitzlog (env: ${var.environment})"
}

resource "alicloud_log_store" "fc" {
  project = alicloud_log_project.fc.name
  name    = "blitzlog-${var.environment}-function"

  # 30 days is enough to debug a run that failed days ago without
  # paying to keep every invocation forever; a blitzlog webhook
  # invocation is a few KB.
  retention_period      = 30
  shard_count           = 2
  auto_split            = true
  max_split_shard_count = 16
}
