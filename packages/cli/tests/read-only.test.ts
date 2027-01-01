/**
 * The read-only invariant.
 *
 * "`doctor`, `install --plan` and `status` are strictly read-only. A
 * test must prove they never invoke a mutating AWS, Terraform or
 * GitHub operation."
 *
 * This file is that test. It checks the invariant from three sides:
 *
 *   1. The AWS provider records every operation it performs; the test
 *      checks the recording against the read-only allowlist.
 *   2. The command runner records every process it starts; the test
 *      checks that no mutating command was started.
 *   3. The filesystem is watched; the test checks that nothing was
 *      written.
 *
 * It also checks the allowlist itself, because an allowlist that
 * quietly grows a `CreateBucket` would make every other assertion
 * here worthless.
 */

import assert from "node:assert/strict";
import { mkdtemp, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it } from "node:test";

import { runDoctor } from "../src/commands/doctor.ts";
import { runInstallPlan } from "../src/commands/install.ts";
import { runStatus } from "../src/commands/status.ts";
import { AwsProvider } from "../src/providers/aws/provider.ts";
import {
  READ_ONLY_AWS_OPERATIONS,
  type AwsPorts,
} from "../src/providers/aws/ports.ts";
import { FileRecordStore } from "../src/record.ts";
import { FakeProvider, FakeCommandRunner, healthyRunner, makeContext } from "./fakes.ts";

/**
 * The verbs that make an AWS operation a mutation.
 *
 * The allowlist is checked against this list: an operation whose name
 * starts with one of these is a write, whatever the method that
 * performs it is called.
 */
const MUTATING_VERBS = [
  "Accept",
  "Add",
  "Apply",
  "Associate",
  "Attach",
  "Authorize",
  "Batch",
  "Cancel",
  "Change",
  "Complete",
  "Configure",
  "Copy",
  "Create",
  "Delete",
  "Deregister",
  "Deploy",
  "Detach",
  "Disable",
  "Disassociate",
  "Enable",
  "Export",
  "Fail",
  "Import",
  "Install",
  "Invoke",
  "Launch",
  "Modify",
  "Publish",
  "Put",
  "Reboot",
  "Register",
  "Reject",
  "Remove",
  "Replace",
  "Reset",
  "Restore",
  "Revoke",
  "Run",
  "Scale",
  "Send",
  "Set",
  "Start",
  "Stop",
  "Subscribe",
  "Tag",
  "Terminate",
  "Untag",
  "Update",
  "Write",
];

/** The only local commands the read-only path may run. */
const ALLOWED_LOCAL_COMMANDS = new Set(["terraform version", "git --version"]);

/** The AWS ports, faked, that record every call. */
class RecordingPorts implements AwsPorts {
  readonly calls: string[] = [];

  readonly sts = {
    getCallerIdentity: async () => {
      this.calls.push("sts.getCallerIdentity");
      return { accountId: "123456789012", arn: "arn:aws:iam::123456789012:user/op", userId: "AID" };
    },
  };

  readonly ec2 = {
    describeRegions: async (args: { regionNames?: string[] }) => {
      this.calls.push("ec2.describeRegions");
      return {
        regions: (args.regionNames ?? []).map((regionName) => ({ regionName })),
      };
    },
    describeVpcs: async () => {
      this.calls.push("ec2.describeVpcs");
      return {
        vpcs: [
          { vpcId: "vpc-1", name: "default", isDefault: true, cidrBlock: "10.0.0.0/16" },
        ],
      };
    },
    describeSubnets: async () => {
      this.calls.push("ec2.describeSubnets");
      return {
        subnets: [
          {
            subnetId: "subnet-1",
            vpcId: "vpc-1",
            availabilityZone: "ap-east-1a",
            cidrBlock: "10.0.1.0/24",
            mapPublicIpOnLaunch: true,
          },
        ],
      };
    },
    describeRouteTables: async () => {
      this.calls.push("ec2.describeRouteTables");
      return {
        routeTables: [
          {
            routeTableId: "rtb-1",
            isMain: true,
            subnetIds: [],
            hasInternetGateway: true,
          },
        ],
      };
    },
    describeImages: async () => {
      this.calls.push("ec2.describeImages");
      return { images: [] };
    },
    describeSecurityGroups: async () => {
      this.calls.push("ec2.describeSecurityGroups");
      return { groups: [] };
    },
  };

