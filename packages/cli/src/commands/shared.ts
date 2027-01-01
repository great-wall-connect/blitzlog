/**
 * The shared command helpers.
 *
 * `doctor` and `install --plan` inspect the same environment, so they
 * run the same preflight over the same options. Keeping that in one
 * place means the two commands cannot drift apart in what they look
 * at — a check that only `doctor` runs is a check the plan does not
 * account for.
 */

import { runPreflight, type PreflightResult } from "../preflight/checks.ts";
import { installationIdFor } from "../record.ts";
import { preflightOptionsFrom, type CommandContext } from "./context.ts";
import type { CallerIdentity, InstallProvider } from "../providers/contracts.ts";

/** Run the preflight for a provider. */
export async function preflightFor(
  context: CommandContext,
  provider: InstallProvider,
): Promise<PreflightResult> {
  return runPreflight({
    provider,
    runner: context.runner,
    options: preflightOptionsFrom(context.options),
  });
}

/**
 * The id of the installation the command describes.
 *
 * Derived from the provider, the region, the account, the environment
 * and the repository, so running the plan twice for the same
 * installation produces the same id and `status` can find the record.
 */
export function installationIdForContext(
  context: CommandContext,
  identity: CallerIdentity | null,
): string {
  return installationIdFor({
    provider: context.options.provider,
    region: context.options.region,
    accountId: identity?.accountId ?? "",
    environment: context.options.environment,
    targetRepository: context.options.targetRepository,
  });
}
