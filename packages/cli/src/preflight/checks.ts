/**
 * The read-only preflight.
 *
 * The preflight answers one question: if the operator ran the install
 * right now, what would stop it? Every answer is a check with a
 * status, and every failure carries a remediation the operator can act
 * on. Nothing here raises a stack trace at the operator.
 *
 * Two rules shape the implementation:
 *
 *   1. NO CHECK MAY THROW. A check that fails — no credentials, no
 *      permission, an API error — produces a failing check and a
 *      blocker, never an exception that escapes the command. The
 *      doctor must always return a report; a report that says "the
 *      credentials are missing" is far more useful than an error
 *      document that says "something went wrong".
 *
 *   2. A check that CANNOT run yet — because it depends on a later
 *      phase, or because an earlier check already established that it
 *      cannot run — is reported with the status `planned` or `skipped`.
 *      It is never dropped: a check that silently disappears is
 *      indistinguishable from a check that passed, and the difference
 *      matters when the operator is deciding whether to approve.
 */

import type { PhaseId } from "../phases.ts";
import type { CheckResult, Finding, NextAction } from "../protocol/types.ts";
import {
  classifyProviderError,
  type CallerIdentity,
  type InstallProvider,
} from "../providers/contracts.ts";
import {
  awsInstallationMarkerParameters,
  awsResourceNames,
  type AwsResourceNames,
} from "../naming.ts";
import type { CommandRunner } from "../runners/command.ts";
import { COMMAND_NOT_FOUND } from "../runners/command.ts";

/** The lowest Terraform version the stacks support. */
export const MINIMUM_TERRAFORM_VERSION = "1.0.0";

export interface PreflightOptions {
  readonly region: string;
  readonly environment: string;
  readonly targetRepository: string | null;
  /** The Terraform state bucket the installation would use. */
  readonly stateBucket: string;
  /** The shared bucket that holds the agent logs. */
  readonly agentLogsBucket: string;
  /** The shared bucket that holds the speech-to-text models. */
  readonly sttModelsBucket: string;
  /** A VPC the operator picked. */
  readonly vpcId?: string | undefined;
  /** A subnet the operator picked. */
  readonly subnetId?: string | undefined;
}

export interface PreflightResult {
  readonly checks: readonly CheckResult[];
  readonly blockers: readonly Finding[];
  readonly warnings: readonly Finding[];
  readonly actions: readonly NextAction[];
  readonly identity: CallerIdentity | null;
  /** The names the installation would use, for the plan and the collisions. */
  readonly names: AwsResourceNames;
}

export interface PreflightInput {
  readonly provider: InstallProvider;
  readonly runner: CommandRunner;
  readonly options: PreflightOptions;
}

/** What one check contributes to the report. */
interface Outcome {
  readonly checks: readonly CheckResult[];
  readonly blockers: readonly Finding[];
  readonly warnings: readonly Finding[];
}

/**
 * Run every preflight check.
 *
 * The checks are independent: one failing check does not stop the
 * others, because the operator wants the whole list of problems in one
 * pass, not one problem per run.
 */
