# Deploying to Alicloud

Issue #125. This is the operator runbook for the Alicloud path —
the second cloud blitzlog supports.

The Alicloud tree is `infra/alicloud/{bootstrap,dev,prod,modules/core}/`.
It mirrors the AWS tree one-for-one, with the same resource names and
the same `/blitzlog/<env>/...` secret paths (the Alicloud `SecretStore`
implementation is the **Aliyun OOS Parameter Store**, and the paths
mirror the AWS SSM paths minus the leading slash — OOS names its
parameters `blitzlog/<env>/...`).

> **Why OOS and not KMS Secrets Manager.** On KMS 3.0 a secret can
> only be created inside a dedicated KMS instance: `CreateSecret`
> without a `DKMSInstanceId` is rejected with `UnsupportedOperation`
> ("This action is not supported"), and a KMS instance is a billable
> resource (USD 500/month subscription, USD 4.50/day pay-as-you-go,
> plus a secret-quota pack). The OOS Parameter Store is free, needs
> no KMS instance, and its API maps 1:1 onto the `SecretStore`
> interface. The per-env CMK (`modules/core/kms.tf`) is still
> created — it encrypts the parameters, and a KMS *default master
> key* is free of charge.

**The Alicloud deploy is opt-in.** `vars.BLITZLOG_PROVIDER=alicloud`
alone does not apply anything — `vars.ENABLE_ALICLOUD_DEPLOY=true` is
also required. The Alicloud path reaches a real account, so a stray
repo variable must not be able to apply to it by accident.

---

## 1. One-time account setup (console)

Two things cannot be created by Terraform and must be done in the
Alicloud console:

### 1a. The OIDC identity provider

The Alicloud Terraform provider (v2.x) has **no** resource for the RAM
OIDC provider, so it is registered out-of-band — the same shape the
AWS side had before `infra/aws/bootstrap/github-oidc-provider.tf` was
added.

**RAM console → Identity Management → Identity Providers → Create
OIDC identity provider:**

| Field | Value |
|---|---|
| Provider name | `blitzlog` |
| IdP URL | `https://token.actions.githubusercontent.com` |
| Client ID | `sts.aliyuncs.com` |
| Thumbprint | `06d927fecd0a84aeba28aad1d808139470fe95c3` |

The resulting ARN is
`acs:ram::<account-id>:oidc-provider/blitzlog` — the last segment is
the **IdP name** from the console, NOT an `<org>/<repo>` path:
Alicloud's IdP-name field takes no slash, so the provider cannot be
registered as "great-wall-connect/blitzlog". The workflow hard-codes
that shape, and the bootstrap's trust policies name the provider the
same way — the three must agree, or the OIDC step fails with "No
such OIDC Provider registered".

The client id MUST be `sts.aliyuncs.com`: it is the `aud` claim the
workflow requests and the value the role's trust policy conditions
on.

**The trust policy's condition keys are Alicloud's, not AWS's.**
Alicloud's RAM exposes the token's claims as `oidc:aud` / `oidc:iss`
/ `oidc:sub` — NOT as `oidc:token.actions.githubusercontent.com:*`,
which is what the AWS side uses:

```json
"Condition": {
    "StringEquals": {
        "oidc:aud": "sts.aliyuncs.com",
        "oidc:iss": "https://token.actions.githubusercontent.com"
    },
    "StringLike": {
        "oidc:sub": "repo:great-wall-connect*/blitzlog*:ref:refs/heads/*"
    }
}
```

Three traps in that block:

- With the AWS key names the service populates nothing under them, so
  the conditions can never be satisfied and every assume is denied with
  `AuthenticationFail.NoPermission` / `NoPermissionType: ImplicitDeny`
  — a policy that looks right and never matches.
- The subject is **not** `repo:<owner>/<repo>:<ref>`. GitHub embeds the
  numeric ids:
  `repo:<owner>@<owner-id>/<repo>@<repo-id>:<ref>`, so the wildcard
  has to cover them (`great-wall-connect*/blitzlog*`) — which is why
  the AWS-side policy looks the way it does.
- The audience and issuer are plain strings, and the `aud` value must
  be the provider's client id (`sts.aliyuncs.com`), not the token's
  default audience.

The token's actual claims (printed from a workflow) are:

```json
{
  "aud": "sts.aliyuncs.com",
  "iss": "https://token.actions.githubusercontent.com",
  "ref": "refs/heads/<branch>",
  "sub": "repo:great-wall-connect@203322663/blitzlog@1336839410:ref:refs/heads/<branch>"
}
```

### 1b. The account id

```bash
gh variable set ALICLOUD_ACCOUNT_ID --body <account-id>
```

Every Alicloud role ARN in the workflows is built from it.

### 1c. The MNS / Simple Message Queue service

