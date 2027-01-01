/**
 * The readable rendering.
 *
 * The same information the JSON document carries, laid out for a human
 * reading a terminal. It is a rendering of the envelope, not a
 * parallel implementation: there is one source of truth, and the two
 * outputs cannot drift apart.
 *
 * The markers are plain ASCII so that the output survives a terminal
 * that cannot render the fancy Unicode ones.
 */

import { PHASE_METADATA } from "../phases.ts";
import type { BlitzlogEnvelope, CheckResult, Finding } from "./types.ts";

const MARKERS: Record<CheckResult["status"], string> = {
  pass: "PASS",
  warn: "WARN",
  fail: "FAIL",
  planned: "PLAN",
  skipped: "SKIP",
};

/** Render the envelope for a human. */
export function renderHuman(envelope: BlitzlogEnvelope): string {
  const lines: string[] = [];

  lines.push(
    `Blitzlog ${envelope.command} — ${envelope.provider}${
      envelope.region ? ` / ${envelope.region}` : ""
    }${envelope.environment ? ` / ${envelope.environment}` : ""}`,
  );
  lines.push(`Installation: ${envelope.installationId}`);
  lines.push(`State: ${envelope.state}`);
  lines.push("");

  if (envelope.checks.length > 0) {
    lines.push("Checks");
    const width = Math.max(...envelope.checks.map((check) => check.title.length));
    for (const check of envelope.checks) {
      lines.push(
        `  ${MARKERS[check.status].padEnd(5)} ${check.title.padEnd(width)}  ${check.detail}`,
      );
    }
    lines.push("");
  }

  if (envelope.blockers.length > 0) {
    lines.push("Blockers");
    renderFindings(lines, envelope.blockers);
    lines.push("");
  }

  if (envelope.warnings.length > 0) {
    lines.push("Warnings");
    renderFindings(lines, envelope.warnings);
    lines.push("");
  }

  if (envelope.plan) {
    renderPlan(lines, envelope);
    lines.push("");
  }

  if (envelope.installation) {
    const installation = envelope.installation;
    lines.push("Installation record");
    lines.push(`  Provider:    ${installation.provider}`);
    lines.push(`  Region:      ${installation.region}`);
    lines.push(`  Account:     ${installation.accountId}`);
    lines.push(`  Environment: ${installation.environment}`);
    if (installation.targetRepository) {
      lines.push(`  Repository:  ${installation.targetRepository}`);
    }
    lines.push(`  Updated:     ${installation.updatedAt}`);
    lines.push("  Phases:");
    for (const [phase, status] of Object.entries(installation.phases)) {
      const metadata = PHASE_METADATA[phase as keyof typeof PHASE_METADATA];
      lines.push(`    ${status.padEnd(12)} ${metadata?.title ?? phase}`);
    }
    if (installation.resources.length > 0) {
      lines.push("  Resources:");
      for (const resource of installation.resources) {
        let presence: string;
        if (resource.state === "planned") {
          presence = "planned";
        } else if (resource.present === null) {
          presence = "not checked";
        } else {
          presence = resource.present ? "present" : "MISSING";
        }
        lines.push(`    ${presence.padEnd(11)} ${resource.kind} ${resource.name ?? resource.id}`);
      }
    }
    lines.push("");
  }

  if (envelope.actions.length > 0) {
    lines.push("Next actions");
    envelope.actions.forEach((action, index) => {
      lines.push(`  ${index + 1}. ${action.description}`);
      if (action.command) {
        lines.push(`     Run in your terminal: ${action.command}`);
      }
      if (action.url) {
        lines.push(`     Open: ${action.url}`);
      }
      for (const option of action.options ?? []) {
        lines.push(`     - ${option.label}${option.description ? `: ${option.description}` : ""}`);
      }
    });
    lines.push("");
  }

  if (envelope.blockers.length > 0) {
    lines.push(
      `The install cannot start until the ${envelope.blockers.length} blocker(s) above are resolved.`,
    );
  }

  return `${lines.join("\n").trimEnd()}\n`;
}

function renderFindings(lines: string[], findings: readonly Finding[]): void {
  findings.forEach((finding, index) => {
    lines.push(`  ${index + 1}. ${finding.title}`);
    lines.push(`     ${finding.detail}`);
    if (finding.remediation) {
      lines.push(`     Fix: ${finding.remediation}`);
    }
  });
}

function renderPlan(lines: string[], envelope: BlitzlogEnvelope): void {
  const plan = envelope.plan;
  if (!plan) {
    return;
  }
  lines.push(`Install plan (${plan.provider} / ${plan.region} / ${plan.environment})`);
  if (plan.targetRepository) {
    lines.push(`  Target repository: ${plan.targetRepository}`);
  }
  lines.push("");

  for (const phase of plan.phases) {
    lines.push(`  ${phase.title} [${phase.status}]`);
    lines.push(`    ${phase.summary}`);
    for (const step of phase.steps) {
      lines.push(`    - ${step.description}${step.operatorRequired ? " (operator)" : ""}`);
    }
    for (const resource of phase.resources) {
      lines.push(`    - ${resource.action} ${resource.kind} ${resource.name}`);
    }
    for (const check of phase.plannedChecks) {
      lines.push(`    - check ${check} runs in this phase`);
    }
    lines.push("");
  }

  lines.push("  What this costs and what it risks");
  for (const item of plan.costAndRisk) {
    lines.push(`    - ${item}`);
  }
  lines.push("");

  lines.push("  What you run");
  lines.push(`    ${plan.operatorCommand}`);
}
