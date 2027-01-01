/**
 * The versioned phase model shared by every Blitzlog install flow.
 *
 * The names and the state transitions in this file are a CONTRACT. Later
 * issues add phases (#242 executes them, #245 explains them to a human),
 * and the install record written by this CLI is read back by those
 * versions. Renaming a phase or adding a transition silently invalidates
 * every record on disk, so the shape is pinned by
 * `PHASE_SCHEMA_VERSION` and by the transition table below.
 *
 * A phase may be skipped when it is not needed for a given installation
 * (an install with no webhook needs no `webhook-connection` phase), but
 * the phase ID and the set of legal transitions never change.
 */

/** Bump when the phase list or the transition table changes shape. */
export const PHASE_SCHEMA_VERSION = 1;

/**
 * The phases of an installation, in execution order.
 *
 * The first four phases are decisions and connections; the middle four
 * are the infrastructure; the last is the check that the whole thing
 * works.
 */
export const PHASE_IDS = [
  "preflight",
  "github-connection",
  "inference-policy",
  "owner-enrolment",
  "bootstrap",
  "machine-image",
  "core-deploy",
  "webhook-connection",
  "verification",
] as const;

export type PhaseId = (typeof PHASE_IDS)[number];

export const PHASE_STATUSES = [
  "pending",
  "in-progress",
  "complete",
  "skipped",
  "blocked",
  "failed",
] as const;

export type PhaseStatus = (typeof PHASE_STATUSES)[number];

/**
 * The legal transitions.
 *
 * A phase may start (`pending` -> `in-progress`), finish
 * (`in-progress` -> `complete`), be skipped (`pending` ->
 * `skipped`), or fail (`in-progress` -> `failed`). A blocked or failed
 * phase may be retried, which returns it to `pending` so the retry is
 * visible in the record rather than silently overwriting the failure.
 */
export const PHASE_TRANSITIONS: Readonly<Record<PhaseStatus, readonly PhaseStatus[]>> = {
  pending: ["in-progress", "skipped", "blocked"],
  "in-progress": ["complete", "failed", "blocked", "skipped"],
  complete: [],
  skipped: ["pending"],
  blocked: ["pending", "in-progress"],
  failed: ["pending", "in-progress"],
};

export function canTransition(from: PhaseStatus, to: PhaseStatus): boolean {
  return PHASE_TRANSITIONS[from].includes(to);
}

export function isPhaseId(value: string): value is PhaseId {
  return (PHASE_IDS as readonly string[]).includes(value);
}

export function isPhaseStatus(value: string): value is PhaseStatus {
  return (PHASE_STATUSES as readonly string[]).includes(value);
}

export interface PhaseMetadata {
  /** Human title, used by the readable output. */
  readonly title: string;
  /** One line explaining what the phase accomplishes. */
  readonly summary: string;
  /**
   * Whether the phase changes something outside the operator's machine.
   *
   * A mutating phase creates billable resources, writes a secret or
   * changes a GitHub setting, so it can only run in the operator's own
   * terminal (issue #242). The plan marks every mutating phase as
   * requiring the operator.
   */
  readonly mutating: boolean;
}

export const PHASE_METADATA: Readonly<Record<PhaseId, PhaseMetadata>> = {
  preflight: {
    title: "Preflight",
    summary: "Check the machine, the AWS account and the region before anything is created.",
    mutating: false,
  },
  "github-connection": {
    title: "GitHub connection",
    summary: "Create the GitHub App and install it on the target repository.",
    mutating: true,
  },
  "inference-policy": {
    title: "Inference policy",
    summary: "Choose the model route and store the inference credential.",
    mutating: true,
  },
  "owner-enrolment": {
    title: "Owner enrolment",
    summary: "Enrol the GitHub user who owns the deployment and their runtime resources.",
    mutating: true,
  },
  bootstrap: {
    title: "Bootstrap",
    summary: "Create the shared S3 buckets and the deploy roles the other stacks need.",
    mutating: true,
  },
  "machine-image": {
    title: "Machine image",
    summary: "Resolve the agent image for the target region.",
    mutating: true,
  },
  "core-deploy": {
    title: "Core deploy",
    summary: "Apply the core stack: webhook API, Lambda, roles, scheduler and agent security group.",
    mutating: true,
  },
  "webhook-connection": {
    title: "Webhook connection",
    summary: "Point the repository webhook at the deployed webhook API.",
    mutating: true,
  },
  verification: {
    title: "Verification",
    summary: "Confirm the deployment answers and that the record matches the cloud.",
    mutating: false,
  },
};

/** Every phase, in order, with its metadata. */
export const PHASES: readonly { id: PhaseId; metadata: PhaseMetadata }[] = PHASE_IDS.map((id) => ({
  id,
  metadata: PHASE_METADATA[id],
}));

/**
 * The phases that create resources, in order. Used by the plan builder
 * to list what an install would create.
 */
export const MUTATING_PHASES: readonly PhaseId[] = PHASE_IDS.filter((id) => PHASE_METADATA[id].mutating);
