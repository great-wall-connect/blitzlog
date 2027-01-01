/**
 * The AWS port layer.
 *
 * The `AwsProvider` talks to AWS through the plain interfaces in this
 * file, never through the SDK's own clients. That gives two things:
 *
 *   1. The provider can be tested without an AWS account, because a
 *      test supplies a fake implementation of these ports.
 *   2. The surface the provider can reach is exactly what this file
 *      declares. There is no `createBucket` here, so there is no way
 *      for the read-only path to call one.
 *
 * The SDK-backed implementation is at the bottom of this file. It is
 * the only place in the CLI that imports the AWS SDK.
 *
 * Every list call is PAGINATED. The contracts promise "every VPC",
 * "every subnet"; an account with more than one page of results would
 * otherwise get a false pass (a colliding resource on page 2 is not
 * seen) or a false failure (a subnet on page 2 is not found).
 */

import {
  DescribeImagesCommand,
  type DescribeImagesCommandOutput,
  DescribeRegionsCommand,
  type DescribeRegionsCommandOutput,
  DescribeRouteTablesCommand,
  type DescribeRouteTablesCommandOutput,
  DescribeSecurityGroupsCommand,
  type DescribeSecurityGroupsCommandOutput,
  DescribeSubnetsCommand,
  type DescribeSubnetsCommandOutput,
  DescribeVpcsCommand,
  type DescribeVpcsCommandOutput,
  EC2Client,
} from "@aws-sdk/client-ec2";
import {
  GetInstanceProfileCommand,
  type GetInstanceProfileCommandOutput,
  GetRoleCommand,
  type GetRoleCommandOutput,
  IAMClient,
} from "@aws-sdk/client-iam";
import {
  DescribeAlarmsCommand,
  type DescribeAlarmsCommandOutput,
  CloudWatchClient,
} from "@aws-sdk/client-cloudwatch";
import {
  DescribeLogGroupsCommand,
  type DescribeLogGroupsCommandOutput,
  CloudWatchLogsClient,
} from "@aws-sdk/client-cloudwatch-logs";
import { GetQueueUrlCommand, type GetQueueUrlCommandOutput, SQSClient } from "@aws-sdk/client-sqs";
import { ListTopicsCommand, type ListTopicsCommandOutput, SNSClient } from "@aws-sdk/client-sns";
import { GetFunctionCommand, type GetFunctionCommandOutput, LambdaClient } from "@aws-sdk/client-lambda";
import {
  GetBucketEncryptionCommand,
  type GetBucketEncryptionCommandOutput,
  GetBucketVersioningCommand,
  type GetBucketVersioningCommandOutput,
  HeadBucketCommand,
  type HeadBucketCommandOutput,
  S3Client,
} from "@aws-sdk/client-s3";
import {
  DescribeParametersCommand,
  type DescribeParametersCommandOutput,
  SSMClient,
} from "@aws-sdk/client-ssm";
import {
  GetCallerIdentityCommand,
  type GetCallerIdentityCommandOutput,
  STSClient,
} from "@aws-sdk/client-sts";
import {
  ApiGatewayV2Client,
  GetApisCommand,
  type GetApisCommandOutput,
} from "@aws-sdk/client-apigatewayv2";

/**
 * Every AWS operation the read-only path may call, and the port method
 * that performs it.
 *
 * This table is the audit trail for the "the CLI never mutates" rule.
 * The provider records the operation it is about to run; a test asserts
 * that every recorded operation appears here, and a second test asserts
 * that no name here is a mutating verb.
 *
 * Keep it sorted by service. Adding an operation is a deliberate act:
 * the reviewer can see exactly which new AWS calls the CLI can make.
 */
export const READ_ONLY_AWS_OPERATIONS = {
  "sts:GetCallerIdentity": "getCallerIdentity",
  "ec2:DescribeRegions": "describeRegions",
  "ec2:DescribeVpcs": "describeVpcs",
  "ec2:DescribeSubnets": "describeSubnets",
  "ec2:DescribeRouteTables": "describeRouteTables",
  "ec2:DescribeImages": "describeImages",
  "ec2:DescribeSecurityGroups": "describeSecurityGroups",
  "s3:HeadBucket": "headBucket",
  "s3:GetBucketVersioning": "getBucketVersioning",
  "s3:GetBucketEncryption": "getBucketEncryption",
  "ssm:DescribeParameters": "describeParameters",
  "iam:GetRole": "getRole",
  "iam:GetInstanceProfile": "getInstanceProfile",
  "lambda:GetFunction": "getFunction",
  "apigateway:ListApis": "listApis",
  "sqs:GetQueueUrl": "getQueueUrl",
  "sns:ListTopics": "listTopics",
  "cloudwatch:DescribeAlarms": "describeAlarms",
  "cloudwatchlogs:DescribeLogGroups": "describeLogGroups",
} as const;

