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
 *   infra/aws/modules/core/storage.tf      blitzlog-<env>-stt-models
 *   infra/aws/modules/core/locals.tf       /blitzlog/<env>  (SSM root)
 *
 * If a name changes in Terraform, it changes here too.
 */

/** The environments Blitzlog deploys to. */
export const ENVIRONMENTS = ["dev", "prod"] as const;

export type Environment = (typeof ENVIRONMENTS)[number];

export function isEnvironment(value: string): value is Environment {
  return (ENVIRONMENTS as readonly string[]).includes(value);
}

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
  /** The shared bucket holding the speech-to-text models. */
  readonly sttModelsBucket: string;
  /** The SSM parameter root for this environment. */
  readonly ssmRoot: string;
  /** The S3 key the environment's Terraform state lives under. */
  readonly stateKey: string;
}

export function awsResourceNames(environment: string): AwsResourceNames {
  return {
    environment,
    lambdaFunction: `blitzlog-${environment}-handler`,
    apiGateway: `blitzlog-${environment}-webhook-api`,
    lambdaRole: `blitzlog-${environment}-lambda-role`,
    ec2AgentRole: `blitzlog-${environment}-ec2-agent-role`,
    ec2AgentProfile: `blitzlog-${environment}-ec2-agent-profile`,
    schedulerRole: `blitzlog-${environment}-scheduler-role`,
    agentSecurityGroup: `blitzlog-${environment}-agent-sg`,
    sttModelsBucket: `blitzlog-${environment}-stt-models`,
    ssmRoot: `/blitzlog/${environment}`,
    stateKey: `blitzlog/${environment}.tfstate`,
  };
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
