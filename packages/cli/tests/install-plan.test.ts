/**
 * `blitzlog install --plan`.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { runInstallPlan } from "../src/commands/install.ts";
import { PHASE_IDS, type PhaseId } from "../src/phases.ts";
import { FakeProvider, healthyRunner, makeContext } from "./fakes.ts";

describe("install --plan", () => {
  it("covers an AWS installation end to end, phase by phase", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runInstallPlan(context);

    assert.ok(envelope.plan);
    assert.deepEqual(
      envelope.plan.phases.map((phase) => phase.id),
      [...PHASE_IDS],
      "the plan covers every phase, in order",
    );
    assert.equal(envelope.state, "planned");
  });

  it("marks the mutating phases as requiring the operator", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runInstallPlan(context);
    const plan = envelope.plan;
    assert.ok(plan);

    const byId = new Map(plan.phases.map((phase) => [phase.id, phase] as const));
    assert.equal(byId.get("preflight")?.operatorRequired, false);
    assert.equal(byId.get("verification")?.operatorRequired, false);
    const operatorPhases: PhaseId[] = [
      "core-deploy",
      "bootstrap",
      "machine-image",
      "github-connection",
    ];
    for (const id of operatorPhases) {
      assert.equal(byId.get(id)?.operatorRequired, true, `${id} needs the operator`);
      assert.equal(byId.get(id)?.mutating, true);
    }
  });

  it("names every resource it would create", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runInstallPlan(context);
    const names = (envelope.plan?.resources ?? []).map((resource) => resource.name);

    assert.ok(names.includes("blitzlog-dev-handler"));
    assert.ok(names.includes("blitzlog-dev-webhook-api"));
    assert.ok(names.includes("blitzlog-dev-lambda-role"));
    assert.ok(names.includes("blitzlog-dev-ec2-agent-role"));
    assert.ok(names.includes("blitzlog-dev-agent-sg"));
    assert.ok(names.includes("blitzlog-dev-stt-models"));
    assert.ok(names.includes("gwc-infra-tf-state"));
  });

  it("discloses the cost and the risk, and does not promise a cap", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runInstallPlan(context);
    const disclosure = (envelope.plan?.costAndRisk ?? []).join("\n");

    assert.ok(disclosure.length > 0, "the disclosure is never empty");
    assert.match(disclosure, /no run-length or spend cap/i);
    assert.match(disclosure, /billable/i);
    assert.match(disclosure, /never pass through a Terraform variable/i);
  });

  it("ends with the command the operator runs", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runInstallPlan(context);

    assert.match(envelope.plan?.operatorCommand ?? "", /^npx @blitzlog\/cli install /);
    assert.match(envelope.plan?.operatorCommand ?? "", new RegExp(envelope.installationId));
    assert.equal(envelope.actions[0]?.command, envelope.plan?.operatorCommand);
    assert.equal(envelope.actions[0]?.requiresSecret, false);
  });

  it("asks the operator to fix the blockers rather than to run the install", async () => {
    const provider = new FakeProvider();
    provider.vpcs = [];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runInstallPlan(context);

    assert.equal(envelope.state, "blocked");
    assert.equal(envelope.actions[0]?.command, "blitzlog doctor");
  });

  it("records the phases it cannot run yet against the phase that runs them", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runInstallPlan(context);
    const plan = envelope.plan;
    assert.ok(plan);

    const machineImage = plan.phases.find((phase) => phase.id === "machine-image");
    assert.deepEqual(machineImage?.plannedChecks, ["image.agent"]);
    const github = plan.phases.find((phase) => phase.id === "github-connection");
    assert.deepEqual(github?.plannedChecks, ["github.app"]);
  });

  it("writes no record unless the operator asks for one", async () => {
    const writes: string[] = [];
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      store: {
        read: async () => null,
        list: async () => [],
        write: async (record) => {
          writes.push(record.installationId);
        },
      },
    });

    await runInstallPlan(context);

    assert.deepEqual(writes, [], "the plan writes nothing by default");
  });

  it("keeps a record when the operator asks for one, and the record holds no secret", async () => {
    const writes: unknown[] = [];
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      store: {
        read: async () => null,
        list: async () => [],
        write: async (record) => {
          writes.push(record);
        },
      },
      options: { record: true },
    });

    const envelope = await runInstallPlan(context);

    assert.equal(writes.length, 1);
    const serialised = JSON.stringify(writes[0]);
    assert.ok(!serialised.includes("github_app_private_key"));
    assert.ok(!serialised.includes("webhook_secret"));
    assert.match(serialised, new RegExp(envelope.installationId));
  });
});