/** An operation name, e.g. `ec2:DescribeVpcs`. */
export type AwsOperation = keyof typeof READ_ONLY_AWS_OPERATIONS;

/** The port method that performs an operation. */
export type AwsPortMethod = (typeof READ_ONLY_AWS_OPERATIONS)[AwsOperation];

export interface AwsVpc {
  readonly vpcId: string;
  readonly name: string | null;
  readonly isDefault: boolean;
  readonly cidrBlock: string | null;
}

export interface AwsSubnet {
  readonly subnetId: string;
  readonly vpcId: string;
  readonly availabilityZone: string | null;
  readonly cidrBlock: string | null;
  readonly mapPublicIpOnLaunch: boolean;
}

export interface AwsRouteTable {
  readonly routeTableId: string;
  readonly isMain: boolean;
  readonly subnetIds: readonly string[];
  /** True when the table routes to an internet gateway. */
  readonly hasInternetGateway: boolean;
}

export interface AwsImage {
  readonly imageId: string;
  readonly name: string | null;
  readonly description: string | null;
  readonly architecture: string | null;
  readonly ownerId: string | null;
  readonly creationDate: string | null;
}

export interface AwsSecurityGroup {
  readonly groupId: string;
  readonly groupName: string;
  readonly vpcId: string | null;
}

export interface AwsParameter {
  readonly name: string;
  readonly type: string;
  readonly lastModified: string | null;
}

export interface StsPort {
  getCallerIdentity(): Promise<{ accountId: string; arn: string; userId: string }>;
}

export interface Ec2Port {
  describeRegions(args: { regionNames?: string[] }): Promise<{ regions: { regionName: string }[] }>;
  describeVpcs(args: { vpcIds?: string[] }): Promise<{ vpcs: AwsVpc[] }>;
  describeSubnets(args: { vpcId: string }): Promise<{ subnets: AwsSubnet[] }>;
  describeRouteTables(args: { vpcId: string }): Promise<{ routeTables: AwsRouteTable[] }>;
  describeImages(args: { imageIds?: string[]; names?: string[] }): Promise<{ images: AwsImage[] }>;
  describeSecurityGroups(args: { groupNames?: string[] }): Promise<{ groups: AwsSecurityGroup[] }>;
}

export interface S3Port {
  /** Resolves when the bucket exists and is accessible; rejects otherwise. */
  headBucket(args: { bucket: string }): Promise<void>;
  getBucketVersioning(args: { bucket: string }): Promise<{ status: string | null }>;
  /**
   * The bucket's default encryption.
   *
   * Resolves with a null algorithm when the bucket has no encryption
   * configuration. AWS answers that case with an error, not an empty
   * document, so the port normalises it.
   */
  getBucketEncryption(args: { bucket: string }): Promise<{ algorithm: string | null }>;
}

export interface SsmPort {
  /** Metadata only. There is no method here that returns a value. */
  describeParameters(args: { path: string; exact?: boolean }): Promise<{ parameters: AwsParameter[] }>;
}

export interface IamPort {
  getRole(args: { roleName: string }): Promise<{ arn: string } | null>;
  getInstanceProfile(args: { instanceProfileName: string }): Promise<{ arn: string } | null>;
}

export interface LambdaPort {
  getFunction(args: { functionName: string }): Promise<{ arn: string } | null>;
}

export interface ApiGatewayPort {
  listApis(): Promise<{ apis: { apiId: string; name: string }[] }>;
}

export interface SqsPort {
  /** The queue's URL, or null when no queue has that name. */
  getQueueUrl(args: { queueName: string }): Promise<{ queueUrl: string } | null>;
}

export interface SnsPort {
  listTopics(): Promise<{ topics: { topicArn: string }[] }>;
}

