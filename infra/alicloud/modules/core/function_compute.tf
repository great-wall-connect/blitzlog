# Analogue of infra/aws/modules/core/lambda.tf.
#
# Aliyun Function Compute v3 (`alicloud_fcv3_function`) is the AWS
# Lambda analogue and replaces the deprecated v1 `alicloud_fc_service`
# + `alicloud_fc_function` pair (deprecated in provider v1.272.0).
# The v3 API is flat: there is no separate "service" resource; the
# `function_name` is a top-level string. The runtime id for Python
# 3.12 is identical (`python3.12`).
#
# The `null_resource.lambda_build` provisioner is byte-identical to
# the AWS one (same Python 3.12 venv, same `lambda/` package layout)
# because the source tree is provider-agnostic. The only TF-side
# difference between AWS and Alicloud is the requirements-file name
# (`var.lambda_requirements`, defaulting to `requirements-alicloud.txt`
# here vs. `requirements-aws.txt` on the AWS side — see #155's commit
# `chore(lambda): slim AWS Lambda bundle by per-cloud requirements
# split`).
#
# Token refresh (issue #145 on AWS, #201 on Alicloud). The AWS path
# re-mints the GitHub App installation token through a per-run chain
# of one-time EventBridge Scheduler events; the Alicloud path has no
# equivalent primitive the function can create at runtime, so it uses
# a Function Compute TIMER TRIGGER (see the `alicloud_fcv3_trigger`
# resource below): the timer fires the function every 5 min and the
# sweep in `lambda/refresh_sweep.py` re-mints the installation token
# for every live run, overwriting it in the OOS Parameter Store.
# The watchdog's poll loop then picks the new value up and rewrites
# the credential files it bind-mounts into the container.
#
# GitHub caps installation tokens at 1 h whatever the API is asked
# for, and the host budgets (2 h run-length cap, 1 h idle cap) are
# longer than that — so without a refresh, a long run loses GitHub
# access at the worst possible moment.
#
# Code-delivery shape (unique to fcv3 vs the AWS Lambda analogue):
# alicloud_fcv3_function does NOT accept a `filename` like
# aws_lambda_function does — it wants either a base64-encoded
# `code.zip_file` (whose ~50 MB would land in state on every apply)
# or an OSS object reference (`code.oss_bucket_name` +
# `code.oss_object_name`). We use the OSS path: a corresponding
# `alicloud_oss_bucket_object.fc_code` below uploads the zip built
# by `null_resource.lambda_build` and `data.archive_file.function_zip`
# into the shared agent-logs bucket under
# `${local.fc_code_object_key}` (defined in locals.tf:42). The FC
# execution role has an `oss:GetObject` grant scoped to that
# exact key — see ram.tf.

data "archive_file" "function_zip" {
  type       = "zip"
  source_dir = "${path.module}/build"
  # Named like the AWS side's archive (`lambda_function.zip`) so the
  # one .gitignore rule covers both per-cloud build artifacts.
  output_path = "${path.module}/lambda_function.zip"

  depends_on = [null_resource.lambda_build]
}

