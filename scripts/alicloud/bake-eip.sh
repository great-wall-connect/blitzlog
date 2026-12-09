#!/bin/bash
# scripts/alicloud/bake-eip.sh — allocate and release the elastic IP the
# Alicloud Packer build instance gets its public address from.
#
# WHY THIS EXISTS
#
# The `alicloud-ecs` Packer builder reaches a VPC instance over an
# elastic IP: the build instance lives in the shared VPC, its security
# group admits nothing inbound except SSH from the operator's CIDRs, and
# there is no NAT gateway or bastion host for the CI runner to bounce
# off. The builder cannot allocate that EIP itself — it sends the same
# `internet_max_bandwidth_out` to both the RunInstances call and the
# AllocateEipAddress call, and the two API constraints contradict each
# other:
#
#   * AllocateEipAddress rejects a bandwidth below 1
#     (`IllegalParam.Bandwidth`), and
#   * any non-zero bandwidth makes ECS hand the instance an ECS-managed
#     public IP ("natpublicip"), which Alicloud refuses to replace with
#     an EIP (`EIP_CAN_NOT_ASSOCIATE_WITH_PUBLIC_IP`).
#
# So the EIP has to come from outside the builder.
#
# WHY IT IS NOT A LONG-LIVED TERRAFORM RESOURCE
#
# A pay-as-you-go EIP bills an hourly "public IP retention fee" (the EIP
# configuration fee) from the moment it is allocated, and Alicloud only
# waives that fee while the EIP is directly bound to a VPC ECS instance.
# A permanently allocated EIP therefore bills every hour of every day
# for an address the bake uses for the ~20 minutes it runs — the EIP
# costs more than the build instance does. Allocating it per bake and
# releasing it afterwards drops the cost to the single hour the bake
# itself bills, and the "idle EIP costs nothing" claim that lived in
# infra/alicloud/bootstrap/eip.tf was simply wrong.
#
# USAGE
#
#   scripts/alicloud/bake-eip.sh allocate [--name NAME]
#       Allocates the EIP and prints one JSON object on stdout:
#         {"allocation_id": "eip-...", "ip_address": "203.0.113.7"}
#
#   scripts/alicloud/bake-eip.sh release --allocation-id eip-...
#       Unassociates the EIP if it is still bound and releases it.
#       Releasing an EIP that is already gone is a success, not an
#       error: the release step runs on every bake outcome, including
#       the failed ones.
#
#       Exits NON-ZERO when the EIP was not released — it was still
#       bound, or the API refused. A release that released nothing is
#       a failed release, and it has to be visible: the EIP bills an
#       hourly retention fee from the moment it exists, so a silent
#       "leaving it for the sweep" is a leak with a bill attached.
#
#   scripts/alicloud/bake-eip.sh status --allocation-id eip-...
#       Prints the EIP's state ("released", or the live status such as
#       "Available" / "InUse"). Exits 0 when the EIP is gone, 1 when it
#       still exists. This is how a caller VERIFIES a release instead
#       of assuming it worked.
#
# AUTHENTICATION
#
# The `aliyun` CLI authenticates from ~/.aliyun/config.json — a
# CloudSSO profile in "StsToken" mode. See scripts/aliyun-env.sh for
# exporting the same credentials to other tools.

set -euo pipefail

REGION="${ALICLOUD_REGION:-${ALIBABA_CLOUD_REGION:-cn-hongkong}}"
BANDWIDTH="${BAKE_EIP_BANDWIDTH:-100}"
NAME_PREFIX="${BAKE_EIP_NAME_PREFIX:-blitzlog-packer-}"

# How long to wait for an unassociated EIP to reach the Available state
# before releasing it. ReleaseEipAddress only accepts an EIP in that
# state, and the unbind is asynchronous.
UNBIND_WAIT_ATTEMPTS="${BAKE_EIP_UNBIND_ATTEMPTS:-20}"
UNBIND_WAIT_SECONDS="${BAKE_EIP_UNBIND_WAIT_SECONDS:-3}"

usage() {
    cat >&2 <<'EOF'
usage:
  bake-eip.sh allocate [--name NAME]
  bake-eip.sh release --allocation-id ID
  bake-eip.sh status --allocation-id ID
EOF
    exit 2
}

die() {
    echo "bake-eip: $*" >&2
    exit 1
}

# Run the aliyun CLI and echo its JSON stdout.
#
# stdout and stderr are kept apart on purpose: the CLI prints API
# errors to stderr and exits non-zero, and a warning on stderr must
# not corrupt the JSON the caller parses. On failure the error text is
# echoed to stderr.
aliyun_json() {
    local out rc=0 err_file
    err_file="$(mktemp)"
    out="$(aliyun "$@" 2>"$err_file")" || rc=$?
    if [ "$rc" -ne 0 ]; then
        cat "$err_file" >&2
        rm -f "$err_file"
        return "$rc"
    fi
    rm -f "$err_file"
    printf '%s' "$out"
}

# Echo "<status> <instance-id>" for the given EIP. An EIP that no longer
# exists echoes "None " — it was released already.
#
# This one calls the CLI itself rather than going through aliyun_json:
# it has to look at the error text, and a command substitution runs the
# helper in a subshell, so whatever the helper sets does not come back.
eip_state() {
    local allocation_id="$1" out err rc=0
    err="$(mktemp)"
    out="$(aliyun vpc DescribeEipAddresses \
        --RegionId "$REGION" \
        --AllocationId "$allocation_id" 2>"$err")" || rc=$?
    if [ "$rc" -ne 0 ]; then
        # "InvalidAllocationId.NotFound" means the EIP is gone, which
        # is the state the caller wanted anyway.
        if grep -q "InvalidAllocationId.NotFound" "$err"; then
            rm -f "$err"
            printf 'None '
            return 0
        fi
        cat "$err" >&2
        rm -f "$err"
        return 1
    fi
    rm -f "$err"
    printf '%s' "$out" | python3 -c '
import json
import sys

payload = json.load(sys.stdin)
eips = (payload.get("EipAddresses") or {}).get("EipAddress") or []
if not eips:
    print("None ")
else:
    eip = eips[0]
    print(eip.get("Status", "None"), eip.get("InstanceId", "") or "")
'
}

