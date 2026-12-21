"""Alicloud GitHub App token-refresh sweep (issue #201).

GitHub caps App installation tokens at **1 h** whatever the API is
asked for, and the Alicloud host budgets are longer than that: the
run-length cap is `BLITZLOG_MAX_RUN_SECONDS=7200` (2 h) and the idle
cap is `BLITZLOG_IDLE_SECONDS=3600` (1 h). So a run that outlives
the token dies at the worst moment — the `git push` at the end of
the task answers `401 Bad credentials`, and an assisted session is
the worst case of all: the user is talking to the bot, the session
is alive, and the push is the first thing that notices the token is
dead.

The AWS side solves this with a per-run chain of one-time EventBridge
Scheduler events (`lambda/handler.py::schedule_next_refresh`): each
event re-mints the token and overwrites the SSM parameter, and the
watchdog's poll loop picks the new value up.

Aliyun has no equivalent of a one-time scheduler event that the
function can create at runtime (EventBridge's schedule API is not in
any SDK we ship, and the OOS scheduled tasks are execution plans
rather than function invocations), so the Alicloud path uses the
primitive that IS available: **a Function Compute timer trigger**
(`infra/alicloud/modules/core/function_compute.tf`). The timer fires
this function every few minutes, and the function sweeps the
per-run token parameters:

    for every parameter under blitzlog/<env>/ephemeral/gh/:
        if the published token still has more than 30 min of life:
            continue                       # nothing to do yet
        if no ECS instance is serving that run any more:
            delete the parameter           # the run is over; leave no
                                           # live token behind
            continue
        mint a fresh installation token and overwrite the parameter

The watchdog's poll loop (`infra/alicloud/packer/scripts-ecs-ubuntu/
blitzlog_token_poll.sh`) re-reads the parameter every 5 min and
rewrites the credential files it bind-mounts into the container, so
the agent's `git push` and `gh` keep working.

Three properties are load-bearing and are pinned by
`tests/test_refresh_sweep.py`:

  * **The sweep never creates a parameter.** It overwrites an
    existing one, and gives up when the parameter is gone. The
    watchdog deletes the run's parameter at teardown; a sweep tick
    that landed after the delete must not re-create it, or a live
    installation token would outlive the run it belonged to.

  * **The published token always has headroom.** The sweep re-mints
    a token when the published one has 30 min of life left, so the
    token in the store always has at least half an hour left — which
    is what lets the watchdog's poll loop hold a replacement back
    until GitHub has finished granting it repo access (see
    `docs/WATCHDOG_TOKEN_REFRESH.md`).

  * **A run that is over stops being refreshed.** The watchdog
    deletes the parameter on the normal path; on the abnormal paths
    (a spot instance reclaimed mid-run, an instance killed hard) the
    ECS check finds no live instance and the sweep deletes the
    parameter itself.
"""

from __future__ import annotations

import base64
import json
import time

from _env import BLITZLOG_ENV, SSM_PATH, logger

#: The action the timer trigger's payload carries. The handler
#: recognises it (and a bare timer event) as a sweep request.
SWEEP_ACTION = "refresh-sweep"

#: How much life the PUBLISHED token must have left before the sweep
#: re-mints it.
#:
#: GitHub caps installation tokens at 1 h, so the published token's
#: remaining life at any moment is (60 min - age). A 30-min headroom
#: guarantees the token in the store ALWAYS has at least 30 min of
#: life left — and that headroom is load-bearing, not cosmetic:
#: GitHub occasionally hands out a token whose per-repository grant
#: has not fully materialised (the token authenticates, but
#: `contents` is missing, so `git` fails with "remote: Repository not
#: found"). The watchdog's poll loop holds such a token back until it
#: is usable, and the previous token stays valid throughout — but
#: only if the previous token still has life left when the
#: replacement arrives. 30 min does; 10 min did not.
REFRESH_HEADROOM_SECONDS = 1800  # 30 min


def _event_dict(event) -> dict | None:
    """Return `event` as a dict, or None when it is not one.

    WHY THE DECODE. The Function Compute Python 3 runtime delivers
    `event` as BYTES — the timer trigger's JSON document arrives
    unparsed, and Alibaba's own handler docs say to `json.loads(event)`
    before reading `triggerName`. A check that only accepts a dict
    therefore never matches, and that is not hypothetical: the sweep
    shipped with `isinstance(event, dict)` as its first line, every
    timer invocation on the dev account fell through to the webhook
    path and answered 401 "Signature verification failed", the sweep
    never ran once, and every run lost GitHub access at the 1 h cap.

    A webhook must not be decoded into a false positive: the FC HTTP
    envelope and a bare GitHub payload both parse to dicts that carry
    neither `triggerName` nor `action == "refresh-sweep"`, so the
    caller's checks stay as narrow as they were.
    """
    if isinstance(event, (bytes, bytearray, str)):
        try:
            event = json.loads(event)
        except (TypeError, ValueError):
            return None
    return event if isinstance(event, dict) else None


def is_refresh_sweep(event) -> bool:
    """Is `event` a request to run the refresh sweep?

    The Function Compute timer trigger delivers its event as

        {"triggerTime": <epoch>, "triggerName": "<name>",
         "payload": "<the configured payload, as a string>"}

    and a Python 3 runtime hands it over as JSON BYTES, so it is
    decoded first (see `_event_dict`).

    The payload is optional — the sweep does not need it, it only
    needs to know that the function was woken by the timer — so the
    detection accepts the payload in any of its shapes (a JSON
    string, a dict, or absent) and falls back to "this is a timer
    event" for the function's one and only timer.
    """
    event = _event_dict(event)
    if event is None:
        return False
    if event.get("action") == SWEEP_ACTION:
        return True
    payload = event.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    if isinstance(payload, dict) and payload.get("action") == SWEEP_ACTION:
        return True
    # A timer event without a usable payload is still the sweep: the
    # function has exactly one timer trigger, and it is the sweep's.
    return "triggerName" in event