resource "null_resource" "lambda_build" {
  triggers = {
    # The build RECIPE is part of the resource's identity. Changing
    # how the bundle is built — a new Python version, a different
    # target platform, a different dependency set — must rebuild it:
    # otherwise the next apply keeps shipping the bundle the OLD
    # recipe produced, and a fix to the recipe lands in the source
    # without ever reaching the function.
    build_recipe = filemd5("${path.module}/function_compute.tf")
    # Package entrypoint + modules
    handler_py        = filemd5("${path.module}/../../../../lambda/handler.py")
    init_py           = filemd5("${path.module}/../../../../lambda/__init__.py")
    version_py        = filemd5("${path.module}/../../../../lambda/version.py")
    lambda_version_py = filemd5("${path.module}/../../../../lambda/_version.py")
    env_py            = filemd5("${path.module}/../../../../lambda/_env.py")
    auth_py           = filemd5("${path.module}/../../../../lambda/auth.py")
    bot_pool_py       = filemd5("${path.module}/../../../../lambda/bot_pool.py")
    llm_guard_py      = filemd5("${path.module}/../../../../lambda/llm_guard.py")
    ec2_py            = filemd5("${path.module}/../../../../lambda/ec2.py")
    # Issue #201: the Alicloud token-refresh sweep. It has to be a
    # trigger of its own — a change to it that never reaches the
    # function is a refresh chain that silently stops rotating.
    refresh_sweep_py = filemd5("${path.module}/../../../../lambda/refresh_sweep.py")

    # scripts/ subpackage
    scripts_common_py     = filemd5("${path.module}/../../../../lambda/scripts/alicloud/_common.py")
    scripts_autonomous_py = filemd5("${path.module}/../../../../lambda/scripts/alicloud/autonomous.py")
    scripts_assisted_py   = filemd5("${path.module}/../../../../lambda/scripts/alicloud/assisted.py")

    # provider/ subpackage — see #83
    provider_init_py     = filemd5("${path.module}/../../../../lambda/provider/__init__.py")
    provider_base_py     = filemd5("${path.module}/../../../../lambda/provider/base.py")
    provider_aws_py      = filemd5("${path.module}/../../../../lambda/provider/aws.py")
    provider_alicloud_py = filemd5("${path.module}/../../../../lambda/provider/alicloud.py")

    # Per-cloud runtime deps. `var.lambda_requirements` defaults to
    # `requirements-alicloud.txt` so the alibaba SDKs (oss2,
    # alibabacloud_kms20160120, alibabacloud_ecs20140526) ship in
    # this zip without contaminating the AWS Lambda bundle (see
    # infra/aws/modules/core/variables.tf:lambda_requirements).
    requirements = filemd5("${path.module}/../../../../lambda/${var.lambda_requirements}")

    # The whisper shim is copied INTO the bundle by the local-exec
    # below (`lambda/_env.py::_load_shim_source()` reads it out of
    # the zip), so it has to be a trigger: without it a change to
    # the shim would not rebuild the bundle and would never ship.
    whisper_shim_py = filemd5("${path.module}/../../../../packages/whisper-stt-shim/server.py")
  }

  provisioner "local-exec" {
    command = <<-EOT
      set -e
      # The function runtime is python3.12 (see `runtime = "python3.12"` below).
      # The build MUST use the same version — otherwise C extensions
      # (e.g., cryptography's `_cffi_backend.cpython-312-*.so`) link against
      # the wrong Python ABI and fail to import at function runtime.
      #
      # THE WHEELS MUST MATCH THE RUNTIME, NOT THE HOST — and for the
      # Function Compute runtime that means the GLIBC FLOOR, not just the
      # architecture. `pip install` resolves the newest wheel the BUILD
      # HOST accepts: on a modern Linux host that is cryptography's
      # manylinux_2_34 wheel, whose `_rust.abi3.so` needs GLIBC_2.34.
      # The FC runtime's glibc is older, and the import dies with
      #
      #   ImportError: /code/cryptography/hazmat/bindings/_rust.abi3.so:
      #   version `GLIBC_2.34' not found
      #
      # The requirement file's hash list covers every platform's wheel, so
      # the install SUCCEEDS and the breakage only shows up as a function
      # that 502s on every request. A macOS build host is the same failure
      # one step earlier ("invalid ELF header" — the wheel is a Mach-O
      # dylib).
      #
      # So the bundle is always built in a container whose glibc matches
      # the runtime: `python:3.12-bullseye` is Debian 11 / glibc 2.31, and
      # pip there resolves the manylinux_2_28 wheels — the newest ones the
      # FC runtime can load. The image is deliberately NOT
      # `python:3.12-slim` (Debian 12 / glibc 2.36), which would resolve
      # the manylinux_2_34 wheel and reintroduce the failure above.
      #
      # Building in a container also makes the bundle independent of the
      # build host: a macOS laptop and a CI runner produce the same wheels.
      #
      # Docker only accepts absolute bind-mount sources, and the local-exec
      # runs in the root module's directory (where `path.module` is
      # relative), so the paths are resolved to absolute ones first.
      MODULE_ABS="$(cd "${path.module}" && pwd)"
      REPO_ABS="$(cd "$${MODULE_ABS}/../../../../" && pwd)"
      BUILD_ABS="$${MODULE_ABS}/build"
      rm -rf "$${BUILD_ABS}"
      mkdir -p "$${BUILD_ABS}"
      # Copy the whole lambda/ source dir as a package; the FC runtime
      # imports the handler as `lambda.handler.lambda_handler` (same
      # entrypoint as AWS Lambda).
      cp -r "$${REPO_ABS}/lambda" "$${BUILD_ABS}/"
      # The bootstrap heredoc reads packages/whisper-stt-shim/server.py
      # via `lambda/_env.py::_load_shim_source()` which looks for the file
      # at `lambda/packages/whisper-stt-shim/server.py` inside the zip.
      mkdir -p "$${BUILD_ABS}/lambda/packages/whisper-stt-shim"
      cp "$${REPO_ABS}/packages/whisper-stt-shim/server.py" \
         "$${BUILD_ABS}/lambda/packages/whisper-stt-shim/"
      command -v docker >/dev/null 2>&1 || {
        echo "FATAL: docker is required to build the Alicloud bundle — the wheels have to be resolved against the Function Compute runtime's glibc, not the build host's. Install Docker, or apply from CI." >&2
        exit 1
      }
      # `--user` keeps the output owned by the operator: the next apply
      # has to be able to delete it.
      docker run --rm \
        --platform linux/amd64 \
        --user "$(id -u):$(id -g)" \
        -e HOME=/tmp \
        -v "$${REPO_ABS}/lambda:/src:ro" \
        -v "$${BUILD_ABS}:/out" \
        python:3.12-bullseye \
        pip install --no-cache-dir -r /src/${var.lambda_requirements} -t /out
    EOT
  }
}

