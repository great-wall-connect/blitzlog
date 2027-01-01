/**
 * The agent-facing JSON protocol.
 *
 * Every read-only command writes ONE JSON document to stdout and
 * nothing else. Diagnostics go to stderr. The document is the contract
 * between the CLI and whatever is driving it — a human at a terminal, or
 * an agent skill (issue #245) that reads the document and explains it.
 *
 * The document carries:
 *
 *   schemaVersion   the version of THIS shape. A consumer that does not
 *                   recognise the version must stop rather than guess.
 *   installationId  the id of the installation the command describes.
 *   state           where the installation currently stands.
 *   blockers        the things that stop the installation, with a
 *                   remediation for each.
 *   actions         what the operator can do next. No action ever asks
 *                   the caller to supply a secret.
 */

import type { PhaseId, PhaseStatus } from "../phases.ts";
import type { ResourceKind, ResourceState } from "../resources.ts";

/**
 * The version of the JSON envelope.
 *
 * Bumped when a field is removed or its meaning changes. Adding an
 * optional field is not a break and does not need a bump.
 */
export const PROTOCOL_SCHEMA_VERSION = "1.0";

/** The commands that produce a protocol document. */
export const COMMAND_NAMES = ["doctor", "install-plan", "status"] as const;

export type CommandName = (typeof COMMAND_NAMES)[number];

/**
 * Where an installation stands.
 *
 * `unknown` means the CLI could not tell (for example the AWS
 * credentials are missing). `not-installed` means no installation has
 * been recorded for this account and environment.
 */
export const INSTALLATION_STATES = [
  "unknown",
  "not-installed",
  "ready",
  "blocked",
  "planned",
  "in-progress",
  "complete",
] as const;

export type InstallationState = (typeof INSTALLATION_STATES)[number];

/**
 * The outcome of one preflight check.
 *
 * `planned` means the check CANNOT run yet — it depends on a later
 * phase. A planned check is reported, never dropped: a check that
 * silently disappears is indistinguishable from a check that passed.
 */
export const CHECK_STATUSES = ["pass", "warn", "fail", "planned", "skipped"] as const;

export type CheckStatus = (typeof CHECK_STATUSES)[number];

export interface CheckResult {
  /** A stable, machine-readable identifier, e.g. `identity.caller`. */
  readonly id: string;
  readonly title: string;
  readonly status: CheckStatus;
  /** One line describing what was found. Never contains a secret. */
  readonly detail: string;
  /** The phase this check belongs to, when it has one. */
  readonly phase: PhaseId | null;
  /** What to do about a failing check. */
  readonly remediation: string | null;
  /** Structured detail for a consumer that wants more than the summary. */
  readonly data: Readonly<Record<string, unknown>>;
}

/**
 * A problem worth the operator's attention.
 *
 * A `blocker` stops the installation. A `warning` does not, but the
 * operator should know about it before approving anything.
 */
export interface Finding {
  /** A stable, machine-readable identifier. */
  readonly id: string;
  readonly title: string;
  readonly detail: string;
  readonly phase: PhaseId | null;
  /** The action that resolves it, in words. */
  readonly remediation: string | null;
}

/** What kind of next step an action describes. */
export const ACTION_TYPES = [
  "open-url",
  "run-command",
  "choose-option",
  "retry",
  "inform",
] as const;

export type ActionType = (typeof ACTION_TYPES)[number];

export interface ActionOption {
  readonly id: string;
  readonly label: string;
  readonly description: string | null;
}

export interface NextAction {
  readonly id: string;
  readonly type: ActionType;
  readonly description: string;
  /** For `open-url`: the page the operator has to open. */
  readonly url: string | null;
  /** For `run-command`: the command the operator runs, verbatim. */
  readonly command: string | null;
  /** For `choose-option`: the choices the operator has to make. */
  readonly options: readonly ActionOption[] | null;
  /**
   * Always false.
   *
   * An action must never require the caller to collect or transmit a
   * secret: the CLI cannot accept a credential over a chat channel and
   * an agent must not ask for one. The type admits only `false`, so a
   * secret-collecting action does not compile.
   */
  readonly requiresSecret: false;
}

