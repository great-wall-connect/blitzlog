"""Tests for the Alicloud bake EIP lifecycle (the bake job's elastic IP).

The EIP is allocated per bake and released when the bake ends
(scripts/alicloud/bake-eip.sh). A pay-as-you-go EIP bills an hourly
"public IP retention fee" from the moment it exists, and Alicloud only
waives that fee while the EIP is directly bound to a VPC ECS instance
— so a leak is a real, recurring bill.

These tests drive the two scripts against a stub `aliyun` CLI, because
the interesting behaviour is what the scripts DO to the cloud (allocate
→ release → reclaim), not what they print.
"""

import datetime
import json
import os
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BAKE_EIP_SCRIPT = os.path.join(REPO_ROOT, "scripts/alicloud/bake-eip.sh")
SWEEP_SCRIPT = os.path.join(REPO_ROOT, "scripts/alicloud/sweep-bake-resources.sh")
CLEANUP_WORKFLOW = os.path.join(
    REPO_ROOT, ".github/workflows/alicloud-bake-cleanup.yml"
)
CREDENTIALS_ACTION = os.path.join(
    REPO_ROOT, ".github/actions/alicloud-credentials/action.yml"
)

# The stub CLI answers the APIs the scripts call. STUB_LOG is the log
# the stub appends every call to; the tests assert on it to prove that
# a "dry run" really does not change anything. STUB_STATE is where the
# stub keeps the EIP state, so that an unbind actually flips it to
# "Available" the way Alicloud does.
STUB_CLI = r"""#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
product = args[0] if args else ""
api = args[1] if len(args) > 1 else ""
key = f"{product} {api}"

if os.environ.get("STUB_LOG"):
    with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as fh:
        fh.write(key + "\n")


def load_state():
    path = os.environ.get("STUB_STATE")
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(os.environ.get("STUB_EIPS", "{}"))


def save_state(payload):
    path = os.environ.get("STUB_STATE")
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)


if key == "vpc AllocateEipAddress":
    print(json.dumps({"AllocationId": "eip-stub", "EipAddress": "203.0.113.7"}))
elif key == "vpc DescribeEipAddresses":
    if "eip-missing" in " ".join(args):
        sys.stderr.write(
            '{"Code":"InvalidAllocationId.NotFound","Message":"not found"}'
        )
        sys.exit(1)
    print(json.dumps(load_state()))
elif key == "vpc UnassociateEipAddress":
    state = load_state()
    for eip in (state.get("EipAddresses") or {}).get("EipAddress") or []:
        eip["Status"] = "Available"
        eip["InstanceId"] = ""
    save_state(state)
    print(json.dumps({"RequestId": "stub"}))
elif key == "vpc ReleaseEipAddress":
    print(json.dumps({"RequestId": "stub"}))
elif key == "ecs DescribeInstances":
    print(json.dumps(json.loads(os.environ.get("STUB_INSTANCES", "{}"))))
elif key == "ecs DeleteInstances":
    print(json.dumps({"RequestId": "stub"}))
else:
    sys.stderr.write(f"stub aliyun: unsupported api {key}\n")
    sys.exit(1)
"""