The function's dead-letter queue lives in MNS (rebranded *Simple
Message Queue* on the international site). The bootstrap stack creates
the **subscription** for it (`services.tf`), but the service itself is
opened from the console — the subscription order does not flip the
service flag on the international site, so `CreateQueue` keeps
failing with `ServiceNotEnable` ("Service not open") until you do:

1. Open the MNS / SMQ console for the account
   (<https://mns.console.aliyun.com/> on the China site,
   <https://mns.console.alibabacloud.com/> on the international
   site).
2. Click **开通** (activate) for the region (`cn-hongkong`).

Activating the service is free. It cannot be closed again.

### 1d. The agent network ids (after the first bootstrap apply)

The CI plan needs the shared VPC + VSwitches, and CI has no tfvars
file — so they come from repo variables:

```bash
gh variable set ALICLOUD_VPC_ID --body <vpc-id>
gh variable set ALICLOUD_VSWITCH_IDS --body '<id1>,<id2>,<id3>'
```

Get the values from the bootstrap stack (§3):

```bash
cd infra/alicloud/bootstrap && terraform output vpc_id
cd infra/alicloud/bootstrap && terraform output vswitch_ids
```

---

## 2. Bootstrap

Creates the shared OSS buckets (agent-logs, STT models), the two CI
roles (the Packer build role and the deploy role), the **KMS CMK that
encrypts the OOS parameters** (`kms.tf`), and the **shared agent VPC +
VSwitches** (`network.tf`).

The CMK lives here rather than in the per-env stack for two reasons:
there is one key for the whole account, and — the practical one — the
deploy role is created here, so it can be granted `kms:Decrypt` on
that one key. A role cannot be granted access to a key that does not
exist yet, so a CMK created by the per-env stack could only ever be
reached through a wildcard grant on `key/*`.

It also **opens two account-level services** (`services.tf`), which
the per-env stacks need before they can create anything:

| Service | Why | Failure without it |
|---|---|---|
| API Gateway | the webhook group / API / app live in it | `ServiceUnOpen` — "Your Gateway service has not been opened." Run the bootstrap apply (`infra/alicloud/bootstrap`) — it opens it (`services.tf`). |
| MNS | the function's dead-letter queue lives in it | `ServiceNotEnable` — "Service not open". The bootstrap apply creates the *subscription*, but the service is opened from the MNS console — see §1c. |

Both are free and one-way (a service cannot be closed once opened),
and opening them means agreeing to the product's Terms of Service —
which is why it happens in this operator-run stack and not in the CI
deploy path.

```bash
cd infra/alicloud/bootstrap
cp terraform.tfvars.example terraform.tfvars   # if not already present
cp bootstrap-backend.hcl.example bootstrap-backend.hcl
# edit terraform.tfvars: alicloud_region, bucket names
terraform init -backend-config=bootstrap-backend.hcl
terraform apply
```

The state bucket (`gwc-infra-tf-state`) and its region
(`cn-hongkong`) come from `bootstrap-backend.hcl`. Note that the real
`*-backend.hcl` files are **gitignored** (`.gitignore`:
`infra/**/*-backend.hcl`) — the committed `.example` files are the
templates you copy.

### What the bootstrap apply leaves behind

| What | Where |
|---|---|
| the CMK that encrypts the parameters | the bootstrap's `alicloud_kms_key.secrets` |
| its id, published for the per-env stacks | the OOS parameter `blitzlog/shared/kms-key-id` (a **plain** parameter — the id is not a secret) |
| the deploy-time parameters the CI reads | `blitzlog/<env>/<leaf>` — `github-app-id`, `github-app-private-key`, … (`secrets.tf`) |

> **Alicloud allows one CMK per region per account.** "Only one
> default key (CMK) can be created per region" — so the bootstrap
> **adopts** the key an account already has rather than creating a
> second one; creating one fails with `Rejected.LimitExceeded`
> ("user create resource limit was exceeded"). On an account that
> already has the key, the operator moves it:
>
> ```bash
> cd infra/alicloud/dev
> terraform state rm module.core.alicloud_kms_key.secrets   # stop managing it
> cd ../bootstrap
> terraform import alicloud_kms_key.secrets <key-id>       # adopt it
> ```
>
> The order matters: a per-env apply before the `state rm` destroys
> the key (a seven-day deletion window), and when it goes, every
> parameter it encrypts becomes unreadable.

### Credentials for the local apply

The `oss` backend resolves credentials in this order:

1. `-backend-config="access_key=..." -backend-config="secret_key=..."`
2. the `ALICLOUD_ACCESS_KEY` / `ALICLOUD_SECRET_KEY` env vars (or the
   `ALIBABA_CLOUD_*` equivalents)
3. the `profile` setting, which reads `~/.aliyun/config.json`

For local work, option 3 is usually the most convenient:

```bash
aliyun configure --profile default
# → writes ~/.aliyun/config.json
```

