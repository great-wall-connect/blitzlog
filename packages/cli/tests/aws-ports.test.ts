/**
 * The AWS port layer.
 *
 * These tests drive the SDK-backed ports through INJECTED senders, so
 * the two behaviours that only exist in that layer are covered without
 * an AWS account:
 *
 *   - every list call follows the pagination token, because the
 *     contracts promise "every VPC" and an account with more than one
 *     page would otherwise get a false answer;
 *   - a bucket with no encryption configuration is NORMALISED, because
 *     AWS answers that case with an error and the preflight has to be
 *     able to report it.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  DescribeVpcsCommand,
  type DescribeVpcsCommandOutput,
} from "@aws-sdk/client-ec2";
import {
  GetBucketEncryptionCommand,
  GetBucketVersioningCommand,
  HeadBucketCommand,
} from "@aws-sdk/client-s3";
import { GetInstanceProfileCommand } from "@aws-sdk/client-iam";
import { GetQueueUrlCommand } from "@aws-sdk/client-sqs";
import { AwsProvider } from "../src/providers/aws/provider.ts";
import {
  createSdkPorts,
  type CloudWatchLogsSender,
  type CloudWatchSender,
  type Ec2Sender,
  type IamSender,
  type S3Sender,
  type SnsSender,
  type SqsSender,
} from "../src/providers/aws/ports.ts";

/** An EC2 sender that answers DescribeVpcs with a queue of pages. */
class PagedEc2Sender {
  readonly vpcCalls: (string | undefined)[] = [];

  private readonly pages: DescribeVpcsCommandOutput[];

  constructor(pages: DescribeVpcsCommandOutput[]) {
    this.pages = pages;
  }

  // The sender interfaces are overload sets, so the fake answers with
  // a broad signature and switches on the command it was given.
  async send(command: any): Promise<any> {
    if (command instanceof DescribeVpcsCommand) {
      this.vpcCalls.push(command.input.NextToken);
      return this.pages.shift() ?? {};
    }
    throw new Error(`unexpected command: ${String(command?.constructor?.name)}`);
  }
}

/** An S3 sender that answers HeadBucket and GetBucketEncryption. */
class FakeS3Sender {
  readonly headCalls: string[] = [];

  private readonly head: (bucket: string) => Promise<unknown>;

  private readonly encryption: (bucket: string) => Promise<unknown>;

  constructor(
    head: (bucket: string) => Promise<unknown>,
    encryption: (bucket: string) => Promise<unknown>,
  ) {
    this.head = head;
    this.encryption = encryption;
  }

  async send(command: any): Promise<any> {
    if (command instanceof HeadBucketCommand) {
      this.headCalls.push(command.input.Bucket ?? "");
      return this.head(command.input.Bucket ?? "");
    }
    if (command instanceof GetBucketVersioningCommand) {
      return { Status: "Enabled", $metadata: {} };
    }
    if (command instanceof GetBucketEncryptionCommand) {
      return this.encryption(command.input.Bucket ?? "");
    }
    throw new Error(`unexpected command: ${String(command?.constructor?.name)}`);
  }
}

