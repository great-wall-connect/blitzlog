#!/usr/bin/env bash
# scripts/alicloud/bake-ecs-image.sh — bake the Alicloud ECS agent image
# (the AMI the agent instances boot from) and publish its id to the OOS
# Parameter Store.
#
# WHY THIS EXISTS
#
# The bake is a long procedure with three ways to fail expensively, and
# every one of them is invisible by default:
#
#   1. THE GITHUB TOKEN DOES NOT REACH PACKER. The bake pulls the agent
#      image from ghcr.io, and the token that authorises the pull
#      travels to the build instance as a Packer variable. The `.env`
#      file next to the template holds it as `PKR_VAR_github_token` —
#      and a plain assignment in a sourced file stays a SHELL variable
#      and never reaches Packer's own process. The result is a bake
#      that dies twenty minutes in, after the whole host has been
#      provisioned, with "unauthorized" and nothing to explain it.
#
#   2. THE IMAGE TAG DOES NOT EXIST. The bake pulls a tag by name. A
#      tag that was never pushed fails the same way, at the same point,
#      for the same reason.
#
#   3. THE EIP LEAKS. The Packer plugin unassociates the build EIP but
#      never releases it, and a pay-as-you-go EIP bills an hourly
#      public-IP retention fee from the moment it exists. A bake that
#      dies before its release step leaves one billing.
#
# So this script does the whole thing, checks (1) and (2) BEFORE it
# spends anything, and releases the EIP from a TRAP rather than from a
# step you have to remember.
#
# USAGE
#
#   scripts/alicloud/bake-ecs-image.sh [options]
#
#     --preflight-only   check every precondition and change nothing
#     --skip-image       do not rebuild/push the agent image; bake the
#                        AMI from ALICLOUD_BAKE_IMAGE_TAG as it stands
#     --image-only       build and push the agent image, then stop
#                        (the AMI bake is a separate step)
#
# ENVIRONMENT
#
#   ALICLOUD_BAKE_ENVIRONMENT  dev | prod          (default: dev)
#   ALICLOUD_BAKE_IMAGE_TAG    the ghcr tag        (default: local-<sha>)
#   ALICLOUD_BAKE_ZONE_ID      the build zone      (default: cn-hongkong-b)
#   ALICLOUD_BAKE_STT_BUCKET   the STT bucket      (default: gwc-blitzlog-stt-models)
#   ALICLOUD_BAKE_GITHUB_USER  the PAT's owner     (default: daniel-sarosi-gwc)
#
# The GitHub token comes from $PKR_VAR_github_token, or from
# infra/alicloud/packer/.env. It needs the `read:packages` scope.
#
# THE AWS BAKE IS NOT THIS SCRIPT. The AWS AMI bake has its own
# template and its own publisher (SSM, not OOS), and its `.env` names
# the token `GITHUB_TOKEN` rather than `PKR_VAR_github_token` because
# its bake passes the token explicitly with `-var`. The two trees differ
# in more than the cloud provider name.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PACKER_DIR="$REPO_ROOT/infra/alicloud/packer"
TEMPLATE="$PACKER_DIR/agent-ecs-ubuntu.pkr.hcl"
BAKE_EIP="$REPO_ROOT/scripts/alicloud/bake-eip.sh"

ENVIRONMENT="${ALICLOUD_BAKE_ENVIRONMENT:-dev}"
IMAGE_TAG="${ALICLOUD_BAKE_IMAGE_TAG:-local-$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)}"
ZONE_ID="${ALICLOUD_BAKE_ZONE_ID:-cn-hongkong-b}"
STT_BUCKET="${ALICLOUD_BAKE_STT_BUCKET:-gwc-blitzlog-stt-models}"
GITHUB_USER="${ALICLOUD_BAKE_GITHUB_USER:-daniel-sarosi-gwc}"
REGION="${ALICLOUD_REGION:-${ALIBABA_CLOUD_REGION:-cn-hongkong}}"
# Where the GitHub token may live, alongside the template.
ENV_FILE="${ALICLOUD_BAKE_ENV_FILE:-$PACKER_DIR/.env}"

