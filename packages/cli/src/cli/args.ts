/**
 * Argument parsing.
 *
 * Node's own `parseArgs` does the work — the CLI has no runtime
 * dependencies beyond the AWS SDK, and a hand-rolled parser is a
 * source of bugs for no benefit.
 */

import { parseArgs as parseNodeArgs } from "node:util";

import {
  DEFAULT_AGENT_LOGS_BUCKET,
  DEFAULT_REGION,
  DEFAULT_STATE_BUCKET,
  DEFAULT_STT_MODELS_BUCKET,
  ENVIRONMENTS,
  isEnvironment,
} from "../naming.ts";
import { isProviderName, SUPPORTED_PROVIDERS, type ProviderName } from "../providers/index.ts";
import { CliError } from "./errors.ts";

export type CommandName = "doctor" | "install" | "status";

export interface ParsedArgs {
  readonly command: CommandName | "help" | "version";
  /** Write the protocol document to stdout instead of the readable text. */
  readonly json: boolean;
  /** `--plan`: produce the plan instead of performing the install. */
  readonly plan: boolean;
  /** `--continue`: resume an installation. The mutating flow. */
  readonly continue: boolean;
  /** Whether the install record is kept. Off with `--no-record`. */
  readonly record: boolean;
  /** The installation to report on. */
  readonly installation: string | undefined;
  readonly provider: ProviderName;
  readonly region: string;
  readonly profile: string | undefined;
  readonly environment: string;
  readonly targetRepository: string | null;
  readonly stateBucket: string;
  readonly agentLogsBucket: string;
  readonly sttModelsBucket: string;
  readonly vpcId: string | undefined;
  readonly subnetId: string | undefined;
}

const OPTIONS = {
  json: { type: "boolean", default: false },
  plan: { type: "boolean", default: false },
  continue: { type: "boolean", default: false },
  "no-record": { type: "boolean", default: false },
  installation: { type: "string" },
  provider: { type: "string" },
  region: { type: "string" },
  profile: { type: "string" },
  environment: { type: "string" },
  repo: { type: "string" },
  "state-bucket": { type: "string" },
  "agent-logs-bucket": { type: "string" },
  "stt-models-bucket": { type: "string" },
  "vpc-id": { type: "string" },
  "subnet-id": { type: "string" },
  help: { type: "boolean", default: false },
  version: { type: "boolean", default: false },
} as const;

/**
 * Parse the command line with Node's parser, turning a usage error
 * into a `CliError`.
 *
 * The return type is inferred from the options object, so the value
 * types stay precise: a string option is a string, a boolean option is
 * a boolean.
 */
function parseOrThrow(argv: readonly string[]) {
  try {
    return parseNodeArgs({
      args: [...argv],
      options: OPTIONS,
      allowPositionals: true,
      strict: true,
    });
  } catch (error) {
    throw new CliError(error instanceof Error ? error.message : String(error), {
      remediation: "Run `blitzlog --help` to see the available commands and options.",
    });
  }
}

/**
 * Whether the caller asked for JSON output.
 *
 * Checked before the arguments are parsed, so that a usage error still
 * produces a JSON document on stdout. The README promises that stdout
 * is JSON in `--json` mode; a bad option must not break that promise.
 */
export function wantsJson(argv: readonly string[]): boolean {
  return argv.includes("--json");
}

