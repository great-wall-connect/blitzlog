# @blitzlog/cli

The Blitzlog installer CLI.

Blitzlog had no installable path: a self-hoster started from a checkout
and worked through Terraform, Packer, the AWS console, GitHub settings
and two separate stacks. This package is the engine of the install
path. It inspects an environment and produces a complete install plan
**without changing anything**.

- **Issue:** [#240](https://github.com/great-wall-connect/blitzlog/issues/240)
- **Part of:** `epic:install`

## What it does

| Command | What it does | Mutates anything? |
| --- | --- | --- |
| `blitzlog doctor` | Checks the machine, the AWS account, the region, the network and the name collisions. | No |
| `blitzlog install --plan` | Produces the full phased install plan: every phase, every resource, the cost and risk, and the command the operator runs. | No |
| `blitzlog status` | Reports a recorded installation and checks the cloud against the record. | No |

The first implemented provider is **AWS**. The engine is written
against provider-neutral contracts (`src/providers/contracts.ts`), so
an Alicloud adapter can be added without touching the engine, the plan
builder or the skill.

The mutating install is a later issue (#242). It is operator-run by
design: it creates billable resources and writes credentials, so an
agent must never start it.

## Install

```bash
npm install --global @blitzlog/cli
# or
npx @blitzlog/cli doctor
```

Node 22.6 or newer is required. The CLI has no runtime dependencies
beyond the AWS SDK.

## Usage

```bash
blitzlog doctor --json
blitzlog install --plan --json --repo owner/name --region ap-east-1
blitzlog status --json
```

### Options

| Option | Default | Meaning |
| --- | --- | --- |
| `--json` | off | Write the protocol document to stdout. Diagnostics go to stderr. |
| `--plan` | off | Produce the plan instead of performing the install. |
| `--continue` | off | Continue an installation. The mutating flow (#242). |
| `--no-record` | off | Do not keep the install record the plan produced. |
| `--installation <id>` | most recent | The installation to report on. |
| `--provider <name>` | `aws` | The cloud provider. |
| `--region <name>` | `ap-east-1` | The region. |
| `--profile <name>` | ambient | An AWS shared-config profile. |
| `--environment <name>` | `dev` | The environment (`dev` or `prod`). |
| `--repo <owner/name>` | none | The repository the agent serves. |
| `--state-bucket <name>` | `gwc-infra-tf-state` | The Terraform state bucket. |
| `--agent-logs-bucket <name>` | `gwc-blitzlog-agent-logs` | The shared agent-logs bucket. |
| `--stt-models-bucket <name>` | `gwc-blitzlog-stt-models` | The shared speech-to-text models bucket. |
| `--vpc-id <id>` | the default VPC | The VPC to use. |
| `--subnet-id <id>` | the first usable subnet | The subnet to use. |

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | The command ran and found no blocker. |
| `1` | The command ran and found a blocker. The output is still valid. |
| `2` | The command could not run: bad arguments, or an unexpected failure. |

## The JSON protocol

Every read-only command writes **one** JSON document to stdout and
nothing else. Diagnostics go to stderr. The document is the contract
between the CLI and whatever drives it — a human, or the install skill
(#245).

The current schema version is **`1.0`**. A consumer that does not
recognise the version must stop rather than guess.

### The document

```jsonc
{
  "schemaVersion": "1.0",
  "command": "doctor",              // doctor | install-plan | status
  "installationId": "blz-68ff7f4c7bb9719e",
  "state": "ready",                 // unknown | not-installed | ready | blocked
                                    // | planned | in-progress | complete
  "generatedAt": "2027-01-01T08:00:00.000Z",
  "provider": "aws",
  "region": "ap-east-1",
  "accountId": "123456789012",
  "environment": "dev",
  "targetRepository": "owner/name",
  "summary": {
    "checks":  { "total": 15, "passed": 10, "warnings": 0, "failed": 0,
                 "planned": 5, "skipped": 0 },
    "blockers": 0,
    "warnings": 0,
    "phases":   { "total": 0, "complete": 0, "pending": 0, "skipped": 0 }
  },
  "checks": [ /* see below */ ],
  "blockers": [ /* see below */ ],
  "warnings": [ /* see below */ ],
  "actions": [ /* see below */ ],
  "plan": null,                     // the install plan, for install-plan
  "installation": null              // the install record, for status
}
```

### `checks`

One entry per check the command ran.

```jsonc
{
  "id": "identity.caller",          // stable, machine-readable
  "title": "Caller identity",
  "status": "pass",                 // pass | warn | fail | planned | skipped
  "detail": "acting as arn:aws:iam::123456789012:user/operator in account 123456789012",
  "phase": "preflight",             // the phase the check belongs to, or null
  "remediation": null,              // what to do about a failing check
  "data": { "accountId": "123456789012" }
}
```

`planned` means the check **cannot run yet** — it depends on a later
phase. A planned check is reported, never dropped: a check that
silently disappears is indistinguishable from a check that passed.

`skipped` means the check could not run because an EARLIER check
already established that it cannot: with no AWS credentials, the cloud
checks are skipped with the reason, rather than each one failing with
the same error.

### `blockers` and `warnings`

```jsonc
{
  "id": "network.subnet",
  "title": "No public subnet",
  "detail": "The agent instance needs a subnet that can reach the internet, and vpc-1 has none.",
  "phase": "preflight",
  "remediation": "Create a subnet whose route table reaches an internet gateway, or pass one with --subnet-id."
}
```

A blocker stops the installation. A warning does not, but the operator
should know about it before approving anything.

### `actions`

What the operator can do next.

```jsonc
{
  "id": "run-install",
  "type": "run-command",            // open-url | run-command | choose-option
                                    // | retry | inform
  "description": "Perform the installation. This creates billable resources and writes secrets, so you run it yourself.",
  "url": null,
  "command": "npx @blitzlog/cli install --continue --installation blz-68ff7f4c7bb9719e",
  "options": null,
  "requiresSecret": false
}
```

`requiresSecret` is **always** `false`, and its type admits nothing
but `false`: an action must never require the caller to collect or
transmit a secret. The CLI cannot accept a credential over a chat
channel, and an agent must not ask for one.

### `plan`

The install plan. `phases` is the versioned phase list; `resources` is
everything the install would create; `costAndRisk` is the disclosure;
`operatorCommand` is the command the operator runs.

```jsonc
{
  "schemaVersion": 1,
  "installationId": "blz-68ff7f4c7bb9719e",
  "provider": "aws",
  "region": "ap-east-1",
  "accountId": "123456789012",
  "environment": "dev",
  "targetRepository": "owner/name",
  "createdAt": "2027-01-01T08:00:00.000Z",
  "phases": [
    {
      "id": "preflight",
      "title": "Preflight",
      "summary": "Check the machine, the AWS account and the region before anything is created.",
      "status": "complete",        // pending | in-progress | complete | skipped
                                   // | blocked | failed
      "mutating": false,
      "operatorRequired": false,
      "steps": [ { "description": "...", "operatorRequired": false } ],
      "resources": [],
      "plannedChecks": []
    }
  ],
  "resources": [ { "kind": "lambda-function", "name": "blitzlog-dev-handler",
                   "phase": "core-deploy", "action": "create", "detail": "..." } ],
  "costAndRisk": [ "..." ],
  "operatorCommand": "npx @blitzlog/cli install --continue --installation blz-..."
}
```

### Errors

When a command cannot run at all, stdout still carries valid JSON:

```json
{
  "schemaVersion": "1.0",
  "error": { "code": "cli-error", "message": "...", "remediation": null }
}
```

## The phase model

The phase names and the state transitions are a contract. They are
pinned by `PHASE_SCHEMA_VERSION` in `src/phases.ts` and enforced by
`tests/phases.test.ts`.

| Phase | Mutating | What it does |
| --- | --- | --- |
| `preflight` | no | Check the machine, the account and the region. |
| `github-connection` | yes | Create the GitHub App and install it on the repository. |
| `inference-policy` | yes | Choose the model route and store the credential. |
| `owner-enrolment` | yes | Enrol the owner and their runtime resources. |
| `bootstrap` | yes | Create the shared buckets and the deploy roles. |
| `machine-image` | yes | Resolve the agent image for the region. |
| `core-deploy` | yes | Apply the core stack. |
| `webhook-connection` | yes | Point the repository webhook at the deployment. |
| `verification` | no | Confirm the deployment answers. |

A phase may be skipped when it is not needed. The names and the legal
transitions never change.

## The installation record

A versioned, **non-secret** file recording what an installation is:
the provider, the region, the account, the repository, the phase
status and the cloud resources it created.

- It lives in `~/.blitzlog/installations/<installationId>.json`
  (`BLITZLOG_STATE_DIR` overrides the directory).
- The file is written `0600`, atomically.
- No API key, GitHub private key, webhook secret, token or generated
  secret value may ever be in it. `write()` **refuses** a record that
  contains one rather than trusting the caller to have been careful.
- `install --plan` writes it by default: it is how the operator's
  choices survive into the install (#242). `--no-record` opts out.
- A record distinguishes a resource that EXISTS from one that is only
  PLANNED. A fresh plan lists resources that do not exist yet;
  recording them as existing would make `status` report a brand new
  installation as drifted.
- The record is a convenience. The cloud resources and the Terraform
  state remain the source of truth; `status` reads the record and then
  checks the cloud against it — in the RECORD's provider, region and
  profile, not the CLI's defaults.
- `status` verifies that the credentials belong to the account the
  installation was recorded in. A resource whose presence cannot be
  determined is reported as *not checked*, never as *gone* — including
  when the credentials are for a different account.

## The collision check

The preflight claims "no existing Blitzlog resource uses the names this
installation would use". That claim is only true if EVERY kind the plan
creates is looked up, so the check covers all of them:

| Kind | Lookup |
| --- | --- |
| `s3-bucket` | `HeadBucket` |
| `lambda-function` | `GetFunction` |
| `api-gateway` | `GetApis` |
| `iam-role` | `GetRole` |
| `iam-instance-profile` | `GetInstanceProfile` |
| `ec2-security-group` | `DescribeSecurityGroups` |
| `sqs-queue` | `GetQueueUrl` |
| `sns-topic` | `ListTopics` |
| `cloudwatch-alarm` | `DescribeAlarms` |
| `cloudwatch-log-group` | `DescribeLogGroups` |
| `ssm-parameter` | one `DescribeParameters` listing of the whole prefix |

The agent image is not in the list: the release publishes it publicly
and the machine-image phase resolves it rather than creating it. The
Terraform state bucket has its own check.

`tests/collisions.test.ts` walks the plan's own resource list and
asserts that each kind is reported when a resource with that name
already exists — so a kind added to the plan without a lookup fails a
test rather than silently weakening the check.

## The read-only guarantee

`doctor`, `install --plan` and `status` never mutate anything IN THE
CLOUD. That is enforced in three places, and tested in
`tests/read-only.test.ts`:

1. **The provider contracts cannot express a mutation.** There is no
   `create`, `put` or `delete` in `src/providers/contracts.ts`.
2. **The AWS adapter records every operation it performs.** The
   recording is checked against `READ_ONLY_AWS_OPERATIONS`, and a
   second test checks that the allowlist itself contains no mutating
   verb — so the allowlist cannot quietly grow a `CreateBucket`.
3. **The command runner records every process it starts.** The read-only
   path may only run `terraform version` and `git --version`.

Locally, `doctor` and `status` write no file at all. `install --plan`
writes exactly one thing: the local, non-secret install record, and
only when the operator has not passed `--no-record`.

Secrets never appear in the JSON output, the readable output, the
install record or an error message. See `src/protocol/redact.ts` and
`tests/secrets.test.ts`.

The CLI never applies a trigger label (`autonomous`, `assisted`) or a
`model:*` label. The plan may tell the operator which label to apply;
applying it is their action.

## Development

```bash
npm install
npm run build       # tsc -> dist/
npm run typecheck   # tsc --noEmit over src and tests
npm run lint        # eslint
npm test            # node --test (no cloud account needed)
npm run test:pack   # npm pack + install in a clean directory (slow)
```

The test suite needs no AWS account, no network and no credentials:
the provider, the command runner and the record store are all injected.
The AWS ports are tested through injected SDK senders
(`tests/aws-ports.test.ts`), which is how the pagination and the
error normalisation are covered.

## Licence

MIT. See [LICENSE](./LICENSE).