IMAGE_REPO="great-wall-connect/blitzlog-agent"
IMAGE_REF="ghcr.io/${IMAGE_REPO}:${IMAGE_TAG}"

PREFLIGHT_ONLY=0
SKIP_IMAGE=0
IMAGE_ONLY=0

for arg in "$@"; do
    case "$arg" in
        --preflight-only) PREFLIGHT_ONLY=1 ;;
        --skip-image) SKIP_IMAGE=1 ;;
        --image-only) IMAGE_ONLY=1 ;;
        -h | --help)
            sed -n '/^# USAGE/,/^# The GitHub token/p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "bake-ecs-image: unknown argument '$arg'" >&2
            exit 2
            ;;
    esac
done

say() { printf '\n==> %s\n' "$1"; }
warn() { printf 'WARNING: %s\n' "$1" >&2; }
die() {
    printf 'ERROR: %s\n' "$1" >&2
    exit 1
}

# --- The EIP is released on EVERY exit path ------------------------------
#
# The EIP bills an hourly public-IP retention fee from the moment it
# exists, and the Packer plugin unassociates it but never releases it.
# A bake that dies before its release step leaks one — and a leak is
# invisible until the bill arrives.
#
# So the release is a TRAP, not a step: it runs whether the bake
# succeeded, failed, or was interrupted. And it is VERIFIED: the
# release script's exit code is not trusted on its own, because it can
# report success in one case where nothing was released.
#
# `rc=$?` preserves the bake's own exit status, so a failed bake still
# fails — and a SUCCESSFUL bake whose cleanup failed also fails,
# because a leaked EIP is not a success.
EIP_ID=""

