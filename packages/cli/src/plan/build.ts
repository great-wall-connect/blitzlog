/**
 * The install plan.
 *
 * The plan is a description of what an installation WOULD do. It
 * creates nothing, changes nothing and writes nothing.
 *
 * It has to answer three questions for the operator:
 *
 *   1. What would be created? Every resource is named, with the phase
 *      that creates it.
 *   2. What would it cost, and what does it risk? The disclosure is
 *      never empty, and it never promises a cap the platform does not
 *      enforce.
 *   3. What do I run? The plan ends with the exact command the
 *      operator runs themselves.
 */

import type { PhaseId, PhaseStatus } from "../phases.ts";
import { PHASE_METADATA, PHASE_IDS } from "../phases.ts";
import type {
  InstallPlan,
  PlannedPhase,
  PlannedResource,
  PlannedStep,
} from "../protocol/types.ts";
import type { AwsResourceNames } from "../naming.ts";
import type { PreflightResult } from "../preflight/checks.ts";

export interface PlanInput {
  readonly installationId: string;
  readonly provider: string;
  readonly region: string;
  readonly accountId: string | null;
  readonly environment: string;
  readonly targetRepository: string | null;
  readonly stateBucket: string;
  readonly names: AwsResourceNames;
  readonly preflight: PreflightResult;
  readonly createdAt?: string;
}

/**
 * Build the plan.
 *
 * The plan is provider-neutral in shape: the phase list and the
 * resource vocabulary come from the shared contracts. The AWS
 * resource names are the one provider-specific part, and they arrive
 * already computed.
 */
export function buildInstallPlan(input: PlanInput): InstallPlan {
  const names = input.names;
  const blocked = input.preflight.blockers.length > 0;

  const resources: PlannedResource[] = [
    {
      kind: "terraform-state",
      name: input.stateBucket,
      phase: "bootstrap",
      action: "create",
      detail: "The S3 bucket that holds the Terraform state. It must exist before Terraform initialises.",
    },
    {
      kind: "s3-bucket",
      name: names.sttModelsBucket,
      phase: "bootstrap",
      action: "create",
      detail: "The shared bucket holding the speech-to-text model files.",
    },
    {
      kind: "lambda-function",
      name: names.lambdaFunction,
      phase: "core-deploy",
      action: "create",
      detail: "The webhook handler.",
    },
    {
      kind: "api-gateway",
      name: names.apiGateway,
      phase: "core-deploy",
      action: "create",
      detail: "The HTTP API in front of the webhook handler.",
    },
    {
      kind: "iam-role",
      name: names.lambdaRole,
      phase: "core-deploy",
      action: "create",
      detail: "The role the webhook handler assumes.",
    },
    {
      kind: "iam-role",
      name: names.ec2AgentRole,
      phase: "core-deploy",
      action: "create",
      detail: "The role the agent instance assumes.",
    },
    {
      kind: "iam-role",
      name: names.schedulerRole,
      phase: "core-deploy",
      action: "create",
      detail: "The role the scheduler assumes.",
    },
    {
      kind: "ec2-security-group",
      name: names.agentSecurityGroup,
      phase: "core-deploy",
      action: "create",
      detail: "The security group on the agent instance.",
    },
    {
      kind: "ec2-image",
      name: "blitzlog-agent",
      phase: "machine-image",
      action: "confirm",
      detail:
        "The agent machine image. The release publishes one per region; a region without one needs the source image copied into it.",
    },
  ];

  const steps: Record<PhaseId, PlannedStep[]> = {
    preflight: [
      {
        description:
          "Check the machine, the AWS account, the region, the network and the name collisions.",
        operatorRequired: false,
      },
    ],
    "github-connection": [
      {
        description: "Create the GitHub App and install it on the target repository.",
        operatorRequired: true,
      },
      {
        description: "Store the app id, the installation id and the private key in the secret store.",
        operatorRequired: true,
      },
    ],
    "inference-policy": [
      {
        description: "Choose the model route and the provider whose credential is used.",
        operatorRequired: true,
      },
      {
        description: "Write the inference credential to the secret store as a SecureString.",
        operatorRequired: true,
      },
    ],
    "owner-enrolment": [
      {
        description: "Enrol the GitHub user who owns the deployment and their runtime resources.",
        operatorRequired: true,
      },
    ],
    bootstrap: [
      {
        description: `Create s3://${input.stateBucket} if it does not exist, with versioning and encryption.`,
        operatorRequired: true,
      },
      {
        description: "Apply the bootstrap stack: the agent-logs bucket and the speech-to-text models bucket.",
        operatorRequired: true,
      },
    ],
    "machine-image": [
      {
        description: "Resolve the agent image published for this region.",
        operatorRequired: true,
      },
      {
        description: "Copy the source image into the region when the region has no published image.",
        operatorRequired: true,
      },
    ],
    "core-deploy": [
      {
        description: "Apply the core stack: the webhook API, the handler, the roles and the scheduler.",
        operatorRequired: true,
      },
    ],
    "webhook-connection": [
      {
        description: "Point the repository webhook at the deployed webhook URL.",
        operatorRequired: true,
      },
      {
        description: "Verify the webhook secret matches the one the deployment stored.",
        operatorRequired: true,
      },
      {
        description:
          "Label the target issue with a trigger label (`assisted` or `autonomous`) so an agent starts. This is your action: the CLI never applies a trigger label.",
        operatorRequired: true,
      },
    ],
    verification: [
      {
        description: "Confirm the webhook endpoint answers and the record matches the cloud.",
        operatorRequired: false,
      },
    ],
  };

  const plannedChecks: Record<PhaseId, string[]> = {
    preflight: [],
    "github-connection": ["github.app"],
    "inference-policy": ["inference.route"],
    "owner-enrolment": ["owner.enrolment"],
    bootstrap: [],
    "machine-image": ["image.agent"],
    "core-deploy": [],
    "webhook-connection": ["webhook.endpoint"],
    verification: [],
  };

  const phases: PlannedPhase[] = PHASE_IDS.map((id) => {
    const metadata = PHASE_METADATA[id];
    const status: PhaseStatus = id === "preflight" ? (blocked ? "blocked" : "complete") : "pending";
    return {
      id,
      title: metadata.title,
      summary: metadata.summary,
      status,
      mutating: metadata.mutating,
      operatorRequired: metadata.mutating,
      steps: steps[id],
      resources: resources.filter((resource) => resource.phase === id),
      plannedChecks: plannedChecks[id],
    };
  });

  return {
    schemaVersion: 1,
    installationId: input.installationId,
    provider: input.provider,
    region: input.region,
    accountId: input.accountId,
    environment: input.environment,
    targetRepository: input.targetRepository,
    createdAt: input.createdAt ?? new Date().toISOString(),
    phases,
    resources,
    costAndRisk: buildCostAndRisk(input),
    operatorCommand: buildOperatorCommand(input),
  };
}

