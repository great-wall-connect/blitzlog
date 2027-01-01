/**
 * The public surface of `@blitzlog/cli`.
 *
 * The package is usable as a library as well as a binary: the install
 * skill (issue #245) and the release tooling (issue #241) both need to
 * read the protocol document and verify a manifest without shelling
 * out to the binary.
 */

export { main, type Streams } from "./cli/main.ts";
export { parseArgs, helpText, type ParsedArgs, type CommandName } from "./cli/args.ts";
export { CliError, EXIT_BLOCKED, EXIT_OK, EXIT_USAGE } from "./cli/errors.ts";

export {
  buildEnvelope,
  summariseChecks,
  summarisePhases,
  toRecordView,
  type EnvelopeInput,
} from "./protocol/envelope.ts";
export { buildErrorDocument, type ErrorDocument } from "./protocol/error.ts";
export { renderHuman } from "./protocol/human.ts";
export {
  findSecrets,
  isSecretKey,
  redactDeep,
  redactString,
  REDACTED,
  type SecretFinding,
} from "./protocol/redact.ts";
export {
  ACTION_TYPES,
  CHECK_STATUSES,
  COMMAND_NAMES,
  INSTALLATION_STATES,
  PROTOCOL_SCHEMA_VERSION,
  type ActionType,
  type BlitzlogEnvelope,
  type CheckResult,
  type CheckStatus,
  type CommandName as ProtocolCommandName,
  type EnvelopeSummary,
  type Finding,
  type InstallationState,
  type InstallPlan,
  type NextAction,
  type PlannedPhase,
  type PlannedResource,
} from "./protocol/types.ts";

export {
  PHASE_IDS,
  PHASE_METADATA,
  PHASE_SCHEMA_VERSION,
  PHASE_STATUSES,
  PHASE_TRANSITIONS,
  canTransition,
  isPhaseId,
  isPhaseStatus,
  type PhaseId,
  type PhaseStatus,
} from "./phases.ts";

export {
  createInstallationRecord,
  defaultRecordDirectory,
  FileRecordStore,
  installationIdFor,
  parseRecord,
  RECORD_SCHEMA_VERSION,
  type InstallationRecord,
  type RecordStore,
} from "./record.ts";

export {
  classifyProviderError,
  ProviderError,
  type BucketSummary,
  type CallerIdentity,
  type ImageProvider,
  type ImageSummary,
  type InstallProvider,
  type NetworkProvider,
  type ObjectStoreProvider,
  type ParameterSummary,
  type SecretStoreProvider,
  type SubnetSummary,
  type VpcSummary,
} from "./providers/contracts.ts";
export {
  createProvider,
  isProviderName,
  SUPPORTED_PROVIDERS,
  type ProviderName,
  type ProviderSelection,
} from "./providers/index.ts";
export { AwsProvider } from "./providers/aws/provider.ts";
export {
  createSdkPorts,
  READ_ONLY_AWS_OPERATIONS,
  type ApiGatewaySender,
  type AwsOperation,
  type AwsPorts,
  type AwsSenders,
  type Ec2Sender,
  type IamSender,
  type LambdaSender,
  type S3Sender,
  type SsmSender,
  type StsSender,
} from "./providers/aws/ports.ts";

export {
  compareVersions,
  MINIMUM_TERRAFORM_VERSION,
  parseTerraformVersion,
  runPreflight,
  type PreflightOptions,
  type PreflightResult,
} from "./preflight/checks.ts";
export { buildInstallPlan, type PlanInput } from "./plan/build.ts";

export {
  COMMAND_NOT_FOUND,
  ExecCommandRunner,
  type CommandOptions,
  type CommandResult,
  type CommandRunner,
} from "./runners/command.ts";

export {
  awsInstallationMarkerParameters,
  awsResourceNames,
  DEFAULT_AGENT_LOGS_BUCKET,
  DEFAULT_REGION,
  DEFAULT_STATE_BUCKET,
  DEFAULT_STT_MODELS_BUCKET,
  ENVIRONMENTS,
  isEnvironment,
  type AwsResourceNames,
  type Environment,
} from "./naming.ts";
export {
  isResourceKind,
  RESOURCE_KINDS,
  RESOURCE_STATES,
  type ResourceKind,
  type ResourceReference,
  type ResourceState,
} from "./resources.ts";

export { CLI_NAME, CLI_VERSION } from "./version.ts";
