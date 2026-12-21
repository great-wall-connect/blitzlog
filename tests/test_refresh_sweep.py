"""Behavioural tests for the Alicloud token-refresh sweep in
``lambda/refresh_sweep.py``.

Issue #201 background: GitHub caps App installation tokens at 1 h
whatever the API is asked for, and the Alicloud host budgets (2 h
run-length cap, 1 h idle cap) are longer than that. The Function
Compute timer trigger fires the sweep, which re-mints the
installation token for every live run and overwrites the OOS
Parameter Store entry the watchdog's poll loop reads.

The properties this file pins:

  * a token that still has life left is left alone (the sweep must
    not burn a mint every tick);
  * a token that is about to expire is re-minted and published;
  * the sweep NEVER creates a parameter — it overwrites an existing
    one and gives up when the parameter is gone, so the watchdog's
    teardown delete is final and no live token outlives its run;
  * a run that is over (no live instance) has its parameter deleted
    rather than refreshed;
  * a transient ECS failure does not delete anything;
  * a failed mint does not overwrite the token that is still valid.
"""

from __future__ import annotations

import base64
import json
from unittest.mock import patch

import pytest
import refresh_sweep

ENV = "prod"
PARAM = f"blitzlog/{ENV}/ephemeral/gh/great-wall-connect/blitzlog/201"

#: The clock the sweep sees. A fixed instant keeps the "is this token
#: about to expire?" decision deterministic.
NOW = 1700000000


def _token(expires_in: int, now: int) -> str:
    """A fake installation token whose JWT payload expires
    `expires_in` seconds from `now`."""
    claims = {"iat": now, "exp": now + expires_in}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"ghs_fake.{payload}.sig"


@pytest.fixture
def sweep(monkeypatch: pytest.MonkeyPatch):
    """Pin the env the sweep reads and hand back the module with a
    deterministic clock."""
    monkeypatch.setenv("BLITZLOG_ENV", ENV)
    with patch("refresh_sweep.time.time", return_value=NOW):
        yield refresh_sweep


# --- the event detection ------------------------------------------------


def test_is_refresh_sweep_recognises_the_timer_event(sweep) -> None:
    """The Function Compute timer trigger delivers a timer event; the
    sweep must recognise it in every shape the payload can take.

    The payload is optional — the sweep does not need it, it only
    needs to know the function was woken by the timer — so the
    detection has to work without one too.
    """
    assert sweep.is_refresh_sweep({"triggerName": "blitzlog_prod_token_refresh"})
    assert sweep.is_refresh_sweep(
        {
            "triggerTime": 1700000000,
            "triggerName": "blitzlog_prod_token_refresh",
            "payload": '{"action": "refresh-sweep"}',
        }
    )
    assert sweep.is_refresh_sweep(
        {
            "triggerName": "blitzlog_prod_token_refresh",
            "payload": {"action": "refresh-sweep"},
        }
    )
    assert sweep.is_refresh_sweep({"action": "refresh-sweep"})


def test_is_refresh_sweep_recognises_the_timer_event_as_delivered(sweep) -> None:
    """The event the runtime ACTUALLY hands the handler.

    Function Compute's Python 3 runtime delivers `event` as BYTES —
    Alibaba's handler docs say so, and the official timer sample does
    `json.loads(event)` before reading `triggerName`. A detection that
    only accepts a dict therefore never matches, and that is exactly
    what shipped: every timer invocation on the dev account fell
    through to the webhook path, answered 401 "Signature verification
    failed", and the sweep never ran once — so no run outlived the
    token's 1 h cap.

    Both bytes and str are pinned because the runtime's exact type is
    a runtime detail (the handler's own `_normalize_event` accepts
    both) and the check must not depend on it.
    """
    event = {
        "triggerTime": "2026-12-19T15:20:07Z",
        "triggerName": "blitzlog_dev_token_refresh",
        "payload": '{"action": "refresh-sweep"}',
    }
    assert sweep.is_refresh_sweep(json.dumps(event).encode())
    assert sweep.is_refresh_sweep(json.dumps(event))

    # The payload-less form, for a trigger configured without a
    # trigger message: `triggerName` alone must still be enough.
    bare = {"triggerTime": "2026-12-19T15:20:07Z", "triggerName": "t"}
    assert sweep.is_refresh_sweep(json.dumps(bare).encode())


def test_is_refresh_sweep_ignores_a_webhook_payload(sweep) -> None:
    """A GitHub webhook must never be mistaken for a sweep.

    The webhook payload carries `action` too (`"labeled"`), and the
    Function Compute HTTP trigger wraps it in FC's own envelope — so
    the detection has to be narrow.
    """
    webhook = {"action": "labeled", "issue": {"number": 201}, "repository": {}}
    envelope = {
        "version": "v1",
        "rawPath": "/",
        "headers": {"X-Hub-Signature-256": "sha256=..."},
        "body": '{"action": "labeled", "issue": {"number": 201}}',
        "isBase64Encoded": False,
    }
    assert not sweep.is_refresh_sweep(webhook)
    assert not sweep.is_refresh_sweep(envelope)

    # The same two payloads as the runtime delivers them. Decoding
    # must not turn a webhook into a sweep — this is the half of the
    # fix that could regress.
    assert not sweep.is_refresh_sweep(json.dumps(webhook).encode())
    assert not sweep.is_refresh_sweep(json.dumps(envelope).encode())

    # Not JSON at all: an FC HTTP trigger can deliver a non-JSON body,
    # and a JSON document that is not an object is not a sweep either.
    assert not sweep.is_refresh_sweep("not a dict")
    assert not sweep.is_refresh_sweep(b"not json")
    assert not sweep.is_refresh_sweep(b"123")