cleanup() {
    local rc=$?
    trap - EXIT INT TERM
    if [ -n "$EIP_ID" ]; then
        say "Releasing the bake EIP $EIP_ID"
        if ! "$BAKE_EIP" release --allocation-id "$EIP_ID"; then
            echo "ERROR: the bake EIP $EIP_ID was NOT released." >&2
            rc=1
        fi
        # Do not trust the release's exit code alone — verify.
        if ! "$BAKE_EIP" status --allocation-id "$EIP_ID" >/dev/null 2>&1; then
            echo "ERROR: $EIP_ID still exists and is billing a public-IP" >&2
            echo "ERROR: retention fee. Release it by hand:" >&2
            echo "ERROR:   scripts/alicloud/bake-eip.sh release --allocation-id $EIP_ID" >&2
            rc=1
        fi
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# --- Preflight -----------------------------------------------------------

say "Checking the bake's preconditions"

command -v aliyun >/dev/null 2>&1 ||
    die "the aliyun CLI is not on PATH (it is installed by the bake's host image; on a dev box: brew install aliyun-cli)"
command -v curl >/dev/null 2>&1 || die "curl is not on PATH"
# Packer is only needed for the AMI bake — the image step does not use
# it.
if [ "$IMAGE_ONLY" != "1" ]; then
    command -v packer >/dev/null 2>&1 || die "packer is not on PATH (mise install, or brew install packer)"
fi

# The Alicloud credentials. The CLI authenticates from a CloudSSO
# profile in ~/.aliyun/config.json, and that session's STS token
# lapses every few hours — a bake that dies on an expired token looks
# like a bake that dies on anything else.
if ! aliyun ecs DescribeRegions --RegionId "$REGION" >/dev/null 2>&1; then
    die "the Alicloud credentials are not usable (run 'aliyun configure --profile default' to re-login, then 'source scripts/aliyun-env.sh')"
fi

# The PACKER PLUGIN does not read that profile. It wants the
# credentials in the environment, and it fails its prevalidation with
#
#   (ALICLOUD_ACCESS_KEY and ALICLOUD_SECRET_KEY) or ram_role_name
#   option must be set in template file or environment variables
#
# if they are not there — after the build instance has been created,
# which is a twenty-minute bake that dies at the last step.
#
# `scripts/aliyun-env.sh` exports them from the profile (and warns
# when the session is about to lapse). It has to be SOURCED: a script
# cannot export into its parent shell.
# shellcheck source=/dev/null
source "$REPO_ROOT/scripts/aliyun-env.sh"
# The plugin reads the STS token from SECURITY_TOKEN — not from
# ALICLOUD_SECURITY_TOKEN, which is the name the exporter uses.
export SECURITY_TOKEN="${ALICLOUD_SECURITY_TOKEN:-}"

[ -n "${ALICLOUD_ACCESS_KEY:-}" ] || die "ALICLOUD_ACCESS_KEY is not set — the Packer plugin needs the credentials in the environment (source scripts/aliyun-env.sh)"
[ -n "${ALICLOUD_SECRET_KEY:-}" ] || die "ALICLOUD_SECRET_KEY is not set — the Packer plugin needs the credentials in the environment (source scripts/aliyun-env.sh)"

# The GitHub token. Resolved from the environment or from the `.env`
# beside the template, and then EXPORTED — the export is the whole
# point: Packer reads PKR_VAR_<name> from its own process's
# environment, and a plain assignment in a sourced file never gets
# there.
token_from_env_file() {
    local env_file="$ENV_FILE"
    [ -r "$env_file" ] || return 1
    # Tolerate `export KEY=...`, surrounding quotes and a trailing
    # comment — the file is hand-edited.
    #
    # `\{1,\}` and NOT `\+`: the latter is a GNU sed extension, and the
    # local bake runs on macOS, where BSD sed does not have it. A
    # pattern BSD sed cannot match is a pattern that silently matches
    # NOTHING — which is how the token in this file went unread.
    sed -n 's/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}PKR_VAR_github_token=//p' \
        "$env_file" |
        sed 's/[[:space:]]*#.*$//' |
        tr -d '"'"'" |
        tail -1
}

# Exchange a PAT for a registry bearer token. Empty output means the
# registry refused it.
#
# The token goes through curl's CONFIG (stdin), not its argv: `-u
# user:token` would put the PAT in the process table, where `ps` can
# read it.
ghcr_bearer() {
    printf 'user = "%s:%s"\nurl = "%s"\n' \
        "$GITHUB_USER" "$1" \
        "https://ghcr.io/token?service=ghcr.io&scope=repository:${IMAGE_REPO}:pull" |
        curl -fsS --config - 2>/dev/null |
        python3 -c 'import sys,json; print(json.load(sys.stdin).get("token",""))' 2>/dev/null || true
}

# Each candidate is PROVEN against the registry before it is accepted,
# so a stale PAT falls through to the next source instead of failing
# the bake twenty minutes in. The order mirrors the CI bake's
# (a dedicated PAT first, the workflow's own token as the fallback).
GITHUB_TOKEN=""
GHCR_BEARER=""
TOKEN_SOURCE=""
for source in env-var env-file gh-cli; do
    case "$source" in
        env-var)
            pat="${PKR_VAR_github_token:-}"
            label="\$PKR_VAR_github_token"
            ;;
        env-file)
            pat="$(token_from_env_file || true)"
            label="the PAT in $ENV_FILE"
            ;;
        gh-cli)
            command -v gh >/dev/null 2>&1 || continue
            pat="$(gh auth token 2>/dev/null || true)"
            label="the gh CLI session token"
            ;;
    esac
    [ -n "$pat" ] || continue
    bearer="$(ghcr_bearer "$pat")"
    if [ -n "$bearer" ]; then
        GITHUB_TOKEN="$pat"
        GHCR_BEARER="$bearer"
        TOKEN_SOURCE="$label"
        break
    fi
    warn "the token from $label was rejected by ghcr.io — trying the next source"
done

[ -n "$GITHUB_TOKEN" ] ||
    die "no usable GitHub token — set PKR_VAR_github_token to a PAT with read:packages, or put one in infra/alicloud/packer/.env, or run 'gh auth login'"