export async function runPreflight(input: PreflightInput): Promise<PreflightResult> {
  const { provider, runner, options } = input;
  const names = awsResourceNames(options.environment, {
    agentLogsBucket: options.agentLogsBucket,
    sttModelsBucket: options.sttModelsBucket,
  });

  const checks: CheckResult[] = [];
  const blockers: Finding[] = [];
  const warnings: Finding[] = [];
  const actions: NextAction[] = [];

  const collect = (outcome: Outcome): void => {
    checks.push(...outcome.checks);
    blockers.push(...outcome.blockers);
    warnings.push(...outcome.warnings);
  };

  // --- local tools ----------------------------------------------------

  const terraform = await checkTerraform(runner);
  collect(terraform);
  if (terraform.blockers.length > 0) {
    actions.push({
      id: "install-terraform",
      type: "inform",
      description: "Install Terraform 1.0 or newer, then re-run this command.",
      url: "https://developer.hashicorp.com/terraform/downloads",
      command: null,
      options: null,
      requiresSecret: false,
    });
  }

  collect(await checkGit(runner));

  // --- identity -------------------------------------------------------
  //
  // The identity check comes first because its failure explains every
  // other failure: without credentials, no cloud call can succeed, and
  // reporting a dozen "could not describe VPCs" blockers would bury the
  // one thing the operator has to fix.

  let identity: CallerIdentity | null = null;
  let credentialsUsable = true;

  try {
    identity = await provider.getCallerIdentity();
    checks.push({
      id: "identity.caller",
      title: "Caller identity",
      status: "pass",
      detail: `acting as ${identity.arn} in account ${identity.accountId}`,
      phase: "preflight",
      remediation: null,
      data: { accountId: identity.accountId, arn: identity.arn },
    });
  } catch (error) {
    const code = classifyProviderError(error);
    const detail = error instanceof Error ? error.message : String(error);
    credentialsUsable = code !== "no-credentials";
    checks.push({
      id: "identity.caller",
      title: "Caller identity",
      status: "fail",
      detail,
      phase: "preflight",
      remediation:
        "Configure AWS credentials for this machine (AWS_PROFILE, ~/.aws/credentials, or an instance role) and re-run.",
      data: { code },
    });
    blockers.push({
      id: "identity.caller",
      title: "No usable AWS credentials",
      detail,
      phase: "preflight",
      remediation:
        "Configure AWS credentials for this machine (AWS_PROFILE, ~/.aws/credentials, or an instance role) and re-run.",
    });
    actions.push({
      id: "configure-credentials",
      type: "inform",
      description: "Configure AWS credentials on this machine, then re-run `blitzlog doctor`.",
      url: "https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-files.html",
      command: null,
      options: null,
      requiresSecret: false,
    });
  }

  // The cloud checks below. Each one reports its own failure.
  const cloud = async (
    id: string,
    title: string,
    phase: PhaseId,
    remediation: string,
    body: () => Promise<Outcome>,
  ): Promise<Outcome> => {
    if (!credentialsUsable) {
      return {
        checks: [
          {
            id,
            title,
            status: "skipped",
            detail: "not checked: no usable AWS credentials",
            phase,
            remediation: null,
            data: {},
          },
        ],
        blockers: [],
        warnings: [],
      };
    }
    try {
      return await body();
    } catch (error) {
      const code = classifyProviderError(error);
      const detail = error instanceof Error ? error.message : String(error);
      return {
        checks: [
          {
            id,
            title,
            status: "fail",
            detail,
            phase,
            remediation,
            data: { code },
          },
        ],
        blockers: [
          {
            id,
            title: `${title} could not be checked`,
            detail,
            phase,
            remediation,
          },
        ],
        warnings: [],
      };
    }
  };

  collect(
    await cloud(
      "identity.region",
      "Region",
      "preflight",
      "Pass a region that exists, for example --region ap-east-1.",
      async () => {
        const known = await provider.isKnownRegion(options.region);
        return {
          checks: [
            {
              id: "identity.region",
              title: "Region",
              status: known ? "pass" : "fail",
              detail: known
                ? `region ${options.region} is available to this account`
                : `region ${options.region} is not a known AWS region`,
              phase: "preflight",
              remediation: known ? null : "Pass a region that exists, for example --region ap-east-1.",
              data: { region: options.region },
            },
          ],
          blockers: known
            ? []
            : [
                {
                  id: "identity.region",
                  title: `Unknown region ${options.region}`,
                  detail: `AWS does not recognise the region name "${options.region}".`,
                  phase: "preflight",
                  remediation: "Pass a region that exists, for example --region ap-east-1.",
                },
              ],
          warnings: [],
        };
      },
    ),
  );

  collect(
    await cloud(
      "state.bucket",
      "Terraform state bucket",
      "bootstrap",
      "Check that the credentials can read the state bucket.",
      async () => checkStateBucket(provider, options.stateBucket),
    ),
  );

  collect(
    await cloud(
      "network",
      "Network",
      "preflight",
      "Check that the credentials can describe VPCs and subnets in this region.",
      async () => checkNetwork(provider, options),
    ),
  );

  collect(
    await cloud(
      "collisions",
      "Existing Blitzlog resources",
      "preflight",
      "Check that the credentials can read the resources this installation would use.",
      async () => checkCollisions(provider, names),
    ),
  );

  collect(
    await cloud(
      "config.existing",
      "Existing Blitzlog configuration",
      "preflight",
      "Check that the credentials can read the parameter store.",
      async () => checkExistingConfiguration(provider, names),
    ),
  );

  collect(
    await cloud(
      "image.agent",
      "Agent image",
      "machine-image",
      "Check that the credentials can describe images in this region.",
      async () => checkAgentImage(provider, options.region),
    ),
  );

  // --- checks that cannot run until a later phase ---------------------

  checks.push(...plannedChecks());

  if (blockers.length === 0 && actions.length === 0) {
    actions.push({
      id: "run-install-plan",
      type: "run-command",
      description: "Produce the install plan.",
      url: null,
      command: "blitzlog install --plan",
      options: null,
      requiresSecret: false,
    });
  }

  return { checks, blockers, warnings, actions, identity, names };
}

