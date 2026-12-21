"""Guards for the OOS parameter reads' KMS grants.

OOS implements its *encrypted* parameter kind on top of KMS Secrets
Manager: each encrypted parameter is a KMS secret named
`secret/oos/<parameter path>`, and the API docs require
`kms:GetSecretValue` on that secret. A caller without it gets:

    Kms.SecretFailed / Forbidden.NoPermission
    This operation for acs:kms:<region>:<account>:secret/oos/... is
    not allowed

which the deploy legs read as "the parameter is missing or empty" —
the parameter is there.

The trap this file pins: `kms:Decrypt` is the action for a CMK
(`key/...`), NOT for a secret (`secret/...`). Granting Decrypt on
`secret/oos*` looks right and does nothing.
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_RAM = REPO_ROOT / "infra/alicloud/modules/core/ram.tf"
BOOTSTRAP_DEPLOY = REPO_ROOT / "infra/alicloud/bootstrap/deploy-role.tf"

# The action that unlocks a KMS secret, and the one that unlocks a CMK.
GET_SECRET_VALUE = "kms:GetSecretValue"
DECRYPT = "kms:Decrypt"


def _statements(text: str) -> list[tuple[list[str], list[str]]]:
    """The (actions, resources) pairs of every policy statement.

    The RAM policies in these files are a flat list of statements,
    each with an `Action` list followed by a `Resource` list (or a
    single resource string).
    """
    pairs = []
    for match in re.finditer(r"Action\s*=\s*\[(?P<actions>.*?)\]", text, re.DOTALL):
        actions = re.findall(r'"([^"]+)"', match.group("actions"))
        tail = text[match.end() : match.end() + 2000]
        resource_match = re.search(
            r"""Resource\s*=\s*(?:\[(?P<list>.*?)\]|"(?P<one>[^"]+)")""",
            tail,
            re.DOTALL,
        )
        if resource_match is None:
            continue
        if resource_match.group("list") is not None:
            resources = re.findall(r'"([^"]+)"', resource_match.group("list"))
        else:
            resources = [resource_match.group("one") or ""]
        pairs.append((actions, resources))
    return pairs