/**
 * The cost and risk disclosure.
 *
 * Two rules shape it:
 *
 *   1. It never promises a cap the platform does not enforce. The AWS
 *      agent instance has no run-length limit today (issue #200 is
 *      open), so the disclosure says so rather than implying a bound
 *      that does not exist.
 *   2. It names the things that cost money, so the operator is not
 *      surprised by an invoice.
 */
function buildCostAndRisk(input: PlanInput): string[] {
  const disclosure = [
    "This plan creates billable AWS resources: a Lambda function, an HTTP API, three IAM roles, a security group and S3 buckets.",
    "The agent runs on an EC2 spot instance. The plan does not create it, but the installation does, and it keeps running until it is stopped.",
    "Blitzlog enforces no run-length or spend cap on AWS: the agent instance can run until someone stops it, and nothing in this plan bounds the cost. (Issue #200 is open.)",
    "The installation needs permission to create IAM roles, S3 buckets, Lambda functions, API Gateways and EC2 images in this account.",
    "Secrets are written to the cloud secret store as encrypted parameters. They never pass through a Terraform variable, the Terraform state, a process argument or a log line.",
    "This plan creates nothing. It is a description of what the install would do, and the operator runs the install themselves.",
  ];
  if (input.targetRepository) {
    disclosure.push(
      `The installation will give the agent access to ${input.targetRepository}.`,
    );
  }
  return disclosure;
}

/**
 * The command the operator runs to perform the installation.
 *
 * The plan ends here. The mutating flow is operator-run by design: it
 * creates billable resources and writes credentials, so it is never
 * started by an agent.
 */
function buildOperatorCommand(input: PlanInput): string {
  return [
    "npx @blitzlog/cli install",
    "--continue",
    `--installation ${input.installationId}`,
    `--provider ${input.provider}`,
    `--region ${input.region}`,
    `--environment ${input.environment}`,
  ].join(" ");
}
