# The Scrummaster's ZeroClaw surface — what v0.8.6 actually is

This directory holds the **cloud-agnostic** Scrummaster assets. Both the
AWS and the Alicloud deployment render from here, so the policy that
governs the trigger-label carve-out exists in exactly one place.

Everything in this file was **verified against the pinned image**, not
against the published documentation:

```bash
docker pull ghcr.io/zeroclaw-labs/zeroclaw:default-features-v0.8.6
docker run --rm -v "$PWD/cfg:/cfg" -e ZEROCLAW_CONFIG_DIR=/cfg \
  ghcr.io/zeroclaw-labs/zeroclaw:default-features-v0.8.6 config schema
```

Ground truth came from three places: `zeroclaw config schema` (a 1.87 MB
JSON Schema), the strings in the `zeroclaw` binary, and live
`doctor` / `daemon` / `agent` runs against the image — including an
agent turn driven by a stub model provider, which is how the tool list
and the tool schemas were captured.

> **The docs are ahead of the pinned release.** `docs.zeroclaw.com`
> renders `schema_version = 4`; the v0.8.6 binary supports **3** and
> refuses the newer one:
>
> ```
> Error: config schema_version 4 is newer than this binary supports (3)
> ```
>
> Anything read off the docs site has to be re-verified against the
> binary. The findings below are the re-verified versions.

---

## 1. The image has no shell and no CLI tools

The image is a Bazel-built Debian-13 rootfs. Its build history contains
only `base-files`, `netbase`, `tzdata`, `media-types`, `libc6`,
`libssl3t64`, `libzstd1`, `zlib1g`, `libgomp1`, `libstdc++6`,
`libgcc-s1`, `gcc-14-base`, `cacerts` — plus three `COPY` layers:
`/usr/local/bin/zeroclaw`, `/usr/local/bin/zerocode` and the web
dashboard. `/usr/bin` and `/bin` are **empty**.

| Tool | Present |
|---|---|
| `/bin/sh`, `/bin/bash`, `/bin/dash`, `/bin/busybox` | no |
| `gh`, `git`, `curl`, `jq`, `python3`, `aws`, `openssl` | no |
| package manager (`apt`, `dpkg`, `apk`) | no |

ZeroClaw's own `doctor`, run inside the container, says so:

```
[environment]
  ⚠️  git not found in PATH
  ⚠️  neither $SHELL nor %ComSpec% is set
  ⚠️  curl not found in PATH
[cli-tools]
  ⚠️  No CLI tools found in PATH
```

**Consequence.** Every design in the epic that ran `gh`, `aws`, `jq` or a
shell script *inside* the container cannot work. The image does not need
them, because ZeroClaw implements the interesting parts natively.

---

## 2. The native tool set — 44 tools, and how the agent gets them

A live agent turn against a stub provider captures the tool list
ZeroClaw actually sends. It is **44 tools**:

```
TodoWrite          ask_user            backup             calculator
canvas             channel_room        content_search     cron_add
cron_list          cron_remove         cron_run           cron_runs
cron_update        delegate            escalate_to_human  file_edit
file_read          file_write          git_forge          git_operations
glob_search        http_request        image_info         llm_task
memory_export      memory_forget       memory_purge       memory_recall
memory_store       model_routing_config model_switch      poll
proxy_config       reaction            schedule           send_message_to_peer
send_via           sessions_current    sessions_history   sessions_list
sessions_send      shell               spawn_subagent     web_fetch
```

Three of these replace whole subsystems the issues had planned to build.

### `git_forge` — the GitHub API, natively

> Operate on a git forge (GitHub/Gitea) through the git channel. Actions:
> 'describe' returns the resource/action grid and endpoint shapes; a
> typed call takes `{resource, action, repo, ...}` for
> milestone/label/issue/pull/review/reviewer/comment (validated beyond a
> bare 2xx); 'raw' takes `{method, path, body}` for any endpoint not yet
> typed. Call 'describe' first when unsure.

Its parameters are `action`, `resource`, `repo`, `number`, `labels`,
`name`, `new_name`, `title`, `body`, `state`, `milestone`, `reviewers`,
`comment_id`, `color`, `description`, `merge_method`, `commit_title`,
`commit_message`, `draft`, `head`, `base`, `page`, `per_page`, `event`,
`method`, `path`, `channel`.