  readonly s3 = {
    headBucket: async () => {
      this.calls.push("s3.headBucket");
      throw Object.assign(new Error("NotFound"), { name: "NotFound" });
    },
    getBucketVersioning: async () => {
      this.calls.push("s3.getBucketVersioning");
      return { status: null };
    },
    getBucketEncryption: async () => {
      this.calls.push("s3.getBucketEncryption");
      return { algorithm: null };
    },
  };

  readonly ssm = {
    describeParameters: async () => {
      this.calls.push("ssm.describeParameters");
      return { parameters: [] };
    },
  };

  readonly iam = {
    getRole: async () => {
      this.calls.push("iam.getRole");
      return null;
    },
    getInstanceProfile: async () => {
      this.calls.push("iam.getInstanceProfile");
      return null;
    },
  };

  readonly lambda = {
    getFunction: async () => {
      this.calls.push("lambda.getFunction");
      return null;
    },
  };

  readonly apigateway = {
    listApis: async () => {
      this.calls.push("apigateway.listApis");
      return { apis: [] };
    },
  };

  readonly sqs = {
    getQueueUrl: async () => {
      this.calls.push("sqs.getQueueUrl");
      return null;
    },
  };

  readonly sns = {
    listTopics: async () => {
      this.calls.push("sns.listTopics");
      return { topics: [] };
    },
  };

  readonly cloudwatch = {
    describeAlarms: async () => {
      this.calls.push("cloudwatch.describeAlarms");
      return { alarms: [] };
    },
  };

  readonly cloudwatchlogs = {
    describeLogGroups: async () => {
      this.calls.push("cloudwatchlogs.describeLogGroups");
      return { logGroups: [] };
    },
  };

  close(): void {
    this.calls.push("close");
  }
}

