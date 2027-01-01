/**
 * `blitzlog install --plan`.
 *
 * Produces the complete install plan for an AWS installation: every
 * phase, every resource it would create, what it costs, what it risks
 * and the command the operator runs.
 *
 * The plan ends by handing the operator that command. It never runs
 * it, and it never applies, bootstraps, creates a webhook or writes a
 * parameter.
 *
 * The install record is written unless the operator passes
 * `--no-record`. It is a local, non-secret file that carries the
 * operator's choices into the install (#242); the writer refuses to
 * persist anything credential-shaped.
 */

import { buildEnvelope } from "../protocol/envelope.ts";
import type { BlitzlogEnvelope, NextAction } from "../protocol/types.ts";
import { buildInstallPlan } from "../plan/build.ts";
import { createInstallationRecord } from "../record.ts";
import type { CommandContext } from "./context.ts";
import { installationIdForContext, preflightFor } from "./shared.ts";

export async function runInstallPlan(context: CommandContext): Promise<BlitzlogEnvelope> {
  const { createProvider, options, store } = context;
  const provider = createProvider({
    provider: options.provider,
    region: options.region,
    profile: options.profile,
  });

  try {
    const preflight = await preflightFor(context, provider);

    const installationId = installationIdForContext(context, preflight.identity);

    const plan = buildInstallPlan({
      installationId,
      provider: options.provider,
      region: options.region,
      accountId: preflight.identity?.accountId ?? null,
      environment: options.environment,
      targetRepository: options.targetRepository,
      stateBucket: options.stateBucket,
      names: preflight.names,
      preflight,
      options,
    });

    const actions: NextAction[] = [];
    if (preflight.blockers.length > 0) {
      // The plan is not actionable while the preflight is blocked, so the
      // next action is to fix the blockers rather than to run the
      // install.
      actions.push({
        id: "resolve-blockers",
        type: "retry",
        description: `Resolve the ${preflight.blockers.length} blocker(s) above, then run the plan again.`,
        url: null,
        command: "blitzlog doctor",
        options: null,
        requiresSecret: false,
      });
    } else {
      actions.push({
        id: "run-install",
        type: "run-command",
        description:
          "Perform the installation. This creates billable resources and writes secrets, so you run it yourself.",
        url: null,
        command: plan.operatorCommand,
        options: null,
        requiresSecret: false,
      });
    }

    if (options.record) {
      const record = createInstallationRecord({
        identity: {
          provider: options.provider,
          region: options.region,
          accountId: preflight.identity?.accountId ?? "",
          environment: options.environment,
          targetRepository: options.targetRepository,
        },
        options: {
          region: options.region,
          environment: options.environment,
          targetRepository: options.targetRepository,
          stateBucket: options.stateBucket,
          agentLogsBucket: options.agentLogsBucket,
          sttModelsBucket: options.sttModelsBucket,
          vpcId: options.vpcId ?? null,
          subnetId: options.subnetId ?? null,
          profile: options.profile ?? null,
        },
        // The plan lists resources that do not exist yet. Recording
        // them as "created" would make `status` report a brand new
        // installation as drifted.
        resources: plan.resources.map((resource) => ({
          kind: resource.kind,
          id: resource.name,
          name: resource.name,
          phase: resource.phase,
          state: "planned" as const,
        })),
      });
      await store.write(record);
    }

    return buildEnvelope({
      command: "install-plan",
      installationId,
      state: preflight.blockers.length > 0 ? "blocked" : "planned",
      provider: options.provider,
      region: options.region,
      accountId: preflight.identity?.accountId ?? null,
      environment: options.environment,
      targetRepository: options.targetRepository,
      checks: preflight.checks,
      blockers: preflight.blockers,
      warnings: preflight.warnings,
      actions,
      plan,
    });
  } finally {
    await provider.close?.();
  }
}