`action = "describe"` returns the live grid (verified output):

```
[comment]   create  POST   repos/{repo}/issues/{number}/comments {body}
            delete  DELETE repos/{repo}/issues/comments/{comment_id}
            list    GET    repos/{repo}/issues/{number}/comments
[issue]     close   PATCH  repos/{repo}/issues/{number} {state:closed, state_reason: …}
            list    GET    repos/{repo}/issues?state=open {state?, labels?, per_page?, page?}
            read    GET    repos/{repo}/issues/{number}
            update  PATCH  repos/{repo}/issues/{number} {title?, body?, milestone?}
[label]     add     POST   repos/{repo}/issues/{number}/labels {labels:[..]}
            create  POST   repos/{repo}/labels {name, color, description?}
            delete  DELETE repos/{repo}/labels/{name}
            list    GET    repos/{repo}/labels
            remove  DELETE repos/{repo}/issues/{number}/labels/{name}
            update  PATCH  repos/{repo}/labels/{name} {new_name?, color?, description?}
[milestone] create/list/read/update/delete …
[pull]      close/create/files/list/merge/read/update …
[review]    create  POST   repos/{repo}/pulls/{number}/reviews {event: APPROVE|REQUEST_CHANGES|COMMENT, body?}
            list    GET    repos/{repo}/pulls/{number}/reviews
[reviewer]  list/remove/request …
```

So the two calls the dispatch carve-out needs are:

```json
{"action": "read", "resource": "issue", "repo": "owner/repo", "number": 42}
{"action": "add",  "resource": "label", "repo": "owner/repo", "number": 42,
 "labels": ["autonomous"]}
```

### Why the agent must NOT get `git_forge`

`git_forge` is the whole GitHub API in one tool. The allow-list in the
risk profile is a list of **tool names**, so `git_forge` cannot be
narrowed to "add a label and nothing else" — a tool that can `merge` a
pull request, `close` an issue, `delete` a label and post an `APPROVE`
review is one entry in that list.

The four-rule trigger-label carve-out in `AGENTS.md` is only worth
anything if it is enforced **in code**. If the agent holds `git_forge`,
the enforcement is a paragraph of system prompt against an LLM that also
holds the ability to merge pull requests.

So the config template gives the agent `http_request` and a host-side
dispatch service, and keeps `git_forge` out of `allowed_tools`. The
dispatch service exposes exactly three operations — read an issue, list
its labels, add a label — and enforces the four rules before it applies
anything. `git_forge` stays available for a future decision, documented
in this file rather than quietly enabled.

### `http_request` — and how a secret stays out of the model's context

> Optional HTTP headers as key-value pairs. Use `auth_secret` for
> Authorization values that should come from config secrets.
> Name of a secret in `[http_request.secrets]` to send as the
> Authorization header. Secret entries may be literal, encrypted, or
> **environment-backed as `${ENV_VAR}`**.

```toml
[http_request]
enabled = true
allowed_domains = ["api.github.com"]
allowed_private_hosts = ["dispatch.internal:8080"]
secrets = { dispatch = "${DISPATCH_TOKEN}" }
```

A tool call names the secret (`auth_secret = "dispatch"`) and the
runtime substitutes the **environment variable's value** into the
`Authorization` header. The token never enters the model's context,
never appears in `ps`, and never lands in a tool argument.

`auth_secret` names are restricted to `[A-Za-z0-9_-]` and 64 characters.

`http_request` is also an SSRF boundary: `allowed_domains` is
allow-listed, and the cloud metadata ranges (`169.254.0.0/16`,
`168.63.129.16`, `100.100.100.200`, `fd00:ec2::/64`, `fd20:ce::254`)
are blocked **unconditionally** — they cannot be allow-listed.

### The approval gate is real, and it is a prompt

With `git_forge` in the risk profile but not in `auto_approve`, a live
turn produced:

```
🔧 Agent wants to execute: git_forge
   action: describe, repo: great-wall-connect/blitzlog
   [Y]es / [N]o / [A]lways for git_forge:
```

