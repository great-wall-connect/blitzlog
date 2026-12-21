# Watchdog token-refresh mechanism

This document is the **debugger's field guide** for the issue #145
token-refresh chain. The runtime test path is
`tests/test_watchdog_credential_poll_e2e.py` (Levels 1 + 2, ~10 s
on a workstation); the manual full-mechanism path is the dev-spot
smoke test wrapped in `scripts/test-dev-spot.sh` (Level 3, ~10 min,
~$0.01).

> **Companion visual:** [`docs/architecture/auth-overview.html`](architecture/auth-overview.html)
> (renders to `auth-overview.png`) shows the four-layer lifecycle
> (launch-time mint, EC2 boot, chain self-perpetuation, 5-min poll)
> at a glance. Read this doc when you need to debug; read the
> diagram when you need to orient.

## Self-perpetuation status (current)

**Healthy on dev** as of PR #154. The chain mints every 30 min as designed;
the first auto-mint lands at `instance_launch + 30 min`, and the
bind-mount picks it up within the next 5-min poll. A 60-min
dev-instance monitor will see:

- `Ver=1` for the first ~30 min
- `Ver=2` with a fresh `iat` at the +30-min mark
- `match=True` between SSM and bind mount on every iteration
- The poll-loop log fires "Token change detected" exactly once
  (on the genuine rotation), not on every 5-min tick

The `iam:PassRole` regression that killed the chain at iteration 0
on the dev instance is fixed in PR #154 commit `b8152e2` and
pinned by `tests/test_lambda_iam.py`.

### Why 30 min, and not 50

GitHub caps installation tokens at **1 h** whatever the Lambda asks
for. The chain mints the next token `TOKEN_REFRESH_INTERVAL_SECONDS`
after the current one, so the token in SSM has
`(60 min - age)` of life left at any moment. At a 50-min interval
that was only **10 min** of headroom — and 10 min is not enough for
one specific failure (see "a token GitHub has not finished granting"
below), during which the agent has no usable credential at all.

At 30 min the published token **always** has at least 30 min of life
left. That is what lets the poll loop hold a replacement back until
it is usable while the previous one keeps the agent's git working.

### Prod was never verified — and on 2026-10-26 it was not working

Everything above is a **dev** observation. The nightly
`integration-test.yml` job, `scripts/test-dev-spot.sh` and the
"60-min dev-instance monitor" all run against the dev account; the prod
account's chain has never been exercised end to end.

