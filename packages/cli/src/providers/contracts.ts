/**
 * The provider contracts.
 *
 * These interfaces are what the CLI engine is written against. They
 * describe the five things an installation needs from a cloud, and
 * nothing else:
 *
 *   identity      who am I and where am I?
 *   network       what can I run a machine in?
 *   secret store  what does this account already have configured?
 *   image         which machine image will the agent run?
 *   resources     what Blitzlog resources already exist here?
 *
 * The engine never learns a provider's API. That is what lets an
 * Alicloud adapter be added later without touching the engine, the plan
 * builder or the skill (issue #247).
 *
 * EVERY METHOD HERE IS READ-ONLY. There is no `create`, `put` or
 * `delete` in this file, and there never will be: the mutating flow
 * lives in the operator-run installer (issue #242), which uses a
 * different set of contracts. A read-only CLI that cannot even express
 * a mutation cannot be trusted to stay read-only.
 */

import type { ResourceKind, ResourceReference } from "../resources.ts";

/** Who the CLI is acting as. */
export interface CallerIdentity {
  /** The 12-digit AWS account id. */
  readonly accountId: string;
  /** The ARN of the calling principal. */
  readonly arn: string;
  /** The provider-native id of the calling principal. */
  readonly userId: string;
}

export interface IdentityProvider {
  /** Describe the calling principal. Throws when there are no credentials. */
  getCallerIdentity(): Promise<CallerIdentity>;
  /** The region this provider is pointed at. */
  getRegion(): string;
  /**
   * Whether the provider recognises the region name.
   *
   * The preflight uses it to turn "you typed the wrong region" into a
   * blocker with a fix, rather than letting the mistake surface later
   * as an obscure network error.
   */
  isKnownRegion(region: string): Promise<boolean>;
}

export interface VpcSummary {
  readonly vpcId: string;
  readonly name: string | null;
  /** True for the account's default VPC. */
  readonly isDefault: boolean;
  readonly cidrBlock: string | null;
}

export interface SubnetSummary {
  readonly subnetId: string;
  readonly vpcId: string;
  readonly availabilityZone: string;
  readonly cidrBlock: string;
  /**
   * True when the subnet's route table sends traffic to an internet
   * gateway — that is what "public subnet" means for an instance that
   * has to reach the internet.
   */
  readonly isPublic: boolean;
  /** True when instances launched here get a public IP address. */
  readonly mapPublicIpOnLaunch: boolean;
  /**
   * True when an agent instance launched here can actually reach the
   * internet.
   *
   * Both conditions are needed: the route table must reach an internet
   * gateway, AND the subnet must assign a public IP on launch. The
   * agent is launched with `RunInstances` and no network interface, so
   * it gets its public address from the subnet's
   * `MapPublicIpOnLaunch` setting and nothing else. A subnet with a
   * route to the gateway but `MapPublicIpOnLaunch=false` produces an
   * instance that cannot reach GitHub.
   */
  readonly usableForAgent: boolean;
}

export interface NetworkProvider {
  /** Every VPC in the region. */
  listVpcs(): Promise<VpcSummary[]>;
  /** Every subnet in a VPC, with its public/private classification. */
  listSubnets(vpcId: string): Promise<SubnetSummary[]>;
}

/**
 * The metadata of one parameter store entry.
 *
 * There is deliberately NO field for the value. The CLI can tell an
 * operator that a webhook secret is already configured without ever
 * holding the secret itself — the contract cannot express a secret
 * read, so the secret cannot leak by accident.
 */
export interface ParameterSummary {
  readonly name: string;
  /** The provider's parameter type, e.g. `SecureString`. */
  readonly type: string;
  readonly lastModified: string | null;
}

export interface SecretStoreProvider {
  /** Every parameter under a path, metadata only. */
  listParameters(prefix: string): Promise<ParameterSummary[]>;
  /** One parameter's metadata, or null when it does not exist. */
  describeParameter(name: string): Promise<ParameterSummary | null>;
}

/**
 * What the CLI knows about one object-store bucket.
 *
 * The Terraform state bucket has to exist before Terraform can run, and
 * a bucket without versioning or encryption is a hazard the operator
 * should hear about before they approve an install.
 */