class TestAlicloudOosReadersCanDecryptTheServiceKey(unittest.TestCase):
    """Every role that reads an OOS parameter needs
    `kms:GetSecretValue` on the OOS secret."""

    # The roles that read parameters, and where they live.
    ROLES = (
        ("FC execution role", CORE_RAM),
        ("ECS agent role", CORE_RAM),
        ("CI deploy role", BOOTSTRAP_DEPLOY),
    )

    @staticmethod
    def _statements_touching(text: str, resource_prefix: str):
        """The statements that grant access to a matching resource."""
        return [
            (actions, resources)
            for actions, resources in _statements(text)
            if any(resource_prefix in resource for resource in resources)
        ]

    def test_the_oos_secret_grant_is_present(self):
        for name, path in self.ROLES:
            text = path.read_text()
            matching = self._statements_touching(text, "secret/oos")
            self.assertTrue(
                matching,
                f"the {name} must be able to read the OOS secret "
                "(`secret/oos/...`) — without it every parameter read "
                "fails with Kms.SecretFailed",
            )

    def test_the_read_grant_is_get_secret_value(self):
        """`kms:Decrypt` is the action for a CMK (`key/...`), not for
        a secret (`secret/...`) — the two are not interchangeable."""
        for name, path in self.ROLES:
            text = path.read_text()
            for actions, resources in self._statements_touching(text, "secret/oos"):
                if any(
                    action in actions
                    for action in (
                        "kms:CreateSecret",
                        "kms:PutSecretValue",
                        "kms:UpdateSecret",
                        "kms:DeleteSecret",
                    )
                ):
                    # A WRITE (or DELETE) grant is not a read grant —
                    # it is checked by
                    # TestTheFunctionCanWriteItsOosSecrets and
                    # TestTheAgentCanDeleteTheRunToken.
                    continue
                self.assertIn(
                    GET_SECRET_VALUE,
                    actions,
                    f"the {name}'s OOS grant {actions} on {resources} must "
                    f"include {GET_SECRET_VALUE} — {DECRYPT} applies to "
                    "CMKs (`key/...`), not to the KMS secrets OOS keeps "
                    "the parameters in",
                )

    def test_no_role_decrypts_a_secret_resource(self):
        for name, path in self.ROLES:
            text = path.read_text()
            for actions, resources in self._statements_touching(text, "secret/oos"):
                self.assertNotIn(
                    DECRYPT,
                    actions,
                    f"the {name} must not {DECRYPT} a secret resource "
                    f"({resources}) — the action for a KMS secret is "
                    f"{GET_SECRET_VALUE}",
                )

    def test_the_cmk_grant_is_decrypt_on_a_key(self):
        """The customer CMK is a `key/...` resource, so Decrypt on it
        is right — that is the one place Decrypt belongs."""
        for name, path in self.ROLES:
            text = path.read_text()
            matching = self._statements_touching(text, ":key/")
            self.assertTrue(
                matching,
                f"the {name} must be able to decrypt the customer CMK the "
                "parameters are encrypted with",
            )
            decrypting = [actions for actions, _ in matching if DECRYPT in actions]
            self.assertTrue(
                decrypting,
                f"the {name} holds statements on a CMK ({matching}) but "
                f"none of them grants {DECRYPT}",
            )

    def test_the_ci_role_can_list_the_parameters(self):
        """The per-env stack reads its values through a data source,
        and the RAM table for `oos:ListSecretParameters` authorizes
        the action against the whole namespace — the list is not
        authorized against the name it is filtered by.

        Without the grant the plan fails with "User has no permission
        to do the action: (ListSecretParameters)"."""
        text = BOOTSTRAP_DEPLOY.read_text()
        listing = [
            (actions, resources)
            for actions, resources in _statements(text)
            if "oos:ListSecretParameters" in actions
        ]
        self.assertTrue(
            listing,
            "the CI deploy role must be able to list the OOS "
            "parameters — the per-env stack reads them through a data "
            "source",
        )
        for actions, resources in listing:
            self.assertTrue(
                any(resource.endswith("secretparameter/*") for resource in resources),
                f"the list grant must cover the namespace "
                f"({resources}) — RAM authorizes it against the whole "
                "namespace, not against the name the list is filtered by",
            )

    def test_the_ci_role_can_read_what_the_provider_refreshes(self):
        """The provider reads a resource's attributes and its tags on
        every refresh — so a plan needs those verbs, and each one
        failed the deploy until it was granted.

        The resource the check ran against is in the API's
        `AccessDeniedDetail.EncodedDiagnosticMessage`; `ram
        DecodeDiagnosticMessage` decodes it.
        """
        text = BOOTSTRAP_DEPLOY.read_text()
        for action, resource in (
            ("oos:ListTagResources", "secretparameter/blitzlog/*"),
            ("ram:ListTagResources", None),
            ("mns:GetQueueAttributes", None),
            ("ecs:DescribeSecurityGroupAttribute", None),
            ("oos:ListSecretParameters", "secretparameter/*"),
        ):
            self.assertIn(
                action,
                text,
                f"the CI deploy role must hold {action} — the provider "
                "reads it on every refresh, and the plan fails without it",
            )
            if resource is not None:
                self.assertIn(
                    resource,
                    text,
                    f"{action} must be scoped to {resource}",
                )

    def test_the_ci_role_cannot_create_or_delete_the_oos_secrets(self):
        """The CI role updates the deploy-time parameters in place (see
        `TestTheDeployRoleCanUpdateItsOosParameters`); it must not
        create or delete secrets.

        Read from the parsed statements, not grepped: the policy's own
        comments name the verbs it deliberately withholds."""
        text = BOOTSTRAP_DEPLOY.read_text()
        granted = {action for actions, _ in _statements(text) for action in actions}
        for verb in ("kms:CreateSecret", "kms:DeleteSecret"):
            self.assertNotIn(
                verb,
                granted,
                f"the CI deploy role must not hold {verb} — a new "
                "deploy-time leaf is an operator-applied bootstrap, and "
                "kms:CreateSecret has no resource-level authorization, so "
                "granting it here would let CI create any secret in the "
                "account",
            )


