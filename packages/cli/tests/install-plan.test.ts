/**
 * `blitzlog install --plan`.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { parseArgs } from "../src/cli/args.ts";
import { runInstallPlan } from "../src/commands/install.ts";
import { PHASE_IDS, type PhaseId } from "../src/phases.ts";
import { FakeProvider, healthyRunner, makeContext, MemoryRecordStore } from "./fakes.ts";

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
    assert.ok(names.includes("blitzlog-dev-scheduler-role"));
    assert.ok(names.includes("blitzlog-dev-ec2-agent-profile"));
    assert.ok(names.includes("blitzlog-dev-agent-sg"));
    assert.ok(names.includes("blitzlog-dev-lambda-dlq"));
    assert.ok(names.includes("blitzlog-dev-alerts"));
    assert.ok(names.includes("blitzlog-dev-lambda-errors"));
    assert.ok(names.includes("/aws/lambda/blitzlog-dev-handler"));
    assert.ok(names.includes("gwc-blitzlog-agent-logs"));
    assert.ok(names.includes("gwc-blitzlog-stt-models"));
    assert.ok(names.includes("gwc-infra-tf-state"));

    // Every parameter the core stack writes is named.
    assert.ok(names.includes("/blitzlog/dev/github-app/id"));
    assert.ok(names.includes("/blitzlog/dev/github-webhook/secret"));
    assert.ok(names.includes("/blitzlog/dev/opencode/api-key"));
  });

  it("uses the shared bucket names the operator chose", async () => {
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      options: { agentLogsBucket: "my-logs", sttModelsBucket: "my-models" },
    });

    const envelope = await runInstallPlan(context);
    const names = (envelope.plan?.resources ?? []).map((resource) => resource.name);

    assert.ok(names.includes("my-logs"));
    assert.ok(names.includes("my-models"));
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

  it("hands the operator a command that carries every choice", async () => {
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      options: {
        targetRepository: "great-wall-connect/blitzlog",
        vpcId: "vpc-1",
        subnetId: "subnet-1",
        stateBucket: "my-state",
        agentLogsBucket: "my-logs",
        sttModelsBucket: "my-models",
        profile: "terraform",
      },
    });

    const envelope = await runInstallPlan(context);
    const command = envelope.plan?.operatorCommand ?? "";

    assert.match(command, /^npx @blitzlog\/cli install /);
    assert.match(command, new RegExp(envelope.installationId));
    assert.match(command, /--repo great-wall-connect\/blitzlog/);
    assert.match(command, /--vpc-id vpc-1/);
    assert.match(command, /--subnet-id subnet-1/);
    assert.match(command, /--state-bucket my-state/);
    assert.match(command, /--agent-logs-bucket my-logs/);
    assert.match(command, /--stt-models-bucket my-models/);
    assert.match(command, /--profile terraform/);
  });

  it("hands the operator a command the cli can parse", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runInstallPlan(context);
    const command = envelope.plan?.operatorCommand ?? "";
    const argv = command.replace(/^npx @blitzlog\/cli /, "").split(" ");

    // The handoff command must parse. A command the CLI rejects is
    // not a handoff.
    const parsed = parseArgs(argv);
    assert.equal(parsed.command, "install");
    assert.equal(parsed.continue, true);
    assert.equal(parsed.installation, envelope.installationId);
  });

  it("keeps the install record by default", async () => {
    const store = new MemoryRecordStore();
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      store,
    });

    const envelope = await runInstallPlan(context);

    assert.equal(store.written.length, 1);
    assert.equal(store.written[0]?.installationId, envelope.installationId);
    assert.equal(store.written[0]?.options["vpcId"], null);
  });

  it("keeps no record when the operator opts out", async () => {
    const store = new MemoryRecordStore();
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      store,
      options: { record: false },
    });

    await runInstallPlan(context);

    assert.deepEqual(store.written, [], "no record is written with --no-record");
  });

  it("records the planned resources as planned, not as created", async () => {
    const store = new MemoryRecordStore();
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      store,
    });

    await runInstallPlan(context);

    const record = store.written[0];
    assert.ok(record);
    assert.ok(record.resources.length > 0);
    for (const resource of record.resources) {
      assert.equal(resource.state, "planned");
    }
  });

  it("keeps a record with no secret in it", async () => {
    const store = new MemoryRecordStore();
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      store,
    });

    const envelope = await runInstallPlan(context);

    const serialised = JSON.stringify(store.written[0]);
    assert.ok(!serialised.includes("github_app_private_key"));
    assert.ok(!serialised.includes("webhook_secret"));
    assert.match(serialised, new RegExp(envelope.installationId));
  });
});
