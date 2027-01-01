/**
 * `blitzlog doctor`.
 *
 * The fakes here model the way AWS actually fails: a missing
 * credential makes EVERY call fail, not just the first one. The doctor
 * has to survive that and still return a report.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { runDoctor } from "../src/commands/doctor.ts";
import { FakeProvider, healthyRunner, makeContext, MISSING_CREDENTIALS } from "./fakes.ts";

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
    provider.identityError = MISSING_CREDENTIALS;
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.equal(envelope.state, "blocked");
    const blocker = envelope.blockers.find((item) => item.id === "identity.caller");
    assert.ok(blocker, "expected an identity blocker");
    assert.match(blocker.remediation ?? "", /AWS credentials/i);
    assert.doesNotMatch(JSON.stringify(envelope), /at .*\.ts:\d+/, "no stack trace in the output");
  });

  it("still returns a report when EVERY aws call fails for want of credentials", async () => {
    // This is the path the review found: with the credentials removed,
    // the doctor used to die on the first API call that needed them
    // and exit 2 with an error document.
    const provider = new FakeProvider();
    provider.credentialError = MISSING_CREDENTIALS;
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.equal(envelope.state, "blocked");
    assert.equal(envelope.command, "doctor");

    // The identity failure is the one blocker; the rest of the cloud
    // checks are reported as skipped, with the reason.
    const identityBlockers = envelope.blockers.filter(
      (item) => item.id === "identity.caller",
    );
    assert.equal(identityBlockers.length, 1);
    assert.match(identityBlockers[0]?.remediation ?? "", /AWS credentials/i);

    const skipped = envelope.checks.filter((check) => check.status === "skipped");
    assert.ok(skipped.length > 0, "the cloud checks are reported, not dropped");
    for (const check of skipped) {
      assert.match(check.detail, /no usable AWS credentials/);
    }

    // The checks that do not need the cloud still ran.
    assert.ok(
      envelope.checks.some((check) => check.id === "tools.terraform" && check.status === "pass"),
    );

    // And the checks that belong to a later phase are still reported.
    assert.ok(
      envelope.checks.some((check) => check.id === "github.app" && check.status === "planned"),
    );
  });

  it("reports a cloud check's own failure without losing the other checks", async () => {
    const provider = new FakeProvider();
    provider.cloudError = new Error("UnauthorizedOperation: ec2:DescribeVpcs is not allowed");
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    // The identity check succeeded, so the failure is reported against
    // the checks that could not run — not as a crash.
    assert.equal(envelope.command, "doctor");
    const failed = envelope.checks.filter((check) => check.status === "fail");
    assert.ok(failed.length > 0, "the failing checks are reported");
    for (const check of failed) {
      assert.ok(check.remediation, `check ${check.id} carries a remediation`);
    }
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
        usableForAgent: false,
      },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const blocker = envelope.blockers.find((item) => item.id === "network.subnet");
    assert.ok(blocker, "expected a subnet blocker");
    assert.match(blocker.remediation ?? "", /internet gateway/);
  });

  it("does not accept a subnet that routes to the gateway but assigns no public IP", async () => {
    // The agent is launched with RunInstances and no network interface,
    // so MapPublicIpOnLaunch is what gives it an address. A subnet
    // with a route to the gateway but the flag off cannot reach GitHub.
    const provider = new FakeProvider();
    provider.subnets = [
      {
        subnetId: "subnet-no-public-ip",
        vpcId: "vpc-0123456789abcdef0",
        availabilityZone: "ap-east-1a",
        cidrBlock: "10.0.1.0/24",
        isPublic: true,
        mapPublicIpOnLaunch: false,
        usableForAgent: false,
      },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.ok(
      envelope.blockers.some((item) => item.id === "network.subnet"),
      "a subnet without MapPublicIpOnLaunch is not usable",
    );
    const check = envelope.checks.find((item) => item.id === "network.subnet");
    assert.equal(check?.status, "fail");
  });

  it("says so when it picks a VPC because there is no default one", async () => {
    const provider = new FakeProvider();
    provider.vpcs = [
      { vpcId: "vpc-custom", name: "custom", isDefault: false, cidrBlock: "10.1.0.0/16" },
    ];
    provider.subnets = [
      {
        subnetId: "subnet-custom",
        vpcId: "vpc-custom",
        availabilityZone: "ap-east-1a",
        cidrBlock: "10.1.1.0/24",
        isPublic: true,
        mapPublicIpOnLaunch: true,
        usableForAgent: true,
      },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const check = envelope.checks.find((item) => item.id === "network.vpc");
    assert.equal(check?.status, "warn");
    assert.match(check?.detail ?? "", /no default VPC/);
    assert.ok(envelope.warnings.some((warning) => warning.id === "network.vpc.no-default"));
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
  });

  it("never reports the agent image as verified", async () => {
    const provider = new FakeProvider();
    provider.images = [
      {
        imageId: "ami-0123456789abcdef0",
        name: "blitzlog-agent-v1",
        description: null,
        architecture: "arm64",
        region: "ap-east-1",
        ownerId: "999999999999",
        creationDate: "2026-01-01T00:00:00.000Z",
      },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const check = envelope.checks.find((item) => item.id === "image.agent");
    assert.equal(check?.status, "planned", "an unverified image is never a pass");
    assert.match(check?.detail ?? "", /not verified/);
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

  it("reports an existing Blitzlog installation found under the bootstrap parameter names", async () => {
    // The bootstrap stack writes flat leaf names
    // (`/blitzlog/<env>/github-app-id`), while the core module reads
    // nested ones (`/blitzlog/<env>/github-app/id`). Both mean an
    // installation has already run.
    const provider = new FakeProvider();
    provider.parameters = [
      { name: "/blitzlog/dev/github-app-id", type: "String", lastModified: null },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const blocker = envelope.blockers.find((item) => item.id === "config.existing");
    assert.ok(blocker, "expected an existing-configuration blocker");
    assert.match(blocker.remediation ?? "", /does not adopt/i);
  });

  it("reports an existing Blitzlog installation found under the core module parameter names", async () => {
    const provider = new FakeProvider();
    provider.parameters = [
      { name: "/blitzlog/dev/github-app/id", type: "String", lastModified: null },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.ok(envelope.blockers.some((item) => item.id === "config.existing"));
  });

  it("does not report a parameter store it could not read as empty", async () => {
    const provider = new FakeProvider();
    provider.cloudError = new Error("AccessDeniedException: ssm:DescribeParameters is not allowed");
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const check = envelope.checks.find((item) => item.id === "config.existing");
    assert.notEqual(check?.status, "pass", "a parameter store it could not read is not empty");
    assert.equal(check?.status, "fail");
  });

  it("warns about a state bucket without versioning or encryption, keeping each remediation", async () => {
    const provider = new FakeProvider();
    provider.buckets["gwc-infra-tf-state"] = {
      name: "gwc-infra-tf-state",
      exists: true,
      accessible: true,
      versioning: null,
      encryption: null,
    };
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const versioning = envelope.warnings.find((w) => w.id === "state.bucket.versioning");
    const encryption = envelope.warnings.find((w) => w.id === "state.bucket.encryption");
    assert.ok(versioning);
    assert.ok(encryption);
    assert.match(versioning.remediation ?? "", /versioning/i);
    assert.match(encryption.remediation ?? "", /encryption/i);
    const check = envelope.checks.find((item) => item.id === "state.bucket");
    assert.equal(check?.status, "warn");
  });

  it("treats a state bucket owned by another account as a blocker, not a warning", async () => {
    const provider = new FakeProvider();
    provider.buckets["gwc-infra-tf-state"] = {
      name: "gwc-infra-tf-state",
      exists: true,
      accessible: false,
      versioning: null,
      encryption: null,
    };
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const blocker = envelope.blockers.find((item) => item.id === "state.bucket");
    assert.ok(blocker, "a bucket name owned by somebody else is a blocker");
    assert.match(blocker.remediation ?? "", /--state-bucket/);
  });

  it("warns, rather than passes, when the chosen subnet cannot reach the internet", async () => {
    // The operator chose this subnet explicitly. It exists, so it is
    // not a failure — but it cannot host the agent, so the check has to
    // say so.
    const provider = new FakeProvider();
    provider.subnets = [
      {
        subnetId: "subnet-no-public-ip",
        vpcId: "vpc-0123456789abcdef0",
        availabilityZone: "ap-east-1a",
        cidrBlock: "10.0.1.0/24",
        isPublic: true,
        mapPublicIpOnLaunch: false,
        usableForAgent: false,
      },
    ];
    const context = makeContext({
      provider,
      runner: healthyRunner(),
      options: { subnetId: "subnet-no-public-ip" },
    });

    const envelope = await runDoctor(context);

    const check = envelope.checks.find((item) => item.id === "network.subnet");
    assert.equal(check?.status, "warn", "the check itself is not a pass");
    assert.ok(envelope.warnings.some((warning) => warning.id === "network.subnet.private"));
  });

  it("reports a check entry when the chosen subnet does not exist", async () => {
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      options: { subnetId: "subnet-does-not-exist" },
    });

    const envelope = await runDoctor(context);

    const check = envelope.checks.find((item) => item.id === "network.subnet");
    assert.ok(check, "the subnet check is reported");
    assert.equal(check?.status, "fail");
    assert.match(check?.detail ?? "", /does not exist/);
    assert.ok(envelope.blockers.some((item) => item.id === "network.subnet"));
  });

  it("tells a missing image apart from an image it could not list", async () => {
    const missing = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });
    const missingEnvelope = await runDoctor(missing);
    assert.match(
      missingEnvelope.checks.find((item) => item.id === "image.agent")?.detail ?? "",
      /no agent image was found/,
    );

    const provider = new FakeProvider();
    provider.cloudError = new Error("UnauthorizedOperation: ec2:DescribeImages is not allowed");
    const unreadable = makeContext({ provider, runner: healthyRunner() });
    const unreadableEnvelope = await runDoctor(unreadable);
    const detail =
      unreadableEnvelope.checks.find((item) => item.id === "image.agent")?.detail ?? "";
    assert.match(detail, /could not be listed/);
    assert.doesNotMatch(detail, /no agent image was found/);
  });

  it("asks the operator to run the plan when nothing blocks the install", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.equal(envelope.actions.length, 1);
    assert.equal(envelope.actions[0]?.command, "blitzlog install --plan");
    assert.equal(envelope.actions[0]?.requiresSecret, false);
  });
});
