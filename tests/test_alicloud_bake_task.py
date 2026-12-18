"""The Alicloud bake task: `mise run alicloud-bake`.

The bake is a long procedure with three ways to fail expensively and
invisibly, and every one of them has bitten:

  * the GitHub token never reaches Packer — a plain assignment in a
    sourced `.env` stays a shell variable, so the bake dies twenty
    minutes in with "unauthorized";
  * the image tag does not exist, which fails at the same point for
    the same reason;
  * the bake EIP leaks — the Packer plugin unassociates it but never
    releases it, and an unbound pay-as-you-go EIP bills an hourly
    public-IP retention fee from the moment it exists.

The script's answer is a preflight that proves the first two BEFORE
it spends anything, and an EXIT trap that releases the EIP on every
path out of the script.

These tests run the REAL script against fake `aliyun`, `curl` and
`packer` binaries on PATH. The cloud CLI is the only thing that talks
to Alicloud, so faking it exercises the script's own control flow —
including the trap — without touching the account.
"""

import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "scripts/alicloud/bake-ecs-image.sh")
MISE = os.path.join(REPO_ROOT, "mise.toml")

# A stateful fake `aliyun`. The EIP's lifecycle lives in a state file:
# "allocated" until it is released, then "released" — which is what
# the real API reports (a released allocation id comes back as
# InvalidAllocationId.NotFound).
FAKE_ALIYUN = """#!/bin/bash
set -euo pipefail
state_file="${FAKE_STATE_FILE:?}"
touch "$state_file"
state="$(cat "$state_file")"

case "${1:-} ${2:-}" in
    "ecs DescribeRegions")
        echo '{"Regions":{"Region":[]}}'
        ;;
    "ecs DescribeImages")
        echo '{"Images":{"Image":[{"ImageId":"ubuntu_26_04_arm64_fake"}]}}'
        ;;
    "oos GetParameter")
        echo '{"Parameter":{"Value":"fake-key-id"}}'
        ;;
    "oos GetSecretParameter")
        # The image id is published as an ENCRYPTED parameter, so it
        # has to be read with GetSecretParameter --WithDecryption.
        # GetParameter answers "does not exist" for a Secret.
        echo '{"Parameter":{"Name":"blitzlog/dev/agent-ami-id-ecs-ubuntu","Value":"m-fake-image-id","Type":"Secret"}}'
        ;;
    "ram GetRole")
        echo '{"Role":{"RoleName":"blitzlog-packer-build-role"}}'
        ;;
    "oss stat")
        echo "Content-Length: 1"
        ;;
    "vpc AllocateEipAddress")
        echo allocated > "$state_file"
        echo '{"AllocationId":"eip-test","EipAddress":"203.0.113.9"}'
        ;;
    "vpc DescribeEipAddresses")
        if [ "$state" = "released" ]; then
            echo '{"EipAddresses":{"EipAddress":[]}}'
        else
            echo '{"EipAddresses":{"EipAddress":[{"Status":"Available","InstanceId":"","Name":"blitzlog-packer-test"}]}}'
        fi
        ;;
    "vpc ReleaseEipAddress")
        echo released > "$state_file"
        echo '{"RequestId":"fake"}'
        ;;
    *)
        echo "unexpected fake aliyun call: $*" >&2
        exit 2
        ;;
esac
"""

# The fake registry. It answers the token exchange and the tag list.
# The script drives curl through its CONFIG (stdin) rather than its
# argv, so the URL arrives here on stdin — and the PAT never appears
# in the process table.
#
# FAKE_CURL_ACCEPTS lists the tokens the registry will accept; anything
# else is rejected the way a 401 would be.
FAKE_CURL = """#!/bin/bash
set -euo pipefail
config="$(cat)"
url="$(printf '%s' "$config" | sed -n 's/^url = "\\(.*\\)"$/\\1/p')"
user="$(printf '%s' "$config" | sed -n 's/^user = "\\(.*\\)"$/\\1/p')"
accepted="${FAKE_CURL_ACCEPTS:-fake-pat}"
token=""
case "$user" in
    *:*) token="${user#*:}" ;;
esac

case "$url" in
    *"/token?"*)
        case ",$accepted," in
            *",$token,"*) echo '{"token":"fake-registry-bearer"}' ;;
            *) echo '{"errors":[{"code":"DENIED"}]}' >&2; exit 22 ;;
        esac
        ;;
    *"tags/list"*)
        echo '{"name":"great-wall-connect/blitzlog-agent","tags":["pr-test-tag","other"]}'
        ;;
    *)
        echo "unexpected fake curl url: $url" >&2
        exit 2
        ;;
esac
"""

