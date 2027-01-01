/**
 * Building the protocol document.
 *
 * Every command ends here. The builder is the single place where the
 * document is assembled, which is what makes the redaction guarantee
 * enforceable: `buildEnvelope` redacts the finished document, so a
 * command cannot leak a secret by forgetting to redact one field.
 */

import { PHASE_IDS, type PhaseStatus } from "../phases.ts";
import type { ResourceReference } from "../resources.ts";
import { redactDeep } from "./redact.ts";
import type {
  BlitzlogEnvelope,
  CheckResult,
  CommandName,
  EnvelopeSummary,
  Finding,
  InstallationRecordView,
  InstallationState,
  InstallPlan,
  NextAction,
} from "./types.ts";
import { PROTOCOL_SCHEMA_VERSION } from "./types.ts";

export interface EnvelopeInput {
  readonly command: CommandName;
  readonly installationId: string;
  readonly state: InstallationState;
  readonly provider: string;
  readonly region: string | null;
  readonly accountId: string | null;
  readonly environment: string;
  readonly targetRepository: string | null;
  readonly checks: readonly CheckResult[];
  readonly blockers: readonly Finding[];
  readonly warnings: readonly Finding[];
  readonly actions: readonly NextAction[];
  readonly plan?: InstallPlan | null;
  readonly installation?: InstallationRecordView | null;
  readonly generatedAt?: string;
}

/** Count the checks by status. */
export function summariseChecks(checks: readonly CheckResult[]): EnvelopeSummary["checks"] {
  const counts = { total: checks.length, passed: 0, warnings: 0, failed: 0, planned: 0, skipped: 0 };
  for (const check of checks) {
    switch (check.status) {
      case "pass":
        counts.passed += 1;
        break;
      case "warn":
        counts.warnings += 1;
        break;
      case "fail":
        counts.failed += 1;
        break;
      case "planned":
        counts.planned += 1;
        break;
      case "skipped":
        counts.skipped += 1;
        break;
    }
  }
  return counts;
}

/** Count the phases of a plan by status. */
export function summarisePhases(
  phases: readonly { status: PhaseStatus }[],
): EnvelopeSummary["phases"] {
  const summary = { total: phases.length, complete: 0, pending: 0, skipped: 0 };
  for (const phase of phases) {
    if (phase.status === "complete") {
      summary.complete += 1;
    } else if (phase.status === "skipped") {
      summary.skipped += 1;
    } else {
      summary.pending += 1;
    }
  }
  return summary;
}

/**
 * Build the protocol document.
 *
 * The result is redacted. A command that puts a credential into a
 * field will find it replaced by `[redacted]` on the way out.
 */
export function buildEnvelope(input: EnvelopeInput): BlitzlogEnvelope {
  const plan = input.plan ?? null;
  const summary: EnvelopeSummary = {
    checks: summariseChecks(input.checks),
    blockers: input.blockers.length,
    warnings: input.warnings.length,
    phases: summarisePhases(plan ? plan.phases : []),
  };

  const envelope: BlitzlogEnvelope = {
    schemaVersion: PROTOCOL_SCHEMA_VERSION,
    command: input.command,
    installationId: input.installationId,
    state: input.state,
    generatedAt: input.generatedAt ?? new Date().toISOString(),
    provider: input.provider,
    region: input.region,
    accountId: input.accountId,
    environment: input.environment,
    targetRepository: input.targetRepository,
    summary,
    checks: input.checks,
    blockers: input.blockers,
    warnings: input.warnings,
    actions: input.actions,
    plan,
    installation: input.installation ?? null,
  };

  return redactDeep(envelope);
}

/**
 * Project an install record into the read-only view the protocol
 * carries.
 *
 * `present` is null when the CLI could not determine whether the
 * resource still exists — a check that could not run is reported as
 * unknown, never as "gone".
 */
export function toRecordView(
  record: {
    schemaVersion: number;
    installationId: string;
    provider: string;
    region: string;
    accountId: string;
    environment: string;
    targetRepository: string | null;
    createdAt: string;
    updatedAt: string;
    phases: Readonly<Record<string, PhaseStatus>>;
    resources: readonly ResourceReference[];
  },
  presence: ReadonlyMap<string, boolean> = new Map(),
): InstallationRecordView {
  return {
    schemaVersion: record.schemaVersion,
    installationId: record.installationId,
    provider: record.provider,
    region: record.region,
    accountId: record.accountId,
    environment: record.environment,
    targetRepository: record.targetRepository,
    createdAt: record.createdAt,
    updatedAt: record.updatedAt,
    phases: { ...record.phases },
    resources: record.resources.map((resource) => ({
      kind: resource.kind,
      id: resource.id,
      name: resource.name,
      phase: resource.phase,
      state: resource.state,
      present:
        resource.state === "planned" ? null : (presence.get(`${resource.kind}:${resource.id}`) ?? null),
    })),
  };
}

/** The phases of an installation that are not finished yet. */
export function pendingPhases(
  phases: Readonly<Record<string, PhaseStatus>>,
): string[] {
  return PHASE_IDS.filter((id) => {
    const status = phases[id];
    return status !== "complete" && status !== "skipped";
  });
}
