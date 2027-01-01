/**
 * Collision coverage.
 *
 * The preflight claims "no existing Blitzlog resource uses the names
 * this installation would use". That claim is only true if EVERY kind
 * the plan creates is looked up: a kind that is not looked up lets the
 * preflight report no collisions while the apply fails on a resource
 * with the same name.
 *
 * This file walks the plan's own resource list and checks that each
 * kind is covered.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { runDoctor } from "../src/commands/doctor.ts";
import { runInstallPlan } from "../src/commands/install.ts";
import { awsResourceNames } from "../src/naming.ts";
import { RESOURCE_KINDS, type ResourceKind } from "../src/resources.ts";
import { FakeProvider, healthyRunner, makeContext } from "./fakes.ts";

const names = awsResourceNames("dev", {
  agentLogsBucket: "gwc-blitzlog-agent-logs",
  sttModelsBucket: "gwc-blitzlog-stt-models",
});

/**
 * The kinds the plan creates, and the name each one uses.
 *
 * The agent image is not in the list: the release publishes it
 * publicly and the machine-image phase resolves it rather than
 * creating it. The parameters are in the list: the core deploy writes
 * them, and they collide like anything else.
 */
const CREATED: { kind: ResourceKind; name: string }[] = [
  { kind: "s3-bucket", name: names.agentLogsBucket },
  { kind: "s3-bucket", name: names.sttModelsBucket },
  { kind: "lambda-function", name: names.lambdaFunction },
  { kind: "api-gateway", name: names.apiGateway },
  { kind: "cloudwatch-log-group", name: names.lambdaLogGroup },
  { kind: "iam-role", name: names.lambdaRole },
  { kind: "iam-role", name: names.ec2AgentRole },
  { kind: "iam-role", name: names.schedulerRole },
  { kind: "iam-instance-profile", name: names.ec2AgentProfile },
  { kind: "ec2-security-group", name: names.agentSecurityGroup },
  { kind: "sqs-queue", name: names.lambdaDlq },
  { kind: "sns-topic", name: names.alertsTopic },
  { kind: "cloudwatch-alarm", name: names.lambdaErrorsAlarm },
  { kind: "ssm-parameter", name: names.ssmParameters[0] ?? "" },
];

describe("collision coverage", () => {
  it("the plan creates every kind the collision check looks up", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });
    const envelope = await runInstallPlan(context);
    const plan = envelope.plan;
    assert.ok(plan);

    const planned = new Set(plan.resources.map((resource) => resource.kind));
    for (const kind of RESOURCE_KINDS) {
      if (kind === "ec2-image" || kind === "terraform-state") {
        // The image is resolved, not created; the state bucket has its
        // own check.
        continue;
      }
      assert.ok(planned.has(kind), `the plan creates ${kind}`);
    }
  });

  for (const { kind, name } of CREATED) {
    it(`reports an existing ${kind} as a collision`, async () => {
      const provider = new FakeProvider();
      if (kind === "ssm-parameter") {
        // The parameters are found through the parameter store listing,
        // which is one call for the whole prefix.
        provider.parameters = [{ name, type: "String", lastModified: null }];
      } else {
        provider.addResource(kind, name);
      }
      const context = makeContext({ provider, runner: healthyRunner() });

      const envelope = await runDoctor(context);

      const collisions = envelope.checks
        .filter((check) => check.id.startsWith("collisions."))
        .flatMap((check) => (check.data["collisions"] as string[] | undefined) ?? []);

      assert.ok(
        collisions.includes(`${kind} ${name}`),
        `the existing ${kind} was reported as a collision (got ${JSON.stringify(collisions)})`,
      );
      assert.ok(
        envelope.blockers.some((blocker) => blocker.id.startsWith("collisions.")),
        "an existing resource is a blocker, not a warning",
      );
    });
  }

  it("reports an existing parameter as a collision", async () => {
    const provider = new FakeProvider();
    const parameter = names.ssmParameters[0] ?? "";
    provider.parameters = [{ name: parameter, type: "String", lastModified: null }];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const check = envelope.checks.find((item) => item.id === "collisions.parameters");
    assert.equal(check?.status, "fail");
    assert.ok(envelope.blockers.some((blocker) => blocker.id === "collisions.parameters"));
  });

  it("looks the instance profile up as an instance profile, not as a role", async () => {
    // The instance profile and the agent role have different names,
    // but a lookup with the wrong kind asks IAM about the wrong thing.
    const provider = new FakeProvider();
    provider.addResource("iam-instance-profile", names.ec2AgentProfile);
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const collisions = envelope.checks
      .filter((check) => check.id.startsWith("collisions."))
      .flatMap((check) => (check.data["collisions"] as string[] | undefined) ?? []);

    assert.ok(
      collisions.includes(`iam-instance-profile ${names.ec2AgentProfile}`),
      "the instance profile is found by its own kind",
    );
  });

  it("reports no collisions for an empty account", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runDoctor(context);

    const collisions = envelope.checks
      .filter((check) => check.id.startsWith("collisions."))
      .flatMap((check) => (check.data["collisions"] as string[] | undefined) ?? []);

    assert.deepEqual(collisions, []);
  });
});