export PKR_VAR_github_token="$GITHUB_TOKEN"
say "Using the GitHub token from $TOKEN_SOURCE"

# Does the tag exist? A bake that pulls a tag nobody pushed fails at
# the same point as an auth failure, for the same reason.
tags="$(printf 'url = "%s"\n' "https://ghcr.io/v2/${IMAGE_REPO}/tags/list" |
    curl -fsS -H "Authorization: Bearer $GHCR_BEARER" --config - 2>/dev/null |
    python3 -c 'import sys,json; print("\n".join(json.load(sys.stdin).get("tags") or []))' 2>/dev/null || true)"

if [ -z "$tags" ]; then
    warn "could not list the tags of ${IMAGE_REPO} — continuing, but the image pull may fail"
elif ! printf '%s\n' "$tags" | grep -qx -- "$IMAGE_TAG"; then
    die "the image tag '$IMAGE_TAG' does not exist in ghcr.io/${IMAGE_REPO}. Available: $(printf '%s' "$tags" | tr '\n' ' '). Build it first: mise run alicloud-bake-image"
fi

# The cloud-side prerequisites the bake needs. Each of these is a
# twenty-minute bake that ends where it could have ended in ten
# seconds.
if ! aliyun oos GetParameter --Name "blitzlog/shared/kms-key-id" \
    --region "$REGION" >/dev/null 2>&1; then
    die "the OOS parameter blitzlog/shared/kms-key-id is missing — the bake's post-processor publishes the image id under the account's CMK. Run terraform apply in infra/alicloud/bootstrap"
fi

if ! aliyun ram GetRole --RoleName blitzlog-packer-build-role >/dev/null 2>&1; then
    die "the RAM role blitzlog-packer-build-role is missing — the build instance needs it to fetch the whisper model. Run terraform apply in infra/alicloud/bootstrap"
fi

if ! aliyun oss stat "oss://${STT_BUCKET}/models/ggml-base.en.bin" >/dev/null 2>&1; then
    die "the whisper model is not in oss://${STT_BUCKET}/models/ggml-base.en.bin — the bake downloads it at build time"
fi

# Orphans from an earlier bake. A leaked EIP is invisible until the
# bill arrives, so this is the one chance to notice it.
orphans="$(aliyun vpc DescribeEipAddresses --RegionId "$REGION" --PageSize 50 2>/dev/null |
    python3 -c '
import json
import sys

payload = json.load(sys.stdin)
for eip in (payload.get("EipAddresses") or {}).get("EipAddress") or []:
    name = eip.get("Name") or ""
    if not name.startswith("blitzlog-packer-"):
        continue
    if eip.get("Status") == "InUse":
        continue
    print(eip.get("AllocationId") or "", name, eip.get("Status") or "")
' 2>/dev/null || true)"

if [ -n "$orphans" ]; then
    warn "these bake EIPs are still allocated and are billing a public-IP retention fee:"
    while read -r allocation_id name status; do
        [ -n "$allocation_id" ] || continue
        echo "WARNING:   $allocation_id ($name, $status)" >&2
        echo "WARNING:     scripts/alicloud/bake-eip.sh release --allocation-id $allocation_id" >&2
    done <<<"$orphans"
fi

# The token reached Packer? `packer console` evaluates the template's
# variables without building anything, and prints `<sensitive>` for a
# sensitive variable that IS set — and nothing at all for one that is
# not. That is the difference between the two failure modes this
# script exists to prevent.
if [ "$IMAGE_ONLY" != "1" ] && [ -d "$PACKER_DIR" ]; then
    console_out="$(cd "$PACKER_DIR" && echo 'var.github_token' | packer console agent-ecs-ubuntu.pkr.hcl 2>/dev/null | tr -d '\r')"
    if ! printf '%s' "$console_out" | grep -q 'sensitive'; then
        die "Packer's own environment does not carry the GitHub token — PKR_VAR_github_token is not reaching it (export it in the shell that runs this script)"
    fi
