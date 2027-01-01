/**
 * The AWS resource names an installation uses.
 *
 * These mirror the names the Terraform stacks create. The CLI needs
 * them BEFORE any Terraform runs, because the preflight has to detect
 * collisions with resources that already exist — and a collision is
 * only detectable if the CLI knows the name it is about to ask for.
 *
 * The source of truth is the Terraform:
 *
 *   infra/aws/modules/core/lambda.tf      blitzlog-<env>-handler
 *   infra/aws/modules/core/apigateway.tf   blitzlog-<env>-webhook-api
 *   infra/aws/modules/core/iam.tf          blitzlog-<env>-*-role
 *   infra/aws/modules/core/ec2.tf          blitzlog-<env>-agent-sg
 *   infra/aws/modules/core/locals.tf       /blitzlog/<env>  (SSM root)
 *   infra/aws/bootstrap/secrets.tf         the shared bucket names
 *
 * If a name changes in Terraform, it changes here too.
 */

/** The environments Blitzlog deploys to. */
export const ENVIRONMENTS = ["dev", "prod"] as const;

export type Environment = (typeof ENVIRONMENTS)[number];

export function isEnvironment(value: string): value is Environment {
  return (ENVIRONMENTS as readonly string[]).includes(value);
}

/**
 * The buckets the bootstrap stack owns and every environment shares.
 *
 * They are configurable — the bootstrap stack's variables take them —
 * so the CLI takes them as options rather than deriving them. The
 * defaults are the names the repository's `terraform.tfvars.example`
 * files use.
 */
export const DEFAULT_AGENT_LOGS_BUCKET = "gwc-blitzlog-agent-logs";
export const DEFAULT_STT_MODELS_BUCKET = "gwc-blitzlog-stt-models";

/** The names of every resource an AWS installation of `env` uses. */
export interface AwsResourceNames {
  readonly environment: string;
  /** The Lambda that receives the GitHub webhook. */
  readonly lambdaFunction: string;
  /** The HTTP API in front of the Lambda. */
  readonly apiGateway: string;
  /** The role the Lambda assumes. */
  readonly lambdaRole: string;
  /** The role the agent instance assumes. */
  readonly ec2AgentRole: string;
  /** The instance profile that carries the agent role. */
  readonly ec2AgentProfile: string;
  /** The role the scheduler assumes. */
  readonly schedulerRole: string;
  /** The security group on the agent instance. */
  readonly agentSecurityGroup: string;
  /** The dead-letter queue in front of the Lambda. */
  readonly lambdaDlq: string;
  /** The SNS topic the CloudWatch alarm publishes to. */
  readonly alertsTopic: string;
  /** The CloudWatch alarm on the Lambda's error count. */
  readonly lambdaErrorsAlarm: string;
  /** The CloudWatch log group the Lambda writes to. */
  readonly lambdaLogGroup: string;
  /** The shared bucket holding the agent logs and session archives. */
  readonly agentLogsBucket: string;
  /** The shared bucket holding the speech-to-text model files. */
  readonly sttModelsBucket: string;
  /** The SSM parameter root for this environment. */
  readonly ssmRoot: string;
  /** The S3 key the environment's Terraform state lives under. */
  readonly stateKey: string;
  /** The parameters the core stack writes. */
  readonly ssmParameters: readonly string[];
}

export function awsResourceNames(
  environment: string,
  buckets: { agentLogsBucket: string; sttModelsBucket: string },
): AwsResourceNames {
  const root = `/blitzlog/${environment}`;
  return {
    environment,
    lambdaFunction: `blitzlog-${environment}-handler`,
    apiGateway: `blitzlog-${environment}-webhook-api`,
    lambdaRole: `blitzlog-${environment}-lambda-role`,
    ec2AgentRole: `blitzlog-${environment}-ec2-agent-role`,
    ec2AgentProfile: `blitzlog-${environment}-ec2-agent-profile`,
    schedulerRole: `blitzlog-${environment}-scheduler-role`,
    agentSecurityGroup: `blitzlog-${environment}-agent-sg`,
    lambdaDlq: `blitzlog-${environment}-lambda-dlq`,
    alertsTopic: `blitzlog-${environment}-alerts`,
    lambdaErrorsAlarm: `blitzlog-${environment}-lambda-errors`,
    lambdaLogGroup: `/aws/lambda/blitzlog-${environment}-handler`,
    agentLogsBucket: buckets.agentLogsBucket,
    sttModelsBucket: buckets.sttModelsBucket,
    ssmRoot: root,
    stateKey: `blitzlog/${environment}.tfstate`,
    ssmParameters: [
      `${root}/github-app/id`,
      `${root}/github-app/private-key`,
      `${root}/github-app/installation-id`,
      `${root}/github-webhook/secret`,
      `${root}/opencode/api-key`,
      `${root}/stt/api-url`,
      `${root}/stt/api-key`,
      `${root}/stt/model`,
      `${root}/stt/language`,
      `${root}/stt/models-bucket`,
    ],
  };
}

/**
 * The parameters whose presence means an installation has already run
 * in this environment.
 *
 * There are two conventions in the tree and both are matched:
 *
 *   - the bootstrap stack writes flat leaf names —
 *     `infra/aws/bootstrap/secrets.tf` writes `/blitzlog/<env>/github-app-id`;
 *   - the core module reads nested ones —
 *     `infra/aws/modules/core/locals.tf` reads `/blitzlog/<env>/github-app/id`.
 *
 * A parameter from EITHER convention means the environment is already
 * configured, so the preflight must not miss it.
 */
export function awsInstallationMarkerParameters(environment: string): Set<string> {
  const root = `/blitzlog/${environment}`;
  return new Set([
    // The bootstrap stack's leaf names.
    `${root}/github-app-id`,
    `${root}/github-app-installation-id`,
    `${root}/github-webhook-secret`,
    `${root}/opencode-api-key`,
    // The core module's runtime names.
    `${root}/github-app/id`,
    `${root}/github-app/installation-id`,
    `${root}/github-webhook/secret`,
    `${root}/opencode/api-key`,
  ]);
}

/**
 * The default name of the Terraform state bucket.
 *
 * The backend config example in `infra/aws/bootstrap/bootstrap-backend.hcl.example`
 * pins this name, and the state key layout was fixed by issue #191 to
 * `blitzlog/<env>.tfstate`.
 */
export const DEFAULT_STATE_BUCKET = "gwc-infra-tf-state";

/** The region the stacks default to. */
export const DEFAULT_REGION = "ap-east-1";