# Upload the function zip to OSS so alicloud_fcv3_function can pull
# it from `code{oss_bucket_name,oss_object_name}` below. The bucket
# is shared across envs (the bootstrap stack creates it once) so the
# key is env-namespaced — `local.fc_code_object_key` =
# `fc-code/<env>/function.zip` — and the FC execution role's
# oss:GetObject grant in ram.tf is scoped to that exact key.
resource "alicloud_oss_bucket_object" "fc_code" {
  bucket      = local.agent_logs_bucket_name_resolved
  key         = local.fc_code_object_key
  source      = data.archive_file.function_zip.output_path
  content_md5 = data.archive_file.function_zip.output_md5
  # Default AES256 is fine; no KMS needed because the zip is a
  # derivative build artifact (no embedded GitHub / OpenCode / STT
  # secrets — those flow through KMS Secrets at function cold start).
  acl = "private"
}

# Function Compute v3 function. v3 is the modern API
# (`fc:2023-03-30`); the v1 fc_service + fc_function pair is
# deprecated in provider v1.272.0. v3 functions are flat: there is
# no separate `alicloud_fcv3_service` resource, the `function_name`
# is a top-level argument, and the role is attached to the function
# rather than to a wrapping service.
#
# `internet_access = true` mirrors the v1 posture (FC functions
# reach the public internet for OSS, KMS, ECS, and the GitHub /
# OpenCode APIs). The ECS instance-side networking is owned by
# ecs.tf.
resource "alicloud_fcv3_function" "handler" {
  function_name   = local.fc_function_name
  description     = "Blitzlog webhook handler (env: ${var.environment})"
  runtime         = "python3.12"
  handler         = "lambda.handler.lambda_handler"
  memory_size     = 512
  timeout         = 180
  internet_access = true
  role            = alicloud_ram_role.lambda_role.arn

  # Code comes from OSS (uploaded by alicloud_oss_bucket_object.fc_code
  # above). The explicit object reference avoids the ~50 MB base64
  # blob that `code.zip_file = file(...)` would put into plan state.
  code {
    oss_bucket_name = local.agent_logs_bucket_name_resolved
    oss_object_name = local.fc_code_object_key
  }

  # Deliver the function's own logs to the logstore in logs.tf.
  # Without this block `logConfig` comes back empty and an invocation
  # leaves no trace outside the instance's OSS upload — which is what
  # made the first #204 run impossible to read from the function side.
  log_config {
    project                 = alicloud_log_project.fc.project_name
    logstore                = alicloud_log_store.fc.logstore_name
    enable_request_metrics  = true
    enable_instance_metrics = true
    log_begin_rule          = "DefaultRegex"
  }

  environment_variables = {
    BLITZLOG_ENV = var.environment
    # Cloud-provider key. Aliyun FC dispatches via
    # lambda/provider/__init__.py. The factory reads this on cold
    # start and picks AlicloudCompute / AlicloudSecretStore /
    # AlicloudObjectStore. The OSS2 / KMS / ECS SDKs are bundled
    # in the zip from lambda/requirements-alicloud.txt
    # (alibabacloud_*).
    BLITZLOG_PROVIDER = "alicloud"
    # The shared agent VPC + VSwitches (created by the bootstrap stack).
    VPC_ID      = var.vpc_id
    VSWITCH_IDS = join(",", var.vswitch_ids)
    # The on-demand fallback path reads this when every spot candidate
    # fails; without it the fallback passes an empty `v_switch_id` to
    # RunInstances.
    ALIYUN_DEFAULT_VSWITCH_ID = var.vswitch_ids[0]
    ECS_SECURITY_GROUP_ID     = alicloud_security_group.agent_sg.id
    # Aliyun has no instance-profile concept; the RAM role name is
    # passed directly to RunInstances via the `RamRoleName` parameter.
    RAM_INSTANCE_PROFILE_NAME = alicloud_ram_role.ecs_agent_role.role_name
    OPENCODE_MODEL            = var.opencode_model
    OPENCODE_AGENT_MAX_STEPS  = tostring(var.opencode_agent_max_steps)
    # Issue #165 / #204: the org credential's declared provider. Empty
    # falls back to the provider prefix of OPENCODE_MODEL.
    OPENCODE_API_KEY_PROVIDER = var.opencode_api_key_provider
    # Issue #165 / #204: the per-task aliases and the approved-provider
    # list for raw labels. JSON-encoded so one env var carries the map
    # (the SPOT_INSTANCE_TYPES_JSON precedent).
    OPENCODE_MODEL_PROFILES    = jsonencode(var.opencode_model_profiles)
    OPENCODE_ALLOWED_PROVIDERS = jsonencode(var.opencode_allowed_providers)
    # The host-side deadlines. The watchdog enforces them on the
    # instance, so they survive an opencode process that died (issue
    # #143). The run-length default is the value the pre-Docker AWS
    # flow used (a `timeout 7200` around the agent command).
    BLITZLOG_MAX_RUN_SECONDS = tostring(var.agent_max_run_seconds)
    BLITZLOG_IDLE_SECONDS    = tostring(var.agent_idle_seconds)
    OSS_LOGS_BUCKET          = local.agent_logs_bucket_name_resolved
    # JSON-encoded so a single env var can carry the ordered list; the
    # function parses it once at cold start (see lambda/ec2.py).
    SPOT_INSTANCE_TYPES_JSON = jsonencode(var.spot_instance_types)
    # Requested GitHub App installation-token lifetime in hours. The
    # function reads this on every invocation and includes the
    # matching `expires_at` when POSTing to
    # /app/installations/<id>/access_tokens, so `git` and `gh` stay
    # authed for the full agent run. The 1 h cap (issue #145) is
    # documented and is a FICTION on both clouds — GitHub clamps the
    # requested lifetime — which is why the Alicloud path carries a
    # refresh sweep (issue #201) that re-mints the token before it
    # expires.
    GITHUB_TOKEN_LIFETIME_HOURS = tostring(var.github_token_lifetime_hours)
    # The region every Alicloud SDK client needs. `lambda/_env.py`'s
    # `_aliyun_region()` reads ALIYUN_REGION (the provider's client
    # shims derive their endpoints from it), and the Alibaba SDKs
    # themselves read ALIBABA_CLOUD_REGION. Without it the first
    # store read dies with "RegionId is empty, please set a valid
    # RegionId" — the Function Compute runtime does not export a
    # region the way the Lambda runtime exports AWS_REGION.
    ALIYUN_REGION        = var.alicloud_region
    ALIBABA_CLOUD_REGION = var.alicloud_region
    # The CMK that encrypts the OOS parameters. The function creates
    # one parameter itself — the per-issue ephemeral GitHub token —
    # so it needs the key id at runtime (lambda/_env.py's
    # `_aliyun_kms_key_id()`).
    ALIYUN_KMS_KEY_ID = var.kms_key_id
  }

  depends_on = [
    alicloud_ram_role_policy_attachment.lambda_policy,
    alicloud_oss_bucket_object.fc_code,
    null_resource.lambda_build,
  ]
}