class TestTheFunctionCanWriteItsOosSecrets(unittest.TestCase):
    """The FC function WRITES OOS parameters at runtime: the per-issue
    ephemeral GitHub token, and the per-user bot-pool locks.

    Writing a parameter means writing the KMS secret behind it
    (`secret/oos/<parameter path>`) — the secret has to be created,
    its value encrypted, and (on the update path) the secret updated.
    Without those verbs the write fails with

        Kms.SecretFailed / Forbidden.NoPermission
        This operation for acs:kms:<region>:<account>:secret/oos/
        blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue> is forbidden

    and the webhook answers "EC2 launch failed" — the read grant
    (`kms:GetSecretValue`) is not enough.

    The CI deploy role holds its own, narrower grant
    (`TestTheDeployRoleCanUpdateItsOosParameters`): it updates the
    deploy-time parameters in place and must not create or delete
    secrets.
    """

    WRITE_ACTIONS = (
        "kms:CreateSecret",
        "kms:PutSecretValue",
        "kms:UpdateSecret",
    )

    @staticmethod
    def _statements_touching(text: str, resource_prefix: str):
        return [
            (actions, resources)
            for actions, resources in _statements(text)
            if any(resource_prefix in resource for resource in resources)
        ]

    @classmethod
    def _write_grants(cls, text: str, resource_fragment: str):
        """The statements that GRANT a write on a matching resource."""
        return [
            (actions, resources)
            for actions, resources in cls._statements_touching(text, "secret/oos/")
            if any(resource_fragment in resource for resource in resources)
            and any(action in actions for action in cls.WRITE_ACTIONS)
        ]

    def test_the_function_role_can_write_the_ephemeral_secrets(self):
        text = CORE_RAM.read_text()
        matching = self._write_grants(text, "ephemeral")
        self.assertTrue(
            matching,
            "the FC execution role must be able to write the OOS secrets "
            "behind the per-issue ephemeral tokens — the read grant "
            "(`kms:GetSecretValue`) does not cover a write",
        )
        for actions, resources in matching:
            for action in self.WRITE_ACTIONS:
                self.assertIn(
                    action,
                    actions,
                    f"the FC execution role's ephemeral-secret grant "
                    f"{actions} on {resources} must include {action}",
                )

    def test_the_function_role_can_write_the_bot_pool_locks(self):
        """The bot-pool locks live under the per-user namespace and
        are written (and released) by the same function."""
        text = CORE_RAM.read_text()
        matching = self._write_grants(text, "users")
        self.assertTrue(
            matching,
            "the FC execution role must be able to write the bot-pool "
            "locks — they are created and released at runtime",
        )
        for actions, resources in matching:
            for action in self.WRITE_ACTIONS:
                self.assertIn(
                    action,
                    actions,
                    f"the FC execution role's bot-pool grant {actions} on "
                    f"{resources} must include {action}",
                )

    def test_the_write_grant_is_scoped_to_the_namespaces_it_writes(self):
        """The grant must not cover every secret in the account: the
        function writes the per-env ephemeral tokens and the per-user
        bot-pool locks, and nothing else."""
        text = CORE_RAM.read_text()
        for actions, resources in self._statements_touching(text, "secret/oos/"):
            if not any(
                action in actions
                for action in (
                    "kms:CreateSecret",
                    "kms:PutSecretValue",
                    "kms:UpdateSecret",
                )
            ):
                continue
            for resource in resources:
                self.assertTrue(
                    "ephemeral" in resource or "users" in resource,
                    f"the write grant {actions} covers {resource}, which is "
                    "neither the ephemeral-token nor the bot-pool namespace",
                )

    def test_create_secret_is_granted_on_all_resources(self):
        """`kms:CreateSecret` does NOT support resource-level
        authorization, so it must be granted on `*`.

        KMS's RAM table lists the action's resource type as "All
        Resource `*`" — "For APIs without resource-level permissions
        ... use an asterisk (*) in the Resource element". A grant
        scoped to a secret path matches nothing, and the create is
        denied with

            Kms.SecretFailed / Forbidden.NoPermission
            This operation for acs:kms:<region>:<account>:secret is
            forbidden by permission system

        (the bare `:secret` — there is no name to match). OOS
        `CreateSecretParameter` needs it, so without this an issue whose
        ephemeral-token parameter does not exist yet cannot launch.
        """
        text = CORE_RAM.read_text()
        granting = [
            (actions, resources)
            for actions, resources in _statements(text)
            if "kms:CreateSecret" in actions and "*" in resources
        ]
        self.assertTrue(
            granting,
            'kms:CreateSecret must be granted on Resource = "*": KMS does '
            "not support resource-level authorization for it, so a "
            "path-scoped grant is silently ineffective and every "
            "CreateSecretParameter fails with Kms.SecretFailed — an issue "
            "whose ephemeral token parameter does not exist yet can never "
            "launch",
        )