/** A check that only a later phase can answer. */
function plannedChecks(): CheckResult[] {
  return [
    {
      id: "github.app",
      title: "GitHub App",
      status: "planned",
      detail:
        "The GitHub App is created during the GitHub-connection phase, so its id and installation id are not known yet.",
      phase: "github-connection",
      remediation: null,
      data: {},
    },
    {
      id: "inference.route",
      title: "Inference route",
      status: "planned",
      detail:
        "The model route and the inference credential are chosen during the inference-policy phase.",
      phase: "inference-policy",
      remediation: null,
      data: {},
    },
    {
      id: "owner.enrolment",
      title: "Owner enrolment",
      status: "planned",
      detail:
        "The owner who owns the deployment and their runtime resources are enrolled during the owner-enrolment phase.",
      phase: "owner-enrolment",
      remediation: null,
      data: {},
    },
    {
      id: "webhook.endpoint",
      title: "Webhook endpoint",
      status: "planned",
      detail:
        "The webhook URL is only known once the core deploy has produced it.",
      phase: "webhook-connection",
      remediation: null,
      data: {},
    },
  ];
}

async function checkTerraform(runner: CommandRunner): Promise<Outcome> {
  const result = await runner.run("terraform", ["version"]);
  if (result.code === COMMAND_NOT_FOUND) {
    return {
      checks: [
        {
          id: "tools.terraform",
          title: "Terraform",
          status: "fail",
          detail: "terraform is not installed on this machine",
          phase: "preflight",
          remediation: "Install Terraform 1.0 or newer.",
          data: {},
        },
      ],
      blockers: [
        {
          id: "tools.terraform",
          title: "Terraform is not installed",
          detail:
            "Terraform is not installed: no terraform executable was found on PATH. The install applies Terraform, so the CLI cannot run without it.",
          phase: "preflight",
          remediation: "Install Terraform 1.0 or newer, then re-run this command.",
        },
      ],
      warnings: [],
    };
  }
  if (result.code !== 0) {
    return {
      checks: [
        {
          id: "tools.terraform",
          title: "Terraform",
          status: "fail",
          detail: `terraform version exited with code ${result.code}`,
          phase: "preflight",
          remediation: "Run `terraform version` to see what is wrong.",
          data: { code: result.code },
        },
      ],
      blockers: [
        {
          id: "tools.terraform",
          title: "Terraform is not working",
          detail: `\`terraform version\` exited with code ${result.code}.`,
          phase: "preflight",
          remediation: "Run `terraform version` to see what is wrong, then re-run this command.",
        },
      ],
      warnings: [],
    };
  }

  const version = parseTerraformVersion(result.stdout);
  const tooOld = version !== null && compareVersions(version, MINIMUM_TERRAFORM_VERSION) < 0;
  return {
    checks: [
      {
        id: "tools.terraform",
        title: "Terraform",
        status: tooOld ? "fail" : "pass",
        detail: version
          ? `terraform ${version}${tooOld ? ` is older than the required ${MINIMUM_TERRAFORM_VERSION}` : ""}`
          : "terraform is installed",
        phase: "preflight",
        remediation: tooOld ? `Upgrade Terraform to ${MINIMUM_TERRAFORM_VERSION} or newer.` : null,
        data: version ? { version } : {},
      },
    ],
    blockers: tooOld
      ? [
          {
            id: "tools.terraform",
            title: "Terraform is too old",
            detail: `Terraform ${version} is older than the required ${MINIMUM_TERRAFORM_VERSION}.`,
            phase: "preflight",
            remediation: `Upgrade Terraform to ${MINIMUM_TERRAFORM_VERSION} or newer.`,
          },
        ]
      : [],
    warnings: [],
  };
}