/** Parse the command line. Throws a `CliError` on bad input. */
export function parseArgs(argv: readonly string[]): ParsedArgs {
  const parsed = parseOrThrow(argv);

  const values = parsed.values;
  const positionals = parsed.positionals;

  const defaults = (): ParsedArgs => ({
    command: "help",
    json: values.json,
    plan: values.plan,
    continue: values.continue,
    record: !values["no-record"],
    installation: values.installation,
    provider: "aws",
    region: values.region ?? DEFAULT_REGION,
    profile: values.profile,
    environment: values.environment ?? "dev",
    targetRepository: values.repo ?? null,
    stateBucket: values["state-bucket"] ?? DEFAULT_STATE_BUCKET,
    agentLogsBucket: values["agent-logs-bucket"] ?? DEFAULT_AGENT_LOGS_BUCKET,
    sttModelsBucket: values["stt-models-bucket"] ?? DEFAULT_STT_MODELS_BUCKET,
    vpcId: values["vpc-id"],
    subnetId: values["subnet-id"],
  });

  if (values.version) {
    return { ...defaults(), command: "version" };
  }

  const command = positionals[0];
  if (values.help || command === undefined || command === "help") {
    return { ...defaults(), command: "help" };
  }
  if (command === "version") {
    return { ...defaults(), command: "version" };
  }
  if (positionals.length > 1) {
    throw new CliError(`unexpected argument: ${positionals[1]}`, {
      remediation: "Run `blitzlog --help` to see the available commands and options.",
    });
  }
  if (command !== "doctor" && command !== "install" && command !== "status") {
    throw new CliError(`unknown command: ${command}`, {
      remediation: "Run `blitzlog --help` to see the available commands and options.",
    });
  }

  const provider = values.provider ?? "aws";
  if (!isProviderName(provider)) {
    throw new CliError(
      `unknown provider: ${provider} (supported: ${SUPPORTED_PROVIDERS.join(", ")})`,
    );
  }

  const environment = values.environment ?? "dev";
  if (!isEnvironment(environment)) {
    throw new CliError(
      `unknown environment: ${environment} (supported: ${ENVIRONMENTS.join(", ")})`,
    );
  }

  const targetRepository = values.repo ?? null;
  if (targetRepository !== null && !/^[^/\s]+\/[^/\s]+$/.test(targetRepository)) {
    throw new CliError(`invalid repository: ${targetRepository}`, {
      remediation: "Use the `owner/name` form, for example `--repo great-wall-connect/blitzlog`.",
    });
  }

  return {
    ...defaults(),
    command,
    provider,
    region: values.region ?? DEFAULT_REGION,
    environment,
    targetRepository,
    stateBucket: values["state-bucket"] ?? DEFAULT_STATE_BUCKET,
    agentLogsBucket: values["agent-logs-bucket"] ?? DEFAULT_AGENT_LOGS_BUCKET,
    sttModelsBucket: values["stt-models-bucket"] ?? DEFAULT_STT_MODELS_BUCKET,
    vpcId: values["vpc-id"],
    subnetId: values["subnet-id"],
  };
}

/** The help text. */
export function helpText(): string {
  return `blitzlog — the Blitzlog installer

Usage:
  blitzlog doctor [options]        Inspect the machine, the account and the region.
  blitzlog install --plan [options] Produce the install plan. Creates nothing in the cloud.
  blitzlog status [options]        Report a recorded installation.

Options:
  --json                   Write the protocol document to stdout. Diagnostics go to stderr.
  --plan                   Produce the plan instead of performing the install.
  --continue               Continue an installation. The mutating flow.
  --no-record              Do not keep the install record the plan produced.
  --installation <id>      The installation to report on.
  --provider <name>        The cloud provider (aws).
  --region <name>          The region (default ${DEFAULT_REGION}).
  --profile <name>         An AWS shared-config profile.
  --environment <name>     The environment (${ENVIRONMENTS.join(", ")}).
  --repo <owner/name>      The repository the agent serves.
  --state-bucket <name>    The Terraform state bucket (default ${DEFAULT_STATE_BUCKET}).
  --agent-logs-bucket <name>  The shared agent-logs bucket (default ${DEFAULT_AGENT_LOGS_BUCKET}).
  --stt-models-bucket <name>  The shared speech-to-text models bucket (default ${DEFAULT_STT_MODELS_BUCKET}).
  --vpc-id <id>            The VPC to use.
  --subnet-id <id>         The subnet to use.
  --version                Print the version.
  --help                   Print this text.

Exit codes:
  0  The command ran and found no blocker.
  1  The command ran and found a blocker. The output is still valid.
  2  The command could not run.
`;
}