cmd_allocate() {
    local name=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --name)
                name="${2:-}"
                shift 2
                ;;
            *)
                usage
                ;;
        esac
    done
    if [ -z "$name" ]; then
        name="${NAME_PREFIX}$(date -u +%Y%m%d%H%M%S)-$$"
    fi

    local json
    json="$(aliyun_json vpc AllocateEipAddress \
        --RegionId "$REGION" \
        --Name "$name" \
        --Bandwidth "$BANDWIDTH" \
        --InternetChargeType PayByTraffic \
        --InstanceChargeType PostPaid)" ||
        die "AllocateEipAddress failed in $REGION"

    # PayByTraffic + PostPaid mirror what the Terraform provider sent
    # for this EIP before the bake owned its lifecycle: an
    # international account can only buy a pay-as-you-go EIP billed by
    # traffic (PayByBandwidth fails with COMMODITY.INVALID_COMPONENT),
    # and the peak bandwidth is only a cap under traffic billing — it
    # costs nothing unless it is used.
    printf '%s' "$json" | python3 -c '
import json
import sys

payload = json.load(sys.stdin)
allocation_id = payload.get("AllocationId") or ""
if not allocation_id:
    sys.exit("bake-eip: AllocateEipAddress returned no AllocationId")
print(json.dumps({
    "allocation_id": allocation_id,
    "ip_address": payload.get("EipAddress") or "",
}))
'
}

cmd_release() {
    local allocation_id=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --allocation-id)
                allocation_id="${2:-}"
                shift 2
                ;;
            *)
                usage
                ;;
        esac
    done
    [ -n "$allocation_id" ] || usage

    local state status instance_id attempt
    state="$(eip_state "$allocation_id")" || die "could not read the state of $allocation_id"
    status="${state%% *}"
    instance_id="${state#* }"

    if [ "$status" = "None" ]; then
        echo "bake-eip: $allocation_id is already released"
        return 0
    fi

    if [ "$status" = "InUse" ] && [ -n "$instance_id" ]; then
        # The Packer plugin unassociates the EIP when the build ends
        # cleanly, but it never releases it (a caller-supplied EIP is
        # not the plugin's to release) and a build that died mid-flight
        # leaves the EIP bound. ReleaseEipAddress only accepts an EIP
        # in the Available state, so unbind first.
        echo "bake-eip: unassociating $allocation_id from $instance_id"
        aliyun_json vpc UnassociateEipAddress \
            --RegionId "$REGION" \
            --AllocationId "$allocation_id" \
            --InstanceId "$instance_id" >/dev/null ||
            echo "bake-eip: unassociate failed; continuing to the release attempt" >&2
    fi

    for attempt in $(seq 1 "$UNBIND_WAIT_ATTEMPTS"); do
        state="$(eip_state "$allocation_id")" || die "could not read the state of $allocation_id"
        status="${state%% *}"
        if [ "$status" = "Available" ] || [ "$status" = "None" ]; then
            break
        fi
        sleep "$UNBIND_WAIT_SECONDS"
    done

    if [ "$status" = "None" ]; then
        echo "bake-eip: $allocation_id disappeared before it could be released"
        return 0
    fi
    if [ "$status" != "Available" ]; then
        # A release that released nothing is a FAILED release. The
        # caller asked for the EIP to go away and it did not: it is
        # still billing an hourly public-IP retention fee. Exiting 0
        # here is what let a leaked EIP look like a clean bake — the
        # CI release step runs under `set -e`, so a non-zero exit
        # turns the leak into a red build instead of a quiet bill.
        echo "bake-eip: $allocation_id is still $status; it was NOT released" >&2
        return 1
    fi

    if aliyun_json vpc ReleaseEipAddress \
        --RegionId "$REGION" \
        --AllocationId "$allocation_id" >/dev/null; then
        echo "bake-eip: released $allocation_id"
        return 0
    fi

    # The EIP can vanish between the describe and the release (a
    # concurrent sweep, an operator's console). That is the outcome
    # this step wanted, so it is not an error.
    state="$(eip_state "$allocation_id")" || true
    if [ "${state%% *}" = "None" ]; then
        echo "bake-eip: $allocation_id was released concurrently"
        return 0
    fi
    die "could not release $allocation_id"
}

cmd_status() {
    local allocation_id=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --allocation-id)
                allocation_id="${2:-}"
                shift 2
                ;;
            *)
                usage
                ;;
        esac
    done
    [ -n "$allocation_id" ] || usage

    local state status
    state="$(eip_state "$allocation_id")" || die "could not read the state of $allocation_id"
    status="${state%% *}"

    # Exit 0 = gone, exit 1 = still there. The exit code is the point:
    # it lets a caller VERIFY a release ("is it gone?") rather than
    # inferring it from the absence of an error message.
    if [ "$status" = "None" ]; then
        echo "released"
        return 0
    fi
    echo "$status"
    return 1
}

case "${1:-}" in
    allocate)
        shift
        cmd_allocate "$@"
        ;;
    release)
        shift
        cmd_release "$@"
        ;;
    status)
        shift
        cmd_status "$@"
        ;;
    *)
        usage
        ;;
esac