The profile name must match the `profile` key in the backend config.

> **Region gotcha.** An OSS bucket name is globally unique but its
> **region is not**. Pointing the backend at a region other than the
> bucket's fails with `Authorization header is invalid` — not with a
> clear "no such bucket". The Alicloud region is `cn-hongkong`
> everywhere in this repo for that reason.

---

## 3. Per-env stack

```bash
cd infra/alicloud/dev
cp terraform.tfvars.example terraform.tfvars   # gitignored
# fill in the GitHub App credentials, the API key, the bucket names,
# and the CMK's id from the bootstrap:
#   cd infra/alicloud/bootstrap && terraform output kms_key_id
terraform init -backend-config=dev-backend.hcl
terraform apply
```

`dev-backend.hcl` is the operator-side copy of
`dev-backend.hcl.example`:

```bash
cp dev-backend.hcl.example dev-backend.hcl
```

The apply creates the OOS parameters the runtime reads (GitHub App id
/ private key / installation id, webhook secret, OpenCode key, STT
config). Their VALUES come from the deploy-time set (the bootstrap
stack's parameters — see "The two parameter sets" below), so the real
value is set there, once:

```bash
aliyun oos UpdateSecretParameter \
  --Name blitzlog/dev/github-app-private-key \
  --Value "$(cat private-key.pem)" \
  --region cn-hongkong
```

### Moving a parameter onto another key

A parameter's encryption key is fixed at creation, so moving one onto
another key means recreating it. The terraform provider reads an OOS
secret parameter back **without decryption**, so terraform's copy of a
value is whatever was last *applied* — which is empty for every
parameter the operator filled in after its creation. A plain
replacement would therefore write that empty value back and wipe the
secret.

The parameters read their value from OOS with decryption instead
(`data "alicloud_oos_secret_parameters"`), so a re-creation carries
the **live** value across. There is no script and no operator step: a
key change is an ordinary replacement.

### The two parameter sets

| Set | Names | Owner | Read by |
|---|---|---|---|
| deploy-time | `blitzlog/<env>/<leaf>` (`github-app-id`, …) | the bootstrap stack | the deploy legs (the CI) |
| per-env | `blitzlog/<env>/github-app/id`, … | the per-env stack | the runtime (the function, the agent) |

The deploy-time set is the **source of truth**: the operator edits it,
the deploy legs read it, and the runtime's copy follows it — the
per-env stack reads it with decryption, so a rotation reaches the
agents on the next apply. There is nothing to keep in step by hand.

The deploy-time parameters are created by the bootstrap stack with a
placeholder (`unset`) when the operator has not supplied a value, and
the deploy legs **refuse** a parameter that still holds it — a
placeholder that reached the function would be a secret that is not a
secret. Set the real value with:

```bash
aliyun oos UpdateSecretParameter \
  --Name blitzlog/dev/github-app-private-key \
  --Value "$(cat private-key.pem)" \
  --region cn-hongkong
```

### Who can read what

Reading an OOS encrypted parameter takes **two** KMS permissions: the
parameter is a KMS *secret* named `secret/oos/<parameter path>`, so
the reader needs `kms:GetSecretValue` on that secret, and — when the
parameter is encrypted with a customer CMK — `kms:Decrypt` on the
key. `kms:Decrypt` on `secret/oos*` does nothing: Decrypt is the
action for a CMK (`key/...`), not for a secret.

| Role | Grants |
|---|---|
| the CI deploy role | `kms:GetSecretValue` on `secret/oos/blitzlog/*`, `kms:Decrypt` on the one CMK, `oos:GetParameter` on the published key id |
| the FC execution role | the same, scoped to its env plus `blitzlog/users/*` |
| the ECS agent role | the same, scoped to its env plus `blitzlog/users/*` |

The parameter names carry no leading slash — that is how OOS names
them, and the RAM grants in `infra/alicloud/modules/core/ram.tf`
spell the ARNs as `acs:oos:<region>:<account>:secretparameter/<name>`.

### The webhook URL

The stack publishes the URL the GitHub App POSTs to as the
`webhook_url` output:

```bash
cd infra/alicloud/dev && terraform output webhook_url
# https://<api-gateway-group>.cn-hongkong.alicloudapi.com/
```

**Point the dev GitHub App's webhook URL at it** (the app's settings
page — Developer settings → GitHub Apps → your app → Webhook URL).
The app has ONE webhook URL, so it can only serve one deployment at a
time; the dev app is the one that moves to Alicloud.

Three details of the Alicloud webhook path, each of which cost a
debugging round trip:

- The API is **anonymous** (`auth_type = "ANONYMOUS"`). GitHub
  cannot present API Gateway app credentials, and the `APP` default
  answers every request with "Header `X-Ca-Key` is Required". The
  authentication that matters is the GitHub signature the function
  verifies itself.