/** A resource the plan would create, reuse or confirm. */
export interface PlannedResource {
  readonly kind: ResourceKind;
  readonly name: string;
  readonly phase: PhaseId;
  /** What the plan would do with the resource. */
  readonly action: "create" | "reuse" | "confirm";
  readonly detail: string;
}

export interface PlannedStep {
  readonly description: string;
  /** True when only the operator may run this step. */
  readonly operatorRequired: boolean;
}

export interface PlannedPhase {
  readonly id: PhaseId;
  readonly title: string;
  readonly summary: string;
  readonly status: PhaseStatus;
  /** True when the phase changes something outside the operator's machine. */
  readonly mutating: boolean;
  /** True when the operator must run the phase themselves. */
  readonly operatorRequired: boolean;
  readonly steps: readonly PlannedStep[];
  readonly resources: readonly PlannedResource[];
  /** Checks that cannot run until a later phase. */
  readonly plannedChecks: readonly string[];
}

export interface InstallPlan {
  readonly schemaVersion: number;
  readonly installationId: string;
  readonly provider: string;
  readonly region: string;
  readonly accountId: string | null;
  readonly environment: string;
  readonly targetRepository: string | null;
  readonly createdAt: string;
  readonly phases: readonly PlannedPhase[];
  /** Every resource the plan touches, flattened. */
  readonly resources: readonly PlannedResource[];
  /**
   * What the installation costs and what it risks.
   *
   * The list is never empty: an install creates billable resources, and
   * the operator has to see that before they approve it.
   */
  readonly costAndRisk: readonly string[];
  /**
   * The command the operator runs to perform the installation.
   *
   * The plan itself never runs it.
   */
  readonly operatorCommand: string;
}

export interface EnvelopeSummary {
  readonly checks: {
    readonly total: number;
    readonly passed: number;
    readonly warnings: number;
    readonly failed: number;
    readonly planned: number;
    readonly skipped: number;
  };
  readonly blockers: number;
  readonly warnings: number;
  readonly phases: {
    readonly total: number;
    readonly complete: number;
    readonly pending: number;
    readonly skipped: number;
  };
}

/** The one JSON document a read-only command writes to stdout. */
export interface BlitzlogEnvelope {
  readonly schemaVersion: string;
  readonly command: CommandName;
  readonly installationId: string;
  readonly state: InstallationState;
  readonly generatedAt: string;
  readonly provider: string;
  readonly region: string | null;
  readonly accountId: string | null;
  readonly environment: string;
  readonly targetRepository: string | null;
  readonly summary: EnvelopeSummary;
  readonly checks: readonly CheckResult[];
  readonly blockers: readonly Finding[];
  readonly warnings: readonly Finding[];
  readonly actions: readonly NextAction[];
  readonly plan: InstallPlan | null;
  readonly installation: InstallationRecordView | null;
}

/**
 * The part of an install record the CLI reports.
 *
 * The record itself is defined in `src/record.ts`; this is the
 * read-only projection of it that goes into the protocol document.
 */
export interface InstallationRecordView {
  readonly schemaVersion: number;
  readonly installationId: string;
  readonly provider: string;
  readonly region: string;
  readonly accountId: string;
  readonly environment: string;
  readonly targetRepository: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
  readonly phases: Readonly<Record<string, PhaseStatus>>;
  readonly resources: readonly {
    readonly kind: ResourceKind;
    readonly id: string;
    readonly name: string | null;
    readonly phase: string;
    /** Whether the resource has been created yet. */
    readonly state: ResourceState;
    /**
     * Whether the resource still exists. Null when it could not be
     * determined — which is not the same as "gone".
     */
    readonly present: boolean | null;
  }[];
}