# The fake Packer. `console` answers the variable probe; `build` does
# what FAKE_PACKER_BUILD says — "fail" (exit 1), "hang" (sleep, so
# the test can signal the script), or "succeed".
#
# `build` also enforces the Alicloud plugin's own precondition: the
# credentials have to be in the ENVIRONMENT, because the plugin does
# not read the CloudSSO profile. A bake that misses them fails at the
# last step, after the build instance has been created.
FAKE_PACKER = """#!/bin/bash
set -euo pipefail
case "${1:-}" in
    console)
        # A sensitive variable that IS set prints <sensitive>; one that
        # is not prints nothing. That is the difference the preflight
        # checks.
        if [ -n "${PKR_VAR_github_token:-}" ]; then
            echo "<sensitive>"
        fi
        ;;
    init)
        echo "packer init done"
        ;;
    build)
        if [ -z "${ALICLOUD_ACCESS_KEY:-}" ] || [ -z "${ALICLOUD_SECRET_KEY:-}" ]; then
            echo "fake packer: (ALICLOUD_ACCESS_KEY and ALICLOUD_SECRET_KEY) or ram_role_name option must be set in template file or environment variables." >&2
            exit 1
        fi
        case "${FAKE_PACKER_BUILD:-fail}" in
            fail) echo "fake packer: build failed" >&2; exit 1 ;;
            hang) touch "${FAKE_PACKER_MARKER:?}"; sleep 120 ;;
            *) echo "fake packer: build succeeded" ;;
        esac
        ;;
    *)
        echo "unexpected fake packer call: $*" >&2
        exit 2
        ;;
esac
"""

# A CloudSSO profile for scripts/aliyun-env.sh to export. The Packer
# plugin reads the credentials from the environment, and the exporter
# is what puts them there.
FAKE_ALICLOUD_PROFILE = {
    "current": "default",
    "profiles": [
        {
            "name": "default",
            "access_key_id": "fake-access-key-id",
            "access_key_secret": "fake-access-key-secret",
            "sts_token": "fake-sts-token",
            "region_id": "cn-hongkong",
        }
    ],
}


# The fake `gh` CLI — the third token source.
FAKE_GH = """#!/bin/bash
set -euo pipefail
if [ "${1:-}" = "auth" ] && [ "${2:-}" = "token" ]; then
    echo "${FAKE_GH_TOKEN:-}"
    exit 0
fi
exit 1
"""