- The API is **deployed to the RELEASE stage** (`stage_names`). An
  API that is not deployed to a stage has no route and the group's
  domain answers 404.
- The function has an **HTTP trigger**, and the API's FC backend is
  the `HttpTrigger` kind. The `FCEvent` backend hands the function
  the bare body and drops the headers — the `X-Hub-Signature-256`
  would never arrive, so the signature check could not pass.

### The agent network

Alicloud has **no default VPC per region** (unlike AWS, where every
account has one), so a VPC and at least one VSwitch must exist before
an ECS instance can be launched — `RunInstances` requires a
`VSwitchId`.

The bootstrap stack creates that network (`network.tf`): one VPC and
one VSwitch per zone. dev and prod **share** it — their security
groups keep them separate. (Alicloud rejects a second VPC with an
overlapping CIDR, so a per-env VPC would need a per-env CIDR; one
shared network sidesteps that.)

Copy the bootstrap's outputs into the env's tfvars:

```bash
cd infra/alicloud/bootstrap
terraform output vpc_id
terraform output vswitch_ids
```

```hcl
# infra/alicloud/dev/terraform.tfvars
vpc_id      = "vpc-j6cx5ca2zktpkq7c89w8r"
vswitch_ids = ["vsw-...", "vsw-...", "vsw-..."]
```

Both are **required** — an empty value fails the plan with a clear
message rather than an ECS launch error at runtime.

> **The zone set is per-ACCOUNT, not per-region.** This account has
> `cn-hongkong-b`, `-c` and `-d` — there is **no** `cn-hongkong-a`,
> and creating a VSwitch there fails with `ResourceNotAvailable`
> ("Resource you requested is not available in this region or zone").
> Check yours with `aliyun vpc DescribeZones --RegionId <region>` and
> override `vswitch_zone_ids` in the bootstrap if they differ.

The parameter names mirror the AWS SSM paths (without the leading
slash):

| OOS parameter | TF variable |
|---|---|
| `blitzlog/<env>/github-app/id` | `github_app_id` |
| `blitzlog/<env>/github-app/private-key` | `github_app_private_key` |
| `blitzlog/<env>/github-app/installation-id` | `github_app_installation_id` |
| `blitzlog/<env>/github-webhook/secret` | `github_webhook_secret` |
| `blitzlog/<env>/opencode/api-key` | `opencode_api_key` |
| `blitzlog/<env>/stt/api-key` | `stt_api_key` |
| `blitzlog/<env>/stt/model` | `stt_model` |
| `blitzlog/<env>/stt/language` | `stt_language` |
| `blitzlog/<env>/stt/models-bucket` | `stt_models_bucket_name` |

CI reads these same parameters (the "Render TF_VAR_* env from OOS"
step), so there is no second copy of a secret anywhere.

---

## 4. The image bake

The Alicloud ECS image is baked by the `alicloud-packer` job in
`release.yml`. It is gated off by default:

```bash
gh variable set ENABLE_ALICLOUD_BAKE --body true
```

It `needs: build-image`, because the bake pulls the agent container image
from ghcr.io and the `build-image` job is what pushes it. The two legs
read the same resolved version and the same agent image tag — the
`build-image` job's outputs — so they cannot bake different agent
images or land in different environments.

The bake publishes the new image id to the OOS Parameter Store at
`blitzlog/<env>/agent-ami-id-ecs-ubuntu`, which is where the
Function Compute function looks it up at launch time. If the secret is
missing or the image is retired, the function falls back to the
public Ubuntu image — it degrades to "no baked agent image" rather
than failing the launch.

### Running the bake locally

The CI job needs one repo variable — the VSwitch whose ZONE the bake
instance is launched into:

```bash
gh variable set ALICLOUD_VSWITCH_ID --body vsw-j6cnyi1xrg6gbi3zc5ddg
```

The VSwitch must be in a zone where the ARM64 instance type is
offered (`cn-hongkong-b` and `cn-hongkong-d` today; `cn-hongkong-c`
has no ARM64 spot inventory).

The bake does **not** run the build instance in the agent VPC, and
that is deliberate: the packer plugin's "use an existing VPC" path
looks the VPC up with `DescribeVpcs`, comes up empty, and aborts the
build with *"The specified vpc {...} doesn't exist"* — even for a VPC
that exists and that the API answers with when asked directly. With
no VPC the plugin makes a throwaway one (the packer role has
`vpc:CreateVpc`) and deletes it with the build. Only the ZONE
matters, and the zone is read from the agent VPC's VSwitch.

The elastic IP is not optional, but it is not a repo variable either.
The build instance lives in a VPC, and the `alicloud-ecs` builder only
reaches a VPC instance over an elastic IP — it cannot use the
instance's own public IP, and it cannot allocate the EIP itself
either: it sends the same `internet_max_bandwidth_out` to both the
RunInstances call and the AllocateEipAddress call, and the two
constraints collide (the EIP call rejects a bandwidth below 1, while
any non-zero bandwidth makes ECS hand the instance an ECS-managed
public IP that cannot be replaced by an EIP). So the **bake job**
allocates the EIP before the build and releases it after
(`scripts/alicloud/bake-eip.sh`).