export interface CloudWatchPort {
  describeAlarms(args: { alarmNames: string[] }): Promise<{ alarms: { alarmName: string; alarmArn: string }[] }>;
}

export interface CloudWatchLogsPort {
  describeLogGroups(args: { prefix: string }): Promise<{ logGroups: { logGroupName: string }[] }>;
}

/** Every port the AWS provider needs. */
export interface AwsPorts {
  readonly sts: StsPort;
  readonly ec2: Ec2Port;
  readonly s3: S3Port;
  readonly ssm: SsmPort;
  readonly iam: IamPort;
  readonly lambda: LambdaPort;
  readonly apigateway: ApiGatewayPort;
  readonly sqs: SqsPort;
  readonly sns: SnsPort;
  readonly cloudwatch: CloudWatchPort;
  readonly cloudwatchlogs: CloudWatchLogsPort;
  /** Release the SDK clients. */
  close(): void;
}

/**
 * The SDK senders the ports use.
 *
 * Each one is the slice of an SDK client the read-only path touches.
 * The real clients satisfy them, and a test can substitute its own —
 * which is what makes pagination and the error normalisation testable
 * without an AWS account.
 */
export interface StsSender {
  send(command: GetCallerIdentityCommand): Promise<GetCallerIdentityCommandOutput>;
}

export interface Ec2Sender {
  send(command: DescribeRegionsCommand): Promise<DescribeRegionsCommandOutput>;
  send(command: DescribeVpcsCommand): Promise<DescribeVpcsCommandOutput>;
  send(command: DescribeSubnetsCommand): Promise<DescribeSubnetsCommandOutput>;
  send(command: DescribeRouteTablesCommand): Promise<DescribeRouteTablesCommandOutput>;
  send(command: DescribeImagesCommand): Promise<DescribeImagesCommandOutput>;
  send(command: DescribeSecurityGroupsCommand): Promise<DescribeSecurityGroupsCommandOutput>;
}

export interface S3Sender {
  send(command: HeadBucketCommand): Promise<HeadBucketCommandOutput>;
  send(command: GetBucketVersioningCommand): Promise<GetBucketVersioningCommandOutput>;
  send(command: GetBucketEncryptionCommand): Promise<GetBucketEncryptionCommandOutput>;
}

export interface SsmSender {
  send(command: DescribeParametersCommand): Promise<DescribeParametersCommandOutput>;
}

export interface IamSender {
  send(command: GetRoleCommand): Promise<GetRoleCommandOutput>;
  send(command: GetInstanceProfileCommand): Promise<GetInstanceProfileCommandOutput>;
}

export interface LambdaSender {
  send(command: GetFunctionCommand): Promise<GetFunctionCommandOutput>;
}

export interface ApiGatewaySender {
  send(command: GetApisCommand): Promise<GetApisCommandOutput>;
}

export interface SqsSender {
  send(command: GetQueueUrlCommand): Promise<GetQueueUrlCommandOutput>;
}

export interface SnsSender {
  send(command: ListTopicsCommand): Promise<ListTopicsCommandOutput>;
}

export interface CloudWatchSender {
  send(command: DescribeAlarmsCommand): Promise<DescribeAlarmsCommandOutput>;
}

export interface CloudWatchLogsSender {
  send(command: DescribeLogGroupsCommand): Promise<DescribeLogGroupsCommandOutput>;
}

/** The senders a test can substitute for the real SDK clients. */
export interface AwsSenders {
  readonly sts?: StsSender;
  readonly ec2?: Ec2Sender;
  readonly s3?: S3Sender;
  readonly ssm?: SsmSender;
  readonly iam?: IamSender;
  readonly lambda?: LambdaSender;
  readonly apigateway?: ApiGatewaySender;
  readonly sqs?: SqsSender;
  readonly sns?: SnsSender;
  readonly cloudwatch?: CloudWatchSender;
  readonly cloudwatchlogs?: CloudWatchLogsSender;
}

/**
 * Build the SDK-backed ports.
 *
 * The SDK clients are created lazily so that constructing a provider
 * never opens a connection, and `close()` is safe to call twice.
 *
 * A test can pass `senders` instead of letting the real clients be
 * created; the ports then talk to the test's doubles.
 */