async function checkGit(runner: CommandRunner): Promise<Outcome> {
  const result = await runner.run("git", ["--version"]);
  const present = result.code === 0;
  return {
    checks: [
      {
        id: "tools.git",
        title: "Git",
        status: present ? "pass" : "warn",
        detail: present
          ? result.stdout.trim() || "git is installed"
          : "git is not installed on this machine",
        phase: "preflight",
        remediation: present
          ? null
          : "Git is not needed to produce the plan, but the install fetches modules with it.",
        data: {},
      },
    ],
    blockers: [],
    warnings: present
      ? []
      : [
          {
            id: "tools.git",
            title: "Git is not installed",
            detail: "The install fetches Terraform modules with git.",
            phase: "preflight",
            remediation: "Install git before running the install.",
          },
        ],
  };
}

/**
 * Check the Terraform state bucket.
 *
 * Three cases matter, and they are not the same:
 *
 *   - the bucket does not exist: the plan creates it, so this is fine;
 *   - the bucket exists and these credentials can read it: check the
 *     versioning and the encryption, and warn about each separately;
 *   - the bucket exists and these credentials CANNOT read it: the name
 *     is taken by somebody else, and the install cannot use it. That is
 *     a blocker, not a warning.
 */
async function checkStateBucket(provider: InstallProvider, bucket: string): Promise<Outcome> {
  const summary = await provider.describeBucket(bucket);

  if (!summary.exists) {
    return {
      checks: [
        {
          id: "state.bucket",
          title: "Terraform state bucket",
          status: "pass",
          detail: `s3://${bucket} does not exist yet; the plan creates it before Terraform runs`,
          phase: "bootstrap",
          remediation: null,
          data: { bucket, exists: false },
        },
      ],
      blockers: [],
      warnings: [],
    };
  }

  if (!summary.accessible) {
    return {
      checks: [
        {
          id: "state.bucket",
          title: "Terraform state bucket",
          status: "fail",
          detail: `s3://${bucket} exists, but these credentials cannot read it: the name belongs to another account`,
          phase: "bootstrap",
          remediation: `Choose another state bucket with --state-bucket.`,
          data: { bucket, exists: true, accessible: false },
        },
      ],
      blockers: [
        {
          id: "state.bucket",
          title: "The state bucket name is taken",
          detail: `s3://${bucket} exists but is not accessible to these credentials, so the install cannot use it.`,
          phase: "bootstrap",
          remediation: "Choose another state bucket with --state-bucket.",
        },
      ],
      warnings: [],
    };
  }

  const warnings: Finding[] = [];
  if (summary.versioning !== "Enabled") {
    warnings.push({
      id: "state.bucket.versioning",
      title: "The state bucket has no versioning",
      detail: `s3://${bucket} does not have versioning enabled, so an accidental overwrite of the Terraform state loses the previous state irrecoverably.`,
      phase: "bootstrap",
      remediation: "Enable versioning on the state bucket.",
    });
  }
  if (!summary.encryption) {
    warnings.push({
      id: "state.bucket.encryption",
      title: "The state bucket has no default encryption",
      detail: `s3://${bucket} has no default server-side encryption configured.`,
      phase: "bootstrap",
      remediation: "Enable default encryption on the state bucket.",
    });
  }

  return {
    checks: [
      {
        id: "state.bucket",
        title: "Terraform state bucket",
        status: warnings.length > 0 ? "warn" : "pass",
        detail: `s3://${bucket} exists (versioning: ${summary.versioning ?? "disabled"}, encryption: ${summary.encryption ?? "none"})`,
        phase: "bootstrap",
        remediation: warnings.length > 0 ? "See the warnings below." : null,
        data: {
          bucket,
          exists: true,
          accessible: true,
          versioning: summary.versioning,
          encryption: summary.encryption,
        },
      },
    ],
    blockers: [],
    warnings,
  };
}

/**
 * Check the network the agent instance will run in.
 *
 * Two rules:
 *
 *   - the VPC is chosen explicitly when there is no default one. Picking
 *     "the first VPC" silently would put the agent somewhere the
 *     operator never chose.
 *   - a subnet is usable only when it can both route to the internet
 *     AND give the instance a public address. The agent is launched
 *     without a network interface, so `MapPublicIpOnLaunch` is what
 *     decides whether it can reach GitHub.
 */