Why not keep one EIP around permanently? Because a pay-as-you-go EIP
bills an hourly **public IP retention fee** (the EIP configuration
fee) from the moment it exists, and Alicloud only waives that fee
while the EIP is directly bound to a VPC ECS instance — which it is
for the ~20 minutes the bake runs, not for the rest of the month. A
per-bake EIP costs one billed hour; a permanent one costs every hour
of every day for an address the bake uses for minutes. (The traffic
itself is negligible — under `PayByTraffic` the peak bandwidth is
only a cap, and the international CDT allowance covers the bake's
~600 MiB.)

Locally, the same bake runs with:

```bash
mise run alicloud-bake
```

That is the whole procedure. The task exists because the bake is long
and has three ways to fail expensively **and invisibly**:

- the GitHub token never reaches Packer (a plain assignment in a
  sourced `.env` stays a shell variable, and Packer's own process
  never sees it — the bake dies twenty minutes in with
  `unauthorized`);
- the image tag does not exist (same failure, same point);
- the bake EIP leaks (the Packer plugin unassociates it but never
  releases it, and an unbound pay-as-you-go EIP bills an hourly
  public-IP retention fee from the moment it exists).

The task checks the first two **before** it spends anything, and
releases the EIP from a trap rather than from a step you have to
remember — so a failed or interrupted bake cannot leak one.

```bash
# Check every precondition and change nothing.
mise run alicloud-bake -- --preflight-only

# Build and push the agent image only (the AMI bake is separate).
mise run alicloud-bake-image

# Bake an AMI from an image that is already pushed.
ALICLOUD_BAKE_IMAGE_TAG=pr-197-watchdog mise run alicloud-bake -- --skip-image
```

The GitHub token is resolved in this order, and each candidate is
**proven against ghcr.io** before it is accepted, so a stale PAT falls
through to the next source instead of failing the bake:

1. `$PKR_VAR_github_token` — an explicitly exported token;
2. the PAT in `infra/alicloud/packer/.env` (scope: `read:packages`);
3. the `gh` CLI's own session token.

The task exports whichever one it picked, so Packer reads it
(`PKR_VAR_` is the prefix Packer reads a variable's value from —
`PACKER_VAR_` does not exist), and proves it arrived with
`packer console`, which prints `<sensitive>` for a sensitive variable
that IS set and nothing at all for one that is not.

### The manual procedure

The steps the task performs, for when you want to run them by hand:

```bash
cd infra/alicloud/packer
packer init agent-ecs-ubuntu.pkr.hcl

# The plugin reads the access key from ALICLOUD_ACCESS_KEY /
# ALICLOUD_SECRET_KEY and the STS token from SECURITY_TOKEN (not
# ALICLOUD_SECURITY_TOKEN), so export all three.
source ../../../scripts/aliyun-env.sh
export SECURITY_TOKEN="$ALICLOUD_SECURITY_TOKEN"

# The GitHub token the bake pulls the agent image with — a classic
# PAT with the `read:packages` scope. The file holds it as
# PKR_VAR_github_token, which is the prefix Packer reads a variable's
# value from (PKR_VAR_, not PACKER_VAR_ — Packer has no such prefix).
#
# THE EXPORT MATTERS: a plain assignment in a sourced file stays a
# shell variable and never reaches Packer's own process. `set -a`
# around the source is what fixes it.
#
#   export PKR_VAR_github_token=ghp_...
#
# The AWS bake keeps its own copy of this file
# (infra/aws/packer/.env).
set -a; source .env; set +a

# The EIP: allocate one for this build, and release it afterwards.
EIP_ID=$(../../../scripts/alicloud/bake-eip.sh allocate \
  --name "blitzlog-packer-local" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["allocation_id"])')

# The source image: the newest ARM64 Ubuntu 26.04 the region offers.
# The template carries a default, but it is only a fallback —
# Alicloud retires public images from the marketplace, and a retired
# one fails the plugin's prevalidation ("No alicloud image was found
# matching filters") before the build starts. Resolve it here, the way
# the CI bake does.
SOURCE_IMAGE=$(aliyun ecs DescribeImages \
  --RegionId "${ALICLOUD_REGION:-cn-hongkong}" \
  --ImageOwnerAlias system \
  --Architecture arm64 \
  --ImageName 'ubuntu_26_04_arm64*' \
  --Status Available \
  | python3 -c 'import sys,json; imgs=json.load(sys.stdin)["Images"]["Image"]; print(max((i["ImageId"] for i in imgs), default=""))')
if [ -z "$SOURCE_IMAGE" ]; then
  echo "FATAL: no ARM64 Ubuntu 26.04 image found in ${ALICLOUD_REGION:-cn-hongkong}." >&2
  exit 1
fi

packer build -force \
  -var environment=dev \
  -var stt_models_bucket=gwc-blitzlog-stt-models \
  -var agent_image_tag=v0.7.0 \
  -var source_image_id="$SOURCE_IMAGE" \
  -var zone_id=cn-hongkong-b \
  -var eip_id="$EIP_ID" \
  agent-ecs-ubuntu.pkr.hcl

# The Packer plugin unassociates the EIP when the build ends but never
# releases it — that is the caller's job. This exits non-zero if the
# EIP was NOT released, so a leak cannot pass unnoticed.
../../../scripts/alicloud/bake-eip.sh release --allocation-id "$EIP_ID"
```