export function createSdkPorts(options: {
  region: string;
  profile?: string | undefined;
  senders?: AwsSenders | undefined;
}): AwsPorts {
  const region = options.region;
  const profile = options.profile;
  const shared = {
    region,
    ...(profile ? { profile } : {}),
  };

  const injected = options.senders ?? {};

  // The real clients are created only when the caller did not supply a
  // sender, and they are the only things `close()` destroys.
  const destroyers: (() => void)[] = [];
  const own = <T extends { destroy(): void }>(client: T): T => {
    destroyers.push(() => client.destroy());
    return client;
  };

  const sts: StsSender = injected.sts ?? own(new STSClient(shared));
  const ec2: Ec2Sender = injected.ec2 ?? own(new EC2Client(shared));
  const s3: S3Sender = injected.s3 ?? own(new S3Client(shared));
  const ssm: SsmSender = injected.ssm ?? own(new SSMClient(shared));
  const iam: IamSender = injected.iam ?? own(new IAMClient(shared));
  const lambda: LambdaSender = injected.lambda ?? own(new LambdaClient(shared));
  const apigateway: ApiGatewaySender =
    injected.apigateway ?? own(new ApiGatewayV2Client(shared));
  const sqs: SqsSender = injected.sqs ?? own(new SQSClient(shared));
  const sns: SnsSender = injected.sns ?? own(new SNSClient(shared));
  const cloudwatch: CloudWatchSender =
    injected.cloudwatch ?? own(new CloudWatchClient(shared));
  const cloudwatchlogs: CloudWatchLogsSender =
    injected.cloudwatchlogs ?? own(new CloudWatchLogsClient(shared));

  return {
    sts: {
      async getCallerIdentity() {
        const out = await sts.send(new GetCallerIdentityCommand({}));
        return {
          accountId: out.Account ?? "",
          arn: out.Arn ?? "",
          userId: out.UserId ?? "",
        };
      },
    },
    ec2: {
      async describeRegions(args) {
        const out = await ec2.send(
          new DescribeRegionsCommand({ RegionNames: args.regionNames }),
        );
        return {
          regions: (out.Regions ?? []).map((item) => ({ regionName: item.RegionName ?? "" })),
        };
      },
      async describeVpcs(args) {
        const vpcs: AwsVpc[] = [];
        let nextToken: string | undefined;
        do {
          const out = await ec2.send(
            new DescribeVpcsCommand({ VpcIds: args.vpcIds, NextToken: nextToken }),
          );
          for (const vpc of out.Vpcs ?? []) {
            vpcs.push({
              vpcId: vpc.VpcId ?? "",
              name: vpc.Tags?.find((tag) => tag.Key === "Name")?.Value ?? null,
              isDefault: vpc.IsDefault ?? false,
              cidrBlock: vpc.CidrBlock ?? null,
            });
          }
          nextToken = out.NextToken;
        } while (nextToken);
        return { vpcs };
      },
      async describeSubnets(args) {
        const subnets: AwsSubnet[] = [];
        let nextToken: string | undefined;
        do {
          const out = await ec2.send(
            new DescribeSubnetsCommand({
              Filters: [{ Name: "vpc-id", Values: [args.vpcId] }],
              NextToken: nextToken,
            }),
          );
          for (const subnet of out.Subnets ?? []) {
            subnets.push({
              subnetId: subnet.SubnetId ?? "",
              vpcId: subnet.VpcId ?? "",
              availabilityZone: subnet.AvailabilityZone ?? null,
              cidrBlock: subnet.CidrBlock ?? null,
              mapPublicIpOnLaunch: subnet.MapPublicIpOnLaunch ?? false,
            });
          }
          nextToken = out.NextToken;
        } while (nextToken);
        return { subnets };
      },
      async describeRouteTables(args) {
        const routeTables: AwsRouteTable[] = [];
        let nextToken: string | undefined;
        do {
          const out = await ec2.send(
            new DescribeRouteTablesCommand({
              Filters: [{ Name: "vpc-id", Values: [args.vpcId] }],
              NextToken: nextToken,
            }),
          );
          for (const table of out.RouteTables ?? []) {
            routeTables.push({
              routeTableId: table.RouteTableId ?? "",
              isMain: table.Associations?.some((association) => association.Main) ?? false,
              subnetIds: (table.Associations ?? [])
                .map((association) => association.SubnetId)
                .filter((id): id is string => typeof id === "string"),
              hasInternetGateway: (table.Routes ?? []).some(
                (route) =>
                  typeof route.GatewayId === "string" && route.GatewayId.startsWith("igw-"),
              ),
            });
          }
          nextToken = out.NextToken;
        } while (nextToken);
        return { routeTables };
      },
      async describeImages(args) {
        const images: AwsImage[] = [];
        const filters = [
          ...(args.imageIds?.length ? [{ Name: "image-id", Values: args.imageIds }] : []),
          ...(args.names?.length ? [{ Name: "name", Values: args.names }] : []),
        ];
        let nextToken: string | undefined;
        do {
          const out = await ec2.send(
            new DescribeImagesCommand({
              ImageIds: args.imageIds,
              Filters: filters.length > 0 ? filters : undefined,
              NextToken: nextToken,
            }),
          );
          for (const image of out.Images ?? []) {
            images.push({
              imageId: image.ImageId ?? "",
              name: image.Name ?? null,
              description: image.Description ?? null,
              architecture: image.Architecture ?? null,
              ownerId: image.OwnerId ?? null,
              creationDate: image.CreationDate ?? null,
            });
          }
          nextToken = out.NextToken;
        } while (nextToken);
        return { images };
      },
      async describeSecurityGroups(args) {
        const groups: AwsSecurityGroup[] = [];
        let nextToken: string | undefined;
        do {
          const out = await ec2.send(
            new DescribeSecurityGroupsCommand({
              Filters: args.groupNames?.length
                ? [{ Name: "group-name", Values: args.groupNames }]
                : undefined,
              NextToken: nextToken,
            }),
          );
          for (const group of out.SecurityGroups ?? []) {
            groups.push({
              groupId: group.GroupId ?? "",
              groupName: group.GroupName ?? "",
              vpcId: group.VpcId ?? null,
            });
          }
          nextToken = out.NextToken;
        } while (nextToken);
        return { groups };
      },
    },
    s3: {
      async headBucket(args) {
        await s3.send(new HeadBucketCommand({ Bucket: args.bucket }));
      },
      async getBucketVersioning(args) {
        const out = await s3.send(new GetBucketVersioningCommand({ Bucket: args.bucket }));
        return { status: out.Status ?? null };
      },
      async getBucketEncryption(args) {
        try {
          const out = await s3.send(new GetBucketEncryptionCommand({ Bucket: args.bucket }));
          const rule = out.ServerSideEncryptionConfiguration?.Rules?.[0];
          return {
            algorithm: rule?.ApplyServerSideEncryptionByDefault?.SSEAlgorithm ?? null,
          };
        } catch (error) {
          // AWS answers "this bucket has no encryption configuration"
          // with an error, not with an empty document. A bucket without
          // encryption is a thing the preflight must be able to REPORT,
          // so it is normalised into a null algorithm here rather than
          // thrown.
          if (isNoEncryptionConfiguration(error)) {
            return { algorithm: null };
          }
          throw error;
        }
      },
    },
    ssm: {
      async describeParameters(args) {
        const parameters: AwsParameter[] = [];
        let nextToken: string | undefined;
        do {
          const out = await ssm.send(
            new DescribeParametersCommand({
              ParameterFilters: [
                {
                  Key: "Name",
                  Option: args.exact ? "Equals" : "BeginsWith",
                  Values: [args.path],
                },
              ],
              NextToken: nextToken,
            }),
          );
          for (const parameter of out.Parameters ?? []) {
            parameters.push({
              name: parameter.Name ?? "",
              type: parameter.Type ?? "String",
              lastModified: parameter.LastModifiedDate
                ? parameter.LastModifiedDate.toISOString()
                : null,
            });
          }
          nextToken = out.NextToken;
        } while (nextToken);
        return { parameters };
      },
    },
    iam: {
      async getRole(args) {
        try {
          const out = await iam.send(new GetRoleCommand({ RoleName: args.roleName }));
          return out.Role?.Arn ? { arn: out.Role.Arn } : null;
        } catch (error) {
          if (isNotFound(error)) {
            return null;
          }
          throw error;
        }
      },
      async getInstanceProfile(args) {
        try {
          const out = await iam.send(
            new GetInstanceProfileCommand({ InstanceProfileName: args.instanceProfileName }),
          );
          const arn = out.InstanceProfile?.Arn;
          return arn ? { arn } : null;
        } catch (error) {
          if (isNotFound(error)) {
            return null;
          }
          throw error;
        }
      },
    },
    lambda: {
      async getFunction(args) {
        try {
          const out = await lambda.send(
            new GetFunctionCommand({ FunctionName: args.functionName }),
          );
          const arn = out.Configuration?.FunctionArn;
          return arn ? { arn } : null;
        } catch (error) {
          if (isNotFound(error)) {
            return null;
          }
          throw error;
        }
      },
    },
    sqs: {
      async getQueueUrl(args) {
        try {
          const out = await sqs.send(new GetQueueUrlCommand({ QueueName: args.queueName }));
          return out.QueueUrl ? { queueUrl: out.QueueUrl } : null;
        } catch (error) {
          if (isNotFound(error)) {
            return null;
          }
          throw error;
        }
      },
    },
    sns: {
      async listTopics() {
        const topics: { topicArn: string }[] = [];
        let nextToken: string | undefined;
        do {
          const out = await sns.send(new ListTopicsCommand({ NextToken: nextToken }));
          for (const topic of out.Topics ?? []) {
            topics.push({ topicArn: topic.TopicArn ?? "" });
          }
          nextToken = out.NextToken;
        } while (nextToken);
        return { topics };
      },
    },
    cloudwatch: {
      async describeAlarms(args) {
        const out = await cloudwatch.send(
          new DescribeAlarmsCommand({ AlarmNames: args.alarmNames }),
        );
        return {
          alarms: (out.MetricAlarms ?? []).map((alarm) => ({
            alarmName: alarm.AlarmName ?? "",
            alarmArn: alarm.AlarmArn ?? "",
          })),
        };
      },
    },
    cloudwatchlogs: {
      async describeLogGroups(args) {
        const logGroups: { logGroupName: string }[] = [];
        let nextToken: string | undefined;
        do {
          const out = await cloudwatchlogs.send(
            new DescribeLogGroupsCommand({
              logGroupNamePrefix: args.prefix,
              nextToken,
            }),
          );
          for (const group of out.logGroups ?? []) {
            logGroups.push({ logGroupName: group.logGroupName ?? "" });
          }
          nextToken = out.nextToken;
        } while (nextToken);
        return { logGroups };
      },
    },
    apigateway: {
      async listApis() {
        const apis: { apiId: string; name: string }[] = [];
        let nextToken: string | undefined;
        do {
          const out = await apigateway.send(new GetApisCommand({ NextToken: nextToken }));
          for (const api of out.Items ?? []) {
            apis.push({ apiId: api.ApiId ?? "", name: api.Name ?? "" });
          }
          nextToken = out.NextToken;
        } while (nextToken);
        return { apis };
      },
    },
    close() {
      // Only the clients this function created are destroyed. An
      // injected sender belongs to the caller.
      for (const destroy of destroyers) {
        destroy();
      }
    },
  };
}

/** Whether an SDK error means "this thing does not exist". */
function isNotFound(error: unknown): boolean {
  const name = error instanceof Error ? error.name : "";
  const message = error instanceof Error ? error.message : String(error);
  const haystack = `${name} ${message}`.toLowerCase();
  return (
    haystack.includes("nosuchentity") ||
    haystack.includes("notfound") ||
    haystack.includes("not found") ||
    haystack.includes("resourcenotfoundexception") ||
    haystack.includes("nosuchbucket") ||
    // SQS answers GetQueueUrl for a queue that does not exist with
    // `QueueDoesNotExist`.
    haystack.includes("doesnotexist")
  );
}

/**
 * Whether an SDK error means "this bucket has no encryption
 * configuration".
 *
 * The error is a 404 with a specific code, and it means "nothing is
 * configured" — not "the request failed".
 */
function isNoEncryptionConfiguration(error: unknown): boolean {
  const name = error instanceof Error ? error.name : "";
  const message = error instanceof Error ? error.message : String(error);
  const haystack = `${name} ${message}`.toLowerCase();
  return (
    haystack.includes("serversideencryptionconfigurationnotfounderror") ||
    haystack.includes("server side encryption configuration does not exist")
  );
}