fi

if [ "$PREFLIGHT_ONLY" = "1" ]; then
    say "Preflight passed — nothing was changed"
    exit 0
fi

# --- The image -----------------------------------------------------------

build_and_push_image() {
    command -v docker >/dev/null 2>&1 || die "docker is not on PATH"
    say "Building and pushing the agent image $IMAGE_REF"
    if ! printf '%s' "$GITHUB_TOKEN" |
        docker login ghcr.io -u "$GITHUB_USER" --password-stdin >/dev/null 2>&1; then
        die "docker login to ghcr.io failed with the token from $TOKEN_SOURCE"
    fi
    if ! docker buildx build \
        --push \
        --platform linux/arm64 \
        -t "$IMAGE_REF" \
        "$REPO_ROOT/packages/images/agent"; then
        die "the image push was rejected. It needs a token with the write:packages scope: the gh CLI session token carries read:packages only. Export PKR_VAR_github_token with a PAT that has write:packages, or refresh the gh session with 'gh auth refresh -s write:packages'"
    fi
}

if [ "$IMAGE_ONLY" = "1" ]; then
    build_and_push_image
    say "Pushed $IMAGE_REF"
    exit 0
fi

if [ "$SKIP_IMAGE" != "1" ]; then
    build_and_push_image
else
    say "Skipping the image build — baking $IMAGE_REF as it stands"
fi

# --- The bake ------------------------------------------------------------

say "Resolving the ARM64 Ubuntu source image"
SOURCE_IMAGE="$(aliyun ecs DescribeImages \
    --RegionId "$REGION" \
    --ImageOwnerAlias system \
    --Architecture arm64 \
    --ImageName 'ubuntu_26_04_arm64*' \
    --Status Available |
    python3 -c 'import sys,json; imgs=json.load(sys.stdin)["Images"]["Image"]; print(max((i["ImageId"] for i in imgs), default=""))')"

[ -n "$SOURCE_IMAGE" ] ||
    die "no ARM64 Ubuntu 26.04 image found in $REGION — the agent container image is arm64-only"

say "Allocating the bake EIP"
EIP_ID="$("$BAKE_EIP" allocate --name "blitzlog-packer-local" |
    python3 -c 'import sys,json; print(json.load(sys.stdin)["allocation_id"])')"
[ -n "$EIP_ID" ] || die "the EIP allocation returned no allocation id"

say "Baking the ECS image (environment=$ENVIRONMENT, tag=$IMAGE_TAG)"
cd "$PACKER_DIR"
packer init agent-ecs-ubuntu.pkr.hcl >/dev/null
packer build -force \
    -var "environment=${ENVIRONMENT}" \
    -var "stt_models_bucket=${STT_BUCKET}" \
    -var "agent_image_tag=${IMAGE_TAG}" \
    -var "alicloud_region=${REGION}" \
    -var "zone_id=${ZONE_ID}" \
    -var "source_image_id=${SOURCE_IMAGE}" \
    -var "eip_id=${EIP_ID}" \
    agent-ecs-ubuntu.pkr.hcl

# The EIP is released by the EXIT trap, on every path out of this
# script — including the one where packer just failed.

say "Published image id"
# GetSecretParameter, not GetParameter: the image id is published as
# an ENCRYPTED parameter (the account's CMK), and GetParameter only
# sees the plain kind — it answers "does not exist" for a Secret.
aliyun oos GetSecretParameter \
    --Name "blitzlog/${ENVIRONMENT}/agent-ami-id-ecs-ubuntu" \
    --WithDecryption true \
    --region "$REGION" 2>/dev/null |
    python3 -c 'import sys,json; print("  " + (json.load(sys.stdin).get("Parameter", {}).get("Value") or "(none)"))' ||
    echo "  (could not read the parameter back)"

cat <<EOF

Done. The Function Compute function reads
  blitzlog/${ENVIRONMENT}/agent-ami-id-ecs-ubuntu
at launch time, so the next agent run boots from this image.
EOF
