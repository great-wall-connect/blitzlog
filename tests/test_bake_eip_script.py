"""`scripts/alicloud/bake-eip.sh` — the bake's elastic IP.

The EIP bills an hourly public-IP retention fee from the moment it
exists, and the Packer plugin unassociates it but never releases it.
So this script is the only thing standing between a failed bake and a
leaked, billing EIP.

Two contracts are pinned here, and both are about the difference
between "the call did not error" and "the EIP is gone":

  * `release` exits NON-ZERO when it did not release the EIP. It used
    to exit 0 on the "still bound" path, which made a leak look like
    a clean bake — the CI release step runs under `set -e`, so a
    non-zero exit turns the leak into a red build.
  * `status` answers "is it gone?" with an exit code, so a caller can
    VERIFY a release instead of inferring it from silence.

The functional tests run the real script against a fake `aliyun` on
PATH — the CLI is the only thing that talks to the cloud, and faking
it exercises the script's own state machine without touching the
account.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "scripts/alicloud/bake-eip.sh")

# The fake `aliyun` CLI. FAKE_EIP_STATE drives what the describe call
# reports: "released" (the allocation is gone), "available" (allocated
# and unbound) or "inuse" (bound to an instance). An unassociate
# flips the state to "available" — the real unbind is asynchronous, so
# the script waits for the EIP to reach that state.
FAKE_ALIYUN = """#!/bin/bash
set -euo pipefail
state_file="${FAKE_EIP_STATE_FILE:-}"
if [ -n "$state_file" ] && [ -r "$state_file" ]; then
    state="$(cat "$state_file")"
else
    state="${FAKE_EIP_STATE:-available}"
fi
case "${1:-} ${2:-}" in
    "vpc DescribeEipAddresses")
        if [ "$state" = "released" ]; then
            echo '{"EipAddresses":{"EipAddress":[]}}'
        elif [ "$state" = "inuse" ]; then
            echo '{"EipAddresses":{"EipAddress":[{"Status":"InUse","InstanceId":"i-fake"}]}}'
        else
            echo '{"EipAddresses":{"EipAddress":[{"Status":"Available","InstanceId":""}]}}'
        fi
        ;;
    "vpc ReleaseEipAddress")
        [ "${FAKE_RELEASE_FAILS:-0}" = "1" ] && exit 1
        echo '{"RequestId":"fake"}'
        ;;
    "vpc UnassociateEipAddress")
        if [ -n "$state_file" ]; then
            echo available > "$state_file"
        fi
        echo '{"RequestId":"fake"}'
        ;;
    *)
        echo "unexpected fake aliyun call: $*" >&2
        exit 2
        ;;
esac
"""


class BakeEipScriptTestCase(unittest.TestCase):
    """A fake `aliyun` on PATH, and a helper to run the script."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="blitzlog-bake-eip-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        fake = os.path.join(self.bin, "aliyun")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write(FAKE_ALIYUN)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC | stat.S_IXOTH)

    def _run(self, *args, state="available", release_fails=False):
        env = dict(os.environ)
        env["PATH"] = f"{self.bin}:{env['PATH']}"
        env["FAKE_EIP_STATE"] = state
        env["FAKE_EIP_STATE_FILE"] = os.path.join(self.tmp, "eip-state")
        if release_fails:
            env["FAKE_RELEASE_FAILS"] = "1"
        return subprocess.run(
            ["bash", SCRIPT, *args],
            capture_output=True,
            check=False,
            text=True,
            env=env,
            timeout=60,
        )


class TestBakeEipStatus(BakeEipScriptTestCase):
    """`status` answers "is the EIP gone?" with an exit code."""

    def test_a_released_eip_is_reported_as_released(self):
        result = self._run("status", "--allocation-id", "eip-gone", state="released")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("released", result.stdout)

    def test_a_live_eip_is_reported_with_a_non_zero_exit(self):
        """Exit 0 = gone, exit 1 = still there. The exit code is the
        point: it lets a caller verify a release rather than infer it
        from the absence of an error message."""
        result = self._run("status", "--allocation-id", "eip-live", state="available")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Available", result.stdout)

    def test_a_bound_eip_is_reported_as_in_use(self):
        result = self._run("status", "--allocation-id", "eip-bound", state="inuse")
        self.assertEqual(result.returncode, 1)
        self.assertIn("InUse", result.stdout)


class TestBakeEipRelease(BakeEipScriptTestCase):
    """`release` must not report success when it released nothing."""

    def test_an_available_eip_is_released(self):
        result = self._run("release", "--allocation-id", "eip-live")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("released", result.stdout)

    def test_an_already_released_eip_is_a_success(self):
        """The release runs on every bake outcome, including the failed
        ones, so a concurrent release must not turn into an error."""
        result = self._run("release", "--allocation-id", "eip-gone", state="released")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already released", result.stdout)

    def test_a_release_that_the_api_refuses_fails(self):
        result = self._run("release", "--allocation-id", "eip-live", release_fails=True)
        self.assertNotEqual(result.returncode, 0)

    def test_a_bound_eip_is_unassociated_before_it_is_released(self):
        """ReleaseEipAddress only accepts an EIP in the Available state,
        and the unbind is asynchronous — so the release unbinds first
        and waits."""
        result = self._run("release", "--allocation-id", "eip-bound", state="inuse")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("unassociating", result.stdout)


class TestBakeEipSource(unittest.TestCase):
    """Static checks on the script's contract."""

    @classmethod
    def setUpClass(cls):
        with open(SCRIPT, encoding="utf-8") as handle:
            cls.source = handle.read()

    def test_the_usage_lists_the_status_verb(self):
        self.assertIn(
            "bake-eip.sh status --allocation-id ID",
            self.source,
            "the status verb must be documented in the usage text",
        )

    def test_the_not_released_path_exits_non_zero(self):
        """The regression: the "still bound" path used to `return 0`,
        which made a leaked EIP look like a clean bake."""
        self.assertRegex(
            self.source,
            r"is still \$status; it was NOT released\" >&2\n\s*return 1",
            "a release that released nothing must exit non-zero — the EIP "
            "is billing an hourly retention fee",
        )

    def test_the_status_verb_is_wired_into_the_dispatcher(self):
        self.assertRegex(
            self.source,
            r"status\)\s*\n\s*shift\s*\n\s*cmd_status",
            "the status verb must be reachable from the dispatcher",
        )


if __name__ == "__main__":
    unittest.main()