If a build dies hard (a killed runner, a cancelled job, a SIGKILL),
the EIP can still be left behind — no trap can catch a process that
is killed outright. The nightly
[`alicloud-bake-cleanup`](../.github/workflows/alicloud-bake-cleanup.yml)
workflow reclaims bake resources — EIPs and build instances named
`blitzlog-packer-*` — that are more than a day old, and the bake
task's preflight lists any orphan it finds so you see it at the start
of the next bake rather than in the bill.

Two things the bake needs that the AWS leg does not:

- **An ARM64 source image and instance type.** The ghcr agent
  container image is ARM64-only, so an x86 source image refuses to
  boot it (`InvalidInstanceType.NotSupported`). The default
  `source_image_id` is the ARM64 Ubuntu 26.04 image.
- **The whisper model in OSS.** The bake pre-downloads
  `models/ggml-<model>.bin` from the STT bucket, so that object must
  exist before the bake — the AWS side uploads it from
  `terraform apply`; the Alicloud side has no equivalent
  provisioner, so upload it once with `aliyun ossutil cp`.
- **A RAM role on the build instance.** The model download runs
  `ossutil` in `EcsRamRole` mode, which reads the instance's role
  credentials from the metadata service — the AWS analogue of the
  AMI's instance profile. The bake attaches the packer build role
  (`ecs_ram_role_name`), which carries `oss:GetObject` on the STT
  bucket and `ram:PassRole` on itself. Without it the download has
  no credentials.