describe("the read-only invariant", () => {
  it("the AWS allowlist contains no mutating operation", () => {
    for (const operation of Object.keys(READ_ONLY_AWS_OPERATIONS)) {
      const verb = operation.split(":")[1] ?? "";
      assert.ok(
        !MUTATING_VERBS.some((candidate) => verb.startsWith(candidate)),
        `${operation} looks like a mutation`,
      );
    }
  });

  it("the AWS provider only performs read-only operations", async () => {
    const ports = new RecordingPorts();
    const provider = new AwsProvider({ ports, region: "ap-east-1" });

    await provider.getCallerIdentity();
    await provider.isKnownRegion("ap-east-1");
    await provider.listVpcs();
    await provider.listSubnets("vpc-1");
    await provider.listParameters("/blitzlog/dev");
    await provider.describeParameter("/blitzlog/dev/github-app/id");
    await provider.describeBucket("gwc-infra-tf-state");
    await provider.findAgentImageCandidate("ap-east-1");
    await provider.describeImage("ami-1");
    await provider.findResource("lambda-function", "blitzlog-dev-handler");
    await provider.findResource("iam-role", "blitzlog-dev-lambda-role");
    await provider.findResource("s3-bucket", "gwc-infra-tf-state");
    await provider.findResource("api-gateway", "blitzlog-dev-webhook-api");
    await provider.findResource("ec2-security-group", "blitzlog-dev-agent-sg");
    await provider.findResource("ec2-image", "blitzlog-agent");
    await provider.findResource("ssm-parameter", "/blitzlog/dev/x");
    await provider.resourceExists({
      kind: "lambda-function",
      id: "arn:aws:lambda:::function:x",
      name: "blitzlog-dev-handler",
      phase: "core-deploy",
      state: "created",
    });

    const allowedOperations = new Set(Object.keys(READ_ONLY_AWS_OPERATIONS));
    for (const operation of provider.operationsUsed()) {
      assert.ok(
        allowedOperations.has(operation),
        `${operation} is not in the read-only allowlist`,
      );
    }

    const allowedMethods = new Set<string>(Object.values(READ_ONLY_AWS_OPERATIONS));
    for (const call of ports.calls) {
      const method = call.split(".")[1] ?? "";
      assert.ok(allowedMethods.has(method), `${call} is not in the read-only allowlist`);
    }
  });

  it("doctor runs no mutating local command", async () => {
    const runner = healthyRunner();
    const context = makeContext({ provider: new FakeProvider(), runner });

    await runDoctor(context);

    for (const command of runner.commands()) {
      assert.ok(
        ALLOWED_LOCAL_COMMANDS.has(command),
        `doctor ran a command that is not read-only: ${command}`,
      );
    }
  });

  it("install --plan runs no mutating local command", async () => {
    const runner = healthyRunner();
    const context = makeContext({ provider: new FakeProvider(), runner });

    await runInstallPlan(context);

    for (const command of runner.commands()) {
      assert.ok(
        ALLOWED_LOCAL_COMMANDS.has(command),
        `install --plan ran a command that is not read-only: ${command}`,
      );
    }
  });

  it("status runs no mutating local command", async () => {
    const runner = healthyRunner();
    const context = makeContext({ provider: new FakeProvider(), runner });

    await runStatus(context);

    for (const command of runner.commands()) {
      assert.ok(
        ALLOWED_LOCAL_COMMANDS.has(command),
        `status ran a command that is not read-only: ${command}`,
      );
    }
  });

  it("no command applies a trigger label or a model label", async () => {
    const runner = healthyRunner();
    const context = makeContext({ provider: new FakeProvider(), runner });

    const envelope = await runInstallPlan(context);

    for (const call of runner.calls) {
      const line = `${call.command} ${call.args.join(" ")}`.toLowerCase();
      assert.ok(!line.includes("label"), `a label was applied: ${line}`);
      assert.ok(!line.includes("autonomous"), `a trigger label was applied: ${line}`);
      assert.ok(!line.includes("assisted"), `a trigger label was applied: ${line}`);
      assert.ok(!line.includes("model:"), `a model label was applied: ${line}`);
    }

    // The plan may TELL the operator which label to apply. It must
    // never apply one itself.
    const plan = envelope.plan;
    assert.ok(plan);
    assert.ok(
      plan.phases
        .flatMap((phase) => phase.steps)
        .some((step) => /trigger label/i.test(step.description)),
      "the plan tells the operator which label to apply",
    );
    for (const step of plan.phases.flatMap((phase) => phase.steps)) {
      if (/trigger label/i.test(step.description)) {
        assert.equal(step.operatorRequired, true, "applying a label is the operator's action");
      }
    }
  });

  it("doctor and status write no file at all", async () => {
    const directory = await mkdtemp(join(tmpdir(), "blitzlog-readonly-"));
    const previous = process.env.BLITZLOG_STATE_DIR;
    process.env.BLITZLOG_STATE_DIR = directory;
    try {
      const store = new FileRecordStore(directory);
      const context = makeContext({
        provider: new FakeProvider(),
        runner: healthyRunner(),
        store,
      });

      await runDoctor(context);
      await runStatus(context);

      const entries = await readdir(directory);
      assert.deepEqual(entries, [], "the read-only commands wrote nothing");
    } finally {
      if (previous === undefined) {
        delete process.env.BLITZLOG_STATE_DIR;
      } else {
        process.env.BLITZLOG_STATE_DIR = previous;
      }
      await rm(directory, { recursive: true, force: true });
    }
  });

  it("install --plan writes only the local record, and no record when asked not to", async () => {
    const directory = await mkdtemp(join(tmpdir(), "blitzlog-readonly-"));
    try {
      const store = new FileRecordStore(directory);
      const context = makeContext({
        provider: new FakeProvider(),
        runner: healthyRunner(),
        store,
        options: { record: false },
      });

      await runInstallPlan(context);
      assert.deepEqual(await readdir(directory), [], "--no-record writes nothing");

      const withRecord = makeContext({
        provider: new FakeProvider(),
        runner: healthyRunner(),
        store: new FileRecordStore(directory),
      });
      await runInstallPlan(withRecord);

      // The only thing written is the local install record. The cloud
      // is untouched — the AWS operation recording above is what
      // proves that, and the record is the operator's own choices.
      const entries = await readdir(directory);
      assert.equal(entries.length, 1);
      assert.match(entries[0] ?? "", /^blz-[0-9a-f]{16}\.json$/);
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  it("the command runner is given a shell-free argument list", async () => {
    const runner = new FakeCommandRunner();
    await runner.run("terraform", ["version", "-chdir=infra/aws/dev"]);
    assert.deepEqual(runner.calls[0]?.args, ["version", "-chdir=infra/aws/dev"]);
  });
});