async function checkNetwork(
  provider: InstallProvider,
  options: PreflightOptions,
): Promise<Outcome> {
  const checks: CheckResult[] = [];
  const blockers: Finding[] = [];
  const warnings: Finding[] = [];

  const vpcs = await provider.listVpcs();

  if (vpcs.length === 0) {
    return {
      checks: [
        {
          id: "network.vpc",
          title: "VPC",
          status: "fail",
          detail: `no VPC exists in ${options.region}`,
          phase: "preflight",
          remediation: "Create a VPC in this region, or pass an existing one with --vpc-id.",
          data: { region: options.region },
        },
      ],
      blockers: [
        {
          id: "network.vpc",
          title: "No VPC in this region",
          detail: `The agent instance needs a VPC, and ${options.region} has none.`,
          phase: "preflight",
          remediation: "Create a VPC in this region, or pass an existing one with --vpc-id.",
        },
      ],
      warnings: [],
    };
  }

  const defaultVpc = vpcs.find((vpc) => vpc.isDefault) ?? null;
  const chosen = options.vpcId
    ? vpcs.find((vpc) => vpc.vpcId === options.vpcId)
    : (defaultVpc ?? null);

  if (options.vpcId && !chosen) {
    return {
      checks: [
        {
          id: "network.vpc",
          title: "VPC",
          status: "fail",
          detail: `VPC ${options.vpcId} does not exist in ${options.region}`,
          phase: "preflight",
          remediation: "Pass the id of a VPC that exists in this region.",
          data: { vpcId: options.vpcId },
        },
      ],
      blockers: [
        {
          id: "network.vpc",
          title: "The chosen VPC does not exist",
          detail: `VPC ${options.vpcId} is not in ${options.region}.`,
          phase: "preflight",
          remediation: "Pass the id of a VPC that exists in this region.",
        },
      ],
      warnings: [],
    };
  }

  let vpc = chosen;
  if (!vpc) {
    // No default VPC and none chosen. Rather than pick one silently,
    // say so and let the operator choose.
    vpc = vpcs[0] ?? null;
    if (!vpc) {
      return {
        checks: [
          {
            id: "network.vpc",
            title: "VPC",
            status: "fail",
            detail: `no VPC exists in ${options.region}`,
            phase: "preflight",
            remediation: "Create a VPC in this region, or pass an existing one with --vpc-id.",
            data: { region: options.region },
          },
        ],
        blockers: [
          {
            id: "network.vpc",
            title: "No VPC in this region",
            detail: `The agent instance needs a VPC, and ${options.region} has none.`,
            phase: "preflight",
            remediation: "Create a VPC in this region, or pass an existing one with --vpc-id.",
          },
        ],
        warnings: [],
      };
    }
    checks.push({
      id: "network.vpc",
      title: "VPC",
      status: "warn",
      detail: `no default VPC in ${options.region}; using ${vpc.vpcId}${vpc.name ? ` (${vpc.name})` : ""}`,
      phase: "preflight",
      remediation: "Pass the VPC you want with --vpc-id.",
      data: { vpcId: vpc.vpcId, isDefault: false, count: vpcs.length },
    });
    warnings.push({
      id: "network.vpc.no-default",
      title: "No default VPC",
      detail: `This account has no default VPC in ${options.region}, so the first one (${vpc.vpcId}) was used.`,
      phase: "preflight",
      remediation: "Pass the VPC you want with --vpc-id.",
    });
  } else {
    checks.push({
      id: "network.vpc",
      title: "VPC",
      status: "pass",
      detail: `using ${vpc.vpcId}${vpc.name ? ` (${vpc.name})` : ""}${vpc.isDefault ? " [default]" : ""}`,
      phase: "preflight",
      remediation: null,
      data: { vpcId: vpc.vpcId, isDefault: vpc.isDefault, count: vpcs.length },
    });
  }

  // --- subnets --------------------------------------------------------

  const subnets = await provider.listSubnets(vpc.vpcId);
  const usable = subnets.filter((subnet) => subnet.usableForAgent);
  const chosenSubnet = options.subnetId
    ? subnets.find((subnet) => subnet.subnetId === options.subnetId)
    : (usable[0] ?? null);

  if (options.subnetId && !chosenSubnet) {
    return {
      checks: [
        ...checks,
        {
          id: "network.subnet",
          title: "Public subnet",
          status: "fail",
          detail: `subnet ${options.subnetId} does not exist in ${vpc.vpcId}`,
          phase: "preflight",
          remediation: "Pass the id of a subnet that exists in this VPC.",
          data: { subnetId: options.subnetId, vpcId: vpc.vpcId },
        },
      ],
      blockers: [
        ...blockers,
        {
          id: "network.subnet",
          title: "The chosen subnet does not exist",
          detail: `Subnet ${options.subnetId} is not in ${vpc.vpcId}.`,
          phase: "preflight",
          remediation: "Pass the id of a subnet that exists in this VPC.",
        },
      ],
      warnings,
    };
  }

  if (!chosenSubnet) {
    const routable = subnets.filter((subnet) => subnet.isPublic);
    return {
      checks: [
        ...checks,
        {
          id: "network.subnet",
          title: "Public subnet",
          status: "fail",
          detail:
            routable.length === 0
              ? `no subnet in ${vpc.vpcId} routes to an internet gateway`
              : `no subnet in ${vpc.vpcId} both routes to an internet gateway and assigns a public IP on launch`,
          phase: "preflight",
          remediation:
            "The agent is launched without a network interface, so its subnet must route to an internet gateway AND have MapPublicIpOnLaunch enabled. Pass one with --subnet-id.",
          data: {
            vpcId: vpc.vpcId,
            subnets: subnets.length,
            routable: routable.length,
            usable: 0,
          },
        },
      ],
      blockers: [
        ...blockers,
        {
          id: "network.subnet",
          title: "No usable subnet",
          detail: `The agent instance needs a subnet that can reach the internet, and ${vpc.vpcId} has none.`,
          phase: "preflight",
          remediation:
            "The agent is launched without a network interface, so its subnet must route to an internet gateway AND have MapPublicIpOnLaunch enabled. Pass one with --subnet-id.",
        },
      ],
      warnings,
    };
  }

  checks.push({
    id: "network.subnet",
    title: "Public subnet",
    // A subnet the operator chose explicitly, but which cannot reach
    // the internet, is not a pass: the check itself has to say so.
    status: chosenSubnet.usableForAgent ? "pass" : "warn",
    detail: `using ${chosenSubnet.subnetId} in ${chosenSubnet.availabilityZone}`,
    phase: "preflight",
    remediation: null,
    data: {
      subnetId: chosenSubnet.subnetId,
      availabilityZone: chosenSubnet.availabilityZone,
      isPublic: chosenSubnet.isPublic,
      mapPublicIpOnLaunch: chosenSubnet.mapPublicIpOnLaunch,
      usableSubnetCount: usable.length,
    },
  });

  if (!chosenSubnet.usableForAgent) {
    warnings.push({
      id: "network.subnet.private",
      title: "The chosen subnet cannot reach the internet",
      detail: chosenSubnet.isPublic
        ? `Subnet ${chosenSubnet.subnetId} routes to an internet gateway but does not assign a public IP on launch, so the agent instance would have no address to reach GitHub.`
        : `Subnet ${chosenSubnet.subnetId} has no route to an internet gateway.`,
      phase: "preflight",
      remediation:
        "Enable MapPublicIpOnLaunch on the subnet, or pass a subnet that has it with --subnet-id.",
    });
  }

  return { checks, blockers, warnings };
}

