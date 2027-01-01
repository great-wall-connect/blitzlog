/**
 * `blitzlog status`.
 *
 * Reports the state of a recorded installation: which phases have
 * finished, and whether the resources the record names are still there.
 *
 * The record is a convenience; the cloud is the source of truth. So
 * the status cross-checks the record against the cloud, and says so
 * plainly when it cannot: a resource whose presence could not be
 * determined is reported as "not checked", never as "gone".
 */

import { buildEnvelope, toRecordView } from "../protocol/envelope.ts";
import type { BlitzlogEnvelope, CheckResult, Finding } from "../protocol/types.ts";
import { PHASE_IDS } from "../phases.ts";
import type { InstallationRecord } from "../record.ts";
import type { CommandContext } from "./context.ts";

export async function runStatus(
  context: CommandContext,
  installationId?: string,
): Promise<BlitzlogEnvelope> {
  const { provider, store, options } = context;

  const record = installationId
    ? await store.read(installationId)
    : (await store.list())[0] ?? null;

  if (!record) {
    const id = installationId ?? "(none)";
    return buildEnvelope({
      command: "status",
      installationId: id,
      state: "not-installed",
      provider: options.provider,
      region: options.region,
      accountId: null,
      environment: options.environment,
      targetRepository: options.targetRepository,
      checks: [],
      blockers: [],
      warnings: [
        {
          id: "record.missing",
          title: "No installation was found",
          detail:
            installationId === undefined
              ? "No installation record exists on this machine yet."
              : `No installation record for "${installationId}" exists on this machine.`,
          phase: null,
          remediation: "Run `blitzlog install --plan` to plan an installation.",
        },
      ],
      actions: [
        {
          id: "run-install-plan",
          type: "run-command",
          description: "Plan an installation.",
          url: null,
          command: "blitzlog install --plan",
          options: null,
          requiresSecret: false,
        },
      ],
    });
  }

  const presence = new Map<string, boolean>();
  let cloudReachable = true;
  for (const resource of record.resources) {
    try {
      presence.set(
        `${resource.kind}:${resource.id}`,
        await provider.resourceExists(resource),
      );
    } catch {
      // The cloud could not be reached for this resource. Leave it
      // unchecked rather than calling it missing.
      cloudReachable = false;
    }
  }

  const view = toRecordView(record, presence);
  const missing = view.resources.filter((resource) => resource.present === false);
  const unchecked = view.resources.filter((resource) => resource.present === null);

  const checks: CheckResult[] = [];
  const warnings: Finding[] = [];

  checks.push({
    id: "record.phases",
    title: "Phases",
    status: "pass",
    detail: `${PHASE_IDS.filter((phase) => record.phases[phase] === "complete").length} of ${PHASE_IDS.length} phases are complete`,
    phase: null,
    remediation: null,
    data: { phases: record.phases },
  });

  checks.push({
    id: "record.resources",
    title: "Recorded resources",
    status: missing.length > 0 ? "fail" : cloudReachable ? "pass" : "warn",
    detail:
      missing.length > 0
        ? `${missing.length} recorded resource(s) no longer exist: ${missing
            .map((resource) => resource.name ?? resource.id)
            .join(", ")}`
        : unchecked.length > 0
          ? `${unchecked.length} resource(s) could not be checked because the cloud could not be reached`
          : `all ${view.resources.length} recorded resource(s) are present`,
    phase: null,
    remediation:
      missing.length > 0
        ? "The installation has drifted from its record. Re-run the install, or investigate before changing anything."
        : null,
    data: { missing: missing.map((resource) => resource.id) },
  });

  if (!cloudReachable) {
    warnings.push({
      id: "record.resources.unreachable",
      title: "The cloud could not be reached",
      detail:
        "Some recorded resources could not be checked. Their state is unknown, not missing.",
      phase: null,
      remediation: "Check the credentials and the region, then run `blitzlog status` again.",
    });
  }

  const state = deriveState(record);

  return buildEnvelope({
    command: "status",
    installationId: record.installationId,
    state,
    provider: record.provider,
    region: record.region,
    accountId: record.accountId,
    environment: record.environment,
    targetRepository: record.targetRepository,
    checks,
    blockers:
      missing.length > 0
        ? [
            {
              id: "record.resources.drift",
              title: "The installation has drifted from its record",
              detail: `${missing.length} recorded resource(s) no longer exist: ${missing
                .map((resource) => resource.name ?? resource.id)
                .join(", ")}.`,
              phase: null,
              remediation:
                "Re-run the install to recreate them, or investigate before changing anything.",
            },
          ]
        : [],
    warnings,
    actions:
      state === "complete"
        ? []
        : [
            {
              id: "continue-install",
              type: "run-command",
              description: "Continue the installation.",
              url: null,
              command: `npx @blitzlog/cli install --continue --installation ${record.installationId}`,
              options: null,
              requiresSecret: false,
            },
          ],
    installation: view,
  });
}

/**
 * The state of an installation, from its phases.
 *
 * Every phase complete (or skipped) means the installation is done.
 * Some complete means it is under way. None complete means it was
 * planned but has not started.
 */
export function deriveState(record: InstallationRecord): BlitzlogEnvelope["state"] {
  const statuses = PHASE_IDS.map((phase) => record.phases[phase] ?? "pending");
  if (statuses.every((status) => status === "complete" || status === "skipped")) {
    return "complete";
  }
  if (statuses.some((status) => status === "complete")) {
    return "in-progress";
  }
  return "planned";
}