and then looped until the runtime's own circuit breaker fired
(`tool 'git_forge' called 5 times consecutively with identical
arguments`) and the iteration cap was hit. Moving `git_forge` into
`auto_approve` removed the prompt.

So: `auto_approve` = never ask, `always_ask` = always ask, `level =
"supervised"` = ask for anything risky. An unattended agent must have
its tools in `auto_approve` — which is exactly why the *tool surface*
has to be narrow, since there is no per-action gate.

### `escalate_to_human` — the operator alert channel

> Escalate a situation to a human operator with urgency routing. Sends
> a structured message to the active channel. High/critical urgency also
> notifies any channels listed in `[escalation] alert_channels` …

This is the "agent started" / "run failed" notification, from inside the
agent, with no host-side watcher in the loop.

### `cron_*` — the scheduled-briefing mechanism

`cron_add`, `cron_list`, `cron_run`, `cron_runs`, `cron_update`,
`cron_remove` are tools the agent calls. The declarative form is
`[cron.<alias>]` with `schedule` and `delivery.channel`. There is no
`sop run` subcommand, and no `[sop.morning_briefing]` cron field.

### `git_operations` — native git

A Rust implementation of git status/stage/commit — no `git` binary. Not
needed by the Scrummaster, but it explains why the missing binary is not
a limitation for most of the surface.

---

## 3. The GitHub token problem is already solved — by ZeroClaw

This is the largest simplification in the whole epic.

`[channels.git.<alias>]` is a first-class **GitHub App** client:

> GitHub authenticates as a GitHub App: a short-lived RS256 JWT signed
> with the app's private key is exchanged for per-installation access
> tokens. … Inbound issue/PR comments are polled from the forge REST
> API, so the daemon needs no inbound network exposure.

```toml
[channels.git.git]
enabled = true
provider = "github"
app_id = 123456
installation_id = 789012
private_key_path = "/etc/zeroclaw/<login>/app.pem"
repos = ["owner/repo"]
```

`private_key_path` is read **at first use**, not at startup — pointing it
at a missing file does not fail the boot — so the key can be rotated
without restarting the daemon.

ZeroClaw mints the installation tokens and refreshes them internally
across GitHub's 1-hour cap. That removes, from the blitzlog side:

- the host-side token-refresh timer (`zeroclaw-token-refresh@.service`);
- the Lambda mint path and its recurring scheduler rule;
- the secret-store parameter namespace for the live token;
- the host poll loop, its verify-before-publish probe, and the atomic
  credential-file swap;
- the `GITHUB_TOKEN=$(cat …) gh …` tool prefix, which failed its own
  acceptance criterion (the token lands in `/proc/<pid>/environ`);
- `gh` itself, which is not in the image.

What remains is: the App private key, written to a file by the host and
mounted read-only into the container.

> **Not yet verified:** the exact `channel` key the `git_forge` tool
> expects for a non-default git-channel alias. `action = "describe"`
> routed correctly without the parameter, but a typed call against a live
> installation is needed to settle it. The template names the alias
> `git` so the tool's documented default (`'git'`) is the likeliest
> match; confirm before relying on it.

---

## 4. The config schema, as the binary sees it

### `schema_version = 3`

Not 4. The binary rejects anything newer.

### The provider

```toml
[providers.models.minimax.<alias>]
model = "MiniMax-M3"
endpoint = "intl"        # cn | intl
context_window = 1000000
```

- `minimax` is a **first-class typed slot**. There is no `openai_compat`
  slot — `custom` is the OpenAI-compatible escape hatch, and it is not
  needed here.
- `endpoint = "intl"` resolves to `https://api.minimax.io/v1`. Leaving
  `uri` unset is correct; the typed endpoint supplies it.
- There is **no `api_key_env` field**. The key is the secret `api_key`
  field, or the schema-mirror env override
  `ZEROCLAW_providers__models__minimax__<alias>__api_key`.
  Verified: with that variable set, `doctor` reports
  `✅ minimax.scrummaster: API key configured`.
- `live model listing is not supported for this model_provider` is
  expected, not a defect.
