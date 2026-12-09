#!/bin/bash
# scripts/alicloud/sweep-bake-resources.sh — release the elastic IPs and
# build instances a dead CI runner leaves behind.
#
# WHY THIS EXISTS
#
# The bake allocates its own EIP and releases it when it finishes
# (scripts/alicloud/bake-eip.sh), so the steady state costs nothing. But
# "when it finishes" assumes the runner survives: if the GitHub runner
# is killed mid-bake, the cleanup steps never run and the EIP keeps
# billing its hourly public IP retention fee, with the build instance
# still attached to it.
#
# This sweep is the backstop. Once a day it looks for bake resources
# that are older than a threshold and reclaims them.
#
# WHAT IT TOUCHES
#
# Only two names, both reserved for the bake:
#
#   * ECS instances named `blitzlog-packer-*` — the Packer builder
#     creates them as `blitzlog-packer-<environment>-<timestamp>`
#     (infra/alicloud/packer/agent-ecs-ubuntu.pkr.hcl). The runtime
#     agent instances are named `blitzlog-agent`
#     (lambda/provider/alicloud.py) and are never matched.
#   * Elastic IPs named `blitzlog-packer-*` — allocated per bake by
#     scripts/alicloud/bake-eip.sh.
#
# The default threshold is 24 hours, which is orders of magnitude more
# than a bake takes (the whole job is a ~20 minute build plus a couple
# of minutes of instance setup), so an in-flight bake is never at risk.
#
# USAGE
#
#   scripts/alicloud/sweep-bake-resources.sh [--older-than-hours 24] [--dry-run]
#
# --dry-run prints what would be reclaimed and changes nothing.

set -euo pipefail

REGION="${ALICLOUD_REGION:-${ALIBABA_CLOUD_REGION:-cn-hongkong}}"
NAME_PREFIX="${BAKE_RESOURCE_NAME_PREFIX:-blitzlog-packer-}"
OLDER_THAN_HOURS=24
DRY_RUN=0

while [ $# -gt 0 ]; do
    case "$1" in
        --older-than-hours)
            OLDER_THAN_HOURS="${2:-}"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        *)
            echo "sweep-bake-resources: unknown argument '$1'" >&2
            exit 2
            ;;
    esac
done

if ! printf '%s' "$OLDER_THAN_HOURS" | grep -Eq '^[0-9]+$'; then
    echo "sweep-bake-resources: --older-than-hours must be a number" >&2
    exit 2
fi

python3 - "$REGION" "$NAME_PREFIX" "$OLDER_THAN_HOURS" "$DRY_RUN" <<'PY'
import datetime
import json
import os
import subprocess
import sys

region, name_prefix, older_than_hours, dry_run = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] == "1"

cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=older_than_hours)


def aliyun(*args):
    """Run the aliyun CLI and return the parsed JSON.

    stdout and stderr are kept apart: the CLI prints API errors to
    stderr, and a warning on stderr must not corrupt the JSON the
    caller parses. A failure is a message to log, not a stack trace.
    """
    proc = subprocess.run(
        ["aliyun", *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"aliyun {' '.join(args)} failed: {detail}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"aliyun {' '.join(args)} returned non-JSON: {(proc.stdout or '').strip()}"
        ) from exc


def parse_time(value):
    """Parse an Alicloud timestamp; return None when it is unusable."""
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_old(value):
    stamp = parse_time(value)
    return stamp is not None and stamp < cutoff


def matches(name):
    return bool(name) and name.startswith(name_prefix)


summary = []


def record(line):
    print(line)
    summary.append(line)


try:
    eips_payload = aliyun("vpc", "DescribeEipAddresses", "--RegionId", region)
    instances_payload = aliyun("ecs", "DescribeInstances", "--RegionId", region, "--PageSize", "100")
except RuntimeError as exc:
    record(f"sweep-bake-resources: {exc}")
    sys.exit(1)

eips = (eips_payload.get("EipAddresses") or {}).get("EipAddress") or []
instances = (instances_payload.get("Instances") or {}).get("Instance") or []

orphan_instances = [
    instance
    for instance in instances
    if matches(instance.get("InstanceName")) and is_old(instance.get("CreationTime"))
]
orphan_eips = [
    eip
    for eip in eips
    if matches(eip.get("Name")) and is_old(eip.get("AllocationTime"))
]

terminated = {}
for instance in orphan_instances:
    instance_id = instance.get("InstanceId") or ""
    record(
        f"build instance {instance.get('InstanceName')} ({instance_id}) "
        f"created {instance.get('CreationTime')} is older than {older_than_hours}h"
    )
    if dry_run:
        continue
    try:
        aliyun(
            "ecs",
            "DeleteInstances",
            "--RegionId",
            region,
            # `--InstanceId.1`, NOT `--InstanceId`: the API takes the
            # instance ids as a REPEATED parameter, and the aliyun CLI
            # only sends the indexed form — with the bare name the
            # request goes out without the parameter and the API
            # answers MissingParameter.
            "--InstanceId.1",
            instance_id,
            "--Force",
            "true",
        )
        terminated[instance_id] = True
        record(f"  terminated {instance_id}")
    except RuntimeError as exc:
        record(f"  could not terminate {instance_id}: {exc}")

for eip in orphan_eips:
    allocation_id = eip.get("AllocationId") or ""
    instance_id = eip.get("InstanceId") or ""
    record(
        f"elastic IP {eip.get('Name')} ({allocation_id}, {eip.get('IpAddress')}) "
        f"allocated {eip.get('AllocationTime')} is older than {older_than_hours}h"
    )
    if dry_run:
        continue

    if eip.get("Status") == "InUse" and instance_id:
        if instance_id in terminated:
            try:
                aliyun(
                    "vpc",
                    "UnassociateEipAddress",
                    "--RegionId",
                    region,
                    "--AllocationId",
                    allocation_id,
                    "--InstanceId",
                    instance_id,
                )
                record(f"  unbound from {instance_id}")
            except RuntimeError as exc:
                record(f"  could not unbind from {instance_id}: {exc}")
        else:
            # Bound to something this sweep did not just terminate —
            # leave the binding alone and let a human decide.
            record(f"  still bound to {instance_id}; left for a human to review")
            continue

    try:
        aliyun("vpc", "ReleaseEipAddress", "--RegionId", region, "--AllocationId", allocation_id)
        record(f"  released {allocation_id}")
    except RuntimeError as exc:
        record(f"  could not release {allocation_id}: {exc}")

if not summary:
    record(f"sweep-bake-resources: no bake resources older than {older_than_hours}h in {region}")

if dry_run:
    record("sweep-bake-resources: dry run — nothing was changed")

# The GitHub job summary, when there is one. The variable is unset
# outside a runner, and writing to a relative path would drop a file
# named GITHUB_STEP_SUMMARY into the working directory.
summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
if summary_path:
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("### Alicloud bake resource sweep\n\n")
            for line in summary:
                fh.write(f"- {line}\n")
    except OSError:
        pass
PY
