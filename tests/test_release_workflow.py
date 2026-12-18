"""Regression guards for the GitHub Actions release workflows.

These tests are static (string-level checks on .github/workflows/*.yml).
They mirror tests/test_entrypoint_readiness.py's pattern: read a config
file, assert the shapes that prevent the bug from regressing. No shell, no
docker, no AWS.

What this guards against:

- ``release.yml`` losing its `workflow_dispatch` trigger — the
  flow is fully manual. There is no `push: tags:` trigger.
- ``release.yml`` accidentally keeping the obsolete `mode` / `bump`
  / `suffix` dispatch inputs. The design auto-detects the mode
  from the ref's open-PR status and the bump type from the
  conventional commits in the diff (via cocogitto). The only
  operator input is ``ref``; everything else is computed.
- ``release.yml`` losing the cocogitto-based bump detection
  (regression to a hand-rolled bash parser that got the
  conventional-commit rules wrong).
- ``release.yml`` losing the tag/version-file alignment check
  (the runtime invariant that fails loud when the last v* tag
  and lambda/version.py disagree).
- ``release.yml`` accidentally pushing the wrong image tag, or
  failing to skip ``:latest`` on the pr-test path.
- ``docker-images.yml`` losing its ``workflow_dispatch`` block or
  its ``packages: write`` permission — both are required for
  ``gh workflow run docker-images.yml -f image_tag=<tag>`` to push
  the agent image to GHCR (PR-test image path).
- ``docker-images.yml`` regaining a ``push: branches: [main]`` build,
  which would publish the same SHA twice on merge (once via the PR
  path's no-push step and once via the new push path).

We parse the YAML with regex rather than pyyaml so we don't pull a new
dev dependency in for what is fundamentally a set of shape assertions
on small, stable workflows. The pattern matches below are intentionally
loose — they're guards, not parsers — but they catch every realistic
regression (typos, deleted lines, swapped keys).
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"
# Issue #134: the ref-gate moved out of release.yml into a composite
# action so the parallel scrummaster-packer job applies the identical
# rule. Tests that assert on the gate itself read this file.
REF_GATE_ACTION = REPO_ROOT / ".github" / "actions" / "ref-gate" / "action.yml"
DOCKER_IMAGES_YML = REPO_ROOT / ".github" / "workflows" / "docker-images.yml"


def _section(text: str, key: str) -> str:
    """Return the indented block under ``key:`` at top-of-file scope.

    Captures until the next sibling top-level key or end-of-file. Used to
    pull out the `on:` block and the `permissions:` block without a
    full YAML parse.
    """
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(rf"^{re.escape(key)}:\s*$", line):
            start = i + 1
            break
    if start is None:
        return ""
    end = len(lines)
    for j in range(start, len(lines)):
        if re.match(r"^[A-Za-z_][A-Za-z0-9_-]*:\s*", lines[j]) and not lines[
            j
        ].startswith(" "):
            end = j
            break
    return "\n".join(lines[start:end])


class TestReleaseWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = RELEASE_YML.read_text()
        cls.gate = REF_GATE_ACTION.read_text()
        cls.on_block = _section(cls.text, "on")

    def test_triggered_only_by_workflow_dispatch(self):
        """release.yml MUST fire only via workflow_dispatch.

        The release flow is fully manual. There is no automatic
        `push: tags:` trigger — every release is an explicit operator
        action. If a `push:` block were added back, a tag push
        would silently re-run the release flow on the canonical
        path, racing the workflow_dispatch.
        """
        self.assertNotIn(
            "push:",
            self.on_block,
            "release.yml must not have a `push:` trigger; releases are manual via workflow_dispatch",
        )

    def test_no_mode_dispatch_input(self):
        """release.yml MUST NOT have a `mode` dispatch input.

        The mode (pr-test vs release) is auto-detected from the ref's
        open-PR status. A `mode` input is overengineered — it would
        re-introduce the dual-button UX the user explicitly rejected.
        The dispatch's `inputs:` block must declare only `ref` and
        nothing else. Assert that by asserting the only `inputs.X`
        sub-key is `ref:`.
        """
        # Find the `inputs:` block and look at what's under it.
        m = re.search(
            r"(?ms)^  workflow_dispatch:\s*\n\s+inputs:\s*\n(.*?)(?=^permissions:)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a workflow_dispatch.inputs block",
        )
        inputs_block = m.group(1)
        # The only top-level input should be `ref:`. Specifically, there
        # must NOT be a `mode:` line at the same indent as `ref:`.
        self.assertNotRegex(
            inputs_block,
            r"(?m)^\s+mode:",
            "release.yml's workflow_dispatch inputs must NOT declare a "
            "`mode:` input; mode is auto-detected from $BUILD_REF's "
            "open-PR status",
        )

    def test_no_bump_dispatch_input(self):
        """release.yml MUST NOT have a `bump` dispatch input.

        The bump type is auto-detected from the conventional commits in
        the diff (last release tag -> $BUILD_REF). The operator does
        not pick patch/minor/major; the commits decide.
        """
        m = re.search(
            r"(?ms)^  workflow_dispatch:\s*\n\s+inputs:\s*\n(.*?)(?=^permissions:)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a workflow_dispatch.inputs block",
        )
        inputs_block = m.group(1)
        self.assertNotRegex(
            inputs_block,
            r"(?m)^\s+bump:",
            "release.yml's workflow_dispatch inputs must NOT declare a "
            "`bump:` input; bump type is auto-detected from conventional "
            "commits",
        )

    def test_no_suffix_dispatch_input(self):
        """release.yml MUST NOT have a `suffix` dispatch input.

        The image tag suffix is computed: pr-test -> `-pr{N}` from
        the open PR number; release -> empty (v{X} + :latest).
        """
        m = re.search(
            r"(?ms)^  workflow_dispatch:\s*\n\s+inputs:\s*\n(.*?)(?=^permissions:)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a workflow_dispatch.inputs block",
        )
        inputs_block = m.group(1)
        self.assertNotRegex(
            inputs_block,
            r"(?m)^\s+suffix:",
            "release.yml's workflow_dispatch inputs must NOT declare a "
            "`suffix:` input; suffix is derived from mode + pr_number",
        )

    def test_dispatch_has_ref_input(self):
        """release.yml's workflow_dispatch MUST have a `ref` input.

        `ref` selects the branch to build. Defaults to the
        workflow's ref_name if blank. This is the only operator
        input — the mode and bump are auto-detected.
        """
        self.assertRegex(
            self.text,
            r"(?ms)^  workflow_dispatch:.*?inputs:.*?ref:",
            "release.yml's workflow_dispatch must declare a `ref` input",
        )

    def test_detect_mode_step_present(self):
        """release.yml MUST have a Detect step producing mode / bump / new_version.

        Since issue #134 the mode/pr_number half of that decision comes
        from the shared ref-gate composite action (so the parallel
        scrummaster-packer job applies the identical rule); the Detect
        step re-binds those outputs and still computes the version bump
        itself with git-cliff, which only the release job needs.
        """
        self.assertRegex(
            self.text,
            r"id:\s*detect",
            "release.yml must have a Detect step (id: detect)",
        )
        self.assertIn(
            "uses: ./.github/actions/ref-gate",
            self.text,
            "release.yml must invoke the shared ref-gate action",
        )
        for out in ("mode", "pr_number", "blitzlog_env"):
            self.assertRegex(
                self.text,
                rf'echo "{out}=\$\{{\{{ steps\.ref-gate\.outputs\.{out} \}}\}}"',
                f"the Detect step must re-bind the ref-gate's {out} output "
                f"onto the same GITHUB_OUTPUT key the later steps read",
            )
        self.assertRegex(
            self.text,
            r'echo "bump=',
            "release.yml's Detect step must emit `bump=` (git-cliff still "
            "runs in the Detect step — the version bump is release-only)",
        )
        self.assertRegex(
            self.text,
            r'echo "new_version=',
            "release.yml's Detect step must emit `new_version=`",
        )
        self.assertNotIn(
            "gh pr list",
            self.text,
            "the `gh pr list` call must live in the ref-gate action, not be "
            "re-inlined here — two copies of the gate is how the agent AMI "
            "and the scrummaster AMI would drift onto different environments",
        )

    def test_detect_mode_pr_test_when_pr_exists(self):
        """When `gh pr list` returns an open PR for $BUILD_REF, the Detect
        step must set MODE=pr-test.
        """
        self.assertRegex(
            self.gate,
            r"if \[ -n \"\$\{?PR_NUMBER\}?\" \]; then\s*\n\s*MODE=pr-test",
            "release.yml's Detect step must set MODE=pr-test when an open PR is found",
        )

    def test_checkout_fetches_tags(self):
        """The Checkout step MUST have ``fetch-tags: true``.

        git-cliff and `git describe` both need the v* tag history to
        find the bump base. Without it the Detect step sees an empty
        `LAST_TAG` and fails loud — but we lock the cause in here so a
        future refactor that drops the flag is caught at PR time.
        """
        # Scope to the Checkout step's `with:` block so a stray
        # `fetch-tags: true` in some other step can't pass this test.
        m = re.search(
            r"(?ms)- name: Checkout\s*\n\s+uses: actions/checkout@v\d+\s*\n\s+with:\s*\n(?P<with>(?:\s+[^\n]*\n)+)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a Checkout step with a `with:` block",
        )
        self.assertRegex(
            m.group("with"),
            r"(?m)^\s+fetch-tags:\s+true\s*$",
            "release.yml's Checkout step must have `fetch-tags: true` "
            "(git-cliff and `git describe` need the v* tag history to "
            "find the bump base)",
        )

    def test_git_cliff_installed_in_workflow(self):
        """The Detect step must install git-cliff before using it.

        Pins four things that have all been wrong at various points
        in this workflow's history:
        - the asset name embeds the CLIFF_VERSION (so a CLIFF_VERSION
          bump can't ship with a stale asset name)
        - the URL targets aarch64 (the runner is `ubuntu-26.04-arm`,
          not x86_64 — the wrong arch gives Exec format error)
        - the URL targets gnu libc (Ubuntu uses glibc)
        - the URL DOES have a `v` prefix on the tag path (git-cliff
          tags use `v2.14.2`; without the `v` returns 404)
        - the tar extract must use `--strip-components=1` (the
          tarball's top-level directory is `git-cliff-${CLIFF_VERSION}/`,
          so without the strip the binary lands at the wrong path
          and the workflow fails with `tar: git-cliff: Not found in
          archive`)
        - the CLIFF_VERSION variable is a deliberate pin (not
          `/latest/`) so the runner is hermetic

        The curl invocation may span multiple lines (line-continuation
        backslashes), so we collapse whitespace before searching.

        The URL uses the bash variable `${CLIFF_VERSION}` (not the
        literal value), so the regex matches the variable reference
        rather than the resolved value.
        """
        collapsed = re.sub(r"\s+", " ", self.text)
        # Confirm a CLIFF_VERSION variable is declared (the pin).
        self.assertRegex(
            self.text,
            r'CLIFF_VERSION="[^"]+"',
            "release.yml must declare a CLIFF_VERSION variable for the "
            "git-cliff install (no `/latest/` — pinned for hermeticity)",
        )
        # The curl URL must:
        # - be a git-cliff releases download URL
        # - have a `v` prefix on the tag path (git-cliff convention)
        # - target the git-cliff-${CLIFF_VERSION}-{arch} tarball
        # - use the right arch (aarch64) and libc (gnu) for the runner
        self.assertRegex(
            collapsed,
            r"curl [^\n]*?orhun/git-cliff/releases/download/v"
            r"\$\{CLIFF_VERSION\}/git-cliff-\$\{CLIFF_VERSION\}"
            r"-aarch64-unknown-linux-gnu\.tar\.gz",
            "release.yml's Detect step must install git-cliff via curl "
            "from `releases/download/v${CLIFF_VERSION}/git-cliff-${CLIFF_VERSION}-aarch64-unknown-linux-gnu.tar.gz` "
            "(version interpolated in the URL, `v` prefix on tag path, "
            "ARM64 arch, glibc).",
        )
        # The tar extract must drop the leading `git-cliff-${VERSION}/`
        # directory; otherwise the binary lands at a wrong path and
        # the workflow fails with `tar: git-cliff: Not found in archive`.
        self.assertRegex(
            collapsed,
            r"tar [^\n]*?--strip-components=1[^\n]*?-C /usr/local/bin",
            "release.yml's tar extract must use `--strip-components=1` "
            "so the `git-cliff` binary lands at `/usr/local/bin/git-cliff` "
            "(the tarball's top-level directory is `git-cliff-${VERSION}/`)",
        )

    def test_detect_step_uses_git_cliff_bumped_version(self):
        """The Detect step must compute the new version via
        `git-cliff --bumped-version`. This is the call that actually
        matters — we use git-cliff because its `--bumped-version`
        correctly handles BREAKING CHANGE: / `feat!:` / post-breaking
        `fix:` (which the prior cocogitto 7.0.0 `--auto` did not).
        """
        m = re.search(
            r"(?ms)- name: Detect mode and bump type.*?run: \|\n(?P<body>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a 'Detect mode and bump type' step",
        )
        body = m.group("body")
        # Find the line that actually invokes `git-cliff --bumped-version`
        # (assigned to NEW_VERSION). The Detect step also has lines that
        # *mention* git-cliff in comments (which we don't want).
        invocation = next(
            (ln for ln in body.splitlines() if "git-cliff --bumped-version" in ln),
            None,
        )
        self.assertIsNotNone(
            invocation,
            "Detect step must invoke `git-cliff --bumped-version` "
            "(the subcommand that prints the next SemVer for unreleased "
            "commits on stdout). The prior cocogitto 7.0.0 `--auto` "
            "flag did not handle BREAKING CHANGE: or `feat!:` correctly.",
        )
        # git-cliff echoes the tag's prefix (so for tag `v0.1.1` it
        # returns `v0.1.2`); the Detect step must strip the `v` so
        # the SemVer regex below matches. Regression guard: a future
        # refactor that drops the strip will fail the regex below.
        self.assertRegex(
            invocation,
            r"sed ['\"]s/\^v//['\"]",
            "Detect step must strip the `v` prefix from git-cliff's "
            "`--bumped-version` output (git-cliff echoes the tag prefix; "
            "without the strip, the SemVer regex below rejects the result)",
        )

    def test_detect_step_fails_loudly_on_missing_tag(self):
        """If no v* tag is reachable from $BUILD_REF, the Detect step
        must fail with a clear error — NOT silently fall back to the
        manifest value (which isn't a valid git ref and was the
        root cause of a prior broken-bump regression).
        """
        m = re.search(
            r"(?ms)- name: Detect mode and bump type.*?run: \|\n(?P<body>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a 'Detect mode and bump type' step",
        )
        body = m.group("body")
        self.assertIn(
            "FATAL: no v* release tag reachable",
            body,
            "release.yml's Detect step must fail loud when no v* tag is "
            "reachable from $BUILD_REF (the prior manifest-value fallback "
            "is broken because the manifest value isn't a ref)",
        )

    def test_detect_step_aligns_tag_and_version_file(self):
        """The Detect step must compare the last v* tag's version to
        the literal in lambda/version.py and exit 1 when the file is
        BEHIND the tag.

        Behind is real drift (someone tagged without bumping). AHEAD is
        the resume case (issue #215): a previous run pushed the bump and
        failed before the `tag` job ran, so the source carries a version
        no tag names yet — that version IS the release.
        """
        m = re.search(
            r"(?ms)- name: Detect mode and bump type.*?run: \|\n(?P<body>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a 'Detect mode and bump type' step",
        )
        body = m.group("body")
        self.assertIn(
            "tag/version drift",
            body,
            "release.yml's Detect step must print 'tag/version drift' "
            "when the last v* tag and lambda/version.py disagree",
        )
        self.assertRegex(
            body,
            r'\[ "\$FILE_VERSION" != "\$BUMP_BASE" \]',
            "release.yml's Detect step must compare FILE_VERSION to BUMP_BASE",
        )
        self.assertRegex(
            body,
            r'version_ahead "\$FILE_VERSION" "\$BUMP_BASE"',
            "release.yml's Detect step must accept lambda/version.py being AHEAD "
            "of the last v* tag — the resume case (issue #215)",
        )
        self.assertIn(
            'NEW_VERSION="$FILE_VERSION"',
            body,
            "when lambda/version.py is ahead of the last tag, the Detect step must "
            "release THAT version: recomputing would rewrite the file back to a "
            "version that is already released",
        )

    def test_image_tag_pr_test_uses_pr_number_suffix(self):
        """In pr-test mode, the agent image tag MUST be
        `v{new_version}-pr{pr_number}` so concurrent PRs each have a
        unique tag (no conflict when multiple PRs build the same bumped
        version).

        Since issue #202 the formula lives in exactly ONE place — the
        `build-image` job's "Resolve the agent image tag" step — and
        the two bake jobs consume its output. A second copy of the
        formula is how the bakes would end up baking different images.
        """
        import yaml

        wf = yaml.safe_load(self.text)
        resolve = next(
            st
            for st in wf["jobs"]["build-image"]["steps"]
            if st.get("name") == "Resolve the agent image tag"
        )
        run = resolve.get("run", "")
        self.assertIn(
            'AGENT_IMAGE_TAG="v${NEW_VERSION}-pr${PR_NUMBER}"',
            run,
            "the tag-resolution step must use `v{new_version}-pr{pr_number}` "
            "in pr-test mode (avoids concurrent-PR tag conflicts)",
        )
        self.assertIn(
            "steps.detect.outputs.pr_number",
            str(resolve.get("env", {})),
            "the tag-resolution step must take the PR number from the Detect step",
        )

    def test_image_tag_release_omits_pr_suffix(self):
        """In release mode, the agent image is pushed as v{new_version}
        + :latest with no PR-number suffix. The canonical release tag
        is just v{version}.
        """
        import yaml

        wf = yaml.safe_load(self.text)
        resolve = next(
            st
            for st in wf["jobs"]["build-image"]["steps"]
            if st.get("name") == "Resolve the agent image tag"
        )
        run = resolve.get("run", "")
        self.assertIn(
            'AGENT_IMAGE_TAG="v${NEW_VERSION}"',
            run,
            "the tag-resolution step must use `v{new_version}` in release "
            "mode (no PR-number suffix)",
        )
        # The two shapes must be gated on the environment, so the pr-test
        # suffix can never leak into a release tag.
        self.assertRegex(
            run,
            r"case\s+\"\$BLITZLOG_ENV\" in",
            "the tag-resolution step must pick the tag shape from "
            "BLITZLOG_ENV (dev -> pr suffix, prod -> no suffix)",
        )

    def test_the_tag_formula_exists_in_exactly_one_place(self):
        """The agent image tag MUST be computed once and passed on as a
        job output.

        Issue #202: the two bake jobs consume the same input (the agent
        image tag) and write to different stores. If each of them
        re-derived the tag, a change to the formula on one side would
        silently bake a different image than the other — with no error
        anywhere.
        """
        text = self.text
        self.assertEqual(
            text.count('AGENT_IMAGE_TAG="v${NEW_VERSION}"'),
            1,
            "the agent image tag formula must exist in exactly ONE place "
            "(the build-image job's tag-resolution step)",
        )
        self.assertEqual(
            text.count('AGENT_IMAGE_TAG="v${NEW_VERSION}-pr${PR_NUMBER}"'),
            1,
            "the pr-test tag formula must exist in exactly ONE place",
        )
        # Both bakes must consume the job output, not the formula.
        for job in ("aws-packer", "alicloud-packer"):
            self.assertIn(
                "needs.build-image.outputs.agent_image_tag",
                text,
                f"the {job} job must take the agent image tag from the "
                "build-image job's output",
            )

    def test_image_tag_uses_resolved_version(self):
        """release.yml's image tag MUST use the resolved version
        (``steps.detect.outputs.new_version``), not a hardcoded
        string.

        The resolved version comes from auto-detecting the bump
        type and incrementing the current lambda/version.py literal.
        If a future change hard-codes the tag, the workflow ships a
        stale version.
        """
        self.assertRegex(
            self.text,
            r"steps\.detect\.outputs\.new_version",
            "release.yml's image tag must use steps.detect.outputs.new_version, "
            "not a hardcoded string",
        )

    def test_no_latest_push_in_pr_test_mode(self):
        """release.yml MUST NOT push ``:latest`` on the pr-test path.

        ``:latest`` is reserved for the release-mode build (which
        has a real version-bump commit behind it). A pr-test build
        pushing ``:latest`` would silently promote a pre-merge image
        to the production tag.

        The new release.yml uses a bash ``if [ "$MODE" = ... ]``
        conditional that adds the ``:latest`` line only in release
        mode. The integration we care about is that ``:latest`` is
        gated on the mode string; a future change that hard-codes
        it will fail this assertion.
        """
        # The image-push step's `if` line on the :latest push.
        self.assertRegex(
            self.text,
            r'if\s+\[\s*"\${{ steps\.detect\.outputs\.mode }}"\s*=\s*"release"\s*\]',
            "release.yml's :latest push must be gated on "
            "steps.detect.outputs.mode == 'release'",
        )
        # The literal :latest must not appear as a bare docker buildx
        # -t line. It must always be inside the conditional.
        m = re.search(
            r"^\s*-t\s+[\"']?:latest[\"']?",
            self.text,
            re.MULTILINE,
        )
        self.assertIsNone(
            m,
            "release.yml must not contain a bare YAML-level `-t :latest` "
            "line; :latest must only appear inside the conditional bash branch",
        )

    def test_no_rolling_tags(self):
        """release.yml MUST NOT push rolling tags (0.Y, MAJOR).

        The new design uses ``docker buildx`` with explicit -t flags
        rather than a ``tags: |`` block. The guard is on the
        generated tag strings inside the bash ``run:`` step.
        """
        # No YAML-level 0.Y, MAJOR, or major tags should appear.
        for forbidden in (":0.", ":MAJOR", ":major"):
            self.assertNotRegex(
                self.text,
                rf"^\s*-t\s+[\"']?{re.escape(forbidden)}",
                f"release.yml must not push rolling tag matching {forbidden!r}",
            )

    def test_uploads_lambda_zip_as_release_asset(self):
        """release.yml MUST upload the Lambda zip to a release asset.

        Since issue #215 the upload lives in the `tag` job, which is
        gated on release mode at the JOB level — a pr-test run never
        publishes a release asset.
        """
        import yaml

        self.assertIn(
            "softprops/action-gh-release",
            self.text,
            "release.yml must use softprops/action-gh-release to upload the Lambda zip",
        )
        wf = yaml.safe_load(self.text)
        tag_job = wf["jobs"]["tag"]
        upload = next(
            s
            for s in tag_job["steps"]
            if s.get("name") == "Upload Lambda zip to release"
        )
        self.assertIn(
            "blitzlog-lambda.zip",
            str(upload.get("with", {})),
            "release.yml must upload the Lambda zip named blitzlog-lambda.zip",
        )
        self.assertEqual(
            str(tag_job.get("if", "")).strip(),
            "needs.build-image.outputs.mode == 'release'",
            "the tag job — which publishes the release asset — must be gated on "
            "release mode so the pr-test path never publishes a release",
        )

    def test_release_mode_bumps_lambda_version(self):
        """release.yml's release-mode path MUST update lambda/version.py
        and commit the bump.

        The release-mode path is the canonical release flow:
        it bumps the version literal in ``lambda/version.py`` (and the
        manifest), commits, pushes, and creates a git tag. A future
        change that drops the source-modification step silently
        leaves the next release without a version commit.
        """
        self.assertIn(
            "Bump version in source",
            self.text,
            "release.yml must have a step that bumps lambda/version.py",
        )
        self.assertIn(
            "lambda/version.py",
            self.text,
            "release.yml's bump step must edit lambda/version.py",
        )

    def test_no_release_branch_fallback(self):
        """The Bump step must NOT degrade into a release branch + PR when
        the push to BUILD_REF is rejected (issue #215).

        The old fallback created ``release/vX.Y.Z-<ts>`` and ran
        ``gh pr create --label release || true``. There is no ``release``
        label in this repo, so ``gh pr create`` failed and ``|| true``
        swallowed it — no PR was ever opened — and the Tag step then
        tagged that stranded branch. That is how v0.7.0 ended up
        unreachable from ``main`` while the deploy applied a different
        ref. A rejected push now fails the run instead.
        """
        self.assertNotIn(
            "gh pr create",
            self.text,
            "release.yml must not open a release PR — a rejected push fails the run",
        )
        self.assertNotRegex(
            self.text,
            r"release/v\$\{NEW_VERSION\}",
            "release.yml must not create a throwaway release/vX.Y.Z branch",
        )
        self.assertNotIn(
            "release_ref",
            self.text,
            "release.yml must not carry a `release_ref` output — there is no "
            "fallback branch for the tag step to follow",
        )

    def test_the_tag_job_tags_the_commit_the_deploy_applied(self):
        """The `tag` job must check out the commit the bump job pushed
        (``bump_sha``) — never a ref tip that may have moved since.
        That is what keeps the tag and the deployed function naming the
        same source (issue #215).
        """
        import yaml

        wf = yaml.safe_load(self.text)
        tag_checkout = next(
            s for s in wf["jobs"]["tag"]["steps"] if s.get("name") == "Checkout"
        )
        self.assertEqual(
            tag_checkout["with"]["ref"],
            "${{ needs.bump-version.outputs.bump_sha }}",
            "the tag job must check out the exact commit the bump job pushed",
        )
        deploy_checkout = next(
            s for s in wf["jobs"]["deploy"]["steps"] if s.get("name") == "Checkout"
        )
        self.assertIn(
            "needs.bump-version.outputs.bump_sha",
            deploy_checkout["with"]["ref"],
            "the deploy job must apply the same commit the tag job tags",
        )

    def test_release_mode_tags_the_release(self):
        """release.yml's release-mode path MUST create a git tag — in the
        `tag` job, which runs after the deploy (issue #215)."""
        import yaml

        wf = yaml.safe_load(self.text)
        self.assertIn(
            "Tag the release",
            [s.get("name") for s in wf["jobs"]["tag"]["steps"]],
            "the tag job must have a step that creates the git tag",
        )
        # The tag step uses a bash var substitution (${NEW_VERSION}),
        # not a GH Actions template — the regex must match the
        # literal bash-prefix the script uses.
        self.assertRegex(
            self.text,
            r"git tag -a \"v\$\{NEW_VERSION\}\"",
            "release.yml's tag step must create vX.Y.Z from the resolved version (bash var)",
        )
        # The bump job must NOT tag: a tag may only exist for a release
        # that deployed.
        self.assertNotIn(
            "Tag the release",
            [s.get("name") for s in wf["jobs"]["bump-version"]["steps"]],
            "the bump job must not create the tag — the tag job does, after the deploy",
        )

    def test_release_workflow_pull_requests_write_permission(self):
        """release.yml's permissions MUST include ``pull-requests: write``
        so the pr-test path can post its ``gh pr comment``.
        """
        # The release.yml file content has already been loaded into
        # cls.text via the TestReleaseWorkflow setUpClass. Re-read it
        # from disk to get the permissions block.
        perms = _section(RELEASE_YML.read_text(), "permissions")
        self.assertRegex(
            perms,
            r"(?m)^\s+pull-requests:\s+write\s*$",
            "release.yml must request pull-requests: write (needed for the "
            "pr-test path's `gh pr comment`)",
        )

    def test_bump_step_sed_pattern_matches_digits(self):
        """release.yml's Bump step updates lambda/version.py via sed. The
        version literal is ``__version__ = "X.Y.Z"`` and the sed regex
        must match the three numeric parts.

        Regression guard: an earlier version used ``\\d+`` in the
        pattern, which in GNU sed ERE matches a literal ``d``, not a
        digit. The sed then silently no-op'd, ``git commit`` had
        nothing to stage, and the Bump step exited 1 under
        ``set -e``. The pattern must use POSIX character classes
        (``[0-9]+``) instead.
        """
        # Pull the Bump step's `run:` block and inspect the sed line.
        # The block is the one that contains the `sed -i -E` command.
        m = re.search(
            r"(?ms)- name: Bump version in source.*?run: \|\n(?P<body>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a 'Bump version in source' step",
        )
        sed_line = next(
            (ln for ln in m.group("body").splitlines() if "sed -i -E" in ln),
            None,
        )
        self.assertIsNotNone(
            sed_line,
            "Bump step must contain a `sed -i -E` command that updates "
            "lambda/version.py",
        )
        # Negative: the sed pattern must NOT use `\d` (matches literal d
        # in GNU sed ERE, not a digit).
        self.assertNotIn(
            "\\d",
            sed_line,
            "release.yml's Bump-step sed must not use `\\d` in the "
            "version regex — in GNU sed ERE, `\\d` matches a literal "
            "`d`, not a digit. Use `[0-9]+` instead.",
        )
        # Positive: the sed pattern must use `[0-9]+` (POSIX class) for
        # each of the three numeric parts.
        self.assertIn(
            "[0-9]+",
            sed_line,
            "release.yml's Bump-step sed must use `[0-9]+` for the "
            "numeric parts of the version regex",
        )

    def test_bump_step_reads_git_identity_from_ssm(self):
        """Issue #119: the Bump step's commit author comes from
        /blitzlog/users/<OWNER_LOGIN>/git-author/{name,email} in SSM
        (same params the EC2 agent runtime reads), NOT from a
        GHA repo variable. Pin the SSM-fetch shape so the
        audit-trail identity is sourced from a single
        operator-managed location.
        """
        m = re.search(
            r"(?ms)- name: Bump version in source.*?run: \|\n(?P<body>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # Collapse the YAML continuation-indent (the long
        # aws-cli lines wrap with `\` at the YAML column, so the
        # next line starts with the same 10-space indent) into a
        # single space. Without this, a contiguously-keyed
        # assertIn against a single-line aws-cli invocation
        # would fail because the args are split across lines
        # with double-space glue.
        flat = re.sub(r"\\\n          ", " ", body)
        flat = re.sub(r"  +", " ", flat)
        self.assertIn(
            'aws ssm get-parameter --name "/blitzlog/users/${OWNER_LOGIN}/git-author/name"',
            flat,
            "Bump step must read git author name from "
            "/blitzlog/users/${OWNER_LOGIN}/git-author/name in SSM",
        )
        self.assertIn(
            'aws ssm get-parameter --name "/blitzlog/users/${OWNER_LOGIN}/git-author/email"',
            flat,
            "Bump step must read git author email from "
            "/blitzlog/users/${OWNER_LOGIN}/git-author/email in SSM",
        )
        self.assertIn(
            'git config user.name "${GIT_AUTHOR_NAME}"',
            body,
            "Bump step must use the SSM-fetched GIT_AUTHOR_NAME for the commit",
        )
        self.assertIn(
            'git config user.email "${GIT_AUTHOR_EMAIL}"',
            body,
            "Bump step must use the SSM-fetched GIT_AUTHOR_EMAIL for the commit",
        )

    def test_bump_step_uses_owner_login_repo_var(self):
        """The Bump step identifies the pool to read git-author
        params from via `vars.OWNER_LOGIN`. The deploy-role's
        SSMGitAuthorIdentityRead grant (in
        infra/aws/bootstrap/deploy-role.tf) targets the same
        /blitzlog/users/*/git-author/* subtree the packer role
        needs to read. OWNER_LOGIN is the only new repo variable
        the operator must set — terraform-apply-dev.yml doesn't
        need any git-identity plumbing.
        """
        m = re.search(
            r"(?ms)- name: Bump version in source.*?env:\n(?P<env>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(m, "Bump step must have an env block")
        self.assertIn(
            "OWNER_LOGIN: ${{ vars.OWNER_LOGIN }}",
            m.group("env"),
            "Bump step env must source OWNER_LOGIN from vars.OWNER_LOGIN",
        )

    def test_bump_step_fails_loud_when_ssm_param_missing(self):
        """When /blitzlog/users/<OWNER_LOGIN>/git-author/{name,email}
        isn't set in SSM (operator hasn't run `terraform apply`
        in infra/aws/user-pool, or the user-pool stack is stale),
        the Bump step must abort with a clear setup error
        rather than land the commit under a fictional identity
        (the runner hostname). The `FATAL:` line and the
        `cd infra/aws/user-pool && terraform apply` hint are the
        contract.
        """
        m = re.search(
            r"(?ms)- name: Bump version in source.*?run: \|\n(?P<body>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        self.assertIn(
            "FATAL:", body, "Bump step must emit a FATAL: line on missing SSM params"
        )
        self.assertIn(
            "terraform apply",
            body,
            "Bump step's FATAL hint must point the operator at `terraform apply` "
            "in infra/aws/user-pool (the single source of truth for the identity)",
        )

    def test_release_workflow_does_not_use_gha_git_author_vars(self):
        """Issue #119: the GHA worker identity is sourced from SSM
        (per the test_bump_step_reads_git_identity_from_ssm
        contract), not from a GHA repo variable like
        `vars.GIT_AUTHOR_NAME` / `vars.GIT_AUTHOR_EMAIL`. The
        release.yml contract has no `vars.GIT_AUTHOR_*` references
        anywhere — keeping the operator setup in terraform
        (infra/aws/user-pool/terraform.tfvars) rather than scattered
        between terraform and `gh variable set` calls.
        """
        self.assertNotIn(
            "vars.GIT_AUTHOR_NAME",
            self.text,
            "release.yml must not read vars.GIT_AUTHOR_NAME — the "
            "identity is sourced from SSM (issue #119)",
        )
        self.assertNotIn(
            "vars.GIT_AUTHOR_EMAIL",
            self.text,
            "release.yml must not read vars.GIT_AUTHOR_EMAIL — the "
            "identity is sourced from SSM (issue #119)",
        )

    def test_bump_step_falls_back_to_release_bot_when_owner_login_unset(self):
        """When `vars.OWNER_LOGIN` is unset the Bump step must
        fall back to the historical `release-bot` identity
        (issue #119 legacy carve-out) so the canonical release
        pipeline works on a repo that hasn't yet provisioned a
        user-pool stack. The strict fail-loud from PR #128 broke
        release #31 on main; this is the relaxation that unblocks
        it without sacrificing the operator-managed-identity path
        (which still triggers when OWNER_LOGIN is set).

        Regression guard: a future refactor that drops the
        fallback will surface here, not in a 17-minute release
        run on main.
        """
        m = re.search(
            r"(?ms)- name: Bump version in source.*?run: \|\n(?P<body>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The fallback branch must be guarded by a string-empty
        # OWNER_LOGIN test (not a numeric / a different var).
        self.assertRegex(
            body,
            r"if \[ -n \"\$\{OWNER_LOGIN:-?\}\" \]",
            "Bump step's operator-identity path must be guarded by "
            '[ -n "${OWNER_LOGIN}" ] (so the empty-string unset '
            "case falls through to the release-bot default).",
        )
        # The else branch must set the historical identity verbatim.
        self.assertIn(
            'GIT_AUTHOR_NAME="release-bot"',
            body,
            "Bump step's fallback must use the historical "
            "'release-bot' name (matches the pre-#119 Bump step "
            "verbatim so any reviewer can map the Bump commit to a "
            "stable bot identity).",
        )
        self.assertIn(
            'GIT_AUTHOR_EMAIL="release-bot@users.noreply.github.com"',
            body,
            "Bump step's fallback must use the historical "
            "'release-bot@users.noreply.github.com' email.",
        )
        # The fallback path is a WARN, not a FATAL — the canonical
        # release pipeline must not be blocked by an unset
        # OWNER_LOGIN. Operators who want the strict path opt in
        # by setting the var.
        self.assertIn(
            "WARN: vars.OWNER_LOGIN is unset",
            body,
            "Bump step's fallback must log a WARN (not FATAL) when "
            "OWNER_LOGIN is unset so the canonical release pipeline "
            "keeps working without operator setup. The migration "
            "path (set OWNER_LOGIN + run infra/aws/user-pool apply) is "
            "documented in the WARN line.",
        )

    def test_bump_step_still_fails_loud_when_ssm_param_missing(self):
        """The strict-FATAL branch must still trigger when
        OWNER_LOGIN is set but the SSM git-author params are
        missing — that's the operator-actionable misconfiguration.
        The fix relaxes the OWNER_LOGIN-unset case to a WARN,
        NOT the SSM-missing case. Pin the SSM-missing contract.
        """
        m = re.search(
            r"(?ms)- name: Bump version in source.*?run: \|\n(?P<body>(?:          .*\n)+)",
            self.text,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The SSM-missing case is still a fatal with a
        # `terraform apply` hint.
        self.assertIn(
            "FATAL: /blitzlog/users/${OWNER_LOGIN}/git-author",
            body,
            "Bump step must still FATAL when OWNER_LOGIN is set but "
            "the SSM git-author params are missing (the operator-"
            "actionable misconfiguration).",
        )
        self.assertIn(
            "terraform apply",
            body,
            "Bump step's SSM-missing FATAL hint must still point the "
            "operator at `terraform apply` in infra/aws/user-pool.",
        )

    def test_ref_gate_mode_release_on_main(self):
        """Issue #131: BUILD_REF=main with no open PR must produce
        MODE=release (canonical release path). Pin the case branch
        + the absence-of-PR -> release fallback.
        """
        # The Detect step must have a `case "$BUILD_REF"` (or
        # equivalent shell-switch) that explicitly enumerates
        # `main` -> release.
        m = re.search(
            r"(?ms)id: gate.*?run: \|\n(?P<body>(?:        .*\n)+)",
            self.gate,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The case statement must be present.
        self.assertRegex(
            body,
            r'case\s+"\$BUILD_REF"\s+in',
            "Detect step must dispatch on BUILD_REF via a `case` "
            "statement (the ref-gate is the primary safety mechanism).",
        )
        # The `main` case must set MODE=release when there's no PR
        # (canonical release path). The contract is the literal
        # `main)` token followed (across the if/else block) by
        # `MODE=release`. Use [\s\S] to span newlines (assertRegex
        # uses re.search which is single-line by default).
        self.assertRegex(
            body,
            r"main\)[\s\S]*?Canonical release path[\s\S]*?MODE=release",
            "The `main` case branch must set MODE=release when no PR "
            "is open (canonical release path).",
        )

    def test_ref_gate_mode_pr_test_on_main_with_open_pr(self):
        """Issue #131: BUILD_REF=main with an open PR must produce
        MODE=pr-test (the operator is testing a PR against the main
        tip — same behavior as before the ref-gate, just expressed
        via the new `case` statement).
        """
        m = re.search(
            r"(?ms)id: gate.*?run: \|\n(?P<body>(?:        .*\n)+)",
            self.gate,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The `main` case must downgrade to pr-test when an open PR
        # exists for the dispatched ref.
        self.assertRegex(
            body,
            r"main\)[\s\S]*?if \[ -n \"\$PR_NUMBER\" \]; then\s*\n\s*MODE=pr-test",
            "The `main` case must set MODE=pr-test when an open PR "
            "exists for BUILD_REF=main (downgrade to PR-test, not "
            "release-on-PR-head which would deploy that PR's code "
            "to prod).",
        )

    def test_ref_gate_mode_release_on_release_branch(self):
        """Issue #131: BUILD_REF=release/* must produce MODE=release
        (the fallback release-branch path used when direct push
        to main fails — the Bump step's `gh pr create` flow
        creates these branches).
        """
        m = re.search(
            r"(?ms)id: gate.*?run: \|\n(?P<body>(?:        .*\n)+)",
            self.gate,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The `release/*` case must set MODE=release.
        self.assertRegex(
            body,
            r"release/\*\)[\s\S]*?MODE=release",
            "The `release/*` case branch must set MODE=release "
            "(fallback release-branch path for when direct push "
            "to main fails).",
        )

    def test_ref_gate_mode_pr_test_on_feature_branch_with_pr(self):
        """Issue #131: BUILD_REF=feature/foo (or any other non-release
        ref) with an open PR must produce MODE=pr-test. The
        pr-test image goes to /blitzlog/dev/agent-ami-id-docker-ubuntu
        (no prod apply, no tag, no version bump).
        """
        m = re.search(
            r"(?ms)id: gate.*?run: \|\n(?P<body>(?:        .*\n)+)",
            self.gate,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The catch-all `*)` case must downgrade to pr-test when
        # an open PR exists.
        self.assertRegex(
            body,
            r"\)[\s\S]*?#?\s*Any other ref[\s\S]*?if \[ -n \"\$PR_NUMBER\" \]; then\s*\n\s*MODE=pr-test",
            "The catch-all case branch must set MODE=pr-test when "
            "an open PR exists on a non-release ref (the pr-test "
            "image path).",
        )

    def test_ref_gate_fatal_on_feature_branch_without_pr(self):
        """Issue #131: BUILD_REF=feature/foo (or any other non-release
        ref) WITHOUT an open PR must abort the workflow with a clear
        FATAL message. This is the regression guard for release
        #32 (where dispatching on a feature branch without an open
        PR silently fell into release mode and deployed to prod).
        """
        m = re.search(
            r"(?ms)id: gate.*?run: \|\n(?P<body>(?:        .*\n)+)",
            self.gate,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The catch-all `*)` case must exit 1 when no PR is open.
        # The exit must be guarded by an `if [ -n "$PR_NUMBER" ];
        # ...; else; exit 1` pattern (the PR-empty branch).
        self.assertRegex(
            body,
            r"if \[ -n \"\$PR_NUMBER\" \]; then\s*\n\s*MODE=pr-test\s*\n\s*else\s*\n\s*echo \"FATAL",
            "The catch-all case branch must exit 1 with a FATAL "
            "message when no open PR exists on a non-release ref "
            "(the regression guard for issue #131).",
        )
        # The FATAL message must be operator-actionable: it must
        # mention the allowed release refs (main, release/*) and
        # the migration paths (open a PR, dispatch from main).
        self.assertIn(
            "Allowed release refs: 'main'",
            body,
            "FATAL message must enumerate the allowed release refs "
            "(main, release/*) so the operator knows where to dispatch.",
        )
        self.assertIn(
            "issue #131",
            body,
            "FATAL message must reference issue #131 (the audit-trail "
            "for why this gate exists).",
        )

    def test_pr_list_uses_exact_match_not_head_filter(self):
        """Issue #131: the `gh pr list` call must use the
        exact-match `... | jq select(.headRefName == $r) | .number`
        form, not the broken `--head "$ref"` filter. The `--head`
        form has a known prefix-collision failure mode (Gemini
        analysis, 2026-10-12): it performs a `startsWith`-style
        match and silently returns empty for fork PRs.

        Regression guard for release #32: the bad run had an open
        PR on the dispatched ref, but `gh pr list --head` returned
        empty, so mode silently fell into release and deployed to
        prod. The `gh pr list --json | jq select` form below does
        an exact-string match on `headRefName` and is the safe
        replacement.

        The pipe shape (NOT `--jq --arg r` inside `gh pr list`)
        is pinned by `test_pr_list_pipes_to_jq_not_uses_gh_arg`.
        """
        m = re.search(
            r"(?ms)id: gate.*?run: \|\n(?P<body>(?:        .*\n)+)",
            self.gate,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The exact-match jq form must be present. Match
        # across the bash line-continuation (backslash +
        # newline) by allowing arbitrary whitespace between
        # `gh pr list --state open` and `--json number,headRefName`.
        self.assertRegex(
            body,
            r"gh pr list --state open[\s\S]*?--json number,headRefName",
            "Detect step must use `gh pr list --json number,headRefName` "
            "for the exact-match form (instead of `--head` which has a "
            "known prefix-collision failure mode).",
        )
        # The jq `select(.headRefName == $r)` form must be present
        # (the exact-string match). Match across whitespace.
        # Assert it appears AFTER the `gh pr list` pipe (i.e.
        # `gh ... | jq ...`) — `assertNotIn` for `--head` doesn't
        # catch the broken `--arg`-inside-`gh` form.
        self.assertRegex(
            body,
            r"\|[\s\S]*?jq[\s\S]*?select\(\.headRefName == \$r\)",
            "Detect step must filter with `jq select(.headRefName == $r)` "
            "AFTER a `|` from `gh pr list` (the pipe-to-jq form). "
            "The broken `--jq --arg r ...` shape (where `--arg` "
            "stays inside `gh pr list`) would NOT match this regex "
            "because the `|` must come before `jq`.",
        )
        # The broken `--head` filter must be GONE.
        self.assertNotIn(
            '--head "$BUILD_REF"',
            body,
            'Detect step must NOT use `gh pr list --head "$BUILD_REF"` '
            "anymore — that filter has a known prefix-collision failure "
            "mode (issue #131).",
        )
        # Defensive: also assert there's no `--head` form left at
        # all in the Detect step. (Future refactors that reintroduce
        # it will fail this test.)
        self.assertNotRegex(
            body,
            r"--head\s+\"\$\{\{\s*env\.BUILD_REF\s*\}\}\"",
            'Detect step must not use any `--head "$BUILD_REF"` '
            "form (exact-string match is the only safe contract).",
        )

    def test_pr_list_pipes_to_jq_not_uses_gh_arg(self):
        """Issue #131: the PR query must pipe `gh pr list` output to
        `jq --arg`, NOT pass `--arg` to `gh` (which doesn't accept
        it as a flag and errors with `unknown arguments ["r" ...]`).

        Regression guard for run #38261612554 (Oct 12 14:15 UTC):
        the original PR #132 implementation had
        `gh pr list --json ... --jq --arg r "$BUILD_REF" EXPR`,
        but `--arg` is a `jq` flag, not a `gh` flag. The broken
        call produced a cobra error, `PR_NUMBER` ended up empty
        (after the `|| true` swallow), the ref-gate's catch-all
        `*)` case correctly emitted the FATAL — but the
        triggering condition was the broken PR query, not the
        actual "no open PR" detection. Fix: pipe the JSON
        output to a real `jq --arg r` invocation.

        The ref-gate contract is sound; this is purely a
        `gh`/`jq` flag-routing bug.
        """
        m = re.search(
            r"(?ms)id: gate.*?run: \|\n(?P<body>(?:        .*\n)+)",
            self.gate,
        )
        self.assertIsNotNone(m)
        body = m.group("body")
        # The Detect step must use the pipe-to-jq form
        # (`gh pr list ... | jq --arg r "$BUILD_REF" EXPR`).
        # The pipe and the `jq --arg r` must appear in that
        # order after the `gh pr list` call.
        self.assertRegex(
            body,
            r"gh pr list[\s\S]*?\|\s*jq --arg r",
            "Detect step must pipe `gh pr list` output to "
            '`jq --arg r "$BUILD_REF"` (NOT pass `--arg` to `gh` '
            "directly, which errors with 'unknown arguments' "
            "— issue #131).",
        )
        # Defensive: the broken `--arg` inside `gh pr list`
        # must be GONE. This is the exact shape that produced
        # the cobra error in run #38261612554.
        self.assertNotRegex(
            body,
            r"gh pr list[\s\S]*?--jq\s+--arg r",
            "Detect step must NOT have `--jq --arg r ...` after "
            "`gh pr list` — `--arg` is a jq flag, not a gh flag. "
            "Use `gh pr list ... | jq --arg r ...` instead (issue #131).",
        )

    def test_bump_step_does_not_push_in_pr_test_mode(self):
        """Issue #131: the Bump step's `git push origin "$BUILD_REF"`
        must never run in pr-test mode (pr-test must not push
        back to the dispatch ref, otherwise the Bump step's
        `chore(release): vX.Y.Z` commit gets stranded on a side
        branch — see release #32 where the `a7c03e6` v0.4.0 Bump
        commit landed on `fix/issue-128-release-bump-fallback`
        and was never reachable from main).

        The step-level `if: needs.build-image.outputs.mode == 'release'`
        guard is the contract. With the ref-gate in place, the
        only way to reach `MODE=release` is via `main` or
        `release/*`, so the push is only ever to a known-safe ref.
        """
        m = re.search(
            r"(?ms)- name: Bump version in source.*?(?=- name:|\Z)",
            self.text,
        )
        self.assertIsNotNone(
            m,
            "release.yml must have a 'Bump version in source' step",
        )
        bump_step = m.group(0)
        # The step must have `if: needs.build-image.outputs.mode == 'release'`
        # (the Bump step only runs in release mode, never in pr-test).
        self.assertRegex(
            bump_step,
            r"if:\s*needs\.build-image\.outputs\.mode == 'release'",
            "Bump step must be gated on `if: needs.build-image.outputs.mode "
            "== 'release'` so it never runs in pr-test mode (which would "
            "push a version bump commit to a feature branch — the "
            "release #32 regression).",
        )
        # The step name must signal the gating (the "(release only)"
        # suffix is a smell-test for future readers).
        self.assertIn(
            "(release only)",
            bump_step,
            "Bump step name must include '(release only)' to make "
            "the gating visible at a glance.",
        )


class TestDockerImagesWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOCKER_IMAGES_YML.read_text()
        cls.on_block = _section(cls.text, "on")
        cls.permissions_block = _section(cls.text, "permissions")

    def test_pr_trigger_present(self):
        """docker-images.yml MUST still build on pull_request.

        PR-time validation (size gate + smoke test) is the whole point
        of this workflow; if it loses the PR trigger, broken images
        ship to releases.
        """
        self.assertRegex(
            self.on_block,
            r"(?m)^\s+pull_request:\s*$",
            "docker-images.yml must still trigger on pull_request",
        )

    def test_no_push_to_main_trigger(self):
        """docker-images.yml MUST NOT trigger on push to main.

        Push-to-main builds are handled by release.yml on tag push.
        Keeping a push-to-main trigger here would double-publish every
        merge (once here, once via the release tag). Specifically:
        there must be no `push:` block under `on:` whose sub-keys
        include `branches: [main]`. (pull_request's `branches: [main]`
        is the PR validation path and must stay.)
        """
        self.assertNotRegex(
            self.on_block,
            r"(?m)^\s+push:\s*\n(?:\s+\S.*\n)*?\s+branches:\s*\[main\]",
            "docker-images.yml must not have a `push:` block with branches: [main]",
        )

    def test_has_workflow_dispatch_trigger_with_image_tag_input(self):
        """docker-images.yml MUST have a `workflow_dispatch` trigger
        with an `image_tag` input.

        Operators use the manual dispatcher to push an agent image
        under a custom tag (e.g. ``pr-100-final``) so Packer can pull
        it during a dev-AMI bake. release.yml covers release
        publishing; this dispatcher covers ad-hoc PR image testing.
        Both publish paths coexist deliberately.
        """
        self.assertIn(
            "workflow_dispatch",
            self.text,
            "docker-images.yml must have a workflow_dispatch trigger",
        )
        self.assertRegex(
            self.text,
            r"(?ms)^  workflow_dispatch:.*?inputs:.*?image_tag:",
            "docker-images.yml's workflow_dispatch must declare an `image_tag` input",
        )

    def test_has_packages_write_permission(self):
        """docker-images.yml MUST request `packages: write` so the
        manual-dispatch step can push the agent image to GHCR."""
        self.assertRegex(
            self.permissions_block,
            r"(?m)^\s+packages:\s+write\s*$",
            "docker-images.yml must request packages: write (needed for the manual-dispatch push)",
        )

    def test_manual_dispatch_logs_into_ghcr(self):
        """docker-images.yml MUST log into GHCR on the non-PR path so
        buildx can push to a private package."""
        self.assertRegex(
            self.text,
            r"(?ms)^\s+- name: Login to GHCR\s*\n"
            r"\s+if: github\.event_name != 'pull_request'\s*\n"
            r"\s+uses: docker/login-action@v\d+",
            "docker-images.yml must log into GHCR on the non-PR path (workflow_dispatch / push)",
        )


class TestAlicloudProviderDispatch(unittest.TestCase):
    """Regression guards for the BLITZLOG_PROVIDER dispatch in
    ``release.yml`` (issue #126).

    Most of the dispatch shape is asserted in
    ``test_terraform_env_isolation.py::TestAlicloudProviderDispatch``
    (where the cross-file invariants live). This class covers the
    additional shape that lives specifically in release.yml:

    - the `Validate provider` step explicitly fails fast when
      BLITZLOG_PROVIDER=alicloud (Packer is AWS-only in this PR).
    - the `Render TF_VAR_* env from SSM` step is gated on
      `BLITZLOG_PROVIDER == 'aws'` so it doesn't run on the
      Alicloud path.
    - the `terraform plan` step runs bare — the values arrive as
      TF_VAR_* from the render steps, and an operator's local
      `terraform.tfvars` is auto-loaded by Terraform.
    """

    @classmethod
    def setUpClass(cls):
        cls.text = RELEASE_YML.read_text()

    def test_validate_provider_step_present(self):
        """The deploy job must include a Validate provider step.

        Issue #125: the Alicloud deploy is now IMPLEMENTED, so the
        step no longer refuses it outright — it refuses it unless the
        operator has explicitly opted in via the ENABLE_ALICLOUD_DEPLOY
        repo variable. The refusal is still a hard stop with an
        actionable message.
        """
        self.assertRegex(
            self.text,
            r"(?ms)^\s+- name: Validate provider\s*\n"
            r"\s+env:\s*\n"
            r"\s+BLITZLOG_PROVIDER:.*\$\{\{ env\.BLITZLOG_PROVIDER \}\}",
            "release.yml must include a 'Validate provider' step that reads "
            "env.BLITZLOG_PROVIDER",
        )
        self.assertIn(
            "FATAL: the Alicloud deploy is gated off.",
            self.text,
            "release.yml must fail fast when BLITZLOG_PROVIDER=alicloud and "
            "the deploy is not enabled",
        )
        self.assertIn(
            "unset vars.BLITZLOG_PROVIDER",
            self.text,
            "the alicloud guard must tell the operator how to return to a "
            "supported state, not just that it failed",
        )

    def test_alicloud_deploy_is_opt_in(self):
        """Issue #125: the Alicloud deploy must be gated on the
        ENABLE_ALICLOUD_DEPLOY repo variable.

        The Alicloud path reaches a REAL account. A stray
        vars.BLITZLOG_PROVIDER=alicloud must not apply to it by
        accident — so the gate is an exact `== 'true'` comparison on
        an unset-by-default repo variable.
        """
        import yaml

        wf = yaml.safe_load(self.text)
        deploy = wf["jobs"]["deploy"]
        step = next(s for s in deploy["steps"] if s.get("name") == "Validate provider")
        env = step.get("env", {})
        self.assertEqual(
            env.get("ENABLE_ALICLOUD_DEPLOY"),
            "${{ vars.ENABLE_ALICLOUD_DEPLOY }}",
            "the Validate provider step must read the ENABLE_ALICLOUD_DEPLOY "
            "repo variable",
        )
        self.assertIn(
            'if [ "${ENABLE_ALICLOUD_DEPLOY:-}" != "true" ]; then',
            step.get("run", ""),
            "the gate must be an exact == 'true' comparison so an unset "
            "variable defaults to disabled",
        )
        self.assertIn(
            "gh variable set ENABLE_ALICLOUD_DEPLOY --body true",
            step.get("run", ""),
            "the refusal must tell the operator how to enable it",
        )

    def test_detect_step_does_not_reference_gate_shell_vars(self):
        """The Detect step must not emit `$MODE` / `$PR_NUMBER`.

        Issue #126/#155 extracted the ref-gate into a composite action. That
        removed the `case "$BUILD_REF"` block which was the only thing
        assigning MODE and PR_NUMBER in the Detect step's shell, but the
        trailing output-echoes of those two survived. The step runs under
        `set -euo pipefail`, so `-u` turned the reference into "unbound
        variable" and failed the whole release job — before any image or AMI
        was built. Every CI check passed because CI lints the file but never
        executes the job.

        The gate writes mode / pr_number / blitzlog_env itself, so any
        reference to those bare variables in the Detect step is a bug.

        Parses the YAML rather than regexing indentation: a
        `(?:          .*\n)+` capture runs past the step, because every
        later line in the job is indented the same width.
        """
        import yaml

        wf = yaml.safe_load(self.text)
        # Since issue #202 the Detect step lives in the `build-image`
        # job — the job that runs the ref-gate and publishes the mode.
        detect = next(
            st
            for st in wf["jobs"]["build-image"]["steps"]
            if st.get("name") == "Detect mode and bump type"
        )
        body = detect["run"]
        # Strip comments: the note above the remaining echoes names the
        # variables, and matching that would be a false positive.
        body = "\n".join(
            ln for ln in body.splitlines() if not ln.lstrip().startswith("#")
        )

        for var in ("MODE", "PR_NUMBER"):
            # Both `$VAR` and `${VAR}` forms — the original regression was
            # the bare `echo "mode=$MODE"` shape.
            self.assertNotRegex(
                body,
                rf'echo\s+"[^"]*(?:\${{{var}}}\s*|\${var}\b)',
                f"the Detect step must not emit ${{{var}}} — that shell "
                f"variable no longer exists after the ref-gate extraction, "
                f"and `set -u` turns the reference into a hard failure",
            )
            # Nor assign it: that would be a silent second source of truth
            # competing with the gate.
            self.assertNotRegex(
                body,
                rf"^\s*{var}=",
                f"the Detect step must not assign {var} itself; the "
                f"ref-gate action is the single source of truth",
            )

        # The gate's outputs must still be bound onto the right keys.
        for out in ("mode", "pr_number", "blitzlog_env"):
            self.assertIn(
                f'echo "{out}=${{{{ steps.ref-gate.outputs.{out} }}}}"',
                body,
                f"the Detect step must re-bind the ref-gate's {out} output "
                f"onto $GITHUB_OUTPUT",
            )

    def test_ssm_render_step_gated_to_aws(self):
        """The 'Render TF_VAR_* env from SSM' step must be gated on
        `BLITZLOG_PROVIDER == 'aws'` so it doesn't run on the
        Alicloud path.
        """
        # Find the step's `if:` clause by looking at the line right
        # after the step name. We accept either a same-line
        # `if:` or a block-style `if:` on the next line.
        self.assertRegex(
            self.text,
            r"(?ms)Render TF_VAR_\* env from SSM\s*\n"
            r"\s+if: env\.BLITZLOG_PROVIDER == 'aws'",
            "release.yml must gate 'Render TF_VAR_* env from SSM' on "
            "BLITZLOG_PROVIDER == 'aws' so the step doesn't run for Alicloud",
        )

    def test_terraform_plan_runs_without_a_var_file(self):
        """The `terraform plan` step must NOT pass a `-var-file`.

        Issue #126 made it unconditional and FATAL'd when the file was
        absent — which is ALWAYS the case in CI (`*.tfvars` is
        gitignored). The values arrive as TF_VAR_* from the render
        steps instead, and an operator's local `terraform.tfvars` is
        auto-loaded by Terraform from the stack directory.
        """
        plan_block_match = re.search(
            r"(?ms)- name: terraform plan\b.*?(?=\n\s*-\s|\Z)", self.text
        )
        self.assertIsNotNone(
            plan_block_match,
            "release.yml must have a 'terraform plan' step",
        )
        plan_block = plan_block_match.group(0)
        self.assertNotIn(
            "-var-file=",
            plan_block,
            "terraform plan step must not pass a -var-file — in CI the "
            "file is always missing (it is gitignored) and the values "
            "come from the render steps",
        )
        self.assertIn(
            "terraform plan -no-color -input=false -out=tfplan",
            plan_block,
            "terraform plan step must run bare",
        )

    def test_terraform_init_switches_backend_by_provider(self):
        """The `terraform init` step must switch between S3 (AWS)
        and OSS (Alicloud) backends based on BLITZLOG_PROVIDER.

        Issue #125: the Alicloud branch's region is now a VARIABLE
        (`${ALICLOUD_REGION}`), not a literal — the default is
        cn-hongkong, the region the real state bucket lives in, but
        an operator with a bucket elsewhere needs to be able to
        override it.
        """
        self.assertIn(
            "TF_BACKEND_BUCKET_OSS",
            self.text,
            "release.yml terraform init must reference TF_BACKEND_BUCKET_OSS "
            "for the Alicloud path",
        )
        # The init step has both branches. We don't regex-match the
        # full step body (the heredoc-style commands make that
        # brittle); we just check the two key flags are referenced.
        self.assertIn(
            "region=ap-east-1",
            self.text,
            "release.yml terraform init must use region=ap-east-1 for the AWS S3 backend",
        )
        self.assertIn(
            '-backend-config="region=${ALICLOUD_REGION}"',
            self.text,
            "release.yml terraform init must pass the Alicloud region as a "
            "variable — the OSS backend's region MUST match the bucket's",
        )

    def test_alicloud_backend_defaults_match_the_real_bucket(self):
        """Issue #125: the previous Alicloud defaults named a bucket
        that does not exist (`gwc-infra-tfstate`, no hyphen) in a
        region that is not the bucket's (`cn-hangzhou`).

        An OSS bucket name is globally unique but its REGION is not,
        so a region mismatch fails with "Authorization header is
        invalid" rather than a clear "no such bucket" — which is
        exactly the confusion this pins down.
        """
        import yaml

        wf = yaml.safe_load(self.text)
        deploy = wf["jobs"]["deploy"]
        init_step = next(
            s for s in deploy["steps"] if s.get("name") == "terraform init"
        )
        env = init_step.get("env", {})

        self.assertEqual(
            env.get("TF_BACKEND_BUCKET_OSS"),
            "${{ vars.TF_BACKEND_BUCKET_OSS || 'gwc-infra-tf-state' }}",
            "the Alicloud state bucket default must be the REAL bucket "
            "name (hyphenated), matching infra/alicloud/bootstrap/"
            "bootstrap-backend.hcl",
        )
        self.assertEqual(
            env.get("ALICLOUD_REGION"),
            "${{ vars.ALICLOUD_REGION || 'cn-hongkong' }}",
            "the Alicloud region default must be cn-hongkong — the region "
            "the state bucket actually lives in",
        )

    def test_no_alicloud_stack_still_says_cn_hangzhou(self):
        """The region default must be consistent across the whole
        Alicloud tree — a stack in cn-hangzhou writing to a
        cn-hongkong bucket fails the same way the backend did."""
        for path in (
            REPO_ROOT / "infra" / "alicloud" / "bootstrap" / "variables.tf",
            REPO_ROOT / "infra" / "alicloud" / "dev" / "variables.tf",
            REPO_ROOT / "infra" / "alicloud" / "prod" / "variables.tf",
        ):
            text = path.read_text()
            self.assertIn(
                'default     = "cn-hongkong"',
                text,
                f"{path} must default alicloud_region to cn-hongkong",
            )
            self.assertNotIn(
                "cn-hangzhou",
                text,
                f"{path} still mentions cn-hangzhou — the Alicloud "
                "region defaults must be consistent",
            )


class TestAlicloudPackerJob(unittest.TestCase):
    """Issue #125: release.yml grows an `alicloud-packer` job that
    bakes the Alicloud ECS image and publishes its id to the OOS
    Parameter Store.

    The job is gated off by default (the `ENABLE_ALICLOUD_BAKE` repo
    variable) so it cannot fire before the Alicloud Packer role is
    provisioned.
    """

    @classmethod
    def setUpClass(cls):
        cls.text = RELEASE_YML.read_text()
        import yaml

        cls.wf = yaml.safe_load(cls.text)
        cls.job = cls.wf["jobs"]["alicloud-packer"]

    def test_job_exists(self):
        self.assertIn(
            "alicloud-packer",
            self.wf["jobs"],
            "release.yml must have an alicloud-packer job",
        )

    def test_job_is_gated_off_by_default(self):
        """An unset repo variable must mean 'never runs'. The bake
        needs the Alicloud Packer role, which is provisioned
        separately — an ungated job would fail the whole release."""
        self.assertIn(
            "vars.ENABLE_ALICLOUD_BAKE",
            str(self.job.get("if", "")),
            "the alicloud-packer job must be gated on the "
            "ENABLE_ALICLOUD_BAKE repo variable; unset means off",
        )
        self.assertEqual(
            str(self.job.get("if", "")).strip(),
            "${{ vars.ENABLE_ALICLOUD_BAKE == 'true' }}",
            "the gate must be an exact == 'true' comparison so an unset "
            "variable defaults to disabled",
        )

    def test_job_needs_the_build_image_job(self):
        """The bake PULLS the agent image from ghcr.io, and the
        `build-image` job is what pushes it. Running the bake first would
        bake the previous image.

        Since issue #202 the dependency is on `build-image` — NOT on
        the `release` job. That is what makes the two bakes parallel:
        the Alicloud bake no longer waits for the AWS bake to finish.
        The dependency also hands the job the agent image tag (the
        `build-image` job's output), so the tag formula is shared with
        the AWS leg by construction and cannot drift."""
        self.assertEqual(
            self.job.get("needs"),
            "build-image",
            "the alicloud-packer job must depend on the build-image job — "
            "the bake pulls the agent image that job pushes, and it must "
            "NOT wait for the AWS bake (issue #202)",
        )

    def test_job_does_not_block_the_deploy(self):
        """A failed Alicloud bake must not fail the AWS deploy. The
        Alicloud path degrades to "no baked agent image" (the
        compute provider falls back to the public Ubuntu image), which
        is strictly better than blocking the AWS deploy."""
        deploy_needs = self.wf["jobs"]["deploy"].get("needs")
        needs = (
            [deploy_needs]
            if isinstance(deploy_needs, str)
            else list(deploy_needs or [])
        )
        self.assertNotIn(
            "alicloud-packer",
            needs,
            "the deploy job must not depend on the alicloud-packer job — "
            "an Alicloud bake failure must not block the AWS deploy",
        )

    def test_job_uses_the_alicloud_packer_template(self):
        steps = self.job["steps"]
        names = [s.get("name", "") for s in steps]
        self.assertIn("Packer init", names)
        self.assertIn("Packer build (bake ECS image, publish id to OOS)", names)

        init_step = next(s for s in steps if s.get("name") == "Packer init")
        self.assertEqual(
            init_step.get("working-directory"),
            "infra/alicloud/packer",
            "the Alicloud bake must use the Alicloud Packer tree",
        )
        self.assertIn(
            "agent-ecs-ubuntu.pkr.hcl",
            init_step.get("run", ""),
            "the Alicloud bake must build agent-ecs-ubuntu.pkr.hcl",
        )

    def test_the_build_step_runs_in_the_packer_directory(self):
        """The template path and the manifest are both relative to the
        working directory: the template is `agent-ecs-ubuntu.pkr.hcl`
        and the `manifest` post-processor writes manifest.json into
        the CWD, where the shell-local post-processor reads it back."""
        build_step = next(
            s
            for s in self.job["steps"]
            if s.get("name") == "Packer build (bake ECS image, publish id to OOS)"
        )
        self.assertEqual(
            build_step.get("working-directory"),
            "infra/alicloud/packer",
            "the Alicloud bake must run in the Alicloud Packer tree — the "
            "template path and the manifest it writes are relative to the "
            "working directory",
        )

    def test_job_publishes_to_the_oos_parameter_path(self):
        """The image id must land where the Alicloud compute provider
        reads it: blitzlog/<env>/agent-ami-id-ecs-ubuntu in the OOS
        Parameter Store."""
        build_step = next(
            s
            for s in self.job["steps"]
            if s.get("name") == "Packer build (bake ECS image, publish id to OOS)"
        )
        self.assertIn(
            "agent-ami-id-ecs-ubuntu",
            build_step.get("run", ""),
            "the bake must publish to the Alicloud OOS parameter path",
        )

    def test_job_uses_the_shared_agent_image_tag(self):
        """The tag must come from the build-image job's output — the
        SAME string the AWS leg bakes — or the two legs bake DIFFERENT
        agent images.

        Since issue #202 there is no second copy of the tag formula:
        the tag is computed once (in the `build-image` job) and handed
        over as a job output.
        """
        resolve = next(
            s
            for s in self.job["steps"]
            if s.get("name") == "Resolve Packer vars from mode"
        )
        env = resolve.get("env", {})
        self.assertIn(
            "needs.build-image.outputs.agent_image_tag",
            str(env.get("AGENT_IMAGE_TAG", "")),
            "the tag must come from the build-image job's output, not a "
            "second copy of the formula",
        )
        self.assertIn(
            "needs.build-image.outputs.blitzlog_env",
            str(env.get("BLITZLOG_ENV", "")),
            "the environment must come from the build-image job's ref-gate "
            "output so the two bakes cannot land in different envs",
        )
        # And it must NOT re-derive the version itself.
        self.assertNotIn(
            "NEW_VERSION",
            str(env),
            "the Alicloud bake must not resolve the version itself — the "
            "tag arrives as a job output",
        )

    def test_job_has_oidc_permissions(self):
        permissions = self.job.get("permissions", {})
        self.assertEqual(
            permissions.get("id-token"),
            "write",
            "the job needs id-token: write for the OIDC role assumption",
        )

    def test_job_authenticates_against_the_alicloud_role(self):
        steps = self.job["steps"]
        creds = next(
            (s for s in steps if "credentials" in s.get("name", "").lower()),
            None,
        )
        self.assertIsNotNone(
            creds,
            "the job must have a step that assumes the Alicloud Packer role",
        )
        self.assertIn("blitzlog-packer-build-role", str(creds.get("with", {})))


class TestAlicloudBakeInstallsTheCli(unittest.TestCase):
    """The bake job calls the aliyun CLI to resolve the network and
    the source image — the runner does not have it by default."""

    def test_the_bake_job_installs_the_cli(self):
        text = RELEASE_YML.read_text()
        self.assertIn(
            "aliyun-cli-linux-3.5.4-amd64.tgz",
            text,
            "the Alicloud bake must install the aliyun CLI — the "
            "resolve step calls it and the runner does not have it",
        )


class TestParallelBakes(unittest.TestCase):
    """Issue #202: the image is built ONCE and the AWS and Alicloud
    bakes run in PARALLEL.

    The job graph must read "build → {AWS bake, Alicloud bake}": the
    two bakes consume the same input (the agent image tag) and write to
    different stores (SSM vs OOS), so nothing about the AWS bake has to
    finish before the Alicloud one starts. Serialising them doubled the
    release's wall-clock on every dispatch.
    """

    @classmethod
    def setUpClass(cls):
        import yaml

        cls.wf = yaml.safe_load(RELEASE_YML.read_text())
        cls.jobs = cls.wf["jobs"]

    def _needs(self, job_name):
        needs = self.jobs[job_name].get("needs")
        if needs is None:
            return []
        return [needs] if isinstance(needs, str) else list(needs)

    def test_the_job_graph_is_build_then_two_parallel_bakes(self):
        """Both bakes must depend on the image build, and on nothing
        else that serialises them."""
        self.assertEqual(
            self._needs("aws-packer"),
            ["build-image"],
            "the AWS bake must depend on the image build and nothing else",
        )
        self.assertEqual(
            self._needs("alicloud-packer"),
            ["build-image"],
            "the Alicloud bake must depend on the image build and nothing "
            "else — it must NOT wait for the AWS bake",
        )
        # Neither bake may depend on the other, directly or through a
        # downstream job.
        self.assertNotIn(
            "alicloud-packer",
            self._needs("aws-packer"),
            "the AWS bake must not depend on the Alicloud bake",
        )
        self.assertNotIn(
            "aws-packer",
            self._needs("alicloud-packer"),
            "the Alicloud bake must not depend on the AWS bake",
        )
        for bake in ("aws-packer", "alicloud-packer"):
            for downstream in ("bump-version", "deploy", "tag"):
                self.assertNotIn(
                    downstream,
                    self._needs(bake),
                    f"the {bake} job must not depend on the `{downstream}` job — "
                    "those jobs are downstream of the AWS bake, so depending on "
                    "one would re-serialise the two bakes",
                )

    def test_the_image_build_job_has_no_dependencies(self):
        """The image build is the root of the graph: it must not wait
        for anything, or the bakes inherit that wait."""
        self.assertEqual(
            self._needs("build-image"),
            [],
            "the build-image job must have no `needs` — it is the root " "of the graph",
        )

    def test_a_failed_bake_cannot_publish_a_release(self):
        """The release artifacts (version bump, tag, release asset) must
        NOT be published when a bake failed.

        The bump is computed from the last v* tag, so bumping before the
        AMI bake succeeded would change the base of the next dispatch's
        computation — a re-dispatch after a failed bake would compute a
        DIFFERENT version. The `bump-version` job therefore depends on
        the bake, and a failed bake leaves the run red with no bump, no
        tag and no asset.
        """
        self.assertIn(
            "aws-packer",
            self._needs("bump-version"),
            "the bump job must depend on the AWS bake — a failed bake "
            "must not publish a version bump, a tag or a release asset",
        )
        # A failed bake must not stop the OTHER bake from running: the
        # two are siblings, so neither is in the other's `needs`.
        self.assertNotIn(
            "alicloud-packer",
            self._needs("bump-version"),
            "the bump job must not depend on the Alicloud bake — a "
            "failure there must not block the AWS release",
        )

    def test_the_build_image_job_owns_the_image_push(self):
        """The image push belongs to the build job — the job the bakes
        depend on. A push in a downstream job would race the bakes."""
        names = [s.get("name", "") for s in self.jobs["build-image"]["steps"]]
        self.assertIn(
            "Build and push blitzlog-agent image",
            names,
            "the image push must live in the build-image job",
        )
        for bake in ("aws-packer", "alicloud-packer"):
            bake_names = [s.get("name", "") for s in self.jobs[bake]["steps"]]
            self.assertNotIn(
                "Build and push blitzlog-agent image",
                bake_names,
                f"the {bake} job must not build the image — the build-image "
                "job pushes it, and the bake consumes it",
            )

    def test_the_bakes_publish_to_their_own_stores(self):
        """Each bake publishes its id to its own store: SSM for the AWS
        AMI, OOS for the Alicloud ECS image."""
        aws_resolve = next(
            s
            for s in self.jobs["aws-packer"]["steps"]
            if s.get("name") == "Resolve Packer vars from mode"
        )
        aws_run = str(aws_resolve.get("run", ""))
        for path in (
            "/blitzlog/dev/agent-ami-id-docker-ubuntu",
            "/blitzlog/prod/agent-ami-id-docker-ubuntu",
        ):
            self.assertIn(
                path,
                aws_run,
                f"the AWS bake must publish to the SSM parameter path {path}",
            )
        aws_build = next(
            s
            for s in self.jobs["aws-packer"]["steps"]
            if s.get("name") == "Packer build (bake AMI, publish id to SSM)"
        )
        self.assertIn(
            "steps.packer-vars.outputs.ssm_path",
            str(aws_build.get("run", "")),
            "the AWS bake must report the SSM parameter it published to",
        )
        alicloud_build = next(
            s
            for s in self.jobs["alicloud-packer"]["steps"]
            if s.get("name") == "Packer build (bake ECS image, publish id to OOS)"
        )
        self.assertIn(
            "agent-ami-id-ecs-ubuntu",
            str(alicloud_build.get("run", "")),
            "the Alicloud bake must publish to the OOS parameter path",
        )

    def test_the_bakes_cover_both_environments(self):
        """dev for a pr-test run, prod for a release run — on BOTH
        legs. The packer `environment` variable is what selects the
        store path, so each bake must map the env it was handed."""
        for bake in ("aws-packer", "alicloud-packer"):
            resolve = next(
                s
                for s in self.jobs[bake]["steps"]
                if s.get("name") == "Resolve Packer vars from mode"
            )
            self.assertIn(
                "needs.build-image.outputs.blitzlog_env",
                str(resolve.get("env", {})),
                f"the {bake} job must take its environment from the "
                "build-image job's ref-gate output",
            )
            self.assertIn(
                "dev",
                str(resolve.get("run", "")),
                f"the {bake} job must map the dev environment",
            )
            self.assertIn(
                "prod",
                str(resolve.get("run", "")),
                f"the {bake} job must map the prod environment",
            )

    def test_the_alicloud_bake_still_releases_its_eip_on_failure(self):
        """A failed bake must not leave a billable EIP behind."""
        release_step = next(
            s
            for s in self.jobs["alicloud-packer"]["steps"]
            if s.get("name") == "Release the bake EIP"
        )
        self.assertEqual(
            str(release_step.get("if", "")).strip(),
            "always()",
            "the EIP release step must run on every bake outcome — "
            "otherwise a failed bake leaks a billable EIP",
        )

    def test_the_scrummaster_bake_stays_independent(self):
        """The scrummaster bake bakes a PUBLIC image, not ours, so it
        has nothing to wait for — it stays off the critical path."""
        self.assertEqual(
            self._needs("scrummaster-packer"),
            [],
            "the scrummaster bake must not depend on the image build — "
            "it bakes a different AMI",
        )


class TestDeployBeforeTag(unittest.TestCase):
    """Issue #215: the tag is created only AFTER the deploy, a rejected
    push to `main` fails the run, and a re-dispatch can resume.

    The v0.7.0 drift needed three defects to line up: `main` moved under
    the run (a race — `main` is NOT protected, the push failed with
    `! [rejected] main -> main (fetch first)`), the fallback's
    `gh pr create --label release` failed silently (there is no
    `release` label in this repo), and the Tag step then tagged the
    stranded branch while the deploy applied `main`.
    """

    @classmethod
    def setUpClass(cls):
        import yaml

        cls.text = RELEASE_YML.read_text()
        cls.wf = yaml.safe_load(cls.text)
        cls.jobs = cls.wf["jobs"]

    def _needs(self, job_name):
        needs = self.jobs[job_name].get("needs")
        if needs is None:
            return []
        return [needs] if isinstance(needs, str) else list(needs)

    def _step(self, job, name):
        return next(s for s in self.jobs[job]["steps"] if s.get("name") == name)

    def test_the_graph_is_bump_then_deploy_then_tag(self):
        self.assertEqual(
            self._needs("bump-version"),
            ["build-image", "aws-packer"],
            "the bump job waits for the image build and the AWS bake",
        )
        self.assertEqual(
            sorted(self._needs("deploy")),
            ["aws-packer", "build-image", "bump-version"],
            "the deploy applies the bumped source",
        )
        self.assertEqual(
            sorted(self._needs("tag")),
            ["build-image", "bump-version", "deploy"],
            "the tag job must need the deploy — a tag may only exist for a "
            "release that actually deployed",
        )
        self.assertNotIn(
            "tag",
            self._needs("deploy"),
            "the deploy must not wait for the tag — that would be the old order",
        )

    def test_the_bump_job_neither_tags_nor_publishes_an_asset(self):
        names = [s.get("name") for s in self.jobs["bump-version"]["steps"]]
        for forbidden in ("Tag the release", "Upload Lambda zip to release"):
            self.assertNotIn(
                forbidden,
                names,
                f"the bump job must not run `{forbidden}` — publishing it before "
                "the deploy is exactly what the old order did",
            )

    def test_the_tag_job_is_release_only(self):
        self.assertEqual(
            str(self.jobs["tag"].get("if", "")).strip(),
            "needs.build-image.outputs.mode == 'release'",
            "pr-test never tags: the source is not modified, so there is "
            "nothing to tag",
        )

    def test_a_rejected_push_fails_the_run(self):
        bump = self._step("bump-version", "Bump version in source (release only)")[
            "run"
        ]
        self.assertIn(
            'if git push origin "${{ env.BUILD_REF }}"; then',
            bump,
            "the push must be the gate",
        )
        self.assertRegex(
            bump,
            r"(?ms)if git push origin.*?\belse\b.*?exit 1",
            "a rejected push must exit 1 — the whole run goes red, with no "
            "fallback and no retry",
        )

    def test_a_rejected_push_removes_the_tag_for_that_version(self):
        bump = self._step("bump-version", "Bump version in source (release only)")[
            "run"
        ]
        self.assertIn(
            'git push origin --delete "v${NEW_VERSION}"',
            bump,
            "a failed release must not leave a tag claiming a version that was "
            "never deployed",
        )
        self.assertIn(
            "git merge-base --is-ancestor",
            bump,
            "a tag naming a commit already on the ref is a COMPLETED release — "
            "git-cliff returns the last tag's own version when nothing has "
            "landed since it — so a failed push must not un-publish it",
        )

    def test_the_bump_step_skips_an_empty_commit(self):
        bump = self._step("bump-version", "Bump version in source (release only)")[
            "run"
        ]
        self.assertIn(
            "git diff --cached --quiet",
            bump,
            "a re-dispatch after a failed deploy finds the source already "
            "bumped; an unconditional `git commit` would abort the run with "
            "'nothing to commit'",
        )

    def test_the_tag_step_refuses_to_adopt_a_foreign_tag(self):
        run = self._step("tag", "Tag the release")["run"]
        self.assertIn(
            "git rev-list -n 1",
            run,
            "the tag step must peel the remote tag to its commit before "
            "deciding whether it is ours",
        )
        self.assertIn(
            "FATAL: tag v${NEW_VERSION} already exists",
            run,
            "a tag pointing at a different commit is drift, not a resume — "
            "adopting it would publish a release under someone else's tag",
        )

    def test_the_tag_step_pins_the_commit_the_deploy_applied(self):
        run = self._step("tag", "Tag the release")["run"]
        self.assertIn(
            'BUMP_SHA="${{ needs.bump-version.outputs.bump_sha }}"',
            run,
            "the tag step must compare HEAD against the commit the deploy applied",
        )
        self.assertIn(
            'if [ -z "$BUMP_SHA" ] || [ "$HEAD_SHA" != "$BUMP_SHA" ]',
            run,
            "a missing output would otherwise tag whatever the default ref "
            "happens to be",
        )

    def test_the_tag_step_never_checks_out_a_branch(self):
        run = self._step("tag", "Tag the release")["run"]
        self.assertNotIn(
            "git checkout",
            run,
            "the tag job checks out the bump job's commit; checking out a ref "
            "here is how a tag landed on a branch nobody merged",
        )


if __name__ == "__main__":
    unittest.main()
