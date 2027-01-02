# Docker runtime

Blitzlog agents run on EC2 spot instances that boot from a Packer-built
**minimal** AMI and launch a single Docker container that contains the
entire agent toolchain. The AMI is lean (~600MB), the cold start is fast
(~22-60s), and image iteration is fast (CI rebuild + push in ~5min vs a
~10min Packer rebuild for the older pre-baked AMIs).

## Why Docker, not pre-baked AMIs

An earlier plan baked the opencode CLI, whisper.cpp, model files, and
Python venv directly into the OS at Packer build time. That worked, but
every tool bump required a Packer rebuild (~10min, large AMI). The Docker
runtime keeps the AMI minimal and puts the toolchain in a container image
that's rebuilt and pushed to `ghcr.io/great-wall-connect/blitzlog-agent`
on every change.

The AMI bakes **one** image tarball (`/opt/blitzlog/images/blitzlog-agent.tar.gz`)
plus host extras (`awscli`, `git`, `jq`) and the host-side watchdog
(`/usr/local/bin/watchdog.sh`, `/usr/local/bin/load-image.sh`).

## Image

- **Repository**: `ghcr.io/great-wall-connect/blitzlog-agent`
- **Tags**: semver (`2.1.0`) for prod; `latest` mirrors the most recent push
- **Architecture**: `linux/arm64`
- **Base**: `python:3.12-slim` (debian, glibc) — multi-stage build
- **User**: the container runs as uid 0 — `dpkg` needs root to install a
  project's build dependencies (issue #174) — but with **no capabilities**
  (`--cap-drop=ALL`). `HOME=/home/blitzlog` (see [the container
  boundary](#security-the-container-boundary))
- **Contents**:
  - whisper.cpp prebuilt aarch64-linux-gnu CLI (pinned to `v1.7.6`)
  - `pywhispercpp`, `python-multipart`, `imageio-ffmpeg` (Python deps)
  - `@opencode/cli` (OpenCode 2, npm, version-pinned)
  - `@grinev/opencode-telegram-bot` (npm)
  - opencode plugins (including the `shutdown` tool), baked into
    `/opt/blitzlog/opencode/` and copied into `$HOME/.config/opencode/`
    on boot
  - `git`, `curl`, `jq`, `libgomp1`, `ca-certificates`
- **No `awscli` / no `boto3`**: the container has zero AWS credentials. The
  host does all SSM/S3 work and passes results via env vars + mounted files.

The whisper model file (`ggml-<stt_model>.bin`) is **not** baked into the
image. It's downloaded by the host at boot from
`s3://${STT_MODELS_BUCKET}/models/`, so the image is model-agnostic and
switching models doesn't require an image rebuild.

## Image version pinning

The release workflow (`.github/workflows/release.yml`) is the source of
truth: it tags each image build with `v{X.Y.Z}` (release) or
`v{X.Y.Z}-pr{N}` (pr-test) and bakes a corresponding AMI. The Packer
build receives `agent_image_tag` via `-var` from the workflow.

`infra/aws/packer/docker-images.pkrvars.hcl` is the **default** for local
debug builds only; the release workflow overrides it. Its current value
is a relic from before the release pipeline landed — bumping it is no
longer the canonical way to ship a new image version.

## AMI

One AMI per env (`prod` / `dev`), published to:

- `/blitzlog/<env>/agent-ami-id-docker-ubuntu` (Canonical Ubuntu 26.04 LTS arm64)

The Lambda reads this SSM parameter via `get_agent_ami()` in
`lambda/ec2.py`, with fallback to the Canonical-published Ubuntu 26.04
LTS arm64 minimal AMI (the same one Packer uses as `source_ami_filter`).

Build pipeline:
- `infra/aws/packer/agent-docker-ubuntu.pkr.hcl`

## Spot interruption handling

The container does NOT poll IMDS (no `--network=host` — that would be a
security regression). The host's watchdog polls IMDS every 5 seconds for
the spot interruption notice and sends SIGTERM via:

```bash
docker stop --time=120 blitzlog-agent
```

The 2-minute window matches AWS's reclamation notice exactly. The
container's `entrypoint.sh` traps SIGTERM and lets `opencode run --agent
build` commit any in-progress work before exiting.

This replaces the previous JS-based `_SPOT_WATCHDOG_PLUGIN_JS` plugin that
polled IMDS from inside the opencode process. The plugin still exists in
`lambda/handler.py` as a deprecated no-op stub for back-compat.

## Run deadlines

A run has to end, whatever the agent does. The host watchdog owns two
deadlines:

| Knob | Default | What it stops |
|---|---|---|
| `BLITZLOG_MAX_RUN_SECONDS` | 7200 (2 h) | A run that has been going on too long. |
| `BLITZLOG_IDLE_SECONDS` | 3600 (1 h) | A run whose agent has produced no activity for this long. |

Both are enforced on the **host**, not in the container. The
container-side idle watchdog is an opencode **plugin**, so it lives and
dies with the opencode process: when opencode is OOM-killed the plugin
dies with it, the entrypoint's `wait` blocks on the telegram bot,
`docker run` never returns, and nothing is left to stop the run. A
deadline the agent can take down with it is not a deadline.

The idle deadline reads `/workspace/.activity` — a heartbeat the
`idle_watchdog` plugin refreshes while a session is **active**. It is a
separate file from `/workspace/.idle` on purpose: `.idle` is created
before the container starts, so its mtime cannot distinguish "the agent
is busy" from "the plugin has never run", and a stale `.idle` would fire
the deadline during the container's bootstrap. `.activity` only exists
once the plugin has written it, so "no file" means "no idle deadline
yet" — the run-length deadline still applies.

A deadline-triggered shutdown takes the same path as an agent-initiated
one: the host runs `assisted-shutdown.sh` **inside** the container, which
archives the session, writes `metadata.json`, notifies the user on
Telegram and touches `/workspace/.shutdown` — the one sentinel the
host's watcher polls. A container too wedged to `exec` into is escalated
to SIGKILL after a minute.

On the Alicloud path both deadlines are in force. The AWS path has
neither yet — see
[#200](https://github.com/great-wall-connect/blitzlog/issues/200).

## Host user-data (collapsed)

The current user-data is ~400 lines of install glue. With the Docker
runtime, it shrinks to ~30 lines:

```bash
# SSM reads
# Tailscale install (apt-get)
# Configure git credentials on host (mounted into container)
# Download whisper model from S3
# Write opencode.json (mounted into container)
# Write opencode plugins (mounted into container)
# Either:
#   - autonomous: /usr/local/bin/watchdog.sh
#   - assisted: docker run -d --name blitzlog-agent --restart unless-stopped ...
```

## Cold start math

| Component | Time |
|---|---|
| AMI boot | ~5-10s |
| systemd + dockerd | ~2s |
| User-data (SSM, Tailscale, git creds, model download, plugins) | ~5-10s |
| `docker load` (~150MB gzipped) | ~2-3s |
| Container startup + git clone + mise + bootstrap | ~5-30s |
| **Total** | **~22-60s** |

## CI

- **`.github/workflows/docker-images.yml`** — builds the single image.
  PRs that touch `packages/images/agent/**` build it but **do not** push
  it; `workflow_dispatch` builds and pushes to ghcr.io under a
  caller-chosen tag. The only gate is an **image-size gate** (2 GB max).
  There is **no Trivy / vulnerability gate** — an earlier version of
  this document claimed one; see issue #164.
  The image is also **run** here, under the production hardening flags:
  the smoke test (toolchain, plugins, writable paths) and two
  end-to-end tests — one proving the plugins fire, one proving the
  agent can work under the permission policy (see [the agent's
  permission policy](#the-agents-permission-policy)).
- **`.github/workflows/release.yml`** — the release pipeline. Builds +
  pushes the agent image and bakes a corresponding AMI (pr-test → dev
  AMI, release → prod AMI). Replaces what was previously a separate
  `packer-build.yml` (issue #91). The image is built once and the AWS
  and Alicloud bakes run in parallel off it (issue #202).

## Operational notes

### Rolling out a new image version

1. Open a PR. CI builds and pushes the agent image with tag
   `v{X}-pr{N}` (no `:latest`).
2. While the PR is open, dispatch `release.yml` against the PR branch
   (`gh workflow run release.yml --ref <branch>`). The workflow bakes
   a dev AMI from the image and publishes its id to
   `/blitzlog/dev/agent-ami-id-docker-ubuntu`. Dev agents pick up the
   new image immediately.
3. To cut the release, dispatch `release.yml` against `main`
   (`gh workflow run release.yml --ref main`). The workflow builds +
   pushes the `v{X.Y.Z}` + `:latest` image, bakes the prod AMI from it
   (publishing its id to
   `/blitzlog/prod/agent-ami-id-docker-ubuntu`), bumps
   `lambda/version.py`, commits with `[skip ci]` and pushes, applies
   the prod stack, and only then creates the `v{X.Y.Z}` tag and uploads
   the Lambda zip to the GitHub Release. Prod agents pick up the new
   image on next launch.

   The bump is published only after the AMI bake succeeded: it is
   computed from the last `v*` tag, so bumping before a failed bake
   would change the base of the next dispatch's computation. The tag is
   published only after the deploy: a tag is a claim that a version
   shipped. A rejected push to `main` fails the run — there is no
   release-branch fallback — and a re-dispatch after a failed deploy
   resumes on the already-bumped source.
4. No Lambda or Terraform change is required.

### Rollback

- **Image rollback**: re-tag or push a previous image tag, then re-dispatch
  `release.yml` to re-bake the AMI from it.
- **AMI rollback**: keep old AMIs in the account (Packer tags with
  timestamps; don't deregister old ones until new ones are validated).
- **Per-launch rollback**: `aws ssm delete-parameter --name
  /blitzlog/<env>/agent-ami-id-docker-<family>` falls back to the
  upstream minimal AMI.

### The agent's permission policy

OpenCode 2's `permissions` array is the agent's whole policy: the rules
are ordered and the **last** match wins, and a permission that matches
nothing resolves to `ask`. The entrypoint renders the array into
`$HOME/.config/opencode/opencode.json`
(`packages/images/agent/entrypoint.sh`, `opencode_permissions`).

That matters because the agent runs **unattended**. There is nobody to
answer a permission prompt, so an `ask` is not a question — it is an
auto-rejected tool call: the agent loses the path it was working on and
stops. The run for issue #241 downloaded a signing certificate into
`/tmp`, was auto-rejected on the `external_directory` permission, and
then exited 0 having changed nothing.

So the array states the posture instead of inheriting it:

| Permission | Effect | Why |
| --- | --- | --- |
| `read`, `glob`, `grep`, `edit`, `shell`, `webfetch`, `websearch`, `subagent` | allow on `*` | the agent's toolkit |
| `external_directory` | allow on `/tmp/*` | the container's scratch space — a tmpfs that holds no host state and dies with the container |
| `question` | deny | the container has no interactive form channel; a denial is a crisp error, a prompt is a hang |

The `external_directory` rule is deliberately narrow. The alternative —
`opencode run --auto`, whose hidden aliases are `--yolo` and
`--dangerously-skip-permissions` — approves every permission that is
not explicitly denied, which is broader than this needs and hides the
rules that are still missing.

#### The two OpenCode versions do not share a config dialect

The rule above matters more on one version than on the other, and the
two versions do not agree on how a policy is written:

| | OpenCode 1 | OpenCode 2 |
| --- | --- | --- |
| the policy | the `permission` **map** | the `permissions` **array** |
| `external_directory` by default | **asks** for every path outside `/tmp/opencode` | allows everything |
| reads a config carrying the other shape | **refuses it**: "V2 permissions are not supported by OpenCode V1" | migrates the V1 map, the V1 `agent` block and the V1 `provider` block |

So on OpenCode 2 the rule *states* the posture — the built-in agent
rules allow everything — while on OpenCode 1 it is what stops the ask.
The run for issue #241 was on **OpenCode 1**: its log carries OpenCode
1's rejection message ("The user rejected permission to use this
specific tool call."), and `/tmp` is not in OpenCode 1's whitelist,
which covers `/tmp/opencode` — opencode's own scratch dir, not the
container's.

The image ships OpenCode 2, so the shipped config stays V2-native.
The end-to-end test renders the **same** policy in OpenCode 1's
dialect and runs a real OpenCode 1 session against it (the CLI is
installed by the test — it is not in the image), then runs a control
session with the `external_directory` rule removed and asserts that
OpenCode 1 *refuses* the call. Without that control the OpenCode 1 leg
would pass on OpenCode 1's own behaviour rather than on the policy.

Three gates keep the policy honest:

- `tests/test_entrypoint_model_config.py` renders the config and
  evaluates the rules the way OpenCode does — the last match wins, and
  an unmatched permission is `ask`. It fails if any permission is left
  undecided.
- `tests/test_opencode_v1_dialect.py` pins the OpenCode 1 rendering:
  the same decisions, the same order, and — against OpenCode 1's own
  defaults — the scratch space allowed where the defaults alone ask.
- `packages/images/agent/permission-e2e-test.sh` runs a real session
  (against a mock provider on loopback) in which the model writes a
  file under `/tmp`, reads it back and downloads one — the exact shape
  of the call that was refused. The run must not ask for a permission
  at any point, on either version. CI runs it on every image build.

### A run that produced nothing is a failure

`opencode run` exits 0 even when the agent did nothing at all, and the
host used to read that as a clean run: the final autosave created a
branch at the unchanged base commit and the instance was terminated as
if the work had been done.

The autonomous path now measures the run's **output** instead:

- a run that produced **no commit of the agent's own** and opened **no
  PR** is a failed run — the exit code is non-zero, the log names the
  reason, and the issue gets a comment saying so;
- a run that committed but opened no PR is a warning, not a failure;
- the autosave checkpoints (the periodic plugin's and the final save's)
  are not counted as the agent's output: they capture what the agent
  left uncommitted, so counting them would hide the very failure this
  measures.

The commits that count are the ones **committed here** — the reflog
says so, and a timestamp does not. `git log --since` counts every
commit with a newer date, including one *fetched* from origin while
the run was going: someone else's work would then pass for the
agent's, a run that did nothing would look like a run that committed
something, and the silent success above would stay silent. A reflog
entry is written for a local commit and for nothing else, so it counts
the agent's commits and only those — and it needs no timestamp either,
because a commit the agent *inherited* was never committed here. An
agent that branches off another base brings that base's history with
it, and none of it is the agent's output.

`tests/test_autonomous_outcome.py` pins this: it clones a repository
the way the container does, pushes a commit to `origin` mid-run,
fetches it, and asserts that the run is still reported as a failure.

## Security: the container boundary

### No AWS credentials in the container

The container has **no IAM role, no AWS keys and no `aws` CLI**. The
host does all SSM/S3 work and passes results in via env vars and mounted
files. A compromised agent cannot call SSM, S3 or any other AWS API —
the credentials simply are not in the container.

### The container is *not* network-isolated

> **Correction (issue #164).** This document previously claimed *"The
> container's only network access is to the loopback (whisper-stt-shim on
> `127.0.0.1:7878`) and the opencode serve port."* That was **false**.
> The container runs on Docker's default bridge network and the EC2
> security group allows `0.0.0.0/0` (see
> `infra/aws/modules/core/ec2.tf`), so it has unrestricted general
> outbound egress. It **must** be able to reach the LLM provider API,
> `github.com` and `api.telegram.org` — that egress is what makes the
> agent work at all.

Egress lockdown is tracked separately in
[#38](https://github.com/great-wall-connect/blitzlog/issues/38).

### Runtime hardening

The `docker run` invocation that launches the agent carries a fixed set
of hardening flags. They live in **one** place —
`packages/images/agent/container-hardening.env` — which is sourced by the
host-side watchdog (baked into the AMI as
`/usr/local/bin/container-hardening.env`) and by every dev `docker run`
site in `mise.toml`, so the dev path exercises the same posture as
production.

| Flag | Effect |
|---|---|
| `--security-opt=no-new-privileges:true` | Blocks setuid elevation. Third-party npm code runs in-container at runtime (`npx -y @grinev/opencode-telegram-bot@latest`), so this is not theoretical. |
| `--cap-drop=ALL` | Drops Docker's default capability set (`CAP_NET_RAW`, `CAP_SYS_CHROOT`, `CAP_DAC_OVERRIDE`, `CAP_MKNOD`, `CAP_SETUID`/`CAP_SETGID`). The base agent path needs none of them. |
| `--pids-limit=1024` | Bounds the process count so a fork bomb cannot exhaust the host's PIDs. |
| `--init` | Runs `docker-init` as PID 1 so orphaned grandchildren are reaped instead of accumulating as zombies for the life of the run. |

**The one capability exemption.** When — and only when —
`TAILSCALE_AUTH_KEY` is set, the run additionally gets
`--cap-add=NET_ADMIN --cap-add=NET_RAW --device /dev/net/tun`. The
Tailscale daemon needs them to build the WireGuard tunnel. Every other
run gets `--cap-drop=ALL` and nothing else.

**The container cannot reach the instance metadata service.** The
container has no AWS credentials *by construction*, but the EC2
instance it runs on has an instance role — and the container shares the
host's network. Without a block, anything in the container could
assume that role and read every SSM parameter it can read, including
the GitHub App's private key and the webhook secret (issue #175).

The watchdog therefore installs a `DOCKER-USER` rule that drops traffic
from the container's network to `169.254.169.254` — that chain only
sees forwarded container traffic, so the host's own IMDS access (the
watchdog's token and region fetches) is unaffected — and passes
`AWS_EC2_METADATA_DISABLED=true` to the container so the AWS SDK
refuses IMDS as well.

The block is **fail-closed**: if the rule cannot be installed (no
iptables, no `DOCKER-USER` chain), the watchdog refuses to start the
agent and logs an `ERROR`. The first version of this rule was
best-effort — a warning, and the agent started anyway — and the gap
then went unnoticed for a release cycle, because a boundary that fails
silently is indistinguishable from one that works. The refusal path
still runs the cleanup (log upload, bot-lock release, instance
terminate), so a refused start does not strand the instance.

> The container-side Tailnet join is the **only** enrolment path in the
> project — the Lambda bootstrap no longer installs or joins Tailscale on
> the host. Before issue #164 the capability flags were passed
> *without* `--device /dev/net/tun`, so the join could never establish a
> tunnel: it logged "WARNING: tailscale up failed" and the local-LLM
> preflight fell back to cloud. The AMI now loads the `tun` module and
> creates `/dev/net/tun` (`infra/aws/packer/scripts-docker-ubuntu/01-system.sh`).

### The container runs as uid 0 — and what keeps that safe

The container runs as **root**, and that is deliberate (issue #174).

A project's `bootstrap` task installs its own build dependencies — the
documented pattern in [`BOOTSTRAP.md`](BOOTSTRAP.md) is
`apt-get update && apt-get install -y build-essential pkg-config
libssl-dev` — and `dpkg` needs both root (to run maintainer scripts)
and a writable `/usr` and `/var/lib/dpkg`. The first agent run after
issue #164's read-only-rootfs slice died with:

```
E: List directory /var/lib/apt/lists/partial is missing.
   - Acquire (30: Read-only file system)
[bootstrap] ERROR task failed
```

before the agent ever started. The alternative — baking a compiler into
the agent image — would put a C toolchain in every container for a
project that may not need one; the build toolchain is the *project's*
responsibility, and the container's package manager is what makes it
available.

uid 0 is safe here because of what surrounds it:

- **`--cap-drop=ALL`** — the agent has *no* capabilities: it cannot
  mount anything (`CAP_SYS_ADMIN`), cannot bypass file permissions
  (`CAP_DAC_OVERRIDE`), cannot make raw sockets (`CAP_NET_RAW`) and
  cannot escalate (`CAP_SETUID`/`CAP_SETGID`).
  `CapEff` is asserted by the image's smoke test, so a run that loses
  the flag fails the image instead of quietly handing the agent
  Docker's default capability set.
- **No AWS credentials in the container** — no IAM role, no keys, no
  `aws` CLI. The host does all SSM/S3 work.
- **Read-only credential mounts** — the GitHub token and the `gh` config
  are owned by the host and mounted read-only, so the agent can use
  them but cannot tamper with the host's copy.
- **A disposable filesystem** — the container's writable layer is thrown
  away when it exits, so a tampered binary does not outlive the run.
  Only `/workspace` (the agent's own clone) and `/var/log/blitzlog` are
  shared with the host, and both belong to the agent.

The image's `HOME` is a tmpfs and its writable directories are root-owned
— with `--cap-drop=ALL` there is no `CAP_DAC_OVERRIDE`, so uid 0 cannot
write into a directory owned by another uid. The host-side watchdog
`chown`s the bind-mount sources to the container's uid for the same
reason: a bind mount preserves the *source*'s ownership.

### Writable paths

The rootfs is writable (see above), so this list is not "every path the
agent may write to" — it is the set of paths kept **out of the
container's writable layer**.
`tests/test_container_hardening.py` asserts that this table matches
`BLITZLOG_WRITABLE_PATHS` / `BLITZLOG_READONLY_MOUNTS` in
`packages/images/agent/container-hardening.env`, so the list cannot
silently grow.

Writable:

<!-- writable-paths:start -->
| Path | Mode | Mechanism | What the agent writes there |
|---|---|---|---|
| `/tmp` | rw | tmpfs | Scratch space — pip/npm/node temporaries, and the tailscaled state + control socket when the Tailnet path is enabled. |
| `/home/blitzlog` | rw | tmpfs | The agent's `HOME`: the global git config, opencode's config + state, and the telegram bot's config. The project's toolchain and the package caches are deliberately NOT here — the tmpfs is RAM (half the instance's RAM), and the rust toolchain plus the npm cache filled it and killed the bot's install with ENOSPC. The entrypoint points mise, rustup, cargo and npm at the container's writable layer instead. |
| `/var/log/blitzlog` | rw | bind mount | The entrypoint's and the services' logs. The watchdog uploads them to S3 after the run. |
| `/workspace` | rw | bind mount | The cloned repository, plus the `.blitzlog/` session artifacts and the `.idle` / `.activity` / `.shutdown` signal files. |
| `/home/blitzlog/.config/gh` | rw | bind mount | The `gh` CLI's config. The host owns it and replaces `hosts.yml` on every token rotation, so the agent always sees a current token. Writable because gh migrates its own config on first use — see below. |
<!-- writable-paths:end -->

Read-only (the agent may read these, but cannot write them):

<!-- readonly-paths:start -->
| Path | Source | Why read-only |
|---|---|---|
| `/home/blitzlog/.git-credentials.d` | host credential store | The host owns the GitHub token and the token-refresh poll loop rewrites it there (issue #145). The agent must not be able to tamper with the host's copy. |
| `/opt/whisper-stt/models` | host whisper models | The Whisper model file is an input, never an output. |
<!-- readonly-paths:end -->

Everything else — `/usr/local/bin`, `/opt/blitzlog/opencode`, `/etc`,
`/usr` — is ordinary image content. The agent can write to it for the
life of the run (that is what dpkg needs), but the container's writable
layer is discarded when the container exits, so nothing persists.

> **The tmpfs mounts are `exec`, and that is not Docker's default.**
> Docker mounts every `--tmpfs` with `noexec,nosuid,nodev` unless the
> option string says otherwise (moby prepends those defaults and merges
> the caller's options on top). `nosuid` and `nodev` we want; `noexec`
> we must not have, because these mounts are where the agent's
> executables live:
>
> - mise's toolchain — `mise install` puts node, python, terraform and
>   friends under `$HOME/.local/share/mise`, and the agent has to
>   *run* them;
> - the opencode plugins (the `shutdown` tool is one of them) under
>   `$HOME/.config/opencode/plugins`;
> - `/tmp` — pip, npm and node-gyp compile and run scripts there.
>
> With Docker's default `noexec` in place, the very first `mise` call
> died with:
>
> ```
> /usr/local/bin/entrypoint.sh: 653: mise: Permission denied
> ```
>
> (dash exits 126) — the container died before the agent started, and
> the toolchain it installs would have been unusable too. The contract
> therefore passes `exec` explicitly on all three tmpfs mounts, and the
> image's smoke test proves it: it installs a binary under `/tmp` and
> runs it. No static check can see a mount flag, so that assertion has
> to happen inside the container.

> **`$HOME/.config` carries its own tmpfs, and it has to.** Docker
> creates the *missing parent* of a bind mount as `root:root 0755`. The
> gh CLI config is bind-mounted at `$HOME/.config/gh`, so Docker creates
> `$HOME/.config` itself — owned by root, inside the `$HOME` tmpfs. The
> mount point then has an owner the agent cannot rely on: with
> `--cap-drop=ALL` there is no `CAP_DAC_OVERRIDE`, so a uid-0 process
> cannot write into a directory owned by somebody else.
>
> The contract therefore mounts a second tmpfs at `$HOME/.config` owned by
> the container's uid; Docker mounts parents before children, so the
> `$HOME/.config/gh` bind then lands *inside* it (still root-owned and
> read-only, which is correct — that one is an input).
>
> The rule this encodes: **any mount point under `$HOME` needs its own
> tmpfs**, because Docker will otherwise create its parent as root. The
> image's smoke test asserts `$HOME/.config` is writable by the
> runtime uid, and the CI smoke-test step mounts a gh config at the
> same path production does — without that mount the assertion cannot
> see the failure mode, which is how a broken image was merged
> with a green CI run.

> **The project installs its own toolchain.** Every repo's `bootstrap`
> task installs its build dependencies with apt, and the container can
> do that: it runs as root with a writable rootfs (dpkg needs both),
> and apt's sandbox is pinned to root in the image so the download
> methods do not need the capabilities the contract drops. The image
> itself ships no compiler — the toolchain is the project's
> responsibility, and the image's smoke test proves the install path
> works inside the container under the production hardening flags.

> **Why the entrypoint waits for the plugins, not just the
> server.** OpenCode 2's server boots a location's services lazily: the
> first request for that location triggers the boot, and it answers
> BEFORE the plugins have registered. A plugin that fails to load is
> silent — no idle-ping, no autosave, no session archive, no shutdown
> tool — so the entrypoint polls the server's own plugin list
> (`/api/plugin`) and fails the run loudly if any `blitzlog.*` plugin
> is not `active`. The image's smoke test asserts the same thing.
>
> **Why the opencode plugins are baked outside `$HOME`.** The
> plugins (`idle_watchdog`, `periodic_autosave`, `session_archive`,
> `spot_watchdog`, `shutdown`) and the shared lib are baked
> into `/opt/blitzlog/opencode` and copied into
> `$HOME/.config/opencode` by `install-opencode-plugins.sh` on every
> boot. They cannot simply be baked into `$HOME`, because `$HOME` is a
> tmpfs and would shadow them. The copy is still "baked into the
> image" — no network, no runtime `npm install` — and the image's smoke
> test runs the same script, so the two can never disagree about what
> "installed" means.

### Credentials never enter the container's environment

The GitHub token is **not** passed to the container as an env var. The
host writes the two credential files and mounts them read-only; the
agent reads them through git's credential helper and the `gh` CLI. The
token therefore never appears in `docker inspect` or in
`/proc/<pid>/environ`.

### Git reads the credential file; it never writes it

`git credential-store` is not read-only in practice. After a
successful authentication git calls the helper's `store` operation,
and credential-store **rewrites** the file under a lock. Against the
host's read-only mount that fails with:

```
fatal: unable to get credential storage lock in 1000 ms: Read-only file system
```

git ignores a helper's exit status, so the clone still succeeds — but
every run logs a spurious `fatal:` that reads like a failed clone, and
the credential can never be updated.

The container therefore ships its own helper,
`/usr/local/bin/blitzlog-credential-helper`, which implements `get`
and nothing else. It reads the host's file on every call — the host's
token-refresh poll loop replaces that file with a rename, so the token
is always current and a read never lands on a half-written file. It
never writes it. The entrypoint wires it up with:

```sh
git config --global credential.helper \
    '!/usr/local/bin/blitzlog-credential-helper'
```

### The `gh` config is writable — deliberately, and unlike git's store

The two credential paths are asymmetric on purpose.

**git's credential store is read-only** because `git credential-store`
writes it on every authenticated operation — hence the get-only helper
above. The container never writes it.

**gh's config is writable** because gh 2.x *migrates its own config* on
first use: the host's poll loop writes only `hosts.yml`, so there is no
`config.yml` version marker next to it, and gh's migration wants to
rewrite `hosts.yml`. Against a read-only mount that fails, and the
failure is fatal to every `gh` call in the container:

```
error: failed to write config: open /home/blitzlog/.config/gh/hosts.yml:
read-only file system
```

The first agent to hit this worked around it by copying the config to a
writable directory — which quietly defeats the point: the copy is a
snapshot, while the host refreshes the token every ~50 minutes
(issue #145). The agent's `gh` then starts failing with 401s part-way
through a long task, and the token-refresh chain it was supposed to be
exercising is not.

Making the mount writable costs nothing:

- the host runs no `gh` of its own (the AMI's extras are
  `awscli`/`git`/`jq`), so that directory exists only for the container;
- the agent already holds the token — it can read it out of the
  read-only credential store — so "tampering" with the gh config buys
  it nothing;
- the host's poll loop replaces `hosts.yml` (with a rename, so the
  container never reads a half-written config), so the container keeps
  seeing a current token.

### apt's sandbox is pinned to root in the image

`--cap-drop=ALL` removes `CAP_SETUID`, `CAP_SETGID` and `CAP_CHOWN` — and
apt needs all three, because it drops privileges to the unprivileged
`_apt` user before running its download methods. With the capabilities
gone, every project bootstrap that installs build dependencies (the
documented pattern in [`BOOTSTRAP.md`](BOOTSTRAP.md)) failed with:

```
E: setgroups 0 failed - setgroups (1: Operation not permitted)
E: Method https has died unexpectedly!
```

The image therefore pins apt's sandbox to root
(`/etc/apt/apt.conf.d/99-no-sandbox`):

```
APT::Sandbox::User "root";
APT::Sandbox::Group "root";
```

The packages come from the same signed Debian archive the image itself
was built from, so apt's own privilege drop bought no trust — it only
cost the platform its ability to install the toolchain the agent is
*supposed* to install. The alternative (re-granting
`SETUID`/`SETGID`/`CHOWN` on every run) would put those capabilities
back on every agent run, including the ones that never install a
package.

> **A runtime `apt-get install` works.** The container runs as root on a
> writable rootfs (dpkg needs both), and the sandbox pin above stops
> apt from trying to drop privileges it does not have. A project's
> `bootstrap` task therefore installs its build dependencies exactly as
> [`BOOTSTRAP.md`](BOOTSTRAP.md) documents — the image's smoke test
> proves it inside the container, under the production hardening flags.
>
> The image itself ships **no compiler**: the toolchain belongs to the
> project, and a C toolchain in every container would be dead weight for
> the projects that do not need one.

**Known limitation.** `--cap-drop=ALL` also breaks anything else that
drops privileges on purpose — `useradd`/`adduser` (they call `setuid`),
`su`, and `dpkg` maintainer scripts that create system users. A project
bootstrap that does more than `apt-get install` needs the capability
set re-granted for that run; that is a consequence of the capability
drop, not something the runtime hardening can paper over.