def _stamp(**delta):
    """An ISO8601 stamp relative to the real clock."""
    moment = datetime.datetime.now(datetime.UTC) + datetime.timedelta(**delta)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _stub_env(tmpdir, eips=None, instances=None):
    """Build an env dict whose PATH starts with the stub CLI.

    The timestamps are relative to the real clock, because the sweep
    compares them against the real clock too.
    """
    old = _stamp(hours=-48)
    fresh = _stamp(minutes=-10)

    stub_dir = os.path.join(tmpdir, "bin")
    os.makedirs(stub_dir, exist_ok=True)
    stub_path = os.path.join(stub_dir, "aliyun")
    with open(stub_path, "w", encoding="utf-8") as fh:
        fh.write(STUB_CLI)
    os.chmod(stub_path, os.stat(stub_path).st_mode | stat.S_IEXEC | stat.S_IXGRP)

    env = dict(os.environ)
    env["PATH"] = stub_dir + os.pathsep + env["PATH"]
    env["STUB_LOG"] = os.path.join(tmpdir, "calls.log")
    env["STUB_STATE"] = os.path.join(tmpdir, "eips.json")
    env["STUB_EIPS"] = json.dumps(
        eips
        or {
            "EipAddresses": {
                "EipAddress": [
                    {
                        "AllocationId": "eip-old",
                        "Name": "blitzlog-packer-1-1",
                        "IpAddress": "203.0.113.9",
                        "Status": "Available",
                        "InstanceId": "",
                        "AllocationTime": old,
                    },
                    {
                        "AllocationId": "eip-fresh",
                        "Name": "blitzlog-packer-2-1",
                        "IpAddress": "203.0.113.10",
                        "Status": "Available",
                        "InstanceId": "",
                        "AllocationTime": fresh,
                    },
                    {
                        "AllocationId": "eip-other",
                        "Name": "somebody-elses-eip",
                        "IpAddress": "203.0.113.11",
                        "Status": "Available",
                        "InstanceId": "",
                        "AllocationTime": old,
                    },
                ]
            }
        }
    )
    env["STUB_INSTANCES"] = json.dumps(
        instances
        or {
            "Instances": {
                "Instance": [
                    {
                        "InstanceId": "i-old",
                        "InstanceName": "blitzlog-packer-dev-20260101",
                        "Status": "Running",
                        "CreationTime": old,
                    },
                    {
                        "InstanceId": "i-runtime",
                        "InstanceName": "blitzlog-agent",
                        "Status": "Running",
                        "CreationTime": old,
                    },
                ]
            }
        }
    )
    return env


def _calls(env):
    """The APIs the stub CLI was asked for, in order."""
    path = env["STUB_LOG"]
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return [line.strip() for line in fh if line.strip()]


