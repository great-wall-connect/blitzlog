"""The GitHub token the Packer bakes pull the agent image with.

Packer reads an input variable's value from its own process
environment under the prefix ``PKR_VAR_<name>`` — the upstream docs'
example is ``PKR_VAR_image_id``. There is no ``PACKER_VAR_`` prefix,
and a variable that is merely *set* (not exported) in a sourced file
never reaches Packer's process either.

Both mistakes look the same from the outside: the bake reaches the
image pull with an empty token and dies with

    WARNING: GITHUB_TOKEN not set; pull will likely fail with 'unauthorized'
    Error response from daemon: error from registry: unauthorized

which is exactly what the first local Alicloud bake did — the docs
claimed ``PACKER_VAR_``, and the token file's assignment was never
exported. These tests keep the mechanism documented in one place and
keep the wrong prefix from creeping back in.

The token files themselves (``infra/*/packer/.env``) are gitignored,
so their shape is pinned by the runbook instead: the local bake
instructions have to spell out the exact line the file must carry.
"""

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

ALICLOUD_TEMPLATE = REPO_ROOT / "infra/alicloud/packer/agent-ecs-ubuntu.pkr.hcl"
AWS_TEMPLATE = REPO_ROOT / "infra/aws/packer/agent-docker-ubuntu.pkr.hcl"
ALICLOUD_RUNBOOK = REPO_ROOT / "docs/ALICLOUD_DEPLOY.md"
AWS_PACKER_README = REPO_ROOT / "infra/aws/packer/README.md"

TEMPLATES = [ALICLOUD_TEMPLATE, AWS_TEMPLATE]
INSTRUCTIONS = [ALICLOUD_RUNBOOK, AWS_PACKER_README]


class TestPackerGithubTokenMechanism(unittest.TestCase):
    def test_the_templates_document_the_pkr_var_prefix(self):
        """A reader who only has the template must learn the prefix
        Packer actually reads."""
        for path in TEMPLATES:
            text = path.read_text(encoding="utf-8")
            self.assertIn(
                "PKR_VAR_github_token",
                text,
                f"{path} must name the environment variable the bake's "
                "token is read from",
            )

    def test_the_local_bake_sources_the_token_file(self):
        for path in INSTRUCTIONS:
            text = path.read_text(encoding="utf-8")
            self.assertIn(
                "source .env",
                text,
                f"{path} must tell the operator to source the token file",
            )
            self.assertIn(
                "PKR_VAR_github_token",
                text,
                f"{path} must name the environment variable the token is "
                "exported as",
            )

    def test_the_instructions_show_the_exported_assignment(self):
        """The token file is gitignored, so the runbook is the only
        place that says what the file must contain. It has to show
        the exported form: a bare assignment in a sourced file stays a
        shell variable and never reaches Packer's process."""
        for path in INSTRUCTIONS:
            text = path.read_text(encoding="utf-8")
            self.assertIn(
                "export PKR_VAR_github_token=",
                text,
                f"{path} must show the exported assignment the token file "
                "has to carry",
            )

    def test_nothing_assigns_the_nonexistent_packager_var_prefix(self):
        """PACKER_VAR_ may only appear in a sentence that says it does
        not exist — never as an assignment, which would silently do
        nothing."""
        assignment = re.compile(r"(?:export\s+)?PACKER_VAR_\w*\s*=")
        for path in TEMPLATES + INSTRUCTIONS:
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1
            ):
                self.assertIsNone(
                    assignment.search(line),
                    f"{path}:{lineno} assigns a PACKER_VAR_ variable — "
                    "Packer's prefix is PKR_VAR_",
                )


class TestPackerGithubTokenReachesTheProvisioner(unittest.TestCase):
    """The template's provisioner is what actually logs in to ghcr.io;
    the variable has to be handed to it under the name the bake script
    reads."""

    def test_the_alicloud_provisioner_exports_the_token(self):
        text = ALICLOUD_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn(
            '"GITHUB_TOKEN=${var.github_token}"',
            text,
            "the bake script reads GITHUB_TOKEN from its environment; the "
            "provisioner has to put the token there",
        )

    def test_the_aws_provisioner_exports_the_token(self):
        text = AWS_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn(
            '"GITHUB_TOKEN=${var.github_token}"',
            text,
            "the bake script reads GITHUB_TOKEN from its environment; the "
            "provisioner has to put the token there",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