# --- the sweep itself ---------------------------------------------------


def _run_sweep(parameters, *, alive=("i-bp1live",), mint="ghs_fresh"):
    """Run the sweep with the Alicloud provider calls stubbed.

    `parameters` is the list the OOS listing returns,
    `[{"name": ..., "value": ...}]`. `alive` is the list of instance
    ids the ECS lookup returns. `mint` is the token the mint
    produces (or an exception to raise).
    """
    updates: list[tuple[str, str]] = []
    deletes: list[str] = []

    def _update(name: str, value: str) -> bool:
        updates.append((name, value))
        return True

    def _delete(name: str) -> bool:
        deletes.append(name)
        return True

    def _mint(repo: str) -> str:
        if isinstance(mint, Exception):
            raise mint
        return mint

    with (
        patch(
            "provider.alicloud.list_secret_parameters",
            return_value=parameters,
        ),
        patch("provider.alicloud.update_secret_parameter", side_effect=_update),
        patch("provider.alicloud.delete_secret_parameter", side_effect=_delete),
        patch(
            "provider.alicloud.describe_running_instances",
            return_value=list(alive),
        ),
        patch("auth.get_github_app_token", side_effect=_mint),
        patch("provider.get_secrets") as secrets,
    ):
        response = refresh_sweep.handle_refresh_sweep({"triggerName": "t"})

    return response, updates, deletes, secrets


def test_sweep_leaves_a_token_that_still_has_life_alone(sweep) -> None:
    """A token with more than the headroom left must not be
    re-minted — the sweep runs every 5 min and a mint per tick would
    burn GitHub API calls for nothing."""
    now = NOW
    fresh = _token(50 * 60, now)

    response, updates, deletes, _ = _run_sweep([{"name": PARAM, "value": fresh}])

    assert updates == [], "a fresh token must not be re-minted"
    assert deletes == []
    assert json.loads(response["body"])["refreshed"] == 0
    assert json.loads(response["body"])["fresh"] == 1


def test_sweep_remints_and_publishes_a_token_that_is_about_to_expire(
    sweep,
) -> None:
    """A token with less than the headroom left must be re-minted and
    published — that is the whole point of the sweep."""
    now = NOW
    stale = _token(10 * 60, now)

    response, updates, deletes, _ = _run_sweep([{"name": PARAM, "value": stale}])

    assert updates == [(PARAM, "ghs_fresh")], (
        "the fresh token must be published to the run's parameter; "
        f"updates={updates!r}"
    )
    assert deletes == []
    assert json.loads(response["body"])["refreshed"] == 1


def test_sweep_mints_for_the_repository_the_parameter_is_scoped_to(
    sweep,
) -> None:
    """The token must be minted for the repository the parameter is
    scoped to — a token for another repository cannot read this one."""
    now = NOW
    stale = _token(10 * 60, now)
    minted_for: list[str] = []

    def _mint(repo: str) -> str:
        minted_for.append(repo)
        return "ghs_fresh"

    with (
        patch(
            "provider.alicloud.list_secret_parameters",
            return_value=[{"name": PARAM, "value": stale}],
        ),
        patch("provider.alicloud.update_secret_parameter", return_value=True),
        patch("provider.alicloud.delete_secret_parameter", return_value=True),
        patch(
            "provider.alicloud.describe_running_instances",
            return_value=["i-bp1live"],
        ),
        patch("auth.get_github_app_token", side_effect=_mint),
    ):
        refresh_sweep.handle_refresh_sweep({"triggerName": "t"})

    assert minted_for == ["great-wall-connect/blitzlog"]


def test_sweep_never_creates_a_parameter_that_is_gone(sweep) -> None:
    """The watchdog deletes the run's parameter at teardown. A sweep
    tick that lands after the delete must NOT re-create it — that
    would leave a live installation token behind for a run that is
    over.

    The sweep therefore overwrites an existing parameter and gives up
    when the parameter is gone.
    """
    now = NOW
    stale = _token(10 * 60, now)

    updates: list[tuple[str, str]] = []

    def _update(name: str, value: str) -> bool:
        # The parameter was deleted between the listing and the
        # write: the OOS update fails.
        updates.append((name, value))
        return False

    with (
        patch(
            "provider.alicloud.list_secret_parameters",
            return_value=[{"name": PARAM, "value": stale}],
        ),
        patch("provider.alicloud.update_secret_parameter", side_effect=_update),
        patch("provider.alicloud.delete_secret_parameter", return_value=True),
        patch(
            "provider.alicloud.describe_running_instances",
            return_value=["i-bp1live"],
        ),
        patch("auth.get_github_app_token", return_value="ghs_fresh"),
        patch("provider.get_secrets") as secrets,
    ):
        response = refresh_sweep.handle_refresh_sweep({"triggerName": "t"})

    assert updates == [(PARAM, "ghs_fresh")], (
        "the sweep must attempt an UPDATE, never a create; " f"updates={updates!r}"
    )
    assert (
        json.loads(response["body"])["refreshed"] == 0
    ), "a parameter that is gone must not count as refreshed"
    secrets.assert_not_called(), (
        "the sweep must not go through the SecretStore's put() — that "
        "path CREATES the parameter when it is missing, which is "
        "exactly the zombie-token the sweep has to avoid"
    )