describe("the AWS ports", () => {
  it("follows the pagination token", async () => {
    const sender = new PagedEc2Sender([
      {
        Vpcs: [{ VpcId: "vpc-1", IsDefault: true, CidrBlock: "10.0.0.0/16" }],
        NextToken: "page-2",
        $metadata: {},
      },
      {
        Vpcs: [{ VpcId: "vpc-2", IsDefault: false, CidrBlock: "10.1.0.0/16" }],
        $metadata: {},
      },
    ]);

    const ports = createSdkPorts({
      region: "ap-east-1",
      senders: { ec2: sender as unknown as Ec2Sender },
    });
    const provider = new AwsProvider({ ports, region: "ap-east-1" });

    const vpcs = await provider.listVpcs();

    assert.deepEqual(
      vpcs.map((vpc) => vpc.vpcId),
      ["vpc-1", "vpc-2"],
      "both pages are returned",
    );
    assert.deepEqual(sender.vpcCalls, [undefined, "page-2"], "the second call carries the token");
  });

  it("reports a bucket with no encryption configuration as unencrypted", async () => {
    // AWS answers this case with an error, not with an empty document.
    const sender = new FakeS3Sender(
      async () => ({}),
      async () => {
        throw Object.assign(new Error("The server side encryption configuration does not exist"), {
          name: "ServerSideEncryptionConfigurationNotFoundError",
        });
      },
    );

    const ports = createSdkPorts({
      region: "ap-east-1",
      senders: { s3: sender as unknown as S3Sender },
    });
    const provider = new AwsProvider({ ports, region: "ap-east-1" });

    const summary = await provider.describeBucket("gwc-infra-tf-state");

    assert.equal(summary.exists, true);
    assert.equal(summary.accessible, true);
    assert.equal(summary.encryption, null, "no encryption is reported, not thrown");
  });

  it("reports a bucket owned by another account as existing but not accessible", async () => {
    const sender = new FakeS3Sender(
      async () => {
        throw Object.assign(new Error("Forbidden"), { name: "Forbidden" });
      },
      async () => ({}),
    );

    const ports = createSdkPorts({
      region: "ap-east-1",
      senders: { s3: sender as unknown as S3Sender },
    });
    const provider = new AwsProvider({ ports, region: "ap-east-1" });

    const summary = await provider.describeBucket("someone-elses-bucket");

    assert.equal(summary.exists, true);
    assert.equal(summary.accessible, false);
  });

  it("reports a bucket that does not exist as not existing", async () => {
    const sender = new FakeS3Sender(
      async () => {
        throw Object.assign(new Error("Not Found"), { name: "NotFound" });
      },
      async () => ({}),
    );

    const ports = createSdkPorts({
      region: "ap-east-1",
      senders: { s3: sender as unknown as S3Sender },
    });
    const provider = new AwsProvider({ ports, region: "ap-east-1" });

    const summary = await provider.describeBucket("gwc-infra-tf-state");

    assert.equal(summary.exists, false);
    assert.equal(summary.accessible, false);
  });

  it("finds the instance profile, the queue, the topic, the alarm and the log group", async () => {
    // The kinds the plan creates beyond the obvious ones. Each needs
    // its own lookup: a kind the provider cannot look up is a kind the
    // preflight cannot check for a collision, and a kind `status`
    // cannot check for drift.
    const iam: IamSender = {
      // The IAM sender answers two commands; a broad signature is what
      // lets one fake stand in for both.
      send: async (command: any): Promise<any> => {
        assert.ok(command instanceof GetInstanceProfileCommand);
        return {
          InstanceProfile: { Arn: "arn:aws:iam::123456789012:instance-profile/blitzlog-dev-ec2-agent-profile" },
          $metadata: {},
        };
      },
    };

    const sqs: SqsSender = {
      send: async (command: any) => {
        assert.ok(command instanceof GetQueueUrlCommand);
        return {
          QueueUrl: "https://sqs.ap-east-1.amazonaws.com/123456789012/blitzlog-dev-lambda-dlq",
          $metadata: {},
        };
      },
    };

    const sns: SnsSender = {
      send: async () => ({
        Topics: [{ TopicArn: "arn:aws:sns:ap-east-1:123456789012:blitzlog-dev-alerts" }],
        $metadata: {},
      }),
    };

    const cloudwatch: CloudWatchSender = {
      send: async () => ({
        MetricAlarms: [
          {
            AlarmName: "blitzlog-dev-lambda-errors",
            AlarmArn: "arn:aws:cloudwatch:ap-east-1:123456789012:alarm:blitzlog-dev-lambda-errors",
          },
        ],
        $metadata: {},
      }),
    };

    const cloudwatchlogs: CloudWatchLogsSender = {
      send: async () => ({
        logGroups: [{ logGroupName: "/aws/lambda/blitzlog-dev-handler" }],
        $metadata: {},
      }),
    };

    const ports = createSdkPorts({
      region: "ap-east-1",
      senders: { iam, sqs, sns, cloudwatch, cloudwatchlogs },
    });
    const provider = new AwsProvider({ ports, region: "ap-east-1" });

    const profile = await provider.findResource(
      "iam-instance-profile",
      "blitzlog-dev-ec2-agent-profile",
    );
    assert.equal(profile?.name, "blitzlog-dev-ec2-agent-profile");

    const queue = await provider.findResource("sqs-queue", "blitzlog-dev-lambda-dlq");
    assert.equal(queue?.name, "blitzlog-dev-lambda-dlq");

    const topic = await provider.findResource("sns-topic", "blitzlog-dev-alerts");
    assert.equal(topic?.name, "blitzlog-dev-alerts");

    const alarm = await provider.findResource("cloudwatch-alarm", "blitzlog-dev-lambda-errors");
    assert.equal(alarm?.name, "blitzlog-dev-lambda-errors");

    const logGroup = await provider.findResource(
      "cloudwatch-log-group",
      "/aws/lambda/blitzlog-dev-handler",
    );
    assert.equal(logGroup?.name, "/aws/lambda/blitzlog-dev-handler");
  });

  it("reports a queue that does not exist as not existing", async () => {
    const sqs: SqsSender = {
      send: async () => {
        throw Object.assign(new Error("AWS.SimpleQueueService.NonExistentQueue"), {
          name: "QueueDoesNotExist",
        });
      },
    };

    const ports = createSdkPorts({ region: "ap-east-1", senders: { sqs } });
    const provider = new AwsProvider({ ports, region: "ap-east-1" });

    assert.equal(await provider.findResource("sqs-queue", "blitzlog-dev-lambda-dlq"), null);
  });
});
