/**
 * The CLI entry point.
 *
 * The rules this file enforces:
 *
 *   1. In `--json` mode, stdout carries ONE JSON document and nothing
 *      else. Every diagnostic goes to stderr. That holds even when
 *      the command could not run at all: a consumer that parses stdout
 *      must never be handed an empty string it has to guess about.
 *   2. `doctor`, `install --plan` and `status` never mutate anything
 *      in the cloud. The commands themselves only read; this file is
 *      what wires them to a provider, and the provider only reads.
 *   3. Nothing that leaves the process is unredacted. The error
 *      document and the stderr message go through the same redaction
 *      as the protocol document.
 */

import { runDoctor } from "../commands/doctor.ts";
import { runInstallPlan } from "../commands/install.ts";
import { runStatus } from "../commands/status.ts";
import type { CommandContext, ProviderSelection } from "../commands/context.ts";
import { buildErrorDocument } from "../protocol/error.ts";
import { renderHuman } from "../protocol/human.ts";
import { redactDeep, redactString } from "../protocol/redact.ts";
import type { BlitzlogEnvelope } from "../protocol/types.ts";
import { createProvider } from "../providers/index.ts";
import type { InstallProvider } from "../providers/contracts.ts";
import { FileRecordStore } from "../record.ts";
import { ExecCommandRunner } from "../runners/command.ts";
import { CLI_NAME, CLI_VERSION } from "../version.ts";
import { helpText, parseArgs, wantsJson, type ParsedArgs } from "./args.ts";
import { CliError, EXIT_BLOCKED, EXIT_OK, EXIT_USAGE } from "./errors.ts";

export interface Streams {
  readonly stdout: (text: string) => void;
  readonly stderr: (text: string) => void;
}

export interface MainOptions {
  /**
   * Build the command context.
   *
   * The default wires the real AWS provider, the real command runner
   * and the real record store. A test substitutes fakes, which is how
   * the whole CLI can be exercised without an AWS account.
   */
  readonly createContext?: (args: ParsedArgs) => CommandContext;
}

const DEFAULT_STREAMS: Streams = {
  stdout: (text) => process.stdout.write(text),
  stderr: (text) => process.stderr.write(text),
};

/**
 * Run the CLI.
 *
 * Returns the exit code rather than calling `process.exit`, so a test
 * can drive the whole CLI in-process.
 */
export async function main(
  argv: readonly string[],
  streams: Streams = DEFAULT_STREAMS,
  options: MainOptions = {},
): Promise<number> {
  // Whether the caller asked for JSON is known before the arguments
  // are parsed, so a usage error still produces a JSON document.
  const json = wantsJson(argv);

  let args: ParsedArgs;
  try {
    args = parseArgs(argv);
  } catch (error) {
    return reportFailure(error, json, streams);
  }

  if (args.command === "help") {
    streams.stdout(helpText());
    return EXIT_OK;
  }
  if (args.command === "version") {
    streams.stdout(
      `${CLI_NAME}/${CLI_VERSION} node/${process.versions.node} ${process.platform}-${process.arch}\n`,
    );
    return EXIT_OK;
  }

  if (args.command === "install" && !args.plan) {
    // `--continue` is the mutating flow. It is recognised so that the
    // command the plan hands the operator fails with THIS message
    // rather than "unknown option", but the flow itself is a later
    // issue (#242).
    return reportFailure(
      new CliError(
        args.continue
          ? "`blitzlog install --continue` performs the installation, and the mutating flow is not part of this release."
          : "`blitzlog install` performs the installation, and the mutating flow is not part of this release.",
        {
          remediation:
            "Run `blitzlog install --plan` to produce the plan. The plan ends with the command you run yourself.",
        },
      ),
      args.json,
      streams,
    );
  }

  const context = (options.createContext ?? createContext)(args);
  try {
    const envelope = await dispatch(args, context);
    if (args.json) {
      streams.stdout(`${JSON.stringify(envelope, null, 2)}\n`);
    } else {
      streams.stdout(renderHuman(envelope));
    }
    return envelope.blockers.length > 0 ? EXIT_BLOCKED : EXIT_OK;
  } catch (error) {
    return reportFailure(error, args.json, streams);
  }
}

async function dispatch(args: ParsedArgs, context: CommandContext): Promise<BlitzlogEnvelope> {
  switch (args.command) {
    case "doctor":
      return runDoctor(context);
    case "install":
      return runInstallPlan(context);
    case "status":
      return runStatus(context, args.installation);
    default:
      throw new CliError(`unknown command: ${String(args.command)}`);
  }
}

function createContext(args: ParsedArgs): CommandContext {
  return {
    createProvider: (selection: ProviderSelection): InstallProvider =>
      createProvider({
        provider: selection.provider,
        region: selection.region,
        profile: selection.profile,
      }),
    runner: new ExecCommandRunner(),
    store: new FileRecordStore(),
    options: {
      provider: args.provider,
      region: args.region,
      profile: args.profile,
      environment: args.environment,
      targetRepository: args.targetRepository,
      stateBucket: args.stateBucket,
      agentLogsBucket: args.agentLogsBucket,
      sttModelsBucket: args.sttModelsBucket,
      vpcId: args.vpcId,
      subnetId: args.subnetId,
      record: args.record,
    },
  };
}

function reportFailure(error: unknown, json: boolean, streams: Streams): number {
  const cliError =
    error instanceof CliError
      ? error
      : new CliError(error instanceof Error ? error.message : String(error));

  // Nothing leaves the process unredacted: a credential can reach an
  // error message (an SDK error carries the request, and a request can
  // carry a key), so the message is redacted before it is printed.
  const message = redactString(cliError.message);
  const remediation = cliError.remediation ? redactString(cliError.remediation) : undefined;

  if (json) {
    streams.stdout(
      `${JSON.stringify(
        redactDeep(buildErrorDocument("cli-error", message, remediation)),
        null,
        2,
      )}\n`,
    );
  }
  streams.stderr(`error: ${message}\n`);
  if (remediation) {
    streams.stderr(`${remediation}\n`);
  }
  return cliError.exitCode === EXIT_USAGE ? EXIT_USAGE : cliError.exitCode;
}
