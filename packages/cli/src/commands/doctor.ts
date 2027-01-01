/**
 * `blitzlog doctor`.
 *
 * Inspects the machine, the AWS account and the region and reports
 * what would stop an install. It changes nothing: it writes no file,
 * calls no mutating API and runs no mutating command.
 */

import { buildEnvelope } from "../protocol/envelope.ts";
import type { BlitzlogEnvelope } from "../protocol/types.ts";
import { runPreflight } from "../preflight/checks.ts";
import { installationIdFor } from "../record.ts";
import type { CommandContext } from "./context.ts";

export async function runDoctor(context: CommandContext): Promise<BlitzlogEnvelope> {
  const { provider, runner, options } = context;

  const preflight = await runPreflight({
    provider,
    runner,
    options: {
      region: options.region,
      environment: options.environment,
      targetRepository: options.targetRepository,
      stateBucket: options.stateBucket,
      vpcId: options.vpcId,
      subnetId: options.subnetId,
    },
  });

  const installationId = installationIdFor({
    provider: options.provider,
    region: options.region,
    accountId: preflight.identity?.accountId ?? "",
    environment: options.environment,
    targetRepository: options.targetRepository,
  });

  return buildEnvelope({
    command: "doctor",
    installationId,
    state: preflight.blockers.length > 0 ? "blocked" : "ready",
    provider: options.provider,
    region: options.region,
    accountId: preflight.identity?.accountId ?? null,
    environment: options.environment,
    targetRepository: options.targetRepository,
    checks: preflight.checks,
    blockers: preflight.blockers,
    warnings: preflight.warnings,
    actions: preflight.actions,
  });
}
