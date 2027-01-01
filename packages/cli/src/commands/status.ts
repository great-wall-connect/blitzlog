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
 *
 * The cloud is checked in the RECORD's provider and region, not the
 * CLI's defaults. A record written for `eu-west-1` must be checked in
 * `eu-west-1`, or every resource looks missing.
 */

import { buildEnvelope, toRecordView } from "../protocol/envelope.ts";
import type { BlitzlogEnvelope, CheckResult, Finding } from "../protocol/types.ts";
import { PHASE_IDS } from "../phases.ts";
import type { InstallProvider } from "../providers/contracts.ts";
import { isProviderName } from "../providers/index.ts";
import type { InstallationRecord } from "../record.ts";
import type { CommandContext } from "./context.ts";

export async function runStatus(
  context: CommandContext,
  installationId?: string,
): Promise<BlitzlogEnvelope> {
  const { store, options } = context;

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
  const warnings: Finding[] = [];
  let cloudReachable = true;

  const created = record.resources.filter((resource) => resource.state === "created");

  if (!isProviderName(record.provider)) {
    // The record names a provider this CLI cannot talk to yet. Say so
    // rather than checking the wrong cloud.
    cloudReachable = false;
    warnings.push({
      id: "record.provider.unsupported",
      title: "The installation's provider is not supported by this CLI",
      detail: `The record names the provider "${record.provider}", which this version cannot check.`,
      phase: null,
      remediation: "Use a version of the CLI that supports that provider.",
    });
  } else {
    // The profile comes from the RECORD, not from the command: the
    // installation was made with a particular profile, and checking it
    // under a different one checks a different account.
    const recordedProfile = record.options["profile"];
    const provider = context.createProvider({
      provider: record.provider,
      region: record.region,
      profile: typeof recordedProfile === "string" && recordedProfile.length > 0
        ? recordedProfile
        : undefined,
    });
    try {
      const account = await checkAccount(provider, record);
      if (account === "mismatch") {
        // The credentials belong to another account. Nothing here is
        // missing; the CLI is simply looking at the wrong account, and
        // reporting every resource as gone would be a lie.
        cloudReachable = false;
        warnings.push({
          id: "record.account.mismatch",
          title: "The credentials are for a different account",
          detail: `The installation was recorded in account ${record.accountId}, but these credentials are for another account.`,
          phase: null,
          remediation: `Check the installation under the account it was made in (${recordedProfile ?? "the recorded profile"}).`,
        });
      } else if (account === "unknown") {
        cloudReachable = false;
        warnings.push({
          id: "record.account.unknown",
          title: "The calling account could not be determined",
          detail:
            "The credentials could not be read, so the resources could not be checked against the account the installation was recorded in.",
          phase: null,
          remediation: "Check the credentials and the region, then run `blitzlog status` again.",
        });
      } else {
        for (const resource of created) {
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
      }
    } finally {
      await provider.close?.();
    }
  }

  const view = toRecordView(record, presence);
  const missing = view.resources.filter(
    (resource) => resource.state === "created" && resource.present === false,
  );
  const unchecked = view.resources.filter(
    (resource) => resource.state === "created" && resource.present === null,
  );
  const planned = view.resources.filter((resource) => resource.state === "planned");

  const checks: CheckResult[] = [];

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
          : created.length === 0
            ? `no resource has been created yet; ${planned.length} are still planned`
            : `all ${created.length} created resource(s) are present`,
    phase: null,
    remediation:
      missing.length > 0
        ? "The installation has drifted from its record. Re-run the install, or investigate before changing anything."
        : null,
    data: { missing: missing.map((resource) => resource.id), planned: planned.length },
  });

  if (!cloudReachable && isProviderName(record.provider)) {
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
 * Whether the credentials belong to the account the installation was
 * recorded in.
 *
 * "unknown" means the credentials could not be read at all. Both
 * "unknown" and "mismatch" mean the resources could NOT be checked —
 * which is not the same as saying they are gone.
 */
async function checkAccount(
  provider: InstallProvider,
  record: InstallationRecord,
): Promise<"match" | "mismatch" | "unknown"> {
  try {
    const identity = await provider.getCallerIdentity();
    if (!record.accountId || record.accountId === identity.accountId) {
      return "match";
    }
    return "mismatch";
  } catch {
    return "unknown";
  }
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
