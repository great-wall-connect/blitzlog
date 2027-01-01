/**
 * The shared command context.
 *
 * Every command needs the same things: a way to build a provider, a
 * runner for local tools, a place to keep the install record and the
 * options the operator chose. Passing them together keeps the commands
 * testable — a test substitutes fakes for all of them.
 *
 * The context builds a PROVIDER rather than holding one, because a
 * command may need a provider for a region other than the CLI's
 * default. `status` reads a record that was written for one region
 * and must check the cloud in THAT region.
 */

import type { PreflightOptions } from "../preflight/checks.ts";
import type { InstallProvider } from "../providers/contracts.ts";
import type { ProviderName } from "../providers/index.ts";
import type { CommandRunner } from "../runners/command.ts";
import type { RecordStore } from "../record.ts";

export interface ProviderSelection {
  readonly provider: ProviderName;
  readonly region: string;
  /** An AWS shared-config profile. Empty means the ambient credentials. */
  readonly profile?: string | undefined;
}

export interface GlobalOptions {
  readonly provider: ProviderName;
  readonly region: string;
  /** An AWS shared-config profile. Empty means the ambient credentials. */
  readonly profile: string | undefined;
  readonly environment: string;
  readonly targetRepository: string | null;
  /** The Terraform state bucket the installation would use. */
  readonly stateBucket: string;
  /** The shared bucket that holds the agent logs. */
  readonly agentLogsBucket: string;
  /** The shared bucket that holds the speech-to-text models. */
  readonly sttModelsBucket: string;
  /** A VPC the operator picked. */
  readonly vpcId: string | undefined;
  /** A subnet the operator picked. */
  readonly subnetId: string | undefined;
  /**
   * Whether `install --plan` keeps the install record.
   *
   * On by default: the record is how the operator's choices survive
   * into the install (#242). It is a local, non-secret file.
   */
  readonly record: boolean;
}

export interface CommandContext {
  /** Build a provider for a region. */
  readonly createProvider: (selection: ProviderSelection) => InstallProvider;
  readonly runner: CommandRunner;
  readonly store: RecordStore;
  readonly options: GlobalOptions;
}

/**
 * The preflight options implied by the command options.
 *
 * One place, so that `doctor` and `install --plan` cannot drift apart
 * in what they inspect.
 */
export function preflightOptionsFrom(options: GlobalOptions): PreflightOptions {
  return {
    region: options.region,
    environment: options.environment,
    targetRepository: options.targetRepository,
    stateBucket: options.stateBucket,
    agentLogsBucket: options.agentLogsBucket,
    sttModelsBucket: options.sttModelsBucket,
    vpcId: options.vpcId,
    subnetId: options.subnetId,
  };
}