class TestTheAgentCanDeleteTheRunToken(unittest.TestCase):
    """The watchdog deletes the per-run installation token at teardown,
    and `oos:DeleteSecretParameter` alone is not enough.

    OOS deletes the KMS secret behind the parameter and authorizes the
    caller against it, so a role with only the OOS verb fails with

        Kms.SecretFailed / Forbidden.NoPermission
        This operation for acs:kms:<region>:<account>:secret/oos/
        blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue> is forbidden
        by permission system

    and the run leaves a LIVE GitHub App installation token in the
    store. (KMS's own DeleteSecret page claims the operation needs no
    authorization — OOS disagrees, and OOS is the caller.)
    """

    @staticmethod
    def _delete_grants(text: str):
        return [
            (actions, resources)
            for actions, resources in _statements(text)
            if "kms:DeleteSecret" in actions
            and any("ephemeral" in resource for resource in resources)
        ]

    def test_the_agent_role_can_delete_the_ephemeral_secret(self):
        text = CORE_RAM.read_text()
        matching = self._delete_grants(text)
        self.assertTrue(
            matching,
            "the ECS agent role needs kms:DeleteSecret on the ephemeral "
            "secret namespace — the watchdog deletes the per-run token at "
            "teardown, and oos:DeleteSecretParameter alone fails with "
            "Kms.SecretFailed, leaving a live credential behind",
        )

    def test_the_delete_grant_is_scoped_to_the_ephemeral_namespace(self):
        """`kms:DeleteSecret` DOES support resource-level authorization
        (the error names the full secret path), so it must not be a
        wildcard — unlike `kms:CreateSecret`."""
        text = CORE_RAM.read_text()
        for actions, resources in self._delete_grants(text):
            for resource in resources:
                self.assertNotEqual(
                    resource,
                    "*",
                    "kms:DeleteSecret supports resource-level authorization — "
                    "scope it to the ephemeral namespace instead of granting "
                    "it on every secret in the account",
                )


