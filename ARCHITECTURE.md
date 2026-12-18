# Architecture

![Blitzlog system overview](./docs/architecture/system-overview.png)

A thin Packer-baked EC2 host wraps a single container (`blitzlog-agent`).
The container has **no AWS credentials** — all S3 work happens on the host.
Three shutdown triggers (user / shutdown tool, EC2 spot interruption, and
ECIM 2 reclamation) all funnel through one shared signal file so the
agent's last work always reaches S3.

## Layout

Four vertical sections, top to bottom:

1. **Header** — title + subtitle
2. **Workflow** — Trigger card on the left; a single bordered AWS services
   wrapper on the right containing Orchestration (Lambda), EC2 host, and
   Storage & secrets (S3 + SSM)
3. **Shared signal files** — four sentinel files in `/workspace/` that
   bridge host and container
4. **Container** — the `blitzlog-agent` container: services, plugins, tool

## Four shutdown flows

| Flow | Trigger | Path |
|---|---|---|
| **Normal** | User finishes → typed `/shutdown` | container tool → `assisted-shutdown.sh` → touch `.shutdown` |
| **Spot interrupt** | ECIM 2-min spot reclamation | `spot-watchdog.service` → touch `.interrupted` → plugin → `assisted-shutdown.sh` → touch `.shutdown` |
| **User shutdown** | Same as Normal, just shown separately | container tool → touch `.shutdown` |
| **Deadline** | The run went on too long, or the agent went quiet | host watchdog → `docker exec assisted-shutdown.sh` → touch `.shutdown` |

The single `/workspace/.shutdown` sentinel file is the convergence point —
four shutdown paths terminate via the same mechanism.

The deadline flow exists because the container-side idle watchdog is an
opencode **plugin**: it lives and dies with the opencode process, so an
opencode that was OOM-killed took the only in-band backstop with it. The
deadlines live on the **host**, where nothing the agent does can reach
them. The host runs the same `assisted-shutdown.sh` inside the container,
so a deadline-triggered shutdown archives the session and notifies the
user exactly like an agent-initiated one.

