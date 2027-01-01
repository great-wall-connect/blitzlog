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
 */

import { buildEnvelope } from "../protocol/envelope.ts";
import type { BlitzlogEnvelope, NextAction } from "../protocol/types.ts";
import { buildInstallPlan } from "../plan/build.ts";
import { runPreflight } from "../preflight/checks.ts";
import { createInstallationRecord, installationIdFor } from "../record.ts";
import type { CommandContext } from "./context.ts";

export async function runInstallPlan(context: CommandContext): Promise<BlitzlogEnvelope> {
  const { provider, runner, store, options } = context;

  const preflight = await runPreflight({
    provider,
    runner,
    options: {
      region: options.region,
      environment: options.environment,
      targetRepository: options.targetRepository,
      stateBucket: options.stateBucket,
      vpcId: options.vpcId,
      subnetId: options.subnetId,
    },
  });

  const installationId = installationIdFor({
    provider: options.provider,
    region: options.region,
    accountId: preflight.identity?.accountId ?? "",
    environment: options.environment,
    targetRepository: options.targetRepository,
  });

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
      description: "Perform the installation. This creates billable resources and writes secrets, so you run it yourself.",
      url: null,
      command: plan.operatorCommand,
      options: null,
      requiresSecret: false,
    });
  }

  if (options.record) {
    // The operator asked for the record to be kept. It holds no
    // secret: `write` refuses a record that does.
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
      },
      resources: plan.resources.map((resource) => ({
        kind: resource.kind,
        id: resource.name,
        name: resource.name,
        phase: resource.phase,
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
}