class TestTheDeployRoleCanUpdateItsOosParameters(unittest.TestCase):
    """The CI applies the bootstrap stack, and the bootstrap's
    `alicloud_oos_secret_parameter.deploy` updates parameters in place.

    OOS writes the KMS secret behind the parameter
    (`secret/oos/<parameter path>`), so `oos:UpdateSecretParameter` on
    its own is not enough: every parameter whose live value differs
    from the last applied one — the operator sets them out-of-band —
    fails with

        Kms.SecretFailed / Forbidden.NoPermission
        This operation for acs:kms:<region>:<account>:secret/oos/
        blitzlog/prod/github-webhook-secret is forbidden by permission
        system

    and the deploy leg aborts in "Apply the bootstrap stack", before
    the per-env stack is ever planned.

    The write cannot clobber the operator's value: `secrets.tf` sets
    `value` from the live parameter read back with decryption.
    """

    UPDATE_ACTIONS = ("kms:PutSecretValue", "kms:UpdateSecret")

    @staticmethod
    def _update_grants(text: str):
        return [
            (actions, resources)
            for actions, resources in _statements(text)
            if any(
                action in actions
                for action in ("kms:PutSecretValue", "kms:UpdateSecret")
            )
        ]

    def test_the_ci_role_can_update_the_deploy_time_parameters(self):
        text = BOOTSTRAP_DEPLOY.read_text()
        matching = self._update_grants(text)
        self.assertTrue(
            matching,
            "the CI deploy role must be able to update the OOS secrets "
            "behind the deploy-time parameters — the bootstrap stack "
            "updates them in place, and `oos:UpdateSecretParameter` "
            "alone fails with Kms.SecretFailed, aborting the deploy leg "
            "before the per-env stack is planned",
        )
        for actions, resources in matching:
            for action in self.UPDATE_ACTIONS:
                self.assertIn(
                    action,
                    actions,
                    f"the CI deploy role's update grant {actions} on "
                    f"{resources} must include {action}",
                )

    def test_the_update_grant_is_scoped_to_the_blitzlog_secrets(self):
        text = BOOTSTRAP_DEPLOY.read_text()
        for actions, resources in self._update_grants(text):
            for resource in resources:
                self.assertIn(
                    "secret/oos/blitzlog/",
                    resource,
                    f"the CI deploy role's update grant {actions} covers "
                    f"{resource}, which is outside the blitzlog OOS "
                    "namespace",
                )
                self.assertNotEqual(
                    resource,
                    "*",
                    "kms:PutSecretValue / kms:UpdateSecret support "
                    "resource-level authorization — scope the grant to the "
                    "blitzlog OOS namespace instead of every secret in the "
                    "account",
                )


class TestTheSweepCanListTheRunTokens(unittest.TestCase):
    """The token-refresh sweep (issue #201) lists the per-run token
    parameters with `GetSecretParametersByPath`, and OOS authorizes
    that action against the PATH — the resource type is
    `secretparameter/{#name}` in Alibaba's RAM authorization table, not
    the parameters underneath it.

    So a grant of `secretparameter/blitzlog/<env>/ephemeral/gh/*` does
    not authorize a listing of `blitzlog/<env>/ephemeral/gh`: the
    wildcard needs at least one more segment. Every sweep tick then
    answers

        User.NoPermission … (GetSecretParametersByPath)
        NoPermissionType: ImplicitDeny

    and — because the sweep runs BEFORE it publishes anything — the
    token in OOS never changes, so a run that outlives GitHub's 1 h cap
    loses GitHub access with no error anywhere except the function's
    own log.

    The bare path has to be listed alongside the wildcard.
    """

    ACTION = "oos:GetSecretParametersByPath"

    def _path_grants(self):
        text = CORE_RAM.read_text()
        return [
            resources
            for actions, resources in _statements(text)
            if self.ACTION in actions
        ]

    def test_the_sweep_path_itself_is_granted(self):
        """The path the sweep lists — `blitzlog/<env>/ephemeral/gh` —
        must appear in the grant, not only a wildcard below it."""
        grants = self._path_grants()
        self.assertTrue(
            grants,
            f"the function role must hold {self.ACTION} — the sweep "
            "walks the per-run token parameters",
        )
        self.assertTrue(
            any(
                resource.endswith("${local.oos_ephemeral_root}/gh")
                for resources in grants
                for resource in resources
            ),
            f"the {self.ACTION} grant must name the path the sweep lists "
            f"(`${{local.oos_ephemeral_root}}/gh`), not only a wildcard "
            f"beneath it — OOS authorizes the action against the path "
            f"itself, so `.../gh/*` alone answers User.NoPermission. "
            f"grants={grants}",
        )

    def test_the_parameters_under_the_path_are_still_granted(self):
        """The wildcard stays: a listing that authorizes per-parameter
        needs the parameters under the path too."""
        for resources in self._path_grants():
            self.assertTrue(
                any(
                    "${local.oos_ephemeral_root}/gh/*" in resource
                    for resource in resources
                ),
                f"the {self.ACTION} grant must keep the wildcard under "
                f"the sweep path. grants={resources}",
            )


if __name__ == "__main__":
    unittest.main()
