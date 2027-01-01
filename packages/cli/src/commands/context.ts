/**
 * The shared command context.
 *
 * Every command needs the same four things: a provider to inspect the
 * cloud with, a runner for local tools, a place to keep the install
 * record and the options the operator chose. Passing them together
 * keeps the commands testable — a test supplies fakes for all four.
 */

import type { ProviderName } from "../providers/index.ts";
import type { InstallProvider } from "../providers/contracts.ts";
import type { CommandRunner } from "../runners/command.ts";
import type { RecordStore } from "../record.ts";

export interface GlobalOptions {
  readonly provider: ProviderName;
  readonly region: string;
  /** An AWS shared-config profile. Empty means the ambient credentials. */
  readonly profile: string | undefined;
  readonly environment: string;
  readonly targetRepository: string | null;
  /** The Terraform state bucket the installation would use. */
  readonly stateBucket: string;
  /** A VPC the operator picked. */
  readonly vpcId: string | undefined;
  /** A subnet the operator picked. */
  readonly subnetId: string | undefined;
  /**
   * Whether `install --plan` may write the install record.
   *
   * Off by default. The plan is read-only unless the operator asks for
   * the record to be kept, and even then the record holds no secret.
   */
  readonly record: boolean;
}

export interface CommandContext {
  readonly provider: InstallProvider;
  readonly runner: CommandRunner;
  readonly store: RecordStore;
  readonly options: GlobalOptions;
}