In force on the Alicloud path; the AWS watchdog's equivalent is tracked
in [#200](https://github.com/great-wall-connect/blitzlog/issues/200). The
diagram above still shows the AWS host's three flows, which is what that
path implements today.

## Component overview

### Lambda (`lambda/`)
- `handler.py` — webhook entrypoint. Mints a GitHub App installation token
  (default 8 h, lifetime configurable via the `GITHUB_TOKEN_LIFETIME_HOURS`
  Lambda env var — see `lambda/auth.py` for the `expires_at` request body
  and `infra/aws/modules/core/lambda.tf` for the Terraform wiring), acquires a
  free bot from the user's pool (assisted mode), launches an EC2 spot
  instance.
- `scripts/assisted.py` / `scripts/autonomous.py` — user-data builders.
- `scripts/_common.py` — shared bootstrap helpers.

### EC2 host (`infra/aws/packer/scripts-docker-ubuntu/`)
Packer-baked Ubuntu 26.04 with two systemd services:

- **`blitzlog-agent.service`** runs `watchdog.sh`, which:
  - Loads the baked image
  - Pulls `GITHUB_TOKEN` from SSM (also used by the host's git credential
    helper at `/root/.git-credentials.d/github`)
  - Passes env vars to `docker run`
  - Forks a watcher that polls `/workspace/.shutdown` and SIGTERMs the
    container when the agent invokes its shutdown tool (or the spot
    interrupt path runs `assisted-shutdown.sh`)
  - Forks a deadline watcher that stops a run which exceeded
    `BLITZLOG_MAX_RUN_SECONDS` or went quiet for `BLITZLOG_IDLE_SECONDS`
  - On container exit: uploads logs and session artifacts to S3, releases
    the bot-pool lock, terminates the EC2 instance
- **`spot-watchdog.service`** runs the host-side spot-interrupt script,
  which polls IMDS every 5 s for `spot/instance-action` and touches
  `/workspace/.interrupted` on a notice (then exits — the container's
  `spot_watchdog` plugin picks up from there).

### Container (`packages/images/agent/`)
- **`Dockerfile`** — bakes plugins, tools, and `lib/` helpers into
  `/opt/blitzlog/opencode/{plugins,tools,lib}/`, and creates the
  `blitzlog` user (uid 1000) that owns the image's `HOME`. The
  container itself runs as uid 0 — `dpkg` needs root to install a
  project's build dependencies (issue #174) — but with **no
  capabilities at all** (`--cap-drop=ALL`), which is what bounds it.
- **`install-opencode-plugins.sh`** — copies the baked components into the
  agent's `HOME` (`$HOME/.config/opencode/`) on boot. The HOME is a
  tmpfs, so anything baked under `$HOME` would be shadowed.
- **`entrypoint.sh`** — points git and `gh` at the host's read-only
  credential mounts, renders `opencode.json`, boots services.
- **`opencode/plugins/`**:
  - `idle_watchdog` — 5-min autosave, 35-min Telegram ping, and the
    agent-activity heartbeat the host's idle deadline reads
    (`/workspace/.activity`). Its own hard-shutdown timer is switched off
    where the host owns the deadline (the Alicloud path).
  - `periodic_autosave` — every 5 min, force-push to
    `autosave/issue-${ISSUE_NUMBER}`
  - `session_archive` — exports session + metadata on
    `session.idle`/`compacted`/`deleted`
  - `spot_watchdog` — polls `/workspace/.interrupted` every 5 s; on detection,
    force-pushes a fresh autosave + invokes `assisted-shutdown.sh` (which
    touches `.shutdown`, triggering the host's shutdown watcher)
- **`opencode/tools/shutdown.js`** — user-invoked shutdown. Same path as
  the spot flow: calls `assisted-shutdown.sh`, which touches `.shutdown`,
  triggering the host's shutdown watcher.
- **`opencode/lib/`** — shared plugin helpers (`log.js`, `git-autosave.js`,
  `session-archive.js`, `telegram.js`). All four plugins use these.

### Shared signal files (host-mounted)

The host bind-mounts `/workspace` into the container. Sentinel files written
by the container are visible to the host (and vice versa):

| File | Written by | Read by | Purpose |
|---|---|---|---|
| `.idle` | entrypoint.sh | host (cosmetic marker) | "container is alive" |
| `.activity` | `idle_watchdog` plugin (container), while a session is active | `watchdog.sh` deadline watcher | "the agent is still working" — the last activity timestamp |
| `.shutdown` | `assisted-shutdown.sh` (via shutdown tool OR spot_watchdog plugin OR the host's deadline watcher) | `watchdog.sh` watcher | SIGTERM trigger |
| `.interrupted` | `spot-watchdog.service` (host) | `spot_watchdog` plugin (container) | spot interrupt signal |
| `.blitzlog/session-archive-*.json` | `session_archive` plugin + `assisted-shutdown.sh` | `watchdog.sh` post-exit | S3 upload |
| `.blitzlog/metadata.json` | `assisted-shutdown.sh` | `watchdog.sh` post-exit | S3 upload |

`.activity` is a separate file from `.idle` on purpose. `.idle` is created
before the container starts, so its mtime cannot distinguish "the agent is
busy" from "the plugin has never run" — and a stale `.idle` would fire the
idle deadline during the container's bootstrap. `.activity` only exists once
the plugin has written it, so "no file" means "no idle deadline yet" and
the run-length deadline still applies.

## Key invariants

1. **Container has no AWS credentials.** All S3 work is on the host.
2. **Single autosave branch per issue** — `autosave/issue-${ISSUE_NUMBER}`.
   Multiple `git push --force` overwrites are fine; the commit message
   distinguishes them.
3. **Single shutdown mechanism** — four flows converge on
   `/workspace/.shutdown`. No parallel SIGTERM paths.
4. **The host owns the deadline** — the run-length and idle caps are
   enforced by the watchdog, not by a container-side plugin. A plugin
   dies with the process it lives in, and a run with no deadline is a
   run that bills until the platform reclaims it.
5. **Git credentials via host-side helper**, not env var. The host owns
   the credential files and bind-mounts them **read-only** into the
   container at `$HOME/.git-credentials.d/github` and
   `$HOME/.config/gh/hosts.yml`; the token is not passed to the container
   as an env var at all.

## Rebuilding the diagram

The diagram is hand-coded HTML + CSS + SVG, rendered to PNG via headless
Chromium (puppeteer). Source: `docs/architecture/system-overview.html`.

```bash
# Render to PNG. Requires puppeteer (already in node_modules via mmdc).
node docs/architecture/render.cjs
```

Edit the HTML directly to change layout/colors/labels — it's a single file,
positioned with absolute coordinates, with inline `<style>` and `<svg>`
for cards + connections.