/**
 * `blitzlog doctor`.
 *
 * Inspects the machine, the AWS account and the region and reports
 * what would stop an install. It changes nothing: it writes no file,
 * calls no mutating API and runs no mutating command.
 */

import { buildEnvelope } from "../protocol/envelope.ts";
import type { BlitzlogEnvelope } from "../protocol/types.ts";
import type { CommandContext } from "./context.ts";
import { installationIdForContext, preflightFor } from "./shared.ts";

export async function runDoctor(context: CommandContext): Promise<BlitzlogEnvelope> {
  const { createProvider, options } = context;
  const provider = createProvider({
    provider: options.provider,
    region: options.region,
    profile: options.profile,
  });

  try {
    const preflight = await preflightFor(context, provider);

    return buildEnvelope({
      command: "doctor",
      installationId: installationIdForContext(context, preflight.identity),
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
  } finally {
    await provider.close?.();
  }
}