def _token_exp(token: str) -> int | None:
    """Return the `exp` claim of a GitHub App installation token, or
    None when the token is not a decodable JWT.

    The signature is NOT verified — this is not authentication, it
    is the sweep's own bookkeeping: it needs to know when the
    published token dies so it can re-mint before that happens.
    """
    parts = (token or "").split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return int(claims["exp"])
    except Exception:  # noqa: BLE001 - a malformed token is just "unknown"
        return None


def _token_path_prefix() -> str:
    """The OOS parameter-name prefix the per-run token parameters
    live under: `blitzlog/<env>/ephemeral/gh/`."""
    return f"{SSM_PATH.lstrip('/')}/ephemeral/gh/"


def _parse_run_parameter(name: str) -> tuple[str, int] | None:
    """Split a per-run token parameter's name into the repository it
    is scoped to and the issue number it belongs to.

    The name is `blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue>`.
    Returns None for anything that is not a run parameter (the store
    can hold other things under the same prefix in future).
    """
    prefix = _token_path_prefix()
    if not name.startswith(prefix):
        return None
    remainder = name[len(prefix) :]
    parts = remainder.split("/")
    if len(parts) != 3:
        return None
    owner, repo, issue = parts
    if not owner or not repo:
        return None
    try:
        issue_number = int(issue)
    except ValueError:
        return None
    return f"{owner}/{repo}", issue_number


def _run_is_alive(issue: int, repo: str) -> bool | None:
    """Is there still an ECS instance serving the run for `repo` /
    `issue`?

    Returns True/False, or None when the check itself failed. The
    caller treats None as "don't know" and carries on — a transient
    ECS error must never make the sweep delete a live run's
    parameter.

    The instances carry the tags the launch spec sets
    (`lambda/ec2.py::_build_launch_spec`): `Environment`, `Repo` and
    `Issue`. All three are matched, so two runs that happen to share
    an issue number in different repositories do not keep each
    other's parameters alive.
    """
    from provider.alicloud import describe_running_instances

    try:
        instances = describe_running_instances(
            {
                "Environment": BLITZLOG_ENV,
                "Repo": repo,
                "Issue": str(issue),
            }
        )
    except Exception as e:  # noqa: BLE001 - "don't know" is a valid answer
        logger.warning(
            "Could not check whether the run for %s#%d is still alive "
            "(continuing the sweep anyway): %s",
            repo,
            issue,
            e,
        )
        return None
    return bool(instances)


def handle_refresh_sweep(event) -> dict:
    """Re-mint the installation token for every run that needs one.

    `event` is the raw invocation event and is not read: the sweep
    works off the parameters in the store, not off the trigger that
    woke it. It is accepted (rather than dropped) so the handler can
    forward whatever shape the runtime delivered.

    Returns the Lambda-style response the handler returns.
    """
    from auth import get_github_app_token
    from provider.alicloud import (
        delete_secret_parameter,
        list_secret_parameters,
        update_secret_parameter,
    )

    now = int(time.time())
    refreshed = 0
    skipped = 0
    cleaned = 0

    for parameter in list_secret_parameters(_token_path_prefix()):
        name = parameter["name"]
        parsed = _parse_run_parameter(name)
        if parsed is None:
            continue
        repo, issue = parsed

        exp = _token_exp(parameter["value"])
        if exp is not None and exp - now > REFRESH_HEADROOM_SECONDS:
            # The published token still has plenty of life left.
            skipped += 1
            continue

        alive = _run_is_alive(issue, repo)
        if alive is False:
            # The run is over and the watchdog never got to delete the
            # parameter (a spot instance reclaimed mid-run, an
            # instance killed hard). Delete it here so no live
            # installation token is left behind in the store.
            logger.info(
                "Run %s#%d is over — deleting its token parameter %s",
                repo,
                issue,
                name,
            )
            if delete_secret_parameter(name):
                cleaned += 1
            continue

        try:
            token = get_github_app_token(repo)
        except Exception:  # noqa: BLE001
            # The published token is still valid for the next few
            # minutes; a failed mint must not overwrite it. The next
            # sweep tick retries.
            logger.exception(
                "Refresh sweep: could not mint a token for %s — keeping the "
                "published one",
                repo,
            )
            continue

        # Overwrite, never create: the watchdog deletes the run's
        # parameter at teardown, and a write that re-created it would
        # leave a live token behind for a run that is over.
        if not update_secret_parameter(name, token):
            logger.info(
                "Run %s#%d finished while its token was being minted — "
                "not re-creating %s",
                repo,
                issue,
                name,
            )
            continue
        refreshed += 1
        logger.info(
            "Refresh sweep: re-minted the token for %s#%d (published to %s)",
            repo,
            issue,
            name,
        )

    logger.info(
        "Refresh sweep finished: %d re-minted, %d still fresh, %d cleaned up",
        refreshed,
        skipped,
        cleaned,
    )
    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "status": "swept",
                "refreshed": refreshed,
                "fresh": skipped,
                "cleaned": cleaned,
            }
        ),
    }