- `context_window` should be set: the fallback is 32 000 tokens, far
  below MiniMax-M3's real limit.

### Policy lives in `risk_profiles`, not `security`

```toml
[risk_profiles.<alias>]
level = "supervised"        # readonly | supervised | full
sandbox_backend = "landlock"
sandbox_enabled = true
workspace_only = true
allowed_tools = [...]       # closed set of tool names
always_ask = [...]          # always require approval
auto_approve = [...]        # never require approval
excluded_tools = [...]
forbidden_paths = [...]
deny_all_tools = false
block_high_risk_commands = true
require_approval_for_medium_risk = true
```

There is no `[security] autonomy` / `workspace_only` /
`allowed_directories` / `tool_receipts`, and no `[security.sandbox]`.
`workspace_only` does exist — under `risk_profiles.<alias>`.

Two semantics worth writing down:

- `allowed_tools` omitted = **unrestricted**. `allowed_tools = []` is
  *also* unrestricted (legacy state) and does **not** mean deny-all —
  `deny_all_tools = true` is the deny-all switch.
- Runtime-discovered MCP tools (names containing `__`) are auto-admitted
  into a non-empty `allowed_tools` list. The exception does **not** apply
  to per-run lists (a cron job's `allowed_tools` is a strict
  intersection).

### `[tools]` is a selection, not a permission

```toml
[tools]
optional = ["*"]    # or [] for the eleven core tools
```

> Optional model-visible built-ins (`[tools]`). The default is full …
> **Selection never grants execution permission.**

Permission comes from the risk profile.

### The agent, the workspace, and the system prompt

```toml
[agents.<alias>]
model_provider = "minimax.<alias>"
risk_profile = "<alias>"
channels = ["telegram.<alias>"]
workspace = { path = "/zeroclaw-data/workspace" }
```

There is **no `system_prompt_file`**. `doctor` reports the persona files
by name:

```
⚠️  [scrummaster] SOUL.md not found (optional)
⚠️  [scrummaster] AGENTS.md not found (optional)
```

`SOUL.md` is the identity, `AGENTS.md` the operating instructions, both
in the agent's workspace. `[agents.<alias>.identity]` controls how
`IDENTITY.md` / `SOUL.md` are rendered.

### Memory

```toml
[storage.sqlite.<alias>]
path = "/zeroclaw-data/data/memory.db"

[memory]
backend = "sqlite.<alias>"
search_mode = "bm25"
```

`backend` is a **dotted reference** to a storage instance
(`<backend>.<alias>`), not a free-form backend name. There is no
`memory_backend` or `memory_path` field. `search_mode = "bm25"` avoids
the "hybrid search with no embedding provider" warning.

### Telegram

```toml
[channels.telegram.<alias>]
enabled = true
bot_token = "…"      # or ZEROCLAW_channels__telegram__<alias>__bot_token
```

**There is no `allowed_user_ids`** on the Telegram channel in v0.8.6
(`allowed_users` exists only for LINE and WeCom). Authorization is a
**pairing handshake**: the daemon prints a one-time code at startup —

```
🔐 Telegram pairing required. One-time bind code: 112460
   Send `/bind <code>` from your Telegram account.
```

— and the operator sends `/bind <code>` once. After that the bound
account is the authorised one and other user ids are rejected.

This satisfies the requirement the issue wrote as "a message from a
different Telegram user-id is rejected", and it is stronger than the
config allow-list that was proposed: no Telegram user id has to live in
the config, in the secret store, or in the rendered file.

### Paths and environment

- `ZEROCLAW_CONFIG_DIR` pins **both** the config directory and the data
  directory under it: *"ZEROCLAW_CONFIG_DIR is set; ZEROCLAW_DATA_DIR is
  ignored (CONFIG_DIR pins both the config directory and the data
  directory under it)."*
- `ZEROCLAW_CONFIG_DIR=/cfg` ⇒ config file `/cfg/config.toml`, workspace
  `/cfg/data`.
- The image sets `ZEROCLAW_DATA_DIR=/zeroclaw-data/data`,
  `HOME=/zeroclaw-data`, `WORKDIR=/zeroclaw-data`, `USER 65534:65534`,
  `EXPOSE 42617/tcp`.