- **OSS grants name the bucket's location, not the region.** An OSS
  resource ARN is `acs:oss:<location>:<account>:<bucket>/<key>`, and
  the location is `oss-cn-hongkong` — the bucket's OSS location, not
  the region id `cn-hongkong`. OSS matches grants against the
  location string: a grant written with the region id never matches,
  and every object request comes back `403 AccessDenied` ("The bucket
  you access does not belong to you") with the policy document
  looking perfectly correct. The ARNs are therefore built from the
  bucket's `location` attribute.

`packer init` needs the plugin from the GitHub releases API. When
that API is rate-limited, install the release asset by hand into
`~/.config/packer/plugins/github.com/hashicorp/alicloud/` — the
binary is named `packer-plugin-alicloud_<version>_x5.0_linux_amd64`
and needs a sibling `<binary>_SHA256SUM` file holding the binary's
own sha256, or Packer refuses to load it as "possibly unsafe".

---

## 5. The deploy

```bash
gh variable set BLITZLOG_PROVIDER --body alicloud
gh variable set ENABLE_ALICLOUD_DEPLOY --body true
```

Then dispatch `release.yml` on the target ref. The deploy job:

1. assumes `blitzlog-deploy-role` via OIDC,
2. exports the credentials under both the `ALIBABA_CLOUD_*` (provider)
   and `ALICLOUD_*` (backend) names — the backend resolves its
   credentials before the provider is configured, so it needs its own
   names,
3. renders the `TF_VAR_*` values from the OOS Parameter Store,
4. builds the FC bundle into `infra/alicloud/modules/core/build` with
   `requirements-alicloud.txt` (the alibaba SDKs do **not** ship to
   AWS),
5. plans and applies.

To go back to AWS:

```bash
gh variable delete BLITZLOG_PROVIDER     # it defaults to 'aws'
gh variable delete ENABLE_ALICLOUD_DEPLOY
```

---

## 6. Running the agent

The webhook is the only thing that starts an agent: the GitHub App
POSTs the event to the API Gateway, the function verifies the
signature, reads the app's credentials from OOS and launches an ECS
instance with the baked image.

### Before the first run

1. **The bot pool must exist.** The function acquires a Telegram bot
   from the per-user pool before it launches anything, and answers
   **503 "Bot pool exhausted"** when the pool is empty. The pool is
   the Alicloud mirror of the AWS user-pool stack — OOS parameters
   under `blitzlog/users/<login>/…` instead of SSM:

   ```bash
   cp infra/alicloud/user-pool/terraform.tfvars.example \
      infra/alicloud/user-pool/terraform.tfvars
   # fill in telegram_bot_tokens / telegram_allowed_user_id / owner_login
   cd infra/alicloud/user-pool && terraform init && terraform apply
   ```

   The pool is env-independent (dev and prod read the same
   parameters) and carries no KMS key: the per-env CMK cannot
   encrypt an env-independent namespace.

2. **The app's webhook URL** must be the `webhook_url` output above
   (§3, "The webhook URL"). The app has one URL, so it can only serve
   one deployment at a time.
3. **The agent instance needs a public address.** It reaches the
   GitHub API, the model provider and Tailscale, and the VPC has no
   NAT gateway. The launch asks for an ECS-managed public IP
   (`internet_max_bandwidth_out = 100`, `PayByTraffic`) — the exact
   analogue of the AWS side, where the default VPC's subnets
   auto-assign a public IP and route `0.0.0.0/0` to the internet
   gateway. Neither side pays a NAT fee.
4. **SSH for debugging** is off by default (the security group's
   ingress rules come from `ssh_allowed_cidrs`). Put your own CIDR in
   `infra/alicloud/dev/terraform.tfvars` and apply if you want to
   look at the host while the agent runs:
   ```hcl
   ssh_allowed_cidrs = ["<your-ip>/32"]
   ```

### Watching a run

```bash
# The function's log
aliyun fc GetLog --region cn-hongkong --functionName blitzlog-dev-handler --log-type FC

# The instance the function launched
aliyun ecs DescribeInstances --RegionId cn-hongkong --PageSize 5

# The agent's own log uploads (the agent writes here from the host)
aliyun oss ls oss://gwc-blitzlog-agent-logs/dev/ --region cn-hongkong
```

The agent's host-side bootstrap log is `/var/log/backend-bootstrap.log`
on the instance (SSH in, or read it after the run).

---

## Troubleshooting

| Symptom | Cause |
|---|---|
| `Authorization header is invalid` on `terraform init` | Wrong region for the state bucket (must be `cn-hongkong`), or no credentials exported. |
| `NoSuchBucket` / bucket not found | The bucket name is `gwc-infra-tf-state` (hyphenated). `gwc-infra-tfstate` does not exist. |
| `RegionId is empty` | `ALICLOUD_REGION` is not set and the CLI has no configured region. |
| The OIDC step produces no credentials | `vars.ALICLOUD_ACCOUNT_ID` unset, or the OIDC provider was never registered in the RAM console (§1a). |
| The OOS render step fails on a missing parameter | The bootstrap stack has not been applied (it creates the deploy-time parameters). |
| The OOS render step fails: "the OOS parameter ... still holds the placeholder" | The deploy-time parameter was created with the `unset` placeholder — the operator has not filled in the real value yet (§3). |
| `Kms.SecretFailed` / "Forbidden.NoPermission … secret/oos/… is not allowed" on an OOS read | The caller cannot read the parameter's KMS secret. An OOS encrypted parameter is a KMS secret, so reading it takes `kms:GetSecretValue` on `secret/oos/<path>` — `kms:Decrypt` on `secret/oos*` does nothing (Decrypt is the action for a CMK). The deploy role's grant comes from the bootstrap stack; re-apply it. |
| The deploy refuses to apply: "this plan would destroy a KMS key" | Every OOS parameter is encrypted with the account's CMK, and destroying the key schedules its deletion — when it goes, the parameters cannot be read. The key belongs to the bootstrap stack: the stack that still manages it should stop managing it (`terraform state rm`), not destroy it. |
| `ServiceUnOpen` / "Your Gateway service has not been opened." | The API Gateway product is not open. Run the bootstrap apply (`infra/alicloud/bootstrap`) — it opens it (`services.tf`). |
| `ServiceNotEnable` / "Service not open" | The MNS (Simple Message Queue) product is not open. Activate it from the MNS console — see §1c. The bootstrap apply only creates the subscription. |
| `InvalidAppName` / `InvalidGroupName` on the API Gateway resources | The names contain a hyphen. API Gateway names accept letters, digits and underscores only. |
| `packer init` cannot download the alicloud plugin | The `github.com/hashicorp/alicloud` Packer plugin is not reachable from the runner. |
| `Forbidden.RiskControl` on the bake's "Creating instance" | The account cannot purchase ECS instances — no payment method is bound and the balance is 0. It is an account-side approval (payment method + a support ticket), not a repo change; this account cleared it, a fresh one has not. |
| `AuthenticationFail.NoPermission` / "No such OIDC Provider registered" on the bake job | The RAM OIDC provider was never registered in the Alicloud account — it is a console step (§1a), and the bootstrap's trust policies reference it. Register it before the CI bake can assume the packer role. |
| `MissingSecurityToken` from the `aliyun` CLI | The CLI does not read the `ALIBABA_CLOUD_*` environment variables for authentication. It needs a profile file in `StsToken` mode (the CI job writes one; locally `aliyun configure --profile default` does). |
| `InvalidInstanceType.NotSupported` / "not supported by the image architecture" | An x86 instance type with an ARM64 source image (or the reverse). The agent image is ARM64-only, so both the bake instance type and the runtime spot types must be ARM64 (`ecs.g8y.*`). |
| `EIP_CAN_NOT_ASSOCIATE_WITH_PUBLIC_IP` on the bake's "Error associating EIP" | The build instance already had an ECS-managed public IP ("natpublicip") — the template asks ECS for one, and Alicloud will not replace it with an EIP. The instance must get its public address from the EIP alone: leave `internet_charge_type` / `internet_max_bandwidth_out` unset and pass `-var eip_id=...`. |
| `IllegalParam.Bandwidth` on the bake's "Error allocating EIP" | The builder allocates the EIP with the same bandwidth the instance uses, and the EIP call rejects a bandwidth below 1. Same fix as above: pass the EIP in with `eip_id` instead of letting the builder allocate one. |
| `region must be set in sign version 4` on the bake's model download | ossutil signs with SigV4 and needs the region as its own parameter — the `-e` endpoint is not enough. The region must reach ossutil explicitly (`--region`), and the instance needs a RAM role for the `EcsRamRole` credentials. |
| `AccessDenied` / "The bucket you access does not belong to you" on any OSS call | The RAM grant's OSS ARN is written with the region id (`acs:oss:cn-hongkong:…`). OSS matches grants against the bucket's OSS **location** (`oss-cn-hongkong`) — with the region id the grant silently never matches, even though the policy document and the role attachment both look right. The ARNs are built from the bucket's `location` attribute. |

## Known limitations

- **No token-refresh chain.** The AWS path schedules an EventBridge
  Scheduler chain that re-mints the GitHub App installation token
  every 30 minutes (issue #145). Aliyun has no equivalent wired up,
  so the token is minted once at launch and the 1-hour GitHub cap is
  operationally visible on long runs.
- **No Alicloud scheduler teardown.** The AWS watchdog deletes the
  token-refresh schedule group before it terminates the instance;
  there is nothing equivalent to delete here.
- **The Packer build instance's network** is resolved from the
  bootstrap stack's VPC: the bake passes `zone_id` and `eip_id`
  explicitly. The plugin makes its own throwaway VPC and VSwitch (its
  "use an existing VPC" path is broken — it aborts the build with
  *"The specified vpc {...} doesn't exist"*), and the zone comes from
  the agent VPC's VSwitch — the repo variable `ALICLOUD_VSWITCH_ID`
  in CI, a `-var` flag locally. The EIP is not optional, but it is not a
  long-lived resource either: the `alicloud-ecs` builder only reaches
  a VPC instance over an elastic IP, and it cannot allocate one itself
  (its own EIP allocation and the RunInstances call share one
  bandwidth setting, and the two constraints contradict each other —
  see the troubleshooting rows above). The bake job therefore
  allocates one per build and releases it when the build ends
  (`scripts/alicloud/bake-eip.sh`), because a permanent EIP bills an
  hourly public IP retention fee that only a VPC-bound EIP is exempt
  from. The source image is the newest ARM64 Ubuntu 26.04 in
  the region (the agent container image is ARM64-only, so an x86
  source image would refuse to boot it).
- **ECS purchases need an account-side approval.** This account
  was initially blocked: `RunInstances` / `CreateInstance` failed with
  `Forbidden.RiskControl` — *"This operation is forbidden by Aliyun
  RiskControl system."* Aliyun's own error-code documentation
  (`GetErrorCodeSolutions` for `Forbidden.RiskControl` on Ecs) says
  this means *"您的账户出现异常，详情请联系客服 … 账号存在交易安全
  问题"* and that it is cleared by **binding a payment method** and
  **opening a support ticket** with the account holder's ID /
  business licence. The underlying cause is visible in the billing
  API:

  ```
  aliyun bssopenapi QueryPrepaidCards --endpoint business.ap-southeast-1.aliyuncs.com
    → {"PrepaidCard":[]}
  aliyun bssopenapi QueryAccountBalance --endpoint business.ap-southeast-1.aliyuncs.com
    → {"AvailableAmount":"0.00","CreditAmount":"0.00","AvailableCashAmount":"0.00"}
  ```

  (The balance query needs the **international** billing endpoint
  (`business.ap-southeast-1.aliyuncs.com`) — the domestic
  `business.aliyuncs.com` rejects an international account with
  `NotApplicable: the caller site matches the API domain regionId`.)

  The approval took a few days and has since come through: the bake
  creates its build instance and the runtime agent instances launch.
  A **fresh** account still has to clear this before either can run
  — it is an account-side gate, not a repo change.