# Issue #201: the token-refresh timer trigger.
#
# The AWS side re-mints the GitHub App installation token through a
# per-run chain of one-time EventBridge Scheduler events
# (`lambda/handler.py::schedule_next_refresh`). Aliyun has no
# equivalent primitive that the function can create at runtime, so the
# Alicloud path uses a Function Compute timer trigger: it wakes the
# function every 5 min, and the sweep in `lambda/refresh_sweep.py`
# re-mints the installation token for every live run and overwrites
# it in the OOS Parameter Store. The watchdog's poll loop re-reads
# that parameter every 5 min and rewrites the credential files it
# bind-mounts into the container, so the agent's `git push` keeps
# working long after the launch-time token would have expired.
#
# 5 min is the same cadence the host-side poll loop uses, so a token
# the sweep publishes reaches the agent's credential files within
# 5 min — and the sweep itself mints a token with 30 min of headroom
# left (see `lambda/refresh_sweep.py::REFRESH_HEADROOM_SECONDS`),
# which is what lets the poll loop hold a replacement back until
# GitHub has finished granting it access to the repository.
resource "alicloud_fcv3_trigger" "token_refresh" {
  trigger_name  = "blitzlog_${var.environment}_token_refresh"
  trigger_type  = "timer"
  function_name = alicloud_fcv3_function.handler.function_name
  qualifier     = "LATEST"
  description   = "Re-mints the GitHub App installation token for every live run (env: ${var.environment})"
  trigger_config = jsonencode({
    cronExpression = "@every 5m"
    # The payload is documentation for the reader of the FC log: the
    # sweep recognises a timer event by its shape, so it does not
    # depend on the payload being delivered.
    payload = "{\"action\": \"refresh-sweep\"}"
    enable  = true
  })
}