class TestBakeEipScript(unittest.TestCase):
    """scripts/alicloud/bake-eip.sh — allocate, release."""

    def test_the_scripts_are_executable(self):
        for path in (BAKE_EIP_SCRIPT, SWEEP_SCRIPT):
            mode = os.stat(path).st_mode
            self.assertTrue(
                mode & stat.S_IXUSR,
                f"{path} must be executable — the bake job runs it directly",
            )

    def test_allocate_returns_the_allocation_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir)
            proc = subprocess.run(
                [BAKE_EIP_SCRIPT, "allocate", "--name", "blitzlog-packer-test"],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["allocation_id"], "eip-stub")
            self.assertEqual(payload["ip_address"], "203.0.113.7")
            self.assertIn("vpc AllocateEipAddress", _calls(env))

    def test_allocate_uses_the_international_billing_parameters(self):
        """An international account can only buy a pay-as-you-go EIP
        billed by traffic — `PayByBandwidth` fails with
        `COMMODITY.INVALID_COMPONENT`."""
        with open(BAKE_EIP_SCRIPT, "r", encoding="utf-8") as fh:
            script = fh.read()
        self.assertIn("--InternetChargeType PayByTraffic", script)
        self.assertIn("--InstanceChargeType PostPaid", script)

    def test_release_releases_an_available_eip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir)
            proc = subprocess.run(
                [BAKE_EIP_SCRIPT, "release", "--allocation-id", "eip-old"],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("vpc ReleaseEipAddress", _calls(env))

    def test_release_unbinds_before_releasing(self):
        """ReleaseEipAddress only accepts an EIP in the Available state,
        so a build that died with the EIP still bound has to be unbound
        first."""
        eips = {
            "EipAddresses": {
                "EipAddress": [
                    {
                        "AllocationId": "eip-bound",
                        "Name": "blitzlog-packer-1-1",
                        "IpAddress": "203.0.113.9",
                        "Status": "InUse",
                        "InstanceId": "i-build",
                        "AllocationTime": _stamp(hours=-48),
                    }
                ]
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir, eips=eips)
            proc = subprocess.run(
                [BAKE_EIP_SCRIPT, "release", "--allocation-id", "eip-bound"],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            calls = _calls(env)
            self.assertIn("vpc UnassociateEipAddress", calls)
            self.assertIn("vpc ReleaseEipAddress", calls)
            # The unbind must come first — the release API rejects an
            # EIP that is still bound.
            self.assertLess(
                calls.index("vpc UnassociateEipAddress"),
                calls.index("vpc ReleaseEipAddress"),
            )

    def test_release_of_a_missing_eip_is_not_an_error(self):
        """The release step runs on every bake outcome, including the
        failed ones, and an EIP that is already gone is the outcome it
        wanted."""
        eips = {"EipAddresses": {"EipAddress": []}}
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir, eips=eips)
            proc = subprocess.run(
                [BAKE_EIP_SCRIPT, "release", "--allocation-id", "eip-gone"],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_release_of_an_eip_the_api_reports_as_missing_is_not_an_error(self):
        """Alicloud answers a describe for an unknown EIP with
        InvalidAllocationId.NotFound — the release step must treat that
        as "already released", not as a failure."""
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir)
            proc = subprocess.run(
                [BAKE_EIP_SCRIPT, "release", "--allocation-id", "eip-missing"],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("vpc ReleaseEipAddress", _calls(env))


class TestSweepBakeResourcesScript(unittest.TestCase):
    """scripts/alicloud/sweep-bake-resources.sh — the orphan backstop."""

    def test_dry_run_reports_without_changing_anything(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir)
            proc = subprocess.run(
                [SWEEP_SCRIPT, "--dry-run"],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            calls = _calls(env)
            self.assertNotIn("vpc ReleaseEipAddress", calls)
            self.assertNotIn("ecs DeleteInstances", calls)
            self.assertIn("eip-old", proc.stdout)
            self.assertIn("i-old", proc.stdout)

    def test_it_only_touches_bake_resources(self):
        """The runtime agent instances are named `blitzlog-agent` and
        somebody else's EIP must never be reclaimed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir)
            proc = subprocess.run(
                [SWEEP_SCRIPT, "--dry-run"],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("eip-other", proc.stdout)
            self.assertNotIn("i-runtime", proc.stdout)
            # ... and neither does the live bake's own EIP.
            self.assertNotIn("eip-fresh", proc.stdout)

    def test_it_reclaims_the_orphans(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir)
            proc = subprocess.run(
                [SWEEP_SCRIPT],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            calls = _calls(env)
            self.assertIn("ecs DeleteInstances", calls)
            self.assertIn("vpc ReleaseEipAddress", calls)

    def test_the_age_threshold_is_configurable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _stub_env(tmpdir)
            proc = subprocess.run(
                [SWEEP_SCRIPT, "--older-than-hours", "1", "--dry-run"],
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # The EIP was allocated two days ago, so a one-hour threshold
            # still matches it...
            self.assertIn("eip-old", proc.stdout)
            # ... and the ten-minute-old one never does.
            self.assertNotIn("eip-fresh", proc.stdout)


class TestCleanupWorkflow(unittest.TestCase):
    """The nightly sweep must exist, and must be wired to the same
    credentials as the bake."""

    @classmethod
    def setUpClass(cls):
        import yaml

        with open(CLEANUP_WORKFLOW, "r", encoding="utf-8") as fh:
            cls.workflow = yaml.safe_load(fh)
        with open(CREDENTIALS_ACTION, "r", encoding="utf-8") as fh:
            cls.action = yaml.safe_load(fh)

    def test_the_workflow_is_scheduled(self):
        # YAML 1.1 turns the `on:` key into the boolean True.
        triggers = self.workflow[True] if True in self.workflow else self.workflow["on"]
        self.assertIn(
            "schedule",
            triggers,
            "the sweep must run on a schedule — a leaked EIP bills every "
            "hour until somebody notices",
        )
        self.assertIn("workflow_dispatch", triggers)

    def test_the_workflow_runs_the_sweep_script(self):
        job = self.workflow["jobs"]["sweep"]
        runs = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("sweep-bake-resources.sh", runs)

    def test_the_workflow_uses_the_shared_credentials_action(self):
        job = self.workflow["jobs"]["sweep"]
        uses = [step.get("uses", "") for step in job["steps"]]
        self.assertIn(
            "./.github/actions/alicloud-credentials",
            uses,
            "the sweep must authenticate exactly like the bake — a "
            "second copy of the OIDC dance would drift",
        )

    def test_the_workflow_needs_oidc(self):
        self.assertIn(
            "id-token",
            self.workflow["permissions"],
            "the sweep assumes the Alicloud RAM role via OIDC",
        )

    def test_the_credentials_action_installs_the_cli_and_writes_the_profile(self):
        """The CLI authenticates only from a profile file — an env-var
        chain alone leaves every call unauthenticated."""
        runs = "\n".join(step.get("run", "") for step in self.action["runs"]["steps"])
        self.assertIn("aliyuncli.alicdn.com", runs)
        self.assertIn("~/.aliyun/config.json", runs)
        self.assertIn("StsToken", runs)
