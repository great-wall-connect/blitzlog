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
# Token refresh chain (issue #145) is intentionally NOT modelled here:
# Aliyun has no EventBridge Scheduler equivalent in this PR, so
# `BLITZLOG_PROVIDER=alicloud` will hold a 1 h token only (the GitHub
# hard cap). Follow-up issue for the Aliyun scheduler equivalent.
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
      PYTHON_BIN=""
      if [ -d "$HOME/.local/share/mise/installs/python" ]; then
        PYTHON_BIN="$(ls -d "$HOME/.local/share/mise/installs/python"/3.12.*/bin/python3 2>/dev/null | sort -V | tail -1)"
      fi
      if [ -z "$PYTHON_BIN" ]; then
        PYTHON_BIN="$(command -v python3.12 || true)"
      fi
      if [ -z "$PYTHON_BIN" ] || [ ! -x "$PYTHON_BIN" ]; then
        echo "FATAL: Python 3.12 not found. Install via 'apt install python3.12' or 'mise install'." >&2
        exit 1
      fi
      rm -rf ${path.module}/build ${path.module}/.build-venv
      mkdir -p ${path.module}/build
      # Copy the whole lambda/ source dir as a package; the FC runtime
      # imports the handler as `lambda.handler.lambda_handler` (same
      # entrypoint as AWS Lambda).
      cp -r ${path.module}/../../../../lambda ${path.module}/build/
      # The bootstrap heredoc reads packages/whisper-stt-shim/server.py
      # via `lambda/_env.py::_load_shim_source()` which looks for the file
      # at `lambda/packages/whisper-stt-shim/server.py` inside the zip.
      mkdir -p ${path.module}/build/lambda/packages/whisper-stt-shim
      cp ${path.module}/../../../../packages/whisper-stt-shim/server.py \
         ${path.module}/build/lambda/packages/whisper-stt-shim/
      # THE WHEELS MUST MATCH THE RUNTIME, NOT THE HOST. The function
      # runs on linux/x86_64 (the Lambda default architecture), and
      # `pip install` picks the wheel for the PLATFORM IT RUNS ON — so a
      # bundle built on a macOS laptop carries macOS wheels, and the
      # Linux runtime then dies at import with
      #
      #   ImportError: /code/cryptography/hazmat/bindings/_rust.abi3.so:
      #   invalid ELF header
      #
      # (the wheel is a Mach-O dylib). The requirement file's hash list
      # covers every platform's wheel, so the install SUCCEEDS and the
      # breakage only shows up as a function that 502s on every request.
      #
      # On Linux — every CI deploy — the host IS the target platform and
      # the plain install below is right. Anywhere else the wheels are
      # built in a container, so they are Linux ones whatever the host is.
      if [ "$(uname -s)" != "Linux" ]; then
        echo "Building the bundle's wheels for linux/amd64 in a container (host: $(uname -s)/$(uname -m))"
        command -v docker >/dev/null 2>&1 || {
          echo "FATAL: docker is required to build the bundle on a non-Linux host — the function runs on linux/x86_64, and a host-native build would package macOS wheels. Install Docker, or apply from a Linux machine / from CI." >&2
          exit 1
        }
        # `--user` keeps the output owned by the operator: the next apply
        # has to be able to delete it.
        docker run --rm \
          --platform linux/amd64 \
          --user "$(id -u):$(id -g)" \
          -e HOME=/tmp \
          -v ${path.module}/../../../../lambda:/src:ro \
          -v ${path.module}/build:/out \
          python:3.12-slim \
          pip install --no-cache-dir -r /src/${var.lambda_requirements} -t /out
        rm -rf ${path.module}/.build-venv
      else
        # Python-resolution ladder: the project pins python = "3.12" in
        # mise.toml, so the canonical interpreter is whatever mise
        # installed at ~/.local/share/mise/installs/python/3.12.*. Prefer
        # it over `command -v python3.12` because PATH is fragile — a bare
        # `uv python install 3.12` (which produces a python without
        # `ensurepip._bundled` AND whose venvs resolve their stdlib to
        # `/install`) will shadow the mise interpreter and break the
        # `python -m venv`. Order:
        #   1. mise-managed python 3.12 (project canonical pin).
        #   2. system python3.12 (apt install python3.12 — last resort).
        #   3. fail loudly.
        PYTHON_BIN=""
        if [ -d "$HOME/.local/share/mise/installs/python" ]; then
          PYTHON_BIN="$(ls -d "$HOME/.local/share/mise/installs/python"/3.12.*/bin/python3 2>/dev/null | sort -V | tail -1)"
        fi
        if [ -z "$PYTHON_BIN" ]; then
          PYTHON_BIN="$(command -v python3.12 || true)"
        fi
        if [ -z "$PYTHON_BIN" ] || [ ! -x "$PYTHON_BIN" ]; then
          echo "FATAL: Python 3.12 not found. Install via 'mise install' or 'apt install python3.12'." >&2
          exit 1
        fi
        # `--without-pip` skips ensurepip (which fails on bare pythons
        # that don't ship the bundled wheel), then get-pip.py bootstraps pip
        # from PyPI regardless of the interpreter's ensurepip state.
        "$PYTHON_BIN" -m venv --without-pip ${path.module}/.build-venv
        curl -sS https://bootstrap.pypa.io/get-pip.py | ${path.module}/.build-venv/bin/python3
        ${path.module}/.build-venv/bin/pip install --no-cache-dir -r ${path.module}/../../../../lambda/${var.lambda_requirements} -t ${path.module}/build/
        rm -rf ${path.module}/.build-venv
      fi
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
    # documented; the Alicloud path has no token-refresh chain in
    # this PR.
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