class BakeTaskTestCase(unittest.TestCase):
    """The fake toolchain, and a helper to run the script."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="blitzlog-bake-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.state_file = os.path.join(self.tmp, "eip-state")

        for name, body in (
            ("aliyun", FAKE_ALIYUN),
            ("curl", FAKE_CURL),
            ("packer", FAKE_PACKER),
            ("gh", FAKE_GH),
        ):
            path = os.path.join(self.bin, name)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(body)
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC | stat.S_IXOTH)

        self.marker = os.path.join(self.tmp, "packer-running")

        # The CloudSSO profile scripts/aliyun-env.sh exports the
        # Alicloud credentials from. The Packer plugin needs them in
        # the ENVIRONMENT — it does not read the profile itself.
        self.config_file = os.path.join(self.tmp, "aliyun-config.json")
        with open(self.config_file, "w", encoding="utf-8") as handle:
            json.dump(FAKE_ALICLOUD_PROFILE, handle)

    def _env(self, packer_build="fail"):
        env = dict(os.environ)
        env["PATH"] = f"{self.bin}:{env['PATH']}"
        env["FAKE_STATE_FILE"] = self.state_file
        env["FAKE_PACKER_BUILD"] = packer_build
        env["FAKE_PACKER_MARKER"] = self.marker
        env["ALICLOUD_CONFIG_FILE"] = self.config_file
        # The first token candidate: the script prefers an explicitly
        # exported token, and this one the fake registry accepts.
        env["PKR_VAR_github_token"] = "fake-pat"
        env["ALICLOUD_BAKE_IMAGE_TAG"] = "pr-test-tag"
        env.pop("ALICLOUD_BAKE_SKIP_IMAGE", None)
        return env

    def _run(self, *args, packer_build="fail", timeout=120):
        return subprocess.run(
            ["bash", SCRIPT, *args],
            capture_output=True,
            check=False,
            text=True,
            env=self._env(packer_build=packer_build),
            timeout=timeout,
        )

    def _eip_state(self):
        try:
            with open(self.state_file, encoding="utf-8") as handle:
                state = handle.read().strip()
        except FileNotFoundError:
            state = ""
        # The fake touches the state file on every call, so an empty
        # file means the EIP was never allocated.
        return state or "none"


class TestTheBakeAlwaysReleasesTheEip(BakeTaskTestCase):
    """The guarantee: the EIP goes away on every path out of the script.

    The Packer plugin unassociates the EIP but never releases it, and
    an unbound pay-as-you-go EIP bills an hourly public-IP retention
    fee from the moment it exists. So the release has to survive a
    failed bake, an interrupted one, and a successful one.
    """

    def test_a_failed_bake_still_releases_the_eip(self):
        result = self._run("--skip-image", packer_build="fail")
        self.assertNotEqual(result.returncode, 0, "the failed bake must fail")
        self.assertEqual(
            self._eip_state(),
            "released",
            "the EIP must be released even though the bake failed — it is "
            "billing a retention fee",
        )

    def test_a_successful_bake_also_releases_the_eip(self):
        result = self._run("--skip-image", packer_build="succeed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self._eip_state(),
            "released",
            "the EIP must be released on the success path too — it is the "
            "same script, the same trap",
        )

    def test_a_successful_bake_reports_the_published_image_id(self):
        """The image id is published as an ENCRYPTED parameter, so it
        has to be read with GetSecretParameter --WithDecryption.
        GetParameter answers "does not exist" for a Secret."""
        result = self._run("--skip-image", packer_build="succeed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "m-fake-image-id",
            result.stdout,
            "the bake must report the image id it published",
        )
        self.assertNotIn(
            "Traceback",
            result.stdout + result.stderr,
            "the report must not crash on the parameter read",
        )

    def test_an_interrupted_bake_releases_the_eip(self):
        """Ctrl-C while the bake is running: the trap has to fire.

        The signal goes to the PROCESS GROUP, the way a terminal sends
        Ctrl-C — the bake itself needs it too, so that Packer gets to
        run its own cleanup (it deletes the build instance, the VPC and
        the security group it made).
        """
        proc = subprocess.Popen(
            ["bash", SCRIPT, "--skip-image"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._env(packer_build="hang"),
            start_new_session=True,
        )
        self.addCleanup(proc.kill)
        deadline = time.time() + 60
        while not os.path.exists(self.marker) and time.time() < deadline:
            time.sleep(0.2)
        self.assertTrue(
            os.path.exists(self.marker),
            "the fake bake never started — the script did not reach it",
        )
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.communicate(timeout=60)
        self.assertEqual(
            self._eip_state(),
            "released",
            "an interrupted bake must release the EIP too",
        )


class TestTheBakePreflight(BakeTaskTestCase):
    """The preflight proves the preconditions before anything is spent."""

    def test_preflight_only_changes_nothing(self):
        result = self._run("--preflight-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self._eip_state(),
            "none",
            "--preflight-only must not allocate an EIP",
        )
        self.assertIn("Preflight passed", result.stdout)

    def test_a_missing_image_tag_fails_before_the_bake(self):
        env = self._env()
        env["ALICLOUD_BAKE_IMAGE_TAG"] = "no-such-tag"
        result = subprocess.run(
            ["bash", SCRIPT, "--preflight-only"],
            capture_output=True,
            check=False,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "does not exist",
            result.stdout + result.stderr,
            "a tag that was never pushed must fail the preflight, with the "
            "available tags named",
        )

    def test_the_preflight_reports_which_token_it_used(self):
        result = self._run("--preflight-only")
        self.assertIn(
            "Using the GitHub token from",
            result.stdout,
            "the operator has to know which token was used — a rejected "
            "one falls through to the next source",
        )

    def test_a_rejected_token_falls_through_to_the_next_source(self):
        """A stale PAT must not fail the bake. It falls through to the
        next source, and the operator is told which one was used and
        which one was refused."""
        env = self._env()
        # The registry only accepts the gh CLI session token.
        env["FAKE_CURL_ACCEPTS"] = "gh-session-token"
        env["FAKE_GH_TOKEN"] = "gh-session-token"
        env["PKR_VAR_github_token"] = "stale-pat"
        result = subprocess.run(
            ["bash", SCRIPT, "--preflight-only"],
            capture_output=True,
            check=False,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "the token from $PKR_VAR_github_token was rejected",
            result.stdout + result.stderr,
            "the rejected source must be named",
        )
        self.assertIn(
            "Using the GitHub token from the gh CLI session token",
            result.stdout,
            "the source that WORKED must be named too",
        )

    def test_the_token_is_read_from_the_env_file(self):
        """The `.env` beside the template holds the token, and the bake
        has to find it there.

        This is the regression that hid for days: the extraction used
        `\\+`, a GNU sed extension, and the local bake runs on macOS
        where BSD sed does not have it. A pattern BSD sed cannot match
        is a pattern that matches NOTHING — so the token was silently
        unread and the bake fell through to another source.
        """
        env_file = os.path.join(self.tmp, "bake.env")
        with open(env_file, "w", encoding="utf-8") as handle:
            handle.write("# a comment\n" "export PKR_VAR_github_token=env-file-token\n")
        env = self._env()
        env["ALICLOUD_BAKE_ENV_FILE"] = env_file
        env["FAKE_CURL_ACCEPTS"] = "env-file-token"
        # No exported token and no gh CLI fallback, so the .env is the
        # only source that can answer.
        env.pop("PKR_VAR_github_token", None)
        result = subprocess.run(
            ["bash", SCRIPT, "--preflight-only"],
            capture_output=True,
            check=False,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"Using the GitHub token from the PAT in {env_file}",
            result.stdout,
            "the token in the .env file must be found and used",
        )


class TestTheBakeTaskIsWiredUp(unittest.TestCase):
    """Static checks on the wiring."""

    @classmethod
    def setUpClass(cls):
        with open(SCRIPT, encoding="utf-8") as handle:
            cls.source = handle.read()
        with open(MISE, encoding="utf-8") as handle:
            cls.mise = handle.read()

    def test_the_mise_task_exists(self):
        self.assertIn(
            '[tasks."alicloud-bake"]',
            self.mise,
            "the bake needs a mise task — the procedure is long and the "
            "failure modes are silent",
        )
        self.assertIn(
            "scripts/alicloud/bake-ecs-image.sh",
            self.mise,
            "the task must call the script",
        )

    def test_the_eip_release_is_a_trap(self):
        self.assertRegex(
            self.source,
            r"trap cleanup EXIT",
            "the EIP release must be an EXIT trap — a step is a step "
            "somebody forgets",
        )

    def test_the_interrupting_signals_are_trapped_too(self):
        for sig in ("INT", "TERM"):
            self.assertRegex(
                self.source,
                rf"trap 'exit \d+'? ?{sig}|trap .* {sig}",
                f"SIG{sig} must be trapped so it reaches the EXIT trap",
            )

    def test_the_release_is_verified(self):
        self.assertIn(
            "status --allocation-id",
            self.source,
            "the release must be VERIFIED — the release script can report "
            "success without having released anything",
        )

    def test_the_github_token_is_exported(self):
        """The regression: a plain assignment in a sourced `.env` stays a
        shell variable and never reaches Packer's own process."""
        self.assertRegex(
            self.source,
            r'export PKR_VAR_github_token="\$GITHUB_TOKEN"',
            "the token must be EXPORTED so Packer reads it from its own " "environment",
        )

    def test_the_preflight_checks_the_image_tag(self):
        self.assertIn(
            "tags/list",
            self.source,
            "the preflight must check that the image tag exists — a tag "
            "that was never pushed fails the bake at the same point as an "
            "auth failure",
        )

    def test_the_bake_eip_helper_is_the_one_that_releases(self):
        self.assertIn(
            'BAKE_EIP="$REPO_ROOT/scripts/alicloud/bake-eip.sh"',
            self.source,
            "the release must go through the shared helper, so the EIP "
            "lifecycle lives in one place",
        )

    def test_no_gnu_only_sed_extensions(self):
        """The local bake runs on macOS, where BSD sed does not have
        `\\+` or `\\?`. A pattern BSD sed cannot match matches NOTHING
        — and that is silent: the token simply is not there.

        CI runs GNU sed, so only a static check catches this.
        """
        code = "\n".join(
            line
            for line in self.source.splitlines()
            if not line.lstrip().startswith("#")
        )
        for extension in (r"\+", r"\?"):
            self.assertNotIn(
                extension,
                code,
                f"the script uses {extension}, a GNU sed extension that "
                "BSD sed (macOS) does not have — use the POSIX interval "
                "form (\\{1,\\} / \\{0,1\\}) instead",
            )

    def test_the_deploy_doc_points_at_the_task(self):
        """The doc used to carry the whole procedure by hand, including
        the `source .env` line whose missing export was one of the
        three ways the bake failed."""
        with open(
            os.path.join(REPO_ROOT, "docs/ALICLOUD_DEPLOY.md"), encoding="utf-8"
        ) as handle:
            doc = handle.read()
        self.assertIn(
            "mise run alicloud-bake",
            doc,
            "the local bake section must point at the task",
        )
        self.assertIn(
            "set -a; source .env; set +a",
            doc,
            "the manual fallback must export the token — a plain `source "
            ".env` leaves it a shell variable that Packer never sees",
        )


if __name__ == "__main__":
    unittest.main()