export interface BucketSummary {
  readonly name: string;
  /** False when no bucket of that name exists. */
  readonly exists: boolean;
  /**
   * False when the bucket exists but these credentials cannot read it.
   *
   * A bucket owned by another account answers HeadBucket with 403. The
   * name is taken either way, so the preflight has to be able to tell
   * "you cannot have this name" apart from "this is yours and it is
   * fine".
   */
  readonly accessible: boolean;
  /** `Enabled`, `Suspended` or null when the bucket does not exist. */
  readonly versioning: string | null;
  /** The default server-side encryption algorithm, or null. */
  readonly encryption: string | null;
}

export interface ObjectStoreProvider {
  /** Describe a bucket. Never throws for a bucket that does not exist. */
  describeBucket(name: string): Promise<BucketSummary>;
}

export interface ImageSummary {
  readonly imageId: string;
  readonly name: string | null;
  readonly description: string | null;
  readonly architecture: string | null;
  readonly region: string;
  readonly ownerId: string | null;
  readonly creationDate: string | null;
}

export interface ImageProvider {
  /**
   * Find an image that LOOKS like the agent image in a region.
   *
   * The result is a CANDIDATE, not a verified image. Nothing here
   * checks the owner, the signature or the manifest, so a caller must
   * not report it as the agent image it will use. The signed install
   * manifest (issue #241) is the trust anchor; until it exists, the
   * only honest answer is "this image looks right, and here is why we
   * cannot yet prove it is".
   *
   * Returns null when the region has no candidate — a region the
   * release does not cover is a blocker, not a crash.
   */
  findAgentImageCandidate(region: string): Promise<ImageSummary | null>;
  /** One image by id, or null when it does not exist. */
  describeImage(imageId: string): Promise<ImageSummary | null>;
}

export interface ResourceDiscoveryProvider {
  /** Find a resource by name, or null when it does not exist. */
  findResource(kind: ResourceKind, name: string): Promise<ResourceReference | null>;
  /** Whether a recorded resource still exists. */
  resourceExists(reference: ResourceReference): Promise<boolean>;
}

/**
 * Everything the engine needs from a cloud.
 *
 * A provider implements all five contracts. The engine only ever calls
 * these methods.
 */
export interface InstallProvider
  extends IdentityProvider,
    NetworkProvider,
    SecretStoreProvider,
    ObjectStoreProvider,
    ImageProvider,
    ResourceDiscoveryProvider {
  /** The provider's stable name, e.g. `aws`. */
  readonly name: string;
  /** Release the SDK clients, if the provider holds any. */
  close?(): Promise<void>;
}

/**
 * An error from a provider.
 *
 * `code` is provider-neutral so the engine can branch on it without
 * knowing which cloud produced it: `not-found`, `no-credentials`,
 * `denied`, `unavailable`.
 */
export class ProviderError extends Error {
  readonly code: string;

  constructor(code: string, message: string, options?: { cause?: unknown }) {
    super(message, options);
    this.name = "ProviderError";
    this.code = code;
  }
}

export const PROVIDER_ERROR_CODES = [
  "not-found",
  "no-credentials",
  "denied",
  "unavailable",
  "unknown",
] as const;

export type ProviderErrorCode = (typeof PROVIDER_ERROR_CODES)[number];

/**
 * Map an SDK error onto a provider-neutral code.
 *
 * The AWS adapter uses this; an adapter for another cloud uses the same
 * vocabulary.
 */
export function classifyProviderError(error: unknown): ProviderErrorCode {
  if (error instanceof ProviderError) {
    return error.code as ProviderErrorCode;
  }
  const name = error instanceof Error ? error.name : "";
  const message = error instanceof Error ? error.message : String(error);
  const haystack = `${name} ${message}`.toLowerCase();

  if (
    haystack.includes("notfound") ||
    haystack.includes("not found") ||
    haystack.includes("nosuchbucket") ||
    haystack.includes("does not exist")
  ) {
    return "not-found";
  }
  if (
    haystack.includes("credential") ||
    haystack.includes("unrecognizedclient") ||
    haystack.includes("expiredtoken") ||
    haystack.includes("unable to locate credentials")
  ) {
    return "no-credentials";
  }
  if (
    haystack.includes("accessdenied") ||
    haystack.includes("access denied") ||
    haystack.includes("not authorized") ||
    // S3 answers HeadBucket on a bucket owned by another account with
    // a bare "Forbidden".
    haystack.includes("forbidden")
  ) {
    return "denied";
  }
  if (haystack.includes("throttling") || haystack.includes("serviceunavailable") || haystack.includes("timeout")) {
    return "unavailable";
  }
  return "unknown";
}
