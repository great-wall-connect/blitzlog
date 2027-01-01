/**
 * The read-only preflight.
 *
 * The preflight answers one question: if the operator ran the install
 * right now, what would stop it? Every answer is a check with a
 * status, and every failure carries a remediation the operator can act
 * on. Nothing here raises a stack trace at the operator.
 *
 * A check that CANNOT run yet — because it depends on a later phase —
 * is reported with the status `planned`. It is never dropped: a check
 * that silently disappears is indistinguishable from a check that
 * passed, and the difference matters when the operator is deciding
 * whether to approve.
 */

import type { CheckResult, Finding, NextAction } from "../protocol/types.ts";
import type { CallerIdentity, InstallProvider } from "../providers/contracts.ts";
import { awsResourceNames, type AwsResourceNames } from "../naming.ts";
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

/**
 * Run every preflight check.
 *
 * The checks are independent: one failing check does not stop the
 * others, because the operator wants the whole list of problems in one
 * pass, not one problem per run.
 */
export async function runPreflight(input: PreflightInput): Promise<PreflightResult> {
  const { provider, runner, options } = input;
  const names = awsResourceNames(options.environment);

  const checks: CheckResult[] = [];
  const blockers: Finding[] = [];
  const warnings: Finding[] = [];
  const actions: NextAction[] = [];

  // --- local tools ----------------------------------------------------

  const terraform = await checkTerraform(runner);
  checks.push(terraform.check);
  if (terraform.blocker) {
    blockers.push(terraform.blocker);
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

  const git = await checkGit(runner);
  checks.push(git.check);
  if (git.warning) {
    warnings.push(git.warning);
  }

  // --- identity -------------------------------------------------------

  let identity: CallerIdentity | null = null;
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
    const detail = error instanceof Error ? error.message : String(error);
    checks.push({
      id: "identity.caller",
      title: "Caller identity",
      status: "fail",
      detail,
      phase: "preflight",
      remediation:
        "Configure AWS credentials for this machine (AWS_PROFILE, ~/.aws/credentials, or an instance role) and re-run.",
      data: {},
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
      description:
        "Configure AWS credentials on this machine, then re-run `blitzlog doctor`.",
      url: "https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-files.html",
      command: null,
      options: null,
      requiresSecret: false,
    });
  }

  const knownRegion = await provider.isKnownRegion(options.region);
  checks.push({
    id: "identity.region",
    title: "Region",
    status: knownRegion ? "pass" : "fail",
    detail: knownRegion
      ? `region ${options.region} is available to this account`
      : `region ${options.region} is not a known AWS region`,
    phase: "preflight",
    remediation: knownRegion
      ? null
      : `Pass a region that exists, for example --region ap-east-1.`,
    data: { region: options.region },
  });
  if (!knownRegion) {
    blockers.push({
      id: "identity.region",
      title: `Unknown region ${options.region}`,
      detail: `AWS does not recognise the region name "${options.region}".`,
      phase: "preflight",
      remediation: "Pass a region that exists, for example --region ap-east-1.",
    });
  }

  // --- state bucket ---------------------------------------------------

  const stateBucket = await checkStateBucket(provider, options.stateBucket);
  checks.push(stateBucket.check);
  if (stateBucket.warning) {
    warnings.push(stateBucket.warning);
  }

  // --- network --------------------------------------------------------

  const network = await checkNetwork(provider, options);
  checks.push(...network.checks);
  blockers.push(...network.blockers);
  warnings.push(...network.warnings);

  // --- collisions and existing configuration --------------------------

  const collisions = await checkCollisions(provider, names);
  checks.push(...collisions.checks);
  blockers.push(...collisions.blockers);

  const existing = await checkExistingConfiguration(provider, names);
  checks.push(existing.check);
  if (existing.blocker) {
    blockers.push(existing.blocker);
  }
  if (existing.warning) {
    warnings.push(existing.warning);
  }

  // --- the agent image ------------------------------------------------

  const image = await checkAgentImage(provider, options.region);
  checks.push(image.check);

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

async function checkTerraform(runner: CommandRunner): Promise<{
  check: CheckResult;
  blocker: Finding | null;
}> {
  const result = await runner.run("terraform", ["version"]);
  if (result.code === COMMAND_NOT_FOUND) {
    return {
      check: {
        id: "tools.terraform",
        title: "Terraform",
        status: "fail",
        detail: "terraform is not installed on this machine",
        phase: "preflight",
        remediation: "Install Terraform 1.0 or newer.",
        data: {},
      },
      blocker: {
        id: "tools.terraform",
        title: "Terraform is not installed",
        detail:
          "Terraform is not installed: no terraform executable was found on PATH. The install applies Terraform, so the CLI cannot run without it.",
        phase: "preflight",
        remediation: "Install Terraform 1.0 or newer, then re-run this command.",
      },
    };
  }
  if (result.code !== 0) {
    return {
      check: {
        id: "tools.terraform",
        title: "Terraform",
        status: "fail",
        detail: `terraform version exited with code ${result.code}`,
        phase: "preflight",
        remediation: "Run `terraform version` to see what is wrong.",
        data: { code: result.code },
      },
      blocker: {
        id: "tools.terraform",
        title: "Terraform is not working",
        detail: `\`terraform version\` exited with code ${result.code}.`,
        phase: "preflight",
        remediation: "Run `terraform version` to see what is wrong, then re-run this command.",
      },
    };
  }

  const version = parseTerraformVersion(result.stdout);
  const tooOld = version !== null && compareVersions(version, MINIMUM_TERRAFORM_VERSION) < 0;
  return {
    check: {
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
    blocker: tooOld
      ? {
          id: "tools.terraform",
          title: "Terraform is too old",
          detail: `Terraform ${version} is older than the required ${MINIMUM_TERRAFORM_VERSION}.`,
          phase: "preflight",
          remediation: `Upgrade Terraform to ${MINIMUM_TERRAFORM_VERSION} or newer.`,
        }
      : null,
  };
}

async function checkGit(runner: CommandRunner): Promise<{
  check: CheckResult;
  warning: Finding | null;
}> {
  const result = await runner.run("git", ["--version"]);
  const present = result.code === 0;
  return {
    check: {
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
    warning: present
      ? null
      : {
          id: "tools.git",
          title: "Git is not installed",
          detail: "The install fetches Terraform modules with git.",
          phase: "preflight",
          remediation: "Install git before running the install.",
        },
  };
}

async function checkStateBucket(
  provider: InstallProvider,
  bucket: string,
): Promise<{ check: CheckResult; warning: Finding | null }> {
  const summary = await provider.describeBucket(bucket);
  if (!summary.exists) {
    return {
      check: {
        id: "state.bucket",
        title: "Terraform state bucket",
        status: "pass",
        detail: `s3://${bucket} does not exist yet; the plan creates it before Terraform runs`,
        phase: "bootstrap",
        remediation: null,
        data: { bucket, exists: false },
      },
      warning: null,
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
    check: {
      id: "state.bucket",
      title: "Terraform state bucket",
      status: warnings.length > 0 ? "warn" : "pass",
      detail: `s3://${bucket} exists (versioning: ${summary.versioning ?? "disabled"}, encryption: ${summary.encryption ?? "none"})`,
      phase: "bootstrap",
      remediation: warnings.length > 0 ? "See the warnings below." : null,
      data: {
        bucket,
        exists: true,
        versioning: summary.versioning,
        encryption: summary.encryption,
      },
    },
    warning:
      warnings.length > 0
        ? {
            id: "state.bucket",
            title: "The Terraform state bucket needs attention",
            detail: warnings.map((warning) => warning.title).join("; "),
            phase: "bootstrap",
            remediation: "See the individual warnings.",
          }
        : null,
  };
}

async function checkNetwork(
  provider: InstallProvider,
  options: PreflightOptions,
): Promise<{
  checks: CheckResult[];
  blockers: Finding[];
  warnings: Finding[];
}> {
  const checks: CheckResult[] = [];
  const blockers: Finding[] = [];
  const warnings: Finding[] = [];

  let vpcs: Awaited<ReturnType<InstallProvider["listVpcs"]>>;
  try {
    vpcs = await provider.listVpcs();
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    checks.push({
      id: "network.vpc",
      title: "VPC",
      status: "fail",
      detail,
      phase: "preflight",
      remediation: "Check that the credentials can describe VPCs in this region.",
      data: {},
    });
    blockers.push({
      id: "network.vpc",
      title: "The VPCs could not be listed",
      detail,
      phase: "preflight",
      remediation: "Check that the credentials can describe VPCs in this region.",
    });
    return { checks, blockers, warnings };
  }

  const selectedVpc = options.vpcId
    ? vpcs.find((vpc) => vpc.vpcId === options.vpcId)
    : (vpcs.find((vpc) => vpc.isDefault) ?? vpcs[0]);

  if (vpcs.length === 0) {
    checks.push({
      id: "network.vpc",
      title: "VPC",
      status: "fail",
      detail: `no VPC exists in ${options.region}`,
      phase: "preflight",
      remediation: "Create a VPC in this region, or pass an existing one with --vpc-id.",
      data: { region: options.region },
    });
    blockers.push({
      id: "network.vpc",
      title: "No VPC in this region",
      detail: `The agent instance needs a VPC, and ${options.region} has none.`,
      phase: "preflight",
      remediation: "Create a VPC in this region, or pass an existing one with --vpc-id.",
    });
    return { checks, blockers, warnings };
  }

  if (!selectedVpc) {
    checks.push({
      id: "network.vpc",
      title: "VPC",
      status: "fail",
      detail: `VPC ${options.vpcId} does not exist in ${options.region}`,
      phase: "preflight",
      remediation: "Pass the id of a VPC that exists in this region.",
      data: { vpcId: options.vpcId },
    });
    blockers.push({
      id: "network.vpc",
      title: "The chosen VPC does not exist",
      detail: `VPC ${options.vpcId} is not in ${options.region}.`,
      phase: "preflight",
      remediation: "Pass the id of a VPC that exists in this region.",
    });
    return { checks, blockers, warnings };
  }

  const vpc = selectedVpc;
  checks.push({
    id: "network.vpc",
    title: "VPC",
    status: "pass",
    detail: `using ${vpc.vpcId}${vpc.name ? ` (${vpc.name})` : ""}${vpc.isDefault ? " [default]" : ""}`,
    phase: "preflight",
    remediation: null,
    data: { vpcId: vpc.vpcId, isDefault: vpc.isDefault, count: vpcs.length },
  });

  // --- subnets --------------------------------------------------------

  let subnets: Awaited<ReturnType<InstallProvider["listSubnets"]>>;
  try {
    subnets = await provider.listSubnets(vpc.vpcId);
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    checks.push({
      id: "network.subnet",
      title: "Public subnet",
      status: "fail",
      detail,
      phase: "preflight",
      remediation: "Check that the credentials can describe subnets in this region.",
      data: {},
    });
    blockers.push({
      id: "network.subnet",
      title: "The subnets could not be listed",
      detail,
      phase: "preflight",
      remediation: "Check that the credentials can describe subnets in this region.",
    });
    return { checks, blockers, warnings };
  }

  const publicSubnets = subnets.filter((subnet) => subnet.isPublic);
  const selectedSubnet = options.subnetId
    ? subnets.find((subnet) => subnet.subnetId === options.subnetId)
    : publicSubnets[0];

  if (options.subnetId && !selectedSubnet) {
    checks.push({
      id: "network.subnet",
      title: "Public subnet",
      status: "fail",
      detail: `subnet ${options.subnetId} does not exist in ${vpc.vpcId}`,
      phase: "preflight",
      remediation: "Pass the id of a subnet that exists in this VPC.",
      data: { subnetId: options.subnetId },
    });
    blockers.push({
      id: "network.subnet",
      title: "The chosen subnet does not exist",
      detail: `Subnet ${options.subnetId} is not in ${vpc.vpcId}.`,
      phase: "preflight",
      remediation: "Pass the id of a subnet that exists in this VPC.",
    });
    return { checks, blockers, warnings };
  }

  if (!selectedSubnet) {
    checks.push({
      id: "network.subnet",
      title: "Public subnet",
      status: "fail",
      detail: `no public subnet exists in ${vpc.vpcId}`,
      phase: "preflight",
      remediation:
        "Create a subnet whose route table reaches an internet gateway, or pass one with --subnet-id.",
      data: { vpcId: vpc.vpcId, subnets: subnets.length, publicSubnets: 0 },
    });
    blockers.push({
      id: "network.subnet",
      title: "No public subnet",
      detail: `The agent instance needs a subnet that can reach the internet, and ${vpc.vpcId} has none.`,
      phase: "preflight",
      remediation:
        "Create a subnet whose route table reaches an internet gateway, or pass one with --subnet-id.",
    });
    return { checks, blockers, warnings };
  }

  checks.push({
    id: "network.subnet",
    title: "Public subnet",
    status: "pass",
    detail: `using ${selectedSubnet.subnetId} in ${selectedSubnet.availabilityZone}${selectedSubnet.isPublic ? "" : " (not public)"}`,
    phase: "preflight",
    remediation: null,
    data: {
      subnetId: selectedSubnet.subnetId,
      availabilityZone: selectedSubnet.availabilityZone,
      isPublic: selectedSubnet.isPublic,
      publicSubnetCount: publicSubnets.length,
    },
  });

  if (!selectedSubnet.isPublic) {
    const warning: Finding = {
      id: "network.subnet.private",
      title: "The chosen subnet is not public",
      detail: `Subnet ${selectedSubnet.subnetId} has no route to an internet gateway.`,
      phase: "preflight",
      remediation:
        "The agent reaches GitHub and the inference provider over the internet; a private subnet needs a NAT gateway.",
    };
    warnings.push(warning);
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
): Promise<{ checks: CheckResult[]; blockers: Finding[] }> {
  const checks: CheckResult[] = [];
  const blockers: Finding[] = [];

  const core: { kind: Parameters<InstallProvider["findResource"]>[0]; name: string }[] = [
    { kind: "lambda-function", name: names.lambdaFunction },
    { kind: "api-gateway", name: names.apiGateway },
    { kind: "iam-role", name: names.lambdaRole },
    { kind: "iam-role", name: names.ec2AgentRole },
    { kind: "iam-role", name: names.schedulerRole },
    { kind: "ec2-security-group", name: names.agentSecurityGroup },
  ];

  const storage: { kind: Parameters<InstallProvider["findResource"]>[0]; name: string }[] = [
    { kind: "s3-bucket", name: names.sttModelsBucket },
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

  return { checks, blockers };
}

/**
 * Look for configuration that a previous installation left behind.
 *
 * Blitzlog does not adopt an existing installation silently. An
 * operator has to say so explicitly, which is what issue #242 turns
 * into a migration step.
 */
async function checkExistingConfiguration(
  provider: InstallProvider,
  names: AwsResourceNames,
): Promise<{ check: CheckResult; blocker: Finding | null; warning: Finding | null }> {
  let parameters: Awaited<ReturnType<InstallProvider["listParameters"]>>;
  try {
    parameters = await provider.listParameters(names.ssmRoot);
  } catch {
    parameters = [];
  }

  const installed = parameters.filter((parameter) =>
    /\/github-app\/(id|installation-id)$/.test(parameter.name),
  );

  if (installed.length > 0) {
    const detail = `parameters already exist under ${names.ssmRoot}: ${installed
      .map((parameter) => parameter.name)
      .join(", ")}`;
    return {
      check: {
        id: "config.existing",
        title: "Existing Blitzlog configuration",
        status: "fail",
        detail,
        phase: "preflight",
        remediation:
          "This account already holds a Blitzlog installation. Blitzlog does not adopt it silently; migrate it explicitly or install into a different environment.",
        data: { parameters: installed.map((parameter) => parameter.name) },
      },
      blocker: {
        id: "config.existing",
        title: "An existing Blitzlog installation was found",
        detail,
        phase: "preflight",
        remediation:
          "Blitzlog does not adopt an existing installation silently. Migrate it explicitly, or install into a different environment.",
      },
      warning: null,
    };
  }

  return {
    check: {
      id: "config.existing",
      title: "Existing Blitzlog configuration",
      status: "pass",
      detail: `no Blitzlog parameters exist under ${names.ssmRoot}`,
      phase: "preflight",
      remediation: null,
      data: { parameters: [] },
    },
    blocker: null,
    warning: null,
  };
}

async function checkAgentImage(
  provider: InstallProvider,
  region: string,
): Promise<{ check: CheckResult }> {
  try {
    const image = await provider.resolveAgentImage(region);
    if (image) {
      return {
        check: {
          id: "image.agent",
          title: "Agent image",
          status: "pass",
          detail: `found ${image.imageId}${image.name ? ` (${image.name})` : ""} in ${region}`,
          phase: "machine-image",
          remediation: null,
          data: { imageId: image.imageId, name: image.name },
        },
      };
    }
  } catch {
    // Fall through to the planned check: not being able to list images
    // is not a reason to fail the preflight.
  }
  return {
    check: {
      id: "image.agent",
      title: "Agent image",
      status: "planned",
      detail: `no agent image is published for ${region} yet; the release manifest names the image the install uses.`,
      phase: "machine-image",
      remediation: null,
      data: { region },
    },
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
