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
  project_name = "blitzlog-${data.alicloud_account.current.id}-${var.environment}-fc"
  description  = "Function Compute logs for blitzlog (env: ${var.environment})"
}

# SLS makes a freshly created project visible to the logstore APIs a
# moment after CreateProject returns, and the provider reads the new
# store's shards immediately after creating it. Without the pause the
# first apply fails with `ProjectNotExist` on a project that is right
# there — and because the store itself did get created, the re-apply
# then trips over `LogStoreAlreadyExist`.
resource "time_sleep" "fc_project" {
  create_duration = "15s"

  triggers = {
    project = alicloud_log_project.fc.id
  }
}

resource "alicloud_log_store" "fc" {
  project       = alicloud_log_project.fc.project_name
  logstore_name = "blitzlog-${var.environment}-function"

  # 30 days is enough to debug a run that failed days ago without
  # paying to keep every invocation forever; a blitzlog webhook
  # invocation is a few KB.
  retention_period      = 30
  shard_count           = 2
  auto_split            = true
  max_split_shard_count = 16

  depends_on = [time_sleep.fc_project]
}

# Without an index the logstore accepts writes and answers every query
# with `IndexConfigNotExist` — FC's console creates one when it
# configures logging, a Terraform-created logstore does not. A
# full-text index is enough: the only query anyone runs here is "which
# model did this invocation resolve to".
resource "alicloud_sls_index" "fc" {
  project_name  = alicloud_log_project.fc.project_name
  logstore_name = alicloud_log_store.fc.logstore_name

  line {
    case_sensitive = false
    chn            = false
    token = [
      "\n", "\t", ",", ";", "(", ")", "{", "}", "[", "]", "<", ">",
      "=", "'", "\"", "/", "\\", ":", "?", "!", " ", "@", "#", "$",
      "%", "^", "&", "*", "+", "-", "_", ".", "|", "`", "~",
    ]
  }
}