---

## 5. The assumptions the child issues got wrong

Every row is a place where #136–#142 and #162 diverge from the binary.

| Issue | Assumed | Actual |
|---|---|---|
| #137 | `[providers.models.openai_compat.minimax]` | `[providers.models.minimax.<alias>]` — no `openai_compat` slot |
| #137 | `api_key_env = "MINIMAX_API_KEY"` | no such field; secret `api_key` or `ZEROCLAW_providers__models__minimax__<alias>__api_key` |
| #137 | (nothing) | `schema_version = 3` is required |
| #137 | `[security] autonomy / workspace_only / allowed_directories / tool_receipts` | `[risk_profiles.<alias>]`; `level` is `readonly\|supervised\|full` |
| #137 | `[security.sandbox] backend = "landlock"` | `risk_profiles.<alias>.sandbox_backend` |
| #137 | `memory_backend` / `memory_path` | `[storage.sqlite.<alias>].path` + `memory.backend = "sqlite.<alias>"` |
| #137 | `system_prompt_file` | `SOUL.md` / `AGENTS.md` in the agent workspace |
| #138 | `allowed_user_ids = [...]` | pairing handshake (`/bind <code>`) |
| #138 | `zeroclaw plugin install <list>` | no `plugin` subcommand; use `skills`, `mcp_bundles`, or nothing |
| #138 | `bot_token_env` | secret `bot_token` field / schema-mirror env var |
| #139 | host-side timer mints the token with the App key | ZeroClaw's git channel mints and refreshes it |
| #139 | `GITHUB_TOKEN=$(cat …) gh …` | `git_forge`; and `http_request` + `auth_secret` for anything else |
| #139 | token refresh every 30 min | ZeroClaw refreshes internally across the 1-hour cap |
| #140 | `tools.allow` / `tools.deny` with command strings | `risk_profiles.<alias>.allowed_tools` / `always_ask` / `auto_approve` (tool names) |
| #140 | `gh issue edit --add-label` | `git_forge` — or, better, a host-side dispatch service |
| #140 | `aws ec2 describe-instances`, `aws s3 cp` | no `aws` CLI in the image; `http_request` cannot SigV4-sign, so these stay host-side |
| #141 | watcher + Telegram ping | `escalate_to_human` from inside the agent; EC2 detection still host-side |
| #142 | `[sop.morning_briefing]` with a cron field | `[cron.<alias>]` with `schedule` + `delivery.channel`, or the `cron_add` tool |
| #142 | `zeroclaw sop run morning_briefing` | no `run` subcommand (`list/validate/show/approve/deny/pending/logs/graph/delete/rename`) |
| #136 | alias = the GitHub login | alias grammar forbids hyphens and uppercase — `daniel-sarosi-gwc` must be sanitised |
| — | `daemon --config <file>` | no `--config` flag; `ZEROCLAW_CONFIG_DIR` or `--config-dir` |
| — | data dir under `/var/lib/zeroclaw` | the image's data dir is `/zeroclaw-data/data`, `HOME=/zeroclaw-data` |

---

## 6. A note on `native_tools`

With a **custom** provider slot (`[providers.models.custom.<alias>]`)
the agent receives **zero** tools unless `native_tools = true` is set on
the alias — the tool schemas are never sent to the model. This bit the
spike: with the stub provider in place, the agent had no tools at all
until the flag was added, and the dump showed `tool_count = 0`.

The typed `minimax` slot is unaffected. Recorded here because it is the
kind of thing that silently produces an agent that can do nothing.

---

## 7. Files in this directory

| Path | What |
|---|---|
| `zeroclaw/config.toml.tftpl` | the validated per-user config template |
| `zeroclaw/agent/SOUL.md` | the persona — lands with #137 |
| `zeroclaw/agent/AGENTS.md` | the operating instructions — lands with #137 |
| `zeroclaw/tools/dispatch.sh` | the host-side dispatch service — lands with #140 |
| `README.md` | this file |

The per-cloud trees keep only the glue: the Terraform resources, the
user-data, the Packer templates, and the secret plumbing (SSM on AWS,
OOS on Alicloud).
