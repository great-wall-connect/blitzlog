/**
 * `blitzlog doctor`.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { runDoctor } from "../src/commands/doctor.ts";
import { FakeProvider, healthyRunner, makeContext } from "./fakes.ts";

describe("doctor", () => {
  it("reports a healthy environment as ready", async () => {
    const provider = new FakeProvider();
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.equal(envelope.state, "ready");
    assert.equal(envelope.blockers.length, 0);
    assert.equal(envelope.schemaVersion, "1.0");
    assert.equal(envelope.command, "doctor");
    assert.equal(envelope.accountId, "123456789012");
  });

  it("turns missing credentials into an actionable blocker, not a stack trace", async () => {
    const provider = new FakeProvider();
    provider.identityError = new Error(
      "Could not load credentials from any provider (no AWS access key found)",
    );
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.equal(envelope.state, "blocked");
    const blocker = envelope.blockers.find((item) => item.id === "identity.caller");
    assert.ok(blocker, "expected an identity blocker");
    assert.match(blocker.remediation ?? "", /AWS credentials/i);
    assert.doesNotMatch(JSON.stringify(envelope), /at .*\.ts:\d+/, "no stack trace in the output");
  });

  it("reports a missing public subnet as a blocker with a fix", async () => {
    const provider = new FakeProvider();
    provider.subnets = [
      {
        subnetId: "subnet-private",
        vpcId: "vpc-0123456789abcdef0",
        availabilityZone: "ap-east-1a",
        cidrBlock: "10.0.2.0/24",
        isPublic: false,
        mapPublicIpOnLaunch: false,
      },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const blocker = envelope.blockers.find((item) => item.id === "network.subnet");
    assert.ok(blocker, "expected a subnet blocker");
    assert.match(blocker.remediation ?? "", /internet gateway/);
  });

  it("reports a missing VPC as a blocker", async () => {
    const provider = new FakeProvider();
    provider.vpcs = [];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.ok(envelope.blockers.some((item) => item.id === "network.vpc"));
  });

  it("reports Terraform being absent as a blocker", async () => {
    const provider = new FakeProvider();

    // The healthy runner answers `terraform version`; strip it.
    const runner = healthyRunner();
    runner.responses.delete("terraform version");
    const withoutTerraform = makeContext({ provider, runner });

    const envelope = await runDoctor(withoutTerraform);

    const blocker = envelope.blockers.find((item) => item.id === "tools.terraform");
    assert.ok(blocker, "expected a terraform blocker");
    assert.match(blocker.detail, /not installed/);
  });

  it("reports Terraform being too old as a blocker", async () => {
    const provider = new FakeProvider();
    const runner = healthyRunner();
    runner.responses.set("terraform version", {
      command: "terraform",
      args: ["version"],
      code: 0,
      stdout: "Terraform v0.11.14\n",
      stderr: "",
    });
    const context = makeContext({ provider, runner });

    const envelope = await runDoctor(context);

    assert.ok(envelope.blockers.some((item) => item.id === "tools.terraform"));
  });

  it("reports the checks that cannot run yet as planned, not skipped", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const planned = envelope.checks.filter((check) => check.status === "planned");
    const ids = planned.map((check) => check.id).sort();
    assert.deepEqual(ids, [
      "github.app",
      "image.agent",
      "inference.route",
      "owner.enrolment",
      "webhook.endpoint",
    ]);
    assert.equal(
      envelope.checks.filter((check) => check.status === "skipped").length,
      0,
      "a check is never silently skipped",
    );
  });

  it("reports a colliding resource as a blocker and never as something to overwrite", async () => {
    const provider = new FakeProvider();
    provider.addResource("lambda-function", "blitzlog-dev-handler");
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const blocker = envelope.blockers.find((item) => item.id === "collisions.core");
    assert.ok(blocker, "expected a collision blocker");
    assert.match(blocker.remediation ?? "", /never overwrites/);
  });

  it("reports an existing Blitzlog configuration as a blocker rather than adopting it", async () => {
    const provider = new FakeProvider();
    provider.parameters = [
      { name: "/blitzlog/dev/github-app/id", type: "String", lastModified: null },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const blocker = envelope.blockers.find((item) => item.id === "config.existing");
    assert.ok(blocker, "expected an existing-configuration blocker");
    assert.match(blocker.remediation ?? "", /does not adopt/i);
  });

  it("warns about a state bucket without versioning or encryption", async () => {
    const provider = new FakeProvider();
    provider.buckets["gwc-infra-tf-state"] = {
      name: "gwc-infra-tf-state",
      exists: true,
      versioning: null,
      encryption: null,
    };
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.ok(envelope.warnings.some((warning) => warning.id === "state.bucket"));
    const check = envelope.checks.find((item) => item.id === "state.bucket");
    assert.equal(check?.status, "warn");
  });

  it("asks the operator to run the plan when nothing blocks the install", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.equal(envelope.actions.length, 1);
    assert.equal(envelope.actions[0]?.command, "blitzlog install --plan");
    assert.equal(envelope.actions[0]?.requiresSecret, false);
  });
});
