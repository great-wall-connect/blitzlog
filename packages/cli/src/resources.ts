/**
 * The resource vocabulary shared by the provider contracts, the plan and
 * the install record.
 *
 * A `ResourceKind` names a KIND of thing, not a provider-specific
 * object type. `s3-bucket` is an S3 bucket on AWS and an OSS bucket on
 * Alicloud; the provider adapter maps the kind onto its own API. That
 * indirection is what lets the plan builder stay provider-neutral.
 */

/** The kinds of resource an installation refers to. */
export const RESOURCE_KINDS = [
  "s3-bucket",
  "iam-role",
  "lambda-function",
  "api-gateway",
  "ec2-image",
  "ec2-security-group",
  "ssm-parameter",
  "terraform-state",
] as const;

export type ResourceKind = (typeof RESOURCE_KINDS)[number];

export function isResourceKind(value: string): value is ResourceKind {
  return (RESOURCE_KINDS as readonly string[]).includes(value);
}

/**
 * A reference to a resource an installation created or will create.
 *
 * Only identifying information is stored: an id, a name and an optional
 * ARN. No credential, no endpoint that embeds a key, no generated
 * secret value.
 */
export interface ResourceReference {
  readonly kind: ResourceKind;
  /** The provider-native id (a bucket name, a role name, an image id). */
  readonly id: string;
  /** The CloudFormation-style name, when the provider has one. */
  readonly name: string | null;
  /** The phase that owns the resource. */
  readonly phase: string;
}
