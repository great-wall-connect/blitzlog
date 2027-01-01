/**
 * The provider registry.
 *
 * The engine is written against the provider contracts, not against
 * AWS. This module is the only place that knows which concrete
 * implementation backs a provider name, so adding an Alicloud adapter
 * (issue #247) means adding a branch here and nothing else.
 */

import type { InstallProvider } from "./contracts.ts";
import { AwsProvider } from "./aws/provider.ts";
import { createSdkPorts } from "./aws/ports.ts";

/** The providers this CLI can talk to. */
export const SUPPORTED_PROVIDERS = ["aws"] as const;

export type ProviderName = (typeof SUPPORTED_PROVIDERS)[number];

export function isProviderName(value: string): value is ProviderName {
  return (SUPPORTED_PROVIDERS as readonly string[]).includes(value);
}

export interface ProviderSelection {
  readonly provider: ProviderName;
  readonly region: string;
  /** An AWS shared-config profile. Empty means the ambient credentials. */
  readonly profile?: string | undefined;
}

/**
 * Build the provider the CLI will use.
 *
 * The AWS SDK clients are created here, but they do not connect until
 * a call is made, so constructing a provider is free and safe.
 */
export function createProvider(selection: ProviderSelection): InstallProvider {
  switch (selection.provider) {
    case "aws":
      return new AwsProvider({
        ports: createSdkPorts({ region: selection.region, profile: selection.profile }),
        region: selection.region,
      });
    default: {
      const exhaustive: never = selection.provider;
      throw new Error(`unsupported provider: ${String(exhaustive)}`);
    }
  }
}