/**
 * Look for resources that already carry the names the installation
 * would use.
 *
 * A collision is a blocker, never something to overwrite: the CLI
 * cannot know whether the existing resource belongs to another
 * installation or to something else entirely.
 */
async function checkCollisions(
  provider: InstallProvider,
  names: AwsResourceNames,
): Promise<Outcome> {
  const checks: CheckResult[] = [];
  const blockers: Finding[] = [];

  // Every kind the plan creates, except the two it does not create:
  //
  //   - the parameters, which the existing-configuration check looks
  //     for with ONE listing of the whole prefix rather than ten
  //     individual lookups;
  //   - the agent image, which the release publishes publicly and
  //     which the machine-image phase resolves rather than creates.
  //
  // A kind that is missing from this list would let the preflight
  // report "no collisions" while the apply failed on an existing
  // resource with the same name.
  const core: { kind: Parameters<InstallProvider["findResource"]>[0]; name: string }[] = [
    { kind: "lambda-function", name: names.lambdaFunction },
    { kind: "api-gateway", name: names.apiGateway },
    { kind: "iam-role", name: names.lambdaRole },
    { kind: "iam-role", name: names.ec2AgentRole },
    { kind: "iam-role", name: names.schedulerRole },
    { kind: "iam-instance-profile", name: names.ec2AgentProfile },
    { kind: "ec2-security-group", name: names.agentSecurityGroup },
    { kind: "sqs-queue", name: names.lambdaDlq },
    { kind: "sns-topic", name: names.alertsTopic },
    { kind: "cloudwatch-alarm", name: names.lambdaErrorsAlarm },
    { kind: "cloudwatch-log-group", name: names.lambdaLogGroup },
  ];

  const storage: { kind: Parameters<InstallProvider["findResource"]>[0]; name: string }[] = [
    { kind: "s3-bucket", name: names.sttModelsBucket },
    { kind: "s3-bucket", name: names.agentLogsBucket },
  ];

  for (const group of [
    { id: "collisions.core", title: "Existing core resources", items: core },
    { id: "collisions.storage", title: "Existing storage resources", items: storage },
  ]) {
    const found: string[] = [];
    for (const item of group.items) {
      const existing = await provider.findResource(item.kind, item.name);
      if (existing) {
        found.push(`${item.kind} ${item.name}`);
      }
    }
    checks.push({
      id: group.id,
      title: group.title,
      status: found.length > 0 ? "fail" : "pass",
      detail:
        found.length > 0
          ? `already present: ${found.join(", ")}`
          : "no existing Blitzlog resource uses the names this installation would use",
      phase: "preflight",
      remediation:
        found.length > 0
          ? "Choose a different environment, or remove the existing resources. Blitzlog never overwrites a resource it did not create."
          : null,
      data: { collisions: found },
    });
    if (found.length > 0) {
      blockers.push({
        id: group.id,
        title: "Existing resources collide with this installation",
        detail: `Already present: ${found.join(", ")}.`,
        phase: "preflight",
        remediation:
          "Choose a different environment, or remove the existing resources. Blitzlog never overwrites a resource it did not create.",
      });
    }
  }

  return { checks, blockers, warnings: [] };
}