On 2026-10-26 a **prod** instance (issue #164) showed the chain dead:

- the token in SSM was still the launch-time mint (`iat 11:16:37Z`,
  `exp 12:16:37Z`), and the refreshes scheduled for 12:06 and 12:56
  never delivered a new one;
- the poll loop dutifully rewrote the credential files every 5 minutes
  with that same expired value.

Two separate defects hid it:

1. **The poll loop reported a change on every tick.** The watchdog's
   `log()` writes to stdout, and the loop captured the helper's stdout
   into its "last seen token" variable — so the captured value was
   `"<log line>\n<token>"`, which never equals the token. Every tick
   therefore looked like a rotation, and the log line that is supposed
   to prove the chain is alive was pure noise. A dead chain and a
   healthy one were indistinguishable in the instance log. Fixed by
   tracking the token in a variable instead of capturing stdout, and
   by logging the token's own `iat` / `exp` so an expired token says
   so out loud.
2. **The prod IAM role may predate the `iam:PassRole` fix.** If prod's
   last terraform apply predates PR #154, the very first
   `CreateSchedule` fails with `AccessDeniedException` and the chain
   dies at iteration 0 — the same fingerprint as the dev regression
   above, and invisible unless you read the Lambda's CloudWatch log.

**To check prod's chain**, read the prod handler's CloudWatch log
(`/aws/lambda/blitzlog-prod-handler`) around the launch time:

| Log line | Meaning |
|---|---|
| `Failed to schedule initial token refresh …` | `CreateSchedule` was denied — the chain never started. Check the Lambda's `iam:PassRole` grant on the scheduler role. |
| `Failed to schedule initial token refresh … ConflictException: Schedule refresh-issue-<N>-iter-0 already exists` | A leftover schedule from a **previous** run is still in the group. The watchdog's teardown is supposed to delete the group; it didn't. Check the EC2 role's `scheduler:DeleteSchedule` grant (see below) and look for `WARNING: failed to delete schedule group` in the instance's `/var/log/backend-bootstrap.log`. |
| `Scheduling refresh event: … fire_at=…` and then silence | The schedule was created but the event never fired. |
| `Refresh event received: issue=… iteration=…` | The chain ran. If it is followed by `mint failed` / `ssm put failed`, the failure is in the mint or the SSM write, not the schedule. |
| `Instance <id> is no longer alive — stopping the token-refresh chain` | The chain outlived its run (the teardown's group delete failed). The chain stopped on purpose; no token was written. |
| `the new token is not yet usable for git (probe=404); keeping the previous token until it is usable` | The poll loop found a new token in SSM that GitHub has not finished granting repo access for. It is holding the token back — the agent keeps the previous (still valid) one. See "a token GitHub has not finished granting" below. |
| `The token is now usable for git; rewriting credential files` | The held-back token became usable and was swapped in. Normal. |
| `Credential files updated: git credential + gh hosts now hold the new token` | The swap is COMPLETE. Both bind-mounted credential files now hold the new token. The line is emitted after both files are replaced, so an observer that reacts to it sees a consistent pair — see "The swap is atomic" below. |
| `git` says `remote: Repository not found` on a **private** repo | GitHub's 404 for "this token cannot read this repo". It is NOT the repo being deleted, and NOT an expired token (that fails with 401 Bad credentials). |

### a token GitHub has not finished granting

On 2026-10-27 an agent on `great-wall-connect/blitzlog-example-dev`
lost `git` for ~15 minutes. The diagnosis was *not* what it looked
like:

- The token in play (jti `663d6b1c…`, `iat 07:35:53Z`) was the
  current one in SSM, and the credential files had not been touched
  since `07:36:03` — byte-identical credentials went from 404 to 200.
- The GitHub App installation was healthy: `contents: write`,
  `pull_requests: write`, `issues: write`, `repository_selection:
  all`, not suspended. Nothing had been re-granted.
- `permissions: all-false` and `x-accepted-github-permissions:
  metadata=read` look identical on a **working** token — they are
  not evidence of a broken grant.
- The chain itself was fine, and the poll loop had swapped the token
  in 12 min before the failure.

What had happened: GitHub handed out a token whose per-repository
`contents` grant had not fully materialised. It affected **one mint
of five** and cleared itself ~20 min later, with no human action.
The agent's own conclusion — "the app lost its contents access" —
was wrong, and the fix it proposed (re-granting permissions the
installation already had) would have been a no-op.

The mitigation is the poll loop's verification: a new token is
probed against the git smart-HTTP endpoint before it is swapped in,
and the previous (still valid) token is held in place until the new
one works. The 30-min rotation interval is what makes that
possible — see "Why 30 min, and not 50".

### `gh api /user` returns 403 — that is expected

The credential is a GitHub App **installation** token. It has no user
identity, so `GET /user` answers 403 "Resource not accessible by
integration", and `gh auth status` shows an empty account. Neither
means the credential is broken. To check access, use
`gh api repos/<owner>/<repo>` (metadata) and `git ls-remote`
(contents). The agent's system prompt says this, because an agent
that does not know it burns its run on it.

### Instance teardown: one-call group delete

The watchdog's post-container cleanup block cascade-deletes every
chain event for the instance in a single AWS API call. The flow:

1. `aws scheduler delete-schedule-group` on the per-issue group
   (`blitzlog-<env>-token-refresh-<sha256(owner|repo|issue)[:16]>`) —
   cascade-deletes all 10 chain events for this instance
2. `aws ssm delete-parameter` on the per-issue token
   (`/blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue>`)
3. `aws ec2 terminate-instances`

The per-issue group name is hashed from
`(owner, repo, issue)` (16 hex chars of SHA-256) so two concurrent
instances in the same env never share a group. One instance's
cleanup cannot nuke another instance's chain. The per-issue scope
also matches the per-issue SSM namespace shape.

**The order matters twice.** Steps 1 and 2 both run **before** step 3:
once `terminate-instances` is called, the instance is shutting down
and subsequent AWS calls from this script may fail. (The dev-spot
test's cleanup function at `scripts/test-dev-spot.sh` doesn't have
this constraint because it runs **outside** the instance; the
watchdog runs **inside** it.) And step 1 precedes step 2 because the
chain *writes* the token into SSM — deleting the parameter first
leaves a window in which a firing iteration re-creates it, leaving a
zombie token that outlives the run. Deleting the group first stops
the chain, so the token delete is the last word.

#### The group delete needs two IAM grants

`scheduler:DeleteScheduleGroup` on the group is **not** enough.
EventBridge Scheduler authorises the group delete against every
schedule it cascades over, so the caller also needs
`scheduler:DeleteSchedule` on the child schedules:

```
not authorized to perform: scheduler:DeleteSchedule on resource:
arn:aws:scheduler:<region>:<acct>:schedule/<group>/* because no
identity-based policy allows the scheduler:DeleteSchedule action
```

Without the second grant every teardown fails, the group survives
the run, and the next run for the same `(env, repo, issue)` is
doomed. That is not a cosmetic problem: EventBridge Scheduler does
**not** delete a one-time `at()` schedule after it fires, so the
previous run's `refresh-issue-<N>-iter-0` lingers in the group and
the next run's first `CreateSchedule` fails with
`ConflictException`. The chain then never starts and the agent's
token dies 1 h after the launch-time mint.

The EC2 agent role therefore carries **both** grants
(`infra/aws/modules/core/iam.tf`), scoped to the per-issue group
and its schedules.

#### Fallback: the Lambda sweeps a leftover group

The teardown is the primary cleanup path. The Lambda also deletes a
leftover group when a chain starts (`_sweep_stale_schedule_group`),
so a run whose predecessor died without a teardown can still start.
The sweep is best-effort: a failure is logged and the chain starts
anyway.

Pinned by `tests/test_watchdog_credential_poll_e2e.py`:
`test_watchdog_teardown_deletes_ssm_token`,
`test_watchdog_teardown_deletes_per_issue_schedule_group`,
`test_watchdog_teardown_aws_state_runs_before_terminate_instances`,
`test_watchdog_teardown_deletes_the_group_before_the_ssm_token`,
`test_watchdog_teardown_reports_a_failed_group_delete`.

## Testing levels

| Level | What it tests | Where | How to run | Cost | Time |
|---|---|---|---|---|---|
| **1** | Bash library, watchdog wiring, file format | `tests/test_watchdog_credential_poll_e2e.py` (Level 1 sections) | `pytest tests/test_watchdog_credential_poll_e2e.py` | $0 | < 2 s |
| **2** | Real `aws ssm` round-trip on a workstation | `tests/test_watchdog_credential_poll_e2e.py` (Level 2 section) | `mise run test-integration` | ~$0.0003/run | ~10 s |
| **3** | Full mechanism including the in-container `git push` / `gh` against the bind-mounted credentials | `scripts/test-dev-spot.sh` + this doc | `mise run test-dev-spot` | ~$0.01/run | ~10 min |

The three levels are **additive** — each catches a different bug
class. None of them subsumes the others.

### Level 1 — unit with shim

The 8 tests in the "Level 1" sections of the pytest file:

- 3 static-analysis tests on `watchdog.sh` text (the call signatures
  the watchdog passes to the poll library, the bind-mount source
  vs. write path).
- 2 file-format tests against the real `git credential fill` /
  PyYAML parsers (the same parsers the container uses).
- 3 subprocess tests with a fake `aws` shim in `PATH` (the diff-
  rewrite loop, the no-op-on-stable behaviour, the SIGTERM trap).

These run on every PR via the `Lint + test (Python)` CI job. They
catch wiring typos, format drift, and shim-level control flow but
NOT real AWS round-trips — the shim returns canned strings without
ever talking to SSM.

### Level 2 — real-AWS round-trip on a workstation

The 1 test in the "Level 2" section of the pytest file:

- `test_watchdog_poll_loop_rewrites_against_real_ssm` —
  `@pytest.mark.integration`. Real `aws ssm put-parameter` writes
  drive the round-trip; the library's `_bl_tokenpoll_read_ssm`
  runs the real `aws` CLI binary against the real SSM service. The
  test spawns a long-lived bash subprocess that runs the poll loop
  with a 1 s interval, then drives 3 SSM value changes (A → B → C)
  and asserts the bind-mounted files are rewritten each time.

Skipped by default; opt in with `BLITZLOG_RUN_INTEGRATION=1` (or
`--run-integration`). The scheduled `.github/workflows/integration-test.yml`
job runs it nightly against the dev account via OIDC.

Catches what Level 1 cannot: a `--with-decryption` flag drift on
SecureString parameters, a region-default disagreement, a real
network timeout on `ssm:GetParameter`, a bash-vs-Python encoding
mismatch on the SSM value.

### Level 3 — full mechanism on a dev spot instance

`scripts/test-dev-spot.sh` (also documented below as a manual
procedure). Launches a single t4g.medium spot from the already-baked
dev AMI, runs the watchdog by hand with a 30 s poll interval, drives
10 refresh iterations via real `aws lambda invoke --payload
'{"action":"refresh",...}'` calls, observes the host-side
`/root/.git-credentials.d/github` and
`/root/gh-config/<instance>/hosts.yml` get rewritten within
`BLITZLOG_TOKEN_POLL_INTERVAL` seconds of each refresh, and
verifies the chain ends naturally at iteration 9 (no iter-10
schedule is created).

Catches what Levels 1 and 2 cannot: the in-container `git push` and
`gh` calls against a real GitHub remote reading the bind-mounted
credentials, the real `--with-decryption` SSM read, the real
`docker run` lifecycle, and the real `set -e` abort path in the
watchdog.

## What the mechanism is

```
       ┌──────────────────────────────┐
       │  EventBridge Scheduler       │  ── 10 events, 30 min apart
       │  (chain of 10, at(<t+30m>))  │
       └──────────┬───────────────────┘
                  │ action == "refresh"
                  ▼
       ┌──────────────────────────────┐
       │  blitzlog Lambda             │  re-mints GitHub App token via
       │  _handle_refresh()           │  get_github_app_token(); writes
       │                              │  SecureString overwrite to
       │                              │  /blitzlog/<env>/ephemeral/
       │                              │  github-token-<issue>
       └──────────┬───────────────────┘
                  │ ssm put-parameter (overwrite)
                  ▼
       ┌──────────────────────────────┐
       │  AWS Systems Manager         │
       └──────────┬───────────────────┘
                  │ ssm get-parameter (5-min host poll)
                  ▼
       ┌──────────────────────────────┐
       │  blitzlog-agent EC2 host     │  watchdog.sh sources
       │  /usr/local/bin/             │  blitzlog_token_poll.sh; the
       │  blitzlog_token_poll.sh      │  poll loop reads SSM every
       │                              │  5 min (default; override with
       │                              │  BLITZLOG_TOKEN_POLL_INTERVAL)
       └──────────┬───────────────────┘
                  │ atomic replacement of
                  │ /root/.git-credentials.d/github
                  │ /root/gh-config/<id>/hosts.yml
                  ▼
       ┌──────────────────────────────┐
       │  blitzlog-agent container    │  `git push` reads the new
       │                              │  credential via git's
       │                              │  credential-store helper;
       │                              │  `gh ...` reads the new
       │                              │  oauth_token from hosts.yml
       └──────────────────────────────┘
```

Since issue #164 the two host-side files are mounted **read-only** into
the container (at `$HOME/.git-credentials.d/github` and
`$HOME/.config/gh/hosts.yml`): the host is the only writer, so the
agent can read the refreshed token but cannot tamper with the host's
copy of it. The token is also no longer passed to the container as an
env var. The mechanism itself is otherwise unchanged.

### The poll loop verifies a new token before swapping it in

Between "SSM has a new value" and "the agent's git uses it" there is
now a verification step. The poll loop probes the new token against
the git smart-HTTP endpoint — the same request `git` itself makes:

```
GET https://github.com/<owner>/<repo>.git/info/refs?service=git-upload-pack
Authorization: Basic base64("x-access-token:<token>")
```

A `200` means git can read the repo, and the token is written into
the credential files. Anything else (404 = the token cannot read the
repo, 401 = bad credentials, 000 = network failure) means the token
is **not** usable yet: the loop keeps the PREVIOUS token in place
and re-probes on the next tick, so the agent never holds a
credential that cannot push.

This matters because GitHub sometimes issues a token whose
per-repository grant has not fully materialised — see "a token
GitHub has not finished granting" above. The previous token is still
valid at that point, precisely because the chain mints its
replacement 30 min before the current one expires.

The repository comes from the `BLITZLOG_TOKEN_REPO` env var, which
the watchdog exports from `REPO`. When it is unset the loop cannot
verify anything and says so once, then rotates unverified (the
pre-verification behaviour) — a host that cannot verify degrades to
"rotate as before", not "never rotate".

The chain ends naturally at iteration 9 — no 11th event is
scheduled. If the EC2 instance dies before the chain ends, the
remaining events fire and no-op against the missing SSM parameter
(~$0.0000023 per event).

### The swap is atomic, and it is announced only once it is done

The two credential files are the container's ONLY view of the token:
`git push` reads `/root/.git-credentials.d/github`, `gh` reads
`/root/gh-config/<id>/hosts.yml`. The host used to rewrite them in
place — truncate, then write — one after the other, and it announced
the rotation BEFORE the rewrite. Two things could go wrong in the
window that opened up:

- a reader that opened a file between the truncate and the write saw
  an empty (or half-written) credential. The container's credential
  helper reads the file line by line, so an empty file means no
  credential at all, and the agent's `git push` fails with

  ```
  error: could not read Username for 'https://github.com': terminal prompts disabled
  ```

  — a failure the agent cannot explain, because the host log shows a
  perfectly healthy rotation (issue #227);
- an observer that reacted to the announcement — the operator
  reading the instance log, a test waiting for the swap — could see
  one file on the new token and the other on the old one. That is
  the race issue #220 reported: the poll-loop test waited for the
  first file and asserted on the second.

The swap is now three steps:

1. **staged** — both files are written to a staging file in the same
   directory (`.github.blitzlog-tmp`, `.hosts.yml.blitzlog-tmp`);
2. **committed** — each staging file is renamed over its
   destination. A rename is atomic, so a reader sees either the
   whole old file or the whole new one, never a fragment. Both
   renames happen back-to-back, so the window in which the two files
   disagree is two `rename(2)` calls;
3. **announced** — only then does the loop log

   ```
   Credential files updated: git credential + gh hosts now hold the new token
   ```

Two POSIX files cannot be replaced in one atomic step, so this is the
strongest contract the mechanism can offer: a reader never sees a
partial file, and an observer that reacts to the announcement sees
both files on the new token.

**The trap.** A renamed file is a NEW inode, so the ownership and the
mode of the file it replaces do not carry over — the staging file
belongs to root. The host chowns both credential paths to the
container's uid (issue #164), and a bind mount preserves the source's
ownership, so a root-owned 0600 credential file would be unreadable
from inside a container that does not run as root: the token would
stop working entirely. The commit therefore copies the ownership
across (`chown --reference`) BEFORE the rename, and the git credential
file is set to 0600 as it always was.
## The Alicloud path (issue #201)

The AWS mechanism above is built from two halves: a **per-run chain**
of one-time EventBridge Scheduler events that re-mint the token, and
a **host-side poll loop** that picks the new token up. Aliyun has no
equivalent of a one-time scheduler event the function can create at
runtime, so the Alicloud path keeps the second half verbatim and
replaces the first one with a **sweep** driven by a Function Compute
timer trigger.

| | AWS | Alicloud |
|---|---|---|
| Re-mint driver | 10 one-time EventBridge Scheduler events per run | one FC timer trigger, firing every 5 min |
| What it re-mints | the run the event names | every live run, in one sweep |
| Store | SSM Parameter Store | OOS Parameter Store |
| Host poll loop | `infra/aws/packer/scripts-docker-ubuntu/blitzlog_token_poll.sh` | `infra/alicloud/packer/scripts-ecs-ubuntu/blitzlog_token_poll.sh` |
| Teardown | delete the schedule group, then the token | delete the token parameter (the sweep never re-creates one) |

### The Alicloud mechanism

```
       ┌───────────────────────────────┐
       │  Function Compute timer       │  ── every 5 min
       │  (alicloud_fcv3_trigger)      │
       └──────────┬────────────────────┘
                  │ timer event
                  ▼
       ┌───────────────────────────────┐
       │  blitzlog FC function         │  refresh_sweep.py re-mints the
       │  refresh_sweep.py             │  token for every live run and
       │                               │  overwrites its OOS parameter
       └──────────┬────────────────────┘
                  │ oos UpdateSecretParameter (overwrite only —
                  │ it NEVER creates a parameter)
                  ▼
       ┌───────────────────────────────┐
       │  Aliyun OOS Parameter Store   │
       └──────────┬────────────────────┘
                  │ oos GetSecretParameter (5-min host poll)
                  ▼
       ┌───────────────────────────────┐
       │  blitzlog-agent ECS host      │  blitzlog_token_poll.sh
       └──────────┬────────────────────┘
                  │ atomic replacement (a rename) of
                  │ /root/.git-credentials.d/github
                  │ /root/gh-config/<id>/hosts.yml
                  ▼
       ┌───────────────────────────────┐
       │  blitzlog-agent container     │  `git push` reads the new
       │                               │  credential via git's
       │                               │  credential-store helper
       └───────────────────────────────┘
```

### Why a sweep and not a chain

The AWS chain is per-run because AWS has a primitive for it:
`CreateSchedule` with an `at()` expression creates a one-time event
that fires the function once, and the function schedules the next hop
when it runs. Aliyun's equivalents are all recurring (EventBridge
scheduled rules, FC timer triggers) or are execution plans rather
than function invocations (OOS scheduled tasks), and none of them is
available to the function at runtime through an SDK we ship.

A sweep gets the same outcome with a resource that exists once per
environment instead of once per run:

* **the token is refreshed before it expires** — the sweep re-mints a
  token whose published copy has 30 min of life left, so the token
  in the store always has at least half an hour of life (the same
  guarantee the AWS chain's 30-min interval gives, and for the same
  reason: the headroom is what lets the poll loop hold a replacement
  back until GitHub has finished granting it repo access);
* **the chain stops when the run ends** — the watchdog deletes the
  run's OOS parameter at teardown and the sweep only ever *overwrites*
  a parameter that still exists, so no re-mint can follow the delete;
* **a run that ends badly leaves nothing behind** — when the run's
  ECS instance is gone (a spot instance reclaimed mid-run, an
  instance killed hard), the sweep finds no live instance and deletes
  the parameter itself.

The sweep identifies a run by the parameter's name
(`blitzlog/<env>/ephemeral/gh/<owner>/<repo>/<issue>`) and its
instance by the tags the launch spec sets (`Environment`, `Repo`,
`Issue`) — the repository AND the issue number, so two runs that
share an issue number in different repositories do not keep each
other's parameters alive.

### The token's lifetime is still 1 h

`GITHUB_TOKEN_LIFETIME_HOURS` is a fiction on both clouds: GitHub
clamps App installation tokens to 1 h whatever the API is asked for.
The sweep re-mints within that window, so the fiction is invisible to
the agent — but it is still worth knowing that the token in the
store is never more than an hour old.

### What to look for when something is wrong (Alicloud)

| Symptom | Likely cause |
|---|---|
| The instance log says `ACTIONABLE: the token in OOS EXPIRED …` | The sweep is not running: the FC timer trigger is not firing (check the trigger's status in the FC console and the function's log), or the function cannot mint (GitHub rejected the App credentials). |
| The instance log says `the token in OOS expires in …` on every tick | The sweep is running but not rotating this run: the run's ECS instance is gone (the sweep would then delete the parameter) or the mint keeps failing. |
| The instance log says `not yet usable for git (probe=404)` | GitHub has not finished granting the new token access to the repository. The loop is holding it back and keeps the previous token. |
| The instance log says `Token change detected` but not `Credential files updated` | The swap failed. The line right above it says why (the staging file could not be written, or the ownership could not be copied onto it). The previous token stays in the files and the next tick retries. |
| The OOS parameter is missing but the agent still has a credential | The watchdog deleted the parameter at teardown (the normal path) — the agent's credential files are the last state the run had. |
| The FC log shows `Refresh sweep finished: 0 re-minted, N still fresh` | Normal: the published tokens still have more than 30 min of life. |

### Files involved (Alicloud)

| File | Role |
|---|---|
| `lambda/refresh_sweep.py` | The sweep: re-mints the token for every live run and publishes it. |
| `lambda/provider/alicloud.py` | The OOS listing / update / delete and the ECS lookup the sweep needs. |
| `lambda/handler.py` | Recognises the timer event and hands it to the sweep. |
| `infra/alicloud/modules/core/function_compute.tf` | The FC timer trigger, and the build trigger that ships `refresh_sweep.py` in the bundle. |
| `infra/alicloud/modules/core/ram.tf` | The `oos:GetSecretParametersByPath` grant the sweep lists the run parameters with. |
| `infra/alicloud/packer/scripts-ecs-ubuntu/blitzlog_token_poll.sh` | The host-side poll loop (the OOS-reading twin of the AWS one: same verification gate, same atomic credential swap). |
| `infra/alicloud/packer/scripts-ecs-ubuntu/watchdog.sh` | Sources the library, starts the loop, stops it before the teardown delete. |
| `tests/test_refresh_sweep.py` | The sweep's behaviour. |
| `tests/test_watchdog_credential_poll_alicloud.py` | The poll loop's behaviour (the Alicloud twin of `tests/test_watchdog_credential_poll.py`). |

## Files involved

| File | Role |
|---|---|
| `lambda/handler.py` | The Lambda's `action == "refresh"` branch + the 10-iter `schedule_next_refresh` chain. |
| `infra/aws/modules/core/scheduler.tf` | The per-env EventBridge Scheduler IAM role + schedule group. |
| `infra/aws/packer/scripts-docker-ubuntu/watchdog.sh` | The host-side lifecycle manager. Sources the poll library, starts the loop, SIGTERMs it on container exit. |
| `infra/aws/packer/scripts-docker-ubuntu/blitzlog_token_poll.sh` | The poll library: 5-min `ssm get-parameter`, a git-access probe of any new token, and the atomic replacement of the two bind-mounted credential files. |
| `tests/test_watchdog_credential_poll.py` | 18 library-in-isolation tests (the swap's atomicity, the verification gate, the SIGTERM trap). |
| `tests/test_watchdog_credential_poll_e2e.py` | 19 tests spanning Level 1 (18) + Level 2 (1). |
| `tests/conftest.py` | Registers the `integration` marker + auto-skip hook. |
| `scripts/test-dev-spot.sh` | Level 3 wrapper around the manual procedure below. |
| `.github/workflows/integration-test.yml` | Nightly schedule for Level 2. |
| `infra/aws/bootstrap/integration-test-role.tf` | Narrow-OIDC IAM role for the nightly integration job. |

## Nightly CI

`.github/workflows/integration-test.yml` runs Level 2 every night
at 03:00 UTC. It uses OIDC to assume
`blitzlog-integration-test-role` (narrow trust: only this
workflow can assume it) with `ssm:GetParameter` / `PutParameter` /
`DeleteParameter` scoped to
`/blitzlog/<env>/ephemeral/gh/integration-test/repo/integration-test-*`. A
failed nightly run surfaces in the GitHub Actions UI under the
`integration-test` workflow.

The grant lives in `infra/aws/bootstrap/integration-test-role.tf`
(an operator-applied stack). It must cover the param name the
Level 2 test writes to; the Level 1 guard
`test_integration_test_role_grants_the_level2_param_prefix` in
`tests/test_watchdog_credential_poll_e2e.py` fails CI when the two
drift apart (issue #182).

To trigger an ad-hoc run, use `gh workflow run integration-test.yml`
from the repo root.

## Manual Level 3 procedure

`scripts/test-dev-spot.sh` automates this. The manual version
below is for operators who want to debug a specific iteration or
inspect the host state mid-run.

### Cost and time

- 1 × t4g.medium spot in ap-east-1 for ~10 min ≈ $0.01.
- 10 refresh iterations × 35 s = ~6 min observation.
- Total wall clock: ~10 min.

### Step 0 — pick a throwaway issue number

Pick an issue number that is NOT in use as a blitzlog issue. The
token's SSM param is namespaced by issue, so a throwaway number
keeps the test isolated:

```bash
ISSUE=999999
```

### Step 1 — find the current dev AMI

```bash
AMI_ID=$(aws ssm get-parameter \
    --name /blitzlog/dev/agent-ami-id-docker-ubuntu \
    --region ap-east-1 \
    --query Parameter.Value --output text)
echo "Will launch: $AMI_ID"
```

### Step 2 — launch a t4g.medium spot

Pick the dev VPC + subnet + security group. The instance profile
must be `blitzlog-dev-agent-instance-profile` (the same one
real blitzlog runs use; the role grants SSM read on
`/blitzlog/dev/ephemeral/*` and the watchdog's other AWS calls).

```bash
INSTANCE_ID=$(aws ec2 run-instances \
    --image-id "$AMI_ID" \
    --instance-type t4g.medium \
    --subnet-id "$SUBNET_ID" \
    --security-group-ids "$SG_ID" \
    --iam-instance-profile Name=blitzlog-dev-agent-instance-profile \
    --instance-market-options 'MarketType=spot' \
    --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=blitzlog-token-refresh-debug}]' \
    --query 'Instances[0].InstanceId' --output text)
echo "Launched: $INSTANCE_ID"
aws ec2 wait instance-running --instance-ids "$INSTANCE_ID"
PUBLIC_IP=$(aws ec2 describe-instances \
    --instance-ids "$INSTANCE_ID" \
    --query 'Reservations[0].Instances[0].PublicIpAddress' \
    --output text)
echo "Public IP: $PUBLIC_IP"
```

### Step 3 — stop the systemd unit, run the watchdog by hand

The AMI's systemd starts `blitzlog-agent.service` on boot, which
runs `watchdog.sh`. We don't want that — we want to control the
watchdog's environment to use the throwaway issue + a 30-second
poll interval.

```bash
ssh -i ~/.ssh/blitzlog-dev.pem ubuntu@"$PUBLIC_IP" <<'EOF'
sudo systemctl stop blitzlog-agent
sudo systemctl disable blitzlog-agent
EOF
```

### Step 4 — set up the env the way the bootstrap would

Pick a real image that's already pushed (any tag from a recent
release will do — the watchdog only `docker load`s it):

```bash
IMAGE_TAG=$(aws ec2 describe-images \
    --image-ids "$AMI_ID" \
    --query 'Images[0].Tags[?Key==`AgentTag`].Value' \
    --output text --region ap-east-1)
```

Write the env files. Note `BLITZLOG_TOKEN_POLL_INTERVAL=30` is
the override for the debug session.

```bash
ssh -i ~/.ssh/blitzlog-dev.pem ubuntu@"$PUBLIC_IP" <<EOF
sudo mkdir -p /root
sudo tee /root/blitzlog.env >/dev/null <<ENVEOF
AGENT_IMAGE_REPO=ghcr.io/great-wall-connect/blitzlog-agent
AGENT_IMAGE_TAG=${IMAGE_TAG}
ENVEOF
sudo tee /etc/blitzlog.env >/dev/null <<ENVEOF
MODE=assisted
ISSUE_NUMBER=${ISSUE}
REPO=great-wall-connect/blitzlog
BLITZLOG_ENV=dev
S3_LOGS_BUCKET=gwc-blitzlog-agent-logs
SESSION_ARCHIVE_BUCKET=gwc-blitzlog-agent-logs
SESSION_ARCHIVE_PREFIX=dev/sessions
S3_LOG_PREFIX=dev/logs
GITHUB_TOKEN_SSM_PARAM=/blitzlog/dev/ephemeral/gh/${REPO}/${ISSUE}
BLITZLOG_TOKEN_POLL_INTERVAL=30
AWS_REGION=ap-east-1
ENVEOF
EOF
```

### Step 5 — seed SSM with a known initial token

```bash
INITIAL_TOKEN="ghp_initial_debug_token_aaaa"
aws ssm put-parameter \
    --name "/blitzlog/dev/ephemeral/gh/${REPO}/${ISSUE}" \
    --type SecureString \
    --value "${INITIAL_TOKEN}" \
    --overwrite \
    --region ap-east-1
```

### Step 6 — run the watchdog in the background

In one terminal:

```bash
ssh -i ~/.ssh/blitzlog-dev.pem ubuntu@"$PUBLIC_IP"
sudo nohup /usr/local/bin/watchdog.sh > /tmp/watchdog.out 2>&1 &
```

In another terminal, watch the host log:

```bash
ssh -i ~/.ssh/blitzlog-dev.pem ubuntu@"$PUBLIC_IP" \
    'tail -f /var/log/backend-bootstrap.log'
```

You should see within ~30 s:

- `Started token refresh poll loop (pid=…, interval=30s)` (the
  loop came up).
- A first `Token change detected; rewriting credential files`
  after the loop reads the seeded SSM value (the loop's first
  tick always writes, even when the value matches `last`).

### Step 7 — drive a refresh

In a third terminal, invoke the Lambda directly with
`action == "refresh"`:

```bash
for ITER in 0 1 2 3 4 5 6 7 8 9; do
    echo "=== iteration $ITER ==="
    aws lambda invoke \
        --function-name blitzlog-dev-webhook \
        --payload "$(jq -nc \
            --argjson issue ${ISSUE} \
            --arg instance "${INSTANCE_ID#i-}" \
            --arg repo great-wall-connect/blitzlog \
            --argjson iter ${ITER} \
            '{action: "refresh", issue: $issue, instance: $instance, repo: $repo, iteration: $iter}')" \
        --cli-binary-format raw-in-base64-out \
        /tmp/refresh-${ITER}.json \
        --region ap-east-1 \
        --query 'StatusCode' --output text
    cat /tmp/refresh-${ITER}.json
    echo
    sleep 35
done
```

### Step 8 — observe the file rewrites

In the host (or another terminal), check that the credential
files reflect the new value within ≤ 30 s of each refresh:

```bash
ssh -i ~/.ssh/blitzlog-dev.pem ubuntu@"$INSTANCE_ID" \
    'cat /root/.git-credentials.d/github'
ssh -i ~/.ssh/blitzlog-dev.pem ubuntu@"$INSTANCE_ID" \
    'cat /root/gh-config/'"$INSTANCE_ID"'/hosts.yml'
ssh -i ~/.ssh/blitzlog-dev.pem ubuntu@"$INSTANCE_ID" \
    'tail -f /var/log/backend-bootstrap.log | grep -E "Token change|Started token|Scheduled refresh"'
```

You should see:
- `Started token refresh poll loop (pid=…, interval=30s)` once.
- `Token change detected; rewriting credential files` once per
  successful refresh.
- `Credential files updated: git credential + gh hosts now hold the
  new token` once per successful refresh — the completion of the
  swap, logged after both files hold the new token.
- `Scheduled refresh event: name=refresh-issue-${ISSUE}-iter-…`
  per refresh invocation.

### Step 9 — verify the chain ends at iteration 9

After the iteration-9 invocation, confirm no iteration-10
schedule was created:

```bash
aws scheduler list-schedules \
    --group-name blitzlog-dev-token-refresh \
    --region ap-east-1 \
    --query "Schedules[?contains(Name, 'refresh-issue-${ISSUE}-iter-10')].Name" \
    --output text
```

The output must be empty. The chain ends naturally at
iteration 9.

### Step 10 — tear down

```bash
aws ec2 terminate-instances --instance-ids "$INSTANCE_ID" --region ap-east-1
aws ssm delete-parameter \
    --name "/blitzlog/dev/ephemeral/gh/${REPO}/${ISSUE}" \
    --region ap-east-1
for ITER in 0 1 2 3 4 5 6 7 8 9 10; do
    aws scheduler delete-schedule \
        --name "refresh-issue-${ISSUE}-iter-${ITER}" \
        --group-name blitzlog-dev-token-refresh \
        --region ap-east-1 2>/dev/null || true
done
```

## What to look for when something is wrong

| Symptom | Likely cause |
|---|---|
| `Token change detected` doesn't fire within `BLITZLOG_TOKEN_POLL_INTERVAL` | Poll loop isn't alive; check `kill -0 $BLITZLOG_TOKEN_POLL_PID`. If dead, the watchdog's post-container cleanup or a `set -e` abort killed it. |
| `Token change detected` fires but `Credential files updated` does not | The swap failed. The line right above it says why (the staging file could not be written, or the ownership could not be copied onto it). The previous token stays in the files and the next tick retries. |
| File mtime updates but content is wrong | The library's printf format changed; check `_bl_tokenpoll_write_git_creds` / `_bl_tokenpoll_write_gh_hosts_yml` against `git credential fill` / `yaml.safe_load`. |
| `gh auth status` shows the old token in the container | The bind mount source (`/root/gh-config/${INSTANCE_ID}`) and the write path drifted apart. Compare the `mkdir -p "/root/gh-config/${INSTANCE_ID}"` (mkdir) vs the `_bl_tokenpoll_write_gh_hosts_yml` call (write) vs the `-v` bind mount (bind mount) in `watchdog.sh`. |
| Lambda returns 200 but SSM doesn't change | `get_github_app_token` returned an empty string (likely bad GitHub App credentials). Check `aws ssm get-parameter-history --name /blitzlog/dev/ephemeral/gh/${REPO}/${ISSUE} --region ap-east-1` to see what the Lambda actually wrote. |
| `blitzlog-dev-webhook` invocation returns 500 | The Lambda's `action == "refresh"` branch is throwing; check CloudWatch logs for the `blitzlog-dev-webhook` log group. |
| `kill -0 $BLITZLOG_TOKEN_POLL_PID` after SIGTERM still succeeds | The loop's `trap 'exit 0' TERM` was removed; the SIGKILL escalation in `watchdog.sh` is the safety net. |
| Nightly CI fails on Level 2 | Check the GitHub Actions run for the actual `aws ssm put-parameter` / `delete-parameter` errors. The most common cause is the integration-test IAM role not being applied (`terraform apply` in `infra/aws/bootstrap/`). |
| Nightly CI fails with `AccessDeniedException` on `ssm:PutParameter` | The deployed role's grant no longer covers the param name the test writes to. Compare the `Resource` list in `infra/aws/bootstrap/integration-test-role.tf` with `INTEGRATION_TEST_PARAM_PREFIX` in `tests/test_watchdog_credential_poll_e2e.py`, then re-apply the bootstrap stack (issue #182). |