def test_sweep_deletes_the_parameter_of_a_run_that_is_over(sweep) -> None:
    """A run whose instance is gone (a spot instance reclaimed
    mid-run, an instance killed hard) must not keep a live
    installation token in the store: the watchdog never got to
    delete the parameter, so the sweep does it."""
    now = NOW
    stale = _token(10 * 60, now)

    response, updates, deletes, _ = _run_sweep(
        [{"name": PARAM, "value": stale}],
        alive=(),
    )

    assert deletes == [PARAM], (
        "the parameter of a run that is over must be deleted; " f"deletes={deletes!r}"
    )
    assert updates == [], "a run that is over must not be re-minted"
    assert json.loads(response["body"])["cleaned"] == 1


def test_sweep_keeps_the_parameter_when_the_liveness_check_fails(
    sweep,
) -> None:
    """A transient ECS failure must not delete anything.

    The liveness check answers "don't know" when the API call fails,
    and "don't know" is not "the run is over" — deleting a live
    run's parameter on a transient error would break the run.
    """
    now = NOW
    stale = _token(10 * 60, now)

    with (
        patch(
            "provider.alicloud.list_secret_parameters",
            return_value=[{"name": PARAM, "value": stale}],
        ),
        patch("provider.alicloud.update_secret_parameter", return_value=True),
        patch("provider.alicloud.delete_secret_parameter", return_value=True),
        patch(
            "provider.alicloud.describe_running_instances",
            side_effect=RuntimeError("ECS is having a moment"),
        ),
        patch("auth.get_github_app_token", return_value="ghs_fresh"),
    ):
        response = refresh_sweep.handle_refresh_sweep({"triggerName": "t"})

    body = json.loads(response["body"])
    assert body["cleaned"] == 0, "a failed liveness check must not delete the parameter"


def test_sweep_keeps_the_published_token_when_the_mint_fails(sweep) -> None:
    """A failed mint must NOT overwrite the published token.

    The published token is still valid for a while (that is what the
    30-min headroom is for), and the next sweep tick retries the
    mint. Overwriting it with nothing would end the run's GitHub
    access immediately.
    """
    now = NOW
    stale = _token(10 * 60, now)

    response, updates, deletes, _ = _run_sweep(
        [{"name": PARAM, "value": stale}],
        mint=RuntimeError("GitHub said no"),
    )

    assert updates == [], "a failed mint must not publish anything"
    assert deletes == []
    assert json.loads(response["body"])["refreshed"] == 0


def test_sweep_matches_the_run_to_its_instance(sweep) -> None:
    """The liveness check must ask about the right instance.

    The run is identified by the repository AND the issue number:
    two runs that share an issue number in different repositories
    must not keep each other's token parameters alive.
    """
    now = NOW
    stale = _token(10 * 60, now)
    seen: list[dict] = []

    def _describe(tags: dict) -> list[str]:
        seen.append(tags)
        return ["i-bp1live"]

    with (
        patch(
            "provider.alicloud.list_secret_parameters",
            return_value=[{"name": PARAM, "value": stale}],
        ),
        patch("provider.alicloud.update_secret_parameter", return_value=True),
        patch("provider.alicloud.delete_secret_parameter", return_value=True),
        patch("provider.alicloud.describe_running_instances", side_effect=_describe),
        patch("auth.get_github_app_token", return_value="ghs_fresh"),
    ):
        refresh_sweep.handle_refresh_sweep({"triggerName": "t"})

    assert seen == [
        {
            "Environment": ENV,
            "Repo": "great-wall-connect/blitzlog",
            "Issue": "201",
        }
    ], seen


def test_sweep_ignores_parameters_that_are_not_runs(sweep) -> None:
    """Only the per-run token parameters are swept. Anything else
    that lives under the same prefix must be left alone."""
    now = NOW
    stale = _token(10 * 60, now)
    other = "blitzlog/prod/ephemeral/gh/owner/repo/not-an-issue"

    response, updates, deletes, _ = _run_sweep(
        [
            {"name": other, "value": stale},
            {"name": "blitzlog/prod/ephemeral/gh/owner/repo", "value": stale},
        ]
    )

    assert updates == [], updates
    assert deletes == [], deletes
    assert json.loads(response["body"])["refreshed"] == 0