/**
 * Look for configuration that a previous installation left behind.
 *
 * Blitzlog does not adopt an existing installation silently. An
 * operator has to say so explicitly, which is what issue #242 turns
 * into a migration step.
 *
 * The parameter names are the ones the stacks actually write. There are
 * two conventions in the tree — the bootstrap stack writes flat leaf
 * names (`github-app-id`) and the core module reads nested ones
 * (`github-app/id`) — so both are matched.
 *
 * A failure to LIST the parameters is reported as a failure. Silently
 * treating "I could not read the parameter store" as "there is nothing
 * there" would let the install proceed into an environment it has not
 * inspected.
 */
async function checkExistingConfiguration(
  provider: InstallProvider,
  names: AwsResourceNames,
): Promise<Outcome> {
  const parameters = await provider.listParameters(names.ssmRoot);
  const markers = awsInstallationMarkerParameters(names.environment);
  const installed = parameters.filter((parameter) => markers.has(parameter.name));

  // The parameters the core deploy would create are collisions too.
  // They are checked here, from the SAME listing, rather than with ten
  // individual lookups: the plan creates them all under one prefix.
  const existingParameters = names.ssmParameters.filter((name) =>
    parameters.some((parameter) => parameter.name === name),
  );
  // The parameters the core deploy would create are collisions too.
  // They are checked here, from the SAME listing, rather than with ten
  // individual lookups: the plan creates them all under one prefix.
  //
  // Both findings are reported: a parameter that exists is BOTH a
  // collision and a sign that the environment is already configured.
  const collisionChecks: CheckResult[] = [];
  const collisionBlockers: Finding[] = [];
  if (existingParameters.length > 0) {
    // The same "kind name" format as the other collision checks, so a
    // consumer can read them all the same way.
    const listed = existingParameters.map((name) => `ssm-parameter ${name}`);
    collisionChecks.push({
      id: "collisions.parameters",
      title: "Existing Blitzlog parameters",
      status: "fail",
      detail: `already present: ${listed.join(", ")}`,
      phase: "preflight",
      remediation:
        "Choose a different environment, or remove the existing parameters. Blitzlog never overwrites a resource it did not create.",
      data: { collisions: listed },
    });
    collisionBlockers.push({
      id: "collisions.parameters",
      title: "Existing resources collide with this installation",
      detail: `Already present: ${listed.join(", ")}.`,
      phase: "preflight",
      remediation:
        "Choose a different environment, or remove the existing parameters. Blitzlog never overwrites a resource it did not create.",
    });
  }

  if (installed.length > 0) {
    const detail = `parameters already exist under ${names.ssmRoot}: ${installed
      .map((parameter) => parameter.name)
      .join(", ")}`;
    return {
      checks: [
        ...collisionChecks,
        {
          id: "config.existing",
          title: "Existing Blitzlog configuration",
          status: "fail",
          detail,
          phase: "preflight",
          remediation:
            "This account already holds a Blitzlog installation. Blitzlog does not adopt it silently; migrate it explicitly or install into a different environment.",
          data: { parameters: installed.map((parameter) => parameter.name) },
        },
      ],
      blockers: [
        ...collisionBlockers,
        {
          id: "config.existing",
          title: "An existing Blitzlog installation was found",
          detail,
          phase: "preflight",
          remediation:
            "Blitzlog does not adopt an existing installation silently. Migrate it explicitly, or install into a different environment.",
        },
      ],
      warnings: [],
    };
  }

  return {
    checks: [
      ...collisionChecks,
      {
        id: "config.existing",
        title: "Existing Blitzlog configuration",
        status: "pass",
        detail: `no Blitzlog parameters exist under ${names.ssmRoot}`,
        phase: "preflight",
        remediation: null,
        data: { parameters: [] },
      },
    ],
    blockers: collisionBlockers,
    warnings: [],
  };
}

/**
 * Look for the agent image.
 *
 * The check never reports a pass. Nothing here can verify that an
 * image is the Blitzlog agent image: the signed install manifest
 * (issue #241) is the trust anchor, and until it exists an image whose
 * NAME matches is a candidate, not a verified image.
 */
async function checkAgentImage(
  provider: InstallProvider,
  region: string,
): Promise<Outcome> {
  let candidate: Awaited<ReturnType<InstallProvider["findAgentImageCandidate"]>> = null;
  let listingError: string | null = null;
  try {
    candidate = await provider.findAgentImageCandidate(region);
  } catch (error) {
    // The images could not be LISTED. That is not the same as there
    // being none, and the detail must not conflate the two.
    listingError = error instanceof Error ? error.message : String(error);
  }

  const detail = listingError
    ? `the images in ${region} could not be listed (${listingError}); the signed install manifest names the image the install uses.`
    : candidate
      ? `found a candidate image ${candidate.imageId}${candidate.name ? ` (${candidate.name})` : ""} in ${region}, but it is not verified: the signed install manifest names the image the install uses.`
      : `no agent image was found in ${region}; the signed install manifest names the image the install uses.`;

  return {
    checks: [
      {
        id: "image.agent",
        title: "Agent image",
        status: "planned",
        detail,
        phase: "machine-image",
        remediation: null,
        data: candidate
          ? { candidateImageId: candidate.imageId, region }
          : { region, listingError },
      },
    ],
    blockers: [],
    warnings: [],
  };
}

/** Extract the version from `terraform version` output. */
export function parseTerraformVersion(output: string): string | null {
  const match = /Terraform\s+v?(\d+\.\d+\.\d+)/i.exec(output);
  return match?.[1] ?? null;
}

/** Compare two dotted versions. */
export function compareVersions(left: string, right: string): number {
  const leftParts = left.split(".").map((part) => Number.parseInt(part, 10) || 0);
  const rightParts = right.split(".").map((part) => Number.parseInt(part, 10) || 0);
  for (let index = 0; index < Math.max(leftParts.length, rightParts.length); index += 1) {
    const difference = (leftParts[index] ?? 0) - (rightParts[index] ?? 0);
    if (difference !== 0) {
      return difference;
    }
  }
  return 0;
}
